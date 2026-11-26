"""Histórico persistente e exclusão mútua para o garimpo de VODs."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal, Self

from filelock import FileLock, Timeout
from pydantic import AwareDatetime, BaseModel, Field, model_validator

from src.crawler.models import Vod
from src.utils.atomic_files import atomic_write_text
from src.utils.config import Platform
from src.utils.paths import STATE_DIR


class ProcessedVod(BaseModel):
    vod: Vod
    completed_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    outcome: Literal["downloaded", "no_peaks", "sem_bons_momentos"]
    clips_count: Annotated[int, Field(ge=0)]
    method: Literal["curation"] | None = None
    editorial_version: str | None = None

    @model_validator(mode="after")
    def check_outcome(self) -> Self:
        if (self.clips_count > 0) != (self.outcome == "downloaded"):
            raise ValueError("O resultado deve corresponder ao número de trechos salvos.")
        return self


class ProcessedState(BaseModel):
    channels: dict[str, dict[str, ProcessedVod]] = Field(default_factory=dict)


class StateManager:
    def __init__(self, path: Path = STATE_DIR / "processed_vods.json") -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_dir = path.parent / ".locks"
        self.lock_dir.mkdir(exist_ok=True)
        self.write_lock = FileLock(str(path.with_suffix(".lock")), timeout=10)

    def _read(self) -> ProcessedState:
        try:
            return ProcessedState.model_validate_json(self.path.read_bytes())
        except FileNotFoundError:
            return ProcessedState()

    def processed_ids(self, streamer_slug: str) -> set[str]:
        with self.write_lock:
            return set(self._read().channels.get(streamer_slug, {}))

    def is_processed(self, streamer_slug: str, vod_id: str) -> bool:
        return vod_id in self.processed_ids(streamer_slug)

    def processed_inventory(self, *, editorial_version: str | None = None) -> set[tuple[Platform, str]]:
        """Identidades de origem, inclusive quando o canal foi cadastrado por outro alias."""
        with self.write_lock:
            state = self._read()
            if not self.path.exists():
                atomic_write_text(self.path, state.model_dump_json(indent=2) + "\n")
            return {(entry.vod.platform, entry.vod.id)
                    for group in state.channels.values() for entry in group.values()
                    if editorial_version is None or entry.method != "curation" or entry.editorial_version == editorial_version}

    def mark_completed(self, entry: ProcessedVod) -> None:
        with self.write_lock:
            state = self._read()
            entries = state.channels.setdefault(entry.vod.streamer_slug, {})
            previous = entries.get(entry.vod.id)
            if previous is None or (entry.method == "curation" and entry.editorial_version is not None
                                    and (previous.method != "curation" or previous.editorial_version != entry.editorial_version
                                         or previous.outcome != entry.outcome or previous.clips_count != entry.clips_count)):
                entries[entry.vod.id] = entry
                atomic_write_text(self.path, state.model_dump_json(indent=2) + "\n")

    def recent_history(self, limit: int = 20, *, streamer_slug: str | None = None) -> list[ProcessedVod]:
        with self.write_lock:
            channels = self._read().channels
        groups = channels.values() if streamer_slug is None else [channels.get(streamer_slug, {})]
        entries = (entry for group in groups for entry in group.values())
        return sorted(entries, key=lambda entry: entry.completed_at, reverse=True)[:max(0, limit)]

    @contextmanager
    def claim(self, vod: Vod) -> Iterator[bool]:
        with self.lock_vod(vod) as acquired:
            yield acquired and not self.is_processed(vod.streamer_slug, vod.id)

    @contextmanager
    def lock_vod(self, vod: Vod) -> Iterator[bool]:
        """Serializa alterações no mesmo VOD durante garimpo e edição."""
        identity = f"{vod.streamer_slug}/{vod.id}"
        digest = sha256(identity.encode("utf-8")).hexdigest()
        lock = FileLock(str(self.lock_dir / f"vod-{digest}.lock"))
        try:
            lock.acquire(timeout=0)
        except Timeout:
            yield False
            return
        try:
            yield True
        finally:
            lock.release()
