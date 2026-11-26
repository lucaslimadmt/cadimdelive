"""Curadoria e retomada sem acessar plataformas ou consumir a cota Gemini."""

import json
import subprocess
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

from pydantic import ValidationError

from src import curation
from src.crawler.collection import CollectionQueue, QueueItem, plan_for
from src.crawler.curation_media import MediaTools, PreviewDownloader, _resolve_preview_inputs, download_args, download_media
from src.crawler.inventory import MediaItem, _finished
from src.crawler.youtube_snapshot import ranged_fragments
from src.intelligence.curator import (
    CuratedClip, CurationError, GeminiClips, GeminiCurator, GeminiQuota,
    _align, clock_text, current_rules, validate_opening_hook,
)
from src.intelligence.transcriber import SpeechSegment, SpeechSpan, Transcript
from src.utils.config import ChannelsConfig, ClipConfig, EnvironmentConfig, load_configuration
from src.utils.state_manager import StateManager
from test_curated_render import _tools
from test_panel_inventory import NOW, channel, vod

TOOLS = MediaTools(ffmpeg=Path("ffmpeg"), ffprobe=Path("ffprobe"))
ENVIRONMENT = EnvironmentConfig(gemini_api_key="fixture")
RESPONSE = {
    "start_time": 10, "end_time": 81.75, "start_hms": "00:00:10", "end_hms": "00:01:21",
    "peak_time": 27, "reaction_end": 80, "moment_type": "action",
    "payoff": "O adversário cai no último salto e perde a corrida.",
    "title": "A virada", "hook_phrase": "Ele tinha certeza que ia perder",
    "caption": "O final surpreendeu até o chat. #Gameplay", "viral_score": 87, "reason": "Há tensão e desfecho.",
}


def item_fixture(*, live: bool = False) -> QueueItem:
    source = channel("youtube")
    entry = vod(source, "fixture", "https://www.youtube.com/watch?v=fixture")
    item = _finished(entry, NOW)
    if live:
        item = item.model_copy(update={"kind": "live", "archive_url": item.page_url, "archive_id": item.id})
    return QueueItem(item=item)


class CurationTest(TestCase):
    def test_structured_response_validates_gancho_and_clocks(self) -> None:
        entry = dict(RESPONSE, hook_phrase="  Ele  tinha certeza disso  ")
        clip = CuratedClip.model_validate_json(json.dumps(entry))
        self.assertEqual(clip.hook_phrase, "Ele tinha certeza disso")
        for hook in ["   ", "um dois três quatro cinco seis sete oito nove", "x" * 65, "#viral",
                     "😮😮", "https://example.org", "sem gancho", "Ele solta um caralho agora", "Ele ouve [inaudível] da cabine", "O áudio inaudível na cabine"]:
            with self.subTest(hook=hook), self.assertRaises(ValidationError):
                CuratedClip.model_validate(dict(RESPONSE, hook_phrase=hook))
        with self.assertRaises(ValidationError):
            GeminiClips.model_validate({"clips": [dict(RESPONSE, end_hms="00:02:12")]})
        self.assertEqual(GeminiClips.model_validate_json('{"clips":[]}').clips, [])

    def test_hook_cannot_quote_first_four_words(self) -> None:
        opening = ["ele", "tinha", "certeza", "disso", "desde", "ontem"]
        with self.assertRaisesRegex(ValueError, "repete a fala"):
            validate_opening_hook("Ele tinha certêza disso!", opening)
        hook = "A virada mudou tudo na pista"
        self.assertEqual(validate_opening_hook(hook, opening), hook)

    def test_normalizes_hours_and_minute_second_shorthand(self) -> None:
        for start, end, start_hms, end_hms, expected in (
            (29_775, 29_853, " 8:16:15 ", "8: 17 :33", ("08:16:15", "08:17:33")),
            (975, 1_053, "16:15", " 17:33 ", ("00:16:15", "00:17:33")),
        ):
            with self.subTest(start_hms=start_hms, end_hms=end_hms):
                payload = {"clips": [dict(RESPONSE, start_time=start, end_time=end,
                                          start_hms=start_hms, end_hms=end_hms,
                                          peak_time=start + 17, reaction_end=end - 1.75)]}
                clip = GeminiClips.model_validate_json(json.dumps(payload)).clips[0]
                self.assertEqual((clip.start_hms, clip.end_hms), expected)

        with self.assertRaises(ValidationError):
            GeminiClips.model_validate({"clips": [dict(RESPONSE, start_hms="00:60:10")]})

    def test_aligns_to_natural_offsets_and_enforces_streamer_duration(self) -> None:
        clip = GeminiClips.model_validate({"clips": [RESPONSE]}).clips[0]
        aligned = _align(clip, [9.9], ClipConfig(min_duration_seconds=61, max_duration_seconds=90), 0, 100)
        self.assertEqual((aligned.start_time, aligned.end_time), (13.5, 81.75))
        self.assertEqual(aligned.start_hms, "00:00:13")
        self.assertIsNone(_align(clip, [9.9], ClipConfig(min_duration_seconds=85, max_duration_seconds=90), 0, 82))

    def test_long_vod_ranks_repaired_candidates_across_the_transcript(self) -> None:
        source = channel("youtube").model_copy(update={"clips_quota": 12})
        entry = vod(source, "fixture", "https://www.youtube.com/watch?v=fixture").model_copy(update={"duration_seconds": 4000})
        proposals = []
        segments = []
        for index in range(16):
            peak = 80 + index * 230
            reaction = peak + (51 if index == 15 else 11)
            start, end = peak - 3, reaction + 1
            proposals.append(dict(RESPONSE, peak_time=peak, reaction_end=reaction, start_time=start, end_time=end,
                                  start_hms=clock_text(start), end_hms=clock_text(end), viral_score=70 + index,
                                  hook_phrase="A porra da corrida que mudou tudo quando ele errou a última curva"))
            for second, text in ((peak - 6, "O piloto perde velocidade."), (reaction - 1, "A torcida comemora.")):
                segments.append(SpeechSegment(start=second, end=second + 1, text=text, words=[]))
        transcript = Transcript(language="pt", segments=segments)

        def respond(prompt: str) -> GeminiClips:
            bounds = json.loads(prompt.split("\n", 1)[1])
            return GeminiClips.model_validate({"clips": [
                clip for clip in proposals if bounds["de"] <= clip["peak_time"] <= clip["reaction_end"] <= bounds["até"]
            ]})

        rules = current_rules(ClipConfig(min_duration_seconds=20, max_duration_seconds=65))
        with (TemporaryDirectory(dir="temp") as scratch,
              patch("src.intelligence.curator.BLOCK_SECONDS", 800),
              patch.object(GeminiCurator, "_request", side_effect=respond)):
            clips = GeminiCurator(ENVIRONMENT).curate(entry, source, rules, transcript, Path(scratch))
        self.assertEqual(len(clips), 12)
        self.assertEqual(clips[0].viral_score, 85)
        self.assertGreater(clips[0].end_time - clips[0].start_time, 60)
        self.assertLess(clips[-1].viral_score, 75)
        for clip in clips:
            self.assertTrue(20 <= clip.end_time - clip.start_time <= 75)
            self.assertTrue(12 <= clip.peak_time - clip.start_time <= 15)
            self.assertTrue(4 <= len(clip.hook_phrase.split()) <= 8)
            self.assertNotIn("porra", clip.hook_phrase)
        by_time = sorted(clips, key=lambda clip: clip.peak_time)
        self.assertTrue(all(b.peak_time - a.peak_time >= 60 for a, b in zip(by_time, by_time[1:])))

    def test_long_vod_without_usable_moments_remains_retryable(self) -> None:
        source = channel("youtube")
        entry = vod(source, "fixture", "https://www.youtube.com/watch?v=fixture").model_copy(update={"duration_seconds": 4000})
        transcript = Transcript(language="pt", segments=[
            SpeechSegment(start=10, end=50, text="Narração sem desfecho.", words=[])
        ])
        rules = current_rules(ClipConfig(min_duration_seconds=20, max_duration_seconds=65))
        with (TemporaryDirectory(dir="temp") as scratch,
              patch.object(GeminiCurator, "_request", return_value=GeminiClips(clips=[])) as request):
            for _ in range(2):
                with self.assertRaises(CurationError):
                    GeminiCurator(ENVIRONMENT).curate(entry, source, rules, transcript, Path(scratch))
            self.assertEqual(request.call_count, 2)

    def test_video_always_has_a_section_and_live_audio_has_a_frozen_end(self) -> None:
        for is_live in [True, False]:
            plan = plan_for(item_fixture(live=is_live))
            common = {"tools": TOOLS, "output": Path("media.%(ext)s"), "eco_mode": True}
            with self.assertRaises(ValueError):
                download_args(plan, audio=False, **common)
            video = download_args(plan, audio=False, section=(10.125, 80.375), **common)
            self.assertEqual(video[video.index("--download-sections") + 1], "*10.125-80.375")
            self.assertEqual("--live-from-start" in video, is_live)
            audio = download_args(plan, audio=True, **common)
            self.assertEqual(audio[audio.index("-f") + 1], "bestaudio/worst[acodec!=none]/best")
            self.assertIn("--extract-audio", audio)
            self.assertEqual(audio[audio.index("--audio-format") + 1], "m4a")
            self.assertTrue(video[video.index("-f") + 1].endswith("/bestvideo+bestaudio/best"))
            self.assertNotIn("--extract-audio", video)
            if is_live:
                self.assertEqual(audio[audio.index("--download-sections") + 1], "*0.000-180.000")
            else:
                self.assertNotIn("--download-sections", audio)

    def test_muxed_hls_extracts_low_resolution_audio_and_downloads_video_range(self) -> None:
        try:
            tools = _tools()
        except ValueError as error:
            self.skipTest(str(error))
        paths = []

        class Handler(SimpleHTTPRequestHandler):
            def log_message(self, *_args):
                paths.append(self.path)

        with TemporaryDirectory(dir="temp") as workspace:
            directory = Path(workspace).resolve()
            hls = directory / "hls"
            hls.mkdir()
            for name, dimensions in (("low", "160x90"), ("high", "320x180")):
                subprocess.run([
                    str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={dimensions}:rate=10",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "12",
                    "-c:v", "libx264", "-g", "20", "-sc_threshold", "0", "-c:a", "aac",
                    "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod", f"{name}.m3u8",
                ], cwd=hls, timeout=30, check=True)
            (hls / "master.m3u8").write_text(
                '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=80000,RESOLUTION=160x90,CODECS="avc1.42c01e,mp4a.40.2"\n'
                'low.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=200000,RESOLUTION=320x180,CODECS="avc1.42c01e,mp4a.40.2"\n'
                'high.m3u8\n', encoding="utf-8",
            )
            with ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(hls))) as server:
                worker = Thread(target=server.serve_forever, daemon=True)
                worker.start()
                try:
                    url = f"http://127.0.0.1:{server.server_port}/master.m3u8"
                    item = MediaItem(id="muxed", title="HLS muxado", streamer_slug="kick-fixture-000000000000",
                                     platform="kick", kind="live", page_url=url, archive_id="muxed",
                                     archive_url=url, observed_at=NOW, duration_seconds=8)
                    plan = plan_for(QueueItem(item=item))
                    output = directory / "output"
                    audio_events = []
                    audio, duration = download_media(plan, output, "audio", tools, audio=True, eco_mode=True,
                                                     on_progress=audio_events.append)
                    self.assertEqual(audio.suffix, ".m4a")
                    self.assertAlmostEqual(duration, 8, delta=0.5)
                    self.assertEqual(list(output.iterdir()), [audio])
                    self.assertTrue(any(path.startswith("/low") and path.endswith(".ts") for path in paths))
                    self.assertFalse(any(path.startswith("/high") and path.endswith(".ts") for path in paths))
                    self.assertGreater(len(audio_events), 1)
                    self.assertEqual(audio_events[-1], 1.0)
                    paths.clear()
                    cut_events = []
                    cut, duration = download_media(plan, output, "cut", tools, audio=False, eco_mode=True,
                                                  section=(2, 5), on_progress=cut_events.append)
                    self.assertTrue(cut.is_file())
                    self.assertAlmostEqual(duration, 3, delta=0.5)
                    self.assertTrue(any(path.startswith("/high") and path.endswith(".ts") for path in paths))
                    self.assertGreater(len(cut_events), 1)
                    self.assertEqual(cut_events[-1], 1.0)
                    chapter, duration = download_media(plan, output, "chapter", tools, audio=True, eco_mode=True,
                                                       section=(2, 5))
                    self.assertEqual(chapter.suffix, ".m4a")
                    self.assertAlmostEqual(duration, 3, delta=0.5)
                    paths.clear()
                    with patch("src.crawler.curation_media._resolve_preview_inputs",
                               wraps=_resolve_preview_inputs) as resolve:
                        downloader = PreviewDownloader(plan, tools, None, fps=2)
                        first = downloader.download((2, 5), output, on_progress=lambda _: None)
                        second = downloader.download((5, 8), output)
                        resumed = PreviewDownloader(plan, tools, None, fps=2)
                        requests = list(paths)
                        self.assertEqual(resumed.download((2, 5), output), first)
                        self.assertEqual(resumed.download((5, 8), output), second)
                        resolve.assert_called_once()
                    self.assertEqual(paths, requests)
                    self.assertEqual(first.name, "preview_2.000_5.000.mp4")
                    self.assertEqual(second.name, "preview_5.000_8.000.mp4")
                    self.assertTrue(any(path.startswith("/high") and path.endswith(".ts") for path in paths))
                finally:
                    server.shutdown()
                    worker.join(timeout=3)

    def test_preview_renames_legacy_cache_and_reuses_it_without_resolving_the_source(self) -> None:
        plan = plan_for(item_fixture())
        with TemporaryDirectory(dir="temp") as workspace:
            directory = Path(workspace)
            legacy = directory / "clip-hash.mp4"
            legacy.write_bytes(b"preview data")
            target = directory / "preview_10.125_55.500.mp4"
            target.touch()
            progress = []
            with patch("src.crawler.curation_media._resolve_preview_inputs") as resolve:
                downloader = PreviewDownloader(plan, TOOLS, None, fps=2)
                self.assertEqual(downloader.download((10.125, 55.5), directory, legacy_id=legacy.stem,
                                                     on_progress=progress.append), target)
                resumed = PreviewDownloader(plan, TOOLS, None, fps=2)
                self.assertEqual(resumed.download((10.125, 55.5), directory, legacy_id="other-id"), target)
                resolve.assert_not_called()
            self.assertFalse(legacy.exists())
            self.assertEqual(target.read_bytes(), b"preview data")
            self.assertEqual(progress, [1.0])

    def test_native_youtube_cut_only_yields_fragment_window(self) -> None:
        def fragments():
            for index in range(20):
                yield {"url": f"https://example.invalid/file?sq={index}", "fragment_count": 20}
            raise AssertionError("A coleta consultou fragmentos futuros")

        clipped = list(ranged_fragments(fragments(), start=56, end=72, target_duration=5))
        self.assertEqual([int(part["url"].split("=")[1]) for part in clipped], [10, 11, 12, 13, 14])

    def test_gemini_checkpoint_survives_quota_failure(self) -> None:
        source = channel("youtube")
        entry = vod(source, "fixture", "https://www.youtube.com/watch?v=fixture").model_copy(update={"duration_seconds": 340})
        transcript = Transcript(language="pt", segments=[
            SpeechSegment(start=seconds, end=seconds + 1, text="Uma frase.",
                          words=[SpeechSpan(start=seconds, end=seconds + 1, text="Uma frase.")])
            for seconds in (10, 79, 210, 279)
        ])
        rules = ClipConfig(min_duration_seconds=61, max_duration_seconds=90)
        with TemporaryDirectory(dir="temp") as directory:
            cache = Path(directory)
            with (patch("src.intelligence.curator.BLOCK_SECONDS", 100),
                  patch.object(GeminiCurator, "_request", side_effect=[
                      GeminiClips(clips=[]), GeminiQuota("HTTP 429"),
                  ])):
                with self.assertRaises(GeminiQuota):
                    GeminiCurator(ENVIRONMENT).curate(entry, source, rules, transcript, cache)
            self.assertEqual(len(list(cache.glob("*.json"))), 1)
            with (patch("src.intelligence.curator.BLOCK_SECONDS", 100),
                  patch.object(GeminiCurator, "_request", return_value=GeminiClips(clips=[])) as request):
                events = []
                self.assertEqual(GeminiCurator(ENVIRONMENT).curate(
                    entry, source, rules, transcript, cache, on_progress=lambda *event: events.append(event),
                ), [])
                self.assertEqual(events, [(0, 2), (1, 2), (2, 2)])
                request.assert_called_once()
            self.assertEqual(len(list(cache.glob("*.json"))), 2)

    def test_state_is_updated_only_after_download_and_retains_valid_cache(self) -> None:
        item = item_fixture()
        queue = CollectionQueue(items=[item])
        channels = ChannelsConfig(channels=[channel("youtube")])
        result = [CuratedClip.model_validate(RESPONSE)]
        with TemporaryDirectory(dir="temp") as workspace:
            root = Path(workspace)
            directory = root / item.item.streamer_slug / item.item.id
            state = StateManager(root / "state" / "processed_vods.json")
            config = load_configuration()[0]

            def transfer(*_args, audio, **_kwargs):
                return (directory / "audio.m4a", 180) if audio else (directory / "clips_raw" / "test.mkv", 70)

            with (patch.object(curation, "TEMP_DIR", root), patch.object(curation, "vod_directory", return_value=directory),
                  patch.object(curation, "StateManager", return_value=state),
                  patch.object(curation, "native_transcript", return_value=None),
                  patch.object(MediaTools, "resolve", return_value=TOOLS),
                  patch.object(curation, "_transcribe", return_value=Transcript(language="pt", segments=[])) as whisper,
                  patch.object(GeminiCurator, "curate", return_value=result) as gemini,
                  patch.object(curation, "download_media", side_effect=[
                      (directory / "audio.m4a", 180), subprocess.CalledProcessError(1, "yt-dlp"),
                  ])):
                self.assertEqual(curation.curate_queue(queue, config, channels, ENVIRONMENT), 1)
                self.assertFalse(state.is_processed(item.item.streamer_slug, item.item.id))
                self.assertEqual(curation.read_progress(item).completed, 3)
                self.assertIsNotNone(curation.read_curated(item))
                whisper.assert_called_once()
                gemini.assert_called_once()
                transcript_path = directory / "transcript.json"
                saved_at = transcript_path.stat().st_mtime_ns
                with patch.object(curation, "download_media", side_effect=transfer) as retry:
                    self.assertEqual(curation.curate_queue(queue, config, channels, ENVIRONMENT), 0)
                    self.assertEqual(retry.call_args.kwargs["section"], (10, 81.75))
                    self.assertEqual(transcript_path.stat().st_mtime_ns, saved_at)
                    self.assertEqual(retry.call_count, 1)
                    self.assertEqual(curation.curate_queue(queue, config, channels, ENVIRONMENT), 0)
                    self.assertEqual(retry.call_count, 1)
                self.assertEqual(whisper.call_count, 1)
                self.assertEqual(gemini.call_count, 1)
                curation.save_hook(item, result[0].media_stem, "Olha como ele virou o jogo")
                self.assertEqual(curation.read_curated(item).clips[0].hook_phrase, "Olha como ele virou o jogo")
            entry = state.recent_history()[0]
            self.assertEqual((entry.method, entry.outcome, entry.clips_count), ("curation", "downloaded", 1))
            self.assertEqual(item.item.status(state.processed_inventory()), "PROCESSADO")
