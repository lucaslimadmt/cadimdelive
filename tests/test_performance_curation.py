"""Timestamps, rota sem áudio, resiliência e orçamento de execução."""

import json
import subprocess
from datetime import datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from src import curation
from src.crawler.collection import CollectionQueue, QueueItem, plan_for
from src.crawler.youtube_captions import parse_json3
from src.editor.encoders import select_encoder
from src.intelligence.acoustics import TEMPO, make_map, prepare_audio, remap
from src.intelligence.curator import MODEL, CurationError, GeminiClips, GeminiCurator
from src.intelligence.transcriber import SpeechSegment, SpeechSpan, Transcript, whisper_threads
from src.utils.config import ChannelsConfig, ClipConfig, ExecutionWindow, load_configuration
from src.utils.curation_window import SAO_PAULO, CurationWindow, WindowElapsed
from src.utils.state_manager import StateManager
from test_curated_render import _tools
from test_curation import ENVIRONMENT, RESPONSE, TOOLS, item_fixture
from test_panel_inventory import channel, vod


class PerformanceCurationTest(TestCase):
    def test_reverse_map_handles_silence_jump_and_tempo_and_offsets_words(self) -> None:
        mapping = make_map(16000 * 12, [(2, 8)], offset=100)
        seam = mapping.spans[0].compact_end / 16000
        self.assertAlmostEqual(mapping.original(1), 100 + TEMPO)
        self.assertAlmostEqual(mapping.original(seam, end=True), 102.35)
        self.assertAlmostEqual(mapping.original(seam), 107.65)
        self.assertAlmostEqual(mapping.original(mapping.duration, end=True), 112)
        relative = Transcript(language="pt", segments=[SpeechSegment(
            start=seam, end=seam + 0.5, text="fala",
            words=[SpeechSpan(start=seam, end=seam + 0.5, text="fala")],
        )])
        result = remap(relative, mapping)
        self.assertAlmostEqual(result.words[0].start, 107.65)
        self.assertAlmostEqual(result.words[0].end, 108.35)

    def test_ffmpeg_compacts_real_dead_silence_and_preserves_sample_length(self) -> None:
        try:
            tools = _tools()
        except ValueError as error:
            self.skipTest(str(error))
        with TemporaryDirectory(dir="temp") as scratch:
            folder = Path(scratch).resolve()
            source, destination = folder / "original.wav", folder / "compact.wav"
            subprocess.run([
                str(tools.ffmpeg), "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "sine=f=500:r=16000:d=2",
                "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=3",
                "-f", "lavfi", "-i", "sine=f=900:r=16000:d=2",
                "-filter_complex", "[2:a]volume=5[loud];[0:a][1:a][loud]concat=n=3:v=0:a=1",
                "-c:a", "pcm_s16le", str(source),
            ], check=True, timeout=20)
            mapping, peaks = prepare_audio(source, destination, tools, 50)
            self.assertTrue(destination.is_file())
            self.assertEqual(len(mapping.spans), 2)
            self.assertAlmostEqual(mapping.duration, 4.7 / TEMPO, delta=0.04)
            self.assertAlmostEqual(mapping.original(mapping.duration, end=True), 57, delta=0.01)
            self.assertTrue(any(55 <= peak.start < peak.end <= 57 for peak in peaks), peaks)

    def test_native_json3_uses_cue_and_word_ms_and_skips_audio_download(self) -> None:
        raw = {"events": [
            {"tStartMs": 10000, "dDurationMs": 1400, "segs": [{"utf8": "Olá"}, {"utf8": " mundo", "tOffsetMs": 500}]},
            {"tStartMs": 12000, "dDurationMs": 1500, "segs": [{"utf8": "Uma frase inteira."}]},
            {"tStartMs": 25000, "dDurationMs": 2000, "segs": [{"utf8": "Fora do capítulo."}]},
        ]}
        transcript = parse_json3(json.dumps(raw), [(9, 20)])
        self.assertEqual([(word.start, word.end, word.text) for word in transcript.words],
                         [(10, 10.5, "Olá"), (10.5, 11.4, "mundo"), (12, 13.5, "Uma frase inteira.")])
        with TemporaryDirectory(dir="temp") as scratch:
            item = item_fixture()
            with (patch.object(curation, "native_transcript", return_value=transcript),
                  patch.object(curation, "_audio") as audio):
                prepared = curation._prepare(plan_for(item), Path(scratch), "sig", TOOLS,
                                              load_configuration()[0], [(0, 180)], lambda _: None)
            audio.assert_not_called()
        self.assertEqual(prepared.transcript.origin, "youtube")

    def test_gemini_503_backs_off_and_uses_reserve_model(self) -> None:
        class Unavailable(Exception):
            status_code = 503

        service = GeminiCurator(ENVIRONMENT)
        with (patch.object(service, "_generate", side_effect=[
            Unavailable(), Unavailable(), GeminiClips(clips=[]),
        ]) as generate, patch("src.intelligence.curator.sleep") as wait,
              patch("src.intelligence.curator.discover_gemini_models", return_value=("gemini-3.8-flash",))):
            self.assertEqual(service._request("fixture").clips, [])
        self.assertEqual([call.args[0] for call in generate.call_args_list], [MODEL, MODEL, "gemini-3.8-flash"])
        self.assertEqual([call.args[0] for call in wait.call_args_list], [15, 30])

    def test_gemini_retries_invalid_json_and_bounds_persistent_validation_errors(self) -> None:
        for payloads, succeeded in ((['{"clips":', '{"clips":[]}'], True), (['{"clips":'] * 4, False)):
            with self.subTest(succeeded=succeeded):
                service = GeminiCurator(ENVIRONMENT)
                responses = iter(payloads)

                def generate(*_args):
                    return GeminiClips.model_validate_json(next(responses))

                with (patch.object(service, "_generate", side_effect=generate) as call,
                      patch("src.intelligence.curator.sleep") as wait,
                      patch("src.intelligence.curator.discover_gemini_models", return_value=())):
                    if succeeded:
                        self.assertEqual(service._request("fixture").clips, [])
                    else:
                        with self.assertRaisesRegex(CurationError, "JSON inválido após todas as tentativas"):
                            service._request("fixture")
                self.assertEqual(call.call_count, len(payloads))
                self.assertEqual(wait.call_count, len(payloads) - 1)

    def test_thread_budget_and_sao_paulo_cutoff(self) -> None:
        self.assertEqual(whisper_threads(12, True), 8)
        self.assertEqual(whisper_threads(4, True), 3)
        self.assertEqual(whisper_threads(None, True), 1)
        self.assertEqual(whisper_threads(12, False), 12)
        settings = ExecutionWindow(start_hour=time(5), end_hour=time(6, 5))
        now = datetime(2026, 11, 20, 5, 2, tzinfo=SAO_PAULO)
        window = CurationWindow.scheduled(settings, now)
        self.assertEqual((window.cutoff.hour, window.cutoff.minute), (6, 0))
        self.assertEqual(window.end - window.cutoff, timedelta(minutes=5))
        with self.assertRaises(WindowElapsed):
            CurationWindow.scheduled(settings, now.replace(hour=4))

    def test_cutoff_reuses_completed_block_without_requesting_another(self) -> None:
        source = channel("youtube")
        entry = vod(source, "fixture", "https://www.youtube.com/watch?v=fixture").model_copy(
            update={"duration_seconds": 340},
        )
        transcript = Transcript(language="pt", segments=[
            SpeechSegment(start=second, end=second + 1, text="Frase.",
                          words=[SpeechSpan(start=second, end=second + 1, text="Frase.")])
            for second in (10, 79, 210, 279)
        ])
        rules = ClipConfig(min_duration_seconds=61, max_duration_seconds=90)
        response = GeminiClips.model_validate({"clips": [RESPONSE, dict(RESPONSE, viral_score=74)]})
        with (TemporaryDirectory(dir="temp") as scratch,
              patch("src.intelligence.curator.BLOCK_SECONDS", 100),
              patch.object(GeminiCurator, "_request", return_value=response) as request):
            cache = Path(scratch)
            service = GeminiCurator(ENVIRONMENT, CurationWindow(
                datetime.now(SAO_PAULO), datetime.now(SAO_PAULO) + timedelta(minutes=5),
            ))
            windows = [(0, 100), (200, 300)]
            with patch.object(CurationWindow, "budget", side_effect=[1, WindowElapsed("cutoff")]):
                first = service.curate(entry, source, rules, transcript, cache, windows=windows)
            self.assertFalse(service.complete)
            self.assertEqual(len(first), 1)
            self.assertGreaterEqual(first[0].viral_score, 75)
            self.assertEqual(len(list(cache.glob("*.json"))), 1)
            with patch.object(CurationWindow, "budget", side_effect=WindowElapsed("cutoff")):
                second = service.curate(entry, source, rules, transcript, cache, windows=windows)
            self.assertEqual(first, second)
            request.assert_called_once()

    def test_quick_sync_probe_uses_nv12(self) -> None:
        with patch("src.editor.encoders.run_bounded", side_effect=[b" V..... h264_qsv encoder\n", b""]) as probe:
            self.assertEqual(select_encoder(Path("quick-sync-fixture")), "h264_qsv")
        self.assertIn("nv12", probe.call_args.args[0])

    def test_next_vod_preparation_overlaps_the_current_transcription(self) -> None:
        first = item_fixture()
        next_item = first.item.model_copy(update={"id": "next", "page_url": "https://www.youtube.com/watch?v=next"})
        queue = CollectionQueue(items=[first, QueueItem(item=next_item)])
        began = Event()
        empty = Transcript(language="pt", segments=[])

        def prepare(plan, directory, signature, *_args, prefetch=False, **_kwargs):
            if prefetch:
                self.assertEqual(plan.snapshot.item.id, "next")
                began.set()
                return curation.Prepared(curation.TranscriptArtifact(
                    language="pt", segments=[], snapshot=signature, duration_seconds=180, origin="youtube",
                ), [])
            return curation.Prepared(None, [(directory / "audio.m4a", 0, 180)])

        def transcribe(*_args, **_kwargs):
            self.assertTrue(began.wait(3), "A preparação do segundo VOD deveria começar durante o Whisper.")
            return empty

        with TemporaryDirectory(dir="temp") as scratch:
            root = Path(scratch).resolve()
            state = StateManager(root / "state" / "processed_vods.json")
            with (patch.object(curation, "TEMP_DIR", root),
                  patch.object(curation, "vod_directory", side_effect=lambda value: root / value.streamer_slug / value.id),
                  patch.object(curation.MediaTools, "resolve", return_value=TOOLS),
                  patch.object(curation, "StateManager", return_value=state),
                  patch.object(curation, "_prepare", side_effect=prepare),
                  patch.object(curation, "_window_transcript", side_effect=transcribe) as whisper):
                self.assertEqual(curation.curate_queue(
                    queue, load_configuration()[0], ChannelsConfig(channels=[channel("youtube")]), ENVIRONMENT,
                ), 0)
                whisper.assert_called_once()
            self.assertEqual(len(state.recent_history()), 2)
