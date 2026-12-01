"""Fila local retomável com concessões renováveis e limites de tentativa."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from sqlite3 import Connection, Error
from threading import Event, Thread
from typing import Literal
from uuid import uuid4

from loguru import logger
from pydantic import BaseModel

from src.utils.canonical_state import CanonicalState

MAX_ATTEMPTS = 3
LEASE_SECONDS = 60
HEARTBEAT_SECONDS = 12
Outcome = Literal["succeeded", "retry_wait", "waiting_quota", "failed"]


def _timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


@dataclass(frozen=True)
class Lease:
    key: str
    token: str
    attempt: int


@dataclass(frozen=True)
class Recovery:
    key: str
    kind: str
    request: str


class JobEngine:
    def __init__(self, database: CanonicalState, *, now: Callable[[], datetime] | None = None) -> None:
        self.database = database
        self.now = now or (lambda: datetime.now(UTC))

    def enqueue_in(self, connection: Connection, key: str, kind: str, status: str, progress: BaseModel,
                   request: BaseModel, *, vod_key: str | None = None, quota_until: datetime | None = None) -> None:
        if connection.execute("SELECT 1 FROM job WHERE key = ?", (key,)).fetchone() is None:
            self.database.save_job(connection, key, kind, status, progress, vod_key=vod_key,
                                   updated_at=_timestamp(self.now()))
        connection.execute(
            "INSERT OR IGNORE INTO job_execution(job_key, request, state, retry_at) VALUES (?, ?, ?, ?)",
            (key, request.model_dump_json(), "waiting_quota" if quota_until else "queued",
             _timestamp(quota_until) if quota_until else None),
        )

    def _reap_exhausted(self, connection: Connection, now: str) -> None:
        connection.execute(
            """UPDATE job_execution SET state='failed', lease_token=NULL, lease_until=NULL,
               last_failure='worker_interrupted'
               WHERE state='running' AND lease_until <= ? AND attempts >= ?""",
            (now, MAX_ATTEMPTS),
        )

    def claim_in(self, connection: Connection, key: str, *, manual: bool = False,
                 request: BaseModel | None = None) -> Lease | None:
        instant = self.now()
        now = _timestamp(instant)
        self._reap_exhausted(connection, now)
        row = connection.execute(
            "SELECT state, attempts, lease_until, retry_at FROM job_execution WHERE job_key = ?", (key,),
        ).fetchone()
        if row is None:
            return None
        state, attempts, lease_until, retry_at = row
        if ((state == "running" and lease_until > now)
            or (state == "waiting_quota" and retry_at and retry_at > now)
            or (not manual and (state in {"failed", "succeeded"} or
                               (state == "retry_wait" and retry_at and retry_at > now)))):
            return None
        if manual and state in {"failed", "succeeded"}:
            attempts = 0
        lease = Lease(key, uuid4().hex, attempts + 1)
        connection.execute(
            """UPDATE job_execution SET state='running', attempts=?, lease_token=?, lease_until=?,
               retry_at=NULL, last_failure=NULL, request=COALESCE(?, request) WHERE job_key=?""",
            (lease.attempt, lease.token, _timestamp(instant + timedelta(seconds=LEASE_SECONDS)),
             request.model_dump_json() if request is not None else None, key),
        )
        if state == "running":
            logger.warning("Fila | {} | execução interrompida recuperada | tentativa {}", key, lease.attempt)
        return lease

    def owns(self, connection: Connection, lease: Lease) -> bool:
        return connection.execute(
            "SELECT 1 FROM job_execution WHERE job_key=? AND lease_token=? AND lease_until>?",
            (lease.key, lease.token, _timestamp(self.now())),
        ).fetchone() is not None

    def renew(self, lease: Lease) -> bool:
        with self.database.connect(write=True) as connection:
            if not self.owns(connection, lease):
                return False
            connection.execute("UPDATE job_execution SET lease_until=? WHERE job_key=?",
                               (_timestamp(self.now() + timedelta(seconds=LEASE_SECONDS)), lease.key))
            return True

    @contextmanager
    def heartbeat(self, lease: Lease) -> Iterator[None]:
        stopped = Event()

        def keep_alive() -> None:
            while not stopped.wait(HEARTBEAT_SECONDS):
                try:
                    if not self.renew(lease):
                        return
                except Error as error:
                    logger.warning("Fila | {} | renovação temporariamente indisponível ({})", lease.key, type(error).__name__)

        thread = Thread(target=keep_alive, name="cadim-job-lease", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stopped.set()
            thread.join(timeout=1)

    def finish_in(self, connection: Connection, lease: Lease, outcome: Outcome,
                  *, failure: str | None = None, retry_at: datetime | None = None) -> bool:
        if not self.owns(connection, lease):
            return False
        if outcome == "waiting_quota" and retry_at is None:
            raise ValueError("Aguardar cota exige um horário de retomada.")
        if outcome == "retry_wait":
            if lease.attempt >= MAX_ATTEMPTS:
                outcome = "failed"
            else:
                retry_at = self.now() + timedelta(seconds=15 * 2 ** (lease.attempt - 1))
        connection.execute(
            """UPDATE job_execution SET state=?, lease_token=NULL, lease_until=NULL,
               retry_at=?, last_failure=?, attempts=? WHERE job_key=?""",
            (outcome, _timestamp(retry_at) if retry_at and outcome in {"waiting_quota", "retry_wait"} else None,
             failure, 0 if outcome == "waiting_quota" else lease.attempt, lease.key),
        )
        return True

    def due(self, *kinds: str) -> list[Recovery]:
        if not kinds:
            return []
        now = _timestamp(self.now())
        with self.database.connect(write=True) as connection:
            self._reap_exhausted(connection, now)
            rows = connection.execute(
                f"""SELECT job.key, job.kind, e.request FROM job_execution e JOIN job ON job.key=e.job_key
                    WHERE job.kind IN ({','.join('?' for _ in kinds)}) AND
                    (e.state='queued' OR (e.state='running' AND e.lease_until<=?)
                     OR (e.state IN ('retry_wait', 'waiting_quota') AND e.retry_at<=?))
                    ORDER BY job.updated_at, job.key""",
                (*kinds, now, now),
            )
            return [Recovery(*row) for row in rows]

    def status(self, key: str) -> str | None:
        with self.database.connect() as connection:
            row = connection.execute("SELECT state FROM job_execution WHERE job_key=?", (key,)).fetchone()
        return row[0] if row else None

    def quota_deadline(self, keys: list[str]) -> datetime | None:
        deadlines = []
        with self.database.connect() as connection:
            for key in keys:
                row = connection.execute(
                    "SELECT retry_at FROM job_execution WHERE job_key=? AND state='waiting_quota'", (key,),
                ).fetchone()
                if row is not None:
                    retry = datetime.fromisoformat(row[0])
                    if retry > self.now():
                        deadlines.append(retry)
        return min(deadlines, default=None)

    @staticmethod
    def requeue_in(connection: Connection, key: str) -> None:
        connection.execute(
            """UPDATE job_execution SET state='queued', attempts=0, retry_at=NULL, last_failure=NULL
               WHERE job_key=? AND state IN ('retry_wait', 'failed')""",
            (key,),
        )
