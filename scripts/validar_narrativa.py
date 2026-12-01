"""Mede bordas e desempate em decisões já registradas no Cadim."""

import argparse
import json
import sqlite3
from collections import Counter
from pathlib import Path

from src.curation import CuratedVod, TranscriptArtifact
from src.editor.curated_processing import _clip_id
from src.intelligence.editorial import _editorial_transcript
from src.intelligence.editorial_finish import SpeechPauses
from src.intelligence.editorial_preferences import EditorialPreferences
from src.intelligence.scoring import Feedback, History
from src.utils.atomic_files import atomic_write_text
from src.utils.paths import STATE_DIR, TEMP_DIR


def measure_ranking(choices: list[Feedback]) -> dict:
    predictions = []
    for index, item in enumerate(choices[20:], 20):
        if item.features is None:
            continue
        ranker = EditorialPreferences(History(choices=choices[:index]))
        score = item.features.narrative_score * 100
        predictions.append((item.approved, score, score + ranker.adjustment(item.title, item.phase)))
    pairs = [(positive, negative) for positive in predictions if positive[0] for negative in predictions if not negative[0]]

    def ordering(column: int) -> float | None:
        if not pairs:
            return None
        return sum((positive[column] > negative[column]) + .5 * (positive[column] == negative[column])
                   for positive, negative in pairs) / len(pairs)

    return {"initial_history": min(20, len(choices)), "evaluated": len(predictions), "pairs": len(pairs),
            "adjusted": sum(before != after for _, before, after in predictions),
            "before": ordering(1), "after": ordering(2)}


def measure_boundaries(choices: dict[str, bool]) -> dict:
    counts = Counter()
    for path in sorted(TEMP_DIR.glob("*/*/curated_clips.json")):
        text_file = path.with_name("transcript.json")
        if not text_file.is_file():
            continue
        data = CuratedVod.model_validate_json(path.read_bytes())
        timeline = _editorial_transcript(TranscriptArtifact.model_validate_json(text_file.read_bytes()))
        pauses = SpeechPauses(timeline)
        for clip in data.clips:
            is_approved = choices.get(_clip_id(data.vod, clip.media_stem))
            if is_approved is None or clip.community_clip:
                continue
            group = "approved" if is_approved else "rejected"
            opening = clip.start_time, clip.end_time
            adjusted = pauses.close(opening, clip.raw_window, (clip.peak_time, clip.reaction_end))
            counts.update({
                group: 1, f"{group}_changed": adjusted != opening,
                f"{group}_mid_sentence_before": sum(pauses._inside(point) is not None for point in opening),
                f"{group}_mid_sentence_after": sum(pauses._inside(point) is not None for point in adjusted),
            })
            if not (clip.raw_window[0] <= adjusted[0] <= clip.peak_time <= clip.reaction_end <= adjusted[1]
                    <= clip.raw_window[1]):
                raise ValueError("A borda calculada excedeu o bruto ou deixou parte do acontecimento de fora.")
    return dict(counts)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    database = (STATE_DIR / "cadim.sqlite3").resolve()
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        choices = [Feedback.model_validate_json(payload) for payload, in connection.execute(
            "SELECT payload FROM feedback WHERE active=1 ORDER BY sequence",
        )]
    report = {"feedback": len(choices), "ranking": measure_ranking(choices),
              "boundaries": measure_boundaries({item.clip_id: item.approved for item in choices})}
    content = json.dumps(report, indent=2) + "\n"
    atomic_write_text(args.output, content)
    print(content)


if __name__ == "__main__":
    main()
