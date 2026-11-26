"""Sinais do VOD, ranking editorial e persistência da webcam."""

import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from src.crawler.engagement import expand_community, mapped_community, replay_peaks
from src.editor.facecam import FacecamBox, _overlay_region, sample_positions
from src.editor.facecam_profile import facecam_preview, lock_facecam, profile_identity, read_facecam
from src.intelligence.community import CommunityHooks, combine_cuts, community_cuts, contextualize_hooks
from src.intelligence.curator import EDITORIAL_VERSION, CuratedClip, GeminiClips, _align, clock_text, rank_global
from src.intelligence.llm_router import RouterError
from src.intelligence.scene_review import review_scene
from src.intelligence.transcriber import SpeechSegment, SpeechSpan, Transcript
from src.utils.config import ClipConfig
from src.utils.editorial_cleanup import retire_editorial_versions
from src.utils.state_manager import ProcessedVod, StateManager
from test_curation import RESPONSE, TOOLS
from test_panel_inventory import channel, vod


def make_clip(start: float, score: float, **extra) -> CuratedClip:
    end = start + 35
    return CuratedClip.model_validate(dict(
        RESPONSE, start_time=start, end_time=end, start_hms=clock_text(start), end_hms=clock_text(end),
        viral_score=score,
    ) | dict(peak_time=start + 17, reaction_end=end - 1.75) | extra)


class EngagementLayoutTest(TestCase):
    def test_expands_community_clips_and_checks_origin_and_window(self) -> None:
        item = vod(channel("twitch"), "123", "https://www.twitch.tv/videos/123")
        beginning = expand_community(5, 10, 180)
        ending = expand_community(172, 8, 180)
        self.assertEqual((beginning.start, beginning.anchor, beginning.end), (0, 5, 30))
        self.assertEqual((ending.start, ending.anchor, ending.end), (147, 172, 180))
        when = (item.started_at + timedelta(seconds=120)).isoformat()
        rows = [
            {"video_id": "123", "vod_offset": 95, "duration": 20, "created_at": when, "view_count": 50},
            {"video_id": "123", "vod_offset": 65, "duration": 15, "created_at": when, "view_count": 100},
            {"video_id": "987", "vod_offset": 65, "duration": 15, "created_at": when, "view_count": 1000},
            {"video_id": "123", "duration": 15, "created_at": when, "view_count": 900},
            {"video_id": "123", "vod_offset": 65, "duration": 15, "view_count": 900,
             "created_at": (item.started_at + timedelta(seconds=200)).isoformat()},
        ]
        selected = mapped_community(rows, item)
        self.assertEqual([(signal.anchor, signal.views, signal.start, signal.end) for signal in selected],
                         [(65, 100, 40, 95), (95, 50, 70, 130)])

    def test_kick_maps_alternate_vod_identity_only_when_channel_and_clock_match(self) -> None:
        selected = vod(channel("kick"), "frontend-vod", "https://kick.com/sample/videos/frontend-vod")

        def row(name: str, offset: int, views: int, **changes):
            return {"id": name, "vod": {"id": "legacy-archive"}, "livestream_id": "123",
                    "channel": {"slug": "sample"}, "started_at": (selected.started_at + timedelta(seconds=offset - 2)).isoformat(),
                    "vod_starts_at": offset, "duration": 22, "view_count": views,
                    "title": "O segredo que ninguém esperava"} | changes

        signals = mapped_community([
            row("clip_one", 30, 500), row("clip_dup", 39, 300), row("clip_two", 80, 200),
            row("clip_three", 130, 100), row("clip_other", 5, 999, channel={"slug": "outro"}),
            row("clip_wrong_clock", 55, 999, started_at=selected.started_at.isoformat()),
        ], selected, channel_slug="sample")
        clips = community_cuts(signals, [(0, 180)])
        self.assertEqual([(clip.start_time, clip.end_time, clip.community_clip.views) for clip in clips],
                         [(30, 52, 500), (80, 102, 200), (130, 152, 100)])
        self.assertEqual(str(clips[0].community_clip.url), "https://kick.com/sample/clips/clip_one")
        self.assertEqual(clips[0].raw_window, (25, 57))
        own = make_clip(0, 90)
        self.assertEqual(combine_cuts(clips, [make_clip(30, 99), own]), [*clips, own])
        self.assertFalse(community_cuts(signals, [(40, 75)]))

    def test_community_hooks_use_evidence_instead_of_a_generic_overlay(self) -> None:
        origin = vod(channel("twitch"), "123", "https://www.twitch.tv/videos/123")
        signals = mapped_community([
            {"id": f"clip-{index}", "video_id": "123", "vod_offset": 30 + 40 * index,
             "duration": 20, "view_count": 100 - index, "title": title}
            for index, title in enumerate(("Gol do Flamengo", "che", "gol"))
        ], origin)
        clips = community_cuts(signals, [(0, 180)])
        self.assertIn("GOL DO FLAMENGO", clips[0].hook_phrase)
        self.assertEqual([clip.hook_phrase for clip in clips[1:]], ["", ""])
        transcript = Transcript(language="pt", segments=[
            SpeechSegment(start=75, end=82, text="Todo mundo saiu para a avenida", words=[]),
        ])
        router = Mock()
        router.ask.side_effect = [RouterError("Sem provedor"), CommunityHooks.model_validate({"results": [
            {"id": clips[1].media_stem, "hook_phrase": "A torcida tomou conta das ruas"},
            {"id": clips[2].media_stem, "hook_phrase": "O destaque escolhido pela comunidade"},
        ]})]
        with TemporaryDirectory(dir="temp") as scratch:
            contextualize_hooks(clips, transcript, Path(scratch), {}, router, TOOLS)
            self.assertEqual(clips[1].hook_phrase, "")
            contextualize_hooks(clips, transcript, Path(scratch), {}, router, TOOLS)
        self.assertIn("Todo mundo saiu para a avenida", router.ask.call_args.args[1])
        self.assertEqual(clips[1].hook_phrase, "A TORCIDA TOMOU CONTA DAS RUAS")
        self.assertEqual(clips[2].hook_phrase, "")

    def test_youtube_heatmap_selects_distinct_high_points(self) -> None:
        data = {"heatmap": [{"start_time": start, "end_time": start + 10, "value": score}
                           for start, score in [(0, 0.5), (30, 0.8), (40, 1), (120, 0.9)]]}
        peaks = replay_peaks(data, 180)
        self.assertEqual([(event.anchor, event.strength) for event in peaks], [(45, 1), (125, 0.9)])
        self.assertTrue(all(event.kind == "most_replayed" for event in peaks))

    def test_global_ranking_outputs_twelve_to_fifteen_and_prioritizes_engagement(self) -> None:
        candidates = [make_clip(index * 70, 80 + index) for index in range(18)]
        candidates += [make_clip(2, 76), make_clip(1400, 74)]
        signal = expand_community(17 * 70 - 125, 8, 1500, strength=1)
        self.assertIsNotNone(signal)
        ranked = rank_global(candidates, [signal], 2)
        self.assertEqual(len(ranked), 15)
        self.assertEqual(len(rank_global(candidates, [], 12)), 12)
        self.assertEqual(ranked[0].start_time, 15 * 70)
        self.assertTrue(all(clip.viral_score >= 75 for clip in ranked))
        self.assertEqual(len({clip.media_stem for clip in ranked}), 15)

    def test_global_ranking_reaches_target_when_greedy_pick_would_block_it(self) -> None:
        fixed = [make_clip(200 + index * 70, 80) for index in range(10)]
        left, greedy, right = make_clip(0, 85), make_clip(30, 99), make_clip(60, 85)
        ranked = rank_global([*fixed, left, greedy, right], [], 12, long_vod=True)
        self.assertEqual(len(ranked), 12)
        self.assertIn(left, ranked)
        self.assertIn(right, ranked)
        self.assertNotIn(greedy, ranked)

    def test_reaction_end_leaves_tail_without_cutting_into_next_line(self) -> None:
        clip = make_clip(40, 91, reaction_end=73, scene_reaction=True, moment_type="scene_reaction")
        limits = ClipConfig(min_duration_seconds=25, max_duration_seconds=60)
        aligned = _align(clip, [40], limits, 35, 85, [])
        self.assertIsNotNone(aligned)
        self.assertGreaterEqual(aligned.end_time - clip.reaction_end, 1.5)
        self.assertLessEqual(aligned.end_time - clip.reaction_end, 2)
        interrupted = [SpeechSpan(start=73.5, end=76, text="Próxima frase.")]
        adjusted = _align(clip, [40], limits, 35, 85, interrupted, ends=[76])
        self.assertIsNotNone(adjusted)
        self.assertEqual(adjusted.end_time, 76)

    def test_preparation_and_deduplication_are_strict(self) -> None:
        limits = ClipConfig(min_duration_seconds=20, max_duration_seconds=65)
        first = make_clip(40, 90)
        second = make_clip(85, 92)
        self.assertEqual(rank_global([first, second], [], 15), [second])
        adjusted = _align(first, [42.25], limits, 0, 120)
        self.assertTrue(12 <= adjusted.peak_time - adjusted.start_time <= 15)
        self.assertIsNotNone(_align(first, [40], limits, 0, 120))
        routine = make_clip(40, 95, moment_type="routine")
        self.assertIsNone(_align(routine, [40], limits, 0, 120))

    def test_overlay_needs_a_recurring_rectangular_boundary(self) -> None:
        import numpy as np

        estimate = FacecamBox(x=0.7, y=0.3, width=0.25, height=0.35)
        frame = np.zeros((100, 100), dtype=bool)
        self.assertIsNone(_overlay_region([frame] * 12, estimate))
        border = frame.copy()
        border[30:66, [70, 95]] = True
        border[[30, 65], 70:96] = True
        self.assertIsNone(_overlay_region([frame] * 9 + [border] * 3, estimate))
        self.assertEqual(_overlay_region([border] * 12, estimate), estimate)

    def test_scene_confirmation_and_cache_require_visual_input(self) -> None:
        clip = make_clip(40, 91, reaction_end=73, scene_reaction=True, moment_type="scene_reaction")
        transcript = Transcript(language="pt", segments=[])
        with TemporaryDirectory(dir="temp") as scratch:
            directory = Path(scratch)
            left, right = directory / "first.jpg", directory / "second.jpg"
            left.write_bytes(b"fake frame 1")
            right.write_bytes(b"fake frame 2")
            sampler = Mock()
            sampler.capture.return_value = [left, right]
            curator = Mock()
            curator._request.return_value = GeminiClips(clips=[clip])
            for _ in range(2):
                self.assertTrue(review_scene(clip, transcript, sampler=sampler, curator=curator,
                                             directory=directory / "audit"))
            sampler.capture.assert_called_once()
            self.assertEqual(curator._request.call_args.kwargs["images"], (b"fake frame 1", b"fake frame 2"))
            curator._request.assert_called_once()

    def test_webcam_profile_survives_changes_of_vod_and_platform(self) -> None:
        kick = channel("kick").model_copy(update={"streamer_id": "registered-person"})
        twitch = channel("twitch").model_copy(update={"streamer_id": "registered-person"})
        region = FacecamBox(x=0.76, y=0.39, width=0.21, height=0.25)
        other = FacecamBox(x=0.02, y=0.03, width=0.21, height=0.25)
        with (TemporaryDirectory(dir="temp") as scratch,
              patch("src.editor.facecam_profile.PROFILES_DIR", new=Path(scratch))):
            preview = Path(scratch) / "reference.jpg"
            preview.write_bytes(b"frame data")
            first = profile_identity(kick, "kick-any-vod")
            second = profile_identity(twitch, "twitch-any-vod")
            self.assertEqual(lock_facecam(first, region, preview), region)
            self.assertEqual(lock_facecam(second, other), region)
            self.assertEqual(read_facecam(second), region)
            self.assertEqual(facecam_preview(second).read_bytes(), b"frame data")
        times = sample_positions(1000)
        self.assertEqual(len(times), 12)
        self.assertAlmostEqual(times[0], 100)
        self.assertAlmostEqual(times[-1], 900)

    def test_archive_only_retires_old_curated_files(self) -> None:
        with TemporaryDirectory(dir="temp") as scratch:
            root = Path(scratch)
            work = root / "temp" / "channel" / "vod"
            work.mkdir(parents=True)
            manifest = work / "curated_clips.json"
            manifest.write_text(json.dumps({"editorial_version": "old", "vod": {}, "clips": []}))
            cache = work / "gemini_blocks"
            active = cache / EDITORIAL_VERSION / ("a" * 64 + ".json")
            active.parent.mkdir(parents=True)
            active.touch()
            legacy = cache / ("a" * 64 + ".json")
            legacy.touch()
            retired = cache / "editorial-context-v4" / ("b" * 64 + ".json")
            retired.parent.mkdir()
            retired.touch()
            for name in ("audio.m4a", "transcript.json"):
                (work / name).write_bytes(b"source")
            out = root / "output" / "channel"
            out.mkdir(parents=True)
            old = out / ("curado-" + "b" * 24)
            old.with_suffix(".json").write_text(json.dumps({"kind": "curated", "clip_id": old.name, "render_version": 3}))
            old.with_suffix(".mp4").write_bytes(b"obsolete")
            manual = out / "manual.mp4"
            manual.touch()
            archive = root / "archive"
            options = {"temp": root / "temp", "output": root / "output", "archive": archive}
            self.assertEqual(retire_editorial_versions(EDITORIAL_VERSION, 4, **options), (1, 1))
            self.assertEqual(retire_editorial_versions(EDITORIAL_VERSION, 4, **options), (0, 0))
            for path in (manifest, legacy, retired, old.with_suffix(".json"), old.with_suffix(".mp4")):
                self.assertFalse(path.exists())
                self.assertEqual(len(list(archive.rglob(path.name))), 1)
            self.assertTrue(active.exists())
            self.assertTrue(manual.exists())
            for name in ("audio.m4a", "transcript.json"):
                self.assertEqual((work / name).read_bytes(), b"source")

    def test_editorial_version_reopens_results_without_touching_sources(self) -> None:
        entry = vod(channel("youtube"), "abc", "https://www.youtube.com/watch?v=abc")
        with TemporaryDirectory(dir="temp") as scratch:
            directory = Path(scratch)
            audio, transcript = directory / "audio.m4a", directory / "transcript.json"
            audio.write_bytes(b"original audio")
            transcript.write_bytes(b"original transcript")
            state = StateManager(directory / "processed_vods.json")
            old = ProcessedVod(vod=entry, outcome="downloaded", clips_count=2, method="curation")
            state.mark_completed(old)
            self.assertEqual(state.processed_inventory(editorial_version=EDITORIAL_VERSION), set())
            state.mark_completed(old.model_copy(update={"clips_count": 10, "editorial_version": EDITORIAL_VERSION}))
            self.assertEqual(state.processed_inventory(editorial_version=EDITORIAL_VERSION), {("youtube", "abc")})
            self.assertEqual(audio.read_bytes(), b"original audio")
            self.assertEqual(transcript.read_bytes(), b"original transcript")
