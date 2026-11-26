"""Leitura de replay como faixa JSON quando o parser do chat-downloader falha."""

import json
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from src.crawler.models import Vod
from src.crawler.yt_options import yt_options
from src.intelligence import ChatRateLimited, ChatUnavailable
from src.utils.paths import TEMP_DIR

MESSAGE_RENDERERS = {"liveChatTextMessageRenderer", "liveChatPaidMessageRenderer", "liveChatMembershipItemRenderer"}


def _messages_in_line(line: str) -> Iterator[dict[str, Any]]:
    action = json.loads(line).get("replayChatItemAction")
    if not isinstance(action, dict):
        return
    try:
        seconds = int(action["videoOffsetTimeMsec"]) / 1000
    except (KeyError, TypeError, ValueError):
        return
    for entry in action.get("actions") or ():
        item = entry.get("addChatItemAction", {}).get("item", {})
        for name, renderer in item.items():
            if name not in MESSAGE_RENDERERS:
                continue
            runs = (renderer.get("message") or {}).get("runs") or []
            text: list[str] = []
            emotes: list[dict[str, str]] = []
            for run in runs:
                if isinstance(run.get("text"), str):
                    text.append(run["text"])
                elif isinstance(run.get("emoji"), dict):
                    aliases = run["emoji"].get("shortcuts") or []
                    reaction = aliases[0] if aliases else run["emoji"].get("emojiId")
                    if isinstance(reaction, str):
                        emotes.append({"name": reaction})
            yield {"time_in_seconds": seconds, "message": "".join(text), "emotes": emotes}


def iter_youtube_replay(vod: Vod) -> Iterator[dict[str, Any]]:
    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with TemporaryDirectory(prefix=".chat-", dir=TEMP_DIR) as temporary:
            options = {
                **yt_options(),
                "skip_download": True,
                "writesubtitles": True,
                "subtitleslangs": ["live_chat"],
                "subtitlesformat": "json",
                "ignore_no_formats_error": True,
                "skip_unavailable_fragments": False,
                "noplaylist": True,
                "paths": {"home": temporary},
                "outtmpl": "replay.%(ext)s",
            }
            with YoutubeDL(options) as client:
                client.extract_info(str(vod.url), download=True)
            path = Path(temporary) / "replay.live_chat.json"
            if not path.is_file() or path.stat().st_size == 0:
                raise ChatUnavailable("O YouTube não disponibilizou uma faixa de replay de chat.")
            with path.open(encoding="utf-8") as file:
                for line in file:
                    if line.strip():
                        yield from _messages_in_line(line)
    except (DownloadError, OSError, ValueError, TypeError, AttributeError) as error:
        if "HTTP Error 429" in str(error):
            raise ChatRateLimited("Consultas limitadas pelo YouTube (HTTP 429).") from error
        raise ChatUnavailable(f"Falha ao ler a faixa de replay do YouTube: {error}") from error
