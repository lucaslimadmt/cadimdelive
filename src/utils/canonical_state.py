"""SQLite local compartilhado pelo painel, pela CLI e pelo Telegram."""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel

from src.utils.paths import STATE_DIR

if TYPE_CHECKING:
    from src.crawler.models import Vod

DEFAULT_STATE_DIR = STATE_DIR
SCHEMA_VERSION = 2
SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS migration (name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS vod (
    key TEXT PRIMARY KEY, platform TEXT NOT NULL, source_id TEXT NOT NULL, payload TEXT NOT NULL,
    UNIQUE(platform, source_id)
);
CREATE TABLE IF NOT EXISTS vod_result (
    streamer_slug TEXT NOT NULL, vod_key TEXT NOT NULL REFERENCES vod(key), payload TEXT NOT NULL,
    PRIMARY KEY (streamer_slug, vod_key)
);
CREATE TABLE IF NOT EXISTS job (
    key TEXT PRIMARY KEY, kind TEXT NOT NULL, vod_key TEXT REFERENCES vod(key), status TEXT NOT NULL,
    run_id TEXT, updated_at TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS job_kind ON job(kind, updated_at);
CREATE TABLE IF NOT EXISTS candidate (
    key TEXT PRIMARY KEY, vod_key TEXT NOT NULL REFERENCES vod(key), source TEXT NOT NULL,
    status TEXT NOT NULL, payload TEXT NOT NULL, job_key TEXT REFERENCES job(key)
);
CREATE INDEX IF NOT EXISTS candidate_vod ON candidate(vod_key);
CREATE TABLE IF NOT EXISTS clip (
    key TEXT PRIMARY KEY, vod_key TEXT REFERENCES vod(key), candidate_key TEXT REFERENCES candidate(key)
);
CREATE TABLE IF NOT EXISTS revision (
    clip_key TEXT NOT NULL REFERENCES clip(key), render_id TEXT NOT NULL,
    rendered_at TEXT, payload TEXT, candidate_key TEXT REFERENCES candidate(key),
    PRIMARY KEY (clip_key, render_id)
);
CREATE TABLE IF NOT EXISTS artifact (
    owner_key TEXT NOT NULL, kind TEXT NOT NULL, path TEXT NOT NULL,
    vod_key TEXT REFERENCES vod(key), clip_key TEXT, render_id TEXT,
    PRIMARY KEY (owner_key, kind, path),
    FOREIGN KEY (clip_key, render_id) REFERENCES revision(clip_key, render_id)
);
CREATE TABLE IF NOT EXISTS feedback (
    sequence INTEGER PRIMARY KEY, clip_key TEXT NOT NULL REFERENCES clip(key),
    render_id TEXT, external_clip_id TEXT NOT NULL, active INTEGER NOT NULL CHECK (active IN (0, 1)),
    payload TEXT NOT NULL,
    UNIQUE (clip_key, render_id, payload),
    FOREIGN KEY (clip_key, render_id) REFERENCES revision(clip_key, render_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS feedback_active ON feedback(external_clip_id) WHERE active = 1;
CREATE TABLE IF NOT EXISTS publish_job (
    key TEXT PRIMARY KEY, clip_key TEXT NOT NULL REFERENCES clip(key), platform TEXT NOT NULL,
    render_id TEXT, slot TEXT, status TEXT NOT NULL, payload TEXT NOT NULL,
    FOREIGN KEY (clip_key, render_id) REFERENCES revision(clip_key, render_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS publish_slot ON publish_job(platform, slot) WHERE slot IS NOT NULL;
PRAGMA user_version = 1;
COMMIT;
"""
EXECUTION_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS job_execution (
    job_key TEXT PRIMARY KEY REFERENCES job(key),
    request TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'retry_wait', 'waiting_quota', 'succeeded', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    lease_token TEXT,
    lease_until TEXT,
    retry_at TEXT,
    last_failure TEXT,
    CHECK ((state = 'running') = (lease_token IS NOT NULL AND lease_until IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS job_execution_due ON job_execution(state, retry_at, lease_until);
PRAGMA user_version = 2;
COMMIT;
"""


def default_state_dir() -> Path:
    return DEFAULT_STATE_DIR


class CanonicalState:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else default_state_dir() / "cadim.sqlite3"

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                connection.executescript(SCHEMA)
                version = 1
            if version == 1:
                connection.executescript(EXECUTION_SCHEMA)
            elif version != SCHEMA_VERSION:
                raise RuntimeError("A versão do banco do Cadim não é compatível com este programa.")
            if write:
                connection.execute("BEGIN IMMEDIATE")
            yield connection
            if write:
                connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def import_once(connection: sqlite3.Connection, name: str, importer: Callable[[], None]) -> None:
        if connection.execute("SELECT 1 FROM migration WHERE name = ?", (name,)).fetchone() is None:
            importer()
            connection.execute("INSERT INTO migration VALUES (?)", (name,))

    @staticmethod
    def upsert_vod(connection: sqlite3.Connection, vod: "Vod") -> str:
        key = f"{vod.platform}/{vod.id}"
        connection.execute(
            """INSERT INTO vod VALUES (?, ?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET payload = excluded.payload""",
            (key, vod.platform, vod.id, vod.model_dump_json()),
        )
        return key

    @staticmethod
    def upsert_clip(connection: sqlite3.Connection, key: str, *, vod_key: str | None = None,
                    candidate_key: str | None = None, render_id: str | None = None) -> None:
        connection.execute(
            """INSERT INTO clip VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET vod_key = COALESCE(excluded.vod_key, clip.vod_key),
               candidate_key = COALESCE(excluded.candidate_key, clip.candidate_key)""",
            (key, vod_key, candidate_key),
        )
        if render_id is not None:
            connection.execute("INSERT OR IGNORE INTO revision(clip_key, render_id) VALUES (?, ?)", (key, render_id))

    @staticmethod
    def save_job(connection: sqlite3.Connection, key: str, kind: str, status: str, payload: BaseModel,
                 *, updated_at: str, vod_key: str | None = None, run_id: str | None = None) -> None:
        connection.execute(
            """INSERT INTO job VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET vod_key = COALESCE(excluded.vod_key, job.vod_key),
               status = excluded.status, run_id = excluded.run_id,
               updated_at = excluded.updated_at, payload = excluded.payload""",
            (key, kind, vod_key, status, run_id, updated_at, payload.model_dump_json()),
        )

    @staticmethod
    def save_candidate(connection: sqlite3.Connection, key: str, vod_key: str, source: str,
                       status: str, payload: BaseModel, *, job_key: str | None = None) -> None:
        connection.execute(
            """INSERT INTO candidate VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET status = excluded.status, payload = excluded.payload,
               job_key = COALESCE(excluded.job_key, candidate.job_key)""",
            (key, vod_key, source, status, payload.model_dump_json(), job_key),
        )

    @staticmethod
    def save_artifact(connection: sqlite3.Connection, owner_key: str, kind: str, path: Path, *,
                      vod_key: str, clip_key: str | None = None, render_id: str | None = None) -> None:
        connection.execute(
            "INSERT OR IGNORE INTO artifact VALUES (?, ?, ?, ?, ?, ?)",
            (owner_key, kind, str(path.resolve()), vod_key, clip_key, render_id),
        )
