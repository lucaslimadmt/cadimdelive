import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from unittest.mock import Mock

import httpx
import pytest
from loguru import logger
from pydantic import BaseModel

from src import pipeline
from src.crawler.collection import CollectionQueue
from src.curation import CurationProgress, curation_job_key, recover_saved_requests
from src.intelligence.llm_router import LLMRouter, RouterError
from src.utils.canonical_state import SCHEMA, CanonicalState
from src.utils.config import AppConfig, ChannelsConfig, EnvironmentConfig, read_yaml
from src.utils.cost_policy import QuotaStore
from src.utils.job_engine import LEASE_SECONDS, MAX_ATTEMPTS, JobEngine
from src.utils.paths import ROOT
from test_curation import item_fixture


class Work(BaseModel):
    value: int = 1


def enqueue(engine, key):
    with engine.database.connect(write=True) as connection:
        engine.enqueue_in(connection, key, "curation", "pending", Work(), Work())


def claim(engine, key, *, manual=False):
    with engine.database.connect(write=True) as connection:
        return engine.claim_in(connection, key, manual=manual)


def test_schema_v1_migrates_without_rewriting_existing_jobs(tmp_path):
    database = CanonicalState(tmp_path / "cadim.sqlite3")
    raw = sqlite3.connect(database.path)
    try:
        raw.executescript(SCHEMA)
        raw.execute("INSERT INTO job VALUES ('original', 'curation', NULL, 'done', NULL, '2026-01-01', '{}')")
        raw.commit()
    finally:
        raw.close()
    with database.connect() as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (2,)
        assert connection.execute("SELECT key, status FROM job").fetchall() == [("original", "done")]
        assert connection.execute("SELECT COUNT(*) FROM job_execution").fetchone() == (0,)


def test_parallel_claim_renew_and_fence_expired_owner(tmp_path):
    instant = datetime.now(UTC)
    engine = JobEngine(CanonicalState(tmp_path / "cadim.sqlite3"), now=lambda: instant)
    enqueue(engine, "fixture")
    gate = Barrier(2)

    def compete(_):
        gate.wait(timeout=10)
        return claim(engine, "fixture")

    with ThreadPoolExecutor(2) as workers:
        leases = [lease for lease in workers.map(compete, range(2)) if lease]
    assert len(leases) == 1
    first = leases[0]
    instant += timedelta(seconds=LEASE_SECONDS / 2)
    assert engine.renew(first)
    instant += timedelta(seconds=LEASE_SECONDS / 2 + 1)
    assert engine.due("curation") == []
    instant += timedelta(seconds=LEASE_SECONDS / 2 + 1)
    assert [job.key for job in engine.due("curation")] == ["fixture"]
    second = claim(engine, "fixture")
    assert second is not None and second.token != first.token
    with engine.database.connect(write=True) as connection:
        assert not engine.finish_in(connection, first, "succeeded")
        assert engine.finish_in(connection, second, "succeeded")
    assert engine.status("fixture") == "succeeded"


def test_quota_is_hard_wait_and_transient_attempts_are_bounded(tmp_path):
    instant = datetime.now(UTC)
    database = CanonicalState(tmp_path / "cadim.sqlite3")
    engine = JobEngine(database, now=lambda: instant)
    enqueue(engine, "fixture")
    lease = claim(engine, "fixture")
    until = instant + timedelta(hours=1)
    with database.connect(write=True) as connection:
        assert engine.finish_in(connection, lease, "waiting_quota", retry_at=until)
    reopened = JobEngine(CanonicalState(database.path), now=lambda: instant)
    assert claim(reopened, "fixture", manual=True) is None
    assert reopened.due("curation") == []
    instant = until
    for index in range(MAX_ATTEMPTS):
        lease = claim(reopened, "fixture")
        assert lease.attempt == index + 1
        with database.connect(write=True) as connection:
            assert reopened.finish_in(connection, lease, "retry_wait", failure="ReadTimeout")
        assert reopened.due("curation") == []
        instant += timedelta(seconds=61)
    assert reopened.status("fixture") == "failed"
    assert reopened.due("curation") == []
    assert claim(reopened, "fixture", manual=True).attempt == 1


def test_legacy_pending_recovers_only_matching_saved_selection_and_keeps_quota(tmp_path):
    database = CanonicalState(tmp_path / "cadim.sqlite3")
    instant = datetime.now(UTC)
    engine = JobEngine(database, now=lambda: instant)
    item = item_fixture()
    key = curation_job_key(item)
    progress = CurationProgress(status="WAITING_QUOTA", retry_after=instant + timedelta(minutes=1))
    with database.connect(write=True) as connection:
        database.save_job(connection, key, "curation", progress.status, progress, updated_at=instant.isoformat())
        database.save_job(connection, "curation/no-saved-input", "curation", "running", Work(), updated_at=instant.isoformat())
    folder = tmp_path / "filas"
    folder.mkdir()
    (folder / "stored.json").write_text(CollectionQueue(items=[item]).model_dump_json(), encoding="utf-8")
    assert recover_saved_requests(engine, temp=tmp_path / "temp") == 1
    assert recover_saved_requests(engine, temp=tmp_path / "temp") == 0
    assert engine.due("curation") == []
    assert claim(engine, key, manual=True) is None
    instant += timedelta(minutes=1)
    [pending] = engine.due("curation")
    assert pending.key == key and type(item).model_validate_json(pending.request) == item


def test_ai_conflict_logs_provider_operation_and_keeps_private_body_out(monkeypatch, tmp_path):
    response = httpx.Response(409, request=httpx.Request("POST", "https://example.invalid"),
                              json={"error": {"message": "PRIVATE_RESPONSE_SENTINEL"}})
    post = Mock(return_value=response)
    monkeypatch.setattr("src.intelligence.llm_router.httpx.post", post)
    monkeypatch.setattr(LLMRouter, "_catalog", staticmethod(lambda *a, **kw: []))
    lines = []
    sink = logger.add(lambda line: lines.append(str(line)), level="WARNING")
    try:
        router = LLMRouter(EnvironmentConfig(openrouter_api_keys="PRIVATE_KEY_SENTINEL"))
        router.quota = QuotaStore(tmp_path / "quotas.json")
        with pytest.raises(RouterError, match="HTTP 409"):
            router.ask("editorial", "mensagem", Work)
        post.assert_called_once()
        report = "".join(lines)
        assert "provedor=openrouter" in report and "operação=chat/completions" in report
        assert "PRIVATE_RESPONSE_SENTINEL" not in report and "PRIVATE_KEY_SENTINEL" not in report
    finally:
        logger.remove(sink)


def test_process_killed_after_curation_can_resume_pipeline_with_original_selection(tmp_path, monkeypatch):
    import src.curation
    import src.editor.curated_processing
    import src.utils.canonical_state as state

    folder = tmp_path / "recovery"
    queue = CollectionQueue(items=[item_fixture()])
    request = tmp_path / "selection.json"
    request.write_text(queue.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr(state, "DEFAULT_STATE_DIR", folder)
    worker = """
import os, sys
from pathlib import Path
from unittest.mock import patch
from src.crawler.collection import CollectionQueue
from src.pipeline import run_complete
from src.utils import canonical_state
from src.utils.config import AppConfig, ChannelsConfig, EnvironmentConfig, read_yaml

canonical_state.DEFAULT_STATE_DIR = Path(sys.argv[1])
queue = CollectionQueue.model_validate_json(Path(sys.argv[2]).read_bytes())
with (patch("src.curation.curate_queue", return_value=0),
      patch("src.curation.queued_manifests", return_value={Path("clip.json")}),
      patch("src.editor.curated_processing.render_curated", side_effect=lambda *a, **k: os._exit(37))):
    run_complete(read_yaml(Path("config.yaml"), AppConfig), ChannelsConfig(channels=[]),
                 EnvironmentConfig(openrouter_api_keys="fake"), queue)
"""
    child = subprocess.run([sys.executable, "-c", worker, str(folder), str(request)], cwd=ROOT, timeout=25)
    assert child.returncode == 37
    database = CanonicalState()
    assert JobEngine(database).due("pipeline") == []
    clock = lambda: datetime.now(UTC) + timedelta(seconds=LEASE_SECONDS + 2)
    monkeypatch.setattr(pipeline, "JobEngine", lambda db: JobEngine(db, now=clock))
    curate = Mock(return_value=0)
    render = Mock(return_value=0)
    monkeypatch.setattr(src.curation, "curate_queue", curate)
    monkeypatch.setattr(src.curation, "queued_manifests", lambda _: {request})
    monkeypatch.setattr(src.editor.curated_processing, "render_curated", render)
    config = read_yaml(ROOT / "config.yaml", AppConfig)
    channels, environment = ChannelsConfig(channels=[]), EnvironmentConfig(openrouter_api_keys="fake")
    assert pipeline.resume_pending(config, channels, environment) == 0
    assert pipeline.resume_pending(config, channels, environment) == 0
    curate.assert_called_once_with(queue, config, channels, environment, recovery=True)
    render.assert_called_once_with(config, channels, manifests={request}, recovery=True)
    with database.connect() as connection:
        assert connection.execute("SELECT state, attempts FROM job_execution").fetchall() == [("succeeded", 2)]
