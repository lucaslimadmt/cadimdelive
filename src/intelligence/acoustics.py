"""Compactação com intervalos de amostras explícitos e energia no relógio original."""

import re
import subprocess
from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from threading import Event
from wave import open as open_wave

from pydantic import BaseModel

from src.crawler.curation_media import MediaTools
from src.intelligence.transcriber import SpeechSpan, Transcript
from src.utils.processes import run_bounded
from src.utils.curation_window import CurationWindow

RATE = 16_000
TEMPO = 1.4
EDGE = round(0.35 * RATE)


class VocalPeak(BaseModel):
    start: float
    end: float
    dbfs: float


@dataclass(frozen=True)
class AudioSpan:
    original_start: int
    original_end: int
    compact_start: int
    compact_end: int


@dataclass(frozen=True)
class AudioMap:
    spans: tuple[AudioSpan, ...]
    original_offset: float = 0

    @property
    def duration(self) -> float:
        return self.spans[-1].compact_end / RATE if self.spans else 0

    def original(self, compressed: float, *, end: bool = False) -> float:
        sample = max(0, round(compressed * RATE))
        index = bisect_right(self.spans, sample, key=lambda span: span.compact_start) - 1
        index = max(0, index)
        if end and index > 0 and sample == self.spans[index].compact_start:
            index -= 1
        span = self.spans[index]
        position = min(span.original_end, span.original_start + max(0.0, sample - span.compact_start) * TEMPO)
        if end and sample >= span.compact_end:
            position = span.original_end
        return self.original_offset + position / RATE


def make_map(samples: int, silence: list[tuple[float, float]], offset: float = 0) -> AudioMap:
    retained = []
    cursor = 0
    for start, end in sorted(silence):
        first = min(samples, max(0, round(start * RATE) + EDGE))
        last = min(samples, max(0, round(end * RATE) - EDGE))
        if last <= max(first, cursor):
            continue
        if first > cursor:
            retained.append((cursor, first))
        cursor = last
    if cursor < samples:
        retained.append((cursor, samples))
    mapped = []
    position = 0
    for start, end in retained:
        count = max(1, round((end - start) / TEMPO))
        mapped.append(AudioSpan(start, end, position, position + count))
        position += count
    return AudioMap(tuple(mapped), offset)


def remap(transcript: Transcript, mapping: AudioMap) -> Transcript:
    def shift(span: SpeechSpan) -> dict[str, float]:
        start = mapping.original(span.start)
        return {"start": start, "end": max(start, mapping.original(span.end, end=True))}

    return transcript.model_copy(update={"segments": [
        segment.model_copy(update={**shift(segment), "words": [
            word.model_copy(update=shift(word)) for word in segment.words
        ]}) for segment in transcript.segments
    ]})


def prepare_audio(source: Path, destination: Path, tools: MediaTools, offset: float, *,
                  window: CurationWindow | None = None, cancel: Event | None = None) -> tuple[AudioMap, list[VocalPeak]]:
    with open_wave(str(source), "rb") as wav:
        samples = wav.getnframes()
    duration = samples / RATE
    silence: list[tuple[float, float]] = []
    levels: list[VocalPeak] = []
    opened = None
    timestamp = 0.0

    def observe(line: str) -> None:
        nonlocal opened, timestamp
        if match := re.search(r"silence_start:\s*([-\d.]+)", line):
            opened = float(match[1])
        if (match := re.search(r"silence_end:\s*([-\d.]+)", line)) and opened is not None:
            silence.append((opened, float(match[1])))
            opened = None
        if match := re.search(r"pts_time:\s*([-\d.]+)", line):
            timestamp = float(match[1])
        if match := re.search(r"RMS_level=([-\d.]+)$", line):
            levels.append(VocalPeak(start=offset + timestamp, end=offset + min(duration, timestamp + 5),
                                    dbfs=float(match[1])))

    run_bounded([
        str(tools.ffmpeg), "-nostdin", "-hide_banner", "-i", str(source), "-vn", "-af",
        "silencedetect=n=-55dB:d=1.4,asetnsamples=n=80000:p=0,"
        "astats=metadata=1:reset=1,ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file=-",
        "-f", "null", "-",
    ], cwd=source.parent, timeout=window.budget(150, editorial=True) if window else 150,
        on_line=observe, cancel=cancel)
    if opened is not None:
        silence.append((opened, duration))
    if any(start <= 1 / RATE and end >= duration - 1 / RATE for start, end in silence):
        return AudioMap((), offset), []
    baseline = median([level.dbfs for level in levels if level.dbfs >= -55] or [-55])
    peaks = [level for level in levels if level.dbfs >= max(-38, baseline + 3)]
    mapping = make_map(samples, silence, offset)
    if not mapping.spans:
        return mapping, peaks
    inputs = "".join(f"[s{index}]" for index in range(len(mapping.spans)))
    filters = [f"[0:a]asplit={len(mapping.spans)}{inputs}"] if len(mapping.spans) > 1 else []
    for index, span in enumerate(mapping.spans):
        first = f"s{index}" if filters and len(mapping.spans) > 1 else "0:a"
        count = span.compact_end - span.compact_start
        filters.append(
            f"[{first}]atrim=start_sample={span.original_start}:end_sample={span.original_end},"
            f"asetpts=PTS-STARTPTS,apad=pad_dur=0.12,atempo={TEMPO},apad,atrim=end_sample={count}[p{index}]"
        )
    target = "p0"
    if len(mapping.spans) > 1:
        target = "out"
        filters.append("".join(f"[p{i}]" for i in range(len(mapping.spans))) +
                       f"concat=n={len(mapping.spans)}:v=0:a=1[out]")
    expression = ";\n".join(filters)
    command = [str(tools.ffmpeg), "-nostdin", "-v", "error", "-y", "-i", str(source)]
    output = ["-map", f"[{target}]", "-c:a", "pcm_s16le", str(destination)]
    if len(expression) <= 16_000:
        run_bounded([*command, "-filter_complex", expression, *output], cwd=source.parent,
                    timeout=window.budget(150, editorial=True) if window else 150, cancel=cancel)
    else:
        graph = destination.with_suffix(".filters")
        graph.write_text(expression, encoding="ascii")
        diagnostics: list[str] = []
        try:
            run_bounded([*command, "-/filter_complex", str(graph), *output], cwd=source.parent,
                        timeout=window.budget(150, editorial=True) if window else 150,
                        on_line=diagnostics.append, cancel=cancel)
        except subprocess.CalledProcessError as error:
            if not any("Unrecognized option '/filter_complex'" in line for line in diagnostics):
                raise ValueError("FFmpeg falhou na compactação: " + " | ".join(diagnostics[-3:])) from error
            run_bounded([*command, "-filter_complex_script", str(graph), *output], cwd=source.parent,
                        timeout=window.budget(150, editorial=True) if window else 150, cancel=cancel)
    with open_wave(str(destination), "rb") as wav:
        if wav.getnframes() != mapping.spans[-1].compact_end:
            raise ValueError("A duração compactada diverge do mapa de amostras.")
    return mapping, peaks
