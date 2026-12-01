from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

import httpx
import pytest
from pydantic import BaseModel

from src.intelligence.llm_router import LLMRouter, RouterError, test_keys as check_keys
from src.intelligence.local_inference import local_chat
from src.uploader.buffer_api import CHANNEL, ORGANIZATIONS, BufferPublisher
from src.uploader.cloudinary_host import MAX_VIDEO_BYTES, CloudinaryHost
from src.uploader.publication import PlatformUnavailable
from src.uploader.telegram_review import TelegramError, _request
from src.utils.config import EnvironmentConfig
from src.utils.cost_policy import CostBlocked, QuotaStore, QuotaWaiting, zero_pricing


class Answer(BaseModel):
    ok: bool


def test_paid_or_unverified_inference_and_key_probes_never_call_the_api():
    env = EnvironmentConfig(gemini_api_keys="gemini-test", groq_api_keys="groq-test")
    router = LLMRouter(env)
    with patch("src.intelligence.llm_router.httpx.post") as post, patch("google.genai.Client") as gemini:
        with pytest.raises(RouterError, match="bloqueado pela política R\$0"):
            router.ask("editorial", "teste", Answer)
        with pytest.raises(CostBlocked):
            router._request("openrouter", "provider/paid", "key", "teste", Answer, (), 3, "editorial")
        assert all(not status.ok for status in check_keys(env))
    post.assert_not_called()
    gemini.assert_not_called()


def test_free_openrouter_forces_zero_price_and_persists_429_across_instances(tmp_path):
    env = EnvironmentConfig(openrouter_api_keys="first,backup", ollama_local_enabled=True)
    store = QuotaStore(tmp_path / "quota.json")
    response = httpx.Response(429, request=httpx.Request("POST", "https://openrouter.ai"), headers={"Retry-After": "240"},
                              json={"error": {"message": "Rate limit"}})
    with (patch("src.intelligence.llm_router.QuotaStore", side_effect=lambda: QuotaStore(store.path)),
          patch("src.intelligence.llm_router.httpx.post", return_value=response) as post,
          patch("src.intelligence.llm_router.local_chat", return_value='{"ok":true}') as local):
        assert LLMRouter(env).ask("editorial", "texto", Answer).ok
        disabled_local = env.model_copy(update={"ollama_local_enabled": False})
        with pytest.raises(QuotaWaiting) as blocked:
            LLMRouter(disabled_local).ask("editorial", "texto", Answer)
    assert blocked.value.retry_after > datetime.now(UTC) + timedelta(seconds=200)
    post.assert_called_once()
    assert post.call_args.kwargs["json"]["provider"]["max_price"] == {"prompt": 0, "completion": 0, "request": 0, "image": 0}
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer first"
    assert "first" not in store.path.read_text() and "backup" not in store.path.read_text()
    local.assert_called_once()


def test_catalog_disallows_price_omissions_and_paid_media():
    assert not zero_pricing({"prompt": "0"})
    assert not zero_pricing({"prompt": "0", "completion": "0", "video": "0.01"})
    assert zero_pricing({"prompt": "0", "completion": "0.00000", "video": "0"})


def test_ollama_checks_cloud_mode_before_sending_any_prompt():
    client = Mock()
    client.__enter__ = Mock(return_value=client)
    client.__exit__ = Mock(return_value=False)
    client.get.return_value.json.return_value = {"cloud": {"disabled": False}}
    with patch("src.intelligence.local_inference.httpx.Client", return_value=client):
        with pytest.raises(CostBlocked):
            local_chat("qwen-local", "texto", Answer, 3)
    client.post.assert_not_called()


def test_r2_storage_and_paid_telegram_fail_before_upload():
    env = EnvironmentConfig(buffer_api_key="fake", buffer_tiktok_channel_id="a", cloudinary_cloud_name="cloud",
                            cloudinary_api_key="fake", cloudinary_api_secret="fake")
    begin = Mock()
    payload = Mock()
    with patch("src.uploader.buffer_api._graph") as graph:
        with pytest.raises(PlatformUnavailable, match="R\$0"):
            BufferPublisher(env, media_host="r2").upload(payload, datetime.now(UTC), begin)
    client = Mock()
    with pytest.raises(TelegramError, match="envio pago"):
        _request(client, "https://example.invalid", "sendMessage", json={"allow_paid_broadcast": True})
    graph.assert_not_called()
    begin.assert_not_called()
    client.post.assert_not_called()


@pytest.mark.parametrize("limits", [{}, {"channels": 3, "scheduledPosts": 5000}])
def test_buffer_requires_free_limits_for_the_configured_organization(limits):
    env = EnvironmentConfig(buffer_api_key="fake", buffer_tiktok_channel_id="tiktok")
    replies = [
        {"channel": {"id": "tiktok", "service": "tiktok", "organizationId": "actual-org"}},
        {"account": {"organizations": [
            {"id": "other-org", "limits": {"channels": 3, "scheduledPosts": 10}},
            {"id": "actual-org", "limits": limits},
        ]}},
    ]
    with (patch("src.uploader.buffer_api._graph", side_effect=replies) as graph,
          patch("src.uploader.buffer_api.CloudinaryHost") as host,
          pytest.raises(PlatformUnavailable, match="limites do plano Free")):
        BufferPublisher(env, media_host="cloudinary").check()
    assert [call.args[1] for call in graph.call_args_list] == [CHANNEL, ORGANIZATIONS]
    host.assert_not_called()


@pytest.mark.parametrize(("usage", "match"), [
    ({"plan": "Free"}, "não confirmou"),
    ({"plan": "Pro PAYG", "credits": {"usage": 0, "limit": 25}}, "não confirmou"),
    ({"plan": "Free", "credits": {"usage": 23.9, "limit": 25}}, "Créditos insuficientes"),
])
def test_cloudinary_blocks_public_upload_when_budget_cannot_be_verified(tmp_path, usage, match):
    media = tmp_path / "clip.mp4"
    with media.open("wb") as file:
        file.truncate(MAX_VIDEO_BYTES)
    env = EnvironmentConfig(cloudinary_cloud_name="cloud", cloudinary_api_key="key", cloudinary_api_secret="secret")
    response = httpx.Response(200, json=usage, request=httpx.Request("GET", "https://api.cloudinary.com"))
    with (patch("src.uploader.cloudinary_host.httpx.get", return_value=response),
          patch("src.uploader.cloudinary_host.httpx.post") as post,
          pytest.raises(PlatformUnavailable, match=match)):
        CloudinaryHost(env).upload(media, identity="clip")
    post.assert_not_called()
