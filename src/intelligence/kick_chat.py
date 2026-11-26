"""Replay de chat pela interface web pública do player da Kick."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from math import ceil
from queue import Empty, Full, Queue
from threading import Event, Thread
from time import monotonic, sleep
from typing import Any

import requests
from loguru import logger

from src.crawler.models import Vod
from src.intelligence import ChatRateLimited, ChatUnavailable

KICK_API = "https://kick.com/api/v2"
PAGE_PAUSE_SECONDS = 0.5
VOD_PAUSE_SECONDS = 2
MAX_RETRY_WAIT_SECONDS = 30
CONNECT_TIMEOUT = 4
READ_TIMEOUT = 8
REQUEST_DEADLINE_SECONDS = 15
PROGRESS_SECONDS = 10


@dataclass(frozen=True)
class ReplayLimits:
    seconds: float
    pages: int


CALIBRATION_LIMITS = ReplayLimits(seconds=90, pages=120)
MINING_LIMITS = ReplayLimits(seconds=300, pages=500)


class KickReplayRateLimited(ChatRateLimited):
    def __init__(self, reason: str, *, pages: int, phase: str) -> None:
        super().__init__(reason)
        self.pages = pages
        self.phase = phase


class KickReplayLimitReached(ChatUnavailable):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.pages = 0


@dataclass
class ReplayBudget:
    deadline: float
    stopped: Event = field(default_factory=Event)
    request_deadline: float | None = None

    def remaining(self) -> float:
        remaining = self.deadline - monotonic()
        if remaining <= 0 or self.stopped.is_set():
            raise KickReplayLimitReached("limite de tempo do VOD atingido")
        return remaining

    def pause(self, seconds: float) -> None:
        if seconds >= self.remaining():
            raise KickReplayLimitReached("a próxima espera excederia o limite de tempo do VOD")
        sleep(seconds)


def _retry_after_seconds(value: str | None) -> int:
    if not value:
        return 0
    value = value.strip()
    if value.isascii() and value.isdigit():
        return int(value) if len(value) < 10 else MAX_RETRY_WAIT_SECONDS + 1
    try:
        until = parsedate_to_datetime(value)
        if until.tzinfo is None:
            until = until.replace(tzinfo=UTC)
        return max(0, ceil((until - datetime.now(UTC)).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return 0


def _get_json(
    session: requests.Session, path: str, params: dict[str, str] | None = None, *,
    vod_id: str, budget: ReplayBudget,
) -> dict[str, Any]:
    for attempt in range(3):
        try:
            remaining = budget.remaining()
            budget.request_deadline = monotonic() + min(REQUEST_DEADLINE_SECONDS, remaining)
            try:
                response = session.get(f"{KICK_API}/{path}", params=params, timeout=(
                    min(CONNECT_TIMEOUT, remaining), min(READ_TIMEOUT, remaining),
                ))
            finally:
                budget.request_deadline = None
            budget.remaining()
            if response.status_code == 429:
                retry_after = _retry_after_seconds(response.headers.get("Retry-After"))
                if attempt == 2 or retry_after > MAX_RETRY_WAIT_SECONDS:
                    detail = f" A Kick pede aguardar {retry_after}s." if retry_after else ""
                    raise ChatRateLimited(f"A Kick limitou as consultas de replay (HTTP 429).{detail}")
                delay = max(2 ** (attempt + 1), retry_after)
                if delay >= budget.remaining():
                    raise ChatRateLimited("HTTP 429 da Kick; o recuo excederia o tempo restante do VOD.")
                logger.warning("Kick | VOD {} | HTTP 429 | nova tentativa em {}s", vod_id, delay)
                budget.pause(delay)
                continue
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict):
                return payload
            raise ChatUnavailable("Resposta inesperada da Kick.")
        except requests.HTTPError as error:
            status = error.response.status_code if error.response is not None else 0
            if status < 500 or attempt == 2:
                raise ChatUnavailable(f"Replay da Kick indisponível (HTTP {status}).") from error
        except (requests.Timeout, requests.ConnectionError) as error:
            if attempt == 2:
                raise ChatUnavailable(f"Falha de conexão com a Kick: {error}") from error
            logger.warning("Kick | VOD {} | solicitação sem resposta ({}) | tentativa {}/3",
                           vod_id, type(error).__name__, attempt + 1)
        except (requests.RequestException, ValueError) as error:
            raise ChatUnavailable(f"Resposta de replay da Kick inválida: {error}") from error
        budget.pause(2 ** attempt)
    raise ChatUnavailable("As tentativas de obter o replay da Kick se esgotaram.")


def _message_time(raw: Any) -> datetime | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("created_at"), str):
        return None
    try:
        timestamp = datetime.fromisoformat(raw["created_at"])
    except ValueError:
        return None
    return timestamp.replace(tzinfo=UTC) if timestamp.tzinfo is None else timestamp.astimezone(UTC)


def _read_pages(vod: Vod, limits: ReplayLimits, budget: ReplayBudget) -> Iterator[list[dict[str, Any]]]:
    start = vod.started_at
    if start is None:
        raise ChatUnavailable("A Kick não informou o horário de início do VOD.")
    end = start + timedelta(seconds=vod.duration_seconds)
    cursor = str(int(end.timestamp() * 1_000_000) + 1_000_000)
    seen_cursors: set[str] = set()
    previous_ids: set[str] = set()
    pages = 0
    budget.pause(VOD_PAUSE_SECONDS)
    with requests.Session() as session:
        session.headers["Accept"] = "application/json"
        channel_id = vod.platform_channel_id
        if not channel_id:
            streamer = (vod.url.path or "").strip("/").split("/")[0]
            try:
                channel = _get_json(session, f"channels/{streamer}", vod_id=vod.id, budget=budget)
            except ChatRateLimited as error:
                raise KickReplayRateLimited(str(error), pages=0, phase="identificação do canal") from error
            channel_id = str(channel.get("id", ""))
            budget.pause(PAGE_PAUSE_SECONDS)
        if not channel_id.isascii() or not channel_id.isdigit():
            raise ChatUnavailable("A Kick não informou um identificador de canal válido.")

        for _ in range(limits.pages):
            budget.remaining()
            if cursor in seen_cursors:
                raise ChatUnavailable("A paginação do replay da Kick se repetiu.")
            seen_cursors.add(cursor)
            if pages:
                budget.pause(PAGE_PAUSE_SECONDS)
            try:
                payload = _get_json(
                    session, f"channels/{channel_id}/messages", {"cursor": cursor}, vod_id=vod.id, budget=budget,
                )
            except ChatRateLimited as error:
                raise KickReplayRateLimited(str(error), pages=pages, phase="paginação") from error
            data = payload.get("data")
            if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
                raise ChatUnavailable("O replay da Kick retornou uma página sem lista de mensagens.")
            pages += 1
            reached_start = False
            current_ids: set[str] = set()
            valid_timestamps = 0
            messages: list[dict[str, Any]] = []
            for raw in data["messages"]:
                timestamp = _message_time(raw)
                if timestamp is None:
                    continue
                valid_timestamps += 1
                if timestamp < start:
                    reached_start = True
                    continue
                if timestamp >= end:
                    continue
                message_id = raw.get("id")
                if message_id is not None:
                    identity = str(message_id)
                    duplicate = identity in current_ids or identity in previous_ids
                    current_ids.add(identity)
                    if duplicate:
                        continue
                messages.append({
                    "time_in_seconds": (timestamp - start).total_seconds(),
                    "message": raw.get("content", ""),
                })
            if data["messages"] and not valid_timestamps:
                raise ChatUnavailable("O replay da Kick retornou mensagens sem timestamps válidos.")
            yield messages
            if reached_start or data.get("cursor") in (None, ""):
                return
            cursor = str(data["cursor"])
            previous_ids = current_ids
    raise KickReplayLimitReached(f"limite de {limits.pages} páginas do VOD atingido")


def iter_kick_chat(vod: Vod, *, limits: ReplayLimits = MINING_LIMITS) -> Iterator[dict[str, Any]]:
    """Supervisiona o transporte, inclusive quando uma chamada não retorna no prazo."""
    started = monotonic()
    budget = ReplayBudget(started + limits.seconds)
    results: Queue[list[dict[str, Any]] | Exception | None] = Queue(maxsize=2)

    def emit(value: list[dict[str, Any]] | Exception | None) -> None:
        while not budget.stopped.is_set():
            try:
                results.put(value, timeout=0.25)
                return
            except Full:
                continue

    def read() -> None:
        try:
            for page in _read_pages(vod, limits, budget):
                emit(page)
            emit(None)
        except Exception as error:
            emit(error)

    logger.info("Kick | VOD {} | leitura limitada a {}s e {} páginas", vod.id, limits.seconds, limits.pages)
    Thread(target=read, name="kick-replay", daemon=True).start()
    pages = message_count = 0
    next_report = started + PROGRESS_SECONDS
    try:
        while True:
            now = monotonic()
            if now >= budget.deadline:
                raise KickReplayLimitReached("limite de tempo do VOD atingido")
            request_deadline = budget.request_deadline
            if request_deadline is not None and now >= request_deadline:
                raise KickReplayLimitReached(f"uma solicitação excedeu {REQUEST_DEADLINE_SECONDS}s")
            wake_at = min(now + 0.5, budget.deadline, next_report)
            if request_deadline is not None:
                wake_at = min(wake_at, request_deadline)
            try:
                result = results.get(timeout=max(0, wake_at - now))
            except Empty:
                now = monotonic()
                if now >= next_report:
                    logger.info(
                        "Kick | VOD {} | aguardando dados | {} página(s), {} mensagem(ns) em {:.0f}s",
                        vod.id, pages, message_count, now - started,
                    )
                    next_report = now + PROGRESS_SECONDS
                continue
            if result is None:
                logger.info("Kick | VOD {} | leitura concluída em {:.0f}s | {} página(s), {} mensagem(ns)",
                            vod.id, monotonic() - started, pages, message_count)
                return
            if isinstance(result, Exception):
                raise result
            pages += 1
            message_count += len(result)
            if pages == 1 or pages % 10 == 0 or now >= next_report:
                logger.info("Kick | VOD {} | {} página(s), {} mensagem(ns) em {:.0f}s",
                            vod.id, pages, message_count, now - started)
                next_report = now + PROGRESS_SECONDS
            yield from result
    except KickReplayLimitReached as error:
        error.pages = pages
        raise
    finally:
        budget.stopped.set()
