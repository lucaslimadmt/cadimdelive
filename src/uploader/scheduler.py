"""Fila local, reservas e confirmação de agendamento por plataforma."""

from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection, IntegrityError
from time import monotonic, sleep
from typing import TYPE_CHECKING, Literal, Self
from uuid import UUID

from filelock import FileLock
from loguru import logger
from pydantic import AwareDatetime, BaseModel, Field, TypeAdapter, model_validator

from src.editor.curated_processing import CuratedExport
from src.editor.revision_sources import sweep_revision_sources
from src.editor.processing import FinalClip
from src.intelligence.scoring import CalibrationStore, Feedback
from src.uploader.publication import (
    PlatformUnavailable, PublicationReceipt, UploadError, UploadRejected, UploadUnconfirmed, title_for,
)
from src.uploader.schedule import PUBLICATION_TIMEZONE, same_day_slot, schedule_slots
from src.uploader.short_media import youtube_media
from src.utils.canonical_state import CanonicalState, default_state_dir
from src.utils.channel_identity import streamer_slug
from src.utils.config import AppConfig, ChannelsConfig, ConfigurationError, EnvironmentConfig, ScheduleConfig, load_environment, read_yaml
from src.utils.cost_policy import allowed
from src.utils.paths import OUTPUT_DIR, ROOT, STATE_DIR

if TYPE_CHECKING:
    from src.uploader.youtube_api import YouTubePublisher

Destination = Literal["youtube", "tiktok"]
UploadStatus = Literal["review", "approved", "discarded", "uploading", "uncertain", "scheduled", "published", "copyright_review"]
PublicationQueue = Literal["prioridade", "estoque_reserva"]
DESTINATIONS: tuple[Destination, ...] = ("youtube", "tiktok")
RESERVED = {"uploading", "uncertain", "scheduled", "published"}
RECOVERABLE = {"uploading", "uncertain"}
UPLOAD_LOCK = STATE_DIR / "scheduler_run.lock"
EXPORT_FORMAT = TypeAdapter(FinalClip | CuratedExport)
THUMBNAIL_WAIT_SECONDS = 120
THUMBNAIL_POLL_SECONDS = 8


class ReviewChanged(RuntimeError):
    """A decisão de revisão mudou antes de começar o envio."""


class UploadRecord(BaseModel):
    clip_id: str
    streamer_slug: str
    title: str
    platform: Destination
    status: UploadStatus
    slot: AwareDatetime | None = None
    updated_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    remote_url: str | None = None
    remote_id: str | None = None
    remote_channel_id: str | None = None
    provider: Literal["youtube_api", "buffer"] | None = None
    cloudinary_asset: str | None = None
    thumbnail_status: Literal["pending", "applied"] | None = None
    render_id: UUID | None = None
    queue: PublicationQueue = "prioridade"

    @property
    def key(self) -> str:
        return f"{self.streamer_slug}/{self.clip_id}/{self.platform}"

    @property
    def can_verify_youtube(self) -> bool:
        return self.platform == "youtube" and self.provider == "youtube_api" and bool(self.remote_id)

    @model_validator(mode="after")
    def valid_state(self) -> Self:
        if (self.status in RESERVED) != (self.slot is not None):
            raise ValueError("O estado deve corresponder à reserva de horário.")
        return self


class UploadLedger(BaseModel):
    clips: dict[str, UploadRecord] = Field(default_factory=dict)

    @model_validator(mode="after")
    def valid_keys(self) -> Self:
        if any(key != record.key for key, record in self.clips.items()):
            raise ValueError("O histórico contém uma chave de clipe inválida.")
        return self


def _youtube_confirmation(record: UploadRecord, video: dict) -> tuple[UploadRecord, str]:
    remote = video["status"]
    visibility = remote["privacyStatus"]
    publish_at = remote.get("publishAt")
    slot = record.slot
    if visibility == "public":
        status = "published"
        if slot is None:
            published_at = video.get("snippet", {}).get("publishedAt")
            try:
                slot = datetime.fromisoformat(published_at) if published_at else None
            except (TypeError, ValueError):
                slot = None
            if slot is None or slot.utcoffset() is None:
                slot = datetime.now(UTC)
        message = "O YouTube confirmou que o vídeo está público."
    elif visibility == "private" and publish_at:
        try:
            slot = datetime.fromisoformat(publish_at)
            if slot.utcoffset() is None:
                raise ValueError("horário sem fuso")
        except (TypeError, ValueError) as error:
            raise UploadError("O YouTube retornou um horário inválido. O agendamento local foi preservado.") from error
        status = "scheduled"
        message = f"O YouTube confirmou o horário para {slot.astimezone(PUBLICATION_TIMEZONE):%d/%m às %H:%M}. Confira os avisos no Studio."
    elif record.status == "copyright_review":
        return record, "O envio aguarda revisão. Confira direitos autorais no Studio antes de agendar."
    else:
        status = "uncertain"
        message = ("O vídeo continua privado e sem horário no YouTube. Use Autorizar novo envio se quiser substituí-lo."
                   if visibility == "private" else "O vídeo ainda existe no canal. Confira a visibilidade no Studio.")
    if (status, slot) == (record.status, record.slot):
        return record, message
    return record.model_copy(update={"status": status, "slot": slot, "updated_at": datetime.now(UTC)}), message


class UploadStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else default_state_dir() / "scheduled_clips.json"
        self.database = CanonicalState(self.path.parent / "cadim.sqlite3")

    def _import(self, connection: Connection) -> None:
        def migrate() -> None:
            try:
                ledger = UploadLedger.model_validate_json(self.path.read_bytes())
            except FileNotFoundError:
                return
            for record in ledger.clips.values():
                self._store(connection, record)

        self.database.import_once(connection, "scheduled_clips", migrate)

    def _store(self, connection: Connection, record: UploadRecord) -> None:
        clip_key = f"{record.streamer_slug}/{record.clip_id}"
        render_id = str(record.render_id) if record.render_id else None
        self.database.upsert_clip(connection, clip_key, render_id=render_id)
        slot = record.slot.astimezone(UTC).isoformat() if record.slot is not None else None
        try:
            connection.execute(
                """INSERT INTO publish_job VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET render_id = excluded.render_id, slot = excluded.slot,
                   status = excluded.status, payload = excluded.payload""",
                (record.key, clip_key, record.platform, render_id, slot, record.status, record.model_dump_json()),
            )
        except IntegrityError as error:
            if getattr(error, "sqlite_errorname", "") == "SQLITE_CONSTRAINT_UNIQUE":
                raise ValueError("O horário já foi reservado nesta plataforma.") from error
            raise

    @staticmethod
    def _lookup(connection: Connection, key: str) -> UploadRecord | None:
        row = connection.execute("SELECT payload FROM publish_job WHERE key = ?", (key,)).fetchone()
        return UploadRecord.model_validate_json(row[0]) if row else None

    def records(self) -> dict[str, UploadRecord]:
        with self.database.connect(write=True) as connection:
            self._import(connection)
            return {key: UploadRecord.model_validate_json(payload)
                    for key, payload in connection.execute("SELECT key, payload FROM publish_job")}

    def save(self, record: UploadRecord, *, expected: UploadStatus | UploadRecord | None) -> None:
        with self.database.connect(write=True) as connection:
            self._import(connection)
            previous = self._lookup(connection, record.key)
            if isinstance(expected, UploadRecord):
                if previous != expected:
                    raise ReviewChanged("A decisão foi atualizada antes do envio.")
            elif (previous.status if previous else None) != expected:
                raise ValueError("O estado do clipe mudou. Atualize a fila.")
            self._store(connection, record)

    def recover_transfer(self, attempt: UploadRecord, *, studio_checked: bool = False) -> None:
        can_check_remote = bool(attempt.can_verify_youtube and attempt.remote_channel_id)
        if attempt.status not in RECOVERABLE and not (attempt.status == "scheduled" and can_check_remote):
            raise ValueError("O envio já saiu da lista de pendências.")
        if not studio_checked and not can_check_remote:
            raise ValueError("Confirme primeiro que o envio anterior saiu da agenda do canal correto.")
        if attempt.can_verify_youtube and attempt.remote_id:
            from src.uploader.youtube_api import YouTubePublisher

            YouTubePublisher(None).require_retry_safe(attempt.remote_id, attempt.remote_channel_id)
        with FileLock(str(UPLOAD_LOCK), timeout=0):
            if self.records().get(attempt.key) != attempt:
                raise ValueError("O envio mudou durante a conferência. Atualize a fila.")
            self._reset_attempt(attempt)
        logger.info("Publicação | {} | {} | nova tentativa liberada após conferência.", attempt.platform, attempt.clip_id)

    def _reset_attempt(self, record: UploadRecord, *, status: UploadStatus = "approved") -> None:
        self.save(record.model_copy(update={
            "status": status, "slot": None, "updated_at": datetime.now(UTC),
            "remote_id": None, "remote_channel_id": None, "remote_url": None,
            "provider": None, "thumbnail_status": None, "cloudinary_asset": None,
        }), expected=record.status)

    def refresh_youtube_attempt(self, attempt: UploadRecord, *, studio_checked: bool = False) -> str:
        if (attempt.status not in RESERVED | {"copyright_review"}
                or not attempt.can_verify_youtube or not attempt.remote_id):
            raise ValueError("Este envio não tem um ID do YouTube para conferir.")
        if not attempt.remote_channel_id and not studio_checked:
            raise ValueError("Confirme que a conta vinculada é a mesma usada no envio.")
        from src.uploader.youtube_api import YouTubePublisher

        video = YouTubePublisher(None).find_channel_video(attempt.remote_id, attempt.remote_channel_id)
        with FileLock(str(UPLOAD_LOCK), timeout=0):
            if self.records().get(attempt.key) != attempt:
                raise ValueError("O envio mudou durante a conferência. Atualize a fila.")
            if video is None:
                if attempt.status == "copyright_review":
                    self._reset_attempt(attempt, status="review")
                    return "A cópia privada saiu do YouTube. Revise a versão local antes de aprovar um novo envio."
                self._reset_attempt(attempt)
                logger.info("Publicação | YouTube | {} | vídeo removido do canal, aprovação recuperada.", attempt.remote_id)
                next_step = ("Use Agendar para processar a reserva." if attempt.queue == "estoque_reserva"
                             else "Clique em Agendar clipe aprovado.")
                return f"O vídeo não está mais no YouTube. Aprovação recuperada. {next_step}"

            updated, message = _youtube_confirmation(attempt, video)
            if updated != attempt:
                self.save(updated, expected=attempt.status)
            return message

    def refresh_buffer_attempt(self, attempt: UploadRecord, environment: EnvironmentConfig | None = None) -> str:
        from src.uploader.buffer_api import BufferPublisher

        if attempt.provider != "buffer" or not attempt.remote_id or attempt.status not in RESERVED:
            raise ValueError("Este envio não tem um post do Buffer para conferir.")
        status = BufferPublisher(environment or load_environment()).remote_status(attempt.remote_id)
        with FileLock(str(UPLOAD_LOCK), timeout=0):
            if self.records().get(attempt.key) != attempt:
                raise ValueError("O envio mudou durante a conferência. Atualize a fila.")
            if status == "sent":
                target, message = "published", "O Buffer confirmou a publicação no TikTok."
            elif status == "scheduled":
                target, message = "scheduled", "O post ainda está agendado no Buffer."
            elif status == "error":
                target, message = "uncertain", "O Buffer informou falha. Abra o post no Buffer para conferir o motivo antes de reenviar."
            else:
                return f"O Buffer retornou '{status}'. Confira o post na fila do Buffer."
            if attempt.status != target and attempt.status != "published":
                self.save(attempt.model_copy(update={"status": target, "updated_at": datetime.now(UTC)}), expected=attempt)
            return message

    def review_action(self, key: str, action: Literal["approve", "retry", "scheduled", "published"], *,
                      expected_attempt: UploadRecord | None = None) -> None:
        with FileLock(str(UPLOAD_LOCK), timeout=0):
            record = self.records().get(key)
            if record is None:
                raise ValueError("O clipe já saiu desta fila.")
            if expected_attempt is not None and record != expected_attempt:
                raise ValueError("O envio mudou durante a conferência. Atualize a fila.")
            if action == "approve" and record.status == "review":
                next_status, slot = "approved", None
            elif action == "retry" and record.status in RECOVERABLE:
                self._reset_attempt(record)
                return
            elif action == "scheduled" and record.status in {"uncertain", "uploading"}:
                next_status, slot = "scheduled", record.slot
            elif action == "published" and record.status in {"uncertain", "uploading", "scheduled"}:
                next_status, slot = "published", record.slot
            else:
                raise ValueError("A ação não corresponde ao estado atual.")
            updated = record.model_copy(update={"status": next_status, "slot": slot, "updated_at": datetime.now(UTC)})
            self.save(updated, expected=record.status)

    def review_clip(
        self, clip: "ReadyClip", destinations: list[Destination], status: Literal["approved", "discarded"],
        *, queue: PublicationQueue = "prioridade", feedback: Feedback | None = None,
    ) -> None:
        with self.database.connect(write=True) as connection:
            self._import(connection)
            changed: UploadRecord | None = None
            for platform in destinations:
                record = clip.record(platform, status, queue=queue)
                previous = self._lookup(connection, record.key)
                if previous is None or previous.status in {"review", "approved"}:
                    self._store(connection, record)
                    changed = record
            if not changed:
                raise ValueError("Este clipe já foi processado. Atualize a fila.")
            if feedback:
                calibration = CalibrationStore(database=self.database)
                calibration.import_history(connection)
                calibration.record_in(connection, feedback,
                                      clip_key=f"{changed.streamer_slug}/{changed.clip_id}",
                                      render_id=str(changed.render_id) if changed.render_id else None)

    def restore_clip(self, clip: "ReadyClip", *, calibration: CalibrationStore | None = None) -> None:
        with FileLock(str(UPLOAD_LOCK), timeout=0), self.database.connect(write=True) as connection:
            self._import(connection)
            records = [clip.record(platform, "review") for platform in DESTINATIONS]
            rejected = [record for record in records
                        if (previous := self._lookup(connection, record.key)) and previous.status == "discarded"]
            if not rejected:
                raise ValueError("Este clipe já saiu da lista de rejeitados.")
            calibration = calibration or CalibrationStore(database=self.database)
            calibration.import_history(connection)
            calibration.remove_rejection_in(connection, clip.metadata.clip_id)
            for record in rejected:
                self._store(connection, record)


@dataclass(frozen=True)
class ReadyClip:
    media: Path
    metadata: FinalClip | CuratedExport
    publication_name: str | None = None

    @property
    def publication_title(self) -> str:
        return title_for(self)

    def approval_stale(self, record: UploadRecord | None) -> bool:
        return (isinstance(self.metadata, CuratedExport)
                and record is not None and record.status == "approved" and record.render_id != self.metadata.render_id)

    @property
    def score(self) -> float:
        return self.metadata.viral_score if isinstance(self.metadata, CuratedExport) else 0

    @property
    def duration_seconds(self) -> float:
        metadata = self.metadata
        return metadata.render.media.duration if isinstance(metadata, FinalClip) else metadata.media.duration

    def record(self, platform: Destination, status: UploadStatus, slot: datetime | None = None, *,
               queue: PublicationQueue = "prioridade") -> UploadRecord:
        return UploadRecord(
            clip_id=self.metadata.clip_id, streamer_slug=self.metadata.source.vod.streamer_slug,
            title=self.publication_title, platform=platform, status=status, slot=slot,
            render_id=self.metadata.render_id if isinstance(self.metadata, CuratedExport) else None,
            queue=queue,
        )


def ready_clips(output: Path | None = None, *, on_invalid: Callable[[], None] | None = None) -> Iterator[ReadyClip]:
    root = (output or OUTPUT_DIR).resolve()
    names: dict[str, str] = {}
    try:
        channels = read_yaml(ROOT / "canais.yaml", ChannelsConfig)
    except ConfigurationError:
        pass
    else:
        for channel in channels.channels:
            try:
                names[streamer_slug(channel)] = channel.publication_name or channel.name
            except ValueError:
                continue
    for path in sorted(root.glob("*/*.json")):
        media = path.with_suffix(".mp4")
        try:
            if not path.resolve().is_relative_to(root) or media.resolve().parent != path.parent.resolve():
                raise ValueError("O par MP4 e JSON deve estar dentro de output.")
            clip = EXPORT_FORMAT.validate_json(path.read_bytes())
            if (
                not clip.approved or clip.clip_id != path.stem
                or clip.source.vod.streamer_slug != path.parent.name
                or not media.is_file() or media.stat().st_size == 0
            ):
                raise ValueError("Par MP4 e JSON incompleto ou inválido.")
            if isinstance(clip, CuratedExport) and (
                clip.media_path != f"{path.parent.name}/{media.name}" or not clip.matches_media(media)
            ):
                raise ValueError("O MP4 curado não corresponde ao manifesto de exportação.")
        except (OSError, ValueError) as error:
            logger.warning("Fila | {} ignorado: {}", path.name, error)
            if on_invalid is not None:
                on_invalid()
            continue
        yield ReadyClip(media=media, metadata=clip, publication_name=names.get(clip.source.vod.streamer_slug))


def next_slot(settings: ScheduleConfig, platform: Destination, occupied: set[datetime], now: datetime, *,
              today_only: bool = False) -> datetime | None:
    local_now = now.astimezone(PUBLICATION_TIMEZONE)
    earliest = local_now + timedelta(minutes=20)
    latest = (local_now.replace(hour=23, minute=59, second=59) if today_only
              else local_now + timedelta(days=10 if platform == "tiktok" else 366))
    interval = timedelta(minutes=settings.interval_minutes)
    neighbors = [slot for slot in occupied if earliest - interval < slot < latest + interval]
    for offset in range((latest.date() - earliest.date()).days + 1):
        for slot in schedule_slots(settings, earliest.date() + timedelta(days=offset)):
            if (earliest <= slot <= latest and (platform != "tiktok" or slot.minute % 5 == 0)
                    and all(abs(slot - reserved) >= interval for reserved in neighbors)):
                return slot
    return None


@dataclass
class ScheduleStats:
    scheduled: int = 0
    review: int = 0
    blocked: int = 0
    published: int = 0
    deferred: int = 0
    same_day_deferred: int = 0
    issues: dict[Destination, str] = field(default_factory=dict)


def _receipt_fields(receipt: PublicationReceipt) -> dict:
    return {
        "remote_id": receipt.remote_id, "remote_url": receipt.url, "provider": receipt.provider,
        "remote_channel_id": receipt.channel_id,
        "cloudinary_asset": receipt.cloudinary_asset,
        "thumbnail_status": "pending" if receipt.provider == "youtube_api" else None,
    }


def check_publication(config: AppConfig, environment: EnvironmentConfig) -> int:
    settings = config.publishing
    failures = 0
    studio: list[Destination] = []
    for platform in settings.platforms:
        try:
            if platform == "youtube" and settings.youtube_publisher == "api":
                from src.uploader.youtube_api import YouTubePublisher

                channel = YouTubePublisher(settings.youtube_made_for_kids).check()
            elif platform == "tiktok" and settings.tiktok_publisher == "buffer":
                from src.uploader.buffer_api import BufferPublisher

                channel = BufferPublisher(environment, media_host=settings.tiktok_media_host).check()
            else:
                studio.append(platform)
                continue
        except UploadError as error:
            logger.warning("Publicação | {} | {}", platform, error)
            failures += 1
        else:
            logger.info("Publicação | {} | conta vinculada: {}", platform, channel)
    if studio:
        from src.uploader.browser_uploader import BrowserUploader

        try:
            with BrowserUploader(settings.youtube_made_for_kids) as browser:
                failures += browser.check_sessions(studio)
        except PlatformUnavailable as error:
            logger.warning("Publicação | {}", error)
            failures += len(studio)
    if not settings.platforms:
        logger.warning("Publicação | nenhum destino habilitado nas configurações.")
        return 1
    return failures


def _reconcile_api_posts(store: UploadStore, records: dict[str, UploadRecord], config: AppConfig,
                         environment: EnvironmentConfig | None, stats: ScheduleStats) -> None:
    pending = [record for record in records.values()
               if record.provider and record.remote_id and (
                   (record.status == "scheduled" and record.slot and record.slot <= datetime.now(UTC))
                   or (record.status == "uncertain" and record.provider == "youtube_api")
                   or (record.status == "copyright_review" and record.can_verify_youtube)
               )]
    if not pending:
        return
    youtube = buffer = None
    for record in pending:
        assert record.remote_id
        try:
            if record.provider == "youtube_api":
                from src.uploader.youtube_api import YouTubePublisher

                if youtube is None:
                    youtube = YouTubePublisher(config.publishing.youtube_made_for_kids)
                if record.status == "copyright_review":
                    video = youtube.find_channel_video(record.remote_id, record.remote_channel_id)
                    if video:
                        updated, _ = _youtube_confirmation(record, video)
                        if updated != record:
                            store.save(updated, expected=record.status)
                            records[record.key] = updated
                            stats.published += updated.status == "published"
                            stats.scheduled += updated.status == "scheduled"
                    continue
                current = youtube.status(record.remote_id, expected_slot=record.slot if record.status == "uncertain" else None)
            elif environment:
                from src.uploader.buffer_api import BufferPublisher

                if buffer is None:
                    buffer = BufferPublisher(environment)
                current = buffer.status(record.remote_id)
            else:
                continue
        except PlatformUnavailable as error:
            if record.platform not in stats.issues:
                logger.warning("Agenda | {} | verificação adiada | {}", record.platform, error)
                stats.issues[record.platform] = str(error)
            continue
        except (UploadError, ValueError) as error:
            logger.warning("Agenda | {} | {} | verificação adiada | {}", record.platform, record.remote_id, error)
            continue
        if current == "pending":
            continue
        status = current if current in {"published", "scheduled"} else "uncertain"
        if record.status == status:
            continue
        updated = record.model_copy(update={"status": status, "updated_at": datetime.now(UTC)})
        store.save(updated, expected=record.status)
        records[record.key] = updated
        if status == "published":
            stats.published += 1
        elif status == "scheduled":
            stats.scheduled += 1
        else:
            stats.blocked += 1
            stats.issues[record.platform] = "A plataforma relatou falha. Confira o post antes de autorizar novo envio."
        logger.info("Agenda | {} | {} | confirmação remota {}", record.platform, record.clip_id, current)


def _clean_published_cloudinary_assets(store: UploadStore, records: dict[str, UploadRecord],
                                     environment: EnvironmentConfig | None) -> None:
    pending = [record for record in records.values()
               if record.provider == "buffer" and record.status == "published" and record.cloudinary_asset]
    if not pending or not environment or not allowed("cloudinary", "maintenance"):
        return
    from src.uploader.cloudinary_host import CloudinaryHost

    try:
        host = CloudinaryHost(environment)
    except PlatformUnavailable as error:
        logger.warning("Cloudinary | limpeza adiada: {}", error)
        return
    for record in pending:
        assert record.cloudinary_asset
        try:
            host.remove(record.cloudinary_asset)
        except UploadError as error:
            logger.warning("Cloudinary | {} | {}", record.clip_id, error)
            continue
        store.save(record.model_copy(update={"cloudinary_asset": None}), expected="published")
        logger.info("Cloudinary | {} | cópia temporária removida após a publicação.", record.clip_id)


def _can_apply_thumbnail(record: UploadRecord, clip: ReadyClip) -> bool:
    review = clip.record("youtube", "review")
    return (record.can_verify_youtube and record.status in {"scheduled", "published", "copyright_review"}
            and record.thumbnail_status == "pending" and record.key == review.key
            and record.render_id == review.render_id)


def _apply_thumbnail(store: UploadStore, record: UploadRecord, clip: ReadyClip, youtube: "YouTubePublisher",
                     location: str | None) -> bool:
    assert record.remote_id
    if not youtube.apply_thumbnail(record.remote_id, clip.media, location, expected_channel=record.remote_channel_id):
        return False
    store.save(record.model_copy(update={"thumbnail_status": "applied"}), expected=record.status)
    logger.info("YouTube | {} | miniatura 9:16 confirmada.", record.remote_id)
    return True


def sync_clip_thumbnail(store: UploadStore, record: UploadRecord, clip: ReadyClip, config: AppConfig) -> bool:
    from src.uploader.youtube_api import YouTubePublisher

    with FileLock(str(UPLOAD_LOCK), timeout=0):
        if store.records().get(record.key) != record or not _can_apply_thumbnail(record, clip):
            raise ValueError("O envio ou a versão do clipe mudou. Atualize a fila.")
        return _apply_thumbnail(store, record, clip, YouTubePublisher(config.publishing.youtube_made_for_kids),
                                config.runtime.ffmpeg_location)


def _sync_youtube_thumbnails(store: UploadStore, clips: list[ReadyClip], config: AppConfig, *, wait: bool) -> None:
    media_by_key = {clip.record("youtube", "review").key: clip for clip in clips}
    pending = [record for record in store.records().values()
               if record.key in media_by_key and _can_apply_thumbnail(record, media_by_key[record.key])]
    if not pending:
        return
    from src.uploader.youtube_api import YouTubePublisher

    youtube = YouTubePublisher(config.publishing.youtube_made_for_kids)
    deadline = monotonic() + (THUMBNAIL_WAIT_SECONDS if wait else 0)
    if wait:
        logger.info("YouTube | aguardando processamento de {} clipe(s) por até {} s para aplicar miniaturas.",
                    len(pending), THUMBNAIL_WAIT_SECONDS)
    while pending:
        processing = []
        for record in pending:
            try:
                ready = _apply_thumbnail(store, record, media_by_key[record.key], youtube, config.runtime.ffmpeg_location)
            except UploadError as error:
                logger.warning("YouTube | {} | miniatura pendente: {}", record.remote_id, error)
                continue
            if not ready:
                processing.append(record)
        if not processing or deadline - monotonic() < THUMBNAIL_POLL_SECONDS:
            for record in processing:
                logger.info("YouTube | {} | processamento em curso; miniatura será tentada na próxima verificação.",
                            record.remote_id)
            return
        pending = processing
        sleep(THUMBNAIL_POLL_SECONDS)


def sync_publications(config: AppConfig, environment: EnvironmentConfig) -> ScheduleStats:
    stats = ScheduleStats()
    with FileLock(str(UPLOAD_LOCK), timeout=0):
        store = UploadStore()
        records = store.records()
        _reconcile_api_posts(store, records, config, environment, stats)
        _clean_published_cloudinary_assets(store, records, environment)
        _sync_youtube_thumbnails(store, list(ready_clips()), config, wait=False)
        if freed := sweep_revision_sources(config, store.records()):
            logger.info("Retenção | {} fonte(s) fora do prazo removida(s).", freed)
    return stats


def run_stage_four(config: AppConfig, *, priority_only: bool = False,
                   clip_id: str | None = None, environment: EnvironmentConfig | None = None,
                   today_only: bool = False) -> ScheduleStats:
    from src.uploader.buffer_api import BUFFER_FREE_QUEUE_LIMIT, BufferPublisher, BufferQueueFull

    stats = ScheduleStats()

    def count_invalid() -> None:
        stats.blocked += 1

    with FileLock(str(UPLOAD_LOCK), timeout=0):
        store = UploadStore()
        records = store.records()
        publishing = config.publishing
        if environment is None and (publishing.tiktok_publisher == "buffer"
                                    or any(record.provider == "buffer" for record in records.values())):
            environment = load_environment()
        if clip_id is None:
            _reconcile_api_posts(store, records, config, environment, stats)
            _clean_published_cloudinary_assets(store, records, environment)
            if freed := sweep_revision_sources(config, store.records()):
                logger.info("Retenção | {} fonte(s) fora do prazo removida(s).", freed)
        clips = list(ready_clips(on_invalid=count_invalid))
        if not clips:
            logger.info("Agendamento | nenhum clipe pronto em output.")
            return stats
        pending: list[tuple[ReadyClip, Destination, UploadRecord]] = []
        for clip in clips:
            if clip_id is not None and clip.metadata.clip_id != clip_id:
                continue
            for platform in publishing.platforms:
                review = clip.record(platform, "review")
                previous = records.get(review.key)
                if previous and previous.status in {"discarded", "copyright_review"}:
                    continue
                if previous and previous.status in RESERVED:
                    stats.blocked += previous.status in {"uploading", "uncertain"}
                    continue
                stale = clip.approval_stale(previous)
                if previous is None or previous.status == "review" or stale:
                    if previous is None or stale:
                        try:
                            store.save(review, expected=previous)
                        except (ReviewChanged, ValueError):
                            continue
                    stats.review += 1
                    continue
                if not priority_only or previous.queue == "prioridade":
                    pending.append((clip, platform, previous))

        pending.sort(key=lambda item: (
            item[2].queue == "estoque_reserva",
            -item[0].score, item[0].metadata.clip_id, item[1],
        ))
        priority_waiting = Counter(platform for _, platform, record in pending if record.queue == "prioridade")

        slots = {
            platform: {r.slot for r in records.values() if r.platform == platform and r.slot is not None}
            for platform in DESTINATIONS
        }
        disabled: set[Destination] = set()
        deferred: set[Destination] = set()
        priority_pending: set[Destination] = set()
        buffer_capacity: int | None = None
        with ExitStack() as resources:
            browser = youtube = buffer = None
            browser_failure = None
            for clip, platform, previous in pending:
                queue = previous.queue
                waiting = priority_waiting[platform]
                if queue == "prioridade":
                    priority_waiting[platform] -= 1
                if platform in disabled:
                    stats.blocked += 1
                    continue
                if platform in deferred:
                    stats.deferred += 1
                    continue
                if queue == "estoque_reserva" and platform in priority_pending:
                    continue
                now = datetime.now(UTC)
                if (queue == "prioridade" and clip_id is None
                        and previous.updated_at.astimezone(PUBLICATION_TIMEZONE).date() < now.astimezone(PUBLICATION_TIMEZONE).date()):
                    logger.info("Agenda | {} | {} | aprovação anterior ao dia atual. O clipe aguarda uma nova tentativa manual.",
                                platform, previous.clip_id)
                    continue
                via_buffer = platform == "tiktok" and publishing.tiktok_publisher == "buffer"
                if via_buffer and buffer_capacity is None:
                    try:
                        assert environment is not None
                        buffer = BufferPublisher(environment, media_host=publishing.tiktok_media_host)
                        occupied = buffer.scheduled_times()
                    except UploadError as error:
                        disabled.add(platform)
                        stats.issues[platform] = str(error)
                        stats.blocked += 1
                        logger.warning("Agenda | TikTok | não foi possível consultar a fila do Buffer | {}", error)
                        continue
                    slots[platform].update(slot for slot in occupied if slot is not None)
                    buffer_capacity = max(0, BUFFER_FREE_QUEUE_LIMIT - len(occupied))
                if via_buffer and buffer_capacity == 0:
                    deferred.add(platform)
                    stats.deferred += 1
                    logger.info("Agenda | TikTok | fila do Buffer cheia. Os demais clipes continuam aprovados no Cadim.")
                    continue
                now = datetime.now(UTC)
                if queue == "prioridade":
                    if via_buffer and buffer_capacity is not None:
                        waiting = min(waiting, buffer_capacity)
                    slot = same_day_slot(config.schedule, slots[platform], now, waiting=waiting)
                else:
                    slot = next_slot(config.schedule, platform, slots[platform], now, today_only=today_only)
                if slot is None:
                    if queue == "prioridade":
                        stats.same_day_deferred += 1
                        priority_pending.add(platform)
                    else:
                        deferred.add(platform)
                        stats.deferred += 1
                    logger.info("Agenda | {} | Sem horário livre {}. A aprovação permanece na fila.",
                                platform, "hoje" if queue == "prioridade" or today_only else "no período aceito pela plataforma")
                    continue

                reservation = clip.record(platform, "uploading", slot, queue=queue)
                started = False

                def begin_transfer() -> None:
                    nonlocal started
                    store.save(reservation, expected=previous)
                    slots[platform].add(slot)
                    started = True

                try:
                    with youtube_media(clip, config) if platform == "youtube" else nullcontext(clip) as media_clip:
                        if platform == "youtube" and publishing.youtube_publisher == "api":
                            from src.uploader.youtube_api import YouTubePublisher

                            if youtube is None:
                                youtube = YouTubePublisher(publishing.youtube_made_for_kids)
                            receipt = youtube.upload(media_clip, slot, begin_transfer)
                        elif via_buffer:
                            assert buffer is not None
                            receipt = buffer.upload(media_clip, slot, begin_transfer)
                        else:
                            from src.uploader.browser_uploader import BrowserUploader

                            if browser is None:
                                if browser_failure:
                                    raise browser_failure
                                try:
                                    browser = resources.enter_context(BrowserUploader(publishing.youtube_made_for_kids))
                                except PlatformUnavailable as error:
                                    browser_failure = error
                                    raise
                            receipt = browser.upload(media_clip, platform, slot, begin_transfer)
                except ReviewChanged:
                    logger.info("Agenda | {} | {} | a decisão mudou durante a preparação do clipe", platform, previous.clip_id)
                    continue
                except UploadError as error:
                    if queue == "prioridade":
                        priority_pending.add(platform)
                    if started and isinstance(error, UploadRejected):
                        store.save(previous, expected="uploading")
                        slots[platform].discard(slot)
                    elif started:
                        known = _receipt_fields(error.receipt) if isinstance(error, UploadUnconfirmed) else {}
                        store.save(reservation.model_copy(update={**known, "status": "uncertain"}), expected="uploading")
                        if via_buffer:
                            assert buffer_capacity is not None
                            buffer_capacity -= 1
                    if isinstance(error, BufferQueueFull):
                        deferred.add(platform)
                        stats.deferred += 1
                        logger.info("Agenda | {} | {} | {}", platform, reservation.clip_id, error)
                        continue
                    if isinstance(error, (PlatformUnavailable, UploadRejected)):
                        disabled.add(platform)
                    stats.issues.setdefault(platform, str(error))
                    logger.warning("Agenda | {} | {} | {}", platform, reservation.clip_id, error)
                    stats.blocked += 1
                    continue
                if not started:
                    raise ValueError("Transferência sem reserva de agendamento.")
                remote = (_receipt_fields(receipt)
                          if isinstance(receipt, PublicationReceipt) else {"remote_url": receipt})
                store.save(reservation.model_copy(update={
                    **remote, "status": "scheduled", "updated_at": datetime.now(UTC),
                }), expected="uploading")
                stats.scheduled += 1
                if via_buffer:
                    assert buffer_capacity is not None
                    buffer_capacity -= 1
                logger.info("Agenda | {} | {} | {} | {}", platform, reservation.clip_id,
                            slot.strftime("%d/%m/%Y %H:%M"), remote.get("remote_id") or "Studio")
        _sync_youtube_thumbnails(store, clips, config, wait=bool(stats.scheduled))
        logger.info("Agenda | {} agendado(s) | {} prioridade(s) pendente(s) para o dia | {} na fila para reposição | {} em revisão | {} bloqueado(s)",
                    stats.scheduled, stats.same_day_deferred, stats.deferred, stats.review, stats.blocked)
        return stats
