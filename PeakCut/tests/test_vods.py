"""The replay picker keeps only public, finished broadcasts and stays read-only."""

import json
import unittest
from unittest.mock import patch

from studio import vods


class VodPickerTest(unittest.TestCase):
    def test_canonical_channel_and_replay_links(self):
        self.assertEqual(vods._channel_path("kick", "kick.com/coringa/videos"), "/coringa")
        self.assertEqual(vods._channel_path("twitch", "https://m.twitch.tv/gaules"), "/gaules")
        self.assertEqual(vods._channel_path("youtube", "https://www.youtube.com/@canal/streams"), "/@canal")
        with self.assertRaises(ValueError):
            vods._channel_path("twitch", "https://twitch.tv.example/gaules")

        kick_id = "01a21ea6-8030-74b1-bef7-b9be91e8e241"
        kick = vods._entries("kick", "/coringa", [{"id": kick_id, "duration": 9857, "upload_date": "20261127"}])
        self.assertEqual(kick, [{"title": kick_id, "duration": 9857, "platform": "kick", "date": "2026-11-27",
                                 "url": f"https://kick.com/coringa/videos/{kick_id}"}])
        twitch = vods._entries("twitch", "/gaules", [{"id": "v2943873257", "duration": 800}])
        self.assertEqual(twitch[0]["url"], "https://www.twitch.tv/videos/2943873257")

    def test_removes_live_upcoming_private_and_duplicate_entries(self):
        common = {"title": "Episódio", "duration": 700}
        entries = [
            {**common, "id": "AAAAAAA0001", "live_status": "is_live"},
            {**common, "id": "AAAAAAA0002", "live_status": "is_upcoming"},
            {**common, "id": "AAAAAAA0003", "live_status": "post_live"},
            {**common, "id": "AAAAAAA0004", "availability": "private"},
            {**common, "id": "AAAAAAA0005", "live_status": "was_live"},
            {**common, "id": "AAAAAAA0005"},
            {**common, "id": "../AAAA00000"},
        ]
        youtube = vods._entries("youtube", "/@canal", entries)
        self.assertEqual([item["url"] for item in youtube], ["https://www.youtube.com/watch?v=AAAAAAA0005"])
        self.assertEqual(vods._entries("twitch", "/gaules", [{
            "id": "v100", "duration": 90, "thumbnail": "https://example.invalid/404_processing_320x180.png",
        }]), [])

    def test_failed_platform_does_not_hide_other_replays(self):
        def extract(command, timeout):
            self.assertIn("--flat-playlist", command)
            self.assertIn("--skip-download", command)
            self.assertEqual(timeout, vods.TIMEOUT)
            if "youtube:tab" in command:
                raise RuntimeError("Timeout")
            return json.dumps({"entries": [{"id": "v500", "title": "Replay", "duration": 7200}]})

        with patch("studio.vods.media.run", side_effect=extract):
            found = vods.recent({"youtube": "https://www.youtube.com/@canal", "twitch": "https://twitch.tv/alguem"})
        self.assertEqual(found["unavailable"], ["youtube"])
        self.assertEqual([item["title"] for item in found["items"]], ["Replay"])


if __name__ == "__main__":
    unittest.main()
