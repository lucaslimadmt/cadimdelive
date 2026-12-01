"""Histórico persistente e exclusão mútua para o garimpo de VODs."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from typing import Annotated, Literal, Self

from filelock import FileLock, Timeout
from pydantic import AwareDatetime, BaseModel, Field, model_validator

from src.crawler.models import Vod
from src.utils.atomic_files import atomic_write_text
from src.utils.canonical_state import CanonicalState, default_state_dir
from src.utils.config import Platform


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
    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else default_state_dir() / "processed_vods.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_dir = self.path.parent / ".locks"
        self.lock_dir.mkdir(exist_ok=True)
        self.database = CanonicalState(self.path.parent / "cadim.sqlite3")

    def _import(self, connection: Connection) -> None:
        def migrate() -> None:
            try:
                state = ProcessedState.model_validate_json(self.path.read_bytes())
            except FileNotFoundError:
                state = ProcessedState()
                atomic_write_text(self.path, state.model_dump_json(indent=2) + "\n")
            for group in state.channels.values():
                for entry in group.values():
                    self._store(connection, entry)

        self.database.import_once(connection, "processed_vods", migrate)

    def _store(self, connection: Connection, entry: ProcessedVod) -> None:
        key = self.database.upsert_vod(connection, entry.vod)
        connection.execute(
            """INSERT INTO vod_result VALUES (?, ?, ?)
               ON CONFLICT(streamer_slug, vod_key) DO UPDATE SET payload = excluded.payload""",
            (entry.vod.streamer_slug, key, entry.model_dump_json()),
        )

    def _entries(self, streamer_slug: str | None = None) -> list[ProcessedVod]:
        with self.database.connect(write=True) as connection:
            self._import(connection)
            rows = (connection.execute("SELECT payload FROM vod_result WHERE streamer_slug = ?", (streamer_slug,))
                    if streamer_slug is not None else connection.execute("SELECT payload FROM vod_result"))
            return [ProcessedVod.model_validate_json(payload) for payload, in rows]

    def processed_ids(self, streamer_slug: str) -> set[str]:
        return {entry.vod.id for entry in self._entries(streamer_slug)}

    def is_processed(self, streamer_slug: str, vod_id: str) -> bool:
        return vod_id in self.processed_ids(streamer_slug)

    def processed_inventory(self, *, editorial_version: str | None = None) -> set[tuple[Platform, str]]:
        """Identidades de origem, inclusive quando o canal foi cadastrado por outro alias."""
        return {(entry.vod.platform, entry.vod.id) for entry in self._entries()
                if editorial_version is None or entry.method != "curation" or entry.editorial_version == editorial_version}

    def mark_completed(self, entry: ProcessedVod) -> None:
        with self.database.connect(write=True) as connection:
            self.complete_in(connection, entry)

    def complete_in(self, connection: Connection, entry: ProcessedVod) -> None:
        self._import(connection)
        row = connection.execute("SELECT payload FROM vod_result WHERE streamer_slug = ? AND vod_key = ?",
                                 (entry.vod.streamer_slug, f"{entry.vod.platform}/{entry.vod.id}")).fetchone()
        previous = ProcessedVod.model_validate_json(row[0]) if row else None
        if previous is None or (entry.method == "curation" and entry.editorial_version is not None
                                and (previous.method != "curation" or previous.editorial_version != entry.editorial_version
                                     or previous.outcome != entry.outcome or previous.clips_count != entry.clips_count)):
            self._store(connection, entry)

    def recent_history(self, limit: int = 20, *, streamer_slug: str | None = None) -> list[ProcessedVod]:
        return sorted(self._entries(streamer_slug), key=lambda entry: entry.completed_at, reverse=True)[:max(0, limit)]

    @contextmanager
    def claim(self, vod: Vod) -> Iterator[bool]:
        with self.lock_vod(vod) as acquired:
            yield acquired and (vod.platform, vod.id) not in self.processed_inventory()

    @contextmanager
    def lock_vod(self, vod: Vod) -> Iterator[bool]:
        """Serializa alterações no mesmo VOD durante garimpo e edição."""
        identity = f"{vod.platform}/{vod.id}"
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
