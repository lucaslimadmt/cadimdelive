"""Inventário da Dashboard. As consultas nunca transferem mídia."""

import json
import subprocess
import sys
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from math import floor
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from loguru import logger
from pydantic import AwareDatetime, BaseModel, Field, HttpUrl
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from src.crawler.models import Chapter, StreamerSlug, Vod
from src.crawler.chapters import content_metadata
from src.crawler.engagement import Signal, replay_peaks
from src.crawler.vod_finder import _recording_time, _vod_url, find_recent_vods
from src.crawler.yt_options import yt_options
from src.utils.channel_identity import channel_path, streamer_slug
from src.utils.config import ChannelConfig, Platform
from src.utils.paths import ROOT
from src.utils.processes import run_bounded

RECENT_LIMIT = 3
PROBE_TIMEOUT = 45
Status = Literal["AO VIVO", "NOVO VOD", "PROCESSADO"]


class MediaItem(BaseModel):
    id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,100}$")]
    title: str
    streamer_slug: StreamerSlug
    platform: Platform
    kind: Literal["live", "vod"]
    page_url: HttpUrl
    started_at: AwareDatetime | None = None
    published_on: date | None = None
    observed_at: AwareDatetime
    duration_seconds: Annotated[int, Field(gt=0)] | None = None
    archive_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,100}$")] | None = None
    archive_url: HttpUrl | None = None
    category: str | None = None
    chapters: list[Chapter] = Field(default_factory=list)
    signals: list[Signal] = Field(default_factory=list)
    platform_channel_id: str | None = None

    @property
    def key(self) -> str:
        return f"{self.streamer_slug}/{self.kind}/{self.id}"

    @property
    def history_ids(self) -> set[tuple[Platform, str]]:
        return {(self.platform, identity) for identity in (self.id, self.archive_id) if identity}

    def status(self, processed: set[tuple[Platform, str]]) -> Status:
        if self.history_ids & processed:
            return "PROCESSADO"
        return "AO VIVO" if self.kind == "live" else "NOVO VOD"


class SourceInventory(BaseModel):
    streamer_slug: StreamerSlug
    items: list[MediaItem] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


def newest_first(items: Iterable[MediaItem]) -> list[MediaItem]:
    def order(item: MediaItem) -> tuple[float, bool]:
        timestamp = item.started_at or (
            datetime.combine(item.published_on, datetime.min.time(), tzinfo=UTC) if item.published_on else None
        )
        return (timestamp.timestamp() if timestamp else float("-inf"), item.kind == "live")
    return sorted(items, key=order, reverse=True)


def _live_probe_url(channel: ChannelConfig) -> str:
    path = channel_path(channel)
    if channel.platform == "youtube":
        return f"https://www.youtube.com/{path}/live"
    host = "kick.com" if channel.platform == "kick" else "www.twitch.tv"
    return f"https://{host}/{path}"


def _probe(url: str, *, locate_archive: bool = False) -> dict[str, Any]:
    options = {**yt_options(), "skip_download": True, "ignore_no_formats_error": True,
               "socket_timeout": 6, "retries": 0, "extractor_retries": 0,
               "noplaylist": True, "live_from_start": locate_archive, "extract_flat": locate_archive}
    with YoutubeDL(options) as client:
        return client.extract_info(url, download=False) or {}


def _offline(error: DownloadError) -> bool:
    details = getattr(error, "exc_info", None)
    if details and type(details[1]).__name__ == "UserNotLive":
        return True
    return any(text in str(error).lower() for text in (
        "not currently live", "not live right now", "channel is not live", "user is not live",
        "does not have a live stream",
    ))


def _archive(channel: ChannelConfig, live: dict[str, Any], live_since: datetime | None,
             active_entries: list[tuple[str, dict[str, Any]]]) -> str | None:
    if channel.platform == "youtube":
        return str(live["id"])
    explicit = live.get("active_vod_id") or live.get("vod_id")
    if explicit:
        value = str(explicit)
        return value.removeprefix("v") if channel.platform == "twitch" else value
    if channel.platform == "kick":
        for identifier, data in active_entries:
            started = _recording_time(data)
            if live_since and started and abs((live_since - started).total_seconds()) <= 300:
                return identifier
    if channel.platform == "twitch":
        result = _probe(_live_probe_url(channel), locate_archive=True)
        path = urlsplit(result.get("url") or result.get("webpage_url") or "").path
        if path.startswith("/videos/") and path.removeprefix("/videos/").isdigit():
            return path.removeprefix("/videos/")
    return None


def _finished(vod: Vod, now: datetime) -> MediaItem:
    return MediaItem(
        id=vod.id, title=vod.title, streamer_slug=vod.streamer_slug, platform=vod.platform,
        kind="vod", page_url=vod.url, started_at=vod.started_at, published_on=vod.date,
        observed_at=now, duration_seconds=max(1, floor(vod.duration_seconds)),
        category=vod.category, chapters=vod.chapters, signals=vod.signals, platform_channel_id=vod.platform_channel_id,
    )


def inspect_source(channel: ChannelConfig) -> SourceInventory:
    slug = streamer_slug(channel)
    result = SourceInventory(streamer_slug=slug)
    live_data: dict[str, Any] = {}
    active_entries: list[tuple[str, dict[str, Any]]] = []
    try:
        live_data = _probe(_live_probe_url(channel))
    except (DownloadError, OSError, ValueError) as error:
        if not isinstance(error, DownloadError) or not _offline(error):
            result.errors.append("Falha ao verificar se o canal está ao vivo.")
            logger.warning("{} | {} | estado da live: {}", channel.name, channel.platform, error)
    observed = datetime.now(UTC)
    vods: list[Vod] = []
    try:
        vods = find_recent_vods(channel, limit=RECENT_LIMIT, on_live=lambda identifier, data: active_entries.append(
            (identifier, data)
        ), include_chapters=True)
    except (DownloadError, OSError, ValueError) as error:
        result.errors.append("Falha ao consultar os VODs recentes.")
        logger.warning("{} | {} | lista de VODs: {}", channel.name, channel.platform, error)
    archive_id = None
    if live_data.get("is_live") or live_data.get("live_status") == "is_live":
        try:
            started = _recording_time(live_data)
            identifier = str(live_data["id"])
            elapsed = floor((observed - started).total_seconds()) if started else 0
            try:
                archive_id = _archive(channel, live_data, started, active_entries)
            except (DownloadError, OSError, ValueError) as error:
                logger.warning("{} | {} | VOD ativo indisponível: {}", channel.name, channel.platform, error)
            archive_data = next((data for candidate, data in active_entries if candidate == archive_id), {})
            if (archive_id and channel.platform != "youtube" and not (
                live_data.get("chapters") or live_data.get("segments")
                or archive_data.get("chapters") or archive_data.get("segments")
            )):
                try:
                    archive_data = _probe(_vod_url(channel, archive_id)) or archive_data
                except (DownloadError, OSError, ValueError) as error:
                    logger.debug("{} | metadados do VOD ativo indisponíveis: {}", channel.name, error)
            category, chapters = content_metadata({**live_data, **{
                key: value for key, value in archive_data.items()
                if key in {"chapters", "segments", "categories", "category"} and value
            }}, elapsed)
            result.items.append(MediaItem(
                id=identifier, title=live_data.get("description") if channel.platform == "twitch"
                and live_data.get("description") else live_data.get("title") or identifier,
                streamer_slug=slug, platform=channel.platform, kind="live",
                page_url=_vod_url(channel, identifier) if channel.platform == "youtube" else _live_probe_url(channel),
                started_at=started, observed_at=observed, duration_seconds=elapsed if elapsed > 0 else None,
                archive_id=archive_id, archive_url=_vod_url(channel, archive_id) if archive_id else None,
                category=category, chapters=chapters,
                signals=replay_peaks(live_data, elapsed) if channel.platform == "youtube" else [],
                platform_channel_id=live_data.get("channel_id") or archive_data.get("channel_id"),
            ))
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            result.errors.append("Metadados da live incompletos.")
            logger.warning("{} | {} | metadados da live: {}", channel.name, channel.platform, error)
    result.items = newest_first([*result.items, *(
        _finished(vod, observed) for vod in vods if vod.id != archive_id
    )])
    return result


def _inspect_bounded(channel: ChannelConfig) -> SourceInventory:
    slug = streamer_slug(channel)
    try:
        response = run_bounded(
            [sys.executable, "-m", "src.crawler.inventory"], input_data=channel.model_dump_json().encode("utf-8"),
            cwd=ROOT, capture=True, timeout=PROBE_TIMEOUT,
        )
        return SourceInventory.model_validate_json(response)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        logger.warning("{} | {} | consulta interrompida ({})", channel.name, channel.platform, type(error).__name__)
        return SourceInventory(streamer_slug=slug, errors=["A consulta falhou ou excedeu o tempo limite."])


def inspect_channels(channels: Iterable[ChannelConfig]) -> dict[str, SourceInventory]:
    active = {}
    for channel in channels:
        if channel.active:
            try:
                active[streamer_slug(channel)] = channel
            except ValueError as error:
                logger.warning("Canal ignorado: {}", error)
    with ThreadPoolExecutor(max_workers=4) as worker:
        return {result.streamer_slug: result for result in worker.map(_inspect_bounded, active.values())}


if __name__ == "__main__":
    data = json.loads(sys.stdin.buffer.read())
    sys.stdout.buffer.write(inspect_source(ChannelConfig.model_validate(data)).model_dump_json().encode("utf-8"))
