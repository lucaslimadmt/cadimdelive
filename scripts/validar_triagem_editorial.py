"""Compara os planos de amostragem em VODs e avaliações locais."""

import argparse
import json
import sqlite3
from collections import Counter
from pathlib import Path

from src.crawler.chat_replay import ReplayIndex
from src.curation import CuratedVod, TranscriptArtifact
from src.editor.curated_processing import _clip_id
from src.intelligence.curator import window_transcript
from src.intelligence.editorial import _blocks, _chat_hints, _editorial_transcript
from src.intelligence.triage import exploration_frames, frame_plan, voice_focus
from src.transcriber.speakers import Speakers
from src.utils.atomic_files import atomic_write_text
from src.utils.paths import STATE_DIR, TEMP_DIR


def compare(manifest: Path, feedback: dict[str, bool]) -> dict:
    artifact = CuratedVod.model_validate_json(manifest.read_bytes())
    source = TranscriptArtifact.model_validate_json(manifest.with_name("transcript.json").read_bytes())
    transcript = _editorial_transcript(source)
    chat_path = manifest.with_name("chat_index.json")
    chat = ReplayIndex.model_validate_json(chat_path.read_bytes()) if chat_path.is_file() else ReplayIndex()
    cache = manifest.parent / "multimodal"
    recordings = [*cache.glob(f"speakers/{artifact.snapshot}/speakers-*.json"),
                  *cache.glob(f"multimodal-v9/{artifact.snapshot}/speakers-*.json")]
    latest = max(recordings, key=lambda path: (path.stat().st_mtime_ns, path.name), default=None)
    voice = voice_focus(Speakers.model_validate_json(latest.read_bytes())) if latest else []
    counts = Counter()
    previous, current = [], []
    for core, context, _ in _blocks(source.windows or [(0, source.duration_seconds)]):
        rows = window_transcript(transcript, *context)
        signals = [signal for signal in artifact.vod.signals if core[0] <= signal.anchor < core[1]]
        old = exploration_frames(core) if len(rows) < 8 or signals else []
        new, focus = frame_plan(core, rows, _chat_hints(chat, context), signals, voice)
        previous.extend(old)
        current.extend(new)
        counts.update(blocks=1, before=len(old), after=len(new), focused_blocks=bool(focus))

    uncovered_approvals = []
    for clip in artifact.clips:
        identity = _clip_id(artifact.vod, clip.media_stem)
        if identity not in feedback:
            continue
        group = "approved" if feedback[identity] else "rejected"
        old_frame = any(clip.start_time <= second <= clip.end_time for second in previous)
        new_frame = any(clip.start_time <= second <= clip.end_time for second in current)
        has_speech = bool(window_transcript(transcript, clip.start_time, clip.end_time))
        counts.update({group: 1, f"{group}_before_with_frame": old_frame, f"{group}_after_with_frame": new_frame,
                       f"{group}_before_with_evidence": old_frame or has_speech,
                       f"{group}_after_with_evidence": new_frame or has_speech})
        if feedback[identity] and not (new_frame or has_speech):
            uncovered_approvals.append(identity)
    return {"vod_id": artifact.vod.id, "channel": artifact.vod.channel, "seconds": source.duration_seconds,
            "counts": dict(counts), "uncovered_approvals": uncovered_approvals}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    database = (STATE_DIR / "cadim.sqlite3").resolve()
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        feedback = dict(connection.execute(
            "SELECT external_clip_id, json_extract(payload,'$.approved') FROM feedback WHERE active=1",
        ))
    cases = [compare(path, feedback) for path in sorted(TEMP_DIR.glob("*/*/curated_clips.json"))
             if path.with_name("transcript.json").is_file()]
    totals = Counter()
    for case in cases:
        totals.update(case["counts"])
    atomic_write_text(args.output, json.dumps({"totals": totals, "vods": cases}, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(totals, indent=2))


if __name__ == "__main__":
    main()
