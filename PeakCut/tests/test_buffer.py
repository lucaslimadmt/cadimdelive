"""Exercise the Buffer queue with fake providers and no real uploads."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_data = tempfile.TemporaryDirectory(prefix="pc-buffer-test-")
os.environ["PEAKCUT_DATA"] = _data.name

from studio import accounts, buffer, ctx, posting


ACC = {"id": "buffer-test", "platform": "tiktok", "provider": "buffer", "name": "Streamer · Buffer",
       "buffer_key": "buffer-secret", "buffer_org": "org", "buffer_channel": "channel",
       "cloud_name": "video-test", "cloud_key": "cloud-key", "cloud_secret": "cloud-secret"}


class BufferApiTests(unittest.TestCase):
    def test_delete_requires_confirmation_for_the_requested_post(self):
        with patch.object(buffer, "_graph", return_value={
            "deletePost": {"__typename": "DeletePostSuccess", "id": "remote"}
        }) as graph:
            buffer.delete_post(ACC, "remote")
            graph.assert_called_once_with(ACC["buffer_key"], buffer.DELETE_POST, {"input": {"id": "remote"}})
            with self.assertRaises(buffer.BufferError):
                buffer.delete_post(ACC, "different")

    def test_create_sends_an_mp4_with_automatic_and_exact_scheduling(self):
        good = {"createPost": {"__typename": "PostActionSuccess", "post": {"id": "123", "status": "scheduled"}}}
        with patch.object(buffer, "_graph", return_value=good) as graph:
            buffer.create_post(ACC, "Título", "https://cdn.example/mp4", 1800000000)
        spec = graph.call_args.args[2]["input"]
        self.assertEqual(spec["schedulingType"], "automatic")
        self.assertEqual(spec["mode"], "customScheduled")
        self.assertEqual(buffer.timestamp(spec["dueAt"]), 1800000000)
        self.assertEqual(spec["assets"], [{"video": {"url": "https://cdn.example/mp4"}}])

    def test_counts_external_posts_even_without_due_time(self):
        edge = {"node": {"id": "external-post", "dueAt": None}}
        with patch.object(buffer, "_graph", return_value={"posts": {"edges": [edge]}}) as graph:
            self.assertEqual(buffer.queue(ACC), {"external-post": None})
        spec = graph.call_args.args[2]
        self.assertEqual(spec["first"], 10)
        self.assertEqual(spec["input"]["filter"]["status"], ["scheduled", "sending"])

    def test_http_and_graph_rate_limits_are_retryable(self):
        cases = [
            httpx.Response(429, headers={"Retry-After": "91"}),
            httpx.Response(200, json={"errors": [{"extensions": {"code": "RATE_LIMIT_EXCEEDED"}}]},
                           request=httpx.Request("POST", buffer.BUFFER_URL)),
        ]
        for res in cases:
            with self.subTest(status=res.status_code), patch.object(buffer.httpx, "post", return_value=res):
                with self.assertRaises(buffer.RetryLater) as err:
                    buffer.create_post(ACC, "title", "https://cdn.example/mp4", None)
                self.assertEqual(err.exception.delay, 91 if res.status_code == 429 else 60)
        with patch.object(buffer.httpx, "post", side_effect=httpx.ReadTimeout("secret request")):
            with self.assertRaises(buffer.Unconfirmed) as err:
                buffer.create_post(ACC, "title", "https://cdn.example/mp4", None)
            self.assertNotIn("secret request", str(err.exception))

    def test_settings_only_return_public_fields_and_isolate_users(self):
        channels = [{"id": "channel", "name": "Streamer", "organization": "org"}]
        with patch.object(buffer, "channels", return_value=channels), patch.object(buffer.Cloudinary, "check"):
            with ctx.as_user("buffer_owner"):
                result = accounts.connect_buffer("buffer-secret", "channel", "video-test", "cloud-key", "cloud-secret")
                self.assertEqual(result["provider"], "buffer")
                self.assertEqual(accounts.get(result["id"])["buffer_key"], "buffer-secret")
                self.assertEqual(accounts.list_accounts(), [result])
                self.assertNotIn("secret", json.dumps(result))
            with ctx.as_user("other_user"):
                self.assertIsNone(accounts.get(result["id"]))

    def test_cloudinary_declines_paid_plan(self):
        with patch.object(buffer.httpx, "get", return_value=httpx.Response(
            200, json={"plan": "Advanced", "credits": {"limit": 25, "usage": 0}},
            request=httpx.Request("GET", "https://api.cloudinary.com"),
        )):
            with self.assertRaises(buffer.BufferError):
                buffer.Cloudinary("test", "key", "secret").check()


class BufferQueueTests(unittest.TestCase):
    def setUp(self):
        context = ctx.as_user("queue-test")
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name) / "posts.json"
        self.job = {"id": "vod", "creator": "creator", "dir": self.temp.name,
                    "clips": [{"id": "clip", "status": "done", "file": "clip.mp4"}]}
        self.posts = []
        self.cloud = Mock()
        self.cloud.upload.return_value = "https://cdn.example/mp4"
        self.start_patch(posting, "_FILE", self.file)
        self.start_patch(posting, "_posts", self.posts)
        self.start_patch(posting, "_buffer_queue_at", {})
        self.start_patch(posting.jobs, "get", return_value=self.job)
        self.start_patch(posting.jobs, "save")
        self.start_patch(posting.creators, "get", return_value=posting.creators.DEFAULTS)
        self.start_patch(accounts, "get", return_value=ACC)
        self.start_patch(accounts, "settings", return_value={"paused": False})
        self.start_patch(buffer, "Cloudinary", return_value=self.cloud)
        self.used = self.start_patch(buffer, "queue", return_value={f"other-{i}": None for i in range(8)})
        self.send = self.start_patch(buffer, "create_post", side_effect=self.remote)
        self.status = self.start_patch(buffer, "remote_post")

    def start_patch(self, module, name, *args, **kwargs):
        change = patch.object(module, name, *args, **kwargs)
        self.addCleanup(change.stop)
        return change.start()

    def remote(self, account, caption, link, due):
        self.assertEqual(json.loads(self.file.read_text())[-1]["provider"], "buffer")
        if due is not None:
            from datetime import datetime, timezone
            due = datetime.fromtimestamp(due, timezone.utc).isoformat()
        return {"id": f"remote-{self.send.call_count}", "status": "scheduled", "dueAt": due}

    def enqueue(self, n):
        self.job["clips"] = [{"id": f"clip-{i}", "status": "done", "file": "clip.mp4"} for i in range(n)]
        for clip in self.job["clips"]:
            posting.enqueue(self.job, clip, [ACC["id"]])

    def test_only_fills_available_slots_and_resumes(self):
        self.enqueue(4)
        posting._buffer_account(self.posts, ACC)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual([p["buffer_state"] for p in self.posts], ["remote", "remote", "waiting", "waiting"])
        self.assertEqual(self.cloud.upload.call_count, 2)
        self.assertTrue(all(p["status"] != "posted" for p in self.posts))
        posting._buffer_account(self.posts, ACC)
        self.assertEqual(self.used.call_count, 1, "a full channel is not queried again immediately")
        posting._buffer_queue_at.clear()  # next expected vacancy
        self.used.return_value["remote-1"] = self.posts[0]["due_at"]
        self.used.return_value["remote-2"] = self.posts[1]["due_at"]
        self.used.return_value.pop("other-0")
        self.status.return_value = {"status": "scheduled"}
        posting._buffer_account(self.posts, ACC)
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(self.posts[-1]["buffer_state"], "waiting")
        self.assertGreaterEqual(self.posts[2]["due_at"] - self.posts[1]["due_at"], 45 * 60 - 1)

    def test_full_after_capacity_check_is_safe_and_reuses_media(self):
        self.enqueue(2)
        self.send.side_effect = buffer.QueueFull()
        posting._buffer_account(self.posts, ACC)
        self.assertEqual(self.send.call_count, 1)
        self.assertTrue(all(p["status"] == "scheduled" and p["buffer_state"] == "waiting" for p in self.posts))
        self.posts[0]["_buffer_retry_at"] = 0
        posting._buffer_queue_at.clear()
        self.send.side_effect = self.remote
        posting._buffer_account(self.posts, ACC)
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(self.cloud.upload.call_count, 2)

    def test_unconfirmed_request_is_not_sent_again_after_restart(self):
        self.enqueue(1)
        self.send.side_effect = buffer.Unconfirmed("Check the Buffer queue.")
        posting._buffer_account(self.posts, ACC)
        self.assertEqual(json.loads(self.file.read_text())[0]["buffer_state"], "unconfirmed")
        self.posts[:] = json.loads(self.file.read_text())
        posting._buffer_account(self.posts, ACC)
        self.assertEqual(self.send.call_count, 1)
        with self.assertRaises(ValueError):
            posting.retry(self.posts[0]["id"])

    def test_paused_and_completion_cleanup(self):
        self.enqueue(1)
        accounts.settings.return_value = {"paused": True}
        posting._buffer_account(self.posts, ACC)
        self.send.assert_not_called()
        posting.post_now(self.posts[0]["id"])
        posting._buffer_account(self.posts, ACC)
        self.assertIsNone(self.send.call_args.args[3])
        self.assertEqual(self.posts[0]["status"], "posting")
        self.posts[0]["_buffer_check_at"] = 0  # expected publication time arrived
        self.status.return_value = {"status": "sent"}
        posting._buffer_account(self.posts, ACC)
        self.assertEqual(self.posts[0]["status"], "posted")
        self.cloud.remove.assert_called_once()

    def test_spacing_accounts_for_external_posts(self):
        now = time.time()
        due = posting._buffer_time({"due_at": now - 20, "_buffer_gap": 300}, [now + 60, now + 500], now)
        self.assertEqual(due, now + 800)

    def test_cancel_removes_buffer_post_and_updates_clip(self):
        self.enqueue(1)
        posting._buffer_account(self.posts, ACC)
        post = self.posts[0]
        remote_id = post["remote_id"]
        self.status.return_value = {"status": "scheduled"}
        with patch.object(buffer, "delete_post") as delete:
            posting.cancel(post["id"])
            posting.cancel(post["id"])
            delete.assert_called_once_with(ACC, remote_id)
        self.assertEqual(post["status"], "cancelled")
        self.assertEqual(self.job["clips"][0]["posts"][post["id"]]["status"], "cancelled")

    def test_cancel_checks_publication_and_keeps_state_if_buffer_cannot_confirm(self):
        self.enqueue(1)
        posting._buffer_account(self.posts, ACC)
        post = self.posts[0]
        self.status.return_value = {"status": "scheduled"}
        with patch.object(buffer, "delete_post", side_effect=buffer.RetryLater("Try again.")) as delete:
            with self.assertRaisesRegex(ValueError, "Try again"):
                posting.cancel(post["id"])
            self.assertEqual(post["status"], "posting")
            self.status.return_value = {"status": "sent"}
            with self.assertRaisesRegex(ValueError, "already started"):
                posting.cancel(post["id"])
            delete.assert_called_once()
        self.assertEqual(post["status"], "posted")


if __name__ == "__main__":
    unittest.main()
