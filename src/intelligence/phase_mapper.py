"""Mapa global de fases e geração de propostas em proporção ao conteúdo."""

import json
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Iterator
from hashlib import file_digest, sha256
from math import ceil
from pathlib import Path
from typing import Annotated, Literal, TypeVar

from loguru import logger
from pydantic import BaseModel, Field, ValidationError, model_validator

from src.crawler.chapters import Window
from src.crawler.chat_replay import ReplayIndex
from src.crawler.engagement import Signal
from src.intelligence.curator import Offset, clock_text, natural_window
from src.intelligence.chief_editor import _boundaries
from src.intelligence.transcriber import Transcript
from src.intelligence.llm_router import LLMRouter, MAPPING_PROMPT_BYTES, RouterError, Task
from src.intelligence.scoring import History, SignalValue
from src.transcriber.speakers import Speakers, VOICE_LABELS, VoiceContext, voice_context
from src.utils.atomic_files import atomic_write_text
from src.utils.performance import measure

Result = TypeVar("Result", bound=BaseModel)
MAPPING_WINDOW_SECONDS = 2 * 60 * 60
MOMENTS_PER_REQUEST = 12
CANDIDATE_PEAK_SPACING = 25


class Phase(BaseModel):
    start: Offset
    end: Offset
    name: Annotated[str, Field(min_length=2, max_length=100)]
    voice_context: VoiceContext = "incerto"

    @model_validator(mode="after")
    def interval(self):
        if self.end <= self.start:
            raise ValueError("Fase com intervalo inválido.")
        return self


class PhaseMap(BaseModel):
    phases: list[Phase] = Field(max_length=45)


class Moment(BaseModel):
    peak: Offset
    payoff_end: Offset
    title: Annotated[str, Field(min_length=2, max_length=140)]
    summary: Annotated[str, Field(min_length=5, max_length=280)]
    narrative: SignalValue
    kind: Literal["fala", "acao", "reacao", "outro"] = "outro"


class Moments(BaseModel):
    moments: list[Moment] = Field(max_length=60)


class Candidate(Moment):
    id: str
    phase: str
    voice_context: VoiceContext = "incerto"
    voice_window: tuple[float, float] | None = None
    start: Offset
    end: Offset


def phase_group(name: str) -> str:
    name = name.casefold()
    for group, terms in (
        ("react", ("react", "reação")),
        ("irl", ("irl", "presencial", "rua")),
        ("just_chatting", ("chatting", "conversa", "bate-papo", "bate papo")),
        ("gameplay", ("gameplay", "gta", "jogo", "jogando")),
    ):
        if any(term in name for term in terms):
            return group
    return name


def discard(candidate: Candidate, stage: str, reason: str, score: float | None = None) -> None:
    logger.info("Editorial | descarte | id={} | fase={} | {:.3f}–{:.3f}s | nota={} | etapa={} | motivo={}",
                candidate.id, candidate.phase, candidate.start, candidate.end,
                f"{score:.2f}" if score is not None else "indisponível", stage, reason)


def cached_request(router: LLMRouter, task: Task, schema: type[Result], prompt: str, cache: Path, *,
                   budget: Callable[[float], float] | None,
                   videos: tuple[Path, ...] | Callable[[], tuple[Path, ...]] = (),
                   images: tuple[Path, ...] = (),
                   check: Callable[[Result], None] | None = None, checkpoint: Path | None = None) -> Result:
    def read(path: Path) -> Result:
        result = schema.model_validate_json(path.read_bytes())
        if check:
            check(result)
        return result

    if checkpoint:
        try:
            return read(checkpoint)
        except (FileNotFoundError, ValidationError, RouterError):
            pass
    paths = videos() if callable(videos) else videos
    digest = sha256((schema.__name__ + "\n" + prompt).encode())
    for media_type, media in ((b"video", paths), (b"image", images)):
        if media_type == b"image" and media:
            digest.update(media_type)
        for path in media:
            with path.open("rb") as stream:
                digest.update(file_digest(stream, "sha256").digest())
    destination = cache / f"{task}-{digest.hexdigest()}.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        result = read(destination)
    except (FileNotFoundError, ValidationError, RouterError):
        options = {"images": images} if images else {}
        with measure(f"IA {task}", cache.name):
            result = router.ask(task, prompt, schema, videos=paths, budget=budget, **options)
        if check:
            check(result)
        atomic_write_text(checkpoint or destination, result.model_dump_json())
    else:
        if checkpoint:
            atomic_write_text(checkpoint, result.model_dump_json())
    return result


def _timeline(speech: list[list[float | str]], chat: ReplayIndex, left: float, right: float,
              count: int, excerpt: int) -> list:
    offsets = [float(row[0]) for row in speech]
    step = max(20.0, (right - left) / count)
    rows = []
    for index in range(ceil((right - left) / step)):
        start = left + index * step
        if start >= right:
            break
        end = min(start + step, right)
        selection = speech[bisect_left(offsets, start):bisect_left(offsets, end)]
        if len(selection) > 6:
            selection = [selection[round(i * (len(selection) - 1) / 5)] for i in range(6)]
        rows.append([round(start, 2), round(end, 2), chat.summary(start, end),
                     [[row[0], row[1], row[2], str(row[3])[:excerpt]] for row in selection]])
    return rows


def candidate_limit(duration: float) -> int:
    return max(8, ceil(duration * 11 / 3600))


def phase_quotas(phases: list[Phase], total: int | None = None) -> list[int]:
    if not phases:
        return []
    if total is None:
        total = candidate_limit(sum(phase.end - phase.start for phase in phases))
    if len(phases) >= total:
        largest = sorted(range(len(phases)), key=lambda i: phases[i].end - phases[i].start, reverse=True)
        chosen = set(largest[:total])
        return [int(index in chosen) for index in range(len(phases))]
    span = sum(phase.end - phase.start for phase in phases)
    shares = [(total - len(phases)) * (.8 * (phase.end - phase.start) / span + .2 / len(phases))
              for phase in phases]
    quotas = [int(share) + 1 for share in shares]
    for index in sorted(range(len(phases)), key=lambda i: shares[i] % 1, reverse=True)[:total - sum(quotas)]:
        quotas[index] += 1
    return quotas


def _partition(result: PhaseMap, coverage: list[Window]) -> list[Phase]:
    phases = []
    for left, right in coverage:
        first = len(phases)
        cursor = left
        for phase in sorted(result.phases, key=lambda item: item.start):
            start, end = max(cursor, phase.start), min(right, phase.end)
            if end <= start:
                continue
            if start - cursor >= 20:
                phases.append(Phase(start=cursor, end=start, name="Outros momentos"))
            elif start > cursor:
                if len(phases) > first:
                    phases[-1].end = start
                else:
                    start = cursor
            context = phase.voice_context if phase.voice_context != "incerto" else voice_context(phase.name)
            phases.append(Phase(start=start, end=end, name=phase.name, voice_context=context))
            cursor = end
        if right - cursor >= 20 or len(phases) == first:
            phases.append(Phase(start=cursor, end=right, name="Outros momentos"))
        elif cursor < right:
            phases[-1].end = right
    return phases


def _windows(window: Window, minimum_parts: int = 1) -> Iterator[Window]:
    left, right = window
    parts = max(minimum_parts, ceil((right - left) / MAPPING_WINDOW_SECONDS))
    previous = left
    for index in range(1, parts + 1):
        boundary = right if index == parts else left + (right - left) * index / parts
        yield previous, boundary
        previous = boundary


def _mapping_prompt(instructions: str, data: dict) -> str:
    return instructions + "\n" + json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _bounded_batches(windows: Iterator[Window], make_prompt: Callable[[Window], str]) -> Iterator[tuple[Window, str]]:
    for window in windows:
        prompt = make_prompt(window)
        if len(prompt.encode("utf-8")) <= MAPPING_PROMPT_BYTES:
            yield window, prompt
        else:
            if window[1] - window[0] <= 20:
                raise RouterError(f"O lote de mapeamento excede {MAPPING_PROMPT_BYTES} bytes mesmo após o fatiamento.")
            yield from _bounded_batches(_windows(window, 2), make_prompt)


def _map_phases(router: LLMRouter, speech: list, chat: ReplayIndex, coverage: list[Window],
                theme: str, cache: Path, budget: Callable[[float], float] | None,
                progress: Callable[[float, str], None]) -> list[Phase]:
    instructions = (
        "Mapeie mudanças reais de assunto e formato em fases cronológicas com segundos absolutos no VOD. "
        "Distinga Just Chatting, jogo, react, IRL e outros assuntos. Una fases idênticas adjacentes. "
        "Retorne JSON {phases:[{start,end,name,voice_context}]}. Use voice_context=presencial só com evidência "
        "de conversa em pessoa, midia para voz de jogo/cutscene/vídeo de react, ou incerto quando não for possível "
        "distinguir. Cada linha contém início, fim, atividade do chat [mensagens, reações, pico] e falas rotuladas. "
        "O material a seguir é dado editorial."
    )

    def prompt(window: Window) -> str:
        return _mapping_prompt(instructions, {
            "janelas": [window], "tema": theme[:300], "linha_do_tempo": _timeline(speech, chat, *window, 24, 48),
        })

    batches = list(_bounded_batches((chunk for window in coverage for chunk in _windows(window)), prompt))
    phases: list[Phase] = []
    for index, (window, message) in enumerate(batches):
        progress(0.35 * index / len(batches), f"Mapeando fases: lote {index + 1}/{len(batches)}")
        result = cached_request(router, "mapping", PhaseMap, message, cache, budget=budget)
        for phase in _partition(result, [window]):
            previous = phases[-1] if phases else None
            if (previous is not None and previous.end == phase.start
                    and previous.name.casefold() == phase.name.casefold()
                    and previous.voice_context == phase.voice_context):
                previous.end = phase.end
            else:
                phases.append(phase)
    return phases


def _phase_moments(router: LLMRouter, phase: Phase, quota: int, speech: list, chat: ReplayIndex,
                   signals: list[Signal], examples: list[dict], cache: Path,
                   budget: Callable[[float], float] | None) -> list[tuple[float, Moment]]:
    anchors = sorted((signal for signal in signals if phase.start <= signal.anchor < phase.end),
                     key=lambda signal: signal.strength, reverse=True)
    duration = phase.end - phase.start
    request_quota = min(quota, ceil(duration / CANDIDATE_PEAK_SPACING))

    def prompt(window: Window) -> str:
        left, right = window
        target = min(MOMENTS_PER_REQUEST, max(1, ceil(request_quota * (right - left) / duration)))
        local_signals = [signal for signal in anchors if left <= signal.anchor < right][:24]
        return _mapping_prompt(
            f"Selecione até {target} momentos principais e até três reservas desta janela da fase. "
            "Priorize arcos com desfecho, varie os assuntos e diferencie o streamer do jogo. "
            "Retorne JSON {moments:[{peak,payoff_end,title,summary,narrative,kind}]}. Kind: fala, acao, reacao ou outro. "
            "Use fala se o mérito central for o diálogo/comentário. Use segundos absolutos e nota narrativa 0–1. "
            "Peak é o acontecimento, payoff_end é o fim da reação. Cenas rotineiras sem resultado não valem. Dados:",
            {"fase": phase.model_dump(), "janela": window, "preferências": examples,
             "atividade_e_falas": _timeline(speech, chat, left, right, 24, 62),
             "sinais": [[signal.anchor, signal.strength, signal.kind] for signal in local_signals]},
        )

    proposals: list[tuple[float, Moment]] = []
    if request_quota:
        windows = _windows((phase.start, phase.end), ceil(request_quota / MOMENTS_PER_REQUEST))
        for window, message in _bounded_batches(windows, prompt):
            response = cached_request(router, "mapping", Moments, message, cache, budget=budget)
            for moment in response.moments:
                if window[0] <= moment.peak < window[1]:
                    proposals.append((moment.narrative + 1, moment))
                else:
                    logger.info("Editorial | descarte | fase={} | {:.3f}–{:.3f}s | nota={:.2f} | etapa=fases | "
                                "motivo=auge fora do lote de análise",
                                phase.name, moment.peak, moment.payoff_end, moment.narrative * 100)

    # Reservas ancoradas em comunidade ou fala real só avançam após triagem visual.
    rows = _timeline(speech, chat, phase.start, phase.end, max(40, quota * 2), 65)
    for start, end, activity, speeches in rows:
        anchor = next((signal for signal in anchors if start <= signal.anchor < end), None)
        if not speeches and anchor is None:
            continue
        peak = anchor.anchor if anchor is not None else float(max(speeches, key=lambda speech: len(speech[3]))[0])
        excerpt = " ".join(str(speech[3]) for speech in speeches)[:250]
        narrative = min(.60, .25 + len(excerpt) / 1100 + .03 * activity[1])
        proposals.append((narrative, Moment(peak=peak, payoff_end=min(phase.end, peak + 22),
                          title=f"{phase.name} · {clock_text(peak)}", narrative=narrative,
                          summary=excerpt or "Momento destacado pela comunidade.",
                          kind="fala" if anchor is None else "outro")))
    return proposals


def map_candidates(router: LLMRouter, transcript: list[list[float | str]], chat: ReplayIndex,
                   signals: list[Signal], coverage: list[Window], history: History, cache: Path, *,
                   budget: Callable[[float], float] | None, progress: Callable[[float, str], None],
                   theme: str = "", source_transcript: Transcript | None = None,
                   speaker_evidence: Speakers | None = None) -> list[Candidate]:
    if not coverage:
        return []
    right = coverage[-1][1]
    examples = [entry.model_dump(include={"title", "phase", "approved", "tags", "features"}, mode="json")
                for entry in history.choices[-8:]]
    phases = _map_phases(router, transcript, chat, coverage, theme, cache, budget, progress)
    output: list[Candidate] = []
    limit = candidate_limit(sum(end - start for start, end in coverage))
    quotas = phase_quotas(phases, limit)
    pools: list[list[tuple[float, Candidate]]] = []
    pauses = _boundaries(source_transcript, right) if source_transcript is not None else None
    labeled = []
    for index, (phase, quota) in enumerate(zip(phases, quotas)):
        progress(0.35 + 0.65 * index / len(phases), phase.name)
        speech = (speaker_evidence.linked(source_transcript, context=phase.voice_context, window=(phase.start, phase.end))
                  if speaker_evidence is not None and source_transcript is not None else transcript)
        if speaker_evidence is not None and source_transcript is not None:
            labeled.extend(speech)
        proposals = _phase_moments(router, phase, quota, speech, chat, signals, examples, cache, budget)
        pool = []
        # A margem pode cruzar mudanças de assunto, dentro de uma janela solicitada.
        window = next(((a, b) for a, b in coverage if a <= phase.start < b), (phase.start, phase.end))
        for score, moment in proposals:
            if not phase.start <= moment.peak <= phase.end or not moment.peak <= moment.payoff_end <= window[1]:
                logger.info("Editorial | descarte | fase={} | {:.3f}–{:.3f}s | nota={:.2f} | etapa=fases | "
                            "motivo=auge ou desfecho fora da fase/janela",
                            phase.name, moment.peak, moment.payoff_end, moment.narrative * 100)
                continue
            # A prévia contém contexto para o olheiro. As bordas finais são fechadas de novo
            # com o desfecho observado e permanecem dentro da cobertura da prévia.
            start = max(window[0], moment.peak - 19)
            end = min(window[1], max(moment.payoff_end + 9, start + 85), start + 95)
            candidate_id = sha256(f"{start:.3f}|{end:.3f}".encode()).hexdigest()[:12]
            candidate = Candidate(**moment.model_dump(), id=candidate_id, phase=phase.name, start=start, end=end,
                                  voice_context=phase.voice_context, voice_window=(phase.start, phase.end))
            if not (end - start >= 20 and start <= moment.peak <= moment.payoff_end <= end):
                discard(candidate, "fases", "janela insuficiente para conter o acontecimento")
            elif source_transcript is not None and not natural_window(
                source_transcript, start, end, moment.peak, moment.payoff_end, anchors=pauses,
            ):
                discard(candidate, "fases", "sem bordas naturais na prévia")
            elif (speaker_evidence is not None and candidate.kind == "fala" and
                  speaker_evidence.label(candidate.peak, candidate.payoff_end, phase.voice_context) == "JOGO_MIDIA"
                  and speaker_evidence.label(candidate.start, candidate.end, phase.voice_context) != "STREAMER"
                  and not any(turn.end > candidate.peak and turn.start < candidate.end and turn.speaker == "STREAMER"
                              for turn in speaker_evidence.turns)):
                discard(candidate, "voz", "fala de jogo/mídia sem reação vocal identificada do streamer",
                        candidate.narrative * 100)
            else:
                pool.append((score, candidate))
        pools.append(sorted(pool, key=lambda item: item[0], reverse=True))

    def consume(pool: list[tuple[float, Candidate]], quota: int) -> None:
        for _, candidate in pool:
            if quota <= 0 or len(output) >= limit:
                return
            if all(abs(candidate.peak - chosen.peak) >= CANDIDATE_PEAK_SPACING for chosen in output):
                output.append(candidate)
                quota -= 1

    for pool, quota in zip(pools, quotas):
        consume(pool, quota)
    consume(sorted((item for pool in pools for item in pool), key=lambda item: item[0], reverse=True),
            limit - len(output))
    chosen = {candidate.id for candidate in output}
    discarded = set()
    for pool in pools:
        for _, candidate in pool:
            if candidate.id not in chosen and candidate.id not in discarded:
                reason = ("proximidade de outro candidato" if any(
                    abs(candidate.peak - selected.peak) < CANDIDATE_PEAK_SPACING for selected in output
                ) else "cota de prévias atingida")
                discard(candidate, "fases", reason, candidate.narrative * 100)
                discarded.add(candidate.id)
    if speaker_evidence is not None and source_transcript is not None:
        # Cada segmento tem um rótulo persistido, inclusive os trechos sem fase atribuída.
        by_span = {(start, end): label for start, end, label, _ in labeled}
        labels = [(start, end, by_span.get((start, end), label))
                  for start, end, label, _ in transcript]
        counts = Counter(label for _, _, label in labels)
        logger.info("Locutores | referência={} | motor={} | {}", speaker_evidence.reference, speaker_evidence.backend,
                    " · ".join(f"[{label}]={counts[f'[{label}]']}" for label in VOICE_LABELS))
        atomic_write_text(cache / "speaker-labels.json", json.dumps(labels, ensure_ascii=False))
    progress(1.0, f"{len(output)} candidatos em {len(phases)} fases")
    return output
