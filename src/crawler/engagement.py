"""Sinais públicos vinculados ao relógio de um VOD."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import TYPE_CHECKING, Literal

import httpx
from loguru import logger
from pydantic import BaseModel, Field, HttpUrl, TypeAdapter

from src.utils.paths import ROOT
from src.utils.processes import run_bounded

if TYPE_CHECKING:
    from src.crawler.models import Vod
    from src.utils.config import ChannelConfig


class CommunityClip(BaseModel):
    url: HttpUrl
    title: str
    views: int = Field(ge=0)
    start: float = Field(ge=0, allow_inf_nan=False)
    end: float = Field(gt=0, allow_inf_nan=False)

    @property
    def label(self) -> str:
        return f"Comunidade · {self.views:,} visualizações".replace(",", ".")


class Signal(BaseModel):
    kind: Literal["community", "most_replayed"]
    start: float = Field(ge=0, allow_inf_nan=False)
    end: float = Field(gt=0, allow_inf_nan=False)
    anchor: float = Field(ge=0, allow_inf_nan=False)
    strength: float = Field(ge=0, le=1)
    title: str = ""
    views: int = 0
    community_clip: CommunityClip | None = None


def expand_community(start: float, length: float, duration: float, *, title: str = "",
                     views: int = 0, strength: float = 0) -> Signal | None:
    if not all(isfinite(value) for value in (start, length, duration)) or not (0 <= start < duration and length > 0):
        return None
    return Signal(kind="community", start=max(0, start - 25), end=min(duration, start + length + 15),
                  anchor=start, title=title[:180], views=max(0, views), strength=strength)


def replay_peaks(info: dict, duration: float) -> list[Signal]:
    if duration <= 0:
        return []
    samples = info.get("heatmap") or info.get("most_replayed") or []
    if not isinstance(samples, list):
        return []
    candidates = []
    for row in samples:
        if not isinstance(row, dict):
            continue
        try:
            start, end, strength = float(row["start_time"]), float(row["end_time"]), float(row["value"])
        except (KeyError, TypeError, ValueError):
            continue
        if all(map(isfinite, (start, end, strength))) and 0 <= start < end <= duration and 0 < strength <= 1:
            anchor = (start + end) / 2
            candidates.append(Signal(kind="most_replayed", start=max(0, anchor - 25), end=min(duration, anchor + 20),
                                     anchor=anchor, strength=strength))
    selected = []
    for signal in sorted(candidates, key=lambda entry: -entry.strength):
        if all(abs(signal.anchor - previous.anchor) >= 45 for previous in selected):
            selected.append(signal)
        if len(selected) == 12:
            break
    return selected


def _origin(row: dict) -> str:
    video = row.get("video") or row.get("vod") or {}
    nested = (video.get("uuid") or video.get("id")) if isinstance(video, dict) else video
    return str(row.get("video_uuid") or row.get("vod_id") or nested or row.get("video_id") or row.get("videoId")
               or row.get("livestream_id") or "")


def _created_in_vod(row: dict, vod: Vod) -> bool:
    creation = row.get("created_at") or row.get("timestamp") or row.get("createdAt")
    if creation is None or not vod.started_at:
        return True
    try:
        created = (datetime.fromtimestamp(creation, UTC) if isinstance(creation, (int, float))
                   else datetime.fromisoformat(str(creation).replace("Z", "+00:00")))
        return 0 <= (created - vod.started_at).total_seconds() <= vod.duration_seconds + 1
    except (TypeError, ValueError, OSError, OverflowError):
        return False


def _kick_same_stream(row: dict, vod: Vod, channel_slug: str) -> bool:
    """Confere o relógio do replay quando a listagem de clipes usa outro ID de VOD."""
    channel = row.get("channel")
    if not (channel_slug and isinstance(channel, dict) and channel.get("slug") == channel_slug
            and row.get("livestream_id") and vod.started_at and row.get("started_at") and row.get("vod_starts_at") is not None):
        return False
    try:
        started = datetime.fromisoformat(str(row["started_at"]).replace("Z", "+00:00"))
        offset = float(row["vod_starts_at"])
        return abs((started - vod.started_at).total_seconds() - offset) <= 5
    except (TypeError, ValueError, OverflowError):
        return False


def _views(row: dict) -> int:
    try:
        return max(0, int(row.get("view_count") or row.get("views_count") or row.get("views") or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def mapped_community(rows: list[dict], vod: Vod, *, live_alias: str | None = None,
                     channel_slug: str = "") -> list[Signal]:
    identities = {vod.id, live_alias} if live_alias else {vod.id}
    accepted = []
    for row in rows:
        if not isinstance(row, dict) or not _created_in_vod(row, vod):
            continue
        matched = _origin(row).removeprefix("v") in identities
        if vod.platform == "kick":
            matched = matched or str(row.get("livestream_id", "")) in identities or _kick_same_stream(row, vod, channel_slug)
        if not matched:
            continue
        try:
            offset = next((row[key] for key in ("vod_offset", "vod_starts_at", "start_offset", "video_offset", "videoOffsetSeconds",
                                                "clip_start_time", "video_start_time", "start_time")
                           if row.get(key) is not None), None)
            if offset is None and vod.started_at and (source_time := row.get("started_at") or row.get("startedAt")):
                offset = (datetime.fromisoformat(str(source_time).replace("Z", "+00:00")) - vod.started_at).total_seconds()
            start = float(offset)
            length = float(row.get("duration") or row.get("durationSeconds"))
            views = _views(row)
            if signal := expand_community(start, length, vod.duration_seconds, title=str(row.get("title", "")), views=views):
                identifier = str(row.get("id") or "")
                if re.fullmatch(r"[\w-]{1,100}", identifier, re.ASCII):
                    link = None
                    if vod.platform == "twitch":
                        link = f"https://clips.twitch.tv/{identifier}"
                    elif vod.platform == "kick" and re.fullmatch(r"[\w-]+", channel_slug, re.ASCII):
                        link = f"https://kick.com/{channel_slug}/clips/{identifier}"
                    if link:
                        signal.community_clip = CommunityClip(url=link, title=signal.title, views=views, start=start,
                                                              end=min(vod.duration_seconds, start + length))
                accepted.append(signal)
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            continue
    ordered = sorted(accepted, key=lambda signal: (-signal.views, signal.anchor))
    highest = ordered[0].views if ordered else 0
    selected = []
    for signal in ordered:
        if all(abs(signal.anchor - previous.anchor) >= 8 for previous in selected):
            selected.append(signal.model_copy(update={"strength": signal.views / highest if highest else 0.5}))
        if len(selected) == 12:
            break
    return selected


def _twitch_rows(channel: ChannelConfig, vod: Vod) -> list[dict]:
    from src.utils.channel_identity import channel_path
    from src.utils.config import load_environment

    environment = load_environment()
    if not environment.twitch_client_id or not environment.twitch_client_secret or not vod.started_at:
        return []
    client_id = environment.twitch_client_id
    with httpx.Client(timeout=5) as client:
        token = client.post("https://id.twitch.tv/oauth2/token", data={
            "client_id": client_id, "client_secret": environment.twitch_client_secret.get_secret_value(),
            "grant_type": "client_credentials",
        })
        token.raise_for_status()
        headers = {"Client-ID": client_id, "Authorization": f"Bearer {token.json()['access_token']}"}
        broadcaster = vod.platform_channel_id
        if not broadcaster:
            users = client.get("https://api.twitch.tv/helix/users", headers=headers, params={"login": channel_path(channel)})
            users.raise_for_status()
            data = users.json()["data"]
            if not data:
                return []
            broadcaster = data[0]["id"]
        params = {"broadcaster_id": broadcaster, "started_at": vod.started_at.isoformat(),
                  "ended_at": (vod.started_at + timedelta(seconds=vod.duration_seconds)).isoformat(), "first": "50"}
        rows = []
        for _ in range(2):
            result = client.get("https://api.twitch.tv/helix/clips", headers=headers, params=params)
            result.raise_for_status()
            body = result.json()
            rows.extend(body["data"])
            cursor = body.get("pagination", {}).get("cursor")
            if not cursor:
                break
            params["after"] = cursor
        return rows


def _kick_rows(channel: ChannelConfig, vod: Vod) -> list[dict]:
    from itertools import islice

    from yt_dlp import YoutubeDL
    from yt_dlp.extractor.kick import KickClipsIE
    from yt_dlp.utils import ExtractorError

    from src.crawler.yt_options import yt_options
    from src.utils.channel_identity import channel_path

    class ClipInventoryIE(KickClipsIE):
        @staticmethod
        def _extract_clip_metadata(clip_data):
            metadata = KickClipsIE._extract_clip_metadata(clip_data)
            # A listagem padrão descarta as referências ao VOD presentes na API.
            return {**metadata, "cadim_origin": clip_data}

    age = (datetime.now(UTC) - vod.started_at).total_seconds() if vod.started_at else float("inf")

    def period(seconds: float) -> str:
        return next((label for days, label in ((1, "day"), (7, "week"), (30, "month"))
                     if seconds <= days * 86400), "all")

    with YoutubeDL({**yt_options(), "skip_download": True, "extract_flat": True, "socket_timeout": 5,
                   "extractor_retries": 0, "playlistend": 60, "lazy_playlist": True}, auto_init=False) as client:
        extractor = ClipInventoryIE(client)
        slug = channel_path(channel)
        by_id = {}
        for interval in dict.fromkeys((period(age - vod.duration_seconds), period(age))):
            try:
                data = extractor.extract(f"https://kick.com/{slug}/clips?sort=view&range={interval}")
                for entry in islice(data.get("entries", ()), 60 if interval == period(age) else 20):
                    row = entry.get("cadim_origin")
                    if row and row.get("id") and _created_in_vod(row, vod):
                        by_id.setdefault(row["id"], row)
            except ExtractorError:
                continue
        rows = sorted(by_id.values(), key=_views, reverse=True)
        for index, row in enumerate(rows[:12]):
            if _origin(row) and any(row.get(key) is not None for key in ("vod_offset", "vod_starts_at", "video_offset", "started_at", "start_time")):
                continue
            identifier = str(row.get("id") or "")
            if not identifier.startswith("clip_") or not identifier.replace("_", "").replace("-", "").isalnum():
                continue
            try:
                details = extractor._call_api(f"v2/clips/{identifier}", identifier, fatal=False)
                if isinstance(details, dict) and isinstance(details.get("clip"), dict):
                    rows[index] = {**row, **details["clip"]}
            except (ExtractorError, OSError, ValueError):
                continue
        return rows


def community_signals(vod: Vod, channel: ChannelConfig, *, live_alias: str | None = None,
                      timeout: float = 18) -> list[Signal]:
    if vod.platform == "youtube":
        return []
    payload = json.dumps({"vod": vod.model_dump(mode="json"), "channel": channel.model_dump(mode="json"),
                          "live_alias": live_alias}).encode()
    try:
        result = run_bounded([sys.executable, "-m", "src.crawler.engagement"], cwd=ROOT, input_data=payload,
                             timeout=timeout, capture=True)
        return TypeAdapter(list[Signal]).validate_json(result)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        logger.info("{} | clipes da comunidade indisponíveis ({})", vod.id, type(error).__name__)
        return []


if __name__ == "__main__":
    from src.crawler.models import Vod
    from src.utils.channel_identity import channel_path
    from src.utils.config import ChannelConfig

    payload = json.loads(sys.stdin.buffer.read())
    vod = Vod.model_validate(payload["vod"])
    channel = ChannelConfig.model_validate(payload["channel"])
    rows = _twitch_rows(channel, vod) if vod.platform == "twitch" else _kick_rows(channel, vod)
    sys.stdout.buffer.write(TypeAdapter(list[Signal]).dump_json(
        mapped_community(rows, vod, live_alias=payload["live_alias"], channel_slug=channel_path(channel)),
    ))
