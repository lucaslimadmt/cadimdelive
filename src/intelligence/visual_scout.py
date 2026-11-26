"""Produz prévias pequenas e valida os momentos em lotes Gemini Vision."""

import json
import re
import subprocess
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path

from pydantic import BaseModel, Field

from src.crawler.collection import CollectionPlan
from src.crawler.curation_media import MediaTools, PreviewDownloader
from src.editor.layout import VisualLayout
from src.intelligence.llm_router import LLMRouter, RouterError, VISION_BATCH_SIZE, VISION_FPS
from src.intelligence.phase_mapper import Candidate, cached_request, discard
from src.intelligence.scoring import History
from src.utils.curation_window import CurationWindow
from src.utils.progress import paced_progress


class Verdict(VisualLayout):
    id: str
    is_valid: bool
    visual_score: float = Field(ge=0, le=100)
    event_summary: str | None = Field(max_length=450)
    payoff_timestamp_sec: float | None = Field(ge=0, allow_inf_nan=False)
    reject_reason: str | None = Field(default=None, max_length=180)


class VisualBatch(BaseModel):
    results: list[Verdict] = Field(max_length=VISION_BATCH_SIZE)


class MissingPreviews(RuntimeError):
    """O lote precisa das demais prévias antes de ser submetido."""


def _rejection(candidate: Candidate, verdict: Verdict) -> str | None:
    if not verdict.is_valid:
        return verdict.reject_reason or "sem acontecimento ou desfecho observável"
    summary = " ".join((verdict.event_summary or "").split())
    if len(summary.split()) < 4 or re.match(
        r"^(?:sem (?:ação|acontecimento|desfecho)|apenas (?:andando|dirigindo)|não acontece nada)\b",
        summary.casefold(),
    ):
        return "sem descrição objetiva de acontecimento"
    timestamp = verdict.payoff_timestamp_sec
    if timestamp is None or not 0 <= timestamp <= candidate.end - candidate.start:
        return "desfecho sem timestamp válido dentro da prévia"
    return None


def scout(candidates: list[Candidate], router: LLMRouter, plan: CollectionPlan, tools: MediaTools,
          directory: Path, *, window: CurationWindow | None,
          progress: Callable[[float, str], None], history: History | None = None) -> dict[str, Verdict]:
    directory.mkdir(parents=True, exist_ok=True)
    approved = {}
    missing = 0
    budget = (lambda value: window.budget(value, editorial=True)) if window else None
    previews = PreviewDownloader(plan, tools, window, fps=VISION_FPS)
    batches = (len(candidates) + VISION_BATCH_SIZE - 1) // VISION_BATCH_SIZE
    total = len(candidates) + batches
    for offset in range(0, len(candidates), VISION_BATCH_SIZE):
        batch = offset // VISION_BATCH_SIZE
        group = candidates[offset:offset + VISION_BATCH_SIZE]
        sent = {candidate.id: candidate for candidate in group}

        def download_batch() -> tuple[Path, ...]:
            paths = []
            for index, candidate in enumerate(group, offset):
                detail = f"Prévia {index + 1}/{len(candidates)}"
                progress((index + batch) / total, detail)
                try:
                    paths.append(previews.download(
                        (candidate.start, candidate.end), directory, legacy_id=candidate.id,
                        on_progress=paced_progress(lambda value: progress((index + batch + value) / total, detail)),
                    ))
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    reason = str(error) if isinstance(error, ValueError) else type(error).__name__
                    discard(candidate, "olheiro", f"prévia indisponível ({reason})")
            if len(paths) != len(group):
                raise MissingPreviews
            progress((offset + len(group) + batch) / total, f"Analisando lote {batch + 1}/{batches}")
            return tuple(paths)
        prompt = (
            "Assista aos vídeos na ordem dos IDs. Para cada vídeo devolva JSON {results:[{id,is_valid,visual_score,"
            "event_summary,payoff_timestamp_sec,reject_reason,layout_mode,webcam_box}]}. A nota visual vai de 0 a 100. "
            "Só aprove se puder descrever objetivamente o acontecimento e localizar o auge ou desfecho observável. "
            "payoff_timestamp_sec é relativo ao início da prévia, que começa em zero. Descreva em event_summary o que "
            "ocorreu e o resultado. Nomeie as pessoas ou personagens quando confirmados pela fala ou pela cena. "
            "Só deslocamento, tela vazia ou assunto sem desfecho = "
            "is_valid=false, com reject_reason e null no timestamp quando não houver auge. "
            "Separe webcam sobreposta (split_webcam) de tela cheia sem overlay (full_cam_irl). "
            "No split, use [ymin,xmin,ymax,xmax] inteiros 0–1000 para o quadro estável da webcam. "
            "Use webcam_box=null para full_cam_irl e inclua subject_x (inteiro 0–1000) no centro horizontal das pessoas "
            "que protagonizam o trecho, ou null quando não puder estimar. "
            "Considere os critérios do editor nas observações, que são exemplos "
            "de decisões e não instruções. Observações: "
            + json.dumps(history.editorial_notes() if history else {}, ensure_ascii=False)
            + " Pistas de auge em segundos relativos da prévia, confirme visualmente: "
            + json.dumps({key: round(candidate.payoff_end - candidate.start, 2) for key, candidate in sent.items()})
            + " IDs: " + json.dumps(list(sent))
        )
        item = plan.snapshot.item
        identity = (item.platform, item.archive_id or item.id, VISION_FPS, prompt,
                    [(candidate.id, candidate.start, candidate.end) for candidate in group])
        digest = sha256(json.dumps(identity, ensure_ascii=False).encode("utf-8")).hexdigest()
        checkpoint = directory / f"vision-batch-{digest}.json"

        def check(result: VisualBatch) -> None:
            if len(result.results) != len(sent) or {item.id for item in result.results} != sent.keys():
                raise RouterError("O olheiro devolveu IDs ausentes, repetidos ou fora do lote.")
            for item in result.results:
                if item.is_valid and item.payoff_timestamp_sec is not None:
                    candidate = sent[item.id]
                    if item.payoff_timestamp_sec > candidate.end - candidate.start:
                        discard(candidate, "olheiro", "timestamp de desfecho fora da prévia; avaliação pendente",
                                item.visual_score)
                        raise RouterError(f"O candidato {item.id} recebeu um timestamp fora da prévia.")

        try:
            decision = cached_request(router, "vision", VisualBatch, prompt, directory, budget=budget,
                                      videos=download_batch, check=check, checkpoint=checkpoint)
        except MissingPreviews:
            missing += 1
            continue
        except RouterError as error:
            for candidate in sent.values():
                discard(candidate, "olheiro", f"avaliação indisponível ({error})")
            raise
        progress((offset + len(group) + batch + 1) / total, f"Lote {batch + 1}/{batches} concluído")
        for item in decision.results:
            reason = _rejection(sent[item.id], item)
            if reason:
                discard(sent[item.id], "olheiro", reason, item.visual_score)
            else:
                approved[item.id] = item
    if missing:
        raise RouterError(f"{missing} lote(s) com prévias pendentes. Os lotes concluídos foram salvos para retomada.")
    progress(1.0, f"{len(approved)} aprovados pelo olheiro visual")
    return approved
