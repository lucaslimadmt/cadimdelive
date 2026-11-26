"""Opções de rede comuns para chamadas do yt-dlp."""

from typing import Any

from loguru import logger


CURATION_AUDIO_FORMAT = "bestaudio/worst[acodec!=none]/best"


def curation_video_format(height: int) -> str:
    return (
        f"bestvideo[height<={height}]+bestaudio/best[height<={height}]"
        "/bestvideo+bestaudio/best"
    )


class YtDlpLogger:
    def debug(self, message: str) -> None:
        if not message.startswith("[debug]"):
            logger.trace("yt-dlp | {}", message)

    def warning(self, message: str) -> None:
        logger.trace("yt-dlp | {}", message)

    def error(self, message: str) -> None:
        logger.trace("yt-dlp | {}", message)


def yt_options() -> dict[str, Any]:
    return {
        "quiet": True,
        "noprogress": True,
        "logger": YtDlpLogger(),
        "socket_timeout": 15,
        "extractor_retries": 2,
        "retries": 2,
        "fragment_retries": 2,
        "retry_sleep_functions": {
            kind: lambda n: min(2 ** n, 8)
            for kind in ("extractor", "http", "fragment")
        },
    }
