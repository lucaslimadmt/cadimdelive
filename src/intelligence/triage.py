"""Escolhe onde olhar antes de enviar mídia para análise editorial."""

from dataclasses import dataclass
from statistics import median
from typing import Literal

from src.crawler.chapters import Window
from src.crawler.engagement import Signal
from src.transcriber.speakers import Speakers


@dataclass(frozen=True)
class Focus:
    second: float
    source: Literal["community", "most_replayed", "chat", "streamer_voice"]
    strength: float


def voice_focus(speakers: Speakers) -> list[Focus]:
    turns = [turn for turn in speakers.turns if turn.speaker == "STREAMER" and turn.level is not None]
    if len(turns) < 5:
        return []
    typical = median(turn.level for turn in turns)
    return [Focus((turn.start + turn.end) / 2, "streamer_voice", min(1.0, (turn.level - typical) / 20))
            for turn in turns if 0 < turn.end - turn.start <= 30 and turn.level - typical >= 9]


def exploration_frames(core: Window) -> list[float]:
    start, end = core
    return [round(start + (end - start) * relative, 3) for relative in (.15, .5, .85)]


def frame_plan(core: Window, rows: list[list[float | str]], reactions: list[tuple[int, int, int]],
               signals: list[Signal], voice: list[Focus]) -> tuple[list[float], list[Focus]]:
    left, right = core
    focus = [Focus(signal.anchor, signal.kind, .65 + signal.strength * .35)
             for signal in signals if left <= signal.anchor < right]
    focus.extend(point for point in voice if left <= point.second < right)
    typical = median([laughs for _, _, laughs in reactions]) if len(reactions) >= 3 else 0
    focus.extend(Focus(max(left, second - 3.0), "chat", min(.9, .45 + laughs / (12 + 4 * typical)))
                 for second, messages, laughs in reactions
                 if left <= second < right and messages >= 3 and laughs >= max(3, 2 * typical))
    strongest: list[Focus] = []
    for point in sorted(focus, key=lambda hint: (-hint.strength, hint.second)):
        if all(abs(point.second - prior.second) >= 22 for prior in strongest):
            strongest.append(point)
        if len(strongest) == 2:
            break
    explorations = exploration_frames(core)
    if not strongest:
        rich_speech = len(rows) >= 8 or sum(len(str(row[2]).split()) for row in rows) >= 90
        return ([] if rich_speech else explorations), []
    anchor = strongest[0].second
    if len(rows) < 8 and all(point.source == "chat" for point in strongest):
        return sorted(set([*explorations, round(anchor, 3)])), strongest
    other = strongest[1].second if len(strongest) > 1 else max(explorations, key=lambda second: abs(second - anchor))
    # Dois quadros antes/depois da pista principal e um em outro ponto do bloco.
    times = [max(left, anchor - 8), min(right - min(.01, (right - left) / 4), anchor + 6), other]
    return sorted({round(second, 3) for second in times}), strongest
