"""Regressões da calibração da Kick com replays interrompidos."""

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path
from threading import Event
from tempfile import TemporaryDirectory
from time import monotonic
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

import yaml

from src import pipeline
from src.crawler.models import Vod
from src.intelligence import chat_profiles, chat_radar, kick_chat
from src.intelligence.chat_radar import ChatProfile, summarize_chat
from src.utils.channel_identity import streamer_slug
from src.utils.config import AppConfig, CalibrationConfig, ChannelConfig, ChannelsConfig, read_yaml


def response(status: int, body: dict[str, object] | None = None, *, retry_after: str | None = None) -> Mock:
    return Mock(status_code=status, headers={"Retry-After": retry_after}, json=Mock(return_value=body))


class KickCalibrationTest(TestCase):
    def setUp(self) -> None:
        self.channel = ChannelConfig(
            name="Fixture", platform="kick", url="https://kick.com/fixture",
            active=True, clips_quota=1, calibrated=False,
        )
        self.slug = streamer_slug(self.channel)
        self.channels = ChannelsConfig(channels=[self.channel])
        self.config = read_yaml(Path("config.yaml"), AppConfig)
        self.config.calibration = CalibrationConfig()

    def vod(self, identifier: str = "first") -> Vod:
        return Vod(
            id=identifier, streamer_slug=self.slug, channel=self.channel.name, platform="kick",
            title="Fixture", url=f"https://kick.com/fixture/videos/{identifier}",
            duration_seconds=1000, date=date(2026, 11, 20),
            started_at=datetime(2026, 11, 20, tzinfo=UTC), platform_channel_id="1",
        )

    def page(self, offsets: list[int], cursor: str | None) -> Mock:
        start = self.vod().started_at
        assert start is not None
        messages = [
            {"id": str(offset), "created_at": datetime.fromtimestamp(
                start.timestamp() + offset, UTC,
            ).isoformat(), "content": "kkk"}
            for offset in offsets
        ]
        return response(200, {"data": {"messages": messages, "cursor": cursor}})

    @contextmanager
    def http(self, responses: list[Mock]) -> Iterator[tuple[MagicMock, MagicMock]]:
        session = MagicMock()
        session.get.side_effect = responses
        with patch.object(kick_chat.requests, "Session") as factory, patch.object(kick_chat, "sleep") as pauses:
            factory.return_value.__enter__.return_value = session
            yield session, pauses

    @contextmanager
    def workspace(self, vods: list[Vod]) -> Iterator[tuple[Path, MagicMock]]:
        with TemporaryDirectory(dir="temp", prefix="kick-calibration-test-") as folder:
            root = Path(folder)
            state = root / "state"
            state.mkdir()
            channels_file = root / "canais.yaml"
            channels_file.write_text(
                yaml.safe_dump(self.channels.model_dump(mode="json")), encoding="utf-8",
            )
            with ExitStack() as stack:
                stack.enter_context(patch.object(pipeline, "ROOT", root))
                stack.enter_context(patch.object(pipeline, "STATE_DIR", state))
                stack.enter_context(patch.object(chat_profiles, "PROFILES_DIR", root / "profiles"))
                stack.enter_context(patch.object(pipeline, "mark_calibrated", partial(
                    chat_profiles.mark_calibrated, path=channels_file, lock_path=state / "canais.lock",
                )))
                finder = stack.enter_context(patch.object(pipeline, "find_recent_vods", return_value=vods))
                yield channels_file, finder

    def partial_pages(self) -> list[Mock]:
        offsets = [window * 10 + second for window in range(90, 99) for second in range(1, 5)]
        return [
            self.page(offsets[16:], "page-2"), self.page(offsets[:16], "page-3"),
            response(429), response(429), response(429),
        ]

    def test_saves_partial_profile_without_counting_unread_windows(self) -> None:
        with self.workspace([self.vod(), self.vod("second")]) as (channels_file, finder):
            with self.http(self.partial_pages()) as (session, pauses):
                stats = pipeline.run_stage_two(self.config, self.channels, mine=False)
            profile = chat_profiles.load_profile(self.slug)
            assert profile is not None
            self.assertEqual(stats.deferred, 0)
            self.assertEqual(profile.source, "partial")
            self.assertEqual(profile.vod_ids, ["first"])
            self.assertEqual(profile.sample_windows, 9)
            self.assertAlmostEqual(profile.mean_messages, 32 / 9)
            self.assertTrue(read_yaml(channels_file, ChannelsConfig).channels[0].calibrated)
            finder.assert_called_once_with(self.channel, limit=3)
            self.assertEqual(session.get.call_count, 5)
            self.assertEqual([call.args[0] for call in pauses.call_args_list], [2, 0.5, 0.5, 2, 4])

    def test_429_without_data_saves_only_provisional_profile(self) -> None:
        with self.workspace([self.vod()]) as (channels_file, _):
            with self.http([response(429, retry_after="120")]) as (session, pauses):
                stats = pipeline.run_stage_two(self.config, self.channels, mine=False)
            profile = chat_profiles.load_profile(self.slug)
            assert profile is not None
            self.assertEqual(stats.deferred, 1)
            self.assertEqual((profile.source, profile.sample_windows, profile.vod_ids), ("fallback", 0, []))
            self.assertFalse(read_yaml(channels_file, ChannelsConfig).channels[0].calibrated)
            self.assertEqual(session.get.call_count, 1)
            self.assertEqual([call.args[0] for call in pauses.call_args_list], [2])

            with self.http([self.page([999], None)]):
                pipeline.run_stage_two(self.config, self.channels, mine=False)
            updated = chat_profiles.load_profile(self.slug)
            assert updated is not None
            self.assertEqual(updated.source, "observed")
            self.assertTrue(read_yaml(channels_file, ChannelsConfig).channels[0].calibrated)

    def test_partial_below_minimum_does_not_save_fallback_or_replace_profile(self) -> None:
        with self.workspace([self.vod()]) as (channels_file, _):
            for prior in (None, ChatProfile(
                streamer_slug=self.slug, vod_ids=["older"], sample_windows=8, mean_messages=2,
                stddev_messages=1, peak_threshold=5, reactions={},
            )):
                if prior:
                    chat_profiles.save_profile(prior)
                with self.http([self.page([901], "more"), response(429, retry_after="60")]):
                    stats = pipeline.run_stage_two(self.config, self.channels, mine=False)
                self.assertEqual(stats.deferred, 1)
                self.assertEqual(chat_profiles.load_profile(self.slug), prior)
                self.assertFalse(read_yaml(channels_file, ChannelsConfig).channels[0].calibrated)

    def test_provisional_profile_clears_calibrated_flag_when_saved_profile_is_absent(self) -> None:
        self.channels.channels[0].calibrated = True
        with self.workspace([self.vod()]) as (channels_file, _):
            with self.http([response(429, retry_after="60")]):
                stats = pipeline.run_stage_two(self.config, self.channels, mine=False)
            self.assertEqual(stats.deferred, 1)
            self.assertFalse(read_yaml(channels_file, ChannelsConfig).channels[0].calibrated)

    def test_mining_does_not_treat_partial_vod_as_finished(self) -> None:
        with self.http(self.partial_pages()), self.assertRaises(kick_chat.KickReplayRateLimited):
            summarize_chat(self.vod())

    def test_retries_can_recover_on_same_page(self) -> None:
        with self.http([response(429, retry_after="3"), response(429), self.page([991], None)]) as (_, pauses):
            summary = summarize_chat(self.vod())
        self.assertIsNone(summary.interruption)
        self.assertEqual(summary.message_count, 1)
        self.assertEqual([call.args[0] for call in pauses.call_args_list], [2, 3, 4])

    def test_calibration_reads_at_most_configured_vods(self) -> None:
        vods = [self.vod(str(number)) for number in range(5)]
        with self.workspace(vods):
            with self.http([self.page([991], None) for _ in range(3)]) as (session, pauses):
                stats = pipeline.run_stage_two(self.config, self.channels, mine=False)
            profile = chat_profiles.load_profile(self.slug)
            assert profile is not None
            self.assertEqual(stats.deferred, 0)
            self.assertEqual(profile.vod_ids, ["0", "1", "2"])
            self.assertEqual(session.get.call_count, 3)
            self.assertEqual([call.args[0] for call in pauses.call_args_list], [2, 2, 2])

    def test_page_limit_saves_a_partial_profile(self) -> None:
        pages = self.partial_pages()[:2]
        limits = kick_chat.ReplayLimits(seconds=30, pages=2)
        with self.workspace([self.vod()]) as (channels_file, _):
            with patch.object(chat_radar, "CALIBRATION_LIMITS", limits), self.http(pages) as (session, _):
                stats = pipeline.run_stage_two(self.config, self.channels, mine=False)
            profile = chat_profiles.load_profile(self.slug)
            assert profile is not None
            self.assertEqual(profile.source, "partial")
            self.assertEqual(profile.sample_windows, 9)
            self.assertTrue(read_yaml(channels_file, ChannelsConfig).channels[0].calibrated)
            self.assertEqual(stats.deferred, 0)
            self.assertEqual(session.get.call_count, 2)

    def test_unresponsive_request_does_not_block_vod(self) -> None:
        release = Event()

        def hang():
            release.wait(5)
            return self.page([], None)

        responses = iter([self.page([901], "next"), None])
        with (
            self.http([]) as (session, _),
            patch.object(kick_chat, "REQUEST_DEADLINE_SECONDS", 0.15),
            patch.object(kick_chat, "PROGRESS_SECONDS", 0.03),
            patch.object(kick_chat.logger, "info") as progress,
        ):
            session.get.side_effect = lambda *args, **kwargs: next(responses) or hang()
            started = monotonic()
            try:
                summary = summarize_chat(self.vod(), allow_partial=True)
            finally:
                release.set()
        self.assertLess(monotonic() - started, 2)
        self.assertIsInstance(summary.interruption, kick_chat.KickReplayLimitReached)
        self.assertEqual(summary.interruption.pages, 1)
        self.assertEqual(summary.message_count, 1)
        self.assertTrue(any("aguardando dados" in call.args[0] for call in progress.call_args_list))

    def test_vod_deadline_stops_an_unresponsive_reader(self) -> None:
        release = Event()

        def hang(*args):
            release.wait(5)
            yield []

        limits = kick_chat.ReplayLimits(seconds=0.15, pages=120)
        with patch.object(kick_chat, "_read_pages", side_effect=hang):
            started = monotonic()
            try:
                with self.assertRaisesRegex(kick_chat.KickReplayLimitReached, "limite de tempo"):
                    list(kick_chat.iter_kick_chat(self.vod(), limits=limits))
            finally:
                release.set()
        self.assertLess(monotonic() - started, 2)
