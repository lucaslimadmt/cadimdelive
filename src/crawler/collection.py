"""Coleta isolada da fila inicial do painel, com fim congelado ao consultar."""

import subprocess
import sys
from math import ceil
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Literal, Self

from loguru import logger
from pydantic import BaseModel, Field, model_validator

from src.crawler.inventory import MediaItem
from src.crawler.chapters import Window, category_windows
from src.crawler.models import Vod
from src.crawler.vod_finder import _vod_url
from src.utils.atomic_files import atomic_write_text
from src.utils.channel_identity import streamer_slug
from src.utils.config import ChannelsConfig
from src.utils.paths import ROOT, TEMP_DIR
from src.utils.processes import run_bounded
from src.utils.state_manager import StateManager

COLLECTION_DIR = TEMP_DIR / "coletas"
Mode = Literal["vod", "live_archive", "youtube_live"]


class QueueItem(BaseModel):
    item: MediaItem
    force: bool = False
    curation_mode: Literal["full", "filtered"] = "full"
    categories: list[str] = Field(default_factory=list)

    def windows(self) -> list[Window]:
        duration = self.item.duration_seconds or 0
        if self.curation_mode == "full":
            return [(0, duration)] if duration else []
        return category_windows(self.item.chapters, self.item.category, self.categories, duration)


class CollectionQueue(BaseModel):
    items: list[QueueItem] = Field(min_length=1)


class CollectionPlan(BaseModel):
    mode: Mode
    snapshot: QueueItem

    @model_validator(mode="after")
    def check_range(self) -> Self:
        item = self.snapshot.item
        expected = "vod" if item.kind == "vod" else (
            "youtube_live" if item.platform == "youtube" else "live_archive"
        )
        if (self.mode != expected or not item.duration_seconds
            or (item.kind == "live" and (not item.archive_id or not item.archive_url))):
            raise ValueError("A origem não oferece um intervalo desde o início com fim conhecido.")
        return self

    @property
    def end_seconds(self) -> int:
        assert self.snapshot.item.duration_seconds is not None
        return self.snapshot.item.duration_seconds

    def yt_args(self) -> list[str]:
        item = self.snapshot.item
        url = str(item.archive_url if item.kind == "live" else item.page_url)
        args = ["--no-playlist", "--socket-timeout", "12", "--retries", "1", "--fragment-retries", "1"]
        if item.kind == "live":
            args += ["--downloader", "ffmpeg", "--download-sections", f"*0-{self.end_seconds}"]
            if item.platform in {"youtube", "twitch"}:
                args.append("--live-from-start")
        else:
            args += ["--match-filter", "!is_live"]
        return [*args, "--", url]


def plan_for(snapshot: QueueItem) -> CollectionPlan:
    item = snapshot.item
    mode: Mode = "vod"
    if item.kind == "live":
        mode = "youtube_live" if item.platform == "youtube" else "live_archive"
    return CollectionPlan(mode=mode, snapshot=snapshot)


def _source(plan: CollectionPlan, channels: ChannelsConfig) -> Vod:
    item = plan.snapshot.item
    for channel in channels.active_channels:
        try:
            if streamer_slug(channel) != item.streamer_slug or channel.platform != item.platform:
                continue
        except ValueError:
            continue
        identity = item.archive_id if item.kind == "live" else item.id
        assert identity is not None
        canonical = _vod_url(channel, identity)
        target = item.archive_url if item.kind == "live" else item.page_url
        if str(target) != canonical:
            raise ValueError("A URL da coleta mudou. Atualize a consulta.")
        return Vod(id=identity, streamer_slug=item.streamer_slug, channel=channel.name,
                   platform=item.platform, title=item.title, url=canonical,
                   duration_seconds=plan.end_seconds, date=item.published_on, started_at=item.started_at,
                   category=item.category, chapters=item.chapters, signals=item.signals,
                   platform_channel_id=item.platform_channel_id)
    raise ValueError("O canal está pausado ou mudou. Atualize a consulta.")


def _probe_duration(path: Path, ffprobe: str) -> float:
    result = run_bounded([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of",
                          "default=noprint_wrappers=1:nokey=1", str(path)], cwd=ROOT, timeout=20, capture=True)
    return float(result)


def _collect(plan: CollectionPlan, source: Vod, *, eco_mode: bool) -> Path:
    ffmpeg, ffprobe = which("ffmpeg"), which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise ValueError("FFmpeg e FFprobe precisam estar disponíveis no PATH.")
    item = plan.snapshot.item
    name = f"snapshot-{int(item.observed_at.timestamp())}-{plan.end_seconds}" if item.kind == "live" else "vod"
    directory = COLLECTION_DIR / source.streamer_slug / source.id
    directory.mkdir(parents=True, exist_ok=True)
    receipt = directory / f"{name}.json"
    if receipt.exists():
        candidates = [path for path in directory.glob(f"{name}.*") if path != receipt]
        if len(candidates) == 1 and candidates[0].stat().st_size > 0:
            return candidates[0]
    height = 480 if eco_mode else 720
    fmt = f"bv[height<={height}]+ba/b[height<={height}]"
    timeout = max(90, min(1800, ceil(plan.end_seconds * 1.5)))
    deadline = monotonic() + timeout
    with TemporaryDirectory(prefix=".collect-", dir=directory) as temporary:
        stage = Path(temporary).resolve()
        path = str(stage / "source.%(ext)s")
        common = [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-progress", "--no-warnings",
                  "--windows-filenames", "--abort-on-unavailable-fragments", "-f", fmt, "-o", path]
        try:
            run_bounded([*common, *plan.yt_args()], cwd=ROOT, timeout=timeout)
        except subprocess.CalledProcessError:
            if plan.mode != "youtube_live":
                raise
            left = deadline - monotonic()
            if left <= 0:
                raise
            logger.info("YouTube | testando captura finita dos fragmentos desde o início")
            run_bounded([sys.executable, "-m", "src.crawler.youtube_snapshot", str(source.url),
                         str(plan.end_seconds), str(height), str(stage / "native.%(ext)s")],
                        cwd=ROOT, timeout=left)
        files = [file for file in stage.iterdir()
                 if file.stem in {"source", "native"} and file.suffix in {".mp4", ".mkv", ".webm", ".ts", ".flv", ".mov"}]
        if len(files) != 1:
            raise ValueError("A coleta não produziu um arquivo completo.")
        media = files[0]
        if item.kind == "live":
            bounded = stage / "bounded.mkv"
            run_bounded([ffmpeg, "-nostdin", "-v", "error", "-i", str(media), "-t", str(plan.end_seconds),
                         "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", str(bounded)],
                        cwd=ROOT, timeout=60)
            media = bounded
            actual = _probe_duration(media, ffprobe)
            if not max(0, plan.end_seconds - 8) <= actual <= plan.end_seconds + 1:
                raise ValueError("O arquivo disponível não cobre o intervalo congelado da live.")
        target = directory / f"{name}{media.suffix}"
        media.replace(target)
        atomic_write_text(receipt, plan.model_dump_json(indent=2) + "\n")
        return target


def collect_queue(queue: CollectionQueue, channels: ChannelsConfig, *, eco_mode: bool) -> int:
    state = StateManager()
    failures = 0
    for snapshot in queue.items:
        try:
            plan = plan_for(snapshot)
            source = _source(plan, channels)
            with state.lock_vod(source) as acquired:
                if not acquired:
                    raise ValueError("Este VOD já está em uso.")
                if not snapshot.force and snapshot.item.history_ids & state.processed_inventory():
                    logger.info("{} | {} | PROCESSADO, coleta ignorada", source.channel, source.id)
                    continue
                logger.info("{} | {} | {} | duração de referência {}s",
                            source.channel, source.id, plan.mode, plan.end_seconds)
                target = _collect(plan, source, eco_mode=eco_mode)
                logger.info("{} | coleta pronta em {}", source.channel, target)
        except (OSError, ValueError, TimeoutError, subprocess.SubprocessError) as error:
            failures += 1
            logger.warning("{} | coleta adiada: {}", snapshot.item.id, error)
    return int(bool(failures))
