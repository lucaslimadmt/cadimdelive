"""Regressões da descoberta, seleção e coleta inicial da Dashboard."""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src.crawler import collection, inventory
from src.crawler.collection import CollectionQueue, QueueItem, plan_for
from src.crawler.models import Vod
from src.crawler.youtube_snapshot import finite_fragments
from src.ui.inventory import vod_duration_label
from src.utils.channel_identity import streamer_slug
from src.utils.config import ChannelConfig, ChannelsConfig, Platform
from src.utils.state_manager import ProcessedVod, StateManager
from yt_dlp.utils import DownloadError

NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)
KICK_ARCHIVE = "01a1f13a-c4f8-7f47-94e0-c0af58502e98"


def channel(platform: Platform) -> ChannelConfig:
    urls = {"kick": "https://kick.com/sample", "twitch": "https://www.twitch.tv/sample",
            "youtube": "https://www.youtube.com/@sample"}
    return ChannelConfig(name="Sample", platform=platform, url=urls[platform],
                         active=True, clips_quota=2, calibrated=False)


def vod(source: ChannelConfig, identifier: str, url: str) -> Vod:
    return Vod(id=identifier, streamer_slug=streamer_slug(source), channel=source.name,
               platform=source.platform, title="VOD de teste", url=url, duration_seconds=180,
               date=date(2026, 11, 20), started_at=NOW - timedelta(hours=2))


class InventoryTest(TestCase):
    def test_duration_label_keeps_full_hours_for_vods_and_lives(self) -> None:
        source = channel("kick")
        item = inventory._finished(vod(source, KICK_ARCHIVE, f"https://kick.com/sample/videos/{KICK_ARCHIVE}"), NOW)
        self.assertEqual(vod_duration_label(item.model_copy(update={"duration_seconds": 12 * 3600 + 25 * 60})),
                         "Duração · 12h 25min")
        self.assertEqual(vod_duration_label(item.model_copy(update={"kind": "live", "duration_seconds": 5 * 3600})),
                         "Tempo de live · 5h 00min")

    def test_prioritizes_live_only_if_it_is_more_recent(self) -> None:
        source = channel("kick")
        old = inventory._finished(vod(source, KICK_ARCHIVE, f"https://kick.com/sample/videos/{KICK_ARCHIVE}"), NOW)
        live = old.model_copy(update={"id": "123", "kind": "live", "started_at": NOW - timedelta(minutes=3)})
        self.assertEqual(inventory.newest_first([old, live]), [live, old])
        older_live = live.model_copy(update={"started_at": NOW - timedelta(hours=3)})
        self.assertEqual(inventory.newest_first([older_live, old]), [old, older_live])
        self.assertEqual(live.status(set()), "AO VIVO")
        self.assertEqual(old.status(set()), "NOVO VOD")

    def test_active_kick_archive_from_metadata(self) -> None:
        source = channel("kick")

        def archives(_channel, *, limit, on_live, include_chapters):
            on_live(KICK_ARCHIVE, {"timestamp": (NOW - timedelta(minutes=3)).timestamp(), "is_live": True,
                                  "chapters": [{"start_time": 0, "end_time": 100, "title": "GTA"}]})
            return []

        with (patch.object(inventory, "find_recent_vods", side_effect=archives),
              patch.object(inventory, "_probe", return_value={
                  "id": "123", "is_live": True, "title": "Kick", "release_timestamp": (NOW - timedelta(minutes=3)).timestamp(),
              })):
            result = inventory.inspect_source(source)
        item = result.items[0]
        self.assertEqual(item.kind, "live")
        self.assertEqual(item.archive_id, KICK_ARCHIVE)
        self.assertEqual(str(item.archive_url), f"https://kick.com/sample/videos/{KICK_ARCHIVE}")
        self.assertEqual(item.chapters[0].title, "GTA")
        self.assertEqual(item.status({("kick", KICK_ARCHIVE)}), "PROCESSADO")

    def test_live_twitch_requires_an_active_archive_url(self) -> None:
        source = channel("twitch")
        stream = {"id": "123", "is_live": True, "timestamp": (NOW - timedelta(minutes=10)).timestamp()}
        with (patch.object(inventory, "find_recent_vods", return_value=[]),
              patch.object(inventory, "_probe", side_effect=[
                  stream, {"url": "https://www.twitch.tv/videos/789"}, {"categories": ["GTA"]},
              ])):
            item = inventory.inspect_source(source).items[0]
        self.assertEqual(item.archive_id, "789")
        self.assertEqual(item.category, "GTA")
        with self.assertRaises(ValueError):
            plan_for(QueueItem(item=item.model_copy(update={"archive_id": None, "archive_url": None})))

    def test_offline_source_still_lists_archive(self) -> None:
        source = channel("youtube")
        entry = vod(source, "fixture", "https://www.youtube.com/watch?v=fixture")
        with (patch.object(inventory, "_probe", side_effect=DownloadError("Channel is not currently live")),
              patch.object(inventory, "find_recent_vods", return_value=[entry])):
            result = inventory.inspect_source(source)
        self.assertEqual(result.errors, [])
        self.assertEqual(result.items[0].status(set()), "NOVO VOD")

    def test_archive_params_and_frozen_live_ranges(self) -> None:
        for platform, identity, url in [
            ("youtube", "fixture", "https://www.youtube.com/watch?v=fixture"),
            ("twitch", "456", "https://www.twitch.tv/videos/456"),
            ("kick", KICK_ARCHIVE, f"https://kick.com/sample/videos/{KICK_ARCHIVE}"),
        ]:
            vod_item = inventory._finished(vod(channel(platform), identity, url), NOW)
            args = plan_for(QueueItem(item=vod_item)).yt_args()
            self.assertNotIn("--live-from-start", args)
            self.assertNotIn("--download-sections", args)
            self.assertIn("!is_live", args)
            live = vod_item.model_copy(update={"kind": "live", "archive_id": identity, "archive_url": vod_item.page_url})
            args = plan_for(QueueItem(item=live)).yt_args()
            self.assertEqual(args[args.index("--download-sections") + 1], "*0-180")
            self.assertEqual("--live-from-start" in args, platform in {"youtube", "twitch"})
            self.assertEqual(args[-1], url)

    def test_processed_state_is_created_and_checked_before_collection(self) -> None:
        source = channel("youtube")
        entry = vod(source, "fixture", "https://www.youtube.com/watch?v=fixture")
        item = inventory._finished(entry, NOW)
        with TemporaryDirectory(dir="temp") as directory:
            path = Path(directory) / "state" / "processed_vods.json"
            state = StateManager(path)
            self.assertEqual(state.processed_inventory(), set())
            self.assertTrue(path.is_file())
            state.mark_completed(ProcessedVod(vod=entry, outcome="no_peaks", clips_count=0))
            self.assertEqual(item.status(state.processed_inventory()), "PROCESSADO")
            config = ChannelsConfig(channels=[source])
            with (patch.object(collection, "StateManager", return_value=state),
                  patch.object(collection, "_collect", return_value=Path(directory)) as transfer):
                self.assertEqual(collection.collect_queue(CollectionQueue(items=[QueueItem(item=item)]), config,
                                                          eco_mode=True), 0)
                transfer.assert_not_called()
                collection.collect_queue(CollectionQueue(items=[QueueItem(item=item, force=True)]), config,
                                         eco_mode=True)
                transfer.assert_called_once()

    def test_youtube_fallback_never_requests_a_second_batch(self) -> None:
        def fragments():
            for index in range(3):
                yield {"url": f"https://example.invalid/file?sq={index}", "fragment_count": 3}
            raise AssertionError("O coletor consultou um lote futuro")

        short = list(finite_fragments(fragments(), end=9, target_duration=5))
        self.assertEqual(len(short), 2)
        self.assertEqual(len(list(finite_fragments(fragments(), end=40, target_duration=5))), 3)
