"""Revisa as exportações do Cadim no chat Telegram autorizado."""

import json
import subprocess
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from typing import Literal
from uuid import UUID

import httpx
from filelock import FileLock, Timeout
from loguru import logger
from pydantic import AwareDatetime, BaseModel, Field

from src.crawler.curation_media import MediaTools
from src.editor.curated_processing import CuratedExport, RevisionRequest, relative_adjustment, revise_clip
from src.intelligence.curator import CURRENT_EDITORIAL_VERSIONS
from src.intelligence.scoring import Feedback
from src.uploader.browser_uploader import UploadError
from src.uploader.scheduler import (DESTINATIONS, ReadyClip, ScheduleStats, UploadRecord, UploadStore,
                                    ready_clips, run_stage_four)
from src.utils.atomic_files import atomic_write_text
from src.utils.config import AppConfig, ChannelsConfig, EnvironmentConfig, load_configuration
from src.utils.execution_lock import PipelineBusy, pipeline_execution
from src.utils.paths import STATE_DIR
from src.utils.processes import run_bounded

VIDEO_LIMIT = 50_000_000
PREVIEW_TARGET = 8_000_000
BATCH_SIZE = 3
LOCK_NAME = "telegram_review.lock"
STATE_NAME = "telegram_review.json"
ReviewAction = Literal["approve", "reserve", "reject"]
REVIEW_BUTTONS = {"inline_keyboard": [[{"text": "Aprovar", "callback_data": "approve"},
                                       {"text": "Reservar", "callback_data": "reserve"},
                                       {"text": "Rejeitar", "callback_data": "reject"}]]}


class TelegramError(RuntimeError):
    """Falha de transporte ou resposta do bot."""


class Delivery(BaseModel):
    clip_id: str
    render_id: UUID


class PendingDecision(BaseModel):
    render_id: UUID
    action: ReviewAction
    reason: str


class ReviewState(BaseModel):
    started_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    offset: int = 0
    deliveries: dict[int, Delivery] = Field(default_factory=dict)
    rejection_prompts: dict[int, int] = Field(default_factory=dict)
    reported_batch: str = ""
    previews_requested: int = Field(default=0, ge=0, le=BATCH_SIZE)
    publication_queue: list[str] = Field(default_factory=list)
    pending_decisions: dict[str, PendingDecision] = Field(default_factory=dict)


def load_review_state(directory: Path = STATE_DIR) -> ReviewState:
    try:
        return ReviewState.model_validate_json((directory / STATE_NAME).read_bytes())
    except FileNotFoundError:
        return ReviewState()


class MessageId(BaseModel):
    message_id: int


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
    try:
        response = client.post(f"{url}/{method}", **kwargs)
        data = response.json()
        if not response.is_success or not isinstance(data, dict) or data.get("ok") is not True:
            status = data.get("error_code", response.status_code) if isinstance(data, dict) else response.status_code
            detail = {
                400: "Confira o Chat ID e envie /start no chat privado do bot.",
                401: "Token inválido.",
                403: "O bot não tem acesso a este chat.",
                409: "Outro processo está usando este bot ou existe um webhook ativo.",
                429: "O Telegram limitou temporariamente as chamadas.",
            }.get(status, "")
            raise TelegramError(f"{method} retornou HTTP {status}. {detail}".strip())
        return data["result"]
    except (httpx.HTTPError, ValueError, KeyError) as error:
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
        self.state = ReviewState()
        self.store = UploadStore()
        self._preview_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="telegram-preview")
        self._preview: tuple[Delivery, Future[int]] | None = None
        self._preview_retry: dict[UUID, float] = {}
        self._publication_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="telegram-publication")
        self._publication: Future[ScheduleStats] | None = None
        self._publication_retry_at = 0.0
        self.generation = None
        if cloud:
            from src.uploader.telegram_generation import TelegramGeneration

            self.generation = TelegramGeneration(
                directory, channels, ready=bool(environment.gemini_api_key or environment.gemini_api_keys)
                and environment.multimodal,
            )

    def _api(self, method: str, **kwargs):
        return _request(self.client, self.url, method, **kwargs)

    def _reply(self, text: str) -> None:
        self._api("sendMessage", json={"chat_id": self.chat_id, "text": text}, timeout=15)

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
                result = self._api("sendVideo", data={"chat_id": self.chat_id, "caption": caption[:1024],
                                                    "supports_streaming": "true", "reply_markup": json.dumps(REVIEW_BUTTONS)},
                                   files={"video": ("cadim.mp4", stream, "video/mp4")},
                                   timeout=httpx.Timeout(45, connect=10))
        return MessageId.model_validate(result).message_id

    def _pending_previews(self, catalog: dict[str, ReadyClip], *, include_older: bool) -> list[ReadyClip]:
        sent = {delivery.render_id for delivery in self.state.deliveries.values()}
        records = self.store.records()
        def order(item: ReadyClip) -> tuple[bool, float]:
            source = item.metadata.community_clip
            return (source is None, -source.views if source else -item.score)

        return [clip for clip in sorted(catalog.values(), key=order)
                if (include_older or clip.metadata.rendered_at >= self.state.started_at)
                and clip.metadata.render_id not in sent and not self._has_decision(clip, records)]

    def _finish_preview(self) -> None:
        if self._preview is None:
            return
        delivery, future = self._preview
        if not future.done():
            return
        self._preview = None
        if future.cancelled():
            return
        try:
            message_id = future.result()
        except (TelegramError, OSError, subprocess.SubprocessError, ValueError) as error:
            self._preview_retry[delivery.render_id] = monotonic() + 60
            detail = str(error) if isinstance(error, TelegramError) else type(error).__name__
            logger.warning("Telegram | clipe {} | envio da prévia adiado · {}", delivery.clip_id, detail)
            return
        self.state.deliveries[message_id] = delivery
        if self.state.previews_requested:
            self.state.previews_requested -= 1
        self._save()
        logger.info("Telegram | clipe {} | prévia entregue", delivery.clip_id)

    def _start_preview(self, catalog: dict[str, ReadyClip]) -> None:
        if self._preview is not None:
            return
        pending = self._pending_previews(catalog, include_older=bool(self.state.previews_requested))
        if not pending and self.state.previews_requested:
            self.state.previews_requested = 0
            self._save()
        now = monotonic()
        for clip in pending:
            if self._preview_retry.get(clip.metadata.render_id, 0) > now:
                continue
            delivery = Delivery(clip_id=clip.metadata.clip_id, render_id=clip.metadata.render_id)
            logger.info("Telegram | clipe {} | preparando e enviando prévia", delivery.clip_id)
            self._preview = (delivery, self._preview_pool.submit(self._send_clip, clip))
            break

    def _request_previews(self, catalog: dict[str, ReadyClip]) -> None:
        pending = self._pending_previews(catalog, include_older=True)
        if not pending:
            self._reply("Nenhuma prévia nova na fila. Os clipes já enviados continuam nas mensagens anteriores.")
        elif self.state.previews_requested:
            self._reply(f"Ainda tenho {self.state.previews_requested} prévia(s) deste pedido na fila.")
        else:
            self.state.previews_requested = min(BATCH_SIZE, len(pending))
            self._save()
            self._reply(f"Vou enviar {self.state.previews_requested} prévia(s). Você pode continuar usando o bot.")

    def close(self) -> None:
        self._publication_pool.shutdown(wait=True, cancel_futures=True)
        self._preview_pool.shutdown(wait=True, cancel_futures=True)
        self._finish_preview()
        if self.generation:
            self.generation.close()

    def _pending_clip(self, message_id: int, catalog: dict[str, ReadyClip], *,
                      approving: bool = False) -> ReadyClip | None:
        delivery = self.state.deliveries.get(message_id)
        if delivery is None:
            return None
        clip = catalog.get(delivery.clip_id)
        if (clip is None or clip.metadata.render_id != delivery.render_id
                or (not approving and self._has_decision(clip))):
            self._reply("Essa versão já foi revisada ou substituída.")
            return None
        return clip

    def _decide(self, clip: ReadyClip, *, action: ReviewAction, reason: str) -> bool:
        clip_id = clip.metadata.clip_id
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
                            features=clip.metadata.features)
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
        self._api("answerCallbackQuery", json={"callback_query_id": callback.id}, timeout=15)
        message_id = callback.message.message_id
        if (clip := self._pending_clip(message_id, catalog, approving=callback.data == "approve")) is None:
            return
        if callback.data == "approve":
            self._decide(clip, action="approve", reason="")
        elif callback.data == "reserve":
            self._decide(clip, action="reserve", reason="")
        elif callback.data == "reject":
            prompt = self._api("sendMessage", json={
                "chat_id": self.chat_id,
                "text": "Qual é o motivo da rejeição? Responda a esta mensagem ou envie /pular.",
                "reply_parameters": {"message_id": message_id},
                "reply_markup": {"force_reply": True},
            })
            self.state.rejection_prompts[MessageId.model_validate(prompt).message_id] = message_id

    def _generation_command(self, command: str, detail: str) -> bool:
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
                self._reply(self.generation.submit(selection))
        elif command == "/retomar":
            self._reply(self.generation.resume())
        else:
            batch = self.generation.load()
            self._reply(batch.summary() if batch else "Nenhum lote enviado. Digite /canais para começar.")
        return True

    def _respond(self, message: Message, catalog: dict[str, ReadyClip]) -> None:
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
        if self._generation_command(command, detail):
            return
        if not message.reply_to_message:
            return
        message_id = message.reply_to_message.message_id
        if message_id in self.state.rejection_prompts:
            if message.text.strip() and (clip := self._pending_clip(self.state.rejection_prompts[message_id], catalog)):
                if self._decide(clip, action="reject", reason="" if command == "/pular" else message.text):
                    self.state.rejection_prompts.pop(message_id)
            return
        if (clip := self._pending_clip(message_id, catalog, approving=command == "/aprovar")) is None:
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
        with pipeline_execution("Revisão pelo Telegram", None, state_dir=self.directory):
            pending = revise_clip(request, self.config, self.channels)
        self._reply("Revisão aplicada. A nova versão será enviada."
                    if not pending else "Ajuste salvo. A renderização ficou pendente no painel.")

    def poll(self) -> None:
        if self.generation:
            self.generation.tick()
        updates = self._api("getUpdates", json={"offset": self.state.offset, "timeout": 8,
                                               "allowed_updates": ["message", "callback_query"]}, timeout=15)
        self._finish_preview()
        catalog = self._catalog()
        for raw in updates:
            update = Update.model_validate(raw)
            if update.message or update.callback_query:
                try:
                    if update.message:
                        self._respond(update.message, catalog)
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
        self._advance_publication(catalog)

    def check_connection(self) -> None:
        self._api("getMe", timeout=15)
        chat = Chat.model_validate(self._api("getChat", json={"chat_id": self.chat_id}, timeout=15))
        if str(chat.id) != self.chat_id:
            raise TelegramError("O Telegram retornou outro chat. Confira o Chat ID em Configurações.")

    def run(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        with FileLock(str(self.directory / LOCK_NAME), timeout=0):
            self.check_connection()
            self.state = load_review_state(self.directory)
            self._save()
            logger.info("Telegram | bot e chat verificados. Aguardando novos cortes e respostas de revisão.")
            while True:
                try:
                    self.poll()
                except (TelegramError, OSError, subprocess.SubprocessError, ValueError) as error:
                    detail = str(error) if isinstance(error, TelegramError) else type(error).__name__
                    logger.warning("Telegram | revisão adiada · {}", detail)
                    sleep(15)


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
        with httpx.Client(timeout=15) as client:
            updates = _request(client, url, "getUpdates", json={"timeout": 0, "allowed_updates": ["message"]})
            chats: set[int] = set()
            for raw in updates:
                message = Update.model_validate(raw).message
                if message and message.chat.type == "private" and message.text.strip().split()[:1] == ["/start"]:
                    chats.add(message.chat.id)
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
        if not response.is_success or response.json().get("ok") is not True:
            logger.warning("Telegram | o aviso de publicação não foi aceito (HTTP {}).", response.status_code)
    except (httpx.HTTPError, ValueError, AttributeError):
        logger.warning("Telegram | não foi possível enviar o aviso de publicação.")
