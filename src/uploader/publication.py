"""Contratos de publicação compartilhados pelo navegador e pelas APIs."""

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from unicodedata import normalize

from src.intelligence.curator import clean_event_title

if TYPE_CHECKING:
    from src.uploader.scheduler import ReadyClip


class UploadError(RuntimeError):
    """Falha em uma tentativa de envio."""


class PlatformUnavailable(UploadError):
    """A plataforma ou a conta requer atenção antes de novos envios."""


class UploadRejected(UploadError):
    """A plataforma recusou explicitamente o pedido, sem criar uma postagem."""


@dataclass(frozen=True)
class PublicationReceipt:
    provider: Literal["youtube_api", "buffer"]
    remote_id: str
    url: str | None = None
    channel_id: str | None = None
    cloudinary_asset: str | None = None


class UploadUnconfirmed(UploadError):
    """A plataforma criou um registro, mas a operação não foi confirmada."""

    def __init__(self, message: str, receipt: PublicationReceipt) -> None:
        super().__init__(message)
        self.receipt = receipt


def description_for(clip: "ReadyClip", *, platform: Literal["youtube", "tiktok"] = "youtube") -> str:
    metadata = clip.metadata
    name = clip.publication_name or metadata.source.vod.channel
    game = _clip_game(clip)
    context = " · ".join(part for part in (name, game) if part)

    def hashtag(label: str) -> str:
        return "#" + re.sub(r"[^a-zA-Z0-9]", "", normalize("NFKD", label))

    tags = [hashtag(name), *([hashtag(game)] if game else []), "#CadimDeLive", "#Cortes"]
    tags += ["#FYP", *metadata.hashtags] if platform == "tiktok" else [*metadata.hashtags, "#Shorts"]
    unique = {tag.casefold(): tag for tag in reversed(tags) if len(tag) > 1}
    ordered = [unique.pop(tag.casefold()) for tag in tags if tag.casefold() in unique]
    if platform == "tiktok":
        ordered = ordered[:5]
    vod_url = str(metadata.source.vod.url)
    caption = re.sub(rf"(?:(?i:VOD original)\s*:\s*)?{re.escape(vod_url)}(?![\w/?#=&%-])", "", metadata.description)
    caption = "\n".join(line.strip() for line in re.sub(r"(?<!\w)#[\w]+", "", caption).splitlines()).strip()
    caption = clean_event_title(caption) if caption else clean_event_title(metadata.title)
    channel_url = getattr(metadata, "channel_url", None)
    links = []
    if channel_url and channel_url != vod_url:
        links.append(f"Canal: {channel_url}")
    if community := getattr(metadata, "community_clip", None):
        links.append(f"Clipe da comunidade: {community.url}")
    return "\n\n".join(part for part in (caption, context, " ".join(ordered), "\n".join(links)) if part)


_NON_GAME = {
    "art", "chatting", "creative", "esports", "games", "games + demos", "gaming", "gameplay", "irl", "jogos",
    "just chatting", "music", "música", "papando", "papo", "react", "reaction", "reação", "special events",
    "sports", "talk shows & podcasts", "talk shows e podcasts", "travel & outdoors", "video games",
}
_NON_GAME_PHASES = {"irl", "just chatting", "chatting", "papo", "papando", "react", "reaction", "reação"}
_GTA = r"(?:Grand\s+Theft\s+Auto|GTA)\s*"
_GTA_LABEL = rf"{_GTA}(?:VI|IV|V|6|5|4|RP)(?:\s*\(GTA\))?"


def _game_name(category: str | None) -> str | None:
    if not category or category.strip().casefold() in _NON_GAME:
        return None
    label = category.strip()
    match = re.fullmatch(rf"{_GTA}(VI|IV|V|6|5|4|RP)(?:\s*\(GTA\))?", label, re.I)
    if match:
        version = match[1].upper()
        return "GTA " + {"VI": "6", "V": "5", "IV": "4"}.get(version, version)
    return label


def _clip_game(clip: "ReadyClip") -> str | None:
    metadata = clip.metadata
    phase = getattr(metadata, "phase", "").strip().casefold()
    if phase in _NON_GAME_PHASES:
        return None
    source = metadata.source
    if hasattr(source, "start_seconds"):
        midpoint = (source.start_seconds + source.end_seconds) / 2
    else:
        midpoint = source.source_start_seconds + (metadata.start_offset + metadata.end_offset) / 2
    chapter = next((item for item in source.vod.chapters if item.start_time <= midpoint < item.end_time), None)
    if chapter:
        if chapter.category:
            return _game_name(chapter.category)
        if chapter.title.strip().casefold() in _NON_GAME or re.fullmatch(_GTA_LABEL, chapter.title.strip(), re.I):
            return _game_name(chapter.title)
    return _game_name(source.vod.category)


def _limit(text: str, length: int) -> str:
    if len(text) <= length:
        return text
    prefix = text[:length].rstrip()
    if not text[length - 1].isspace() and not text[length].isspace() and " " in prefix:
        prefix = prefix.rsplit(" ", 1)[0]
    return prefix.rstrip(" ,;:—–-")


def title_for(clip: "ReadyClip") -> str:
    """Monta o título público a partir dos dados já aprovados e da categoria do VOD."""
    vod = clip.metadata.source.vod
    name = _limit(re.sub(r"[<>]", "", clip.publication_name or vod.channel).strip(), 36)
    title = clean_event_title(re.sub(r"[<>]", "", clip.metadata.title))
    game_name = _clip_game(clip)
    game = (" | " + _limit(re.sub(r"[<>]", "", game_name), 35)) if game_name else ""
    labels = rf"(?:{_GTA_LABEL}|{re.escape(game_name)})" if game_name else rf"{_GTA}RP"
    if re.fullmatch(labels, title, re.I):
        summary = getattr(clip.metadata, "event_summary", "") or ""
        title = " ".join(re.sub(r"[<>]", "", summary).split())
    event = re.sub(rf"^{labels}\s*[:|–—-]\s*|"
                   rf"(?:\s+(?:no|na|de|do|da|em)\s+|\s*[|–—-]\s*|\s+){labels}[.!?]*$",
                   "", title, flags=re.I).strip(" |–—-:")
    event = event or title
    if name:
        aliases = "|".join(re.escape(alias) for alias in sorted({name, vod.channel}, key=len, reverse=True))
        named = re.match(rf"^(?:{aliases})(?!\w)", event, re.I)
        if named:
            event = name + event[named.end():]
        elif event:
            event = f"{name} — {event}"
        else:
            event = name
    return f"{_limit(event, 100 - len(game))}{game}"
