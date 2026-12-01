"""Regressões do roteamento, ranking e layout multimodais."""

import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import httpx
from pydantic import BaseModel, ValidationError

from src import curation
from src.crawler.chat_replay import ChatSecond, ReplayIndex
from src.crawler.engagement import mapped_community
from src.crawler.inventory import _finished
from src.editor.curated_renderer import filter_graph
from src.intelligence.editorial import PartialEditorial
from src.intelligence.llm_router import (
    GEMINI_PRIMARY, GEMINI_QUOTA_ZONE, LLMRouter, MAPPING_PROMPT_BYTES, RouterError, SDKReadTimeout,
    gemini_schema, test_keys as verify_keys,
)
from src.intelligence.phase_mapper import Candidate, Moment, Moments, Phase, PhaseMap, map_candidates, phase_quotas
from src.intelligence.scoring import CalibrationStore, Features, Feedback, History, Weights
from src.intelligence.final_jury import _select, judge
from src.intelligence.transcriber import SpeechSegment, SpeechSpan, Transcript
from src.intelligence.visual_scout import VisualBatch, Verdict, scout
from src.transcriber.speakers import Speakers, Turn
from src.utils.config import ChannelsConfig, EnvironmentConfig, load_configuration
from src.utils.cost_policy import PROVIDERS, QuotaWaiting
from src.utils.job_engine import JobEngine
from src.utils.state_manager import StateManager
from src.intelligence.curator import EDITORIAL_VERSION, CuratedClip, natural_window, window_transcript
from test_panel_inventory import NOW, channel, vod
from test_curation import RESPONSE, TOOLS, item_fixture
from test_curated_render import _tools
from src.crawler.collection import CollectionQueue, QueueItem, plan_for
from src.crawler.curation_media import MediaTools, PreviewDownloader


class Answer(BaseModel):
    ok: bool


ENV = EnvironmentConfig(gemini_api_keys=" g1,g2,g1 ", groq_api_keys="a,b", openrouter_api_keys="c")
FREE = {"prompt": "0", "completion": "0", "request": "0", "image": "0"}


class MultimodalTest(TestCase):
    def setUp(self):
        # Estes testes verificam também os contratos dos adaptadores legados, com transporte simulado.
        legacy = patch.dict(PROVIDERS, {"gemini": frozenset({"inference"}), "groq": frozenset({"inference"})})
        legacy.start()
        self.addCleanup(legacy.stop)
        scratch = TemporaryDirectory(dir="temp")
        self.addCleanup(scratch.cleanup)
        quota_path = patch("src.utils.cost_policy.STATE_DIR", Path(scratch.name))
        quota_path.start()
        self.addCleanup(quota_path.stop)

    def test_rotates_vision_credentials_between_batches(self):
        router = LLMRouter(ENV)
        with patch.object(router, "_request", return_value='{"ok":true}') as send:
            for _ in range(3):
                self.assertTrue(router.ask("vision", "batch", Answer).ok)
        self.assertEqual([call.args[:1] + call.args[2:3] for call in send.call_args_list],
                         [("gemini", "g1"), ("gemini", "g2"), ("gemini", "g1")])

    def test_vision_read_timeout_retries_with_the_next_key(self):
        with TemporaryDirectory(dir="temp") as scratch:
            video = Path(scratch) / "preview.mp4"
            video.write_bytes(b"video")
            for error_type in (SDKReadTimeout, httpx.ReadTimeout, TimeoutError):
                with self.subTest(error=error_type):
                    router = LLMRouter(ENV)
                    with (patch("src.intelligence.llm_router.monotonic", return_value=100),
                          patch.object(router, "_request", side_effect=[
                              error_type("The read operation timed out"), '{"ok":true}', '{"ok":true}',
                          ]) as send):
                        self.assertTrue(router.ask("vision", "batch", Answer, videos=(video,)).ok)
                        self.assertTrue(router.ask("vision", "next batch", Answer, videos=(video,)).ok)
                    self.assertEqual([(call.args[2], call.args[6]) for call in send.call_args_list],
                                     [("g1", 240), ("g2", 240), ("g2", 240)])

    def test_vision_timeout_keeps_the_scheduled_deadline(self):
        router = LLMRouter(ENV)
        with TemporaryDirectory(dir="temp") as scratch:
            video = Path(scratch) / "preview.mp4"
            video.write_bytes(b"video")
            with patch.object(router, "_request", return_value='{"ok":true}') as send:
                self.assertTrue(router.ask("vision", "batch", Answer, videos=(video,),
                                           budget=lambda value: min(35, value)).ok)
                self.assertEqual(send.call_args.args[6], 35)
                with self.assertRaisesRegex(ValueError, "3 prévias"):
                    router.ask("vision", "batch", Answer, videos=(video, video, video, video))
            send.assert_called_once()

    def test_text_routes_on_429_503_and_timeout(self):
        router = LLMRouter(ENV)
        attempted = []

        def send(provider, model, key, *_):
            attempted.append((provider, model, key))
            if provider == "groq":
                if key == "a":
                    response = httpx.Response(429, request=httpx.Request("POST", "https://example.invalid"))
                    response.raise_for_status()
                raise httpx.ReadTimeout("timeout")
            if provider == "openrouter":
                self.assertIn(model, {"openrouter/free", "qwen/example:free"})
                response = httpx.Response(503, request=httpx.Request("POST", "https://example.invalid"))
                response.raise_for_status()
            return '{"ok":true}'

        def catalog(provider, *_):
            return ([{"id": "openai/gpt-oss-120b"}, {"id": "openai/gpt-oss-20b"}]
                    if provider == "groq" else [{"id": "qwen/example:free", "pricing": FREE}])

        with patch.object(router, "_request", side_effect=send), patch.object(router, "_catalog", side_effect=catalog):
            self.assertTrue(router.ask("mapping", "fases", Answer).ok)
        self.assertEqual([item[0] for item in attempted], ["groq"] * 2 + ["openrouter"] * 2 + ["gemini"])
        self.assertEqual([item[2] for item in attempted[:2]], ["a", "b"])

    def test_groq_uses_available_llama_and_falls_back_on_413(self):
        env = EnvironmentConfig(groq_api_keys="a,b")
        router = LLMRouter(env)
        attempts = []

        def send(provider, model, key, *_):
            attempts.append((model, key))
            if model == "llama-3.3-70b-versatile":
                httpx.Response(413, request=httpx.Request("POST", "https://example.invalid")).raise_for_status()
            return '{"ok":true}'

        models = ["llama-3.3-70b-versatile", "llama-3.1-8b-instant", "openai/gpt-oss-120b"]
        with (
            patch.object(router, "_catalog", return_value=[{"id": model} for model in models]),
            patch.object(router, "_request", side_effect=send),
        ):
            self.assertTrue(router.ask("mapping", "fases", Answer).ok)
        self.assertEqual(attempts, [(models[0], "a"), (models[1], "b")])

    def test_openrouter_discovers_only_free_text_models_after_404(self):
        router = LLMRouter(EnvironmentConfig(openrouter_api_keys="c"))
        attempts = []

        def send(provider, model, *_):
            attempts.append(model)
            if model in {"openrouter/free", "deepseek/new:free"}:
                httpx.Response(404, request=httpx.Request("POST", "https://example.invalid")).raise_for_status()
            return '{"ok":true}'

        models = [{"id": "llama/new:free", "pricing": FREE}, {"id": "qwen/new:free", "pricing": FREE},
                  {"id": "deepseek/new:free", "pricing": FREE},
                  {"id": "deepseek/paid"},
                  {"id": "deepseek/image:free", "pricing": FREE, "architecture": {"output_modalities": ["image"]}}]
        with patch.object(router, "_request", side_effect=send), patch(
            "src.intelligence.llm_router.httpx.get",
            return_value=httpx.Response(200, json={"data": models},
                                       request=httpx.Request("GET", "https://openrouter.ai/api/v1/models")),
        ) as get:
            self.assertTrue(router.ask("jury", "jurado", Answer).ok)
            self.assertTrue(router.ask("jury", "jurado", Answer).ok)
        get.assert_called_once_with("https://openrouter.ai/api/v1/models", headers={}, timeout=6)
        self.assertEqual(attempts, ["openrouter/free", "deepseek/new:free", "qwen/new:free", "qwen/new:free"])

    def test_openrouter_429_stops_model_rotation_across_following_blocks(self):
        router = LLMRouter(EnvironmentConfig(openrouter_api_keys="a,b,c"))
        request = httpx.Request("POST", "https://example.invalid")
        error = httpx.HTTPStatusError("limite", request=request, response=httpx.Response(
            429, request=request, headers={"Retry-After": "120"},
        ))
        with (patch.object(router, "_catalog") as catalog, patch.object(router, "_request", side_effect=error) as send):
            deadlines = set()
            for _ in range(51):
                with self.assertRaises(QuotaWaiting) as queued:
                    router.ask("editorial", "bloco", Answer)
                deadlines.add(queued.exception.retry_after)
            self.assertEqual(len(deadlines), 1)
            self.assertEqual([call.args[2] for call in send.call_args_list], ["a"])
        catalog.assert_not_called()

    def test_editorial_block_stops_retrying_after_its_time_budget(self):
        router = LLMRouter(EnvironmentConfig(openrouter_api_keys="a,b"))
        with patch("src.intelligence.llm_router.monotonic", return_value=0) as clock:
            def slow_response(*args):
                self.assertEqual(args[6], 25)
                clock.return_value = 51
                raise httpx.ReadTimeout("timeout")

            with patch.object(router, "_request", side_effect=slow_response) as send:
                with self.assertRaisesRegex(RouterError, "timeout de leitura"):
                    router.ask("editorial", "bloco", Answer)
            send.assert_called_once()

    def test_openrouter_upstream_limit_pauses_only_the_rejected_model(self):
        router = LLMRouter(EnvironmentConfig(openrouter_api_keys="a"))
        request = httpx.Request("POST", "https://example.invalid")
        response = httpx.Response(429, request=request, json={
            "error": {"metadata": {"limit_source": "upstream_provider_shared_pool"}},
        })
        error = httpx.HTTPStatusError("limite do modelo", request=request, response=response)
        with (patch.object(router, "_catalog", return_value=[{"id": "qwen/reserva:free", "pricing": FREE}]),
              patch.object(router, "_request", side_effect=[error, '{"ok":true}', '{"ok":true}']) as send):
            self.assertTrue(router.ask("editorial", "primeiro bloco", Answer).ok)
            self.assertTrue(router.ask("editorial", "próximo bloco", Answer).ok)
        self.assertEqual([call.args[1:3] for call in send.call_args_list],
                         [("openrouter/free", "a"), ("qwen/reserva:free", "a"), ("qwen/reserva:free", "a")])

    def test_openrouter_402_pauses_video_model_and_keeps_free_text_available(self):
        router = LLMRouter(EnvironmentConfig(openrouter_api_keys="a"))
        request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
        payment_required = httpx.HTTPStatusError("payment", request=request, response=httpx.Response(402, request=request))
        entries = [{"id": "test/video:free", "pricing": FREE,
                    "architecture": {"input_modalities": ["text", "video"], "output_modalities": ["text"]}}]
        with TemporaryDirectory(dir="temp") as scratch:
            video = Path(scratch) / "preview.mp4"
            video.write_bytes(b"fixture")
            with (patch.object(router, "_catalog", return_value=entries),
                  patch.object(router, "_request", side_effect=[payment_required, '{"ok":true}']) as send):
                with self.assertRaisesRegex(RouterError, "HTTP 402"):
                    router.ask("editorial", "preview", Answer, videos=(video,))
                with self.assertRaises(RouterError):
                    router.ask("editorial", "outra preview", Answer, videos=(video,))
                self.assertTrue(router.ask("editorial", "texto", Answer).ok)
        self.assertEqual([call.args[1] for call in send.call_args_list], ["test/video:free", "openrouter/free"])

    def test_gemini_retries_project_specific_model_errors_then_uses_working_reserve(self):
        router = LLMRouter(EnvironmentConfig(gemini_api_keys="g1,g2"))
        attempts = []

        def send(provider, model, key, *_):
            attempts.append((model, key))
            if model == GEMINI_PRIMARY:
                httpx.Response(404, request=httpx.Request("POST", "https://example.invalid")).raise_for_status()
            return '{"ok":true}'

        def directory(url, headers, params, timeout):
            self.assertEqual(url, "https://generativelanguage.googleapis.com/v1beta/models")
            methods = {"supportedGenerationMethods": ["generateContent"]}
            entries = [{"name": f"models/{model}", **methods} for model in (
                "gemini-3.6-flash", "gemini-2.5-flash-lite", "gemini-2.5-flash", "gemini-3.8-flash-image",
                "gemini-3.7-flash-lite",
            )]
            if params.get("pageToken") == "page2":
                if headers["x-goog-api-key"] == "g2":
                    entries = [{"name": "models/gemini-3.8-flash", **methods}]
                else:
                    entries = [{"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["countTokens"]}]
                return httpx.Response(200, request=httpx.Request("GET", url), json={"models": entries})
            return httpx.Response(200, request=httpx.Request("GET", url),
                                  json={"models": entries, "nextPageToken": "page2"})

        with (patch.object(router, "_request", side_effect=send),
              patch("src.intelligence.llm_router.httpx.get", side_effect=directory) as catalog):
            self.assertTrue(router.ask("vision", "confira", Answer).ok)
            self.assertTrue(router.ask("vision", "confira novamente", Answer).ok)
        self.assertEqual(catalog.call_count, 4)
        self.assertEqual(attempts, [
            ("gemini-3.6-flash", "g1"), ("gemini-3.6-flash", "g2"),
            ("gemini-3.8-flash", "g2"), ("gemini-3.8-flash", "g2"),
        ])

    def test_gemini_rotates_five_keys_and_releases_only_expired_cooldowns(self):
        from google.genai.errors import ClientError

        credentials = EnvironmentConfig(gemini_api_keys="g1,g2,g3,g4,g5")
        router = LLMRouter(credentials)
        times = [100, datetime(2026, 11, 20, 22, tzinfo=GEMINI_QUOTA_ZONE)]
        daily = {"error": {"message": "Resource exhausted", "details": [{
            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
            "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}],
        }]}}
        minute = {"error": {"message": "quota exceeded per minute"}}
        issues = {"g1": ClientError(401, {}), "g2": ClientError(429, minute),
                  "g3": ClientError(429, daily), "g4": SDKReadTimeout("timeout")}
        calls = []

        def send(provider, model, key, *_):
            self.assertEqual((provider, model), ("gemini", GEMINI_PRIMARY))
            calls.append(key)
            if problem := issues.pop(key, None):
                raise problem
            return '{"ok":true}'

        with (patch("src.intelligence.llm_router.monotonic", side_effect=lambda: times[0]),
              patch("src.intelligence.llm_router.datetime", wraps=datetime) as clock,
              patch.object(router, "_request", side_effect=send),
              patch("src.intelligence.llm_router.httpx.get") as catalog):
            clock.now.side_effect = lambda _: times[1]
            self.assertTrue(router.ask("mapping", "texto", Answer).ok)
            self.assertEqual(calls, ["g1", "g2", "g3", "g4", "g5"])
            times[0] = 164
            self.assertTrue(router.ask("vision", "lote", Answer).ok)
            self.assertEqual(calls[-1], "g5")
            times[0] = 165
            self.assertTrue(router.ask("vision", "retomada", Answer).ok)
            self.assertEqual(calls[-1], "g2")
            times[1] += timedelta(hours=2)
            self.assertTrue(router.ask("vision", "após reset", Answer).ok)
            self.assertEqual(calls[-1], "g3")
            catalog.assert_not_called()
        fresh = LLMRouter(credentials)
        with patch.object(fresh, "_request", return_value='{"ok":true}') as sent:
            fresh.ask("vision", "nova sessão", Answer)
        self.assertEqual(sent.call_args.args[2], "g1")

    def test_gemini_preserves_pending_batch_when_all_keys_are_blocked(self):
        request = httpx.Request("POST", "https://example.invalid")
        error = httpx.HTTPStatusError("quota", request=request, response=httpx.Response(429, request=request))
        router = LLMRouter(EnvironmentConfig(gemini_api_keys="only"))
        with (patch.object(router, "_request", side_effect=error) as send,
              patch("src.intelligence.llm_router.httpx.get") as catalog):
            with self.assertRaisesRegex(RouterError, "65s"):
                router.ask("vision", "lote", Answer)
            with self.assertRaisesRegex(RouterError, "em pausa"):
                router.ask("vision", "retentar", Answer)
        send.assert_called_once()
        catalog.assert_not_called()

    def test_editorial_discovery_accepts_frames_at_openrouter_without_gemini(self):
        router = LLMRouter(EnvironmentConfig(gemini_api_keys="unused", openrouter_api_keys="or"))
        request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
        with TemporaryDirectory() as directory:
            frame = Path(directory) / "frame.jpg"
            frame.write_bytes(b"jpeg")
            with patch("src.intelligence.llm_router.httpx.post", return_value=httpx.Response(
                200, request=request, json={"choices": [{"message": {"content": '{"ok":true}'}}]},
            )) as send:
                self.assertTrue(router.ask("editorial", "Analise", Answer, images=(frame,)).ok)
        payload = send.call_args.kwargs["json"]
        self.assertEqual(payload["model"], "openrouter/free")
        self.assertTrue(payload["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))

    def test_daily_gemini_quota_preserves_video_and_uses_only_compatible_free_fallback(self):
        router = LLMRouter(EnvironmentConfig(gemini_api_keys="g", openrouter_api_keys="or", groq_api_keys="gr"))
        request = httpx.Request("POST", "https://example.invalid")
        quota = httpx.HTTPStatusError("quota", request=request, response=httpx.Response(
            429, request=request, json={"error": {"message": "daily quota exceeded"}},
        ))
        entries = [{"id": "test/text:free", "pricing": FREE},
                   {"id": "test/video-paid", "architecture": {"input_modalities": ["video"]}},
                   {"id": "test/video:free", "pricing": FREE, "architecture": {"input_modalities": ["text", "video"]}}]
        with TemporaryDirectory() as directory:
            preview = Path(directory) / "preview.mp4"
            preview.write_bytes(b"video")
            with (patch.object(router, "_request", side_effect=[quota, '{"ok":true}']) as send,
                  patch.object(router, "_catalog", return_value=entries)):
                self.assertTrue(router.ask("editorial", "Confirme", Answer, videos=(preview,)).ok)
            self.assertEqual([call.args[:2] for call in send.call_args_list],
                             [("gemini", GEMINI_PRIMARY), ("openrouter", "test/video:free")])
            self.assertEqual(send.call_args.args[5], (preview,))
            with (patch.object(router, "_request") as send, patch.object(router, "_catalog", return_value=[])):
                router._free_catalog = None
                with self.assertRaisesRegex(RouterError, "vídeo ficou pendente.*Brasília"):
                    router.ask("editorial", "Confirme novamente", Answer, videos=(preview,))
                send.assert_not_called()

    def test_gemini_wire_schema_is_simplified_without_relaxing_pydantic(self):
        wire = gemini_schema(Moments)
        self.assertEqual(wire["properties"]["moments"]["items"], {"$ref": "#/$defs/Moment"})
        self.assertNotIn("maxItems", wire["properties"]["moments"])
        fields = wire["$defs"]["Moment"]["properties"]
        self.assertNotIn("maximum", fields["narrative"])
        self.assertIn("kind", fields)
        with self.assertRaises(ValidationError):
            Moment(peak=30, payoff_end=38, title="Bom corte", summary="Acontece uma virada.", narrative=1.5)

    def test_key_check_reports_every_key_without_exposing_values(self):
        def inspect(url, headers, timeout, **kwargs):
            if "googleapis" in url:
                return httpx.Response(200, request=httpx.Request("GET", url),
                                      json={"models": [{"name": "models/gemini-3.8-flash",
                                                        "supportedGenerationMethods": ["generateContent"]}]})
            self.assertEqual(timeout, 30)
            token = headers.get("x-goog-api-key", headers.get("Authorization", ""))
            return httpx.Response(401 if token == "Bearer b" else 200)

        def probe(url, headers, timeout, json):
            self.assertTrue(url.endswith(":generateContent"))
            if url.endswith(f"{GEMINI_PRIMARY}:generateContent"):
                self.assertEqual(timeout, 30)
            if headers["x-goog-api-key"] == "g2":
                raise httpx.ReadTimeout("timeout")
            return httpx.Response(404 if url.endswith(f"{GEMINI_PRIMARY}:generateContent") else 200)

        with (
            patch("src.intelligence.llm_router.httpx.get", side_effect=inspect),
            patch("src.intelligence.llm_router.httpx.post", side_effect=probe) as post,
        ):
            results = verify_keys(ENV)
        self.assertEqual([(item.provider, item.number, item.ok) for item in results],
                         [("gemini", 1, True), ("gemini", 2, False), ("groq", 1, True),
                          ("groq", 2, False), ("openrouter", 1, True)])
        self.assertEqual(results[3].detail, "HTTP 401")
        self.assertIn("testada com gemini-3.8-flash", results[0].detail)
        self.assertIn("gemini-3.6-flash: tempo de resposta excedido", results[1].detail)
        self.assertEqual(sum(f"{GEMINI_PRIMARY}:generateContent" in call.args[0] for call in post.call_args_list), 2)

    def test_feedback_updates_weights_without_counting_same_clip_twice(self):
        evidence = Features(chat_dynamics=.95, narrative_score=.2, community_signal=.1)
        self.assertLess(Weights().score(evidence), 1)
        self.assertEqual(Weights().score(Features(narrative_score=.7)), .7)
        with TemporaryDirectory(dir="temp") as scratch:
            store = CalibrationStore(Path(scratch))
            first, _ = store.load()
            feedback = Feedback(clip_id="clip", title="O susto", approved=True, features=evidence)
            store.record(feedback)
            positive, history = store.load()
            self.assertGreater(positive.chat_dynamics, first.chat_dynamics)
            store.record(feedback.model_copy(update={"approved": False, "tags": ["sem graça"]}))
            negative, history = store.load()
            self.assertEqual(len(history.choices), 1)
            self.assertEqual(history.choices[0].tags, ["sem graça"])
            self.assertLess(negative.chat_dynamics, first.chat_dynamics)
            self.assertAlmostEqual(sum(negative.model_dump().values()), 1)

    def test_layout_parsing_and_both_graphs(self):
        data = {"id": "one", "is_valid": True, "visual_score": 9, "layout_mode": "split_webcam",
                "webcam_box": [100, 600, 450, 990], "event_summary": "O jogador vence a corrida na reta final.",
                "payoff_timestamp_sec": 20}
        decision = VisualBatch.model_validate({"results": [data]}).results[0]
        box = decision.facecam()
        self.assertEqual((box.x, box.y, box.width, box.height), (.6, .1, .39, .35))
        with self.assertRaises(ValidationError):
            Verdict.model_validate(dict(data, webcam_box=[300, 600, 200, 990]))
        with self.assertRaises(ValidationError):
            Verdict.model_validate(dict(data, layout_mode="full_cam_irl"))
        irl = Verdict.model_validate(dict(data, layout_mode="full_cam_irl", webcam_box=None))
        brand = load_configuration()[0].brand
        split = filter_graph(box, brand, fps=30)
        full = filter_graph(irl.facecam(), brand, fps=30)
        self.assertIn("scale=1080:730", split)
        self.assertIn("crop=1080:1190", split)
        self.assertIn("force_original_aspect_ratio=decrease", full)
        self.assertIn("pad=1080:1920", full)
        self.assertNotIn("gblur", full)
        self.assertIn("y=h-th-230", full)
        self.assertIn("between(t,0,4)*lt(t,4)", split)

    def test_preview_is_real_360p_at_one_and_a_half_fps_with_mono_audio(self):
        try:
            tools = _tools()
        except ValueError as error:
            self.skipTest(str(error))
        with TemporaryDirectory(dir="temp") as scratch:
            directory = Path(scratch).resolve()
            video = directory / "source.mp4"
            subprocess.run([str(tools.ffmpeg), "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                            "color=c=blue:s=960x540:r=10", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                            "-t", "2", "-c:v", "libx264", "-c:a", "aac", str(video)], check=True, timeout=15)
            downloader = PreviewDownloader(plan_for(item_fixture(live=True)), tools, None, fps=1.5)
            with patch("src.crawler.curation_media.download_media", return_value=(video, 2)) as download:
                clip = downloader.download((10, 12), directory)
            self.assertEqual(download.call_args.kwargs["height_limit"], 360)
            metadata = json.loads(subprocess.check_output([
                str(tools.ffprobe), "-v", "error", "-show_streams", "-of", "json", str(clip)
            ], timeout=10))
            frames, audio = metadata["streams"]
            self.assertEqual((frames["height"], frames["avg_frame_rate"], audio["channels"]), (360, "3/2", 1))

    def test_scout_sends_at_most_three_previews_and_only_accepts_matching_ids(self):
        plan = plan_for(item_fixture())
        router = LLMRouter(ENV)
        candidates = [Candidate(id=f"clip{index}", start=10, end=55, peak=25, payoff_end=50,
                                phase="Just Chatting", title="O susto inesperado", summary="Uma história com desfecho.",
                                narrative=.8) for index in range(6)]
        history = History(choices=[
            Feedback(clip_id="aceito", title="Uma reação", approved=True, observation="A conversa tem uma virada."),
            Feedback(clip_id="rejeitado", title="Um corte", approved=False, observation="O jogo ficou parado."),
        ])

        def send(task, prompt, schema, videos=(), **kwargs):
            ids = json.loads(prompt.split("IDs: ")[-1])
            self.assertEqual(task, "vision")
            self.assertEqual(len(videos), len(ids))
            self.assertLessEqual(len(videos), 3)
            for item in history.choices:
                self.assertIn(item.observation, prompt)
            return schema.model_validate({"results": [
                {"id": key, "is_valid": key != "clip2", "visual_score": 80,
                 "event_summary": "Apenas dirigindo na estrada" if key == "clip3" else "A piloto foge e vence a corrida.",
                 "payoff_timestamp_sec": 20,
                 "layout_mode": "full_cam_irl", "webcam_box": None} for key in ids
            ]})

        with TemporaryDirectory(dir="temp") as scratch:
            directory = Path(scratch)
            preview = directory / "video.mp4"
            preview.write_bytes(b"video")
            with (patch.object(PreviewDownloader, "download", return_value=preview),
                  patch.object(router, "ask", side_effect=send) as request):
                accepted = scout(candidates, router, plan, TOOLS, directory, window=None, progress=lambda *_: None,
                                 history=history)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(set(accepted), {item.id for item in candidates} - {"clip2", "clip3"})

    def test_invalid_visual_timestamp_does_not_become_a_complete_checkpoint(self):
        candidate = Candidate(id="id", start=30, end=70, peak=47, payoff_end=61, phase="React",
                              title="Uma história", summary="O narrador finalmente conta a história.", narrative=.8)
        result = VisualBatch(results=[Verdict(id="id", is_valid=True, visual_score=90, layout_mode="full_cam_irl",
                                             event_summary="O grupo reage ao final da história.", payoff_timestamp_sec=80)])
        router = LLMRouter(ENV)
        with TemporaryDirectory(dir="temp") as scratch:
            directory = Path(scratch)
            video = directory / "video.mp4"
            video.write_bytes(b"test")
            with (patch.object(PreviewDownloader, "download", return_value=video),
                  patch.object(router, "ask", return_value=result), self.assertRaises(RouterError)):
                scout([candidate], router, plan_for(item_fixture()), TOOLS, directory, window=None,
                      progress=lambda *_: None)
            self.assertFalse(list(directory.glob("vision-*.json")))

    def test_scout_checkpoints_each_batch_and_resumes_without_repreparing_it(self):
        plan = plan_for(item_fixture())
        router = LLMRouter(ENV)
        candidates = [Candidate(id=f"clip{i}", start=10 + i * 10, end=45 + i * 10, peak=20 + i * 10,
                                payoff_end=30 + i * 10, phase="IRL", title="Cena da viagem",
                                summary="Uma história com desfecho.", narrative=.8) for i in range(6)]

        def verdicts(ids):
            return VisualBatch(results=[Verdict(
                id=key, is_valid=True, visual_score=80, layout_mode="full_cam_irl",
                payoff_timestamp_sec=20, event_summary="O grupo finalmente chega à praia.",
            ) for key in ids])

        with TemporaryDirectory(dir="temp") as scratch:
            directory = Path(scratch)
            preview = directory / "fixture.mp4"
            preview.write_bytes(b"video")

            def interrupt(task, prompt, schema, **kwargs):
                ids = json.loads(prompt.split("IDs: ")[-1])
                if ids[0] == "clip3":
                    self.assertEqual(len(list(directory.glob("vision-batch-*.json"))), 1)
                    raise RouterError("Sem chaves disponíveis agora.")
                return verdicts(ids)

            with (patch.object(PreviewDownloader, "download", return_value=preview),
                  patch.object(router, "ask", side_effect=interrupt),
                  self.assertRaisesRegex(RouterError, "Sem chaves disponíveis")):
                scout(candidates, router, plan, TOOLS, directory, window=None, progress=lambda *_: None)

            preview.unlink()
            resumed = directory / "resumed.mp4"
            resumed.write_bytes(b"new video")
            next_ids = ["clip3", "clip4", "clip5"]
            with (patch.object(PreviewDownloader, "download", return_value=resumed) as prepare,
                  patch.object(router, "ask", return_value=verdicts(next_ids)) as request):
                result = scout(candidates, router, plan, TOOLS, directory, window=None, progress=lambda *_: None)
            self.assertEqual(set(result), {item.id for item in candidates})
            self.assertEqual(len(list(directory.glob("vision-batch-*.json"))), 2)
            self.assertEqual([call.kwargs["legacy_id"] for call in prepare.call_args_list], next_ids)
            request.assert_called_once()

    def test_gemini_request_asks_for_one_and_a_half_fps(self):
        from unittest.mock import MagicMock

        router = LLMRouter(ENV)
        with TemporaryDirectory(dir="temp") as scratch:
            video = Path(scratch) / "video.mp4"
            video.write_bytes(b"test")
            with patch("google.genai.Client") as client:
                model = MagicMock()
                client.return_value.__enter__.return_value.models = model
                model.generate_content.return_value.text = '{"ok":true}'
                self.assertTrue(router.ask("vision", "Confira", Answer, videos=(video,)).ok)
                parts = model.generate_content.call_args.kwargs["contents"]
                self.assertEqual(parts[1].video_metadata.fps, 1.5)
                self.assertEqual(client.call_args.kwargs["http_options"].timeout, 240_000)

    def test_maps_dense_fifteen_hour_vod_in_bounded_batches_with_a_global_quota(self):
        router = LLMRouter(ENV)
        duration = 15 * 3600
        speech = [[start, start + 4, "[STREAMER]", "Ação, reação e emoção durante o acontecimento. " * 4]
                  for start in range(5, duration, 6)]
        history = History(choices=[Feedback(clip_id=str(i), title="Reação " * 18, phase="Época incrível " * 6,
                                            approved=True) for i in range(8)])
        seen = {PhaseMap: [], Moments: []}

        def mapper(task, prompt, schema, **kwargs):
            self.assertEqual(task, "mapping")
            self.assertLessEqual(len(prompt.encode("utf-8")), MAPPING_PROMPT_BYTES)
            payload = json.loads(prompt.split("\n", 1)[1])
            start, end = payload["janelas"][0] if schema is PhaseMap else payload["janela"]
            self.assertLessEqual(end - start, 7200)
            seen[schema].append((start, end))
            if schema is PhaseMap:
                phase = "Gameplay" if start < duration / 2 else "IRL"
                return PhaseMap(phases=[Phase(start=start, end=end, name=phase)])
            return Moments(moments=[Moment(peak=start + 60, payoff_end=start + 72, title="Virada com reação",
                                           summary="O streamer surpreende os demais.", narrative=.85)])

        with TemporaryDirectory(dir="temp") as scratch:
            folder = Path(scratch) / "nested" / "mapping"
            with patch.object(router, "ask", side_effect=mapper):
                args = (router, speech, ReplayIndex(), [], [(0, duration)], history, folder)
                candidates = map_candidates(*args, budget=None, progress=lambda *_: None)
            with patch.object(router, "ask") as request:
                self.assertEqual(map_candidates(*args, budget=None, progress=lambda *_: None), candidates)
                request.assert_not_called()
            self.assertEqual(len(list(folder.glob("mapping-*.json"))), sum(map(len, seen.values())))

        for windows in seen.values():
            self.assertGreaterEqual(len(windows), 8)
            self.assertEqual(windows[0][0], 0)
            self.assertEqual(windows[-1][1], duration)
            self.assertTrue(all(left[1] == right[0] for left, right in zip(windows, windows[1:])))
        self.assertEqual(len(candidates), 165)
        self.assertEqual(len({candidate.id for candidate in candidates}), 165)
        self.assertEqual({candidate.phase for candidate in candidates}, {"Gameplay", "IRL"})

    def test_diversity_ranges_and_exact_windows_before_hook(self):
        router = LLMRouter(ENV)
        phases = [Phase(start=0, end=3600, name="Jogo"), Phase(start=3600, end=7200, name="IRL")]
        self.assertEqual(sum(phase_quotas(phases)), 22)
        speech = [[start, start + 8, "STREAMER", "Conversa com contexto e desfecho"]
                  for start in range(100, 7100, 100)]

        def mapper(task, prompt, schema, **kwargs):
            if schema.__name__ == "PhaseMap":
                return schema(phases=phases)
            return schema(moments=[])

        chat = ReplayIndex(complete=True, seconds={105: ChatSecond(messages=5, reactions=3)})
        completed = []
        history = History(choices=[
            Feedback(clip_id="aceito", title="Uma reação", approved=True, observation="A conversa tem uma virada."),
            Feedback(clip_id="rejeitado", title="Um corte", approved=False, observation="O jogo ficou parado."),
        ])
        with TemporaryDirectory(dir="temp") as scratch:
            folder = Path(scratch)
            with patch.object(router, "ask", side_effect=mapper):
                candidates = map_candidates(router, speech, chat, [], [(0, 7200)], History(), folder,
                                            budget=None, progress=lambda *_: None)
            self.assertEqual(len(candidates), 22)
            self.assertEqual({candidate.phase for candidate in candidates}, {"Jogo", "IRL"})
            self.assertTrue(all(candidate.peak - candidate.start == 19 for candidate in candidates))
            verdicts = {candidate.id: Verdict(id=candidate.id, is_valid=True, visual_score=90,
                                              layout_mode="full_cam_irl", payoff_timestamp_sec=40,
                                              event_summary="Um participante conta a história e o grupo reage.") for candidate in candidates}

            def juror(task, prompt, schema, **kwargs):
                if schema.__name__ == "JuryReview":
                    for item in history.choices:
                        self.assertIn(item.observation, prompt)
                    batch = json.loads(prompt.split("\n", 1)[1])["candidatos"]
                    return schema.model_validate({"results": [
                        {"id": candidate["id"], "narrative": .8, "reason": "Arco completo e claro."}
                        for candidate in batch
                    ]})
                locked = json.loads(prompt.split("\n", 1)[1])
                completed.extend((row["start"], row["end"]) for row in locked)
                self.assertTrue(all(row["event_summary"] for row in locked))
                self.assertTrue(all(row["transcrição"] for row in locked))
                return schema.model_validate({"results": [
                    {"id": row["id"], "title": "Um momento diferente",
                     "hook_text": "O momento que virou todo o jogo de repente", "caption": "Veja a cena #Live"}
                    for row in locked
                ]})

            transcript = Transcript(language="pt", segments=[
                SpeechSegment(start=a, end=b, text=words, words=[]) for a, b, _, words in speech
            ])
            with patch.object(router, "ask", side_effect=juror):
                result = judge(candidates, verdicts, transcript, [], chat, Speakers(), router,
                               Weights(), history, folder, budget=None, progress=lambda *_: None)
        self.assertEqual(len(result), 20)
        self.assertEqual({item.phase for item in result}, {"Jogo", "IRL"})
        self.assertEqual([(item.start_time, item.end_time) for item in result], completed)
        self.assertTrue(all(5 <= len(item.hook_phrase.split()) <= 10 and item.hook_phrase.isupper() for item in result))
        self.assertTrue(all(item.raw_start < item.start_time < item.end_time < item.raw_end for item in result))

    def test_highest_score_wins_conflicts_and_floor_applies_before_diversity(self):
        def make(key, phase, start, peak):
            return Candidate(id=key, start=start, end=start + 35, peak=peak, payoff_end=peak + 3,
                             phase=phase, title="Uma jogada", summary="Uma jogada com desfecho.", narrative=.9)

        items = [make("forte", "Game", 50, 65), make("pior-a", "IRL", 15, 30),
                 make("pior-b", "React", 85, 100), make("abaixo", "Just Chatting", 200, 215),
                 make("IRL", "IRL", 320, 335)]
        ids = [item.id for item in _select(items, dict(zip((item.id for item in items), [95, 80, 76, 47.99, 61])))]
        self.assertEqual(ids, ["forte", "IRL"])

    def test_phase_reservations_only_take_compatible_cuts_after_floor(self):
        phases = [("Jogo", 95 - index / 10) for index in range(16)] + [
            ("Just Chatting", 61), ("React", 62), ("IRL", 63),
        ]
        items = [Candidate(id=str(index), start=index * 100, end=index * 100 + 35, peak=index * 100 + 12,
                           payoff_end=index * 100 + 25, phase=phase, title="Uma cena",
                           summary="A cena tem um acontecimento.", narrative=.8)
                 for index, (phase, _) in enumerate(phases)]
        result = _select(items, {item.id: score for item, (_, score) in zip(items, phases, strict=True)}, 15)
        self.assertEqual(len(result), 15)
        self.assertEqual({item.phase for item in result}, {"Jogo", "Just Chatting", "React", "IRL"})

    def test_natural_borders_avoid_words_and_hook_input_stays_within_window(self):
        transcript = Transcript(language="pt", segments=[
            SpeechSegment(start=7, end=18, text="antes durante depois", words=[
                SpeechSpan(start=7, end=9, text="antes"),
                SpeechSpan(start=10, end=14, text="durante"),
                SpeechSpan(start=17, end=18, text="depois"),
            ]),
            SpeechSegment(start=43, end=50, text="fim", words=[]),
        ])
        start, end = natural_window(transcript, 6, 53, 27, 40)
        self.assertFalse(10 < start < 14)
        self.assertFalse(43 < end < 50)
        self.assertEqual(window_transcript(transcript, 10, 17), [[10, 17, "durante"]])
        self.assertIsNone(natural_window(Transcript(language="pt", segments=[]), 20, 35, 22, 31))

    def test_queue_routes_to_multimodal_and_persists_vision_and_final_stage(self):
        item = item_fixture()
        config = load_configuration()[0]
        channels = ChannelsConfig(channels=[channel("youtube")])
        clip = CuratedClip.model_validate(dict(RESPONSE, phase="Gameplay",
                                               features={"narrative_score": .9},
                                               vision={"layout_mode": "full_cam_irl"}, raw_start=6.0, raw_end=85.0))

        def select(*args, progress, **kwargs):
            for stage in (3, 4, 5):
                progress(stage, 1.0, "Concluída")
            return [clip]

        with TemporaryDirectory(dir="temp") as scratch:
            root = Path(scratch)
            folder = root / item.item.streamer_slug / item.item.id
            state = StateManager(root / "processed_vods.json")
            prepared = curation.Prepared(
                curation.TranscriptArtifact(snapshot="test", duration_seconds=180, language="pt", segments=[]), []
            )
            with (patch.object(curation, "TEMP_DIR", root), patch.object(curation, "vod_directory", return_value=folder),
                  patch.object(curation, "StateManager", return_value=state),
                  patch.object(curation, "_prepare", return_value=prepared),
                  patch.object(curation, "collect_replay", return_value=ReplayIndex()),
                  patch.object(curation, "curate_multimodal", side_effect=select) as multimodal,
                  patch.object(MediaTools, "resolve", return_value=TOOLS),
                  patch.object(curation, "download_media", return_value=(folder / "video.mp4", 79.0)) as download):
                self.assertEqual(curation.curate_queue(CollectionQueue(items=[item]), config, channels, ENV), 0)
                multimodal.assert_called_once()
                saved = curation.read_curated(item)
                self.assertEqual(saved.editorial_version, EDITORIAL_VERSION)
                self.assertEqual(saved.clips[0].vision.layout_mode, "full_cam_irl")
                with state.database.connect() as connection:
                    traced = connection.execute(
                        "SELECT job.status, candidate.status FROM job JOIN candidate ON job.key = candidate.job_key",
                    ).fetchall()
                    self.assertEqual(traced, [("done", "curated")])
                self.assertEqual(saved.clips[0].features.narrative_score, .9)
                self.assertEqual(curation.read_progress(item).step, 6)
                self.assertEqual(download.call_args.kwargs["section"], (6.0, 85.0))

    def test_empty_completed_analysis_and_api_failure_have_distinct_statuses(self):
        item = item_fixture()
        config = load_configuration()[0]
        channels = ChannelsConfig(channels=[channel("youtube")])
        queue = CollectionQueue(items=[item])
        with TemporaryDirectory(dir="temp") as scratch:
            root = Path(scratch)
            folder = root / item.item.streamer_slug / item.item.id
            state = StateManager(root / "processed_vods.json")
            prepared = curation.Prepared(
                curation.TranscriptArtifact(snapshot="test", duration_seconds=180, language="pt", segments=[]), []
            )
            with (patch.object(curation, "TEMP_DIR", root), patch.object(curation, "vod_directory", return_value=folder),
                  patch.object(curation, "StateManager", return_value=state),
                  patch.object(curation, "_prepare", return_value=prepared),
                  patch.object(curation, "collect_replay", return_value=ReplayIndex()),
                  patch.object(curation, "curate_multimodal", side_effect=[RouterError("API indisponível"), []]),
                  patch.object(MediaTools, "resolve", return_value=TOOLS)):
                self.assertEqual(curation.curate_queue(queue, config, channels, ENV), 1)
                self.assertEqual(curation.read_progress(item).status, "analise_incompleta")
                self.assertEqual(state.processed_inventory(editorial_version=EDITORIAL_VERSION), set())
                self.assertEqual(curation.curate_queue(queue, config, channels, ENV), 0)
                self.assertEqual(curation.read_progress(item).status, "sem_bons_momentos")
                self.assertEqual(state.recent_history()[0].outcome, "sem_bons_momentos")

    def test_community_cuts_survive_an_editorial_quota_and_stay_on_resume(self):
        channel_config = channel("kick")
        source = vod(channel_config, "fixture", "https://kick.com/sample/videos/fixture")
        item = QueueItem(item=_finished(source, NOW))
        queue = CollectionQueue(items=[item])
        signals = mapped_community([
            {"id": "clip_one", "video_id": "fixture", "vod_offset": 114, "duration": 22,
             "view_count": 120, "title": "A reação que o chat escolheu"},
        ], source, channel_slug="sample")
        editorial_clip = CuratedClip.model_validate(RESPONSE)
        pause = QuotaWaiting("openrouter", datetime.now(GEMINI_QUOTA_ZONE) + timedelta(minutes=5))
        partial_result = PartialEditorial(str(pause), [])
        partial_result.__cause__ = pause
        config = load_configuration()[0]
        channels = ChannelsConfig(channels=[channel_config])

        with TemporaryDirectory(dir="temp") as scratch:
            root = Path(scratch)
            state = StateManager(root / "processed_vods.json")
            folder = root / source.streamer_slug / source.id
            prepared = curation.Prepared(curation.TranscriptArtifact(
                snapshot="test", duration_seconds=180, language="pt", segments=[],
            ), [])

            def transfer(_plan, directory, stem, _tools, *, section, **_kwargs):
                return directory / f"{stem}.mp4", section[1] - section[0]

            with (patch.object(curation, "TEMP_DIR", root), patch.object(curation, "vod_directory", return_value=folder),
                  patch.object(curation, "StateManager", return_value=state),
                  patch.object(curation, "_prepare", return_value=prepared),
                  patch.object(curation, "collect_replay", return_value=ReplayIndex()),
                  patch.object(curation, "community_signals", side_effect=[signals, []]),
                  patch.object(curation, "curate_multimodal", side_effect=[
                      partial_result, [editorial_clip],
                  ]), patch.object(curation, "download_media", side_effect=transfer),
                  patch.object(MediaTools, "resolve", return_value=TOOLS)):
                self.assertEqual(curation.curate_queue(queue, config, channels, ENV), 1)
                saved = curation.read_curated(item)
                self.assertEqual(len(saved.clips), 1)
                self.assertEqual(saved.clips[0].community_clip.views, 120)
                self.assertIn(saved.clips[0].media_stem, saved.downloaded)
                self.assertEqual(curation.read_progress(item).status, "WAITING_QUOTA")
                self.assertEqual(curation.read_progress(item).retry_after, pause.retry_after)
                self.assertFalse(state.recent_history())

                self.assertEqual(curation.curate_queue(queue, config, channels, ENV), 1)
                with patch.object(curation, "JobEngine", side_effect=lambda database: JobEngine(
                    database, now=lambda: pause.retry_after + timedelta(seconds=1),
                )):
                    self.assertEqual(curation.curate_queue(queue, config, channels, ENV), 0)
                saved = curation.read_curated(item)
                self.assertEqual([clip.community_clip is not None for clip in saved.clips], [True, False])
                self.assertEqual(len(saved.downloaded), 2)
                self.assertEqual(state.recent_history()[0].clips_count, 2)

    def test_partial_editorial_resume_keeps_confirmed_clips_and_media(self):
        channel_config = channel("youtube")
        item = item_fixture()
        queue = CollectionQueue(items=[item])
        confirmed = CuratedClip.model_validate(RESPONSE)
        overlapping = confirmed.model_copy(update={"end_time": confirmed.end_time + 2})
        with TemporaryDirectory(dir="temp") as scratch:
            root = Path(scratch).resolve()
            folder = root / item.item.streamer_slug / item.item.id
            state = StateManager(root / "processed_vods.json")
            prepared = curation.Prepared(curation.TranscriptArtifact(
                snapshot="test", duration_seconds=180, language="pt", segments=[],
            ), [])
            with (patch.object(curation, "TEMP_DIR", root), patch.object(curation, "vod_directory", return_value=folder),
                  patch.object(curation, "StateManager", return_value=state),
                  patch.object(curation, "_prepare", return_value=prepared),
                  patch.object(curation, "collect_replay", return_value=ReplayIndex()),
                  patch.object(curation, "_download_curated_cuts") as transfer,
                  patch.object(curation, "curate_multimodal", side_effect=[
                      PartialEditorial("HTTP 402", [confirmed]), PartialEditorial("HTTP 402", [overlapping]), [],
                  ]), patch.object(MediaTools, "resolve", return_value=TOOLS)):
                def remember_media(_plan, directory, manifest, _tools, **_options):
                    for clip in manifest.clips:
                        manifest.downloaded.setdefault(clip.media_stem, "historico.mp4")
                    curation._save_cuts(directory / "curated_clips.json", manifest, state.database)

                transfer.side_effect = remember_media
                config = load_configuration()[0]
                channels = ChannelsConfig(channels=[channel_config])
                for _ in range(2):
                    self.assertEqual(curation.curate_queue(queue, config, channels, ENV), 1)
                    saved = curation.read_curated(item)
                    self.assertEqual(saved.clips, [confirmed])
                    self.assertEqual(saved.downloaded, {confirmed.media_stem: "historico.mp4"})
                    self.assertFalse(saved.complete)
                    self.assertFalse(state.recent_history())
                self.assertEqual(transfer.call_count, 2)
                self.assertEqual(curation.curate_queue(queue, config, channels, ENV), 0)
                self.assertEqual(curation.read_curated(item).clips, [])

    def test_complete_pipeline_renders_queue_and_never_invokes_publishing(self):
        from src.pipeline import run_complete

        queue = CollectionQueue(items=[item_fixture()])
        config = load_configuration()[0]
        channels = ChannelsConfig(channels=[channel("youtube")])
        environment = EnvironmentConfig(openrouter_api_keys="c")
        with (patch.object(curation, "curate_queue", return_value=0) as curate,
              patch.object(curation, "queued_manifests", return_value={Path("clip.json")}),
              patch("src.editor.curated_processing.render_curated", return_value=0) as render,
              patch("src.uploader.scheduler.run_stage_four") as publish):
            self.assertEqual(run_complete(config, channels, environment, queue), 0)
        curate.assert_called_once_with(queue, config, channels, environment)
        render.assert_called_once_with(config, channels, manifests={Path("clip.json")})
        publish.assert_not_called()

    def test_acoustics_exclude_other_speakers(self):
        voices = Speakers(turns=[
            Turn(start=0, end=5, speaker="STREAMER", level=-25, pitch=140),
            Turn(start=5, end=10, speaker="STREAMER", level=-15, pitch=170),
            Turn(start=10, end=15, speaker="JOGO_MIDIA", level=0, pitch=800),
        ])
        self.assertEqual(voices.label(11, 14), "JOGO_MIDIA")
        self.assertIsNone(voices.strength(10, 15))
        self.assertGreater(voices.strength(5, 10), voices.strength(0, 5))
