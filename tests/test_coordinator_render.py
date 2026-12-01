from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

import httpx
import pytest

from src.coordinator import render_queue
from src.coordinator.render_queue import RenderQueue, RenderSpec
from src.coordinator.service import Coordinator
from src.coordinator.worker import work_once
from src.crawler.curation_media import MediaTools
from src.editor.curated_renderer import SourceInfo, inspect_source, render_cut
from src.utils.config import AppConfig, read_yaml
from src.utils.paths import ROOT
from src.utils.processes import run_bounded


def test_coordinator_fences_expired_work_and_keeps_source_private(tmp_path: Path):
    now = [datetime(2026, 11, 28, tzinfo=UTC)]
    queue = RenderQueue(tmp_path, tmp_path / "state", now=lambda: now[0])
    assert not queue.recent_worker()
    assert queue.claim() is None and queue.recent_worker()
    folder = tmp_path / "temp"
    folder.mkdir()
    source = folder / "source.mp4"
    source.write_bytes(b"source")
    private = tmp_path / "config"
    private.write_bytes(b"private")
    with pytest.raises(ValueError, match="só pode receber"):
        queue.source_path("temp/../config")
    config = read_yaml(ROOT / "config.yaml", AppConfig)
    identity = uuid4()
    spec = RenderSpec(render_id=identity, rendered_at=now[0], info=SourceInfo(duration=20, fps=60, has_audio=True),
                      brand=config.brand, streamer="Teste", hook="A reação mudou toda a jogada", title="Teste",
                      source_offset=0, transcript_start=0)
    queue.offer(spec, source, 300)
    ticket = queue.claim()
    assert ticket is not None and queue.claim() is None
    now[0] += timedelta(seconds=50)
    assert queue.renew(identity, ticket.token)
    assert queue.recent_worker()
    now[0] += timedelta(seconds=61)
    assert queue.status(identity)[0] == "expired"
    assert queue.end_wait(identity, tmp_path / "local.mp4") is None
    assert queue.status(identity)[0] == "failed"
    assert queue.leased(identity, ticket.token) is None
    assert not queue.renew(identity, ticket.token)
    assert not queue.result_path(identity).exists()


def test_windows_worker_transfers_validated_render_to_the_same_queue(tmp_path: Path, monkeypatch):
    config = read_yaml(ROOT / "config.yaml", AppConfig)
    try:
        tools = MediaTools.resolve(config.runtime.ffmpeg_location)
    except ValueError as error:
        pytest.skip(str(error))
    queue = RenderQueue(tmp_path, tmp_path / "state")
    source_dir = tmp_path / "temp"
    source_dir.mkdir()
    source = source_dir / "source.mp4"
    run_bounded([
        str(tools.ffmpeg), "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=330", "-t", "1.2", "-c:v", "libx264", "-c:a", "aac", str(source),
    ], cwd=source_dir, timeout=20)
    info = inspect_source(tools, source)
    identity = uuid4()
    spec = RenderSpec(render_id=identity, rendered_at=datetime.now(UTC), info=info, brand=config.brand,
                      streamer="Teste", hook="A reação mudou toda a jogada", title="Teste",
                      source_offset=0, transcript_start=0)
    monkeypatch.setenv("CADIM_COORDINATOR_RENDER", "1")
    monkeypatch.setattr(render_queue, "RenderQueue", lambda: queue)
    local = tmp_path / "local.mp4"
    local_result = render_cut(
        tools, source, local, info, facecam=None, brand=spec.brand, streamer=spec.streamer, hook=spec.hook,
        title=spec.title, render_id=uuid4(), rendered_at=spec.rendered_at, eco=False, hardware=False,
    )
    assert local_result.encoder == "libx264"
    assert not queue.recent_worker()

    token = "fixture-coordinator-secret-2026-local"
    output = tmp_path / "review.mp4"
    with Coordinator(queue, tools, token, port=0) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as client:
                assert client.post("/v1/claim").status_code == 401
                client.headers["Authorization"] = f"Bearer {token}"
                assert client.get(f"/v1/render/{identity.hex}/source").status_code == 409
                assert not work_once(client, tools, config.runtime)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    waiting = pool.submit(
                        render_cut, tools, source, output, info, facecam=None, brand=spec.brand,
                        streamer=spec.streamer, hook=spec.hook, title=spec.title, render_id=identity,
                        rendered_at=spec.rendered_at, eco=False, hardware=False,
                    )
                    deadline = monotonic() + 8
                    while not work_once(client, tools, config.runtime):
                        if monotonic() >= deadline:
                            pytest.fail("O renderer da VM não ofereceu o corte à fila.")
                        sleep(.05)
                    media = waiting.result(timeout=10)
                assert not work_once(client, tools, config.runtime)
        finally:
            server.shutdown()
            thread.join(timeout=5)
    assert media is not None and media.width == 1080 and media.height == 1920
    assert media.video_codec == "h264" and media.audio_codec == "aac"
    assert media.fps == 30
    assert output.stat().st_size > 0 and not queue.result_path(identity).exists()
    assert queue.status(identity)[0] == "succeeded"
