"""Fila persistente de geração solicitada pelo Telegram."""

import subprocess
import sys
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from typing import Literal
from uuid import uuid4

from filelock import FileLock, Timeout
from loguru import logger
from pydantic import AwareDatetime, BaseModel, Field

from src.crawler.collection import CollectionQueue, QueueItem, plan_for
from src.crawler.inventory import inspect_channels, newest_first
from src.intelligence.curator import EDITORIAL_VERSION
from src.utils.atomic_files import atomic_write_text
from src.utils.canonical_state import CanonicalState
from src.utils.channel_identity import streamer_slug
from src.utils.config import ChannelConfig, ChannelsConfig
from src.utils.job_engine import MAX_ATTEMPTS, JobEngine, Lease
from src.utils.paths import ROOT
from src.utils.processes import run_bounded
from src.utils.state_manager import StateManager


class GenerationBatch(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex, pattern=r"^[a-f0-9]{32}$")
    slugs: list[str] = Field(min_length=1)
    status: Literal["pending", "running", "retry_wait", "waiting_quota", "complete", "incomplete"] = "pending"
    retry_at: AwareDatetime | None = None
    queue: CollectionQueue | None = None
    completed: set[str] = Field(default_factory=set)
    missing: list[str] = Field(default_factory=list)
    discovery_pending: bool = False
    attempt: int = 1

    @property
    def terminal(self) -> bool:
        return self.status in {"complete", "incomplete"}

    def summary(self) -> str:
        status = {"pending": "na fila", "running": "processando", "complete": "concluído",
                  "retry_wait": "aguardando nova tentativa", "waiting_quota": "em espera pela cota",
                  "incomplete": "com pendências"}[self.status]
        count = len(self.queue.items) if self.queue else 0
        message = f"Lote {self.id[:8]} · {status} · {len(self.completed)}/{count} VODs concluídos."
        if self.missing:
            message += "\nSem VOD novo elegível: " + ", ".join(self.missing)
        if self.status == "incomplete":
            message += "\nUse /retomar para continuar o lote salvo."
        if self.retry_at:
            from zoneinfo import ZoneInfo

            due = self.retry_at.astimezone(ZoneInfo("America/Sao_Paulo"))
            message += f"\nRetomada a partir de {due:%d/%m às %H:%M} (São Paulo)."
        return message[:4000]


def recent_vods(channels: list[ChannelConfig]) -> tuple[CollectionQueue | None, list[str], bool]:
    inventories = inspect_channels(channels)
    processed = StateManager().processed_inventory(editorial_version=EDITORIAL_VERSION)
    items, missing = [], []
    pending = False
    for channel in channels:
        inventory = inventories.get(streamer_slug(channel))
        for item in newest_first(inventory.items if inventory else []):
            if item.kind != "vod" or item.history_ids & processed:
                continue
            candidate = QueueItem(item=item, curation_mode=channel.curation_mode, categories=channel.preferred_categories)
            try:
                plan_for(candidate)
            except ValueError:
                continue
            if candidate.windows():
                items.append(candidate)
                break
        else:
            missing.append(channel.name)
            pending |= bool(inventory is None or inventory.errors)
    return (CollectionQueue(items=items) if items else None), missing, pending


class TelegramGeneration:
    def __init__(self, directory: Path, channels: ChannelsConfig, *, ready: bool) -> None:
        self.path = directory / "telegram_batch.json"
        self.database = CanonicalState(directory / "cadim.sqlite3")
        self.engine = JobEngine(self.database)
        self.channels = {streamer_slug(channel): channel for channel in channels.active_channels}
        self.ready = ready
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="telegram-generation")
        self.future: Future | None = None

    def load(self) -> GenerationBatch | None:
        with self.database.connect(write=True) as connection:
            return self._current(connection)

    def _current(self, connection: Connection) -> GenerationBatch | None:
        def migrate() -> None:
            try:
                batch = GenerationBatch.model_validate_json(self.path.read_bytes())
            except FileNotFoundError:
                return
            self._write(connection, batch)
            if not batch.terminal:
                self._enqueue(connection, batch)

        self.database.import_once(connection, "telegram_batch", migrate)
        row = connection.execute(
            "SELECT payload FROM job WHERE kind = 'telegram_batch' ORDER BY updated_at DESC LIMIT 1",
        ).fetchone()
        return GenerationBatch.model_validate_json(row[0]) if row else None

    def _write(self, connection: Connection, batch: GenerationBatch) -> None:
        self.database.save_job(connection, f"telegram/{batch.id}", "telegram_batch", batch.status, batch,
                               updated_at=datetime.now(UTC).isoformat(timespec="microseconds"))

    def _enqueue(self, connection: Connection, batch: GenerationBatch) -> None:
        self.engine.enqueue_in(connection, f"telegram/{batch.id}", "telegram_batch", batch.status, batch, batch)

    def _save(self, batch: GenerationBatch, lease: Lease | None = None) -> None:
        with self.database.connect(write=True) as connection:
            if lease is None or self.engine.owns(connection, lease):
                self._write(connection, batch)

    def submit(self, selection: list[int], *, request_id: int | None = None) -> str:
        if not self.ready:
            return "Configure a curadoria em Configurações antes de iniciar a geração."
        slugs = list(self.channels)
        if not selection or any(index < 1 or index > len(slugs) for index in selection):
            return "Use /canais e depois /gerar seguido dos números dos canais. Exemplo: /gerar 1 2."
        batch = GenerationBatch(slugs=[slugs[index - 1] for index in dict.fromkeys(selection)])
        if request_id is not None:
            batch.id = sha256(f"telegram-update/{request_id}".encode()).hexdigest()[:32]
        with self.database.connect(write=True) as connection:
            previous = self._current(connection)
            if connection.execute("SELECT 1 FROM job WHERE key=?", (f"telegram/{batch.id}",)).fetchone():
                return f"Lote {batch.id[:8]} já recebido. Acompanhe com /status."
            if previous is not None and not previous.terminal:
                return "Já existe um lote em andamento. Use /status."
            self._write(connection, batch)
            self._enqueue(connection, batch)
        return f"Lote {batch.id[:8]} recebido. Você pode fechar o Telegram. Acompanhe com /status."

    def resume(self) -> str:
        with self.database.connect(write=True) as connection:
            batch = self._current(connection)
            if batch is None or batch.status not in {"incomplete", "retry_wait", "waiting_quota"}:
                return "Não há lote com pendências para retomar."
            if batch.status == "waiting_quota":
                return batch.summary()
            if not self.ready:
                return "Configure a curadoria em Configurações antes de retomar."
            batch.status = "pending"
            batch.retry_at = None
            batch.attempt += 1
            self._write(connection, batch)
            self._enqueue(connection, batch)
            self.engine.requeue_in(connection, f"telegram/{batch.id}")
        return f"Lote {batch.id[:8]} voltou para a fila."

    def tick(self) -> GenerationBatch | None:
        if self.future is not None:
            if not self.future.done():
                return self.load()
            finished, self.future = self.future, None
            finished.result()
        batch = self.load()
        if batch is not None and not batch.terminal and self.ready:
            key = f"telegram/{batch.id}"
            if any(job.key == key for job in self.engine.due("telegram_batch")):
                self.future = self.pool.submit(self._run, batch)
            elif self.engine.status(key) == "failed":
                batch.status = "incomplete"
                batch.retry_at = None
                self._save(batch)
        return batch

    def close(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _run(self, batch: GenerationBatch) -> None:
        lock = FileLock(str(self.path.with_name("telegram_generation.lock")), timeout=0)
        try:
            lock.acquire()
        except Timeout:
            return
        try:
            saved = self.load()
            if saved is not None and saved.id == batch.id and saved.attempt == batch.attempt and not saved.terminal:
                with self.database.connect(write=True) as connection:
                    lease = self.engine.claim_in(connection, f"telegram/{saved.id}")
                if lease is not None:
                    with self.engine.heartbeat(lease):
                        self._process(saved, lease)
        finally:
            lock.release()

    def _process(self, batch: GenerationBatch, lease: Lease) -> None:
        from src.curation import curation_job_key

        batch.status = "running"
        batch.retry_at = None
        self._save(batch, lease)
        pending = False
        try:
            if batch.queue is None or batch.discovery_pending:
                items = {snapshot.item.streamer_slug: snapshot for snapshot in (batch.queue.items if batch.queue else [])}
                channels = [self.channels[slug] for slug in batch.slugs if slug in self.channels and slug not in items]
                discovered, batch.missing, batch.discovery_pending = recent_vods(channels)
                for snapshot in discovered.items if discovered else []:
                    items.setdefault(snapshot.item.streamer_slug, snapshot)
                batch.queue = CollectionQueue(items=list(items.values())) if items else None
                self._save(batch, lease)
            if batch.queue is not None:
                path = self.path.with_name("telegram_vod_queue.json")
                for snapshot in batch.queue.items:
                    if snapshot.item.key in batch.completed:
                        continue
                    atomic_write_text(path, CollectionQueue(items=[snapshot]).model_dump_json())
                    try:
                        run_bounded(
                            [sys.executable, str(ROOT / "main.py"), "--pipeline", "--fila-pipeline", str(path)],
                            cwd=ROOT, timeout=10_800,
                        )
                    except (OSError, subprocess.SubprocessError) as error:
                        logger.warning("Telegram | lote {} | VOD {} adiado ({})", batch.id[:8],
                                       snapshot.item.id, type(error).__name__)
                        pending = True
                    else:
                        batch.completed.add(snapshot.item.key)
                        self._save(batch, lease)
        except Exception:
            logger.exception("Telegram | falha na geração do lote {}", batch.id[:8])
            pending = True
        incomplete = pending or batch.discovery_pending
        if incomplete and batch.queue is not None:
            batch.retry_at = self.engine.quota_deadline([
                curation_job_key(snapshot) for snapshot in batch.queue.items if snapshot.item.key not in batch.completed
            ])
        if batch.retry_at:
            batch.status, outcome = "waiting_quota", "waiting_quota"
        elif incomplete:
            batch.status = "incomplete" if lease.attempt >= MAX_ATTEMPTS else "retry_wait"
            outcome = "retry_wait"
        else:
            batch.status, outcome = "complete", "succeeded"
        with self.database.connect(write=True) as connection:
            if self.engine.finish_in(connection, lease, outcome, retry_at=batch.retry_at,
                                     failure="stage_pending" if incomplete else None):
                if batch.status == "retry_wait":
                    row = connection.execute("SELECT retry_at FROM job_execution WHERE job_key=?", (lease.key,)).fetchone()
                    batch.retry_at = datetime.fromisoformat(row[0])
                self._write(connection, batch)
