"""Calibração por canal e seleção de intervalos a partir do replay de chat."""

import re
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from math import ceil, sqrt
from statistics import fmean, pstdev
from typing import Annotated, Any, Literal, Self

from chat_downloader import ChatDownloader
from chat_downloader.errors import ChatDownloaderError, NoContinuation, ParsingError, SiteNotSupported
from chat_downloader.sites import TwitchChatDownloader
from loguru import logger
from pydantic import AwareDatetime, BaseModel, Field, ValidationError, field_validator, model_validator
from requests import RequestException

from src.crawler.models import StreamerSlug, Vod
from src.intelligence import ChatRateLimited, ChatUnavailable
from src.intelligence.kick_chat import (
    CALIBRATION_LIMITS, MINING_LIMITS, KickReplayLimitReached, KickReplayRateLimited, ReplayLimits, iter_kick_chat,
)
from src.intelligence.youtube_chat import iter_youtube_replay
from src.utils.config import ClipConfig

WINDOW_SECONDS = 10
MIN_PARTIAL_WINDOWS = 6
MIN_PARTIAL_MESSAGES = 20
Reaction = Literal["risada", "choque", "hype", "rage"]
NonNegative = Annotated[float, Field(ge=0, allow_inf_nan=False)]
REACTION_PATTERNS: dict[Reaction, re.Pattern[str]] = {
    "risada": re.compile(r"(?:k{3,}|(?:ha){2,}|(?:rs){2,}|(?:ks){2,}|lmao|lol|lulw?|omegalul|kekw|😂|🤣)"),
    "choque": re.compile(r"(?:mds|omg|eita|caraca|wtf|queisso|monkaw?|widepeepohappy|😱|🤯)"),
    "hype": re.compile(r"(?:pog(?:gers|champ|u)?|brabo|braba|insano|gigachad|bora|vamo+s?|letsgo|w{2,}|🔥|🎉|🚀)"),
    "rage": re.compile(r"(?:rage|tilt(?:ado|ada)?|angry|madge|odio|ódio|raiva|roubo|😡|🤬)"),
}
TOKEN = re.compile(r"[^\W_]+|[😂🤣😱🤯🔥🎉🚀😡🤬]", re.UNICODE)


class ChatMessage(BaseModel):
    time_in_seconds: NonNegative
    message: str = ""
    emotes: list[dict[str, Any]] = Field(default_factory=list)

    @field_validator("message", mode="before")
    @classmethod
    def empty_text(cls, value: object) -> object:
        return "" if value is None else value


class ChatProfile(BaseModel):
    streamer_slug: StreamerSlug
    calibrated_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    source: Literal["observed", "partial", "fallback"] = "observed"
    vod_ids: list[str] = Field(max_length=10)
    window_seconds: Annotated[int, Field(gt=0)] = WINDOW_SECONDS
    sample_windows: Annotated[int, Field(ge=0)]
    mean_messages: NonNegative
    stddev_messages: NonNegative
    peak_threshold: Annotated[int, Field(ge=2)]
    reactions: dict[Reaction, dict[str, int]]

    @model_validator(mode="after")
    def validate_source(self) -> Self:
        if self.source == "fallback":
            if self.vod_ids or self.sample_windows or self.reactions:
                raise ValueError("O perfil provisório deve ter zero amostras observadas.")
        elif not self.vod_ids or not self.sample_windows:
            raise ValueError("O perfil calibrado exige VODs e janelas observadas.")
        return self


def fallback_profile(streamer_slug: str) -> ChatProfile:
    return ChatProfile(
        streamer_slug=streamer_slug, source="fallback", vod_ids=[], sample_windows=0,
        mean_messages=0, stddev_messages=0, peak_threshold=8, reactions={},
    )


class ClipCandidate(BaseModel):
    start_seconds: NonNegative
    end_seconds: NonNegative
    peak_seconds: NonNegative
    message_count: Annotated[int, Field(gt=0)]
    score: NonNegative

    @model_validator(mode="after")
    def validate_interval(self) -> Self:
        if not self.start_seconds < self.end_seconds or not (
            self.start_seconds <= self.peak_seconds <= self.end_seconds
        ):
            raise ValueError("O pico deve pertencer a um intervalo crescente.")
        return self


@dataclass
class ChatWindow:
    messages: int = 0
    reactions: Counter[str] = field(default_factory=Counter)


@dataclass
class ChatSummary:
    vod: Vod
    windows: list[ChatWindow]
    window_seconds: int
    first_observed_window: int = 0
    interruption: KickReplayRateLimited | KickReplayLimitReached | None = None
    message_count: int = 0

    @property
    def observed(self) -> list[ChatWindow]:
        return self.windows if self.first_observed_window == 0 else self.windows[self.first_observed_window:]

    @property
    def usable_for_calibration(self) -> bool:
        if self.interruption is None:
            return True
        observed = self.observed
        return len(observed) >= MIN_PARTIAL_WINDOWS and sum(
            window.messages for window in observed
        ) >= MIN_PARTIAL_MESSAGES


class ReplayDownloader(ChatDownloader):
    """Aplica timeout também às solicitações HTTP antes da primeira mensagem."""

    def create_session(self, chat_downloader_class: type, overwrite: bool = False) -> Any:
        previous = self.get_session(chat_downloader_class)
        client = super().create_session(chat_downloader_class, overwrite)
        if client is not previous:
            client.session.request = partial(client.session.request, timeout=(5, 15))
        return client

    def twitch_replay(self, vod: Vod) -> Iterator[dict[str, Any]]:
        # O yt-dlp já resolveu os metadados. A consulta VideoMetadata da versão
        # 0.2.8 falha antes do replay em alguns VODs públicos.
        client = self.create_session(TwitchChatDownloader)
        params = {
            "max_attempts": 3,
            "interruptible_retry": False,
            "message_groups": ["messages"],
            "end_time": vod.duration_seconds,
        }
        yield from client._get_chat_messages_by_vod_id(vod.id, params, vod.duration_seconds)


def _replay_error(vod: Vod, error: Exception) -> ChatUnavailable:
    current: BaseException | None = error
    details: list[str] = []
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        message = str(current)
        response = getattr(current, "response", None)
        if getattr(response, "status_code", None) == 429 or re.search(r"\b429\b", message):
            return ChatRateLimited(f"Consultas limitadas por {vod.platform} (HTTP 429).")
        if message:
            details.append(message)
        current = current.__cause__ or current.__context__
    return ChatUnavailable(" | ".join(details[:2]) or type(error).__name__)


def _replay_messages(vod: Vod, kick_limits: ReplayLimits) -> Iterator[dict[str, Any]]:
    downloader = ReplayDownloader()
    received = False
    try:
        if vod.platform == "twitch":
            yield from downloader.twitch_replay(vod)
        else:
            for message in downloader.get_chat(str(vod.url), max_attempts=3, interruptible_retry=False):
                received = True
                yield message
    except SiteNotSupported as error:
        if vod.platform != "kick":
            raise ChatUnavailable(str(error)) from error
        yield from iter_kick_chat(vod, limits=kick_limits)
    except (ParsingError, NoContinuation) as error:
        if vod.platform != "youtube" or received:
            raise _replay_error(vod, error) from error
        yield from iter_youtube_replay(vod)
    except (ChatDownloaderError, RequestException, ValueError, KeyError, TypeError, OSError) as error:
        raise _replay_error(vod, error) from error
    finally:
        downloader.close()


def _reaction_tokens(message: ChatMessage) -> set[str]:
    sources = [message.message[:4000]]
    sources.extend(
        name for emote in message.emotes
        for name in [emote.get("name") or emote.get("text")]
        if isinstance(name, str)
    )
    tokens = set(TOKEN.findall(" ".join(sources).casefold()))
    for phrase in ("que isso", "lets go"):
        if phrase in message.message.casefold():
            tokens.add(phrase.replace(" ", ""))
    normalized = {token[:40] for token in tokens}
    return {token for token in normalized if any(p.fullmatch(token) for p in REACTION_PATTERNS.values())}


def summarize_chat(
    vod: Vod, window_seconds: int = WINDOW_SECONDS, *, allow_partial: bool = False,
) -> ChatSummary:
    windows = [ChatWindow() for _ in range(ceil(vod.duration_seconds / window_seconds))]
    message_total = 0
    oldest = len(windows)
    try:
        limits = CALIBRATION_LIMITS if allow_partial else MINING_LIMITS
        for item in _replay_messages(vod, limits):
            try:
                message = ChatMessage.model_validate(item)
            except ValidationError:
                continue
            if message.time_in_seconds >= vod.duration_seconds:
                continue
            index = int(message.time_in_seconds // window_seconds)
            window = windows[index]
            window.messages += 1
            window.reactions.update(_reaction_tokens(message))
            message_total += 1
            oldest = min(oldest, index)
    except (KickReplayRateLimited, KickReplayLimitReached) as error:
        # O cursor volta no tempo. A janela mais antiga pode ainda estar incompleta.
        first_observed = min(len(windows), oldest + 1)
        logger.warning(
            "Kick | VOD {} | {} | {} página(s), {} janela(s) com mensagens,"
            " {} janela(s) coberta(s), {} mensagem(ns) válida(s)",
            vod.id, f"HTTP 429 em {error.phase}" if isinstance(error, KickReplayRateLimited) else str(error),
            error.pages, sum(bool(window.messages) for window in windows),
            len(windows) - first_observed, message_total,
        )
        if not allow_partial:
            raise
        return ChatSummary(vod, windows, window_seconds, first_observed, error, message_total)
    if message_total == 0:
        raise ChatUnavailable("Replay sem mensagens com timestamp dentro do VOD.")
    return ChatSummary(vod, windows, window_seconds, message_count=message_total)


def calibrate_profile(streamer_slug: str, summaries: Iterable[ChatSummary]) -> ChatProfile:
    samples = list(summaries)
    if not samples or any(sample.vod.streamer_slug != streamer_slug for sample in samples):
        raise ValueError("A calibração exige amostras do mesmo canal.")
    window_seconds = samples[0].window_seconds
    if any(sample.window_seconds != window_seconds for sample in samples):
        raise ValueError("A calibração exige janelas de tamanho uniforme.")
    observed = [window for sample in samples for window in sample.observed]
    counts = [window.messages for window in observed]
    mean = fmean(counts)
    deviation = pstdev(counts)
    threshold = max(2, ceil(mean + 2.5 * max(deviation, sqrt(mean))))
    occurrences: Counter[str] = Counter()
    for window in observed:
        occurrences.update(window.reactions)
    recurring = {
        category: dict(
            Counter({token: count for token, count in occurrences.items() if count >= 2 and pattern.fullmatch(token)})
            .most_common(20)
        )
        for category, pattern in REACTION_PATTERNS.items()
    }
    return ChatProfile(
        streamer_slug=streamer_slug,
        source="partial" if any(sample.interruption is not None for sample in samples) else "observed",
        vod_ids=[sample.vod.id for sample in samples],
        window_seconds=window_seconds,
        sample_windows=len(counts),
        mean_messages=mean,
        stddev_messages=deviation,
        peak_threshold=threshold,
        reactions=recurring,
    )


def detect_peaks(
    summary: ChatSummary, profile: ChatProfile, clips: ClipConfig, quota: int
) -> list[ClipCandidate]:
    if summary.vod.streamer_slug != profile.streamer_slug or summary.window_seconds != profile.window_seconds:
        raise ValueError("O replay e o perfil devem pertencer ao mesmo canal e usar a mesma janela.")
    duration = summary.vod.duration_seconds
    preferred = (clips.min_duration_seconds + clips.max_duration_seconds) // 2
    length = min(preferred, duration)
    if length < clips.min_duration_seconds or quota <= 0:
        return []
    learned = {token for category in profile.reactions.values() for token in category}
    scale = max(profile.stddev_messages, sqrt(profile.mean_messages), 1)
    candidates: list[ClipCandidate] = []
    for index, window in enumerate(summary.windows):
        if window.messages < profile.peak_threshold:
            continue
        offset = index * profile.window_seconds
        peak = (offset + min(offset + profile.window_seconds, duration)) / 2
        start = min(max(0, peak - length * 2 / 3), duration - length)
        reaction_count = sum(window.reactions[token] for token in learned)
        score = max(0, (window.messages - profile.mean_messages) / scale)
        score += min(1, reaction_count / window.messages)
        candidates.append(ClipCandidate(
            start_seconds=start,
            end_seconds=min(duration, start + length),
            peak_seconds=peak,
            message_count=window.messages,
            score=score,
        ))

    selected: list[ClipCandidate] = []
    for candidate in sorted(candidates, key=lambda item: (-item.score, item.peak_seconds)):
        if all(candidate.end_seconds <= item.start_seconds or candidate.start_seconds >= item.end_seconds
               for item in selected):
            selected.append(candidate)
            if len(selected) == quota:
                break
    return sorted(selected, key=lambda item: item.start_seconds)
