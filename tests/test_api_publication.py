from contextlib import nullcontext
from datetime import UTC, datetime, time, timedelta
from hashlib import sha256
import json
from unittest.mock import Mock, patch

import httplib2
import httpx
import pytest
from google.oauth2.credentials import Credentials

from src.crawler.curation_media import MediaTools, probe_media
from src.crawler.models import Chapter
from src.uploader import buffer_api, cloudinary_host, scheduler
from src.uploader.publication import (
    PlatformUnavailable, PublicationReceipt, UploadError, UploadRejected, UploadUnconfirmed,
)
from src.uploader.schedule import PUBLICATION_TIMEZONE, same_day_slot
from src.uploader.telegram_review import notify_publication
from src.uploader.youtube_api import YouTubePublisher, _service
from src.utils.config import EnvironmentConfig, load_configuration
from src.utils.processes import run_bounded
from test_consolidated_editorial import _ready


def _buffer_env():
    return EnvironmentConfig(buffer_api_key="token-falso", buffer_tiktok_channel_id="tiktok-id",
                             r2_account_id="a" * 32, r2_access_key_id="fake-access",
                             r2_secret_access_key="fake-secret", r2_bucket="cadim-test",
                             r2_public_url="https://videos.example.com")


def _future():
    return (datetime.now(UTC) + timedelta(hours=1)).replace(microsecond=0)


def test_youtube_upload_uses_existing_authorization_and_verifies_slot(tmp_path):
    clip = _ready(1, 93)
    service, begin = Mock(), Mock()
    slot = _future()
    request = service.videos.return_value.insert.return_value
    request.next_chunk.side_effect = [(Mock(), None), (None, {
        "id": "video_id", "status": {"publishAt": slot.isoformat(), "privacyStatus": "private"},
    })]
    client = YouTubePublisher(False, directory=tmp_path)
    with (patch.object(client, "check") as check,
          patch.object(client, "_session", return_value=nullcontext(service)),
          patch("src.uploader.youtube_api.MediaFileUpload") as media,
          patch("src.uploader.youtube_api.InstalledAppFlow") as oauth):
        assert client.upload(clip, slot, begin) == PublicationReceipt("youtube_api", "video_id", "https://youtu.be/video_id")
    oauth.assert_not_called()
    check.assert_called_once_with()
    begin.assert_called_once_with()
    assert media.call_args.kwargs["resumable"]
    body = service.videos.return_value.insert.call_args.kwargs["body"]
    assert body["status"] == {"privacyStatus": "private", "publishAt": slot.isoformat(),
                              "selfDeclaredMadeForKids": False}
    assert clip.publication_title == body["snippet"]["title"]


def test_youtube_missing_connection_leaves_transfer_unstarted(tmp_path):
    client = YouTubePublisher(False, directory=tmp_path)
    begin = Mock()
    with pytest.raises(PlatformUnavailable, match="Conectar YouTube"):
        client.upload(_ready(1, 90), _future(), begin)
    begin.assert_not_called()


def test_youtube_api_requires_shortened_media_before_transfer(tmp_path):
    clip = _ready(1, 93)
    clip.metadata.media.duration = 66
    begin = Mock()
    client = YouTubePublisher(False, directory=tmp_path)
    with pytest.raises(UploadError, match="60 segundos"):
        client.upload(clip, _future(), begin)
    begin.assert_not_called()


def test_youtube_308_without_location_continues_upload(tmp_path):
    original = _ready(1, 90)
    media = tmp_path / "fixture.mp4"
    media.write_bytes(b"x" * (8 * 1024 * 1024 + 40))
    clip = scheduler.ReadyClip(media, original.metadata.model_copy(update={"title": "Ataque surpresa de tigre no GTA RP"}))
    slot = _future()
    publisher = YouTubePublisher(False, directory=tmp_path)
    holder = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=fixture"
    with (_service(Credentials(token="test-token")) as service,
          patch.object(publisher, "check"),
          patch.object(publisher, "_session", return_value=nullcontext(service)),
          patch.object(httplib2.Http, "_conn_request", side_effect=[
              (httplib2.Response({"status": "200", "location": holder}), b""),
              (httplib2.Response({"status": "308", "range": "bytes=0-8388607"}), b""),
              (httplib2.Response({"status": "201"}), json.dumps({
                  "id": "video_id", "status": {"publishAt": slot.isoformat(), "privacyStatus": "private"},
              }).encode()),
          ]) as request):
        assert publisher.upload(clip, slot, Mock()).remote_id == "video_id"
    assert [call.args[2] for call in request.call_args_list] == ["POST", "PUT", "PUT"]
    assert json.loads(request.call_args_list[0].args[3])["snippet"]["title"] == "Sample — Ataque surpresa de tigre"
    assert request.call_args_list[2].args[4]["content-range"] == "bytes 8388608-8388647/8388648"


def test_publication_title_corrects_game_from_vod_and_respects_streamer_alias():
    original = _ready(1, 90)
    vod = original.metadata.source.vod.model_copy(update={"channel": "Stag", "category": "Grand Theft Auto VI (GTA)"})
    source = original.metadata.source.model_copy(update={"vod": vod})
    metadata = original.metadata.model_copy(update={
        "title": "Ataque surpresa de tigre no GTA RP", "source": source, "phase": "Gameplay",
    })
    clip = scheduler.ReadyClip(original.media, metadata, publication_name="Allan Stag")
    assert clip.publication_title == "Allan Stag — Ataque surpresa de tigre | GTA 6"
    assert clip.record("youtube", "approved").title == clip.record("tiktok", "approved").title == clip.publication_title

    metadata.title = "GTA RP: Stag foi atacado por um tigre"
    assert clip.publication_title == "Allan Stag foi atacado por um tigre | GTA 6"
    metadata.phase = "IRL"
    assert clip.publication_title == "Allan Stag foi atacado por um tigre"


def test_publication_title_uses_clip_chapter_and_preserves_game_within_limit():
    clip = _ready(2, 90)
    clip.metadata.source.vod.category = "Grand Theft Auto VI (GTA)"
    clip.metadata.source.vod.chapters = [
        Chapter(start_time=90, end_time=105, title="Bate-papo", category="Just Chatting"),
        Chapter(start_time=105, end_time=180, title="Na ilha", category="Fortnite"),
    ]
    clip.metadata.title = "Uma reviravolta completamente inesperada durante a partida mudou todo o rumo da história naquele momento"
    assert clip.publication_title.endswith(" | Fortnite")
    assert len(clip.publication_title) <= 100
    clip.metadata.source.vod.chapters[1].category = "Just Chatting"
    assert " | " not in clip.publication_title
    clip.metadata.title = "Uma reviravolta no GTA 6"
    assert clip.publication_title.endswith("no GTA 6")


def test_tiktok_description_prioritizes_streamer_game_and_tags():
    from src.uploader.publication import description_for

    clip = _ready(1, 90)
    clip.metadata.source.vod.category = "Grand Theft Auto VI (GTA)"
    clip.metadata.title = "Na live: Entrou de moto na oficina"
    vod_url = str(clip.metadata.source.vod.url)
    clip.metadata.caption = f"Entrou de moto na oficina #aleatoria #CadimDeLive #mais\nVOD original: {vod_url}"
    clip = scheduler.ReadyClip(clip.media, clip.metadata, publication_name="Allan Stag")
    text = description_for(clip, platform="tiktok")
    assert "Allan Stag · GTA 6" in text
    assert "#AllanStag #GTA6 #CadimDeLive #Cortes #FYP" in text
    assert text.count("#") == 5 and "Na live" not in clip.publication_title
    assert vod_url not in text and "VOD original:" not in text
    clip.metadata.phase = "IRL"
    assert "#GTA6" not in description_for(clip, platform="tiktok")


def test_youtube_rejects_truncation_instead_of_sending_first_minute():
    from src.uploader import short_media

    config = load_configuration()[0]
    clip = _ready(1, 90)
    clip.metadata.media.duration = 180
    with patch.object(short_media.MediaTools, "resolve") as tools:
        with pytest.raises(UploadError, match="desfecho"):
            with short_media.youtube_media(clip, config):
                pytest.fail("A versão incompleta não pode ser enviada")
    tools.assert_not_called()


@pytest.mark.parametrize(("remote", "local"), [("sent", "published"), ("error", "uncertain"), ("scheduled", "scheduled")])
def test_verify_buffer_updates_an_existing_post_without_resending(tmp_path, remote, local):
    store = scheduler.UploadStore(tmp_path / "uploads.json")
    record = _ready(8, 90).record("tiktok", "scheduled", _future()).model_copy(update={
        "provider": "buffer", "remote_id": "buffer-id",
    })
    store.save(record, expected=None)
    with (patch.object(scheduler, "UPLOAD_LOCK", tmp_path / "scheduler.lock"),
          patch.object(buffer_api.BufferPublisher, "remote_status", return_value=remote) as status):
        store.refresh_buffer_attempt(record, _buffer_env())
    status.assert_called_once_with("buffer-id")
    updated = store.records()[record.key]
    assert updated.status == local and updated.remote_id == record.remote_id


def test_youtube_thumbnail_waits_for_processing_and_uses_same_video(tmp_path):
    service = Mock()
    service.videos.return_value.list.return_value.execute.side_effect = [
        {"items": [{"id": "clip", "processingDetails": {"processingStatus": "processing"}}]},
        {"items": [{"id": "clip", "processingDetails": {"processingStatus": "succeeded"}}]},
    ]
    setter = service.thumbnails.return_value.set
    setter.return_value.execute.return_value = {"items": [{"shortsAspectRatio": {"width": 720}}]}
    publisher = YouTubePublisher(False, directory=tmp_path)
    path = tmp_path / "clip.mp4"
    with (patch.object(publisher, "_session", return_value=nullcontext(service)),
          patch("src.uploader.youtube_api.short_thumbnail", return_value=b"test") as frame):
        assert not publisher.apply_thumbnail("clip", path, None)
        frame.assert_not_called()
        setter.assert_not_called()
        assert publisher.apply_thumbnail("clip", path, None)
    assert setter.call_args.kwargs["videoId"] == "clip"
    frame.assert_called_once_with(path, None)


def test_thumbnail_sync_keeps_pending_then_marks_applied_without_upload(tmp_path):
    clip = _ready(8, 88)
    config = load_configuration()[0]
    store = scheduler.UploadStore(tmp_path / "uploads.json")
    record = clip.record("youtube", "scheduled", _future()).model_copy(update={
        "provider": "youtube_api", "remote_id": "native_id", "thumbnail_status": "pending",
    })
    store.save(record, expected=None)
    with patch("src.uploader.youtube_api.YouTubePublisher") as youtube:
        youtube.return_value.apply_thumbnail.side_effect = [False, True]
        scheduler._sync_youtube_thumbnails(store, [clip], config, wait=False)
        assert store.records()[record.key].thumbnail_status == "pending"
        scheduler._sync_youtube_thumbnails(store, [clip], config, wait=False)
        assert store.records()[record.key].thumbnail_status == "applied"
    youtube.return_value.upload.assert_not_called()


def test_thumbnail_wait_covers_late_youtube_processing(tmp_path):
    clip = _ready(8, 88)
    config = load_configuration()[0]
    store = scheduler.UploadStore(tmp_path / "uploads.json")
    record = clip.record("youtube", "scheduled", _future()).model_copy(update={
        "provider": "youtube_api", "remote_id": "native_id", "remote_channel_id": "channel",
        "thumbnail_status": "pending",
    })
    store.save(record, expected=None)
    elapsed = 0

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    with (patch.object(scheduler, "sleep", side_effect=advance),
          patch.object(scheduler, "monotonic", side_effect=lambda: elapsed),
          patch("src.uploader.youtube_api.YouTubePublisher") as youtube):
        youtube.return_value.apply_thumbnail.side_effect = lambda *args, **kwargs: elapsed >= 90
        scheduler._sync_youtube_thumbnails(store, [clip], config, wait=True)
    assert 90 <= elapsed <= 120
    assert store.records()[record.key].thumbnail_status == "applied"
    assert youtube.return_value.apply_thumbnail.call_args.kwargs == {"expected_channel": "channel"}


def test_clip_thumbnail_button_operation_leaves_other_pending_clips_alone(tmp_path):
    config = load_configuration()[0]
    store = scheduler.UploadStore(tmp_path / "uploads.json")
    first, second = _ready(8, 88), _ready(9, 88)
    record = first.record("youtube", "scheduled", _future()).model_copy(update={
        "provider": "youtube_api", "remote_id": "first", "remote_channel_id": "channel",
        "thumbnail_status": "pending",
    })
    other = second.record("youtube", "scheduled", _future() + timedelta(hours=1)).model_copy(update={
        "provider": "youtube_api", "remote_id": "second", "thumbnail_status": "pending",
    })
    store.save(record, expected=None)
    store.save(other, expected=None)
    with (patch.object(scheduler, "UPLOAD_LOCK", tmp_path / "dispatch.lock"),
          patch("src.uploader.youtube_api.YouTubePublisher") as youtube):
        youtube.return_value.apply_thumbnail.side_effect = [False, True]
        assert not scheduler.sync_clip_thumbnail(store, record, first, config)
        assert store.records()[record.key].thumbnail_status == "pending"
        assert scheduler.sync_clip_thumbnail(store, record, first, config)
        assert {call.args[0] for call in youtube.return_value.apply_thumbnail.call_args_list} == {"first"}
        youtube.return_value.upload.assert_not_called()
    assert store.records()[record.key].thumbnail_status == "applied"
    assert store.records()[other.key] == other


def test_manual_retry_clears_the_previous_remote_attempt(tmp_path):
    clip = _ready(8, 88)
    store = scheduler.UploadStore(tmp_path / "uploads.json")
    attempt = clip.record("youtube", "uncertain", _future()).model_copy(update={
        "provider": "youtube_api", "remote_id": "previous", "remote_url": "https://youtu.be/previous",
        "thumbnail_status": "pending",
    })
    store.save(attempt, expected=None)
    with patch.object(scheduler, "UPLOAD_LOCK", tmp_path / "dispatch.lock"):
        store.review_action(attempt.key, "retry")
    record = store.records()[attempt.key]
    assert record.status == "approved" and record.render_id == attempt.render_id
    assert (record.slot, record.remote_id, record.remote_url, record.provider, record.thumbnail_status) == (None,) * 5


@pytest.mark.parametrize(("visible", "publish_at", "can_retry"), [
    (None, None, True), ("private", None, True),
    ("private", "2026-11-22T00:00:00Z", False), ("public", None, False), ("unlisted", None, False),
])
@pytest.mark.parametrize("local_status", ["uncertain", "scheduled"])
def test_recovery_verifies_known_youtube_attempt(tmp_path, visible, publish_at, can_retry, local_status):
    clip = _ready(8, 88)
    store = scheduler.UploadStore(tmp_path / "uploads.json")
    attempt = clip.record("youtube", local_status, _future(), queue="estoque_reserva").model_copy(update={
        "provider": "youtube_api", "remote_id": "previous", "remote_channel_id": "channel",
    })
    store.save(attempt, expected=None)
    service = Mock()
    service.channels.return_value.list.return_value.execute.return_value = {"items": [{"id": "channel"}]}
    response = [{"id": "previous", "snippet": {"channelId": "channel"},
                 "status": {"privacyStatus": visible, "publishAt": publish_at}}] if visible else []
    service.videos.return_value.list.return_value.execute.return_value = {"items": response}
    with (patch.object(scheduler, "UPLOAD_LOCK", tmp_path / "dispatch.lock"),
          patch.object(YouTubePublisher, "_session", return_value=nullcontext(service))):
        if can_retry:
            store.recover_transfer(attempt)
        else:
            with pytest.raises(UploadError, match="agendado ou visível"):
                store.recover_transfer(attempt)
    record = store.records()[attempt.key]
    assert record.status == ("approved" if can_retry else local_status)
    assert record.queue == "estoque_reserva"


def test_recovery_refuses_to_clear_new_state_with_old_confirmation(tmp_path):
    store = scheduler.UploadStore(tmp_path / "uploads.json")
    attempt = _ready(8, 88).record("tiktok", "uncertain", _future())
    store.save(attempt, expected=None)
    with pytest.raises(ValueError, match="Confirme primeiro"):
        store.recover_transfer(attempt)
    newer = attempt.model_copy(update={"remote_id": "outro-envio"})
    store.save(newer, expected="uncertain")
    with patch.object(scheduler, "UPLOAD_LOCK", tmp_path / "dispatch.lock"):
        with pytest.raises(ValueError, match="mudou durante"):
            store.recover_transfer(attempt, studio_checked=True)
    assert store.records()[attempt.key] == newer


@pytest.mark.parametrize(("remote_status", "expected_status"), [
    (None, "approved"),
    ({"privacyStatus": "private", "publishAt": "2026-11-22T01:30:00Z"}, "scheduled"),
    ({"privacyStatus": "public"}, "published"),
    ({"privacyStatus": "private"}, "uncertain"),
])
def test_refresh_youtube_attempt_updates_card_without_reposting(tmp_path, remote_status, expected_status):
    store = scheduler.UploadStore(tmp_path / "uploads.json")
    clip = _ready(8, 88)
    attempt = clip.record("youtube", "scheduled", _future(), queue="estoque_reserva").model_copy(update={
        "provider": "youtube_api", "remote_id": "previous", "remote_channel_id": "channel",
        "thumbnail_status": "applied",
    })
    store.save(attempt, expected=None)
    response = {"status": remote_status} if remote_status is not None else None
    with (patch.object(scheduler, "UPLOAD_LOCK", tmp_path / "dispatch.lock"),
          patch.object(YouTubePublisher, "find_channel_video", return_value=response) as lookup,
          patch.object(YouTubePublisher, "upload") as upload):
        store.refresh_youtube_attempt(attempt)
    lookup.assert_called_once_with("previous", "channel")
    upload.assert_not_called()
    record = store.records()[attempt.key]
    assert record.status == expected_status
    assert record.queue == attempt.queue and record.render_id == attempt.render_id
    if expected_status == "approved":
        assert record.slot is None and record.remote_id is None and record.thumbnail_status is None
    elif expected_status == "scheduled":
        assert record.slot == datetime.fromisoformat("2026-11-22T01:30:00Z")
    else:
        assert record.remote_id == attempt.remote_id and record.slot == attempt.slot


def test_refresh_youtube_attempt_keeps_reservation_on_failure_or_account_mismatch(tmp_path):
    store = scheduler.UploadStore(tmp_path / "uploads.json")
    attempt = _ready(8, 88).record("youtube", "scheduled", _future()).model_copy(update={
        "provider": "youtube_api", "remote_id": "previous", "remote_channel_id": "old-channel",
    })
    store.save(attempt, expected=None)
    service = Mock()
    service.channels.return_value.list.return_value.execute.return_value = {"items": [{"id": "different-channel"}]}
    with patch.object(YouTubePublisher, "_session", return_value=nullcontext(service)):
        with pytest.raises(UploadError, match="canal vinculado é diferente"):
            store.refresh_youtube_attempt(attempt)
    service.videos.assert_not_called()
    with patch.object(YouTubePublisher, "find_channel_video", side_effect=UploadError("API indisponível")):
        with pytest.raises(UploadError, match="API indisponível"):
            store.refresh_youtube_attempt(attempt)
    assert store.records()[attempt.key] == attempt


def test_scheduled_card_verifies_removed_youtube_video_with_one_click(tmp_path):
    from streamlit.testing.v1 import AppTest

    store = scheduler.UploadStore(tmp_path / "uploads.json")
    attempt = _ready(8, 88).record("youtube", "scheduled", _future()).model_copy(update={
        "provider": "youtube_api", "remote_id": "previous", "remote_channel_id": "channel",
    })
    store.save(attempt, expected=None)
    script = (
        "from pathlib import Path\n"
        "from src.ui.painel import _refresh_youtube_card\n"
        "from src.uploader.scheduler import UploadStore\n"
        f"store = UploadStore(Path({str(store.path)!r}))\n"
        "for record in store.records().values():\n"
        "    if record.status == 'scheduled':\n"
        "        _refresh_youtube_card(store, record, running=False)\n"
    )
    with (patch.object(scheduler, "UPLOAD_LOCK", tmp_path / "dispatch.lock"),
          patch.object(YouTubePublisher, "find_channel_video", return_value=None)):
        app = AppTest.from_string(script).run()
        assert app.button[0].label == "Verificar no YouTube" and not app.button[0].disabled
        assert app.button[1].label == "Autorizar novo envio · YouTube" and not app.button[1].disabled
        app.button[0].click().run()
    assert not app.exception
    assert not app.button
    assert store.records()[attempt.key].status == "approved"


def test_clip_card_recovery_button_waits_for_manual_confirmation(tmp_path):
    from streamlit.testing.v1 import AppTest

    store = scheduler.UploadStore(tmp_path / "uploads.json")
    for identifier, hour in ((8, 1), (9, 2)):
        clip = _ready(identifier, 88)
        store.save(clip.record("youtube", "uncertain", _future() + timedelta(hours=hour)), expected=None)
    script = (
        "from pathlib import Path\n"
        "from src.ui.painel import _transfer_recovery\n"
        "from src.uploader.scheduler import UploadStore\n"
        f"store = UploadStore(Path({str(store.path)!r}))\n"
        "for record in store.records().values():\n"
        "    if record.status == 'uncertain':\n"
        "        _transfer_recovery(store, record, running=False, location='card')\n"
    )
    with patch.object(scheduler, "UPLOAD_LOCK", tmp_path / "dispatch.lock"):
        app = AppTest.from_string(script).run()
        assert not app.exception
        assert len(app.button) == 2 and all(button.disabled for button in app.button)
        app.checkbox[0].check().run()
        assert not app.button[0].disabled and app.button[1].disabled
        app.button[0].click().run()
        assert not app.exception
    assert [record.status for record in store.records().values()] == ["approved", "uncertain"]


def test_buffer_hosted_url_and_schedule_use_one_approved_clip(tmp_path):
    clip = _ready(1, 90)
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"test file")
    clip = scheduler.ReadyClip(media, clip.metadata)
    slot = _future()
    begin = Mock()
    head = httpx.Response(200, headers={"content-type": "video/mp4"},
                          request=httpx.Request("HEAD", "https://videos.example.com"))
    with (patch.object(buffer_api, "require"), patch.object(buffer_api.boto3, "client") as s3,
          patch.object(buffer_api.httpx, "head", return_value=head) as verify,
          patch.object(buffer_api, "_graph", side_effect=[
              {"channel": {"id": "tiktok-id", "service": "tiktok"}},
              {"createPost": {"__typename": "PostActionSuccess",
                              "post": {"id": "buffer-id", "status": "scheduled", "dueAt": slot.isoformat()}}},
          ]) as graph):
        assert buffer_api.BufferPublisher(_buffer_env()).upload(clip, slot, begin) == PublicationReceipt("buffer", "buffer-id")
    begin.assert_called_once_with()
    key = s3.return_value.upload_file.call_args.args[2]
    assert key.startswith("cadim/") and key.endswith(".mp4")
    url = verify.call_args.args[0]
    post = graph.call_args.args[2]["input"]
    assert post["assets"] == [{"video": {"url": url}}]
    assert post["text"].startswith(clip.publication_title + "\n\n")
    assert post["schedulingType"] == "automatic"
    assert post["mode"] == "customScheduled"
    assert datetime.fromisoformat(post["dueAt"]) == slot


def test_buffer_with_cloudinary_free_uses_signed_mp4_and_skips_r2(tmp_path):
    base = _ready(1, 90)
    mp4 = tmp_path / "clip.mp4"
    mp4.write_bytes(b"an approved mp4")
    clip = scheduler.ReadyClip(mp4, base.metadata)
    env = EnvironmentConfig(buffer_api_key="buffer", buffer_tiktok_channel_id="account",
                            cloudinary_cloud_name="cadim-test", cloudinary_api_key="key",
                            cloudinary_api_secret="secret")
    slot = _future()
    begin = Mock()
    usage = httpx.Response(200, json={"plan": "Free", "credits": {"usage": 1.06, "limit": 25}},
                           request=httpx.Request("GET", "https://api.cloudinary.com"))
    verify = httpx.Response(200, headers={"content-type": "video/mp4"},
                            request=httpx.Request("HEAD", "https://res.cloudinary.com"))

    def cloudinary_upload(url, *, data, files, timeout):
        assert url == "https://api.cloudinary.com/v1_1/cadim-test/video/upload"
        assert files["file"][1].read() == mp4.read_bytes()
        params = {key: value for key, value in data.items() if key not in {"api_key", "signature"}}
        material = "&".join(f"{key}={params[key]}" for key in sorted(params))
        assert data["signature"] == sha256((material + "secret").encode()).hexdigest()
        assert data["overwrite"] == "false"
        return httpx.Response(200, json={
            "public_id": data["public_id"],
            "secure_url": f"https://res.cloudinary.com/cadim-test/video/upload/v1/{data['public_id']}.mp4",
        }, request=httpx.Request("POST", url))

    with (patch.object(buffer_api.boto3, "client") as s3,
          patch.object(cloudinary_host.httpx, "get", return_value=usage) as quota,
          patch.object(cloudinary_host.httpx, "post", side_effect=cloudinary_upload),
          patch.object(buffer_api.httpx, "head", return_value=verify) as check,
          patch.object(buffer_api, "_graph", side_effect=[
              {"channel": {"id": "account", "service": "tiktok", "organizationId": "org"}},
              {"account": {"organizations": [{"id": "org", "limits": {"channels": 3, "scheduledPosts": 10}}]}},
              {"createPost": {"__typename": "PostActionSuccess",
                              "post": {"id": "buffer-id", "status": "scheduled", "dueAt": slot.isoformat()}}},
          ]) as graph):
        receipt = buffer_api.BufferPublisher(env, media_host="cloudinary").upload(clip, slot, begin)
    s3.assert_not_called()
    assert all(call.args[0].endswith("/usage") for call in quota.call_args_list)
    begin.assert_called_once_with()
    assert receipt.cloudinary_asset.startswith("cadim-test/cadim/")
    assert graph.call_args.args[2]["input"]["assets"] == [{"video": {"url": check.call_args.args[0]}}]


def test_cloudinary_cleanup_only_removes_copy_after_publication(tmp_path):
    env = EnvironmentConfig(cloudinary_cloud_name="cadim-test", cloudinary_api_key="key",
                            cloudinary_api_secret="secret")
    store = scheduler.UploadStore(tmp_path / "uploads.json")
    records = []
    for clip_id, status, digest in ((8, "published", "a"), (9, "scheduled", "b")):
        record = _ready(clip_id, 90).record("tiktok", status, _future() + timedelta(hours=clip_id))
        record = record.model_copy(update={"provider": "buffer", "cloudinary_asset": f"cadim-test/cadim/{digest * 64}"})
        store.save(record, expected=None)
        records.append(record)
    published, scheduled = records
    with patch.object(cloudinary_host.CloudinaryHost, "remove") as remove:
        scheduler._clean_published_cloudinary_assets(store, store.records(), env)
    remove.assert_called_once_with(published.cloudinary_asset)
    assert store.records()[published.key].cloudinary_asset is None
    assert store.records()[scheduled.key] == scheduled


def test_scheduler_keeps_an_expired_account_separate_and_prevents_duplicate_send(tmp_path):
    clip = _ready(8, 88)
    store = scheduler.UploadStore(tmp_path / "uploads.json")
    config = load_configuration()[0]
    config.publishing.platforms = ["youtube", "tiktok"]
    config.publishing.youtube_publisher = "api"
    config.publishing.tiktok_publisher = "buffer"
    store.review_clip(clip, config.publishing.platforms, "approved")

    def youtube_send(_, __, begin):
        begin()
        return PublicationReceipt("youtube_api", "native_id")

    with (patch.object(scheduler, "UPLOAD_LOCK", tmp_path / "scheduler.lock"),
          patch.object(scheduler, "UploadStore", return_value=store),
          patch.object(scheduler, "same_day_slot", return_value=_future()),
          patch.object(scheduler, "ready_clips", return_value=[clip]),
          patch("src.uploader.browser_uploader.BrowserUploader") as browser,
          patch("src.uploader.youtube_api.YouTubePublisher") as youtube,
          patch("src.uploader.buffer_api.BufferPublisher") as buffer):
        youtube.return_value.upload.side_effect = youtube_send
        buffer.return_value.scheduled_times.return_value = []
        buffer.return_value.upload.side_effect = PlatformUnavailable("Reconecte o TikTok.")
        stats = scheduler.run_stage_four(config, environment=_buffer_env())
        assert stats.scheduled == 1 and stats.blocked == 1
        assert "Reconecte" in stats.issues["tiktok"]
        assert scheduler.run_stage_four(config, environment=_buffer_env()).scheduled == 0
    youtube.return_value.upload.assert_called_once()
    browser.assert_not_called()
    uploaded = store.records()[clip.record("youtube", "review").key]
    assert (uploaded.status, uploaded.provider, uploaded.remote_id) == ("scheduled", "youtube_api", "native_id")
    assert store.records()[clip.record("tiktok", "review").key].status == "approved"


def test_existing_private_youtube_review_syncs_manual_schedule_without_resend(tmp_path):
    clip = _ready(8, 88)
    clip.metadata.media.duration = 66
    slot = _future()
    store = scheduler.UploadStore(tmp_path / "uploads.json")
    config = load_configuration()[0]
    config.publishing.platforms = ["youtube"]
    config.publishing.youtube_publisher = "api"
    key = clip.record("youtube", "review").key
    draft = clip.record("youtube", "copyright_review").model_copy(update={
        "provider": "youtube_api", "remote_id": "private_video", "remote_channel_id": "channel",
    })
    store.save(draft, expected=None)

    with (patch.object(scheduler, "UPLOAD_LOCK", tmp_path / "scheduler.lock"),
          patch.object(scheduler, "UploadStore", return_value=store),
          patch.object(scheduler, "ready_clips", return_value=[clip]),
          patch.object(scheduler, "next_slot", return_value=slot),
          patch.object(YouTubePublisher, "upload") as send,
          patch.object(YouTubePublisher, "apply_thumbnail", return_value=True),
          patch.object(YouTubePublisher, "find_channel_video") as verify):
        verify.return_value = {"status": {"privacyStatus": "private", "uploadStatus": "processed"}}
        assert scheduler.run_stage_four(config).scheduled == 0
        assert store.records()[key].status == "copyright_review"
        verify.return_value["status"]["publishAt"] = slot.isoformat()
        assert scheduler.run_stage_four(config).scheduled == 1
        assert store.records()[key].status == "scheduled"
        assert store.records()[key].slot == slot
    send.assert_not_called()


@pytest.mark.parametrize(("route", "limit"), [("api", 60), ("studio", 50)])
def test_scheduler_adapts_youtube_mp4_to_configured_limit_and_schedules(tmp_path, route, limit):
    config = load_configuration()[0]
    config.publishing.platforms = ["youtube", "tiktok"]
    config.publishing.youtube_publisher = route
    config.publishing.youtube_max_duration_seconds = limit
    config.publishing.tiktok_publisher = "studio"
    try:
        tools = MediaTools.resolve(config.runtime.ffmpeg_location)
    except ValueError as error:
        pytest.skip(str(error))
    source = tmp_path / "original.mp4"
    run_bounded([str(tools.ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=s=90x160:r=15:d=62",
                 "-f", "lavfi", "-i", "sine=d=62", "-c:v", "libx264", "-c:a", "aac", str(source)],
                cwd=tmp_path, timeout=25, capture=True)
    original = _ready(1, 93)
    original.metadata.media.duration = 62
    clip = scheduler.ReadyClip(source, original.metadata)
    store = scheduler.UploadStore(tmp_path / "uploads.json")
    store.review_clip(clip, config.publishing.platforms, "approved")
    uploaded = {}

    def send(media_clip, platform, slot, begin):
        begin()
        duration = probe_media(media_clip.media, tools, audio=False)
        assert duration == pytest.approx(media_clip.duration_seconds, abs=0.01)
        uploaded[platform] = (media_clip.media, duration)
        if platform == "youtube" and route == "api":
            return PublicationReceipt("youtube_api", "video_id")
        return None

    with (patch.object(scheduler, "UploadStore", return_value=store),
          patch.object(scheduler, "UPLOAD_LOCK", tmp_path / "scheduler.lock"),
          patch.object(scheduler, "ready_clips", return_value=[clip]),
          patch.object(scheduler, "same_day_slot", return_value=_future()),
          patch.object(YouTubePublisher, "upload", side_effect=lambda media, slot, begin: send(media, "youtube", slot, begin)),
          patch.object(scheduler, "_sync_youtube_thumbnails"),
          patch("src.uploader.browser_uploader.BrowserUploader") as browser):
        browser.return_value.__enter__.return_value.upload.side_effect = send
        assert scheduler.run_stage_four(config).scheduled == 2

    path, duration = uploaded["youtube"]
    assert path != source and not path.exists()
    assert limit - 0.3 < duration <= limit
    assert uploaded["tiktok"] == (source, pytest.approx(62, abs=0.01))
    assert clip.duration_seconds == 62 and source.is_file()
    assert {record.status for record in store.records().values()} == {"scheduled"}


@pytest.mark.parametrize(("error", "status"), [
    (UploadError("Sem resposta"), "uncertain"),
    (UploadRejected("Fila cheia"), "approved"),
    (UploadUnconfirmed("Horário sem confirmação", PublicationReceipt("buffer", "conhecido")), "uncertain"),
])
def test_scheduler_retries_only_when_provider_definitively_rejected(tmp_path, error, status):
    clip = _ready(9, 89)
    store = scheduler.UploadStore(tmp_path / "uploads.json")
    config = load_configuration()[0]
    config.publishing.platforms = ["tiktok"]
    config.publishing.tiktok_publisher = "buffer"
    store.review_clip(clip, ["tiktok"], "approved")

    def fail(_, __, begin):
        begin()
        raise error

    with (patch.object(scheduler, "UPLOAD_LOCK", tmp_path / "scheduler.lock"),
          patch.object(scheduler, "UploadStore", return_value=store),
          patch.object(scheduler, "same_day_slot", return_value=_future()),
          patch.object(scheduler, "ready_clips", return_value=[clip]),
          patch("src.uploader.buffer_api.BufferPublisher") as buffer):
        buffer.return_value.scheduled_times.return_value = []
        buffer.return_value.upload.side_effect = fail
        assert scheduler.run_stage_four(config, environment=_buffer_env()).blocked == 1
    record = store.records()[clip.record("tiktok", "review").key]
    assert record.status == status
    assert record.remote_id == ("conhecido" if isinstance(error, UploadUnconfirmed) else None)


def test_same_day_spacing_compresses_the_last_three_slots():
    config = load_configuration()[0]
    config.schedule.end_hour = time(22, 30)
    config.schedule.interval_minutes = 30
    now = datetime(2026, 11, 22, 21, 50, tzinfo=PUBLICATION_TIMEZONE)
    occupied = set()
    for waiting in (3, 2, 1):
        slot = same_day_slot(config.schedule, occupied, now, waiting=waiting)
        assert slot is not None
        occupied.add(slot)
    assert [item.strftime("%H:%M") for item in sorted(occupied)] == ["22:10", "22:20", "22:30"]
    assert same_day_slot(config.schedule, occupied, now) is None


def test_direct_approval_stays_pending_after_todays_grid_closes(tmp_path):
    store = scheduler.UploadStore(tmp_path / "uploads.json")
    config = load_configuration()[0]
    config.publishing.platforms = ["tiktok"]
    config.publishing.tiktok_publisher = "buffer"
    config.schedule.start_hour, config.schedule.end_hour = time(9), time(22, 30)
    config.schedule.interval_minutes = 90
    selected, other = _ready(1, 90), _ready(2, 95)
    for clip in (selected, other):
        store.save(clip.record("tiktok", "approved"), expected=None)
    now = datetime(2026, 11, 21, 22, 18, tzinfo=PUBLICATION_TIMEZONE)

    with (patch.object(scheduler, "UPLOAD_LOCK", tmp_path / "dispatch.lock"),
          patch.object(scheduler, "UploadStore", return_value=store),
          patch.object(scheduler, "ready_clips", return_value=[selected, other]),
          patch.object(scheduler, "datetime", wraps=datetime) as clock,
          patch("src.uploader.buffer_api.BufferPublisher") as buffer):
        clock.now.return_value = now
        buffer.return_value.scheduled_times.return_value = []
        args = {"priority_only": True, "clip_id": selected.metadata.clip_id, "environment": _buffer_env()}
        assert scheduler.run_stage_four(config, today_only=True, **args).same_day_deferred == 1
        assert scheduler.run_stage_four(config, **args).same_day_deferred == 1
        buffer.return_value.upload.assert_not_called()
    assert store.records()[other.record("tiktok", "review").key].status == "approved"


def test_buffer_scheduler_refills_variable_batch_and_skips_remote_occupied_slots(tmp_path):
    store = scheduler.UploadStore(tmp_path / "uploads.json")
    config = load_configuration()[0]
    config.publishing.platforms = ["tiktok", "youtube"]
    config.publishing.tiktok_publisher = "buffer"
    config.publishing.youtube_publisher = "api"
    config.schedule.start_hour, config.schedule.end_hour = time(9), time(22, 30)
    config.schedule.interval_minutes = 90
    clips = [_ready(index, 100 - index) for index in range(1, 21)]
    for clip in clips:
        for platform in config.publishing.platforms:
            store.save(clip.record(platform, "approved", queue="estoque_reserva"), expected=None)
    now = datetime(2026, 11, 21, 8, tzinfo=PUBLICATION_TIMEZONE)
    manually_scheduled = now.replace(hour=9, minute=30)
    tiktok_posts, youtube_posts = [], []

    def send(provider, posts, clip, slot, begin):
        begin()
        posts.append(slot)
        return PublicationReceipt(provider, f"{provider}-{clip.metadata.clip_id}")

    with (patch.object(scheduler, "UPLOAD_LOCK", tmp_path / "dispatch.lock"),
          patch.object(scheduler, "UploadStore", return_value=store),
          patch.object(scheduler, "ready_clips", return_value=clips),
          patch.object(scheduler, "_sync_youtube_thumbnails"),
          patch.object(scheduler, "_clean_published_cloudinary_assets"),
          patch.object(scheduler, "_reconcile_api_posts"),
          patch.object(scheduler, "datetime", wraps=datetime) as clock,
          patch("src.uploader.buffer_api.BufferPublisher") as buffer,
          patch("src.uploader.youtube_api.YouTubePublisher") as youtube):
        clock.now.return_value = now
        buffer.return_value.scheduled_times.return_value = [manually_scheduled]
        buffer.return_value.upload.side_effect = lambda *args: send("buffer", tiktok_posts, *args)
        youtube.return_value.upload.side_effect = lambda *args: send("youtube_api", youtube_posts, *args)
        first = scheduler.run_stage_four(config, environment=_buffer_env())
        assert (first.scheduled, first.deferred, first.blocked) == (29, 11, 0)
        assert tiktok_posts[0] == now.replace(hour=12)
        assert tiktok_posts[-1] == (now + timedelta(days=1)).replace(hour=9)
        assert len(youtube_posts) == 20
        assert len([slot for slot in youtube_posts if slot.date() == now.date()]) == 10

        buffer.return_value.scheduled_times.return_value = [manually_scheduled, *tiktok_posts]
        full = scheduler.run_stage_four(config, environment=_buffer_env())
        assert (full.scheduled, full.deferred, full.blocked) == (0, 11, 0)
        assert len(tiktok_posts) == 9

        clock.now.return_value = now + timedelta(days=1)
        buffer.return_value.scheduled_times.return_value = tiktok_posts[-1:]
        refill = scheduler.run_stage_four(config, environment=_buffer_env())
        assert (refill.scheduled, refill.deferred, refill.blocked) == (9, 2, 0)
        assert tiktok_posts[9] == (now + timedelta(days=1)).replace(hour=10, minute=30)


def test_approval_shows_today_is_full_and_keeps_the_decision(tmp_path):
    from streamlit.testing.v1 import AppTest

    from src.ui import painel

    store = scheduler.UploadStore(tmp_path / "uploads.json")
    clip = _ready(1, 90)
    job = Mock()
    job.status.return_value = ("", False, None)
    with (patch.object(painel, "UploadStore", return_value=store),
          patch.object(painel, "ready_clips", return_value=[clip]),
          patch.object(painel, "show_jobs"),
          patch.object(painel, "runner", return_value=job),
          patch.object(scheduler, "CalibrationStore"),
          patch.object(painel, "datetime", wraps=datetime) as clock):
        clock.now.return_value = datetime(2026, 11, 21, 22, 18, tzinfo=PUBLICATION_TIMEZONE)
        app = AppTest.from_string(
            "from src.ui.painel import _approval\n"
            "from src.utils.config import load_configuration\n"
            "_approval(load_configuration()[0])"
        ).run()
        assert not app.exception
        assert any("Sem vaga hoje" in caption.value for caption in app.caption)
        app.button(key="priority-0").click().run()
        assert not app.exception
    job.start.assert_called_once_with("Agendar", "--prioridades", "--clipe-prioritario", clip.metadata.clip_id)
    assert store.records()[clip.record("tiktok", "review").key].status == "approved"


def test_panel_accepts_decision_while_another_clips_upload_is_running(tmp_path):
    from filelock import FileLock
    from streamlit.testing.v1 import AppTest

    from src.ui import jobs, painel

    store = scheduler.UploadStore(tmp_path / "uploads.json")
    dispatch_lock = tmp_path / "dispatch.lock"
    job = Mock(**{"status.return_value": ("Agendar", True, None)})
    clip = _ready(1, 90)
    with (patch.object(painel, "UploadStore", return_value=store),
          patch.object(painel, "ready_clips", return_value=[clip]),
          patch.object(painel, "show_jobs"),
          patch.object(painel, "runner", return_value=job),
          patch.object(jobs, "runner", return_value=job),
          patch.object(jobs, "UPLOAD_LOCK", dispatch_lock),
          patch.object(scheduler, "UPLOAD_LOCK", dispatch_lock),
          patch.object(scheduler, "CalibrationStore")):
        with FileLock(str(dispatch_lock), timeout=0):
            app = AppTest.from_string(
                "from src.ui.jobs import continue_publications\n"
                "from src.ui.painel import _approval\n"
                "from src.utils.config import load_configuration\n"
                "continue_publications()\n"
                "_approval(load_configuration()[0])"
            ).run()
            for key in ("priority-0", "reserve-0", "reject-0"):
                assert not app.button(key=key).disabled
            app.button(key="priority-0").click().run()
            assert not app.exception
            assert store.records()[clip.record("youtube", "review").key].status == "approved"
            job.start.assert_not_called()
        job.status.return_value = ("", False, 0)
        app.run()
        assert not app.exception
    job.start.assert_called_once_with("Agendar", "--prioridades", "--clipe-prioritario", clip.metadata.clip_id)


@pytest.mark.parametrize("new_status", ["discarded", "approved"])
def test_scheduler_honors_decision_changes_before_transfer(tmp_path, new_status):
    first, second = _ready(1, 99), _ready(2, 90)
    store = scheduler.UploadStore(tmp_path / "uploads.json")
    config = load_configuration()[0]
    config.publishing.platforms = ["youtube"]
    config.publishing.youtube_publisher = "studio"
    for clip in (first, second):
        store.review_clip(clip, ["youtube"], "approved")
    transferred = []

    def send(clip, _, __, begin):
        if clip == first:
            store.review_clip(clip, ["youtube"], new_status, queue="estoque_reserva")
        begin()
        transferred.append(clip.metadata.clip_id)

    with (patch.object(scheduler, "UPLOAD_LOCK", tmp_path / "dispatch.lock"),
          patch.object(scheduler, "UploadStore", return_value=store),
          patch.object(scheduler, "ready_clips", return_value=[first, second]),
          patch.object(scheduler, "same_day_slot", return_value=_future()),
          patch("src.uploader.browser_uploader.BrowserUploader") as browser):
        browser.return_value.__enter__.return_value.upload.side_effect = send
        stats = scheduler.run_stage_four(config)
    assert transferred == [second.metadata.clip_id]
    assert stats.scheduled == 1 and stats.blocked == 0
    assert store.records()[first.record("youtube", "review").key].status == new_status


def test_telegram_sends_confirmations_and_reconnection_to_configured_chat():
    env = EnvironmentConfig(telegram_bot_token="fake-token", telegram_chat_id="123")
    stats = scheduler.ScheduleStats(scheduled=1, issues={"tiktok": "Reconecte o TikTok no Buffer."})
    with patch("src.uploader.telegram_review.httpx.post") as send:
        send.return_value.json.return_value = {"ok": True}
        notify_publication(env, stats)
    payload = send.call_args.kwargs["json"]
    assert payload["chat_id"] == "123"
    assert "Agendamentos confirmados: 1" in payload["text"]
    assert "Reconecte o TikTok no Buffer" in payload["text"]
