"""Extração de áudio e download por intervalo para a curadoria."""

import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cached_property
from math import isfinite
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from time import monotonic
from threading import Event

from loguru import logger
from pydantic import BaseModel

from src.crawler.collection import CollectionPlan
from src.crawler.surgical_downloader import MEDIA_SUFFIXES
from src.crawler.yt_options import CURATION_AUDIO_FORMAT, curation_video_format
from src.utils.atomic_files import replace_file
from src.utils.curation_window import CurationWindow
from src.utils.paths import ROOT
from src.utils.performance import measure
from src.utils.processes import run_bounded
from src.utils.progress import TRANSFER_TEMPLATE, ProgressCallback, media_events

AUDIO_SUFFIXES = {".m4a", ".mka", ".mp4", ".webm", ".mkv", ".ogg", ".aac", ".opus", ".ts"}
PREVIEW_HEIGHT = 360


class MediaTools(BaseModel):
    ffmpeg: Path
    ffprobe: Path

    @classmethod
    def resolve(cls, location: str | None) -> "MediaTools":
        folder = Path(location).expanduser() if location else None
        if folder and folder.is_file():
            folder = folder.parent
        search_path = str((ROOT / folder).resolve()) if folder else None
        values = [which(name, path=search_path) for name in ("ffmpeg", "ffprobe")]
        if all(values):
            tools = cls(ffmpeg=values[0], ffprobe=values[1])
            try:
                for executable in (tools.ffmpeg, tools.ffprobe):
                    run_bounded([str(executable), "-version"], cwd=ROOT, timeout=5, capture=True)
                return tools
            except (OSError, subprocess.SubprocessError):
                pass
        raise ValueError("Instale FFmpeg e FFprobe. Adicione a pasta bin ao PATH, reinicie o painel "
                         "ou informe a pasta em runtime.ffmpeg_location no config.yaml.")


def download_args(plan: CollectionPlan, *, audio: bool, output: Path, tools: MediaTools,
                  eco_mode: bool, section: tuple[float, float] | None = None,
                  track_progress: bool = False, height_limit: int | None = None) -> list[str]:
    item = plan.snapshot.item
    live = item.kind == "live"
    if not audio and section is None:
        raise ValueError("O download de vídeo exige início e fim.")
    if section is None and live:
        section = (0, plan.end_seconds)
    if section and not (0 <= section[0] < section[1] <= plan.end_seconds):
        raise ValueError("O intervalo solicitado excede a janela da transmissão.")
    height = height_limit or (480 if eco_mode else 720)
    fmt = CURATION_AUDIO_FORMAT if audio else curation_video_format(height)
    args = [
        sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-playlist",
        "--windows-filenames", "--abort-on-unavailable-fragments", "--socket-timeout", "12",
        "--retries", "1", "--fragment-retries", "1", "--ffmpeg-location", str(tools.ffmpeg),
        "-f", fmt, "-o", str(output),
    ]
    args += ["--progress", "--newline", "--progress-template", TRANSFER_TEMPLATE] if track_progress else ["--no-progress"]
    if audio:
        args += ["--extract-audio", "--audio-format", "m4a", "--format-sort-force", "--format-sort", "res"]
    if not live:
        args += ["--match-filter", "!is_live"]
    if live and item.platform in {"youtube", "twitch"}:
        args.append("--live-from-start")
    if section:
        start, end = section
        ffmpeg_log = "ffmpeg:-hide_banner -nostats -loglevel warning"
        if track_progress:
            ffmpeg_log += " -progress pipe:1"
        args += ["--downloader", "ffmpeg", "--downloader-args", "ffmpeg_i:-rw_timeout 15000000",
                 "--downloader-args", ffmpeg_log,
                 "--download-sections", f"*{start:.3f}-{end:.3f}"]
        if audio and start:
            args += ["--downloader-args", "ffmpeg_o:-vn -c:a aac"]
        if not audio or start:
            args.append("--force-keyframes-at-cuts")
    return [*args, "--", str(item.archive_url if live else item.page_url)]


class IncompleteMedia(ValueError):
    """O arquivo recebido não contém a mídia prevista."""


def probe_media(path: Path, tools: MediaTools, *, audio: bool) -> float:
    try:
        output = run_bounded([
            str(tools.ffprobe), "-v", "error", "-show_entries", "format=duration:stream=codec_type",
            "-of", "json", str(path),
        ], cwd=ROOT, timeout=20, capture=True)
        metadata = json.loads(output)
    except (subprocess.CalledProcessError, ValueError) as error:
        raise IncompleteMedia("O FFprobe não conseguiu ler o arquivo recebido.") from error
    tracks = {stream.get("codec_type") for stream in metadata.get("streams", [])}
    duration = float(metadata.get("format", {}).get("duration", "nan"))
    if not isfinite(duration) or duration <= 0 or "audio" not in tracks or ("video" in tracks) == audio:
        raise IncompleteMedia("O FFprobe não confirmou as faixas e a duração esperadas.")
    return duration


def download_media(plan: CollectionPlan, directory: Path, name: str, tools: MediaTools, *,
                   audio: bool, eco_mode: bool, section: tuple[float, float] | None = None,
                   reuse_existing: bool = True, on_progress: ProgressCallback | None = None,
                   window: CurationWindow | None = None, editorial: bool = False,
                   cancel: Event | None = None, height_limit: int | None = None,
                   max_seconds: float | None = None) -> tuple[Path, float]:
    directory.mkdir(parents=True, exist_ok=True)
    expected = section[1] - section[0] if section else plan.end_seconds
    timeout = max(180, min(21_600, expected * 1.5)) if audio else 240
    if max_seconds is not None:
        timeout = min(timeout, max_seconds)
    if window:
        timeout = window.budget(timeout, editorial=editorial, reserve=0 if editorial else 120)
    suffixes = AUDIO_SUFFIXES if audio else MEDIA_SUFFIXES
    for existing in (directory.glob(f"{name}.*") if reuse_existing else ()):
        if existing.suffix.lower() in suffixes:
            try:
                duration = probe_media(existing, tools, audio=audio)
                if abs(duration - expected) <= (8 if audio else 2):
                    return existing, duration
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
    deadline = monotonic() + timeout
    events = (media_events(expected, lambda value: on_progress(min(value, 0.99)),
                           lambda line: logger.info("yt-dlp | {}", line))
              if on_progress is not None else None)
    stage = "download de áudio" if audio else "download de trecho"
    with measure(stage, plan.snapshot.item.id), TemporaryDirectory(prefix=".curation-", dir=directory) as temporary:
        staging = Path(temporary)
        offset_file = staging / "offset.txt"
        native = False
        try:
            run_bounded(download_args(plan, audio=audio, tools=tools, eco_mode=eco_mode,
                                      track_progress=events is not None, height_limit=height_limit,
                                      section=section, output=staging / "media.%(ext)s"),
                        cwd=ROOT, timeout=timeout, on_line=events, cancel=cancel)
        except subprocess.CalledProcessError:
            if plan.mode != "youtube_live":
                raise
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise
            start, end = section or (0, plan.end_seconds)
            logger.info("YouTube | tentando fragmentos nativos entre {:.3f}s e {:.3f}s", start, end)
            run_bounded([
                sys.executable, "-m", "src.crawler.youtube_snapshot", str(plan.snapshot.item.archive_url),
                str(end), str(height_limit or (480 if eco_mode else 720)), str(staging / "native.%(ext)s"),
                "audio" if audio else "video", str(start), str(offset_file), str(tools.ffmpeg),
            ], cwd=ROOT, timeout=remaining, on_line=events, cancel=cancel)
            native = True
        matches = [path for path in staging.glob("native.*" if native else "media.*")
                   if path.suffix.lower() in suffixes]
        if len(matches) != 1:
            raise IncompleteMedia("O download não produziu um único arquivo de mídia.")
        media = matches[0]
        if native:
            offset = float(offset_file.read_text(encoding="utf-8"))
            trimmed = staging / ("window.m4a" if audio else "window.mkv")
            codec = ["-map", "0:a:0", "-vn", "-c:a", "aac"] if audio else [
                "-c:v", "libx264", "-preset", "veryfast", "-threads", "2" if eco_mode else "4", "-c:a", "aac",
            ]
            run_bounded([
                str(tools.ffmpeg), "-v", "error", "-nostdin", "-i", str(media), "-ss", str(offset),
                "-t", str(expected), *codec, str(trimmed),
            ], cwd=ROOT, timeout=window.budget(300, editorial=editorial, reserve=0 if editorial else 120)
                if window else max(120, timeout), cancel=cancel)
            media = trimmed
        duration = probe_media(media, tools, audio=audio)
        if not expected - (8 if audio else 2) <= duration <= expected + (2 if audio else 1):
            raise IncompleteMedia(f"A duração recebida ({duration:.1f}s) difere do intervalo solicitado ({expected:.1f}s).")
        target = directory / f"{name}{media.suffix}"
        replace_file(media, target)
        if on_progress is not None:
            on_progress(1.0)
        return target, duration


@dataclass(frozen=True)
class PreviewInput:
    url: str = field(repr=False)
    headers: dict[str, str] = field(repr=False)


def _resolve_preview_inputs(plan: CollectionPlan, timeout: float) -> tuple[PreviewInput, ...] | None:
    item = plan.snapshot.item
    live = item.kind == "live"
    args = [
        sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-playlist", "--skip-download",
        "--dump-single-json", "--socket-timeout", "12", "--retries", "1",
        "-f", curation_video_format(PREVIEW_HEIGHT),
    ]
    if not live:
        args += ["--match-filter", "!is_live"]
    if live and item.platform == "twitch":
        args.append("--live-from-start")
    url = str(item.archive_url if live else item.page_url)
    info = json.loads(run_bounded([*args, "--", url], cwd=ROOT, timeout=timeout, capture=True))
    if not isinstance(info, dict) or not info:
        raise ValueError("O yt-dlp não retornou metadados do VOD.")
    if not live and info.get("is_live"):
        raise ValueError("O item consultado ainda está ao vivo.")

    formats = info.get("requested_formats") or [info]
    if not isinstance(formats, list) or len(formats) > 2:
        return None
    inputs = []
    for entry in formats:
        if not isinstance(entry, dict):
            return None
        source = entry.get("url")
        if (entry.get("protocol") not in {"http", "https", "m3u8", "m3u8_native"}
                or not isinstance(source, str) or not source.startswith(("http://", "https://"))):
            return None
        raw_headers = entry.get("http_headers") or info.get("http_headers") or {}
        if not isinstance(raw_headers, dict):
            return None
        headers = {name: value for name, value in raw_headers.items()
                   if isinstance(value, str) and not any(char in name + value for char in "\r\n")}
        inputs.append(PreviewInput(url=source, headers=headers))
    return tuple(inputs)


class PreviewDownloader:
    """Reutiliza as faixas selecionadas do VOD enquanto o Olheiro baixa os intervalos."""

    def __init__(self, plan: CollectionPlan, tools: MediaTools, window: CurationWindow | None, *, fps: float,
                 budget: Callable[[float], float] | None = None):
        self.plan = plan
        self.tools = tools
        self.window = window
        self.fps = fps
        self.budget = budget

    def _budget(self, seconds: float) -> float:
        if self.budget:
            return self.budget(seconds)
        return self.window.budget(seconds, editorial=True) if self.window else seconds

    @cached_property
    def _inputs(self) -> tuple[PreviewInput, ...] | str | None:
        # A captura desde o início da live do YouTube precisa do fluxo de fragmentos nativos.
        if self.plan.mode == "youtube_live":
            return None
        item = self.plan.snapshot.item
        identity = item.archive_id if item.kind == "live" else item.id
        logger.info("Prévia | {} | VOD {} | resolvendo faixas até {}p", item.platform, identity, PREVIEW_HEIGHT)
        try:
            inputs = _resolve_preview_inputs(self.plan, self._budget(45))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            reason = f"falha ao resolver a origem das prévias ({type(error).__name__})"
            logger.warning("Prévia | {} | VOD {} | {}", item.platform, identity, reason)
            return reason
        if inputs is None:
            logger.info("Prévia | {} | VOD {} | formato direto indisponível; usando coleta por intervalo",
                        item.platform, identity)
        return inputs

    def download(self, section: tuple[float, float], directory: Path, *, legacy_id: str | None = None,
                 on_progress: ProgressCallback | None = None) -> Path:
        start, end = section
        if not 0 <= start < end <= self.plan.end_seconds:
            raise ValueError("O intervalo da prévia excede a janela da transmissão.")
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"preview_{start:.3f}_{end:.3f}.mp4"
        if not (target.is_file() and target.stat().st_size) and legacy_id:
            legacy = directory / f"{legacy_id}.mp4"
            if legacy.is_file() and legacy.stat().st_size:
                replace_file(legacy, target)
        if target.is_file() and target.stat().st_size:
            logger.debug("Prévia | cache | {}", target.name)
            if on_progress:
                on_progress(1.0)
            return target

        inputs = self._inputs
        if isinstance(inputs, str):
            raise ValueError(inputs)
        with (measure("prévia 360p", f"{self.plan.snapshot.item.id}/{start:.3f}-{end:.3f}"),
              TemporaryDirectory(prefix=".curation-preview-", dir=directory) as scratch):
            staging = Path(scratch)
            output = staging / "preview.mp4"
            args = [str(self.tools.ffmpeg), "-nostdin", "-v", "error"]
            expected = end - start
            if inputs is None:
                source, _ = download_media(
                    self.plan, staging, "source", self.tools, audio=False, eco_mode=True,
                    height_limit=PREVIEW_HEIGHT, section=section, window=self.window, editorial=True,
                    max_seconds=self._budget(65),
                    on_progress=(lambda value: on_progress(.9 * value)) if on_progress else None,
                )
                args += ["-i", str(source), "-map", "0:v:0", "-map", "0:a:0"]
            else:
                for track in inputs:
                    args += ["-rw_timeout", "15000000", "-ss", f"{start:.3f}", "-t", f"{expected:.3f}"]
                    if track.headers:
                        headers = "".join(f"{name}: {value}\r\n" for name, value in track.headers.items())
                        args += ["-headers", headers]
                    args += ["-i", track.url]
                args += ["-map", "0:v:0", "-map", "1:a:0" if len(inputs) == 2 else "0:a:0"]

            args += [
                "-t", f"{expected:.3f}", "-vf", rf"scale=-2:min({PREVIEW_HEIGHT}\,ih),fps={self.fps}",
                "-c:v", "libx264", "-preset", "veryfast", "-threads", "2", "-b:v", "95k", "-maxrate", "120k",
                "-bufsize", "240k", "-pix_fmt", "yuv420p", "-ac", "1", "-ar", "16000",
                "-c:a", "aac", "-b:a", "32k", "-movflags", "+faststart",
            ]
            events = None
            if inputs is not None and on_progress:
                args += ["-progress", "pipe:1", "-nostats"]
                events = media_events(expected, lambda value: on_progress(min(.99, value)), lambda _: None)
            try:
                run_bounded([*args, str(output)], cwd=staging, timeout=self._budget(65 if inputs else 35),
                            on_line=events, capture=events is None)
            except subprocess.SubprocessError as error:
                # Os argumentos do FFmpeg podem conter URLs de reprodução assinadas.
                raise ValueError(f"Falha no FFmpeg ao gerar a prévia ({type(error).__name__}).") from None
            duration = probe_media(output, self.tools, audio=False)
            if not expected - 2 <= duration <= expected + 1:
                raise ValueError(f"A prévia recebeu {duration:.1f}s para um intervalo de {expected:.1f}s.")
            replace_file(output, target)
        if on_progress:
            on_progress(1.0)
        return target
