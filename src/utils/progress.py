"""Eventos de progresso compartilhados entre os processos e o painel."""

import os
import re
from collections.abc import Callable
from math import isfinite
from time import monotonic

ProgressCallback = Callable[[float], None]
RUN_ID_ENV = "CADIM_PANEL_RUN_ID"
TRANSFER_MARKER = "CADIM_TRANSFER"
TRANSFER_TEMPLATE = f"download:{TRANSFER_MARKER} %(progress._percent_str)s"


def current_run_id() -> str | None:
    return os.getenv(RUN_ID_ENV) or None


def fraction(done: float, total: float) -> float:
    if total <= 0 or not isfinite(total) or not isfinite(done):
        return 0.0
    return min(1.0, max(0.0, done / total))


def progress_label(label: str, value: float, detail: str = "") -> str:
    percent = f"{int(round(fraction(value, 1.0) * 100, 12))}%"
    return f"{label}: {percent}" + (f" · {detail}" if detail else "")


def progress_line(line: str, duration: float) -> tuple[bool, float | None]:
    """Reconhece eventos do yt-dlp e do protocolo -progress do FFmpeg."""
    if line.startswith(TRANSFER_MARKER):
        match = re.search(r"([0-9]+(?:\.[0-9]+)?)%", line)
        return True, fraction(float(match[1]), 100) if match else None
    key, sep, value = line.partition("=")
    if sep and key == "out_time_us":
        try:
            return True, fraction(int(value), duration * 1_000_000)
        except ValueError:
            return True, None
    if sep and key in {"bitrate", "total_size", "out_time_ms", "out_time", "speed", "progress",
                       "frame", "fps", "dup_frames", "drop_frames"}:
        return True, None
    return bool(sep and re.fullmatch(r"stream_\d+_\d+_q", key)), None


def media_events(duration: float, on_progress: ProgressCallback,
                 on_output: Callable[[str], None]) -> Callable[[str], None]:
    def handle(line: str) -> None:
        machine, value = progress_line(line, duration)
        if value is not None:
            on_progress(value)
        elif not machine and line:
            on_output(line)

    return handle


def paced_progress(callback: ProgressCallback) -> ProgressCallback:
    """Limita gravações no disco e mantém o progresso monotônico por etapa."""
    previous = -1.0
    last_sent = float("-inf")

    def report(value: float) -> None:
        nonlocal previous, last_sent
        now = monotonic()
        if value > previous and (value == 1.0 or now - last_sent >= 0.5):
            callback(value)
            previous, last_sent = value, now

    return report
