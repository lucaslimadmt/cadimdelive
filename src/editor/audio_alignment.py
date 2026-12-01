"""Confere a origem do trecho bruto contra o áudio local do VOD."""

from pathlib import Path
from subprocess import SubprocessError

import numpy as np
from loguru import logger
from numpy.typing import NDArray
from pydantic import BaseModel, Field

from src.crawler.curation_media import MediaTools
from src.editor.peakcut import AUDIO_RATE, SEARCH_SECONDS, match_audio
from src.utils.curation_window import CurationWindow, WindowElapsed
from src.utils.processes import run_bounded

PROBE_SECONDS = 3.


class AudioAlignment(BaseModel):
    snapshot: str
    shift_seconds: float = Field(ge=-SEARCH_SECONDS, le=SEARCH_SECONDS)
    raw_duration_seconds: float = Field(gt=0)
    raw_size: int = Field(gt=0)
    raw_modified_ns: int

    def matches(self, snapshot: str, size: int, modified_ns: int) -> bool:
        return (self.snapshot, self.raw_size, self.raw_modified_ns) == (snapshot, size, modified_ns)


def _decode(tools: MediaTools, path: Path, start: float, seconds: float,
            window: CurationWindow | None) -> NDArray[np.int16]:
    timeout = window.budget(6, reserve=8) if window else 6
    raw = run_bounded([
        str(tools.ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin",
        "-ss", f"{start:.6f}", "-i", str(path.resolve()), "-t", f"{seconds:.6f}",
        "-map", "0:a:0", "-ac", "1", "-ar", str(AUDIO_RATE), "-f", "s16le", "-",
    ], cwd=path.parent, timeout=timeout, capture=True)
    return np.frombuffer(raw, dtype="<i2")


def measure_alignment(tools: MediaTools, source: Path, vod_directory: Path,
                      snapshot: str, raw_start: float, duration: float,
                      window: CurationWindow | None = None) -> AudioAlignment | None:
    audio = vod_directory / "audio.m4a"
    receipt = vod_directory / "audio.snapshot"
    try:
        if (duration < 8 or not audio.is_file() or not receipt.is_file()
            or any(path.resolve() != path.absolute() for path in (audio, receipt))
            or receipt.read_text(encoding="utf-8").strip() != snapshot):
            return None
        offsets = []
        for probe in (.35, duration * .58):
            expected = raw_start + probe
            reference_start = max(0., expected - SEARCH_SECONDS)
            excerpt = _decode(tools, source, probe, PROBE_SECONDS, window)
            reference = _decode(tools, audio, reference_start,
                                expected - reference_start + SEARCH_SECONDS + PROBE_SECONDS, window)
            match = match_audio(reference, excerpt)
            if match is None:
                logger.debug("Sincronia | {} | áudio sem correspondência conclusiva", source.name)
                return None
            offsets.append(reference_start + match - expected)
        if abs(offsets[0] - offsets[1]) > .12:
            logger.debug("Sincronia | {} | comparações de áudio divergiram", source.name)
            return None
        shift = sum(offsets) / len(offsets)
        if abs(shift) < .08:
            shift = 0.
        if abs(shift) > SEARCH_SECONDS:
            return None
        stat = source.stat()
        return AudioAlignment(snapshot=snapshot, shift_seconds=round(shift, 6), raw_duration_seconds=duration,
                              raw_size=stat.st_size, raw_modified_ns=stat.st_mtime_ns)
    except (OSError, ValueError, SubprocessError, WindowElapsed) as error:
        logger.debug("Sincronia | {} | referência indisponível ({})", source.name, type(error).__name__)
        return None
