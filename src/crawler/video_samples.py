"""Captura quadros pontuais do VOD sem baixar a transmissão inteira."""

import json
import subprocess
import sys
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from src.crawler.collection import CollectionPlan
from src.crawler.curation_media import MediaTools
from src.utils.curation_window import CurationWindow, WindowElapsed
from src.utils.paths import ROOT
from src.utils.processes import run_bounded


class VideoSamples:
    def __init__(self, plan: CollectionPlan, tools: MediaTools, window: CurationWindow | None = None) -> None:
        self.plan, self.tools, self.window = plan, tools, window
        self._stream: tuple[str, str] | None = None
        self._resolved = False

    def _resolve(self) -> tuple[str, str] | None:
        if self._resolved:
            return self._stream
        self._resolved = True
        item = self.plan.snapshot.item
        args = [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-playlist", "--skip-download",
                "--dump-single-json", "--socket-timeout", "5", "--retries", "0",
                "-f", "worstvideo[height>=180]/worst[height>=180]/worstvideo/worst"]
        if item.kind == "live" and item.platform in {"twitch", "youtube"}:
            args.append("--live-from-start")
        try:
            info = json.loads(run_bounded(
                [*args, "--", str(item.archive_url or item.page_url)], cwd=ROOT,
                timeout=self.window.budget(12, reserve=15) if self.window else 12, capture=True,
            ))
            stream = info.get("url") or ""
            if urlsplit(stream).scheme not in {"https", "http"} or info.get("protocol") == "http_dash_segments_generator":
                return None
            headers = "".join(f"{key}: {value}\r\n" for key, value in (info.get("http_headers") or {}).items()
                              if key.lower() in {"user-agent", "referer", "origin"}
                              and isinstance(value, str) and "\r" not in value and "\n" not in value)
            self._stream = stream, headers
        except (OSError, ValueError, subprocess.SubprocessError, WindowElapsed):
            pass
        return self._stream

    def capture(self, timestamps: list[float], directory: Path, *, timeout: float = 28,
                reuse: bool = False) -> list[Path]:
        end = monotonic() + timeout
        files = []
        for index, moment in enumerate(timestamps):
            target = directory / f"frame-{index:02d}.jpg"
            if reuse and target.is_file() and target.stat().st_size:
                files.append(target)
                continue
            remaining = end - monotonic()
            if remaining <= 0 or not 0 <= moment < self.plan.end_seconds:
                break
            if not (source := self._resolve()):
                continue
            url, headers = source
            try:
                wait = min(5.0, remaining)
                if self.window:
                    wait = self.window.budget(wait, reserve=15)
                options = ["-headers", headers] if headers else []
                run_bounded([
                    str(self.tools.ffmpeg), "-nostdin", "-v", "error", "-y", "-rw_timeout", "4000000",
                    *options, "-ss", f"{moment:.3f}", "-i", url, "-an", "-frames:v", "1",
                    "-vf", "scale=640:-2", "-q:v", "4", str(target),
                ], cwd=directory, timeout=wait, capture=True)
                if target.is_file() and target.stat().st_size:
                    files.append(target)
            except (OSError, subprocess.SubprocessError, WindowElapsed):
                continue
        return files
