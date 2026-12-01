"""Renderização local, contrato de catálogo e regressões do gancho."""

import io
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from PIL import Image

from src.crawler.curation_media import MediaTools
from src.curation import CuratedVod
from src.editor import curated_processing, curated_renderer
from src.editor.curated_renderer import ENCODED_BY, filter_graph, inspect_source, render_cut
from src.editor.facecam import FacecamBox, _model_bytes
from src.intelligence.curator import EDITORIAL_VERSION, CuratedClip
from src.uploader import scheduler
from src.uploader.scheduler import UploadStore, ready_clips
from src.utils.config import ChannelsConfig, StreamerPresentation, load_configuration
from src.utils.state_manager import StateManager
from test_panel_inventory import channel, vod

HOOK = "Ele disse: 'é 100% impossível?'"
BOX = FacecamBox(x=0, y=0, width=0.5, height=0.5)


def _tools() -> MediaTools:
    try:
        return MediaTools.resolve(None)
    except ValueError:
        location = Path(os.environ.get("LOCALAPPDATA", ".")) / "Microsoft" / "WinGet" / "Links"
        return MediaTools.resolve(str(location))


class CuratedRenderTest(TestCase):
    def test_missing_community_hook_leaves_no_visible_card(self) -> None:
        with TemporaryDirectory(dir="temp") as sandbox:
            path = Path(sandbox)
            curated_renderer._write_hook_card("", path)
            with Image.open(path / "hook.png") as card:
                self.assertIsNone(card.getchannel("A").getbbox())

    def test_graph_splits_and_keeps_editorial_text_out_of_filter_syntax(self) -> None:
        brand = load_configuration()[0].brand
        graph = filter_graph(BOX, brand, fps=60)
        self.assertIn("split=2[camera][game]", graph)
        self.assertIn("[top][bottom]vstack=inputs=2[layout]", graph)
        self.assertIn("movie=hook.png", graph)
        self.assertNotIn("subtitles=", graph)
        self.assertIn("expansion=none", graph)
        self.assertIn("enable='between(t,0,4)*lt(t,4)'", graph)
        self.assertTrue(graph.endswith("format=yuv420p[final]"))
        self.assertNotIn(HOOK, graph)
        irl = filter_graph(None, brand, fps=30, subject_x=620)
        self.assertIn("scale=1080:1920:force_original_aspect_ratio=decrease", irl)
        self.assertIn("pad=1080:1920", irl)
        self.assertNotIn("crop=", irl)
        self.assertIn("x=38:y=h-th-230", irl)
        self.assertIn("x=38:y=730-th-135", graph)
        self.assertIn("scale=1080:730:force_original_aspect_ratio=increase", graph)
        self.assertIn("crop=1080:1190", graph)
        with_captions = filter_graph(BOX, brand, fps=30, captions=True)
        self.assertIn("subtitles=filename=captions.ass:fontsdir=.", with_captions)
        self.assertIn("pad=1080:1920:0:0", with_captions)

    def test_offline_face_detection_never_fetches_a_missing_model(self) -> None:
        with TemporaryDirectory(dir="temp") as sandbox:
            with (patch("src.editor.facecam.ROOT", Path(sandbox)), patch("src.editor.facecam.urlopen") as network):
                self.assertIsNone(_model_bytes(offline=True))
                network.assert_not_called()

    def test_full_cam_preserves_both_sides_at_60fps_with_audio_fallback(self) -> None:
        try:
            tools = _tools()
        except ValueError as error:
            self.skipTest(str(error))
        with TemporaryDirectory(dir="temp") as sandbox:
            directory = Path(sandbox).resolve()
            source, output = directory / "source.mp4", directory / "output.mp4"
            subprocess.run([
                str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=blue:s=320x180:r=60,drawbox=x=0:y=0:w=45:h=180:color=red:t=fill,drawbox=x=275:y=0:w=45:h=180:color=lime:t=fill",
                "-t", "1", "-c:v", "libx264", str(source),
            ], check=True, timeout=20)
            info = inspect_source(tools, source)
            self.assertFalse(info.has_audio)
            hook = "Ninguém esperava que essa história virasse desse jeito"
            events = []
            execute = curated_renderer.run_bounded

            def fail_hardware(command, **kwargs):
                if "h264_amf" in command:
                    raise subprocess.CalledProcessError(1, command)
                return execute(command, **kwargs)

            with (patch.object(curated_renderer, "select_encoder", return_value="h264_amf"),
                  patch.object(curated_renderer, "run_bounded", side_effect=fail_hardware) as run):
                result = render_cut(tools, source, output, info, facecam=None, brand=load_configuration()[0].brand,
                                    streamer="@teste", hook=hook, title="Teste", eco=True,
                                    render_id=uuid4(), rendered_at=datetime.now(UTC), on_progress=events.append)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(result.encoder, "libx264")
            self.assertEqual((result.fps, result.audio_codec, result.width, result.height), (60, "aac", 1080, 1920))
            self.assertTrue(events and max(events) >= 0.95)
            with Image.open(directory / "hook.png") as card:
                self.assertEqual(card.getpixel((0, 0))[3], 0)
                self.assertIn((255, 255, 255, 255), card.getdata())
                self.assertIn((0, 0, 0, 255), card.getdata())
            frame = self._frame(tools, output, 0.5)
            red, green, blue = frame.getpixel((35, 960))
            self.assertGreater(red, max(blue, green) + 100)
            red, green, blue = frame.getpixel((1045, 960))
            self.assertGreater(green, max(red, blue) + 100)

    def test_curated_mp4_layout_hook_timing_metadata_and_catalog(self) -> None:
        try:
            tools = _tools()
        except ValueError as error:
            self.skipTest(str(error))
        config = load_configuration()[0]
        config.runtime.notebook_eco_mode = True
        config.editing.cleanup_processed_temp = False
        source_channel = channel("kick")
        source_channel.presentation = StreamerPresentation(
            framing="facecam", facecam=BOX.model_dump(), min_duration_seconds=61, max_duration_seconds=90,
        )
        entry = vod(source_channel, "fixture", "https://kick.com/sample/videos/fixture")
        clip = CuratedClip(start_time=0, end_time=5, start_hms="00:00:00", end_hms="00:00:05",
                           title="A virada", hook_phrase=HOOK, caption="A virada chegou #Gameplay",
                           viral_score=92, reason="A reação surpreende.", peak_time=2, reaction_end=3,
                           moment_type="action", payoff="A reação confirma a virada da jogada.",
                           vision={"layout_mode": "full_cam_irl"}, raw_start=0, raw_end=5)
        with TemporaryDirectory(dir="temp") as workspace:
            root = Path(workspace).resolve()
            directory = root / "raw" / entry.streamer_slug / entry.id
            raw = directory / "clips_raw" / f"{clip.media_stem}.mp4"
            raw.parent.mkdir(parents=True)
            subprocess.run([
                str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i",
                "color=c=0x17205c:s=320x180:r=30,drawbox=x=0:y=0:w=160:h=90:color=red:t=fill",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                "-t", "5", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                "-metadata", "title=Fonte privada", "-metadata", "artist=Origem privada",
                "-metadata:s:a:0", "title=Faixa privada", str(raw),
            ], check=True, timeout=30)
            artifact = CuratedVod(vod=entry, recipe="test", snapshot="test", clips=[clip], editorial_version=EDITORIAL_VERSION,
                                  downloaded={clip.media_stem: raw.name})
            manifest = directory / "curated_clips.json"
            manifest.write_text(artifact.model_dump_json(), encoding="utf-8")
            (directory / "transcript.json").write_text(
                curated_processing.TranscriptArtifact(snapshot="test", duration_seconds=5, language="pt",
                    segments=[{"start": 1, "end": 2.4, "text": "A Tainá contou tudo", "words": []}]).model_dump_json(),
                encoding="utf-8",
            )
            output = root / "output"
            channels = ChannelsConfig(channels=[source_channel])
            state = StateManager(root / "state" / "processed_vods.json")
            with (patch.object(curated_processing, "TEMP_DIR", root / "raw"),
                  patch.object(curated_processing, "OUTPUT_DIR", output),
                  patch.object(curated_processing, "EDITORIAL_ARCHIVE", root / "archived"),
                  patch("src.editor.revision_sources.REVISION_DIR", root / "revision_sources"),
                  patch.object(curated_processing, "PROGRESS_FILE", root / "progress.json"),
                  patch.object(curated_processing, "StateManager", return_value=state),
                  patch.object(scheduler, "UPLOAD_LOCK", root / "scheduler.lock"),
                  patch.object(scheduler, "UploadStore", return_value=UploadStore(root / "state" / "uploads.json")),
                  patch.object(MediaTools, "resolve", return_value=tools)):
                self.assertEqual(curated_processing.render_curated(config, channels), 0)
                ready, = list(ready_clips(output))
                metadata = ready.metadata
                self.assertEqual(curated_processing.read_export_round().media_paths, [metadata.media_path])
                self.assertEqual((metadata.media.width, metadata.media.height, metadata.media.fps), (1080, 1920, 30))
                self.assertEqual(metadata.hook_phrase, HOOK)
                self.assertEqual(metadata.caption, clip.caption)
                self.assertEqual(metadata.facecam, BOX)
                self.assertEqual(ready.record("youtube", "review").clip_id, metadata.clip_id)
                tags = self._tags(tools, ready.media)
                self.assertEqual(tags["title"], clip.title)
                self.assertTrue(tags["encoder"].startswith("Lavf"))
                self.assertEqual(tags["encoded_by"], ENCODED_BY)
                self.assertNotIn("artist", tags)
                self.assertIn(str(metadata.render_id), tags["comment"])
                self.assertIn(metadata.rendered_at.isoformat(), tags["comment"])
                data = ready.media.read_bytes()
                self.assertLess(data.index(b"moov"), data.index(b"mdat"))

                early, exact, after = (self._frame(tools, ready.media, timestamp) for timestamp in (0.5, 4.0, 4.4))
                region = (100, 550, 980, 720)
                bright = lambda frame: sum(value >= 225 for value in frame.crop(region).convert("L").getdata())
                self.assertGreater(bright(early) - bright(exact), 100)
                self.assertLess(abs(bright(exact) - bright(after)), 50)
                caption = self._frame(tools, ready.media, 1.45)
                caption_zone = (200, 895, 880, 995)
                self.assertLess(abs(sum(p > 235 for p in caption.crop(caption_zone).convert("L").getdata())
                                    - sum(p > 235 for p in early.crop(caption_zone).convert("L").getdata())), 20)
                red, green, blue = early.getpixel((540, 250))
                self.assertGreater(red, max(green, blue) + 70)
                red, green, blue = early.getpixel((540, 1330))
                self.assertGreater(blue, max(red, green) + 20)

                new_clip = clip.model_copy(update={"start_time": .5})
                artifact.clips.append(new_clip)
                artifact.downloaded[new_clip.media_stem] = f"{new_clip.media_stem}.mp4"
                manifest.write_text(artifact.model_dump_json(), encoding="utf-8")
                archived = root / "archived" / "batch" / "output" / entry.streamer_slug / ready.media.name
                archived.parent.mkdir(parents=True)
                ready.media.rename(archived)
                ready.media.with_suffix(".json").rename(archived.with_suffix(".json"))
                with patch.object(curated_processing, "_export", return_value=None) as export:
                    self.assertEqual(curated_processing.render_curated(config, channels, only_pending=True), 0)
                export.assert_called_once()
                self.assertEqual(export.call_args.args[2].media_stem, new_clip.media_stem)
                self.assertEqual(curated_processing.read_export_progress().total, 1)
                archived.rename(ready.media)
                archived.with_suffix(".json").rename(ready.media.with_suffix(".json"))
                artifact.clips.pop()
                artifact.downloaded.pop(new_clip.media_stem)
                manifest.write_text(artifact.model_dump_json(), encoding="utf-8")

                self.assertEqual(curated_processing.render_curated(config, channels), 0)
                self.assertEqual(next(ready_clips(output)).metadata.render_id, metadata.render_id)
                self.assertEqual(curated_processing.read_export_round().media_paths, [])
                artifact.clips[0].hook_phrase = "O jogo virou agora"
                manifest.write_text(artifact.model_dump_json(), encoding="utf-8")
                with patch.object(MediaTools, "resolve", side_effect=AssertionError("Sem cortes novos")):
                    self.assertEqual(curated_processing.render_curated(config, channels, only_pending=True), 0)
                self.assertEqual(next(ready_clips(output)).metadata.render_id, metadata.render_id)
                self.assertEqual(curated_processing.read_export_progress().total, 0)
                self.assertEqual(curated_processing.render_curated(config, channels), 0)
                updated, = list(ready_clips(output))
                self.assertEqual(curated_processing.read_export_round().media_paths, [updated.metadata.media_path])
                self.assertEqual(updated.metadata.clip_id, metadata.clip_id)
                self.assertNotEqual(updated.metadata.render_id, metadata.render_id)
                self.assertNotEqual(self._tags(tools, updated.media)["comment"], tags["comment"])
                config.editing.cleanup_processed_temp = True
                self.assertEqual(curated_processing.render_curated(config, channels), 0)
                self.assertFalse(raw.exists())
                self.assertTrue(manifest.exists())
                retained = curated_processing.revision_media(updated.metadata.source)
                self.assertIsNotNone(retained)
                self.assertTrue(retained.is_file())
                self.assertEqual(curated_processing.render_curated(config, channels), 0)
                self.assertEqual(next(ready_clips(output)).metadata.render_id, updated.metadata.render_id)
                curated_processing.save_clip_text(updated.metadata, "Na live: Coringa entra para o casamento", "Chegou a hora do Coringa.")
                renamed = next(ready_clips(output))
                self.assertEqual(renamed.metadata.title, "Coringa entra para o casamento")
                self.assertEqual(renamed.metadata.render_id, updated.metadata.render_id)
                revision = curated_processing.RevisionRequest(
                    streamer_slug=entry.streamer_slug, vod_id=entry.id, stem=clip.media_stem,
                    adjustment={"start_time": .5, "end_time": 4.5, "layout": {"layout_mode": "full_cam_irl"}},
                    title="O Coringa encontrou um atalho", hook_phrase="Coringa achou atalho",
                    speech_subtitles=True,
                )
                round_before_review = curated_processing.read_export_round()
                manifest.unlink()
                (directory / "transcript.json").unlink()
                self.assertEqual(curated_processing.revise_clip(revision, config, channels), 0)
                self.assertEqual(curated_processing.read_export_round(), round_before_review)
                revised, = list(ready_clips(output))
                self.assertEqual(revised.metadata.clip_id, metadata.clip_id)
                self.assertIsNone(revised.metadata.facecam)
                self.assertEqual(revised.metadata.title, revision.title)
                self.assertEqual(revised.metadata.hook_phrase, revision.hook_phrase.upper())
                self.assertEqual((revised.metadata.source.start_seconds, revised.metadata.source.end_seconds), (.5, 4.5))
                self.assertAlmostEqual(revised.metadata.duration_seconds, 4, places=2)
                self.assertTrue(revised.metadata.requires_manual_approval)
                self.assertFalse(raw.exists())
                self.assertEqual(revised.metadata.subtitle_origin, "whisper")
                self.assertGreater(revised.metadata.media.caption_events, 0)
                self.assertIsNotNone(curated_processing.revision_media(revised.metadata.source))
                caption, silence = (self._frame(tools, revised.media, t) for t in (1.3, 2.8))
                self.assertGreater(sum(p > 195 for p in caption.crop((90, 1450, 990, 1600)).convert("L").getdata())
                                   - sum(p > 195 for p in silence.crop((90, 1450, 990, 1600)).convert("L").getdata()), 300)
                config.runtime.review_before_upload = False
                with (patch.object(scheduler, "ready_clips", return_value=iter([revised])),
                      patch("src.uploader.browser_uploader.BrowserUploader") as browser):
                    stats = scheduler.run_stage_four(config)
                self.assertGreater(stats.review, 0)
                browser.assert_not_called()
                store = scheduler.UploadStore()
                for platform in config.publishing.platforms:
                    store.save(revised.record(platform, "approved").model_copy(update={"render_id": metadata.render_id}),
                               expected="review")
                with (patch.object(scheduler, "ready_clips", return_value=iter([revised])),
                      patch("src.uploader.browser_uploader.BrowserUploader") as browser):
                    stats = scheduler.run_stage_four(config)
                self.assertGreater(stats.review, 0)
                browser.assert_not_called()

    @staticmethod
    def _tags(tools: MediaTools, media: Path) -> dict[str, str]:
        output = subprocess.check_output([
            str(tools.ffprobe), "-v", "error", "-show_entries", "format_tags", "-of", "json", str(media),
        ], timeout=20)
        return json.loads(output)["format"]["tags"]

    @staticmethod
    def _frame(tools: MediaTools, media: Path, timestamp: float) -> Image.Image:
        result = subprocess.check_output([
            str(tools.ffmpeg), "-v", "error", "-ss", str(timestamp), "-i", str(media),
            "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "-threads", "1", "-",
        ], timeout=20)
        with Image.open(io.BytesIO(result)) as frame:
            return frame.convert("RGB")
