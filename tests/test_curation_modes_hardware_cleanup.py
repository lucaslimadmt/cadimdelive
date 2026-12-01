"""Regressões de capítulos, aceleração e retenção local."""

import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from filelock import FileLock, Timeout

from src import curation
from src.crawler.chapters import category_windows, content_metadata
from src.crawler.collection import plan_for
from src.editor.encoders import encoder_args, select_encoder
from src.intelligence.curator import GeminiClips, GeminiCurator
from src.intelligence.transcriber import SpeechSegment, SpeechSpan, Transcript, Transcriber, _cpp_transcript, whisper_engine
from src.intelligence.whisper_cpp import vulkan_transcribe
from src.utils.config import ClipConfig, RuntimeConfig
from src.utils.temp_cleanup import clean_rendered_vod, clean_temp, temp_size
from test_curation import ENVIRONMENT, RESPONSE, TOOLS, item_fixture
from test_panel_inventory import channel, vod


class CurationModesTest(TestCase):
    def test_extracts_and_clips_chapters_and_uses_primary_category_without_chapters(self) -> None:
        category, chapters = content_metadata({
            "categories": ["Conversa"],
            "chapters": [{"start_time": 0, "title": "Bate papo"},
                         {"start_time": 50, "title": "Sessão de GTA V", "category": "GTA"},
                         {"start_time": 140, "title": "GTA RP", "end_time": 160},
                         {"start_time": 165, "title": "GTA final", "end_time": 900}],
        }, 180)
        self.assertEqual(category, "Conversa")
        self.assertEqual(category_windows(chapters, category, ["gTa"], 172), [(50, 160), (165, 172)])
        self.assertEqual(category_windows([], category, ["versa"], 180), [(0, 180)])
        self.assertEqual(category_windows([], category, ["GTA"], 180), [])

    def test_applies_chapter_and_whisper_chunk_offsets_to_words_and_segments(self) -> None:
        spans = [SpeechSpan(start=1.25, end=2.5, text="fala")]
        whisper = Mock()
        whisper.transcribe.return_value = Transcript(
            language="pt", segments=[SpeechSegment(start=1, end=3, text="fala", words=spans)],
        )
        with TemporaryDirectory(dir="temp") as directory:
            folder = Path(directory)
            with patch.object(curation, "run_bounded"):
                final = curation._transcribe(folder / "audio.m4a", 910, folder, TOOLS, whisper, offset=120)
        self.assertEqual([(s.start, s.end) for s in final.segments], [(121, 123), (1021, 1023)])
        self.assertEqual([(w.start, w.end) for w in final.words], [(121.25, 122.5), (1021.25, 1022.5)])

    def test_resumes_from_completed_whisper_chunk_after_interruption(self) -> None:
        speech = Transcript(language="pt", segments=[SpeechSegment(
            start=1, end=3, text="fala", words=[SpeechSpan(start=1.25, end=2.5, text="fala")],
        )])
        whisper = Mock(model_name="tiny")
        whisper.transcribe.side_effect = [speech, RuntimeError("interrompida"), speech]
        with TemporaryDirectory(dir="temp") as directory:
            folder = Path(directory)
            audio = folder / "audio.m4a"
            audio.write_bytes(b"audio local")
            checkpoints = folder / "asr_chunks"
            with patch.object(curation, "_extract_wav") as extract:
                with self.assertRaisesRegex(RuntimeError, "interrompida"):
                    curation._transcribe(audio, 910, folder, TOOLS, whisper, offset=120, checkpoint_root=checkpoints)
                self.assertEqual(len(list(checkpoints.glob("asr-*.json"))), 1)
                final = curation._transcribe(audio, 910, folder, TOOLS, whisper, offset=120,
                                             checkpoint_root=checkpoints)
                self.assertEqual([call.args[2] for call in extract.call_args_list], [0, 900, 900])
        self.assertEqual(final.language, "pt")
        self.assertEqual([(s.start, s.end) for s in final.segments], [(121, 123), (1021, 1023)])
        self.assertEqual([word.start for word in final.words], [121.25, 1021.25])

    def test_window_downloads_only_selected_ranges_and_weights_progress(self) -> None:
        plan = plan_for(item_fixture())
        events = []

        def get_audio(_plan, directory, _sig, _tools, *, section, on_progress, **_options):
            on_progress(1.0)
            return directory / "audio.m4a", section[1] - section[0]

        with patch.object(curation, "_audio", side_effect=get_audio) as download:
            files = curation._window_audio(plan, Path("temp"), "sig", TOOLS, windows=[(10, 30), (50, 110)],
                                           eco=True, on_progress=events.append)
        self.assertEqual([call.kwargs["section"] for call in download.call_args_list], [(10, 30), (50, 110)])
        self.assertEqual(events, [0.25, 1.0])
        self.assertEqual([item[1:] for item in files], [(10, 20), (50, 60)])

    def test_gemini_clip_cannot_bridge_unselected_gap(self) -> None:
        source = channel("youtube")
        entry = vod(source, "fixture", "https://www.youtube.com/watch?v=fixture").model_copy(update={"duration_seconds": 200})
        transcript = Transcript(language="pt", segments=[
            SpeechSegment(start=second, end=second + 1, text="Fala.",
                          words=[SpeechSpan(start=second, end=second + 1, text="Fala.")])
            for second in (10, 79, 110, 178)
        ])
        invalid = GeminiClips.model_validate({"clips": [dict(
            RESPONSE, start_time=70, end_time=140, peak_time=87, reaction_end=138.25, start_hms="00:01:10", end_hms="00:02:20",
        )]})
        valid = GeminiClips.model_validate({"clips": [dict(
            RESPONSE, start_time=110, end_time=180, peak_time=127, reaction_end=179, start_hms="00:01:50", end_hms="00:03:00",
        )]})
        with TemporaryDirectory(dir="temp") as scratch:
            with patch.object(GeminiCurator, "_request", side_effect=[invalid, valid]):
                result = GeminiCurator(ENVIRONMENT).curate(
                    entry, source, ClipConfig(min_duration_seconds=61, max_duration_seconds=90),
                    transcript, Path(scratch), windows=[(0, 90), (100, 190)],
                )
        self.assertEqual(len(result), 1)
        self.assertTrue(100 <= result[0].start_time < result[0].end_time <= 190)

    def test_encoder_requires_working_amf_and_falls_back_when_unavailable(self) -> None:
        select_encoder.cache_clear()
        listing = b" V....D h264_amf             AMD video encoder\n"
        with patch("src.editor.encoders.run_bounded", side_effect=[listing, b""]) as run:
            self.assertEqual(select_encoder(Path("amf-enabled")), "h264_amf")
            self.assertIn("cqp", run.call_args.args[0])
        with patch("src.editor.encoders.run_bounded", side_effect=[listing, subprocess.CalledProcessError(1, "AMF")]):
            self.assertEqual(select_encoder(Path("amf-failed")), "libx264")
        self.assertEqual(encoder_args("libx264", eco=True)[1], "libx264")
        self.assertEqual(select_encoder(Path("amf-enabled"), enabled=False), "libx264")

    def test_cpu_transcriber_uses_configured_model_and_logical_threads(self) -> None:
        runtime = RuntimeConfig(notebook_eco_mode=False, review_before_upload=True, whisper_model="tiny")
        with (patch("src.intelligence.transcriber.os.cpu_count", return_value=12),
              patch("src.intelligence.transcriber.vulkan_files", return_value=None),
              patch("faster_whisper.WhisperModel") as load):
            Transcriber(eco_mode=True, runtime=runtime)._load()
        self.assertEqual(load.call_args.args, ("tiny",))
        self.assertEqual(load.call_args.kwargs["cpu_threads"], 12)
        self.assertEqual(load.call_args.kwargs["compute_type"], "int8")

    def test_cpu_limit_matches_panel_and_keeps_the_lower_notebook_limit(self) -> None:
        runtime = RuntimeConfig(notebook_eco_mode=False, review_before_upload=True, whisper_cpu_threads=6)
        with (patch("src.intelligence.transcriber.os.cpu_count", return_value=8),
              patch("src.intelligence.transcriber.vulkan_files", return_value=None),
              patch("ctranslate2.get_cuda_device_count", return_value=0),
              patch("faster_whisper.WhisperModel") as load):
            Transcriber(eco_mode=False, runtime=runtime)._load()
            self.assertEqual(load.call_args.kwargs["cpu_threads"], 6)
            self.assertIn("6 threads", whisper_engine(runtime))
            notebook = runtime.model_copy(update={"notebook_eco_mode": True})
            Transcriber(eco_mode=True, runtime=notebook)._load()
            self.assertEqual(load.call_args.kwargs["cpu_threads"], 5)
            self.assertIn("5 threads", whisper_engine(notebook))

    def test_whisper_cpp_uses_absolute_milliseconds_and_combines_tokenized_words(self) -> None:
        reply = {"result": {"language": "pt"}, "transcription": [{
            "offsets": {"from": 1500, "to": 2500}, "text": "Coringa joga",
            "tokens": [{"text": " Co", "offsets": {"from": 1500, "to": 1600}},
                       {"text": "ringa", "offsets": {"from": 1600, "to": 1950}},
                       {"text": " joga", "offsets": {"from": 2000, "to": 2500}}],
        }]}
        result = _cpp_transcript(reply, 3)
        self.assertEqual(result.language, "pt")
        self.assertEqual([(word.start, word.end, word.text) for word in result.words],
                         [(1.5, 1.95, "Coringa"), (2.0, 2.5, "joga")])

    def test_vulkan_rejoins_utf8_bytes_split_across_tokens(self) -> None:
        def run(command, *, on_line, **_kwargs):
            output = Path(command[command.index("-of") + 1]).with_suffix(".json")
            output.write_bytes(
                b'{"transcription":[{"text":"caf\xc3\xa9","offsets":{"from":0,"to":900},"tokens":['
                b'{"text":" caf\xc3","offsets":{"from":0,"to":500}},'
                b'{"text":"\xa9","offsets":{"from":500,"to":900}}]}]}'
            )
            on_line("whisper_backend_init_gpu: using Vulkan0 backend")

        with patch("src.intelligence.whisper_cpp.run_bounded", side_effect=run):
            raw, _ = vulkan_transcribe(Path("whisper-cli.exe"), Path("ggml-tiny.bin"), "audio.wav", 1, 2)
        result = _cpp_transcript(raw, 1)
        self.assertEqual(result.segments[0].text, "café")
        self.assertEqual([(word.start, word.end, word.text) for word in result.words], [(0, .9, "café")])

    def test_vulkan_executor_requires_gpu_confirmation_and_reports_progress(self) -> None:
        def run(command, *, on_line, **_kwargs):
            output = Path(command[command.index("-of") + 1]).with_suffix(".json")
            output.write_text('{"transcription":[]}', encoding="utf-8")
            on_line("ggml_vulkan: 0 = AMD Radeon RX 6600")
            on_line("whisper_backend_init_gpu: using Vulkan0 backend")
            on_line("whisper_print_progress_callback: progress = 50%")

        events = []
        with patch("src.intelligence.whisper_cpp.run_bounded", side_effect=run):
            result, device = vulkan_transcribe(Path("whisper-cli.exe"), Path("ggml-base.bin"), "audio.wav",
                                               10, 12, on_progress=events.append)
        self.assertEqual((result["transcription"], device, events), ([], "AMD Vulkan GPU", [0.5]))

        with patch("src.intelligence.whisper_cpp.run_bounded", return_value=b""):
            with self.assertRaisesRegex(RuntimeError, "não confirmou"):
                vulkan_transcribe(Path("whisper-cli.exe"), Path("ggml-base.bin"), "audio.wav", 10, 12)

    def test_cleanup_preserves_recoverable_while_sweeping_and_keeps_state_and_output(self) -> None:
        with TemporaryDirectory(dir="temp") as scratch:
            outside = Path(scratch).resolve()
            root = outside / "temp"
            state = outside / "state"
            output = outside / "output"
            for path in (root, state, output):
                path.mkdir()
            sentinel = output / "final.mp4"
            sentinel.write_bytes(b"final")
            (state / "processed_vods.json").write_text("{}", encoding="utf-8")
            (root / ".gitkeep").touch()
            directory = root / "kick-streamer-000000000000" / "vod"
            pending = directory / ".curation-test"
            pending.mkdir(parents=True)
            (pending / "file.part").write_bytes(b"temporary")
            (directory / "audio.m4a").write_bytes(b"cache")
            (directory / "curated_clips.json").write_text("{}", encoding="utf-8")
            orphan = directory.with_name("orphan")
            orphan.mkdir()
            (orphan / "audio.m4a").write_bytes(b"old")
            with FileLock(str(state / "pipeline_run.lock")):
                with self.assertRaises(Timeout):
                    clean_temp(root=root, state_dir=state)
            self.assertEqual(clean_temp(root=root, state_dir=state), 12)
            self.assertFalse(pending.exists())
            self.assertFalse((orphan / "audio.m4a").exists())
            self.assertTrue((directory / "audio.m4a").exists())
            self.assertEqual(clean_rendered_vod(directory, root=root), 5)
            self.assertEqual(temp_size(root), 2)
            self.assertEqual(clean_temp(all_files=True, root=root, state_dir=state), 2)
            self.assertTrue(sentinel.exists())
            self.assertTrue((state / "processed_vods.json").exists())
            self.assertTrue((root / ".gitkeep").exists())
