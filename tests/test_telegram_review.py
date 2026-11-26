from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from subprocess import CalledProcessError
from threading import Event
from unittest.mock import Mock, patch

import httpx
import pytest
from filelock import Timeout

from src.intelligence.curator import EDITORIAL_VERSION
from src.crawler.collection import CollectionQueue, QueueItem
from src.crawler.inventory import MediaItem, SourceInventory
from src.uploader import telegram_generation
from src.uploader.scheduler import ScheduleStats
from src.uploader.telegram_review import Callback, CallbackMessage, Chat, Delivery, Message, MessageId, TelegramError, TelegramReview
from src.utils.channel_identity import streamer_slug
from src.utils.config import ChannelsConfig, EnvironmentConfig, load_configuration
from test_consolidated_editorial import _ready, channel


def _reviewer(tmp_path, client):
    config = load_configuration()[0]
    config.publishing.platforms = ["youtube"]
    env = EnvironmentConfig(telegram_bot_token="fake-token", telegram_chat_id="12")
    reviewer = TelegramReview(config, ChannelsConfig(channels=[]), env, client, directory=tmp_path)
    reviewer.store = Mock(**{"records.return_value": {}})
    return reviewer


def test_feedback_only_from_configured_chat_and_current_render(tmp_path):
    with httpx.Client() as client:
        reviewer = _reviewer(tmp_path, client)
        reviewer._reply = Mock()
        clip = _ready(1, 90)
        reviewer.state.deliveries[15] = Delivery(clip_id="1", render_id=clip.metadata.render_id)
        message = Message(chat=Chat(id=13), text="/aprovar boa reação", reply_to_message=MessageId(message_id=15))
        reviewer._respond(message, {"1": clip})
        reviewer.store.review_clip.assert_not_called()

        reviewer._respond(message.model_copy(update={"chat": Chat(id=12), "text": "/aprovar"}), {"1": clip})
        reviewer.store.review_clip.assert_not_called()
        reviewer._respond(message.model_copy(update={"chat": Chat(id=12)}), {"1": clip})
        args, kwargs = reviewer.store.review_clip.call_args
        assert args == (clip, ["youtube"], "approved")
        assert kwargs["queue"] == "prioridade"
        assert kwargs["feedback"].observation == "boa reação"
        assert reviewer.state.publication_queue == ["1"]


def test_telegram_preview_has_three_review_buttons(tmp_path):
    with httpx.Client() as client:
        reviewer = _reviewer(tmp_path, client)
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"video")
        reviewer._api = Mock(return_value={"message_id": 10})
        assert reviewer._send_clip(replace(_ready(1, 90), media=media)) == 10

    markup = json.loads(reviewer._api.call_args.kwargs["data"]["reply_markup"])
    assert [button["text"] for button in markup["inline_keyboard"][0]] == ["Aprovar", "Reservar", "Rejeitar"]


def test_telegram_reserves_without_scheduling_and_reapproval_uses_next_available_slot(tmp_path):
    with httpx.Client() as client:
        reviewer = _reviewer(tmp_path, client)
        reviewer._api = Mock()
        clip = _ready(1, 90)
        catalog = {"1": clip}
        reviewer.state.deliveries[15] = Delivery(clip_id="1", render_id=clip.metadata.render_id)
        callback = Callback(id="btn", data="reserve", message=CallbackMessage(message_id=15, chat=Chat(id=12)))

        reviewer._respond_callback(callback, catalog)
        assert reviewer.store.review_clip.call_args.kwargs["queue"] == "estoque_reserva"
        assert not reviewer.state.publication_queue

        reserved = clip.record("youtube", "approved", queue="estoque_reserva")
        reviewer.store.records.return_value = {reserved.key: reserved}
        approval = callback.model_copy(update={"data": "approve"})
        reviewer._respond_callback(approval, catalog)
        reviewer._respond_callback(approval, catalog)
        assert reviewer.store.review_clip.call_count == 2
        assert reviewer.store.review_clip.call_args.kwargs["queue"] == "prioridade"
        assert reviewer.store.review_clip.call_args.kwargs["feedback"] is None
        assert type(reviewer.state).model_validate_json(reviewer.path.read_bytes()).publication_queue == ["1"]

        reviewer._reply = Mock()
        with patch("src.uploader.telegram_review._schedule_approved_clip", return_value=ScheduleStats(scheduled=1)) as schedule:
            try:
                reviewer._advance_publication(catalog)
                reviewer._publication.result(timeout=5)
                reviewer._advance_publication(catalog)
            finally:
                reviewer.close()
        schedule.assert_called_once_with("1")
        assert "Agendamentos confirmados: 1" in reviewer._reply.call_args.args[0]
        assert not reviewer.state.publication_queue


def test_telegram_replays_approval_after_scheduler_releases_lock_and_bot_restarts(tmp_path):
    with httpx.Client() as client:
        reviewer = _reviewer(tmp_path, client)
        clip = _ready(1, 90)
        catalog = {"1": clip}
        reviewer.state.deliveries[15] = Delivery(clip_id="1", render_id=clip.metadata.render_id)
        reviewer.store.review_clip.side_effect = Timeout("scheduler_run.lock")
        reviewer._api = Mock()
        reviewer._reply = Mock()
        callback = Callback(id="btn", data="approve", message=CallbackMessage(message_id=15, chat=Chat(id=12)))
        reviewer._respond_callback(callback, catalog)
        reviewer._respond_callback(callback, catalog)
        reviewer.store.review_clip.assert_called_once()
        assert not reviewer.state.publication_queue
        assert "automaticamente" in reviewer._reply.call_args_list[0].args[0]

        restored = _reviewer(tmp_path, client)
        restored.state = type(restored.state).model_validate_json(reviewer.path.read_bytes())
        assert restored.state.pending_decisions["1"].render_id == clip.metadata.render_id
        restored._api = Mock(return_value=[])
        restored._reply = Mock()
        restored._catalog = Mock(return_value=catalog)
        with patch("src.uploader.telegram_review._schedule_approved_clip", return_value=ScheduleStats(scheduled=1)) as schedule:
            try:
                restored.poll()
                assert not restored.state.pending_decisions
                assert restored.state.publication_queue == ["1"]
                restored._publication.result(timeout=5)
                restored.poll()
            finally:
                restored.close()
        restored.store.review_clip.assert_called_once()
        schedule.assert_called_once_with("1")
        assert not restored.state.publication_queue


def test_persisted_delivery_avoids_resending_a_review_after_restart(tmp_path):
    with httpx.Client() as client:
        reviewer = _reviewer(tmp_path, client)
        clip = _ready(2, 90)
        clip.metadata.editorial_version = EDITORIAL_VERSION
        reviewer.state.started_at = clip.metadata.rendered_at - timedelta(seconds=1)
        reviewer._catalog = Mock(return_value={"2": clip})
        reviewer._api = Mock(return_value=[])
        reviewer._send_clip = Mock(return_value=30)
        reviewer.poll()
        reviewer.close()
        reviewer._send_clip.assert_called_once_with(clip)

        restarted = _reviewer(tmp_path, client)
        restarted.state = type(restarted.state).model_validate_json(reviewer.path.read_bytes())
        restarted._catalog = reviewer._catalog
        restarted._api = Mock(return_value=[])
        restarted._send_clip = Mock()
        restarted.poll()
        restarted.close()
        restarted._send_clip.assert_not_called()


def test_startup_validates_bot_and_chat_without_sending_messages(tmp_path):
    requests = []

    def handle(request):
        method = request.url.path.rsplit("/", 1)[-1]
        requests.append(method)
        return httpx.Response(200, json={"ok": True, "result": {"id": 12}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        reviewer = _reviewer(tmp_path, client)
        reviewer.poll = Mock(side_effect=KeyboardInterrupt)
        with pytest.raises(KeyboardInterrupt):
            reviewer.run()
        assert reviewer.path.is_file()
    assert requests == ["getMe", "getChat"]


def test_startup_with_inaccessible_chat_preserves_the_checkpoint(tmp_path):
    with httpx.Client() as client:
        reviewer = _reviewer(tmp_path, client)
        reviewer._api = Mock(side_effect=[{"id": 10}, TelegramError("getChat retornou HTTP 400.")])
        with pytest.raises(TelegramError, match="getChat"):
            reviewer.run()
        assert not reviewer.path.exists()


def test_panel_starts_configured_worker_without_a_pipeline_job():
    from streamlit.testing.v1 import AppTest

    worker = Mock(**{"running.side_effect": [False, False, True]})
    with patch("src.ui.telegram.telegram_worker", return_value=worker):
        app = AppTest.from_string("from src.ui.telegram import show_telegram\nshow_telegram(True)").run()
        app.button[0].click().run()
    assert not app.exception
    worker.start.assert_called_once_with()
    assert app.button[0].disabled


def test_telegram_buttons_save_written_rejection_and_leave_other_chats_untouched(tmp_path):
    with httpx.Client() as client:
        reviewer = _reviewer(tmp_path, client)
        clip = _ready(1, 90)
        catalog = {"1": clip}
        reviewer._api = Mock(return_value={"message_id": 20})
        reviewer.state.deliveries[15] = Delivery(clip_id="1", render_id=clip.metadata.render_id)
        callback = Callback(id="btn", data="reject", message=CallbackMessage(message_id=15, chat=Chat(id=10)))
        reviewer._respond_callback(callback, catalog)
        reviewer._api.assert_not_called()

        callback.message.chat.id = 12
        reviewer._respond_callback(callback, catalog)
        assert reviewer.state.rejection_prompts == {20: 15}
        reviewer.store.review_clip.assert_not_called()
        reviewer._respond(Message(chat=Chat(id=12), text="A fala termina no meio.",
                                  reply_to_message=MessageId(message_id=20)), catalog)
        args, kwargs = reviewer.store.review_clip.call_args
        assert args == (clip, ["youtube", "tiktok"], "discarded")
        assert kwargs["feedback"].observation == "A fala termina no meio."


def test_pending_command_can_deliver_an_existing_render(tmp_path):
    with httpx.Client() as client:
        reviewer = _reviewer(tmp_path, client)
        clip = _ready(1, 90)
        reviewer.state.started_at = clip.metadata.rendered_at + timedelta(seconds=10)
        reviewer._catalog = Mock(return_value={"1": clip})
        reviewer._send_clip = Mock(return_value=35)
        reviewer._api = Mock(side_effect=[
            [{"update_id": 80, "message": {"chat": {"id": 12}, "text": "/pendentes"}}], {"message_id": 34}, [],
        ])
        reviewer.poll()
        reviewer.close()
        reviewer._send_clip.assert_called_once_with(clip)
        assert reviewer.state.offset == 81
        assert reviewer.state.deliveries[35].render_id == clip.metadata.render_id
        assert reviewer.state.previews_requested == 0


def test_pending_command_still_replies_while_upload_is_in_progress(tmp_path):
    release = Event()

    def send_clip(_clip):
        assert release.wait(10)
        return 35

    with httpx.Client() as client:
        reviewer = _reviewer(tmp_path, client)
        clip = _ready(1, 90)
        reviewer._catalog = Mock(return_value={"1": clip})
        reviewer._send_clip = Mock(side_effect=send_clip)
        reviewer._reply = Mock()
        reviewer._api = Mock(side_effect=[
            [{"update_id": index, "message": {"chat": {"id": 12}, "text": "/pendentes"}}]
            for index in (80, 81, 82)
        ])
        try:
            reviewer.poll()
            reviewer.poll()
            assert reviewer.state.offset == 82
            assert not reviewer.state.deliveries
            assert [call.args[0] for call in reviewer._reply.call_args_list] == [
                "Vou enviar 1 prévia(s). Você pode continuar usando o bot.",
                "Ainda tenho 1 prévia(s) deste pedido na fila.",
            ]
        finally:
            release.set()
            reviewer.close()
        reviewer._send_clip.assert_called_once_with(clip)

        reviewer.poll()
        assert reviewer.state.offset == 83
        assert reviewer._reply.call_args.args[0].startswith("Nenhuma prévia nova na fila.")


def test_cloud_discovers_only_pending_finished_vods_and_restores_partial_batches(tmp_path):
    source = channel("kick")
    slug = streamer_slug(source)
    now = datetime.now(UTC)
    live, processed, fresh, older = [
        MediaItem(id=name, title=name, streamer_slug=slug, platform="kick", kind=kind,
                  page_url=f"https://kick.com/sample/videos/{name}", observed_at=now,
                  started_at=now - timedelta(days=index), duration_seconds=7200)
        for index, (name, kind) in enumerate([("live", "live"), ("done", "vod"), ("new", "vod"), ("old", "vod")])
    ]
    inventory = SourceInventory(streamer_slug=slug, items=[older, fresh, live, processed])
    with (patch.object(telegram_generation, "inspect_channels", return_value={slug: inventory}),
          patch.object(telegram_generation, "StateManager") as state):
        state.return_value.processed_inventory.return_value = {("kick", processed.id)}
        queue, missing, pending = telegram_generation.recent_vods([source])
    assert queue is not None and [item.item.id for item in queue.items] == [fresh.id]
    assert not missing and not pending

    worker = telegram_generation.TelegramGeneration(tmp_path, ChannelsConfig(channels=[source]), ready=True)
    try:
        assert "recebido" in worker.submit([1])
        assert "andamento" in worker.submit([1])
        batch = worker.load()
        assert batch is not None
        batch.queue = CollectionQueue(items=[QueueItem(item=fresh), QueueItem(item=older)])
        worker._save(batch)
        with patch.object(telegram_generation, "run_bounded", side_effect=[b"", CalledProcessError(1, "pipeline")]):
            worker._run(batch)
        partial = worker.load()
        assert partial is not None and partial.status == "incomplete"
        assert partial.completed == {fresh.key}
        assert "voltou" in worker.resume()
        restored = worker.load()
        assert restored is not None and restored.attempt == 2
        with patch.object(telegram_generation, "run_bounded", return_value=b"") as run:
            worker._run(restored)
        run.assert_called_once()
        assert worker.load().completed == {fresh.key, older.key}
        assert worker.load().status == "complete"
    finally:
        worker.close()
