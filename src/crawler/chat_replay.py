"""Coleta retomável de chat replay e índice de atividade por segundo."""

import json
import subprocess
import sys
from collections.abc import Callable
from bisect import bisect_left
from functools import cached_property
from collections import Counter
from math import log1p
from pathlib import Path
from threading import Event
from typing import Annotated

from loguru import logger
from pydantic import BaseModel, Field, ValidationError

from src.crawler.models import Vod
from src.intelligence.chat_radar import ChatMessage, _reaction_tokens, _replay_messages
from src.intelligence.kick_chat import ReplayLimits
from src.utils.atomic_files import atomic_write_text
from src.utils.paths import ROOT
from src.utils.processes import run_bounded


class ChatSecond(BaseModel):
    messages: Annotated[int, Field(ge=0)] = 0
    reactions: Annotated[int, Field(ge=0)] = 0


class ReplayIndex(BaseModel):
    source_seconds: float | None = None
    complete: bool = False
    seconds: dict[int, ChatSecond] = Field(default_factory=dict)

    @cached_property
    def ordered_seconds(self) -> list[int]:
        return sorted(self.seconds)

    def summary(self, start: float, end: float) -> list[int]:
        indices = self.ordered_seconds
        active = [self.seconds[when] for when in indices[bisect_left(indices, start):bisect_left(indices, end)]]
        return [sum(value.messages for value in active), sum(value.reactions for value in active),
                max((value.messages for value in active), default=0)]

    def strength(self, start: float, end: float) -> float | None:
        if not self.seconds or end <= start:
            return None
        moments = [self.seconds.get(second, ChatSecond()) for second in range(int(start), int(end) + 1)]
        peak = max((value.messages for value in moments), default=0)
        if peak == 0:
            return 0.0 if self.complete else None
        typical = sum(value.messages for value in self.seconds.values()) / len(self.seconds)
        # Uma reação após alguns segundos quietos vale mais que tráfego constante.
        reaction = sum(value.reactions for value in moments)
        burst = max((item.messages for i, item in enumerate(moments) if
                     i >= 3 and all(not prior.messages for prior in moments[i - 3:i])), default=0)
        return min(1.0, (log1p(peak / typical) + 0.25 * log1p(reaction) + 0.25 * log1p(burst)) / 3)


def collect_replay(vod: Vod, directory: Path, *, timeout: float = 600,
                   progress: Callable[[float], None] | None = None, cancel: Event | None = None) -> ReplayIndex:
    output = directory / "chat_replay.ndjson"
    snapshot = directory / "chat_index.json"
    if snapshot.is_file():
        try:
            index = ReplayIndex.model_validate_json(snapshot.read_bytes())
            if index.complete and index.source_seconds == vod.duration_seconds:
                return index
        except ValidationError:
            pass
    request = directory / "chat_vod.json"
    atomic_write_text(request, vod.model_dump_json())
    # Um replay parcial continua disponível na retomada ou em falha de rede.
    staged = directory / "chat_replay.incomplete.ndjson"
    complete = True
    try:
        run_bounded([sys.executable, "-m", "src.crawler.chat_replay", str(request), str(staged), str(timeout)],
                    cwd=ROOT, timeout=timeout, cancel=cancel, on_line=lambda line: progress(float(line.split()[1]))
                    if progress and line.startswith("CADIM_CHAT ") else None)
    except (OSError, subprocess.SubprocessError) as error:
        logger.warning("{} | chat replay parcial ou indisponível ({})", vod.id, type(error).__name__)
        complete = False
    if staged.is_file() and (complete or not output.exists() or staged.stat().st_size > output.stat().st_size):
        staged.replace(output)
    counts: Counter[int] = Counter()
    reactions: Counter[int] = Counter()
    if output.is_file():
        with output.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    second, _, reacted = json.loads(line)
                    if isinstance(second, int) and 0 <= second <= vod.duration_seconds:
                        counts[second] += 1
                        reactions[second] += int(reacted)
                except (TypeError, ValueError):
                    continue
    index = ReplayIndex(source_seconds=vod.duration_seconds, complete=complete and bool(counts), seconds={
        second: ChatSecond(messages=count, reactions=reactions[second]) for second, count in counts.items()
    })
    atomic_write_text(snapshot, index.model_dump_json())
    return index


def _worker(vod_file: Path, output: Path, timeout: float) -> None:
    vod = Vod.model_validate_json(vod_file.read_bytes())
    last_percent = -1
    with output.open("w", encoding="utf-8", buffering=1) as stream:
        for raw in _replay_messages(vod, ReplayLimits(seconds=max(1, timeout - 5), pages=100_000)):
            try:
                message = ChatMessage.model_validate(raw)
            except ValidationError:
                continue
            if message.time_in_seconds <= vod.duration_seconds:
                stream.write(json.dumps((int(message.time_in_seconds), message.message, bool(_reaction_tokens(message))),
                                        ensure_ascii=False) + "\n")
                percent = int(100 * message.time_in_seconds / max(1, vod.duration_seconds))
                if percent > last_percent:
                    last_percent = percent
                    print(f"CADIM_CHAT {percent / 100:.2f}", flush=True)


if __name__ == "__main__":
    _worker(Path(sys.argv[1]), Path(sys.argv[2]), float(sys.argv[3]))
