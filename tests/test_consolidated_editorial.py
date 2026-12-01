from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import pytest
from pydantic import ValidationError

from src.editor.curated_processing import CuratedExport, CuratedSource, relative_adjustment
from src.editor.facecam_profile import median_webcam
from src.editor.layout import VisualLayout
from src.editor.subtitles import write_brand_overlay
from src.intelligence.chief_editor import EditDecision
from src.intelligence.curator import extended_ending
from src.intelligence.final_jury import Hook, _select, clip_limit
from src.intelligence.phase_mapper import Candidate
from src.intelligence.scoring import CalibrationStore, Features, Feedback, Weights
from src.intelligence.transcriber import SpeechSegment, Transcript
from src.uploader import scheduler
from src.uploader.publication import description_for
from src.uploader.schedule import PUBLICATION_TIMEZONE
from src.utils.config import load_configuration
from test_panel_inventory import channel, vod


def _pick(index, phase):
    start = index * 60
    return Candidate(id=str(index), start=start, end=start + 35, peak=start + 15, payoff_end=start + 22,
                     phase=phase, title="Um corte com desfecho", summary="O streamer reage à decisão.", narrative=.8)


def test_long_vod_ranks_forty_five_with_diversity_and_score_floor():
    candidates = [_pick(i, ("IRL", "React", "Just Chatting", "Gameplay")[i % 4]) for i in range(60)]
    scores = {item.id: 48 if i % 4 == 0 else 90 for i, item in enumerate(candidates)}
    scores["0"] = 47.9
    selected = _select(candidates, scores, clip_limit(15 * 3600))
    assert len(selected) == 45
    assert {item.phase for item in selected} == {"IRL", "React", "Just Chatting", "Gameplay"}
    assert "0" not in {item.id for item in selected}
    assert all(scores[a.id] >= scores[b.id] for a, b in zip(selected, selected[1:]))
    assert len(_select(candidates, scores, clip_limit(3 * 3600))) == 20


def test_continuation_ends_at_safe_pause_and_blocks_keyword_hooks():
    transcript = Transcript(language="pt", segments=[
        SpeechSegment(start=29, end=39, words=[], text="A história continuou mesmo depois da virada"),
        SpeechSegment(start=40, end=48, words=[], text="A Tainá resolveu contar o que aconteceu"),
        SpeechSegment(start=50, end=53, words=[], text="Agora outro assunto"),
    ])
    assert extended_ending(transcript, 0, 30, 85, chat_continues=False, streamer_continues=True,
                           pauses=[46, 48]) == 48
    assert extended_ending(transcript, 0, 30, 85, chat_continues=False, streamer_continues=False,
                           pauses=[48]) == 30
    assert Hook(id="1", title="A Tainá não esperava pela virada",
                hook_text="Ninguém esperava que a Tainá fizesse isso",
                caption="A Tainá abriu o jogo #React").hook_text == "NINGUÉM ESPERAVA QUE A TAINÁ FIZESSE ISSO"
    for title in ("Conclusão Vitoriosa", "Analisando a própria jogada", "Bombo vibra risada todos", "Grana rápida ação total"):
        with pytest.raises(ValidationError):
            Hook(id="1", title=title, hook_text="Ninguém esperava que a Tainá fizesse isso", caption="Veja a cena #React")


def test_webcam_median_brand_and_relative_adjustment():
    layouts = [VisualLayout(layout_mode="split_webcam", webcam_box=coords) for coords in (
        (90, 690, 390, 989), (100, 700, 400, 990), (200, 300, 500, 600),
    )]
    box = median_webcam(layouts + [VisualLayout(layout_mode="full_cam_irl")])
    assert box is not None
    assert (box.x, box.y, box.width, box.height) == pytest.approx((.694485, .1045, .299 * .97, .3 * .97))
    clip = _ready(1, 90)
    start = clip.metadata.source.start_seconds
    adjusted = relative_adjustment(clip.metadata.source, -5, 45)
    assert (adjusted.start_time, adjusted.end_time) == (start - 5, start + 40)
    with pytest.raises(ValueError):
        relative_adjustment(clip.metadata.source, -11, 20)
    with TemporaryDirectory(dir="temp") as root:
        ass = Path(root) / "overlay.ass"
        decision = EditDecision(approved=True, start_offset=1, end_offset=64,
                                title="História completa", description="Descrição do post",
                                hook_text="A história mudou de rumo", hashtags=["#React"])
        brand = load_configuration()[0].brand
        assert write_brand_overlay(ass, decision, brand) > 0
        result = ass.read_text(encoding="utf-8-sig")
        assert "0:00:00.00,0:01:03.00" in result
        assert decision.hook_text in result and brand.handle in result
        assert "Style: Caption" not in result and decision.description not in result


def _ready(identifier, score):
    source_channel = channel("kick")
    source = CuratedSource(vod=vod(source_channel, "fixture", "https://kick.com/sample/videos/fixture"),
                          start_seconds=100, end_seconds=131, raw_start_seconds=90, raw_end_seconds=155,
                          media_file="raw.mp4")
    metadata = CuratedExport(
        clip_id=str(identifier), source=source, requires_manual_approval=True, title=f"A virada do Coringa {identifier}",
        hook_phrase="NINGUÉM ESPERAVA QUE ISSO FOSSE ACONTECER", caption="A Tainá abriu o jogo #React",
        duration_seconds=31, viral_score=score, channel_url="https://kick.com/sample", media_path="fixture.mp4",
        render_id=uuid4(), rendered_at=datetime.now(PUBLICATION_TIMEZONE), facecam=None, fingerprint="fixture",
        media=dict(duration=31, width=1080, height=1920, fps=30, video_codec="h264", audio_codec="aac",
                   pixel_format="yuv420p"),
        file_size=1, file_modified_ns=1,
    )
    return scheduler.ReadyClip(Path("fixture.mp4"), metadata)


def test_double_queue_priority_and_daily_reserve_by_score():
    config = load_configuration()[0]
    config.publishing.platforms = ["youtube"]
    config.publishing.youtube_publisher = "studio"
    low, high, priority = _ready(1, 50), _ready(2, 95), _ready(3, 60)
    fixed = datetime(2026, 11, 21, 8, tzinfo=PUBLICATION_TIMEZONE)
    sent = []

    def upload(clip, _, slot, begin):
        assert slot.date() == fixed.date()
        begin()
        sent.append(clip.metadata.clip_id)
        return None

    with TemporaryDirectory(dir="temp") as root:
        base = Path(root)
        store = scheduler.UploadStore(base / "uploads.json")
        with (patch.object(scheduler, "UPLOAD_LOCK", base / "scheduler.lock"),
              patch.object(scheduler, "UploadStore", return_value=store),
              patch.object(scheduler, "ready_clips", side_effect=lambda **_: iter((low, high, priority))),
              patch.object(scheduler, "datetime", wraps=datetime) as now,
              patch("src.uploader.browser_uploader.BrowserUploader") as browser):
            now.now.return_value = fixed
            browser.return_value.__enter__.return_value.upload.side_effect = upload
            store.review_clip(low, ["youtube"], "approved", queue="estoque_reserva")
            store.review_clip(high, ["youtube"], "approved", queue="estoque_reserva")
            store.review_clip(priority, ["youtube"], "approved")
            assert scheduler.run_stage_four(config, priority_only=True, clip_id="3").scheduled == 1
            assert sent == ["3"]
            assert scheduler.run_stage_four(config).scheduled == 2
            assert sent == ["3", "2", "1"]
            assert store.records()[high.record("youtube", "review").key].queue == "estoque_reserva"
    assert "https://kick.com/sample/videos/fixture" not in description_for(high)
    assert "Canal: https://kick.com/sample" in description_for(high)


def test_restore_rejection_removes_note_and_weight_penalty():
    clip = _ready(1, 50)
    with TemporaryDirectory(dir="temp") as root:
        base = Path(root)
        store = scheduler.UploadStore(base / "uploads.json")
        calibration = CalibrationStore(base / "calibration", database=store.database)
        rejected = Feedback(clip_id="1", title=clip.metadata.title, approved=False,
                            observation="A ação ficou fora do enquadramento.",
                            features=Features(narrative_score=.9, community_signal=.1))
        accepted = Feedback(clip_id="2", title="A virada inesperada", approved=True,
                            observation="A reação da Tainá fecha a história.")
        with (patch.object(scheduler, "UPLOAD_LOCK", base / "scheduler.lock"),
              patch.object(scheduler, "CalibrationStore", return_value=calibration)):
            calibration.record(accepted)
            store.review_clip(clip, ["youtube"], "discarded", feedback=rejected)
            weights, history = calibration.load()
            assert weights != Weights()
            assert history.editorial_notes()["aceitos"][0]["observação"] == accepted.observation
            assert history.editorial_notes()["rejeitados"][0]["observação"] == rejected.observation
            store.restore_clip(clip, calibration=calibration)
            assert store.records()[clip.record("youtube", "review").key].status == "review"
            weights, history = calibration.load()
            assert weights == Weights() and history.choices == [accepted]


def test_approval_quick_adjustments_update_relative_seconds_in_the_panel():
    from streamlit.testing.v1 import AppTest
    from src.ui import painel

    metadata = _ready(1, 80).metadata
    with TemporaryDirectory(dir="temp") as workspace:
        root = Path(workspace).resolve()
        vod = metadata.source.vod
        raw = root / vod.streamer_slug / vod.id / "clips_raw" / metadata.source.media_file
        raw.parent.mkdir(parents=True)
        raw.touch()
        instructions = (
            "from src.ui.painel import _clip_revision\n"
            "from src.editor.curated_processing import CuratedExport\n"
            f"_clip_revision(CuratedExport.model_validate_json({metadata.model_dump_json()!r}), disabled=False)\n"
        )
        with patch("src.editor.curated_processing.TEMP_DIR", root):
            app = AppTest.from_string(instructions).run()
            assert not app.exception
            assert [(widget.label, widget.value) for widget in app.number_input] == [
                ("Início do corte (s)", 0.0), ("Duração final (s)", 31.0),
            ]
            next(button for button in app.button if button.label == "-5s início").click().run()
            assert [widget.value for widget in app.number_input] == [-5.0, 36.0]
            next(button for button in app.button if button.label == "+15s fim").click().run()
            assert [widget.value for widget in app.number_input] == [-5.0, 51.0]
            assert not app.exception
