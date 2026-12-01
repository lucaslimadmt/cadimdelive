"""Renderiza na fila da VM pelo túnel SSH, sem acessar o banco remoto."""

from argparse import ArgumentParser
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import sleep

import httpx
from loguru import logger

from src.coordinator.render_queue import MAX_MEDIA_BYTES, PORT, WorkTicket, worker_token
from src.crawler.curation_media import MediaTools
from src.editor.curated_renderer import render_cut
from src.editor.vertical_renderer import RenderError
from src.utils.config import AppConfig, RuntimeConfig, read_yaml
from src.utils.job_engine import HEARTBEAT_SECONDS
from src.utils.paths import ROOT


def _run_ticket(client: httpx.Client, tools: MediaTools, runtime: RuntimeConfig, ticket: WorkTicket) -> None:
    spec = ticket.spec
    base = f"/v1/render/{spec.render_id.hex}"
    headers = {"X-Cadim-Lease": ticket.token}
    stopped, lost = Event(), Event()

    def renew() -> None:
        while not stopped.wait(HEARTBEAT_SECONDS):
            try:
                if client.post(f"{base}/renew", headers=headers).status_code != 204:
                    lost.set()
                    return
            except httpx.HTTPError:
                continue

    heartbeat = Thread(target=renew, name="cadim-remote-render-lease", daemon=True)
    heartbeat.start()
    try:
        with TemporaryDirectory(prefix="cadim-worker-") as directory:
            source, result = Path(directory) / "source.mp4", Path(directory) / "render.mp4"
            digest = sha256()
            size = 0
            with client.stream("GET", f"{base}/source", headers=headers) as reply:
                reply.raise_for_status()
                with source.open("wb") as output:
                    for piece in reply.iter_bytes():
                        size += len(piece)
                        if lost.is_set() or size > ticket.source_bytes:
                            raise ValueError("Bruto contrário ao pedido da VM.")
                        digest.update(piece)
                        output.write(piece)
            if size != ticket.source_bytes or digest.hexdigest() != ticket.source_sha256:
                raise ValueError("A assinatura do bruto diverge do pedido da VM.")
            report = render_cut(
                tools, source, result, spec.info, facecam=spec.facecam, brand=spec.brand, streamer=spec.streamer,
                hook=spec.hook, title=spec.title, render_id=spec.render_id, rendered_at=spec.rendered_at,
                eco=runtime.notebook_eco_mode, hardware=runtime.hardware_video, source_offset=spec.source_offset,
                subject_x=spec.subject_x, transcript=spec.transcript, transcript_start=spec.transcript_start,
                delegate=False,
            )
            if lost.is_set():
                raise ValueError("O pedido de render voltou para a VM.")
            length = result.stat().st_size
            if not 0 < length <= MAX_MEDIA_BYTES:
                raise ValueError("Resultado fora do limite de transferência.")
            with result.open("rb") as stream:
                reply = client.put(f"{base}/result", content=stream,
                                   headers={**headers, "Content-Length": str(length),
                                            "X-Cadim-Render": report.model_dump_json()})
                reply.raise_for_status()
            logger.info("Worker PC | render {} aceito pela VM | {}", spec.render_id, report.encoder)
    except (OSError, ValueError, RenderError, httpx.HTTPError) as error:
        logger.warning("Worker PC | render {} devolvido à VM ({})", spec.render_id, type(error).__name__)
        try:
            client.post(f"{base}/fail", headers=headers)
        except httpx.HTTPError:
            pass
    finally:
        stopped.set()
        heartbeat.join(timeout=2)


def work_once(client: httpx.Client, tools: MediaTools, runtime: RuntimeConfig) -> bool:
    response = client.post("/v1/claim")
    if response.status_code == 204:
        return False
    response.raise_for_status()
    _run_ticket(client, tools, runtime, WorkTicket.model_validate_json(response.content))
    return True


def main() -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--once", action="store_true")
    options = parser.parse_args()
    config = read_yaml(ROOT / "config.yaml", AppConfig)
    tools = MediaTools.resolve(config.runtime.ffmpeg_location)
    with httpx.Client(base_url=f"http://127.0.0.1:{options.port}", trust_env=False,
                      headers={"Authorization": f"Bearer {worker_token()}"},
                      timeout=httpx.Timeout(35, connect=5)) as client:
        while True:
            try:
                busy = work_once(client, tools, config.runtime)
            except (httpx.HTTPError, ValueError) as error:
                if isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 401:
                    logger.error("Worker PC | confira o token de render do PC e da VM.")
                    return 1
                logger.warning("Worker PC | coordenador indisponível ({})", type(error).__name__)
                if options.once:
                    return 1
                busy = False
            if options.once:
                return 0
            if not busy:
                sleep(5)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(0) from None
