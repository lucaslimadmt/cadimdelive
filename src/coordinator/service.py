"""Acesso à fila de render no loopback da VM. O PC usa um túnel SSH."""

import json
import re
from argparse import ArgumentParser
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from shutil import copyfileobj
from sqlite3 import Error as SQLiteError
from tempfile import TemporaryDirectory
from uuid import UUID

from loguru import logger

from src.coordinator.render_queue import MAX_MEDIA_BYTES, PORT, RenderQueue, worker_token
from src.crawler.curation_media import MediaTools
from src.editor.curated_renderer import CleanMedia
from src.editor.vertical_renderer import RenderError
from src.utils.config import AppConfig, read_yaml
from src.utils.paths import ROOT

CHUNK = 1024 * 1024
ROUTE = re.compile(r"^/v1/render/([a-f0-9]{32})/(source|renew|result|fail)$")


class Coordinator(ThreadingHTTPServer):
    def __init__(self, queue: RenderQueue, tools: MediaTools, token: str, port: int) -> None:
        self.queue, self.tools = queue, tools
        self.authorization = f"Bearer {token}".encode()
        super().__init__(("127.0.0.1", port), Handler)


class Handler(BaseHTTPRequestHandler):
    server: Coordinator
    timeout = 30

    def log_message(self, *_args) -> None:
        pass

    def _json(self, status: int, payload: dict | None = None) -> None:
        body = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self) -> None:
        self._handle()

    def do_POST(self) -> None:
        self._handle()

    def do_PUT(self) -> None:
        self._handle()

    def _handle(self) -> None:
        try:
            self._dispatch()
        except (BrokenPipeError, ConnectionResetError):
            return
        except SQLiteError:
            self._json(503)
        except (OSError, ValueError, RenderError):
            self._json(422)

    def _dispatch(self) -> None:
        if not compare_digest(self.headers.get("Authorization", "").encode(), self.server.authorization):
            self._json(401)
            return
        queue = self.server.queue
        if self.path == "/v1/claim" and self.command == "POST":
            ticket = queue.claim()
            self._json(200, ticket.model_dump(mode="json")) if ticket else self._json(204)
            return
        match = ROUTE.fullmatch(self.path)
        if not match:
            self._json(404)
            return
        token = self.headers.get("X-Cadim-Lease", "")
        identity, operation = UUID(hex=match[1]), match[2]
        if not re.fullmatch(r"[a-f0-9]{32}", token) or not (offer := queue.leased(identity, token)):
            self._json(409)
        elif operation == "renew" and self.command == "POST":
            self._json(204 if queue.renew(identity, token) else 409)
        elif operation == "fail" and self.command == "POST":
            self._json(204 if queue.abandon(identity, token) else 409)
        elif operation == "source" and self.command == "GET":
            path = queue.source_path(offer.source)
            with path.open("rb") as source:
                if path.stat().st_size != offer.source_bytes:
                    self._json(409)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(offer.source_bytes))
                self.end_headers()
                copyfileobj(source, self.wfile, length=CHUNK)
        elif operation == "result" and self.command == "PUT":
            self._receive(identity, token)
        else:
            self._json(404)

    def _receive(self, identity: UUID, token: str) -> None:
        queue = self.server.queue
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= MAX_MEDIA_BYTES or self.headers.get("Transfer-Encoding"):
            self._json(413)
            return
        report = CleanMedia.model_validate_json(self.headers.get("X-Cadim-Render", ""))
        queue.spool.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="incoming-", dir=queue.spool) as scratch:
            path = Path(scratch) / "render.mp4"
            with path.open("wb") as output:
                while size:
                    piece = self.rfile.read(min(size, CHUNK))
                    if not piece:
                        raise ValueError("Transferência interrompida.")
                    output.write(piece)
                    size -= len(piece)
            self._json(204 if queue.finish(identity, token, path, report, self.server.tools) else 409)


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=PORT)
    options = parser.parse_args()
    config = read_yaml(ROOT / "config.yaml", AppConfig)
    tools = MediaTools.resolve(config.runtime.ffmpeg_location)
    with Coordinator(RenderQueue(), tools, worker_token(), options.port) as server:
        logger.info("Coordenador | fila de render no loopback, porta {}", options.port)
        server.serve_forever()


if __name__ == "__main__":
    main()
