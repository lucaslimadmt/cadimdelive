"""Identidade local estável e endereço da lista de transmissões."""

import re
from collections.abc import Iterable
from hashlib import sha256

from src.utils.config import ChannelConfig, Platform

HOSTS = {"twitch": "twitch.tv", "kick": "kick.com", "youtube": "youtube.com"}


def streamer_channel_groups(channels: Iterable[ChannelConfig]) -> dict[str, dict[Platform, ChannelConfig]]:
    groups: dict[str, dict[Platform, ChannelConfig]] = {}
    names: dict[str, str] = {}
    for index, channel in enumerate(channels):
        identity = channel.streamer_id
        if identity is None:
            identity = next((key for key, sources in groups.items()
                             if key.startswith("legacy-") and names[key] == channel.name.casefold()
                             and channel.platform not in sources), None)
            if identity is None:
                identity = "legacy-" + sha256(f"{channel.platform}/{channel.url}".encode()).hexdigest()[:20]
        if identity in groups and channel.platform in groups[identity]:
            identity += f"-{index}"
        groups.setdefault(identity, {})[channel.platform] = channel
        names.setdefault(identity, channel.name.casefold())
    return groups


def channel_path(channel: ChannelConfig) -> str:
    host = channel.url.host or ""
    domain = HOSTS[channel.platform]
    if host != domain and not host.endswith(f".{domain}"):
        raise ValueError(f"A URL de {channel.name} deve pertencer a {domain}.")
    parts = (channel.url.path or "").strip("/").split("/")
    if channel.platform != "youtube":
        if re.fullmatch(r"[a-zA-Z0-9_-]+", parts[0]) and parts[0] != "videos":
            return parts[0].lower()
    elif parts[0].startswith("@") and len(parts[0]) > 1:
        return parts[0].lower()
    elif parts[0] in {"channel", "c", "user"} and len(parts) > 1 and parts[1]:
        handle = parts[1] if parts[0] == "channel" else parts[1].lower()
        return f"{parts[0]}/{handle}"
    elif parts[0] and parts[0] not in {"watch", "live", "playlist", "shorts", "feed"}:
        return parts[0].lower()
    raise ValueError(f"Configure uma URL de canal válida para {channel.name}.")


def streamer_slug(channel: ChannelConfig) -> str:
    path = channel_path(channel)
    label = re.sub(r"[^a-z0-9_-]+", "-", path.rsplit("/", 1)[-1].lower()).strip("-")
    digest = sha256(path.encode("utf-8")).hexdigest()[:12]
    return f"{channel.platform}-{label[:40] or 'canal'}-{digest}"


def vod_list_url(channel: ChannelConfig) -> str:
    path = channel_path(channel)
    if channel.platform == "youtube":
        return f"https://www.youtube.com/{path}/streams"
    if channel.platform == "twitch":
        return f"https://www.twitch.tv/{path}/videos?filter=archives&sort=time"
    return f"https://kick.com/{path}/videos"
