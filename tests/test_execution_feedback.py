"""Compatibilidade do Whisper, cache de áudio e eventos da execução atual."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from src import curation
from src.crawler.collection import CollectionQueue, plan_for
from src.intelligence.curator import CuratedClip, GeminiCurator
from src.intelligence.transcriber import Transcript, Transcriber, TranscriptionError, _supported_options
from src.ui.curation import visible_progress
from src.ui.jobs import CURATE_ACTION, PIPELINE_ACTION, RENDER_ACTION
from src.utils.config import ChannelsConfig, load_configuration
from src.utils.progress import fraction, progress_label, progress_line
from src.utils.state_manager import StateManager
from test_curation import ENVIRONMENT, RESPONSE, TOOLS, item_fixture
from test_panel_inventory import channel


class ExecutionFeedbackTest(TestCase):
    def test_whisper_passes_string_and_only_supported_non_null_options(self) -> None:
        model = SimpleNamespace()
        seen = []

        def transcribe(audio, *, word_timestamps=False):
            seen.append((audio, word_timestamps))
            return iter([SimpleNamespace(start=0, end=3, text="Olá", words=None)]), None

        model.transcribe = transcribe
        whisper = Transcriber(eco_mode=True)
        whisper._model = model
        events = []
        for source in (Path("áudio.flac"), "áudio.flac"):
            result = whisper.transcribe(source, 5.0, on_progress=events.append)
            self.assertEqual(result.language, "und")
            self.assertEqual(result.segments[0].words, [])
        self.assertEqual(seen, [("áudio.flac", True), ("áudio.flac", True)])
        self.assertEqual(events, [0.6, 1.0, 0.6, 1.0])
        self.assertEqual(_supported_options(transcribe, word_timestamps=None, vad_filter=True), {})

        def accepts_kwargs(audio, **kwargs):
            return audio, kwargs

        self.assertEqual(_supported_options(accepts_kwargs, beam_size=3, vad_filter=None), {"beam_size": 3})

    def test_pyav_keyword_failure_retries_with_samples_and_remembers_compatibility(self) -> None:
        samples = object()
        model = Mock()
        model.feature_extractor.sampling_rate = 16000
        empty = ([], SimpleNamespace(language="pt"))
        model.transcribe.side_effect = [
            TypeError("open() got an unexpected keyword argument 'metadata_errors'"), empty, empty,
        ]
        whisper = Transcriber(eco_mode=True)
        whisper._model = model
        with patch("src.intelligence.transcriber._decode_pyav", return_value=samples) as decoder:
            self.assertEqual(whisper.transcribe(Path("audio.m4a"), 10).language, "pt")
            whisper.transcribe("audio.m4a", 10, on_progress=None)
        self.assertEqual([call.args[0] for call in model.transcribe.call_args_list], ["audio.m4a", samples, samples])
        decoder.assert_called_with("audio.m4a", 16000)

    def test_reuses_fixed_audio_and_migrates_existing_snapshot_without_downloading(self) -> None:
        plan = plan_for(item_fixture(live=True))
        with TemporaryDirectory(dir="temp") as scratch:
            directory = Path(scratch)
            progress = []
            legacy = directory / "audio-window.m4a"
            legacy.write_bytes(b"valid via fixture")
            with (patch.object(curation, "probe_media", return_value=180),
                  patch.object(curation, "download_media") as download):
                for _ in range(2):
                    path, duration = curation._audio(plan, directory, "window", TOOLS, eco=True,
                                                    on_progress=progress.append)
                    self.assertEqual((path.name, duration), ("audio.m4a", 180))
                    self.assertTrue(path.is_file())
                download.assert_not_called()
                self.assertFalse(legacy.exists())
                self.assertEqual(progress, [1.0, 1.0])
                self.assertEqual((directory / "audio.snapshot").read_text().strip(), "window")

    def test_old_warnings_hidden_by_both_actions_and_current_warning_retained(self) -> None:
        previous = curation.CurationProgress(status="pending", message="Antigo", run_id="old")
        for action in (CURATE_ACTION, RENDER_ACTION):
            self.assertIsNone(visible_progress(previous, action, "new", running=True))
            self.assertIsNone(visible_progress(previous, action, "new", running=False))
        current = curation.CurationProgress(status="pending", message="Atual", run_id="new")
        self.assertEqual(visible_progress(current, CURATE_ACTION, "new", running=False), current)

    def test_queue_stays_open_for_clips_loaded_by_an_older_panel_model(self) -> None:
        from streamlit.testing.v1 import AppTest

        clip = CuratedClip.model_validate(RESPONSE)
        del clip.community_clip
        progress = curation.CurationProgress(step=1, status="running", run_id="current")
        artifact = SimpleNamespace(clips=[clip], downloaded={})
        job = Mock(**{"execution.return_value": (PIPELINE_ACTION, True, None, "current")})
        script = (
            "import streamlit as st\n"
            "from test_curation import item_fixture\n"
            "from src.ui.curation import QUEUE, show_queue\n"
            "st.session_state[QUEUE] = [item_fixture()]\n"
            "show_queue()\n"
        )
        with (patch("src.ui.curation.runner", return_value=job),
              patch("src.ui.curation.read_curated", return_value=artifact),
              patch("src.ui.curation.read_progress", return_value=progress)):
            app = AppTest.from_string(script, default_timeout=15).run()
        self.assertFalse(app.exception)
        self.assertEqual(app.expander[0].label, clip.title)

    def test_whisper_failure_preserves_audio_for_the_next_queue_run(self) -> None:
        item = item_fixture()
        queue = CollectionQueue(items=[item])
        channels = ChannelsConfig(channels=[channel("youtube")])
        config = load_configuration()[0]
        with TemporaryDirectory(dir="temp") as scratch:
            root = Path(scratch)
            folder = root / item.item.streamer_slug / item.item.id
            state = StateManager(root / "state" / "processed_vods.json")

            def download(_plan, directory, name, *_args, **_kwargs):
                self.assertEqual(name, "audio")
                path = directory / "audio.m4a"
                path.write_bytes(b"fixture")
                return path, 180.0

            with (patch.object(curation, "TEMP_DIR", root),
                  patch.object(curation, "vod_directory", return_value=folder),
                  patch.object(curation, "StateManager", return_value=state),
                  patch.object(curation.MediaTools, "resolve", return_value=TOOLS),
                  patch.object(curation, "download_media", side_effect=download) as transfer,
                  patch.object(curation, "probe_media", return_value=180.0),
                  patch.object(curation, "native_transcript", return_value=None),
                  patch.object(curation, "_transcribe", side_effect=[
                      TranscriptionError("Whisper falhou no teste"), Transcript(language="pt", segments=[]),
                  ]) as whisper,
                  patch.object(GeminiCurator, "curate", return_value=[]),
                  patch.object(curation.logger, "exception") as traceback_log):
                self.assertEqual(curation.curate_queue(queue, config, channels, ENVIRONMENT), 1)
                self.assertTrue((folder / "audio.m4a").is_file())
                self.assertEqual(curation.read_progress(item).status, "pending")
                traceback_log.assert_called_once()
                self.assertEqual(curation.curate_queue(queue, config, channels, ENVIRONMENT), 0)
                transfer.assert_called_once()
                self.assertEqual(whisper.call_count, 2)
                self.assertEqual(whisper.call_args.args[0], folder / "audio.m4a")
                self.assertEqual(curation.read_progress(item).status, "done")

    def test_formats_yt_ffmpeg_and_stage_percentage(self) -> None:
        self.assertEqual(progress_line("CADIM_TRANSFER  42.6%", 100), (True, 0.426))
        self.assertEqual(progress_line("CADIM_TRANSFER Unknown", 100), (True, None))
        self.assertEqual(progress_line("out_time_us=650000", 1), (True, 0.65))
        self.assertEqual(progress_line("out_time_us=N/A", 1), (True, None))
        self.assertEqual(progress_line("uma linha de log", 1), (False, None))
        self.assertEqual(progress_label("Baixando áudio", 0.426), "Baixando áudio: 42%")
        self.assertEqual(progress_label("Analisando blocos no Gemini", fraction(2, 4), "2/4"),
                         "Analisando blocos no Gemini: 50% · 2/4")
        self.assertEqual(progress_label("Renderizando 9:16", fraction(2 - 1 + 0.5, 3)), "Renderizando 9:16: 50%")
        self.assertEqual(progress_label("Whisper", 1.0), "Whisper: 100%")
