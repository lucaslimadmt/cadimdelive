from datetime import UTC, datetime, timedelta

from src.curation import CuratedVod, TranscriptArtifact
from src.editor.curated_renderer import _font_file
from src.editor.revision_sources import keep_revision_source, retained_manifest, sweep_revision_sources
from src.editor.subtitles import write_transcript_overlay
from src.intelligence.curator import CuratedClip
from src.utils.config import AppConfig, read_yaml
from src.utils.paths import ROOT
from test_consolidated_editorial import _ready
from test_curation import RESPONSE


def test_ass_uses_real_relative_word_times_and_escapes_special_characters(tmp_path):
    config = read_yaml(ROOT / "config.yaml", AppConfig)
    transcript = TranscriptArtifact(
        snapshot="example", duration_seconds=12, language="pt", origin="youtube",
        segments=[
            {"start": 7.5, "end": 9.8, "text": "Citação do corte", "words": [
                {"start": 7.6, "end": 8.12, "text": "Olha"},
                {"start": 8.12, "end": 8.45, "text": r"O {jogo}\N"},
                {"start": 8.45, "end": 8.80, "text": "virou"},
            ]},
            {"start": 9.4, "end": 9.9, "text": "Uma frase com horário nativo", "words": []},
        ],
    )
    result = tmp_path / "captions.ass"
    assert write_transcript_overlay(result, transcript, 8.0, 9.7, config.brand, _font_file()) == 4
    events = [line for line in result.read_text(encoding="utf-8-sig").splitlines() if line.startswith("Dialogue:")]
    assert "0:00:00.00,0:00:00.12" in events[0]
    assert "0:00:00.12,0:00:00.45" in events[1]
    assert "0:00:01.40,0:00:01.70" in events[3]
    accent = config.brand.highlight_color[5:7] + config.brand.highlight_color[3:5] + config.brand.highlight_color[1:3]
    assert rf"{{\c&H{accent}&}}" in events[1] and "｛jogo｝＼N" in events[1]
    assert r"{\c" not in events[3]


def test_revision_retention_waits_for_all_destinations_and_does_not_delete_a_final_mp4(tmp_path, monkeypatch):
    monkeypatch.setattr("src.editor.revision_sources.REVISION_DIR", tmp_path / "retention")
    config = read_yaml(ROOT / "config.yaml", AppConfig)
    config.editing.review_retention_days = 7
    ready = _ready(3, 80)
    clip = CuratedClip.model_validate(RESPONSE)
    vod = ready.metadata.source.vod
    raw = tmp_path / f"{clip.media_stem}.mp4"
    raw.write_bytes(b"video")
    output = tmp_path / "exported.mp4"
    output.write_bytes(b"finished video")
    artifact = CuratedVod(vod=vod, recipe="test", snapshot="test", clips=[clip], downloaded={clip.media_stem: raw.name})
    saved = keep_revision_source(artifact, clip, raw, clip_id=ready.metadata.clip_id, transcript=None,
                                 facecam=None, subtitles=False, destinations=["youtube", "tiktok"])
    instant = datetime.now(UTC)
    published = ready.record("youtube", "published", instant).model_copy(update={"updated_at": instant})
    scheduled = ready.record("tiktok", "scheduled", instant)
    sources = {record.key: record for record in (published, scheduled)}
    assert sweep_revision_sources(config, {published.key: published}, now=instant + timedelta(days=10)) == 0
    assert sweep_revision_sources(config, sources, now=instant + timedelta(days=10)) == 0
    assert saved.is_file()
    discarded = ready.record("tiktok", "discarded").model_copy(update={"updated_at": instant})
    finished = {record.key: record for record in (published, discarded)}
    assert sweep_revision_sources(config, finished, now=instant + timedelta(days=6)) == 0
    assert sweep_revision_sources(config, finished, now=instant + timedelta(days=8)) == 1
    assert not saved.exists()
    assert not retained_manifest(vod.streamer_slug, vod.id, clip.media_stem).exists()
    assert output.read_bytes() == b"finished video"
    assert raw.read_bytes() == b"video"
