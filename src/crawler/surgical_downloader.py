"""Download de intervalos com margem e metadados recuperáveis por trecho."""

import subprocess
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from typing import Annotated, Self

from pydantic import BaseModel, Field, ValidationError, model_validator
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError, download_range_func

from src.crawler.models import FinitePositive, Vod
from src.crawler.yt_options import yt_options
from src.intelligence.chat_radar import ClipCandidate, NonNegative
from src.utils.atomic_files import atomic_write_text
from src.utils.paths import TEMP_DIR

MARGIN_SECONDS = 10
DURATION_TOLERANCE_SECONDS = 8
MEDIA_SUFFIXES = {".mp4", ".webm", ".mkv", ".ts", ".mov", ".flv"}


class SegmentDownloadError(RuntimeError):
    """O trecho não pôde ser baixado ou validado."""


class SegmentMetadata(BaseModel):
    vod: Vod
    candidate: ClipCandidate
    source_start_seconds: NonNegative
    source_end_seconds: NonNegative
    media_duration_seconds: FinitePositive
    media_file: Annotated[str, Field(pattern=r"^trecho-\d+-\d+\.(mp4|webm|mkv|ts|mov|flv)$")]

    @model_validator(mode="after")
    def check_bounds(self) -> Self:
        if not (
            self.source_start_seconds <= self.candidate.start_seconds
            < self.candidate.end_seconds <= self.source_end_seconds <= self.vod.duration_seconds
        ):
            raise ValueError("O intervalo bruto deve conter o candidato e caber no VOD.")
        return self


def vod_directory(vod: Vod) -> Path:
    return TEMP_DIR / vod.streamer_slug / vod.id


def _media_duration(path: Path, ffprobe: str) -> float:
    try:
        result = subprocess.run(
            [
                ffprobe, "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(path),
            ],
            capture_output=True, text=True, timeout=20, check=True,
        )
        return float(result.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise SegmentDownloadError("O FFprobe não conseguiu validar o arquivo do trecho.") from error


def _existing_segment(
    path: Path, vod: Vod, candidate: ClipCandidate, start: float, end: float
) -> SegmentMetadata | None:
    try:
        metadata = SegmentMetadata.model_validate_json(path.read_bytes())
        media = path.parent / metadata.media_file
        if (
            metadata.vod.id == vod.id and metadata.vod.streamer_slug == vod.streamer_slug
            and metadata.candidate == candidate
            and metadata.source_start_seconds == start and metadata.source_end_seconds == end
            and media.is_file() and media.stat().st_size > 0
        ):
            return metadata
    except (FileNotFoundError, ValidationError):
        pass
    return None


def download_segment(vod: Vod, candidate: ClipCandidate, *, eco_mode: bool) -> SegmentMetadata:
    if candidate.end_seconds > vod.duration_seconds:
        raise SegmentDownloadError("O intervalo candidato excede a duração do VOD.")
    start = max(0, candidate.start_seconds - MARGIN_SECONDS)
    end = min(vod.duration_seconds, candidate.end_seconds + MARGIN_SECONDS)
    directory = vod_directory(vod)
    basename = f"trecho-{round(candidate.start_seconds * 1000):09d}-{round(candidate.end_seconds * 1000):09d}"
    sidecar = directory / f"{basename}.json"
    if metadata := _existing_segment(sidecar, vod, candidate, start, end):
        return metadata
    ffmpeg, ffprobe = which("ffmpeg"), which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise SegmentDownloadError("Instale FFmpeg e FFprobe e adicione a pasta bin ao Path.")
    directory.mkdir(parents=True, exist_ok=True)

    height = 480 if eco_mode else 720
    protocol = "[protocol~='^(https?|m3u8(_native)?|http_dash_segments)$']"
    fps = "[fps<=?30]" if eco_mode else ""
    video = f"[height<={height}]{fps}{protocol}"
    formats = f"bv{video}+ba{protocol}/b{video}"
    ffmpeg_input = ["-rw_timeout", "15000000"]
    if eco_mode:
        ffmpeg_input.extend(["-threads", "1"])

    with TemporaryDirectory(prefix=".download-", dir=directory) as temporary:
        staging = Path(temporary)
        options = {
            **yt_options(),
            "download_ranges": download_range_func(None, [(start, end)]),
            "external_downloader": {"default": "ffmpeg"},
            "ffmpeg_location": ffmpeg,
            "external_downloader_args": {"ffmpeg_i": ffmpeg_input},
            "concurrent_fragment_downloads": 1,
            "force_keyframes_at_cuts": False,
            "format": formats,
            "merge_output_format": "mkv",
            "paths": {"home": str(staging)},
            "outtmpl": "segment.%(ext)s",
            "noplaylist": True,
            "windowsfilenames": True,
        }
        try:
            with YoutubeDL(options) as client:
                client.extract_info(str(vod.url), download=True)
        except (DownloadError, OSError) as error:
            raise SegmentDownloadError(str(error)) from error

        files = [
            path for path in staging.glob("segment.*")
            if path.suffix in MEDIA_SUFFIXES and path.is_file() and path.stat().st_size > 0
        ]
        if len(files) != 1:
            raise SegmentDownloadError("O download não produziu um arquivo de mídia completo.")
        media = files[0]
        duration = _media_duration(media, ffprobe)
        if not (0 < duration and abs(duration - (end - start)) <= DURATION_TOLERANCE_SECONDS):
            raise SegmentDownloadError("A duração do arquivo diverge do intervalo solicitado.")
        target = directory / f"{basename}{media.suffix}"
        metadata = SegmentMetadata(
            vod=vod,
            candidate=candidate,
            source_start_seconds=start,
            source_end_seconds=end,
            media_duration_seconds=duration,
            media_file=target.name,
        )
        media.replace(target)
        atomic_write_text(sidecar, metadata.model_dump_json(indent=2) + "\n")
        return metadata
