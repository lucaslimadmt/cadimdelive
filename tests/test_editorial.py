"""Regressões da seleção editorial baseada em evidência."""

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from src import curation
from src.crawler.collection import plan_for, _source
from src.crawler.curation_media import IncompleteMedia
from src.crawler.chat_replay import ReplayIndex
from src.crawler.engagement import Signal
from src.editor.curated_processing import _input
from src.intelligence.curator import EDITORIAL_VERSION
from src.intelligence.editorial import EditorialBlock, EditorialMoment, PartialEditorial, VisualReview, select_clips
from src.intelligence.editorial_finish import refine_copy
from src.intelligence.llm_router import RouterError
from src.intelligence import multimodal
from src.intelligence.editorial_preferences import EditorialPreferences
from src.intelligence.scoring import Feedback, History
from src.intelligence.transcriber import SpeechSegment, SpeechSpan, Transcript
from src.intelligence.triage import exploration_frames, frame_plan, voice_focus
from src.transcriber.speakers import Speakers, Turn
from src.utils.config import ChannelsConfig
from src.utils.cost_policy import QuotaWaiting
from test_curation import TOOLS, item_fixture
from test_panel_inventory import channel


def moment(start: float, **changes) -> EditorialMoment:
    data = dict(start=start, peak=start + 12, reaction_end=start + 21, end=start + 22,
                phase="Just Chatting", kind="humor", evidence="speech", quote="a chave estava no sofá",
                event_summary="O streamer encontra a chave perdida embaixo do sofá.",
                payoff="A chave estava no sofá durante todo o tempo.",
                reason="A resposta resolve o mistério criado no início.",
                score=82, title="A chave perdida estava mais perto do que parecia")
    return EditorialMoment.model_validate(data | changes)


def speech(*times: float) -> Transcript:
    return Transcript(language="pt", segments=[
        SpeechSegment(start=t, end=t + 2, text="A chave estava no sofá", words=[
            SpeechSpan(start=t + i * .35, end=t + (i + 1) * .35, text=word)
            for i, word in enumerate("A chave estava no sofá".split())
        ]) for t in times
    ])


def select(tmp_path: Path, router: Mock, transcript: Transcript, *, sampler=None, downloader=None, record=None):
    return select_clips(router, transcript, [(0, 600)], ReplayIndex(), Speakers(), [],
                        sampler or Mock(**{"capture.return_value": []}), downloader or Mock(),
                        History(), tmp_path, theme="", budget=None, progress=lambda *_: None, record=record)


def test_delivers_exactly_ten_good_moments_without_filling_quota(tmp_path: Path):
    good = [moment(i * 30) for i in range(10)]
    weak = [moment(i * 30 + 300, score=45) for i in range(5)]
    fake_quote = moment(498, quote="ninguém disse isso")
    overlap = moment(1, score=75)
    router = Mock(**{"ask.return_value": EditorialBlock(moments=[*weak, fake_quote, overlap, *good])})
    downloader = Mock()
    decisions = {}
    clips = select(tmp_path, router, speech(*(entry.peak for entry in good), fake_quote.peak), downloader=downloader,
                   record=lambda entry, status, stage, reason: decisions.update({entry.source_id: (status, stage, reason)}))

    assert [clip.start_time for clip in clips] == [entry.start for entry in good]
    assert clips[0].raw_window == (0, 37.5)
    assert clips[-1].reaction_end == good[-1].reaction_end
    assert clips[0].editorial_candidate_id == good[0].id
    assert decisions[weak[0].id][:2] == ("discarded", "discovery")
    assert decisions[overlap.id][:2] == ("discarded", "ranking")
    downloader.download.assert_not_called()
    assert router.ask.call_args.args[0] == "editorial"
    timeline = json.loads(router.ask.call_args.args[1].split("reprodução contínua. ", 1)[1])
    assert timeline["falas"][0][-1] == "A chave estava no sofá"

    router.reset_mock()
    assert len(select(tmp_path, router, speech(*(entry.peak for entry in good), fake_quote.peak))) == 10
    router.ask.assert_not_called()


def test_visual_candidate_uses_short_confirmation_and_rejects_routine(tmp_path: Path):
    picture = tmp_path / "frame-00.jpg"
    picture.write_bytes(b"quadro sintetico")
    video = tmp_path / "visual.mp4"
    video.write_bytes(b"video sintetico")
    true = moment(20, evidence="visual", kind="action", phase="Gameplay")
    routine = moment(70, evidence="visual", kind="action", phase="Gameplay", score=91)
    router = Mock()
    router.ask.side_effect = [
        EditorialBlock(moments=[true, routine]),
        VisualReview.model_validate({"results": [
            {"id": true.id, "confirmed": True, "observed_at": 12,
             "resolution_at": 21, "publish_score": 89,
             "reason": "A jogada inesperada está na prévia.", "event_summary": "O carro capota ao tentar a fuga."},
            {"id": routine.id, "confirmed": False, "reason": "Apenas dirigindo sem reação."},
        ]}),
    ]
    sampler = Mock(**{"capture.return_value": [picture]})
    downloader = Mock(**{"download.return_value": video})
    clips = select(tmp_path, router, speech(), sampler=sampler, downloader=downloader)
    assert len(clips) == 1
    assert clips[0].event_summary == "O carro capota ao tentar a fuga."
    assert clips[0].title == clips[0].event_summary
    assert all(call.args[0][1] - call.args[0][0] <= 24 for call in downloader.download.call_args_list)
    assert router.ask.call_args_list[0].kwargs["images"] == (picture,)
    assert router.ask.call_args_list[1].kwargs["videos"] == (video, video)


def test_visual_grade_rejects_ordinary_action_and_uses_the_confirmed_timestamps(tmp_path: Path):
    video = tmp_path / "visual.mp4"
    video.write_bytes(b"video sintetico")
    strong = moment(20, evidence="visual", kind="action", phase="Gameplay", peak=50, reaction_end=64, end=80)
    weak = moment(100, evidence="visual", kind="action", phase="Gameplay", score=91)
    passive = moment(150, evidence="visual", kind="humor", phase="Gameplay")
    router = Mock()
    def visual(item, score, start, end):
        return {"id": item.id, "confirmed": True, "observed_at": start, "resolution_at": end, "publish_score": score,
                "reason": "A ação aparece com clareza nesta prévia.", "event_summary": "O personagem derruba a lancha na fuga."}

    router.ask.side_effect = [
        EditorialBlock(moments=[strong, weak, passive]),
        VisualReview.model_validate({"results": [visual(strong, 88, 9, 21), visual(weak, 72, 12, 20),
                                                visual(passive, 92, 12, 20)]}),
    ]
    clips = select(tmp_path, router, speech(10), downloader=Mock(**{"download.return_value": video}))
    assert len(clips) == 1
    assert (clips[0].start_time, clips[0].peak_time, clips[0].reaction_end, clips[0].end_time) == (40, 52, 64, 66)
    assert clips[0].viral_score == 88


def test_repetitive_whisper_passage_cannot_support_a_spoken_clip(tmp_path: Path):
    repetition = "De um pouco " * 15
    corrupted = SpeechSegment(start=52, end=58, text=repetition, words=[])
    clean = speech(12).segments[0]
    transcript = Transcript(language="pt", segments=[clean, corrupted])
    router = Mock(**{"ask.return_value": EditorialBlock(moments=[moment(0), moment(40, quote="de um pouco")])})

    clips = select(tmp_path, router, transcript)
    assert [clip.start_time for clip in clips] == [0]
    assert "De um pouco" not in router.ask.call_args.args[1]
    assert transcript.segments[-1].text == repetition


def test_visual_quota_keeps_grounded_speech_selected_from_fallback_without_approving_visual(tmp_path: Path):
    picture = tmp_path / "frame-00.jpg"
    picture.write_bytes(b"quadro sintetico")
    video = tmp_path / "visual.mp4"
    video.write_bytes(b"video sintetico")
    spoken = moment(0)
    action = moment(60, evidence="visual", kind="action", phase="Gameplay")
    router = Mock()
    router.ask.side_effect = [RouterError("Rota de quadros indisponível"), EditorialBlock(moments=[spoken, action]),
                              RouterError("Cota de vídeo esgotada")]
    with pytest.raises(PartialEditorial, match="Cota de vídeo") as result:
        select(tmp_path, router, speech(12), sampler=Mock(**{"capture.return_value": [picture]}),
               downloader=Mock(**{"download.return_value": video}))

    assert [clip.start_time for clip in result.value.clips] == [0]
    assert router.ask.call_args_list[0].kwargs["images"] == (picture,)
    assert "images" not in router.ask.call_args_list[1].kwargs


def test_no_evidence_does_not_complete_analysis(tmp_path: Path):
    router = Mock()
    with pytest.raises(RouterError, match="sem fala e sem quadros"):
        select(tmp_path, router, speech())
    router.ask.assert_not_called()


def test_discovery_preserves_earlier_clips_when_the_next_block_hits_quota(tmp_path: Path):
    router = Mock()
    router.ask.side_effect = [EditorialBlock(moments=[moment(0)]), RouterError("Cota de texto esgotada")]

    with pytest.raises(PartialEditorial, match="Cota de texto") as result:
        select_clips(router, speech(12, 812), [(0, 900)], ReplayIndex(), Speakers(), [],
                     Mock(**{"capture.return_value": []}), Mock(), History(), tmp_path,
                     theme="", budget=None, progress=lambda *_: None)

    assert [clip.start_time for clip in result.value.clips] == [0]


def test_partial_analysis_reports_both_errors_and_preserves_quota_wait(tmp_path: Path, monkeypatch):
    from src.intelligence import editorial

    wait = QuotaWaiting("openrouter", datetime(2026, 11, 28, tzinfo=UTC))
    monkeypatch.setattr(editorial, "_discover", Mock(return_value=([], RouterError("Timeout na descoberta"))))
    monkeypatch.setattr(editorial, "_confirm", Mock(return_value=({}, wait)))
    with pytest.raises(PartialEditorial) as partial:
        select(tmp_path, Mock(), speech())
    assert "Timeout na descoberta" in str(partial.value)
    assert "WAITING_QUOTA" in str(partial.value)
    assert partial.value.__cause__ is wait


def test_discovery_resumes_a_visual_block_without_downloading_its_frames(tmp_path: Path):
    def frames(positions, directory, **_options):
        images = [directory / f"frame-{index:02d}.jpg" for index, _ in enumerate(positions)]
        for image in images:
            image.write_bytes(b"quadro sintetico")
        return images

    router = Mock(**{"ask.return_value": EditorialBlock(moments=[moment(0)])})
    capture = Mock(side_effect=frames)
    sampler = Mock(capture=capture)
    transcript = speech(12)
    first = select(tmp_path, router, transcript, sampler=sampler)
    assert len(first) == 1
    assert len(router.ask.call_args.kwargs["images"]) == 3
    for image in tmp_path.glob("frames/*/*.jpg"):
        image.unlink()

    router.reset_mock()
    capture.reset_mock()
    second = select(tmp_path, router, transcript, sampler=sampler)
    assert first == second
    router.ask.assert_not_called()
    capture.assert_not_called()


def test_discovery_rechecks_frames_if_the_original_block_had_only_partial_images(tmp_path: Path):
    pictures = tuple(tmp_path / f"frame-{index:02d}.jpg" for index in range(3))
    for picture in pictures:
        picture.write_bytes(b"quadro sintetico")
    router = Mock(**{"ask.return_value": EditorialBlock(moments=[])})
    capture = Mock(side_effect=[pictures[:1], pictures])
    sampler = Mock(capture=capture)

    select(tmp_path, router, speech(12), sampler=sampler)
    select(tmp_path, router, speech(12), sampler=sampler)
    assert [call.kwargs["images"] for call in router.ask.call_args_list] == [pictures[:1], pictures]
    assert capture.call_count == 2


def test_visual_review_keeps_good_preview_when_a_sibling_is_unavailable(tmp_path: Path):
    missing = moment(15, evidence="visual", kind="action", phase="Gameplay")
    present = moment(60, evidence="visual", kind="action", phase="Gameplay")
    video = tmp_path / "available.mp4"
    video.write_bytes(b"video sintetico")

    def download(window, _):
        if window[0] < 30:
            raise ValueError("Arquivo indisponível")
        return video

    router = Mock()
    router.ask.side_effect = [EditorialBlock(moments=[missing, present]), VisualReview.model_validate({"results": [
        {"id": present.id, "confirmed": True, "observed_at": 12, "resolution_at": 20,
         "publish_score": 90, "reason": "A virada aparece na prévia.", "event_summary": "O carro capota na descida."},
    ]})]
    with pytest.raises(PartialEditorial, match="prévia da ação") as result:
        select(tmp_path, router, speech(60), downloader=Mock(**{"download.side_effect": download}))
    assert [clip.event_summary for clip in result.value.clips] == ["O carro capota na descida."]
    assert router.ask.call_count == 2


def test_triage_uses_transcript_density_and_keeps_visual_coverage_without_evidence():
    core = (0.0, 720.0)
    rows = [[0, 58, "uma fala longa com começo meio e fim " * 14]]
    assert frame_plan(core, rows, [(400, 30, 0)], [], []) == ([], [])
    assert frame_plan(core, [], [], [], []) == (exploration_frames(core), [])
    positions, focus = frame_plan(core, [[i, i + 1, "uma fala"] for i in range(8)], [(400, 30, 9)], [], [])
    assert [item.source for item in focus] == ["chat"]
    assert 389 in positions and 403 in positions
    sparse, _ = frame_plan(core, rows, [(400, 30, 9)], [], [])
    assert sparse == [108, 360, 397, 612]


def test_triage_picks_public_peak_and_uses_only_identified_streamer_voice():
    turns = [Turn(start=i * 10, end=i * 10 + 3, speaker="STREAMER", level=-30) for i in range(5)]
    turns += [Turn(start=100, end=103, speaker="JOGO_MIDIA", level=-2),
              Turn(start=220, end=223, speaker="STREAMER", level=-13)]
    public = Signal(kind="most_replayed", start=420, end=460, anchor=440, strength=.9)
    positions, focus = frame_plan((0, 720), [], [], [public], voice_focus(Speakers(turns=turns)))
    assert positions == [221.5, 432.0, 446.0]
    assert [item.source for item in focus] == ["most_replayed", "streamer_voice"]


@pytest.mark.parametrize("confirmed", [True, False])
def test_duplicate_visual_preview_depends_on_a_confirmed_equivalent(tmp_path: Path, confirmed: bool):
    video = tmp_path / "visual.mp4"
    video.write_bytes(b"video sintetico")
    best = moment(20, evidence="visual", kind="action", phase="Gameplay", score=90)
    alternative = moment(21, evidence="visual", kind="action", phase="Gameplay", score=81)
    good = {"confirmed": True, "observed_at": 12, "resolution_at": 20, "publish_score": 91,
            "reason": "A virada aparece na prévia.", "event_summary": "O personagem salta da ponte em uma fuga."}
    rejected = {"confirmed": False, "reason": "Prévia sem evidência suficiente da virada."}
    router = Mock()
    router.ask.side_effect = [
        EditorialBlock(moments=[alternative, best]),
        VisualReview.model_validate({"results": [{"id": best.id, **(good if confirmed else rejected)}]}),
        VisualReview.model_validate({"results": [{"id": alternative.id, **good}]}),
    ]
    downloader = Mock(**{"download.return_value": video})
    chosen = select(tmp_path, router, speech(32), downloader=downloader)
    assert [clip.editorial_candidate_id for clip in chosen] == [best.id if confirmed else alternative.id]
    assert downloader.download.call_count == (1 if confirmed else 2)


def test_discovery_reserves_time_for_visual_confirmation(tmp_path: Path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(multimodal, "monotonic", lambda: now[0])
    monkeypatch.setattr(multimodal, "CalibrationStore", Mock(**{"return_value.load.return_value": (None, History())}))

    def pipeline(*_args, budget, progress, **_options):
        assert budget(2000) == 1020
        now[0] += 1030
        with pytest.raises(RouterError, match="reservar tempo"):
            budget(180)
        progress(4, 0, "Confirmando")
        assert budget(180) == 170
        return []

    monkeypatch.setattr(multimodal, "select_clips", pipeline)
    assert multimodal.curate_multimodal(plan_for(item_fixture()), speech(), [(0, 180)], ReplayIndex(), Speakers(), [],
                                      Mock(), TOOLS, tmp_path, window=None, progress=lambda *_: None) == []


def test_empty_download_retries_same_interval_in_lower_resolution(tmp_path: Path, monkeypatch):
    proposal = moment(10)
    router = Mock(**{"ask.return_value": EditorialBlock(moments=[proposal])})
    clips = select(tmp_path, router, speech(proposal.peak))
    plan = plan_for(item_fixture())
    source = _source(plan, ChannelsConfig(channels=[channel("youtube")]))
    artifact = curation.CuratedVod(vod=source, recipe="test", snapshot="test", clips=clips,
                                   editorial_version=EDITORIAL_VERSION)
    media = tmp_path / f"{clips[0].raw_media_stem(EDITORIAL_VERSION)}.mp4"
    download = Mock(side_effect=[IncompleteMedia("Mídia vazia"), (media, 32)])
    monkeypatch.setattr(curation, "download_media", download)
    curation._download_curated_cuts(plan, tmp_path, artifact, TOOLS, eco=False, version=EDITORIAL_VERSION,
                                   window=None, report=lambda *_: None)
    assert [call.kwargs["section"] for call in download.call_args_list] == [clips[0].raw_window] * 2
    assert download.call_args.kwargs["height_limit"] == 360
    assert artifact.downloaded == {clips[0].media_stem: media.name}

def test_cut_boundaries_follow_the_full_phrase_without_extending_to_fill_time(tmp_path: Path):
    item = moment(10.1, end=32.08)
    router = Mock(**{"ask.return_value": EditorialBlock(moments=[item])})
    clips = select(tmp_path, router, speech(10, item.peak, 32))
    assert [(round(clip.start_time, 3), round(clip.end_time, 3)) for clip in clips] == [(10, 33.75)]


def test_writes_copy_using_the_closed_window_and_reuses_cached_text(tmp_path: Path):
    transcript = speech(12, 40)
    router = Mock(**{"ask.return_value": EditorialBlock(moments=[moment(0)])})
    clips = select(tmp_path, router, transcript)
    assert len(clips) == 1
    assert clips[0].end_time < 40

    def write(task, prompt, schema, **_options):
        assert task == "jury"
        data, = json.loads(prompt.split("\n", 1)[1])
        assert data["janela"] == [clips[0].start_time, clips[0].end_time]
        assert data["acontecimento_verificado"] == clips[0].event_summary
        assert [row[0] for row in data["transcrição"]] == [12]
        return schema.model_validate({"results": [{
            "id": data["id"], "hook_text": "Todo mundo procurou a chave longe",
            "title": "Ele procurou a chave no lugar errado",
            "caption": "A chave estava perto dele o tempo todo",
        }]})

    router.ask.reset_mock(side_effect=True)
    router.ask.side_effect = write
    args = (clips, transcript, EditorialPreferences(History()), router, tmp_path)
    options = {"budget": lambda _: 10, "progress": lambda *_: None}
    finished = refine_copy(*args, **options)
    assert finished[0].hook_phrase == "TODO MUNDO PROCUROU A CHAVE LONGE"
    assert finished[0].caption.endswith("#CadimDeLive")
    assert finished[0].raw_window == clips[0].raw_window
    assert refine_copy(*args, **options) == finished
    router.ask.assert_called_once()


def test_writing_rejects_the_first_line_and_keeps_local_text(tmp_path: Path):
    transcript = speech(12)
    source = Mock(**{"ask.return_value": EditorialBlock(moments=[moment(0)])})
    clips = select(tmp_path, source, transcript)
    router = Mock()

    def write(_task, _prompt, schema, **_options):
        return schema.model_validate({"results": [{
            "id": clips[0].media_stem, "hook_text": "A chave estava no sofá",
            "title": "Descobriu a chave no sofá", "caption": "Ele achou a chave no sofá",
        }]})

    router.ask.side_effect = write
    assert refine_copy(clips, transcript, EditorialPreferences(History()), router, tmp_path, budget=lambda _: 10,
                       progress=lambda *_: None) == clips


def test_learns_content_preference_without_turning_a_dry_cut_into_a_bad_story():
    title = "A chave perdida estava embaixo do sofá"
    history = History(choices=[
        Feedback(clip_id="accepted", title=title, phase="Just Chatting", approved=True),
        Feedback(clip_id="dry", title=title, phase="Just Chatting", approved=False, tags=["corte seco"]),
    ])
    preferences = EditorialPreferences(history)
    assert [item.clip_id for _, item in preferences.neighbors(title, "Just Chatting")] == ["accepted"]
    assert 0 < preferences.adjustment(title, "Just Chatting") < 3
    assert preferences.adjustment("Um pneu furou enquanto o piloto fugia", "Gameplay") == 0


def test_successful_download_is_saved_when_another_clip_fails(tmp_path: Path, monkeypatch):
    first, second = moment(10), moment(60)
    router = Mock(**{"ask.return_value": EditorialBlock(moments=[first, second])})
    clips = select(tmp_path, router, speech(first.peak, second.peak))
    plan = plan_for(item_fixture())
    vod = _source(plan, ChannelsConfig(channels=[channel("youtube")]))
    artifact = curation.CuratedVod(vod=vod, recipe="test", snapshot="test", clips=clips,
                                   editorial_version=EDITORIAL_VERSION)

    def download(_, folder, stem, tools, **kwargs):
        if stem.startswith(clips[0].media_stem):
            raise OSError("Falha simulada de mídia.")
        folder.mkdir(parents=True, exist_ok=True)
        media = folder / f"{stem}.mp4"
        media.write_bytes(b"midia simulada")
        return media, 1

    monkeypatch.setattr(curation, "download_media", download)
    with pytest.raises(OSError, match="Falha simulada"):
        curation._download_curated_cuts(plan, tmp_path, artifact, TOOLS, eco=False, version=EDITORIAL_VERSION,
                                       window=None, report=lambda *_: None)

    manifest = tmp_path / "curated_clips.json"
    saved = curation.CuratedVod.model_validate_json(manifest.read_bytes())
    assert list(saved.downloaded) == [clips[1].media_stem]
    assert _input(manifest, saved, clips[1]).name == f"{clips[1].raw_media_stem(EDITORIAL_VERSION)}.mp4"
