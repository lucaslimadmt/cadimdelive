"""Legendas em português obtidas sem áudio ou vídeo."""

import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from loguru import logger

from src.crawler.chapters import Window
from src.intelligence.transcriber import SpeechSegment, SpeechSpan, Transcript
from src.utils.paths import ROOT
from src.utils.processes import run_bounded


def parse_json3(payload: str | bytes, windows: list[Window]) -> Transcript:
    segments = []
    previous: str | None = None
    previous_end = -1.0
    for event in sorted(json.loads(payload).get("events", []), key=lambda cue: cue.get("tStartMs", 0)):
        tokens = event.get("segs") or []
        text = " ".join("".join(token.get("utf8", "") for token in tokens).split())
        start = event.get("tStartMs", 0) / 1000
        end = start + event.get("dDurationMs", 0) / 1000
        if not text or (text == previous and start < previous_end):
            continue
        # Só usa offsets que foram fornecidos pela origem.
        words = []
        for index, token in enumerate(tokens):
            value = " ".join(token.get("utf8", "").split())
            if not value:
                continue
            left = start + token.get("tOffsetMs", 0) / 1000
            following = next((other["tOffsetMs"] for other in tokens[index + 1:] if "tOffsetMs" in other), None)
            right = min(end, start + following / 1000) if following is not None else end
            if right > left:
                words.append(SpeechSpan(start=left, end=right, text=value))
        if not any("tOffsetMs" in token for token in tokens) and end > start:
            words = [SpeechSpan(start=start, end=end, text=text)]
        for left, right in windows:
            kept = [word for word in words if left <= word.start and word.end <= right]
            if kept:
                segments.append(SpeechSegment(start=kept[0].start, end=kept[-1].end,
                                              text=" ".join(word.text for word in kept), words=kept))
        previous = text
        previous_end = end
    return Transcript(language="pt", segments=segments)


def native_transcript(url: str, directory: Path, windows: list[Window], *, timeout: float = 45,
                      cancel: Event | None = None) -> Transcript | None:
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".curation-subs-", dir=directory) as scratch:
        folder = Path(scratch)
        try:
            run_bounded([
                sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-playlist",
                "--write-auto-sub", "--write-sub", "--sub-lang", "pt,pt-BR", "--sub-format", "json3",
                "--socket-timeout", "10", "--retries", "0", "--skip-download",
                "-o", str(folder / "captions.%(ext)s"), "--", url,
            ], cwd=ROOT, timeout=timeout, cancel=cancel)
            for path in sorted(folder.glob("captions.*.json3"), key=lambda candidate: ".pt-BR." not in candidate.name):
                transcript = parse_json3(path.read_bytes(), windows)
                if transcript.segments:
                    return transcript
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
            logger.info("YouTube | legendas em português indisponíveis ({})", type(error).__name__)
    return None
