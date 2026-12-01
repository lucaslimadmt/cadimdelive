import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from threading import Barrier

import pytest

from scripts.migrar_estado import export_legacy, migrate
from src.editor import curated_processing as renderer
from src.intelligence.scoring import CalibrationStore, Feedback, History
from src.uploader.scheduler import UploadLedger, UploadStore
from src.uploader.telegram_generation import TelegramGeneration
from src.utils.canonical_state import CanonicalState
from src.utils.config import ChannelsConfig
from src.utils.state_manager import ProcessedState, ProcessedVod, StateManager
from test_consolidated_editorial import _ready
from test_panel_inventory import channel


def test_migration_is_idempotent_and_legacy_files_remain_untouched(tmp_path):
    state = tmp_path / "state"
    feedback = tmp_path / "calibration"
    state.mkdir()
    feedback.mkdir()
    clip = _ready(1, 90)
    vod = clip.metadata.source.vod
    result = ProcessedVod(vod=vod, outcome="downloaded", clips_count=1)
    record = clip.record("youtube", "scheduled", datetime.now(UTC) + timedelta(hours=1))
    choice = Feedback(clip_id=record.clip_id, title=record.title, approved=True)
    legacy = {
        state / "processed_vods.json": ProcessedState(channels={vod.streamer_slug: {vod.id: result}}).model_dump_json(),
        state / "scheduled_clips.json": UploadLedger(clips={record.key: record}).model_dump_json(),
        feedback / "history.json": History(choices=[choice]).model_dump_json(),
    }
    for file, content in legacy.items():
        file.write_text(content, encoding="utf-8")
    args = (state, feedback, tmp_path / "output", tmp_path / "temp")
    initial = migrate(*args)
    assert initial["vod_result"] == initial["publish_job"] == initial["feedback"] == 1
    assert migrate(*args) == initial
    assert StateManager(state / "processed_vods.json").recent_history() == [result]
    assert UploadStore(state / "scheduled_clips.json").records() == {record.key: record}
    export = tmp_path / "export"
    export_legacy(state, export)
    assert UploadLedger.model_validate_json((export / "state/scheduled_clips.json").read_bytes()).clips == {record.key: record}
    assert History.model_validate_json((export / "calibration/history.json").read_bytes()).choices == [choice]
    for file, content in legacy.items():
        assert file.read_text(encoding="utf-8") == content


def test_feedback_failure_rolls_back_both_platforms(tmp_path, monkeypatch):
    store = UploadStore(tmp_path / "scheduled_clips.json")
    clip = _ready(1, 90)
    feedback = Feedback(clip_id=clip.metadata.clip_id, title=clip.metadata.title, approved=True)
    record_in = CalibrationStore.record_in

    def interrupt(calibration, connection, item, **kwargs):
        record_in(calibration, connection, item, **kwargs)
        raise RuntimeError("falha simulada")

    with monkeypatch.context() as patched:
        patched.setattr(CalibrationStore, "record_in", interrupt)
        with pytest.raises(RuntimeError, match="simulada"):
            store.review_clip(clip, ["youtube", "tiktok"], "approved", feedback=feedback)
    assert store.records() == {}
    with store.database.connect() as connection:
        assert connection.execute("SELECT count(*) FROM feedback").fetchone() == (0,)
    store.review_clip(clip, ["youtube", "tiktok"], "approved", feedback=feedback)
    store.review_clip(clip, ["youtube", "tiktok"], "approved", feedback=feedback)
    assert len(store.records()) == 2
    with store.database.connect() as connection:
        assert connection.execute("SELECT count(*), max(render_id) FROM feedback").fetchone() == (
            1, str(clip.metadata.render_id),
        )


def test_concurrent_publishers_cannot_reserve_the_same_utc_slot(tmp_path):
    path = tmp_path / "scheduled_clips.json"
    time = datetime.now(UTC) + timedelta(hours=1)
    gate = Barrier(2)

    def save(identifier):
        store = UploadStore(path)
        slot = time.astimezone(timezone(timedelta(hours=-3))) if identifier == 1 else time
        record = _ready(identifier, 90).record("youtube", "scheduled", slot)
        gate.wait(timeout=10)
        try:
            store.save(record, expected=None)
        except ValueError as error:
            assert "horário já foi reservado" in str(error)
            return False
        return True

    with ThreadPoolExecutor(2) as workers:
        results = list(workers.map(save, (1, 2)))
    assert sum(results) == len(UploadStore(path).records()) == 1


def test_sqlite_rolls_back_if_the_process_dies_mid_transaction(tmp_path):
    database = CanonicalState(tmp_path / "cadim.sqlite3")
    with database.connect(write=True) as connection:
        connection.execute("INSERT INTO migration VALUES ('committed')")
    child = subprocess.run(
        [sys.executable, "-c",
         "import os, sqlite3, sys\n"
         "db = sqlite3.connect(sys.argv[1])\n"
         "db.execute(\"INSERT INTO migration VALUES ('uncommitted')\")\n"
         "os._exit(27)\n", str(database.path)], timeout=15,
    )
    assert child.returncode == 27
    with CanonicalState(database.path).connect() as connection:
        assert connection.execute("SELECT name FROM migration").fetchall() == [("committed",)]
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_interruption_between_promoting_mp4_and_manifest_is_recoverable(tmp_path, monkeypatch):
    export = _ready(1, 90).metadata
    output = tmp_path / "1.mp4"
    staging = tmp_path / ".1.pending"
    staging.mkdir()
    staged = staging / "clip.mp4"
    staged.write_bytes(b"MP4 de teste")
    stat = staged.stat()
    export = export.model_copy(update={"media_path": f"{tmp_path.name}/1.mp4", "file_size": stat.st_size,
                                       "file_modified_ns": stat.st_mtime_ns})
    draft = staging / "clip.json"
    draft.write_text(export.model_dump_json(), encoding="utf-8")
    replace = renderer.replace_file

    def interrupt(source, target):
        if target.suffix == ".json":
            raise OSError("interrupção simulada")
        replace(source, target)

    with monkeypatch.context() as patched:
        patched.setattr(renderer, "replace_file", interrupt)
        with pytest.raises(OSError, match="simulada"):
            renderer._finish_export(output, staging, "1")
    assert output.read_bytes() == b"MP4 de teste"
    assert draft.is_file()
    assert renderer._finish_export(output, staging, "1") == export
    assert not staging.exists()
    assert renderer.CuratedExport.model_validate_json(output.with_suffix(".json").read_bytes()) == export


def test_two_telegram_submissions_preserve_a_single_active_batch(tmp_path):
    config = ChannelsConfig(channels=[channel("kick")])
    workers = [TelegramGeneration(tmp_path, config, ready=True) for _ in range(2)]
    try:
        with ThreadPoolExecutor(2) as callers:
            responses = list(callers.map(lambda worker: worker.submit([1]), workers))
        assert sum("recebido" in response for response in responses) == 1
        left, right = (worker.load() for worker in workers)
        assert left == right and left is not None and left.status == "pending"
    finally:
        for worker in workers:
            worker.close()
