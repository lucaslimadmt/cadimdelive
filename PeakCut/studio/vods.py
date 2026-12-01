"""List the finished broadcasts of a saved creator without downloading media."""

import json
import logging
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import quote, unquote, urlsplit

from . import creators, media

LIMIT = 8
SCAN_LIMIT = 30
TIMEOUT = 18
EXTRACTORS = {"kick": "kick:videos", "twitch": "twitch:videos", "youtube": "youtube:tab"}
HOSTS = {"kick": "kick.com", "twitch": "www.twitch.tv", "youtube": "www.youtube.com"}
CHANNEL_PATHS = {
    "kick": r"/[\w-]{2,40}",
    "twitch": r"/\w{2,30}",
    "youtube": r"/(?:@[^/?#]+|(?:channel|c|user)/[^/?#]+)",
}
PLAYLIST_PATHS = {"kick": "/videos", "twitch": "/videos?filter=archives&sort=time", "youtube": "/streams"}
ID_PATTERNS = {
    "kick": r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
    "twitch": r"\d+",
    "youtube": r"[A-Za-z0-9_-]{11}",
}
logger = logging.getLogger(__name__)


def _channel_path(platform: str, channel: str) -> str:
    address = urlsplit(creators.channel_link(channel))
    if (address.scheme != "https" or address.netloc != HOSTS[platform]
            or not re.fullmatch(CHANNEL_PATHS[platform], address.path)):
        raise ValueError("The saved link is not a channel on this platform.")
    path = "/".join(quote(unquote(part), safe="@") for part in address.path.split("/"))
    if not media.site_allowed(f"https://{HOSTS[platform]}{path}"):
        raise ValueError("This platform is not enabled.")
    return path


def _date(entry: dict) -> str:
    for key in ("release_timestamp", "timestamp"):
        value = entry.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            try:
                return datetime.fromtimestamp(value, timezone.utc).date().isoformat()
            except (OSError, OverflowError, ValueError):
                continue
    for key in ("release_date", "upload_date"):
        value = entry.get(key)
        if isinstance(value, str) and re.fullmatch(r"[0-9]{8}", value):
            try:
                return datetime.strptime(value, "%Y%m%d").date().isoformat()
            except ValueError:
                continue
    return ""


def _entries(platform: str, channel_path: str, entries: list) -> list[dict]:
    videos = {}
    for entry in entries[:SCAN_LIMIT]:
        if not isinstance(entry, dict):
            continue
        state = entry.get("live_status")
        if (entry.get("is_live") or state in ("is_live", "is_upcoming", "post_live")
                or entry.get("availability") in ("private", "subscriber_only", "premium_only", "needs_auth")):
            continue
        # Twitch's flat archive list uses a processing thumbnail for the unfinished broadcast.
        if platform == "twitch" and re.search(r"/404_processing_[^.?#]+\.png", str(entry.get("thumbnail", ""))):
            continue
        identifier = str(entry.get("id") or "")
        if platform == "twitch":
            identifier = identifier.removeprefix("v")
        if not re.fullmatch(ID_PATTERNS[platform], identifier, flags=re.ASCII) or identifier in videos:
            continue
        raw_duration = entry.get("duration")
        duration = (round(raw_duration) if isinstance(raw_duration, (int, float))
                    and not isinstance(raw_duration, bool) and 0 < raw_duration < float("inf") else None)
        if not duration and state != "was_live" and not entry.get("was_live"):
            continue
        paths = {"kick": f"{channel_path}/videos/{identifier}", "twitch": f"/videos/{identifier}",
                 "youtube": f"/watch?v={identifier}"}
        videos[identifier] = {"title": str(entry.get("title") or identifier)[:200], "duration": duration,
                              "platform": platform, "date": _date(entry),
                              "url": f"https://{HOSTS[platform]}{paths[platform]}"}
        if len(videos) == LIMIT:
            break
    return list(videos.values())


def _recent(platform: str, channel: str) -> tuple[str, list[dict] | None]:
    try:
        path = _channel_path(platform, channel)
        playlist = f"https://{HOSTS[platform]}{path}{PLAYLIST_PATHS[platform]}"
        text = media.run([
            sys.executable, "-I", "-m", "yt_dlp", "--ignore-config", "--no-cache-dir", "--no-plugin-dirs",
            "--use-extractors", EXTRACTORS[platform], "--flat-playlist", "--skip-download",
            "--playlist-end", str(SCAN_LIMIT), "--socket-timeout", "6", "--retries", "0",
            "--extractor-retries", "0", "--dump-single-json", "--no-warnings", "--", playlist,
        ], timeout=TIMEOUT)
        data = json.loads(text)
        if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
            raise ValueError("No archive listing returned.")
        return platform, _entries(platform, path, data["entries"])
    except (OSError, RuntimeError, ValueError) as error:
        logger.warning("Couldn't list %s replays (%s)", platform, type(error).__name__)
        return platform, None


def recent(channels: dict[str, str]) -> dict:
    saved = [(platform, channels[platform]) for platform in creators.PLATFORMS if channels.get(platform)]
    items, unavailable = [], []
    if saved:
        with ThreadPoolExecutor(max_workers=len(saved)) as pool:
            for platform, result in pool.map(lambda pair: _recent(*pair), saved):
                if result is None:
                    unavailable.append(platform)
                else:
                    items.extend(result)
    return {"items": items, "unavailable": unavailable}
