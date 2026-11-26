"""Fila persistente de geração solicitada pelo Telegram."""

import subprocess
import sys
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Literal
from uuid import uuid4

from loguru import logger
from pydantic import BaseModel, Field

from src.crawler.collection import CollectionQueue, QueueItem, plan_for
from src.crawler.inventory import inspect_channels, newest_first
from src.intelligence.curator import EDITORIAL_VERSION
from src.utils.atomic_files import atomic_write_text
from src.utils.channel_identity import streamer_slug
from src.utils.config import ChannelConfig, ChannelsConfig
from src.utils.paths import ROOT
from src.utils.processes import run_bounded
from src.utils.state_manager import StateManager


class GenerationBatch(BaseModel):
    id: str = Field(default_factory=lambda: uuid4().hex, pattern=r"^[a-f0-9]{32}$")
    slugs: list[str] = Field(min_length=1)
    status: Literal["pending", "running", "complete", "incomplete"] = "pending"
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
                  "incomplete": "com pendências"}[self.status]
        count = len(self.queue.items) if self.queue else 0
        message = f"Lote {self.id[:8]} · {status} · {len(self.completed)}/{count} VODs concluídos."
        if self.missing:
            message += "\nSem VOD novo elegível: " + ", ".join(self.missing)
        if self.status == "incomplete":
            message += "\nUse /retomar para continuar o lote salvo."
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
        self.channels = {streamer_slug(channel): channel for channel in channels.active_channels}
        self.ready = ready
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="telegram-generation")
        self.future: Future | None = None

    def load(self) -> GenerationBatch | None:
        try:
            return GenerationBatch.model_validate_json(self.path.read_bytes())
        except FileNotFoundError:
            return None

    def _save(self, batch: GenerationBatch) -> None:
        atomic_write_text(self.path, batch.model_dump_json())

    def submit(self, selection: list[int]) -> str:
        if not self.ready:
            return "Configure GEMINI_API_KEYS no servidor antes de iniciar a geração."
        if (previous := self.load()) is not None and not previous.terminal:
            return "Já existe um lote em andamento. Use /status."
        slugs = list(self.channels)
        if not selection or any(index < 1 or index > len(slugs) for index in selection):
            return "Use /canais e depois /gerar seguido dos números dos canais. Exemplo: /gerar 1 2."
        batch = GenerationBatch(slugs=[slugs[index - 1] for index in dict.fromkeys(selection)])
        self._save(batch)
        return f"Lote {batch.id[:8]} recebido. Você pode fechar o Telegram. Acompanhe com /status."

    def resume(self) -> str:
        batch = self.load()
        if batch is None or batch.status != "incomplete":
            return "Não há lote com pendências para retomar."
        if not self.ready:
            return "Configure GEMINI_API_KEYS no servidor antes de retomar."
        batch.status = "pending"
        batch.attempt += 1
        self._save(batch)
        return f"Lote {batch.id[:8]} voltou para a fila."

    def tick(self) -> GenerationBatch | None:
        if self.future is not None:
            if not self.future.done():
                return self.load()
            finished, self.future = self.future, None
            finished.result()
        batch = self.load()
        if batch is not None and not batch.terminal and self.ready:
            self.future = self.pool.submit(self._run, batch)
        return batch

    def close(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _run(self, batch: GenerationBatch) -> None:
        batch.status = "running"
        self._save(batch)
        pending = False
        try:
            if batch.queue is None or batch.discovery_pending:
                items = {snapshot.item.streamer_slug: snapshot for snapshot in (batch.queue.items if batch.queue else [])}
                channels = [self.channels[slug] for slug in batch.slugs if slug in self.channels and slug not in items]
                discovered, batch.missing, batch.discovery_pending = recent_vods(channels)
                for snapshot in discovered.items if discovered else []:
                    items.setdefault(snapshot.item.streamer_slug, snapshot)
                batch.queue = CollectionQueue(items=list(items.values())) if items else None
                self._save(batch)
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
                        self._save(batch)
        except Exception:
            logger.exception("Telegram | falha na geração do lote {}", batch.id[:8])
            pending = True
        batch.status = "incomplete" if pending or batch.discovery_pending else "complete"
        self._save(batch)
