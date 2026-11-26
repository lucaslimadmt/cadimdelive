"""Regressões da seleção editorial baseada em evidência."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from src import curation
from src.crawler.collection import plan_for, _source
from src.crawler.curation_media import IncompleteMedia
from src.crawler.chat_replay import ReplayIndex
from src.editor.curated_processing import _input
from src.intelligence.curator import EDITORIAL_VERSION
from src.intelligence.editorial import EditorialBlock, EditorialMoment, PartialEditorial, VisualReview, select_clips
from src.intelligence.llm_router import RouterError
from src.intelligence.scoring import History
from src.intelligence.transcriber import SpeechSegment, SpeechSpan, Transcript
from src.transcriber.speakers import Speakers
from src.utils.config import ChannelsConfig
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


def select(tmp_path: Path, router: Mock, transcript: Transcript, *, sampler=None, downloader=None):
    return select_clips(router, transcript, [(0, 600)], ReplayIndex(), Speakers(), [],
                        sampler or Mock(**{"capture.return_value": []}), downloader or Mock(),
                        History(), tmp_path, theme="", budget=None, progress=lambda *_: None)


def test_delivers_exactly_ten_good_moments_without_filling_quota(tmp_path: Path):
    good = [moment(i * 30) for i in range(10)]
    weak = [moment(i * 30 + 300, score=45) for i in range(5)]
    fake_quote = moment(498, quote="ninguém disse isso")
    overlap = moment(1, score=75)
    router = Mock(**{"ask.return_value": EditorialBlock(moments=[*weak, fake_quote, overlap, *good])})
    downloader = Mock()
    clips = select(tmp_path, router, speech(*(entry.peak for entry in good), fake_quote.peak), downloader=downloader)

    assert [clip.start_time for clip in clips] == [entry.start for entry in good]
    assert clips[0].raw_window == (0, 27)
    assert clips[-1].reaction_end == good[-1].reaction_end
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

def test_cut_boundaries_follow_words_without_extending_to_fill_time(tmp_path: Path):
    item = moment(10.1, end=32.08)
    router = Mock(**{"ask.return_value": EditorialBlock(moments=[item])})
    clips = select(tmp_path, router, speech(10, item.peak, 32))
    assert [(round(clip.start_time, 3), round(clip.end_time, 3)) for clip in clips] == [(10, 32.35)]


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
