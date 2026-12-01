"""Revisa as exportações do Cadim no chat Telegram autorizado."""

import json
import re
import subprocess
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from typing import Literal
from uuid import UUID

import httpx
from filelock import FileLock, Timeout
from loguru import logger
from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from src.crawler.curation_media import MediaTools
from src.editor.curated_processing import CuratedExport, RevisionRequest, relative_adjustment, revise_clip
from src.intelligence.curator import CURRENT_EDITORIAL_VERSIONS
from src.intelligence.scoring import Feedback
from src.uploader.browser_uploader import UploadError
from src.uploader.scheduler import (DESTINATIONS, ReadyClip, ScheduleStats, UploadRecord, UploadStore,
                                    ready_clips, run_stage_four)
from src.utils.atomic_files import atomic_write_text
from src.utils.config import AppConfig, ChannelsConfig, EnvironmentConfig, load_configuration
from src.utils.cost_policy import require
from src.utils.execution_lock import PipelineBusy, pipeline_execution
from src.utils.paths import STATE_DIR
from src.utils.processes import run_bounded
from src.utils.provider_conflicts import log_conflict

VIDEO_LIMIT = 50_000_000
PREVIEW_TARGET = 8_000_000
BATCH_SIZE = 3
LOCK_NAME = "telegram_review.lock"
STATE_NAME = "telegram_review.json"
ReviewAction = Literal["approve", "reserve", "reject"]
REVIEW_MARKER = re.compile(r"(?:^|\n)Cadim revisão ([0-9a-f]{32})(?:\n|$)")
REVIEW_BUTTONS = {"inline_keyboard": [[{"text": "Aprovar", "callback_data": "approve"},
                                       {"text": "Reservar", "callback_data": "reserve"},
                                       {"text": "Rejeitar", "callback_data": "reject"}]]}


class TelegramError(RuntimeError):
    """Falha de transporte ou resposta do bot."""


class TelegramConflict(TelegramError):
    def __init__(self, operation: str, category: str) -> None:
        self.category = category
        explanations = {
            "webhook_active": "O bot tem webhook ativo. Desative-o na integração que o cadastrou antes de ligar a leitura por polling.",
            "other_polling": "Outro processo está lendo esse bot. Mantenha um único consumidor para esse token.",
            "request_conflict": "O Telegram retornou um conflito sem uma causa reconhecida. Confira o log.",
        }
        log_conflict("telegram", operation, category)
        super().__init__(explanations[category])


class TelegramRetry(TelegramError):
    def __init__(self, message: str, *, retry_after: float = 0) -> None:
        self.retry_after = retry_after
        super().__init__(message)


class DeliveryUncertain(TelegramError):
    """O envio pode ter chegado ao chat sem confirmação do Telegram."""


class Delivery(BaseModel):
    clip_id: str
    render_id: UUID
    chat_id: str | None = None


class PendingDecision(BaseModel):
    render_id: UUID
    action: ReviewAction
    reason: str
    requested_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))


class PendingRevision(BaseModel):
    render_id: UUID
    request: RevisionRequest
    message_id: int


class ReviewState(BaseModel):
    started_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    offset: int = 0
    deliveries: dict[int, Delivery] = Field(default_factory=dict)
    rejection_prompts: dict[int, int] = Field(default_factory=dict)
    reported_batch: str = ""
    previews_requested: int = Field(default=0, ge=0, le=BATCH_SIZE)
    preview_batch: list[Delivery] = Field(default_factory=list, max_length=BATCH_SIZE)
    sending_preview: Delivery | None = None
    uncertain_previews: set[UUID] = Field(default_factory=set)
    preview_retry_at: dict[UUID, AwareDatetime] = Field(default_factory=dict)
    video_rate_limit_until: AwareDatetime | None = None
    publication_queue: list[str] = Field(default_factory=list)
    pending_decisions: dict[str, PendingDecision] = Field(default_factory=dict)
    pending_revisions: dict[str, PendingRevision] = Field(default_factory=dict)


def load_review_state(directory: Path = STATE_DIR) -> ReviewState:
    try:
        return ReviewState.model_validate_json((directory / STATE_NAME).read_bytes())
    except FileNotFoundError:
        return ReviewState()


class UserId(BaseModel):
    id: int


class MessageId(BaseModel):
    message_id: int
    caption: str = ""
    sender: UserId | None = Field(default=None, validation_alias="from")


class Chat(BaseModel):
    id: int
    type: str = "private"


class Message(BaseModel):
    chat: Chat
    text: str = ""
    reply_to_message: MessageId | None = None


class CallbackMessage(MessageId):
    chat: Chat


class Callback(BaseModel):
    id: str
    message: CallbackMessage | None = None
    data: str = ""


class Update(BaseModel):
    update_id: int
    message: Message | None = None
    callback_query: Callback | None = None


def _request(client: httpx.Client, url: str, method: str, **kwargs):
    require("telegram", "standard")
    if any((kwargs.get(field) or {}).get("allow_paid_broadcast") for field in ("data", "json", "params")):
        raise TelegramError("R$0 | envio pago do Telegram bloqueado.")
    try:
        response = client.post(f"{url}/{method}", **kwargs)
        try:
            data = response.json()
        except ValueError:
            data = {}
        if not response.is_success or not isinstance(data, dict) or data.get("ok") is not True:
            status = data.get("error_code", response.status_code) if isinstance(data, dict) else response.status_code
            if status == 409:
                description = data.get("description", "") if isinstance(data, dict) else ""
                description = description.casefold() if isinstance(description, str) else ""
                category = "request_conflict"
                if method == "getUpdates":
                    if "webhook" in description:
                        category = "webhook_active"
                    elif "other getupdates" in description or "one bot instance" in description:
                        category = "other_polling"
                raise TelegramConflict(method, category)
            if status == 429:
                parameters = data.get("parameters") if isinstance(data, dict) else {}
                delay = parameters.get("retry_after", 0) if isinstance(parameters, dict) else 0
                delay = delay if isinstance(delay, (int, float)) and isfinite(delay) and delay > 0 else 0
                raise TelegramRetry(f"{method} retornou HTTP 429. O Telegram limitou temporariamente as chamadas.",
                                    retry_after=delay)
            if method == "getUpdates" and isinstance(status, int) and status >= 500:
                raise TelegramRetry(f"{method} retornou HTTP {status}.")
            if method == "sendVideo" and isinstance(status, int) and (200 <= status < 300 or status >= 500):
                raise DeliveryUncertain(f"sendVideo sem confirmação (HTTP {status}).")
            if status == 400 and method == "answerCallbackQuery" and isinstance(data, dict):
                message = str(data.get("description", "")).casefold()
                if "query is too old" in message or "query id is invalid" in message:
                    logger.info("Telegram | confirmação visual expirada. Conferindo o comando salvo.")
                    return None
            detail = {
                400: "Confira o Chat ID e envie /start no chat privado do bot.",
                401: "Token inválido.",
                403: "O bot não tem acesso a este chat.",
            }.get(status, "")
            raise TelegramError(f"{method} retornou HTTP {status}. {detail}".strip())
        return data["result"]
    except (httpx.HTTPError, ValueError, KeyError) as error:
        if method == "getUpdates":
            raise TelegramRetry(f"{method} falhou ({type(error).__name__}).") from None
        if method == "sendVideo":
            raise DeliveryUncertain(f"sendVideo sem confirmação ({type(error).__name__}).") from None
        raise TelegramError(f"{method} falhou ({type(error).__name__}).") from None


class TelegramReview:
    def __init__(self, config: AppConfig, channels: ChannelsConfig, environment: EnvironmentConfig,
                 client: httpx.Client, *, directory: Path = STATE_DIR, cloud: bool = False) -> None:
        if not environment.telegram_bot_token or not environment.telegram_chat_id:
            raise ValueError("Informe o token do bot e o Chat ID em Configurações.")
        self.config = config
        self.channels = channels
        self.chat_id = environment.telegram_chat_id
        self.client = client
        self.url = f"https://api.telegram.org/bot{environment.telegram_bot_token.get_secret_value()}"
        self.directory = directory
        self.path = directory / STATE_NAME
        self._bot_id: int | None = None
        self._closed = False
        self.state = ReviewState()
        self.store = UploadStore(directory / "scheduled_clips.json")
        self._preview_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="telegram-preview")
        self._preview: tuple[Delivery, Future[int]] | None = None
        self._revision_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="telegram-revision")
        self._revision: tuple[str, Future[str]] | None = None
        self._revision_retry_at = 0.0
        self._publication_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="telegram-publication")
        self._publication: Future[ScheduleStats] | None = None
        self._publication_retry_at = 0.0
        self.generation = None
        if cloud:
            from src.uploader.telegram_generation import TelegramGeneration

            self.generation = TelegramGeneration(
                directory, channels, ready=bool(environment.openrouter_api_keys or environment.ollama_local_enabled),
            )

    def _api(self, method: str, **kwargs):
        return _request(self.client, self.url, method, **kwargs)

    def _reply(self, text: str, *, message_id: int | None = None) -> None:
        payload = {"chat_id": self.chat_id, "text": text}
        if message_id is not None:
            payload["reply_parameters"] = {"message_id": message_id, "allow_sending_without_reply": True}
        self._api("sendMessage", json=payload, timeout=8)

    def _save(self) -> None:
        atomic_write_text(self.path, self.state.model_dump_json())

    def _catalog(self) -> dict[str, ReadyClip]:
        return {clip.metadata.clip_id: clip for clip in ready_clips()
                if isinstance(clip.metadata, CuratedExport) and clip.metadata.editorial_version in CURRENT_EDITORIAL_VERSIONS}

    def _has_decision(self, clip: ReadyClip, records: dict[str, UploadRecord] | None = None) -> bool:
        if records is None:
            records = self.store.records()
        return any(record.status != "review" and not clip.approval_stale(record)
                   for platform in DESTINATIONS if (record := records.get(clip.record(platform, "review").key)))

    def _send_clip(self, clip: ReadyClip) -> int:
        meta = clip.metadata
        source = meta.community_clip
        origin = f"{source.label}\n{source.url}" if source else f"Curadoria Cadim · nota {clip.score:g}/100"
        caption = (f"{clip.publication_title}\n{origin}\n{meta.hook_phrase}\n\n"
                   "Use os botões ou responda com /aprovar motivo, /reservar, /rejeitar motivo, /gancho novo texto, "
                   "/legenda novo texto ou /corte +3 -2 (mudança em segundos no início e no fim).")
        caption = f"{caption[:960]}\nCadim revisão {meta.render_id.hex}"
        with TemporaryDirectory(prefix="telegram-", dir=self.directory) as scratch:
            media = clip.media
            if media.stat().st_size >= PREVIEW_TARGET:
                target = Path(scratch) / "previa.mp4"
                ffmpeg = MediaTools.resolve(self.config.runtime.ffmpeg_location).ffmpeg
                run_bounded([
                    str(ffmpeg), "-nostdin", "-v", "error", "-i", str(media), "-vf", "scale=-2:720",
                    "-c:v", "libx264", "-preset", "veryfast", "-threads", "2",
                    "-b:v", "650k", "-maxrate", "750k", "-bufsize", "1500k",
                    "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", str(target),
                ], cwd=Path(scratch), timeout=180, capture=True)
                media = target
            if media.stat().st_size >= VIDEO_LIMIT:
                raise TelegramError("O vídeo excede o tamanho permitido pelo Telegram.")
            with media.open("rb") as stream:
                result = self._api("sendVideo", data={"chat_id": self.chat_id, "caption": caption,
                                                    "supports_streaming": "true", "reply_markup": json.dumps(REVIEW_BUTTONS)},
                                   files={"video": ("cadim.mp4", stream, "video/mp4")},
                                   timeout=httpx.Timeout(45, connect=10))
        try:
            return MessageId.model_validate(result).message_id
        except ValidationError:
            raise DeliveryUncertain("sendVideo confirmou a chamada sem devolver o ID da mensagem.") from None

    def _pending_previews(self, catalog: dict[str, ReadyClip], *, include_older: bool) -> list[ReadyClip]:
        sent = {delivery.render_id for delivery in self.state.deliveries.values()
                if delivery.chat_id in {None, self.chat_id}} | self.state.uncertain_previews
        records = self.store.records()
        def order(item: ReadyClip) -> tuple[bool, float]:
            source = item.metadata.community_clip
            return (source is None, -source.views if source else -item.score)

        return [clip for clip in sorted(catalog.values(), key=order)
                if (include_older or clip.metadata.rendered_at >= self.state.started_at)
                and clip.metadata.render_id not in sent and not self._has_decision(clip, records)]

    def _remove_from_batch(self, delivery: Delivery) -> None:
        if delivery in self.state.preview_batch:
            self.state.preview_batch.remove(delivery)
            self.state.previews_requested = min(self.state.previews_requested, len(self.state.preview_batch))

    def _record_delivery(self, message_id: int, delivery: Delivery) -> None:
        self.state.deliveries[message_id] = delivery
        self.state.uncertain_previews.discard(delivery.render_id)
        self.state.preview_retry_at.pop(delivery.render_id, None)
        self._remove_from_batch(delivery)
        self._save()

    def _finish_preview(self) -> None:
        if self._preview is None:
            return
        delivery, future = self._preview
        if not future.done():
            return
        self._preview = None
        self.state.sending_preview = None
        if future.cancelled():
            self._save()
            return
        try:
            message_id = future.result()
        except DeliveryUncertain as error:
            if delivery not in self.state.deliveries.values():
                self.state.uncertain_previews.add(delivery.render_id)
                self._remove_from_batch(delivery)
                logger.warning("Telegram | clipe {} | {} | confira o chat antes de usar /reenviar", delivery.clip_id, error)
            self._save()
            return
        except (TelegramError, OSError, subprocess.SubprocessError, ValueError) as error:
            wait = max(60, error.retry_after) if isinstance(error, TelegramRetry) else 60
            self.state.preview_retry_at[delivery.render_id] = datetime.now(UTC) + timedelta(seconds=min(wait, 86400))
            if isinstance(error, TelegramRetry):
                self.state.video_rate_limit_until = self.state.preview_retry_at[delivery.render_id]
            self._save()
            detail = str(error) if isinstance(error, TelegramError) else type(error).__name__
            logger.warning("Telegram | clipe {} | envio da prévia adiado · {}", delivery.clip_id, detail)
            return
        self._record_delivery(message_id, delivery)
        logger.info("Telegram | clipe {} | prévia entregue", delivery.clip_id)

    def _delivery(self, clip: ReadyClip) -> Delivery:
        return Delivery(clip_id=clip.metadata.clip_id, render_id=clip.metadata.render_id, chat_id=self.chat_id)

    def _start_preview(self, catalog: dict[str, ReadyClip]) -> None:
        if self._preview is not None:
            return
        pending = self._pending_previews(catalog, include_older=bool(self.state.previews_requested))
        by_render = {clip.metadata.render_id: clip for clip in pending}
        previous = self.state.preview_batch.copy()
        manual = self.state.previews_requested
        for delivery in previous:
            if delivery.render_id not in by_render or delivery.chat_id not in {None, self.chat_id}:
                self._remove_from_batch(delivery)
        now = datetime.now(UTC)
        eligible = [self._delivery(clip) for clip in pending
                    if self.state.preview_retry_at.get(clip.metadata.render_id, now) <= now]
        if not self.state.preview_batch:
            self.state.preview_batch = eligible[:self.state.previews_requested or BATCH_SIZE]
        if not pending:
            self.state.previews_requested = 0
        if self.state.preview_batch != previous or self.state.previews_requested != manual:
            self._save()
        if self.state.video_rate_limit_until and now < self.state.video_rate_limit_until:
            return
        for delivery in self.state.preview_batch:
            if delivery not in eligible:
                continue
            self.state.sending_preview = delivery
            self._save()
            logger.info("Telegram | clipe {} | preparando e enviando prévia", delivery.clip_id)
            self._preview = (delivery, self._preview_pool.submit(self._send_clip, by_render[delivery.render_id]))
            break

    def _request_previews(self, catalog: dict[str, ReadyClip]) -> None:
        pending = self._pending_previews(catalog, include_older=True)
        if not pending:
            doubtful = sum(clip.metadata.render_id in self.state.uncertain_previews for clip in catalog.values())
            self._reply(f"{doubtful} prévia(s) sem confirmação. Confira o chat e use /reenviar se estiverem ausentes."
                        if doubtful else "Nenhuma prévia nova na fila. Os clipes já enviados continuam nas mensagens anteriores.")
        elif self.state.preview_batch or self.state.previews_requested:
            remaining = len(self.state.preview_batch) or self.state.previews_requested
            self._reply(f"Ainda tenho {remaining} prévia(s) deste pedido na fila.")
        else:
            self.state.preview_batch = [self._delivery(clip) for clip in pending[:BATCH_SIZE]]
            self.state.previews_requested = len(self.state.preview_batch)
            self._save()
            self._reply(f"Vou enviar {self.state.previews_requested} prévia(s). Você pode continuar usando o bot.")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._revision_pool.shutdown(wait=True, cancel_futures=True)
        self._publication_pool.shutdown(wait=True, cancel_futures=True)
        self._preview_pool.shutdown(wait=True, cancel_futures=True)
        self._finish_preview()
        if self.generation:
            self.generation.close()

    def _pending_clip(self, message_id: int, catalog: dict[str, ReadyClip], *, approving: bool = False,
                      envelope: MessageId | None = None) -> ReadyClip | None:
        delivery = self.state.deliveries.get(message_id)
        if delivery and delivery.chat_id not in {None, self.chat_id}:
            delivery = None
        if delivery is None and envelope and envelope.sender and envelope.sender.id == self._bot_id:
            markers = REVIEW_MARKER.findall(envelope.caption)
            if markers:
                revision = UUID(hex=markers[-1])
                matches = [clip for clip in catalog.values() if clip.metadata.render_id == revision]
                if len(matches) == 1:
                    delivery = self._delivery(matches[0])
                    self._record_delivery(message_id, delivery)
        if delivery is None:
            self._reply("Responda à mensagem da prévia desse clipe. Use /pendentes para buscar prévias.")
            return None
        clip = catalog.get(delivery.clip_id)
        if (clip is None or clip.metadata.render_id != delivery.render_id
                or (not approving and self._has_decision(clip))):
            self._reply("Essa versão já foi revisada ou substituída.")
            return None
        return clip

    def _decide(self, clip: ReadyClip, *, action: ReviewAction, reason: str) -> bool:
        clip_id = clip.metadata.clip_id
        if clip_id in self.state.pending_revisions:
            self._reply("Este clipe está em revisão. Aguarde a nova prévia para decidir.")
            return False
        if action == "approve" and clip_id in self.state.publication_queue:
            self._reply("Esse clipe já está na fila de agendamento.")
            return False
        if clip_id in self.state.pending_decisions:
            self._reply("Já recebi uma decisão para este clipe. Aviso você quando ela for aplicada.")
            return False
        self.state.pending_decisions[clip_id] = PendingDecision(render_id=clip.metadata.render_id, action=action,
                                                               reason=reason.strip()[:1500])
        self._save()
        result = self._apply_pending_decision(clip_id, clip)
        if result is None:
            logger.info("Telegram | clipe {} | decisão {} na fila, aguardando o agendador", clip_id, action)
        self._reply(result or "Decisão recebida. Vou aplicar automaticamente assim que o agendador liberar.")
        return True

    def _record_decision(self, clip: ReadyClip, decision: PendingDecision) -> str:
        action = decision.action
        approved = action != "reject"
        feedback = Feedback(clip_id=clip.metadata.clip_id, title=clip.metadata.title[:140],
                            phase=clip.metadata.phase, approved=approved, observation=decision.reason,
                            features=clip.metadata.features, at=decision.requested_at)
        platforms = list(self.config.publishing.platforms) if approved else list(DESTINATIONS)
        if not platforms:
            return "Selecione ao menos uma plataforma na configuração de publicação."
        queue = "estoque_reserva" if action == "reserve" else "prioridade"
        records = self.store.records()
        has_decision = self._has_decision(clip, records)
        if action == "approve":
            platforms = [platform for platform in platforms
                         if (record := records.get(clip.record(platform, "review").key)) is None
                         or record.status in {"review", "approved"}]
            if not platforms:
                return "Esse clipe já saiu da fila de aprovação. Confira o status na aba Aprovação do Cadim."
            if not decision.reason and has_decision:
                feedback = None
        elif has_decision:
            return "Essa versão já foi revisada. Confira o status na aba Aprovação do Cadim."
        self.store.review_clip(clip, platforms, "approved" if approved else "discarded",
                               queue=queue, feedback=feedback)
        if action == "approve":
            self.state.publication_queue.append(clip.metadata.clip_id)
            return "Aprovado. Vou tentar agendar este clipe no próximo horário livre."
        return "Guardado na reserva." if action == "reserve" else "Rejeição registrada."

    def _apply_pending_decision(self, clip_id: str, clip: ReadyClip | None) -> str | None:
        decision = self.state.pending_decisions[clip_id]
        if clip is None or clip.metadata.render_id != decision.render_id:
            result = "A prévia foi substituída ou removida enquanto aguardava. Revise a versão atual do clipe."
        else:
            try:
                result = self._record_decision(clip, decision)
            except Timeout:
                return None
            except ValueError:
                result = "Não foi possível aplicar a decisão. Confira o status do clipe na aba Aprovação do Cadim."
        self.state.pending_decisions.pop(clip_id)
        self._save()
        return result

    def _advance_publication(self, catalog: dict[str, ReadyClip]) -> None:
        if not self.state.publication_queue:
            return
        clip_id = self.state.publication_queue[0]
        if self._publication is None:
            if monotonic() >= self._publication_retry_at:
                self._publication = self._publication_pool.submit(_schedule_approved_clip, clip_id)
            return
        if not self._publication.done():
            return
        future, self._publication = self._publication, None
        try:
            stats = future.result()
        except Timeout:
            self._publication_retry_at = monotonic() + 15
            return
        except (OSError, ValueError, UploadError) as error:
            logger.warning("Telegram | clipe {} | agendamento interrompido ({})", clip_id, type(error).__name__)
            lines = ["Agendamento interrompido. Confira o status na aba Aprovação antes de tentar novamente."]
        else:
            lines = publication_lines(stats)
            if stats.deferred:
                lines.append("A fila da plataforma está cheia ou sem vaga disponível. A aprovação foi mantida.")
            if stats.blocked and not stats.issues:
                lines.append("Há envio pendente de conferência. Verifique a aba Aprovação do Cadim.")
            if not lines:
                lines.append("Nenhum novo agendamento. Confira o status na aba Aprovação do Cadim.")
        self.state.publication_queue.pop(0)
        self._save()
        title = catalog[clip_id].publication_title if clip_id in catalog else clip_id
        self._reply("\n".join([title, *lines])[:4000])

    def _respond_callback(self, callback: Callback, catalog: dict[str, ReadyClip]) -> None:
        if not callback.message or str(callback.message.chat.id) != self.chat_id:
            return
        self._api("answerCallbackQuery", json={"callback_query_id": callback.id}, timeout=5)
        message_id = callback.message.message_id
        if callback.data not in {"approve", "reserve", "reject"}:
            return
        if (clip := self._pending_clip(message_id, catalog, approving=callback.data == "approve",
                                       envelope=callback.message)) is None:
            return
        if callback.data == "approve":
            self._decide(clip, action="approve", reason="")
        elif callback.data == "reserve":
            self._decide(clip, action="reserve", reason="")
        elif callback.data == "reject":
            if clip.metadata.clip_id in self.state.pending_revisions:
                self._reply("Este clipe está em revisão. Aguarde a nova prévia para decidir.")
                return
            prompt = self._api("sendMessage", json={
                "chat_id": self.chat_id,
                "text": "Qual é o motivo da rejeição? Responda a esta mensagem ou envie /pular.",
                "reply_parameters": {"message_id": message_id},
                "reply_markup": {"force_reply": True},
            }, timeout=8)
            self.state.rejection_prompts[MessageId.model_validate(prompt).message_id] = message_id
            self._save()

    def _revise(self, clip_id: str, work: PendingRevision) -> str:
        with pipeline_execution("Revisão pelo Telegram", None, state_dir=self.directory):
            current = self._catalog().get(clip_id)
            if (current is None or current.metadata.render_id != work.render_id or self._has_decision(current)):
                return "A prévia foi substituída, removida ou já revisada. Confira a versão atual do clipe."
            pending = revise_clip(work.request, self.config, self.channels)
        return ("Revisão aplicada. A nova versão será enviada."
                if not pending else "Ajuste salvo. A renderização ficou pendente no painel.")

    def _advance_revision(self) -> None:
        if self._revision is None:
            if self.state.pending_revisions and monotonic() >= self._revision_retry_at:
                clip_id, work = next(iter(self.state.pending_revisions.items()))
                self._revision = clip_id, self._revision_pool.submit(self._revise, clip_id, work)
            return
        clip_id, future = self._revision
        if not future.done():
            return
        self._revision = None
        try:
            result = future.result()
        except (PipelineBusy, Timeout):
            self._revision_retry_at = monotonic() + 5
            return
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            logger.warning("Telegram | clipe {} | revisão interrompida ({})", clip_id, type(error).__name__)
            result = "Não foi possível aplicar o ajuste. Confira o texto e a margem do corte no painel."
        work = self.state.pending_revisions.pop(clip_id)
        self._save()
        self._reply(result, message_id=work.message_id)

    def _generation_command(self, command: str, detail: str, *, update_id: int | None = None) -> bool:
        if self.generation is None or command not in {"/canais", "/gerar", "/status", "/retomar"}:
            return False
        if command == "/canais" or (command == "/gerar" and not detail.strip()):
            channels = [f"{index}. {channel.name} · {channel.platform}"
                        for index, channel in enumerate(self.generation.channels.values(), 1)]
            self._reply(("Canais ativos\n" + "\n".join(channels)
                         + "\n\nEnvie /gerar 1 2 para os VODs mais recentes de dois canais.")[:4000]
                        if channels else "Nenhum canal ativo no servidor. Confira canais.yaml.")
        elif command == "/gerar":
            try:
                selection = [int(part) for part in detail.split()]
            except ValueError:
                self._reply("Use os números de /canais. Exemplo: /gerar 1 2.")
            else:
                self._reply(self.generation.submit(selection, request_id=update_id))
        elif command == "/retomar":
            self._reply(self.generation.resume())
        else:
            batch = self.generation.load()
            self._reply(batch.summary() if batch else "Nenhum lote enviado. Digite /canais para começar.")
        return True

    def _respond(self, message: Message, catalog: dict[str, ReadyClip], *, update_id: int | None = None) -> None:
        if str(message.chat.id) != self.chat_id:
            return
        command, _, detail = message.text.strip().partition(" ")
        command = command.split("@", 1)[0].casefold()
        if command == "/start":
            self._reply("Cadim de Live na nuvem. Use /canais, /gerar, /status e /pendentes."
                        if self.generation else
                        "Cadim de Live no PC. Use /pendentes para ver clipes prontos para revisão.")
            return
        if command == "/pendentes":
            logger.info("Telegram | comando /pendentes recebido")
            self._request_previews(catalog)
            return
        if command == "/reenviar":
            missing = self.state.uncertain_previews
            if not missing:
                self._reply("Nenhum envio sem confirmação. Use /pendentes para ver a fila.")
            else:
                missing.clear()
                self._save()
                self._request_previews(catalog)
            return
        if self._generation_command(command, detail, update_id=update_id):
            return
        if command == "/status":
            self._reply(f"Prévias neste lote: {len(self.state.preview_batch)}. "
                        f"Ajustes na fila: {len(self.state.pending_revisions)}. "
                        f"Agendamentos na fila: {len(self.state.publication_queue)}.")
            return
        if not message.reply_to_message:
            return
        message_id = message.reply_to_message.message_id
        if message_id in self.state.rejection_prompts:
            if message.text.strip() and (clip := self._pending_clip(self.state.rejection_prompts[message_id], catalog)):
                if self._decide(clip, action="reject", reason="" if command == "/pular" else message.text):
                    self.state.rejection_prompts.pop(message_id)
            return
        if (clip := self._pending_clip(message_id, catalog, approving=command == "/aprovar",
                                      envelope=message.reply_to_message)) is None:
            return
        if command == "/reservar":
            self._decide(clip, action="reserve", reason=detail)
            return
        if command in {"/aprovar", "/rejeitar"}:
            if not detail.strip():
                self._reply("Responda ao vídeo com o comando seguido do motivo da decisão.")
                return
            self._decide(clip, action="approve" if command == "/aprovar" else "reject", reason=detail)
            return
        if command not in {"/gancho", "/legenda", "/corte"} or not detail.strip():
            self._reply("Use /aprovar motivo, /reservar, /rejeitar motivo, /gancho texto, /legenda texto ou /corte +3 -2.")
            return
        clip_id = clip.metadata.clip_id
        if clip_id in self.state.pending_revisions or clip_id in self.state.pending_decisions:
            self._reply("Já tenho um ajuste ou decisão pendente para essa prévia. Aguarde antes de enviar outro.")
            return
        source = clip.metadata.source
        start_shift, end_shift = map(float, detail.split()) if command == "/corte" else (0.0, 0.0)
        duration = source.end_seconds - source.start_seconds + end_shift - start_shift
        adjustment = relative_adjustment(source, start_shift, duration)
        if clip.metadata.adjustment and clip.metadata.adjustment.layout:
            adjustment = adjustment.model_copy(update={"layout": clip.metadata.adjustment.layout})
        request = RevisionRequest(streamer_slug=source.vod.streamer_slug, vod_id=source.vod.id,
                                  stem=source.clip_stem, adjustment=adjustment,
                                  hook_phrase=detail.strip() if command == "/gancho" else None,
                                  caption=detail.strip() if command == "/legenda" else None)
        self.state.pending_revisions[clip_id] = PendingRevision(
            render_id=clip.metadata.render_id, request=request, message_id=message_id,
        )
        self._save()
        self._reply("Ajuste recebido. Vou renderizar a nova versão em segundo plano.", message_id=message_id)

    def poll(self) -> None:
        if self.generation:
            self.generation.tick()
        updates = self._api("getUpdates", json={"offset": self.state.offset, "timeout": 8,
                                               "allowed_updates": ["message", "callback_query"]}, timeout=15)
        self._finish_preview()
        catalog = self._catalog()
        for update in sorted(map(Update.model_validate, updates), key=lambda item: item.update_id):
            if update.update_id < self.state.offset:
                continue
            if update.message or update.callback_query:
                try:
                    if update.message:
                        self._respond(update.message, catalog, update_id=update.update_id)
                    elif update.callback_query:
                        self._respond_callback(update.callback_query, catalog)
                except (PipelineBusy, Timeout):
                    self._reply("O Cadim está ocupado. Envie o ajuste novamente quando o lote terminar.")
                except (ValueError, OSError, subprocess.SubprocessError):
                    self._reply("Não foi possível aplicar essa resposta. Confira o comando e a margem do corte.")
            self.state.offset = update.update_id + 1
            self._save()
        if self.generation and (batch := self.generation.load()) and batch.terminal:
            report = f"{batch.id}:{batch.attempt}"
            if self.state.reported_batch != report:
                self._reply(batch.summary())
                self.state.reported_batch = report
                self._save()
        for clip_id in list(self.state.pending_decisions):
            clip = catalog.get(clip_id)
            if (result := self._apply_pending_decision(clip_id, clip)) is None:
                break
            self._reply(f"{clip.publication_title if clip else clip_id}\n{result}")
        self._start_preview(catalog)
        self._advance_revision()
        self._advance_publication(catalog)

    def check_connection(self) -> None:
        self._bot_id = UserId.model_validate(self._api("getMe", timeout=15)).id
        chat = Chat.model_validate(self._api("getChat", json={"chat_id": self.chat_id}, timeout=15))
        if str(chat.id) != self.chat_id:
            raise TelegramError("O Telegram retornou outro chat. Confira o Chat ID em Configurações.")

    def run(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        with FileLock(str(self.directory / LOCK_NAME), timeout=0):
            self.check_connection()
            webhook = self._api("getWebhookInfo", timeout=15)
            if isinstance(webhook, dict) and webhook.get("url"):
                raise TelegramConflict("getWebhookInfo", "webhook_active")
            self.state = load_review_state(self.directory)
            if (interrupted := self.state.sending_preview) is not None:
                if interrupted not in self.state.deliveries.values():
                    self.state.uncertain_previews.add(interrupted.render_id)
                    self._remove_from_batch(interrupted)
                    logger.warning("Telegram | clipe {} | envio interrompido. Confira o chat antes de /reenviar.",
                                   interrupted.clip_id)
                self.state.sending_preview = None
            self._save()
            logger.info("Telegram | bot e chat verificados. Aguardando novos cortes e respostas de revisão.")
            try:
                self._poll_forever()
            finally:
                self.close()

    def _poll_forever(self) -> None:
        failures = 0
        conflicts = 0
        while True:
            try:
                self.poll()
            except TelegramConflict as error:
                if error.category != "other_polling":
                    raise
                conflicts += 1
                if conflicts >= 3:
                    raise
                sleep(5 * 2 ** (conflicts - 1))
            except TelegramRetry as error:
                conflicts = 0
                failures += 1
                wait = max(error.retry_after, min(60, 5 * 2 ** min(failures - 1, 4)))
                logger.warning("Telegram | {} | nova tentativa em {:.0f}s", error, wait)
                sleep(wait)
            except (TelegramError, OSError, subprocess.SubprocessError, ValueError) as error:
                conflicts = 0
                detail = str(error) if isinstance(error, TelegramError) else type(error).__name__
                logger.warning("Telegram | revisão adiada · {}", detail)
                sleep(15)
            else:
                failures = 0
                conflicts = 0


def _schedule_approved_clip(clip_id: str) -> ScheduleStats:
    config, _, environment = load_configuration()
    return run_stage_four(config, priority_only=True, clip_id=clip_id, environment=environment)


def run_telegram_review(config: AppConfig, channels: ChannelsConfig, environment: EnvironmentConfig, *,
                        cloud: bool = False, check: bool = False) -> int:
    if not environment.telegram_bot_token or not environment.telegram_chat_id:
        logger.warning("Telegram | informe o token do bot e o Chat ID em Configurações.")
        return 1
    try:
        with httpx.Client(timeout=90) as client:
            reviewer = TelegramReview(config, channels, environment, client, cloud=cloud)
            try:
                if check:
                    reviewer.check_connection()
                    logger.success("Telegram | token e Chat ID confirmados.")
                else:
                    reviewer.run()
            finally:
                reviewer.close()
    except KeyboardInterrupt:
        return 0
    except TelegramConflict as error:
        logger.error("Telegram | {}", error)
        return 2
    except TelegramError as error:
        logger.error("Telegram | {} Confira o token e o Chat ID e envie /start na conversa do bot.", error)
        return 1
    except (Timeout, ValueError, OSError):
        logger.error("Telegram | confira o token, o Chat ID e se já existe um bot em execução.")
        return 1
    return 0


def identify_telegram_chat(environment: EnvironmentConfig) -> int:
    if not environment.telegram_bot_token:
        logger.error("Telegram | configure TELEGRAM_BOT_TOKEN antes de identificar o chat.")
        return 1
    url = f"https://api.telegram.org/bot{environment.telegram_bot_token.get_secret_value()}"
    try:
        with FileLock(str(STATE_DIR / LOCK_NAME), timeout=0), httpx.Client(timeout=15) as client:
            updates = _request(client, url, "getUpdates", json={"timeout": 0, "allowed_updates": ["message"]})
            chats: set[int] = set()
            for raw in updates:
                message = Update.model_validate(raw).message
                if message and message.chat.type == "private" and message.text.strip().split()[:1] == ["/start"]:
                    chats.add(message.chat.id)
    except Timeout:
        logger.error("Telegram | pare o bot local antes de identificar o Chat ID.")
        return 1
    except (TelegramError, ValueError) as error:
        logger.error("Telegram | {}", error)
        return 1
    if len(chats) != 1:
        logger.error("Telegram | envie /start no chat privado do bot e rode a identificação antes de iniciar o serviço.")
        return 1
    print(f"TELEGRAM_CHAT_ID={chats.pop()}")
    return 0


def publication_lines(stats: ScheduleStats) -> list[str]:
    labels = {"youtube": "YouTube", "tiktok": "TikTok"}
    lines: list[str] = []
    if stats.scheduled:
        lines.append(f"Agendamentos confirmados: {stats.scheduled}.")
    if stats.published:
        lines.append(f"Postagens confirmadas: {stats.published}.")
    if stats.same_day_deferred:
        lines.append(f"Sem vaga hoje para {stats.same_day_deferred} publicação(ões). A aprovação foi mantida.")
    lines.extend(f"{labels[platform]} · {detail}" for platform, detail in stats.issues.items())
    return lines


def notify_publication(environment: EnvironmentConfig, stats: ScheduleStats) -> None:
    token, chat = environment.telegram_bot_token, environment.telegram_chat_id
    lines = publication_lines(stats)
    if not token or not chat or not lines:
        return
    try:
        response = httpx.post(
            f"https://api.telegram.org/bot{token.get_secret_value()}/sendMessage",
            json={"chat_id": chat, "text": "\n".join(["Cadim de Live · Publicação", *lines])}, timeout=10,
        )
        if response.status_code == 409:
            log_conflict("telegram", "sendMessage", "publication_notification_conflict")
        elif not response.is_success or response.json().get("ok") is not True:
            logger.warning("Telegram | o aviso de publicação não foi aceito (HTTP {}).", response.status_code)
    except (httpx.HTTPError, ValueError, AttributeError):
        logger.warning("Telegram | não foi possível enviar o aviso de publicação.")
