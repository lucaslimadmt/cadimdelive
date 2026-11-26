"""Descoberta limitada de transmissões arquivadas, sem baixar mídia."""

from collections.abc import Callable
from datetime import UTC, datetime
from itertools import islice
from typing import Any

from loguru import logger
from pydantic import ValidationError
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from src.crawler.models import Vod
from src.crawler.chapters import content_metadata
from src.crawler.engagement import replay_peaks
from src.crawler.yt_options import yt_options
from src.utils.channel_identity import channel_path, streamer_slug, vod_list_url
from src.utils.config import ChannelConfig
from src.utils.state_manager import StateManager

RECENT_VOD_LIMIT = 10
UNFINISHED = {"is_live", "is_upcoming", "post_live"}


def _vod_url(channel: ChannelConfig, vod_id: str) -> str:
    if channel.platform == "youtube":
        return f"https://www.youtube.com/watch?v={vod_id}"
    if channel.platform == "twitch":
        return f"https://www.twitch.tv/videos/{vod_id}"
    return f"https://kick.com/{channel_path(channel)}/videos/{vod_id}"


def _recording_time(info: dict[str, Any]) -> datetime | None:
    for field in ("release_timestamp", "timestamp"):
        timestamp = info.get(field)
        if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool):
            return datetime.fromtimestamp(timestamp, UTC)
    return None


def _normalize(channel: ChannelConfig, slug: str, vod_id: str, info: dict[str, Any]) -> Vod:
    started = _recording_time(info)
    date = started.date() if started else None
    date_text = info.get("release_date") or info.get("upload_date")
    if date is None and date_text:
        date = datetime.strptime(date_text, "%Y%m%d").date()
    category, chapters = content_metadata(info, info.get("duration"))
    duration = info.get("duration")
    return Vod(
        id=vod_id,
        streamer_slug=slug,
        channel=channel.name,
        platform=channel.platform,
        title=info.get("title") or vod_id,
        url=_vod_url(channel, vod_id),
        duration_seconds=info.get("duration"),
        date=date,
        started_at=started,
        platform_channel_id=info.get("channel_id"),
        category=category, chapters=chapters,
        signals=replay_peaks(info, float(duration)) if channel.platform == "youtube" and duration else [],
    )


def find_recent_vods(
    channel: ChannelConfig,
    *,
    limit: int = RECENT_VOD_LIMIT,
    state: StateManager | None = None,
    on_live: Callable[[str, dict[str, Any]], None] | None = None,
    include_chapters: bool = False,
) -> list[Vod]:
    """Mantém a ordem recente da plataforma e pode excluir VODs concluídos."""
    if not channel.active or limit <= 0:
        return []
    slug = streamer_slug(channel)
    processed = state.processed_ids(slug) if state is not None else set()
    common = {**yt_options(), "skip_download": True, "ignore_no_formats_error": True}
    if include_chapters:
        common.update(socket_timeout=6, retries=0, extractor_retries=0, playlist_lazy=True)
    scan_limit = limit * 3
    flat_options = {**common, "extract_flat": "in_playlist", "playlistend": scan_limit}
    detail_options = {**common, "noplaylist": True}
    results: list[Vod] = []
    seen: set[str] = set()
    with YoutubeDL(flat_options) as flat, YoutubeDL(detail_options) as detail:
        metadata = flat.extract_info(vod_list_url(channel), download=False)
        if not isinstance(metadata, dict):
            raise ValueError("A plataforma não retornou a lista de transmissões.")
        for entry in islice(metadata.get("entries") or (), scan_limit):
            if not isinstance(entry, dict):
                continue
            vod_id = entry.get("id")
            if isinstance(vod_id, str) and channel.platform == "twitch":
                vod_id = vod_id.removeprefix("v")
            if not isinstance(vod_id, str) or vod_id in processed or vod_id in seen:
                continue
            seen.add(vod_id)
            if entry.get("live_status") in UNFINISHED or entry.get("is_live"):
                if on_live is not None and (entry.get("is_live") or entry.get("live_status") == "is_live"):
                    on_live(vod_id, entry)
                continue
            try:
                if not entry.get("duration") or not (
                    entry.get("release_timestamp") or entry.get("timestamp")
                    or entry.get("release_date") or entry.get("upload_date")
                ) or (channel.platform == "youtube" and not entry.get("live_status")) or (
                    include_chapters and (
                        not (entry.get("chapters") or entry.get("segments"))
                        or (channel.platform == "youtube" and not (entry.get("heatmap") or entry.get("most_replayed")))
                    )
                ):
                    try:
                        details = detail.extract_info(_vod_url(channel, vod_id), download=False)
                    except DownloadError:
                        if not entry.get("duration") or (
                            channel.platform == "youtube" and entry.get("live_status") != "was_live"
                        ):
                            raise
                        details = None
                    if isinstance(details, dict):
                        entry = {**entry, **{key: value for key, value in details.items() if value is not None}}
                if entry.get("live_status") in UNFINISHED or entry.get("is_live"):
                    if on_live is not None and (entry.get("is_live") or entry.get("live_status") == "is_live"):
                        on_live(vod_id, entry)
                    continue
                if channel.platform == "youtube" and (
                    entry.get("live_status") == "not_live" and not entry.get("was_live")
                ):
                    continue
                results.append(_normalize(channel, slug, vod_id, entry))
                if len(results) == limit:
                    break
            except (DownloadError, ValidationError, OSError, TypeError, ValueError, OverflowError) as error:
                logger.warning("{} | VOD {} ignorado durante descoberta: {}", channel.name, vod_id, error)
    return results
