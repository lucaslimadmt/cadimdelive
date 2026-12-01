"""Fila de render da VM, com concessões no SQLite canônico."""

import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from hashlib import file_digest
from pathlib import Path
from sqlite3 import Connection, Error as SQLiteError
from time import monotonic, sleep
from typing import Annotated
from uuid import UUID

from loguru import logger
from pydantic import AwareDatetime, BaseModel, Field

from src.crawler.curation_media import MediaTools
from src.editor.curated_renderer import CleanMedia, SourceInfo, inspect_render
from src.editor.facecam import FacecamBox
from src.editor.vertical_renderer import RenderError
from src.intelligence.transcriber import Transcript
from src.utils.atomic_files import replace_file
from src.utils.canonical_state import CanonicalState
from src.utils.curation_window import CurationWindow, WindowElapsed
from src.utils.config import BrandConfig
from src.utils.job_engine import JobEngine, Lease
from src.utils.paths import ROOT, STATE_DIR
from src.utils.progress import ProgressCallback

PORT = 8766
MAX_MEDIA_BYTES = 128 * 1024 * 1024
MAX_RENDER_SECONDS = 300
WORKER_RECENT_SECONDS = 20
CLAIM_WAIT_SECONDS = 12
JOB_KIND = "remote_render"
WORKER_KEY = "worker/render-pc"
LeaseToken = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


def worker_token() -> str:
    token = os.getenv("CADIM_RENDER_TOKEN", "")
    if not 32 <= len(token) <= 256 or not all(char.isascii() and (char.isalnum() or char in "_-") for char in token):
        raise ValueError("Configure CADIM_RENDER_TOKEN com um segredo aleatório de pelo menos 32 caracteres.")
    return token


class RenderSpec(BaseModel):
    render_id: UUID
    rendered_at: AwareDatetime
    info: SourceInfo
    brand: BrandConfig
    facecam: FacecamBox | None = None
    streamer: str
    hook: str
    title: str
    source_offset: float = Field(ge=0, allow_inf_nan=False)
    subject_x: int | None = None
    transcript: Transcript | None = None
    transcript_start: float = Field(ge=0, allow_inf_nan=False)


class RenderOffer(BaseModel):
    spec: RenderSpec
    source: str
    source_bytes: int = Field(gt=0, le=MAX_MEDIA_BYTES)
    source_sha256: str
    expires_at: AwareDatetime


class WorkTicket(BaseModel):
    spec: RenderSpec
    token: LeaseToken
    source_bytes: int = Field(gt=0, le=MAX_MEDIA_BYTES)
    source_sha256: str


class RenderReport(BaseModel):
    media: CleanMedia | None = None


class WorkerPresence(BaseModel):
    seen_at: AwareDatetime


class RenderQueue:
    def __init__(self, root: Path = ROOT, state: Path = STATE_DIR, *,
                 now: Callable[[], datetime] | None = None) -> None:
        self.root = root.resolve()
        self.spool = state / "remote-render"
        self.database = CanonicalState(state / "cadim.sqlite3")
        self.engine = JobEngine(self.database, now=now)

    @staticmethod
    def key(identity: UUID) -> str:
        return f"{JOB_KIND}/{identity.hex}"

    def result_path(self, identity: UUID) -> Path:
        return self.spool / f"{identity.hex}.mp4"

    def source_path(self, relative: str) -> Path:
        source = (self.root / relative).resolve(strict=True)
        if not any(source.is_relative_to(self.root / area) for area in ("temp", "data/revision_sources")):
            raise ValueError("Um worker só pode receber brutos do projeto.")
        return source

    def recent_worker(self) -> bool:
        with self.database.connect() as connection:
            row = connection.execute("SELECT payload FROM job WHERE key=?", (WORKER_KEY,)).fetchone()
        return bool(row and (self.engine.now() - WorkerPresence.model_validate_json(row[0]).seen_at).total_seconds()
                    < WORKER_RECENT_SECONDS)

    def _touch_worker(self, connection: Connection, now: datetime) -> None:
        self.database.save_job(connection, WORKER_KEY, "render_worker", "online", WorkerPresence(seen_at=now),
                               updated_at=now.isoformat())

    def offer(self, spec: RenderSpec, source: Path, seconds: float) -> None:
        relative = source.resolve().relative_to(self.root).as_posix()
        path = self.source_path(relative)
        size = path.stat().st_size
        if size > MAX_MEDIA_BYTES:
            raise ValueError("Bruto maior que o limite de delegação.")
        with path.open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
        offer = RenderOffer(spec=spec, source=relative, source_bytes=size, source_sha256=digest,
                            expires_at=self.engine.now() + timedelta(seconds=seconds))
        with self.database.connect(write=True) as connection:
            self.engine.enqueue_in(connection, self.key(spec.render_id), JOB_KIND, "queued", RenderReport(), offer)

    def claim(self) -> WorkTicket | None:
        now = self.engine.now()
        with self.database.connect(write=True) as connection:
            self._touch_worker(connection, now)
            rows = connection.execute(
                "SELECT e.job_key,e.request FROM job_execution e JOIN job j ON j.key=e.job_key "
                "WHERE j.kind=? AND e.state='queued' ORDER BY j.updated_at", (JOB_KIND,),
            ).fetchall()
            for key, request in rows:
                offer = RenderOffer.model_validate_json(request)
                if offer.expires_at <= now:
                    self._cancel_in(connection, key)
                    continue
                lease = self.engine.claim_in(connection, key)
                if lease:
                    return WorkTicket(spec=offer.spec, token=lease.token, source_bytes=offer.source_bytes,
                                      source_sha256=offer.source_sha256)
        return None

    def leased(self, identity: UUID, token: str) -> RenderOffer | None:
        key = self.key(identity)
        with self.database.connect() as connection:
            if not self.engine.owns(connection, Lease(key, token, 1)):
                return None
            row = connection.execute("SELECT request FROM job_execution WHERE job_key=?", (key,)).fetchone()
        offer = RenderOffer.model_validate_json(row[0])
        return offer if offer.expires_at > self.engine.now() else None

    def renew(self, identity: UUID, token: str) -> bool:
        if not self.leased(identity, token) or not self.engine.renew(Lease(self.key(identity), token, 1)):
            return False
        with self.database.connect(write=True) as connection:
            self._touch_worker(connection, self.engine.now())
        return True

    def abandon(self, identity: UUID, token: str) -> bool:
        lease = Lease(self.key(identity), token, 1)
        with self.database.connect(write=True) as connection:
            if not self.engine.finish_in(connection, lease, "failed", failure="worker_render"):
                return False
            self.database.save_job(connection, lease.key, JOB_KIND, "failed", RenderReport(),
                                   updated_at=self.engine.now().isoformat())
        return True

    def finish(self, identity: UUID, token: str, path: Path, media: CleanMedia, tools: MediaTools) -> bool:
        if not (offer := self.leased(identity, token)):
            return False
        verified = inspect_render(tools, path, offer.spec.info, encoder=media.encoder,
                                  caption_events=media.caption_events, expected_id=identity)
        lease = Lease(self.key(identity), token, 1)
        with self.database.connect(write=True) as connection:
            if offer.expires_at <= self.engine.now() or not self.engine.finish_in(connection, lease, "succeeded"):
                return False
            replace_file(path, self.result_path(identity))
            self.database.save_job(connection, lease.key, JOB_KIND, "succeeded", RenderReport(media=verified),
                                   updated_at=self.engine.now().isoformat())
            self._touch_worker(connection, self.engine.now())
        return True

    def status(self, identity: UUID) -> tuple[str, CleanMedia | None]:
        with self.database.connect() as connection:
            state, payload, lease_until = connection.execute(
                "SELECT e.state,j.payload,e.lease_until FROM job_execution e JOIN job j ON j.key=e.job_key WHERE e.job_key=?",
                (self.key(identity),),
            ).fetchone()
        if state == "running" and datetime.fromisoformat(lease_until) <= self.engine.now():
            state = "expired"
        return state, RenderReport.model_validate_json(payload).media

    def _cancel_in(self, connection: Connection, key: str) -> None:
        connection.execute(
            "UPDATE job_execution SET state='failed',lease_token=NULL,lease_until=NULL,last_failure='local_fallback' "
            "WHERE job_key=? AND state IN ('queued','running')", (key,),
        )
        connection.execute("UPDATE job SET status='failed' WHERE key=? AND status='queued' "
                           "AND EXISTS(SELECT 1 FROM job_execution WHERE job_key=? AND state='failed')", (key, key))

    def end_wait(self, identity: UUID, destination: Path) -> CleanMedia | None:
        key = self.key(identity)
        with self.database.connect(write=True) as connection:
            state, payload = connection.execute(
                "SELECT e.state,j.payload FROM job_execution e JOIN job j ON e.job_key=j.key WHERE e.job_key=?", (key,),
            ).fetchone()
            if state != "succeeded":
                self._cancel_in(connection, key)
                return None
            media = RenderReport.model_validate_json(payload).media
            replace_file(self.result_path(identity), destination)
            return media


def delegate_render(source: Path, destination: Path, info: SourceInfo, *, window: CurationWindow | None,
                    progress: ProgressCallback | None, **options) -> CleanMedia | None:
    if info.duration > 180 or info.fps not in (30, 60):
        return None
    queue = RenderQueue()
    try:
        if not queue.recent_worker():
            return None
        seconds = window.budget(MAX_RENDER_SECONDS, reserve=30) if window else MAX_RENDER_SECONDS
        if seconds <= CLAIM_WAIT_SECONDS:
            return None
        spec = RenderSpec(info=info, **options)
        queue.offer(spec, source, seconds)
        deadline = monotonic() + seconds
        unclaimed = monotonic() + CLAIM_WAIT_SECONDS
        logger.info("Coordenador | render {} oferecido ao PC", spec.render_id)
        while monotonic() < deadline:
            state, _ = queue.status(spec.render_id)
            if state not in {"queued", "running"} or state == "queued" and monotonic() >= unclaimed:
                break
            sleep(1)
        result = queue.end_wait(spec.render_id, destination)
        if result is not None:
            logger.info("Coordenador | render {} recebido do PC", spec.render_id)
            if progress:
                progress(1.0)
            return result
        logger.info("Coordenador | render {} retomado pela CPU local", spec.render_id)
    except (OSError, ValueError, SQLiteError, RenderError, WindowElapsed) as error:
        logger.warning("Coordenador | delegação indisponível ({}); render local", type(error).__name__)
    return None
