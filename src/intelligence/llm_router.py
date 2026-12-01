"""Roteamento de tarefas com credenciais rotativas e falhas isoladas."""

from collections.abc import Callable, Iterator
from base64 import b64encode
from datetime import UTC, datetime, time, timedelta
import json
from math import isfinite
from pathlib import Path
import re
from time import monotonic, time as epoch_time
from typing import Literal, TypeVar
from zoneinfo import ZoneInfo

import httpx
from loguru import logger
from pydantic import BaseModel, SecretStr, ValidationError

from src.intelligence.local_inference import local_chat
from src.utils.config import EnvironmentConfig
from src.utils.cost_policy import CostBlocked, QuotaStore, QuotaWaiting, allowed, free_openrouter_model, require, zero_pricing
from src.utils.provider_conflicts import log_conflict

try:
    from httpx2 import ReadTimeout as SDKReadTimeout
except ImportError:
    SDKReadTimeout = httpx.ReadTimeout

Result = TypeVar("Result", bound=BaseModel)
Provider = Literal["gemini", "groq", "openrouter"]
Task = Literal["mapping", "vision", "jury", "editorial"]
Modality = Literal["text", "image", "video"]
VISION_FPS = 1.5
VISION_BATCH_SIZE = 3
VISION_READ_TIMEOUT = 240
GEMINI_PRIMARY = "gemini-3.6-flash"
GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"
GEMINI_COOLDOWN = 65
MAX_RATE_COOLDOWN = 1800
MODEL_COOLDOWN = 180
GEMINI_QUOTA_ZONE = ZoneInfo("America/Los_Angeles")
KEY_TEST_TIMEOUT = 30
READ_TIMEOUTS = (SDKReadTimeout, httpx.ReadTimeout, TimeoutError)
GROQ_LEGACY = ("llama-3.3-70b-versatile", "llama-3.1-8b-instant")
GROQ_ACTIVE = ("openai/gpt-oss-120b", "openai/gpt-oss-20b")
OPENROUTER_FREE = "openrouter/free"
MAPPING_PROMPT_BYTES = 12_000
MODELS: dict[Provider, tuple[str, ...]] = {
    "gemini": (GEMINI_PRIMARY,),
    "groq": GROQ_LEGACY + GROQ_ACTIVE,
    "openrouter": (OPENROUTER_FREE,),
}
ROUTES: dict[Task, tuple[Provider, ...]] = {
    "mapping": ("groq", "openrouter", "gemini"),
    "vision": ("gemini", "openrouter"),
    "jury": ("openrouter", "groq"),
    "editorial": ("openrouter", "groq", "gemini"),
}
CHAT_URL = {
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
}
KEY_URL = {
    "groq": CHAT_URL["groq"] + "/models",
    "openrouter": CHAT_URL["openrouter"] + "/key",
}


class RouterError(RuntimeError):
    """Nenhuma rota disponível entregou uma resposta utilizável."""


def _keys(env: EnvironmentConfig) -> dict[Provider, tuple[SecretStr, ...]]:
    gemini = env.gemini_api_keys or ((env.gemini_api_key,) if env.gemini_api_key else ())
    return {"gemini": gemini, "groq": env.groq_api_keys, "openrouter": env.openrouter_api_keys}


class KeyStatus(BaseModel):
    provider: Provider
    number: int
    ok: bool
    detail: str


def gemini_schema(model: type[BaseModel]) -> dict:
    # A gramática do Google limita a combinação de limites de comprimento,
    # regex e intervalos numéricos. O Pydantic continua validando esses limites.
    constraints = {"minItems", "maxItems", "minLength", "maxLength", "minimum", "maximum",
                   "exclusiveMinimum", "exclusiveMaximum", "pattern", "multipleOf"}

    def simplify(schema: dict) -> dict:
        result = {key: value for key, value in schema.items() if key not in constraints}
        for key in ("properties", "$defs"):
            if key in result:
                result[key] = {name: simplify(value) for name, value in result[key].items()}
        for key in ("anyOf", "oneOf", "allOf", "prefixItems"):
            if key in result:
                result[key] = [simplify(value) for value in result[key]]
        for key in ("items", "additionalProperties"):
            if isinstance(result.get(key), dict):
                result[key] = simplify(result[key])
        return result

    return simplify(model.model_json_schema())


def _status(error: Exception) -> int | None:
    status = getattr(getattr(error, "response", None), "status_code", None) or getattr(error, "code", None)
    return status if isinstance(status, int) else None


def _daily_quota(error: Exception) -> bool:
    payload = getattr(error, "details", None)
    response = getattr(error, "response", None)
    if not isinstance(payload, dict) and response is not None:
        try:
            payload = response.json()
        except ValueError:
            pass
    body = payload.get("error", payload) if isinstance(payload, dict) else {}
    if not isinstance(body, dict):
        return False
    descriptions = [str(body.get("message", "")), str(getattr(error, "message", ""))]
    for detail in body.get("details", []) or []:
        if not isinstance(detail, dict):
            continue
        for violation in detail.get("violations", []) or []:
            if isinstance(violation, dict):
                descriptions.extend(str(violation.get(field, "")) for field in ("quotaId", "quotaMetric"))
        if isinstance(metadata := detail.get("metadata"), dict):
            descriptions.extend(str(metadata.get(field, "")) for field in ("quota_limit", "quota_metric"))
    return any(re.search(r"per[-_ ]?day|daily|\b[rt]pd\b|per[-_ ]?24[-_ ]?hours?", text, re.I)
               for text in descriptions)


def _retry_seconds(error: Exception) -> float:
    headers = getattr(getattr(error, "response", None), "headers", {})
    try:
        retry = float(headers.get("retry-after", 0))
        reset = float(headers.get("x-ratelimit-reset", 0))
    except (TypeError, ValueError):
        return 0
    if reset > 1e12:
        reset /= 1000
    return max(0, retry if isfinite(retry) else 0, reset - epoch_time() if isfinite(reset) else 0)


def _upstream_rate_limit(error: Exception) -> bool:
    response = getattr(error, "response", None)
    if response is None:
        return False
    try:
        return response.json()["error"]["metadata"]["limit_source"] == "upstream_provider_shared_pool"
    except (KeyError, TypeError, ValueError):
        return False


def _quota_reset() -> datetime:
    tomorrow = datetime.now(GEMINI_QUOTA_ZONE).date() + timedelta(days=1)
    return datetime.combine(tomorrow, time.min, tzinfo=GEMINI_QUOTA_ZONE)


def _gemini_model_order(model: str) -> tuple:
    match = re.match(r"gemini-(\d+)\.(\d+)", model)
    major, minor = map(int, match.groups()) if match else (0, 0)
    return ("preview" in model or "exp" in model, "lite" in model, -major, -minor, model)


def discover_gemini_models(key: str, budget: Callable[[float], float]) -> tuple[str, ...]:
    require("gemini", "inference")
    params: dict[str, str | int] = {"pageSize": 1000}
    models: set[str] = set()
    seen: set[str] = set()
    while True:
        response = httpx.get(GEMINI_MODELS_URL, headers={"x-goog-api-key": key}, params=params, timeout=budget(30))
        response.raise_for_status()
        data = response.json()
        for item in data.get("models", []):
            model = item.get("name", "").removeprefix("models/")
            if (re.fullmatch(r"gemini-[a-z0-9.-]+", model) and "flash" in model
                    and not model.startswith(("gemini-2.5-flash", "gemini-2.0-flash"))
                    and not set(model.split("-")) & {"image", "tts", "audio", "live", "transcribe"}
                    and "generateContent" in item.get("supportedGenerationMethods", [])
                    and not item.get("deprecated") and model != GEMINI_PRIMARY):
                models.add(model)
        token = data.get("nextPageToken")
        if not token or token in seen:
            return tuple(sorted(models, key=_gemini_model_order))
        seen.add(token)
        params = {**params, "pageToken": token}


def _test_gemini_key(key: str) -> tuple[bool, str]:
    require("gemini", "inference")
    deadline = monotonic() + KEY_TEST_TIMEOUT

    def remaining(maximum: float) -> float:
        timeout = min(deadline - monotonic(), maximum)
        if timeout <= 0:
            raise TimeoutError
        return timeout

    def probe(model: str, timeout: float) -> None:
        response = httpx.post(
            f"{GEMINI_MODELS_URL}/{model}:generateContent", headers={"x-goog-api-key": key}, timeout=timeout,
            json={"contents": [{"parts": [{"text": "Responda apenas OK."}]}],
                  "generationConfig": {"maxOutputTokens": 256}},
        )
        if not response.is_success:
            raise httpx.HTTPStatusError("Falha ao testar Gemini", request=httpx.Request("POST", GEMINI_MODELS_URL),
                                        response=response)

    model = GEMINI_PRIMARY
    try:
        try:
            probe(model, KEY_TEST_TIMEOUT)
        except httpx.HTTPStatusError as error:
            if _status(error) not in {404, 503}:
                raise
            for alternative in discover_gemini_models(key, remaining):
                model = alternative
                try:
                    probe(model, remaining(KEY_TEST_TIMEOUT))
                except httpx.HTTPStatusError as fallback_error:
                    if _status(fallback_error) not in {404, 503}:
                        raise
                else:
                    break
            else:
                return False, f"{GEMINI_PRIMARY}: HTTP {_status(error)} · nenhum Flash alternativo respondeu"
        return True, f"Autenticada e testada com {model}"
    except (httpx.TimeoutException, TimeoutError):
        return False, f"{model}: tempo de resposta excedido"
    except httpx.HTTPStatusError as error:
        detail = " · cota diária esgotada" if _status(error) == 429 and _daily_quota(error) else ""
        return False, f"{model}: HTTP {_status(error)}{detail}"
    except (httpx.RequestError, ValueError, TypeError, AttributeError):
        return False, "Serviço inacessível"


def test_keys(env: EnvironmentConfig) -> list[KeyStatus]:
    from concurrent.futures import ThreadPoolExecutor

    def check(item: tuple[Provider, int, SecretStr]) -> KeyStatus:
        provider, number, secret = item
        try:
            require(provider, "inference")
            if provider == "gemini":
                ok, detail = _test_gemini_key(secret.get_secret_value())
            else:
                header = {"Authorization": f"Bearer {secret.get_secret_value()}"}
                response = httpx.get(KEY_URL[provider], headers=header, timeout=KEY_TEST_TIMEOUT)
                detail = "Autenticada" if response.is_success else f"HTTP {response.status_code}"
                ok = response.is_success
        except CostBlocked as error:
            detail, ok = str(error), False
        except httpx.RequestError:
            detail, ok = "Serviço inacessível", False
        return KeyStatus(provider=provider, number=number, ok=ok, detail=detail)

    items = [(provider, index, key) for provider, keys in _keys(env).items() for index, key in enumerate(keys, 1)]
    with ThreadPoolExecutor(max_workers=min(12, max(1, len(items)))) as pool:
        return list(pool.map(check, items))


class LLMRouter:
    def __init__(self, env: EnvironmentConfig, *, heartbeat: Callable[[str], None] | None = None) -> None:
        self.keys = _keys(env)
        self.keys["openrouter"] = self.keys["openrouter"][:1]
        self.local_model = env.ollama_model if env.ollama_local_enabled else None
        self.quota = QuotaStore()
        self.indices = dict.fromkeys(self.keys, 0)
        self.heartbeat = heartbeat
        self._groq_catalogs: dict[int, set[str] | None] = {}
        self._gemini_catalogs: dict[int, tuple[str, ...]] = {}
        self._gemini_disabled: set[int] = set()
        self._gemini_cooldown: dict[int, float] = {}
        self._gemini_daily: dict[int, datetime] = {}
        self._free_catalog: tuple[float, list[dict]] | None = None
        self._missing_models: set[tuple[Provider, str, int]] = set()
        self._key_cooldown: dict[tuple[Provider, int], float] = {}
        self._rate_streak: dict[tuple[Provider, int], int] = {}
        self._disabled_keys: set[tuple[Provider, int]] = set()
        self._model_cooldown: dict[tuple[Provider, str, Modality, type[BaseModel]], float] = {}

    def _key_block(self, provider: Provider, position: int) -> str | None:
        if provider == "gemini":
            return self._gemini_block(position)
        identity = (provider, position)
        if identity in self._disabled_keys:
            return "chave desativada nesta sessão"
        until = self._key_cooldown.get(identity, 0)
        if until > (now := monotonic()):
            return f"em pausa por {until - now:.0f}s"
        return None

    def _key_failure(self, provider: Provider, position: int, error: Exception, status: int | None) -> str | None:
        if provider == "gemini":
            return self._gemini_failure(position, error, status)
        identity = (provider, position)
        if status == 401:
            self._disabled_keys.add(identity)
            return "chave desativada nesta sessão"
        if status == 429:
            streak = self._rate_streak[identity] = min(6, self._rate_streak.get(identity, 0) + 1)
            wait = max(_retry_seconds(error), min(MAX_RATE_COOLDOWN, 65 * 2 ** (streak - 1)))
            self._key_cooldown[identity] = monotonic() + wait
            return f"chave em pausa por {wait:.0f}s"
        if isinstance(error, READ_TIMEOUTS):
            self._key_cooldown[identity] = monotonic() + 65
            return "chave em pausa por 65s"
        return None

    def _gemini_block(self, position: int) -> str | None:
        if position in self._gemini_disabled:
            return "HTTP 401 (desativada nesta sessão)"
        reset = self._gemini_daily.get(position)
        if reset and datetime.now(GEMINI_QUOTA_ZONE) < reset:
            return "HTTP 429 (cota diária esgotada)"
        if self._gemini_cooldown.get(position, 0) > monotonic():
            return "em pausa por cota por minuto ou timeout"
        return None

    def _gemini_failure(self, position: int, error: Exception, status: int | None) -> str | None:
        if status == 401:
            self._gemini_disabled.add(position)
            return "chave desativada nesta sessão"
        if status == 429 and _daily_quota(error):
            self._gemini_daily[position] = _quota_reset()
            return "cota diária esgotada até meia-noite no horário do Pacífico"
        if status == 429 or isinstance(error, READ_TIMEOUTS):
            wait = max(GEMINI_COOLDOWN, _retry_seconds(error))
            self._gemini_cooldown[position] = monotonic() + wait
            return f"chave em pausa por {wait:.0f}s"
        return None

    @staticmethod
    def _catalog(provider: Provider, budget: Callable[[float], float] | None,
                 key: SecretStr | None = None) -> list[dict] | None:
        timeout = budget(6) if budget else 6
        headers = {"Authorization": f"Bearer {key.get_secret_value()}"} if key else {}
        try:
            response = httpx.get(CHAT_URL[provider] + "/models", headers=headers, timeout=timeout)
            response.raise_for_status()
            entries = response.json().get("data")
            if isinstance(entries, list):
                return [entry for entry in entries if isinstance(entry, dict) and isinstance(entry.get("id"), str)]
        except (httpx.HTTPError, ValueError, AttributeError) as error:
            detail = f"HTTP {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError) else type(error).__name__
            if _status(error) == 409:
                log_conflict(provider, "models.list", "catalog_conflict")
            logger.warning("IA | {} | catálogo de modelos indisponível ({})", provider, detail)
        return None

    def _models(self, provider: Provider, budget: Callable[[float], float] | None,
                modality: Modality = "text") -> Iterator[str]:
        if provider == "groq":
            for position, key in enumerate(self.keys[provider]):
                if position not in self._groq_catalogs:
                    catalog = self._catalog(provider, budget, key)
                    self._groq_catalogs[position] = None if catalog is None else {entry["id"] for entry in catalog}
        if provider != "openrouter" or modality != "video":
            yield from MODELS[provider]
        if provider == "gemini":
            alternatives = set()
            for position, key in enumerate(self.keys[provider]):
                if self._gemini_block(position):
                    continue
                if position not in self._gemini_catalogs:
                    try:
                        self._gemini_catalogs[position] = discover_gemini_models(
                            key.get_secret_value(), budget or (lambda seconds: seconds),
                        )
                    except (httpx.HTTPError, TimeoutError, ValueError, TypeError, AttributeError) as error:
                        status = _status(error)
                        if status == 409:
                            log_conflict(provider, "models.list", "catalog_conflict")
                        action = self._gemini_failure(position, error, status)
                        detail = f"HTTP {status}" if status else type(error).__name__
                        logger.warning("IA | gemini | chave {} | catálogo indisponível: {}{}",
                                       position + 1, detail, f" · {action}" if action else "")
                        continue
                alternatives.update(self._gemini_catalogs[position])
            yield from sorted(alternatives, key=_gemini_model_order)
        elif provider == "openrouter":
            if all(self._key_block(provider, position) for position in range(len(self.keys[provider]))):
                return
            if self._free_catalog is None or monotonic() >= self._free_catalog[0]:
                entries = self._catalog(provider, budget) or []
                self._free_catalog = (monotonic() + (300 if entries else 30), entries)
            families = ("deepseek", "qwen", "llama")
            candidates = {}
            for entry in self._free_catalog[1]:
                model = entry["id"]
                architecture = entry.get("architecture") or {}
                if (free_openrouter_model(model) and model != OPENROUTER_FREE and zero_pricing(entry.get("pricing"))
                        and modality in (architecture.get("input_modalities") or ["text"])
                        and "text" in (architecture.get("output_modalities") or ["text"])):
                    candidates[model] = next((index for index, family in enumerate(families)
                                              if family in model.casefold()), len(families))
            yield from sorted(candidates, key=lambda model: (candidates[model], model))[:6]

    def _request(self, provider: Provider, model: str, key: str, prompt: str,
                 schema: type[BaseModel], videos: tuple[Path, ...], timeout: float, task: Task, *,
                 images: tuple[Path, ...] = ()) -> str:
        require(provider, "inference")
        if provider == "openrouter" and not free_openrouter_model(model):
            raise CostBlocked("R$0 | modelo OpenRouter fora da lista gratuita.")
        if provider == "gemini":
            from google import genai
            from google.genai import types

            content = [prompt]
            for image in images:
                content.append(types.Part(inline_data=types.Blob(data=image.read_bytes(), mime_type="image/jpeg")))
            for video in videos:
                content.append(types.Part(
                    inline_data=types.Blob(data=video.read_bytes(), mime_type="video/mp4"),
                    video_metadata=types.VideoMetadata(fps=VISION_FPS),
                ))
            with genai.Client(api_key=key, http_options=types.HttpOptions(
                timeout=max(1, int(timeout * 1000)), retry_options=types.HttpRetryOptions(attempts=1),
            )) as client:
                result = client.models.generate_content(
                    model=model, contents=content,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json", response_json_schema=gemini_schema(schema),
                        temperature=0.2, max_output_tokens=4096 if task == "mapping" else 12000,
                    ),
                )
            return result.text or ""
        if task in {"editorial", "vision"}:
            prompt += "\nResponda em JSON conforme este esquema: " + json.dumps(gemini_schema(schema), ensure_ascii=False)
        content = prompt
        if images or videos:
            content = [{"type": "text", "text": prompt}]
            for kind, mime, paths in (("image_url", "image/jpeg", images), ("video_url", "video/mp4", videos)):
                content.extend({"type": kind, kind: {"url": f"data:{mime};base64,{b64encode(path.read_bytes()).decode('ascii')}"}}
                               for path in paths)
        payload = {
            "model": model, "messages": [{"role": "user", "content": content}],
            "response_format": {"type": "json_object"}, "temperature": 0.2,
        }
        if provider == "groq":
            payload["max_completion_tokens"] = 3072 if task == "mapping" else 4096
            if model in GROQ_ACTIVE:
                payload["reasoning_effort"] = "low"
        else:
            payload["max_tokens"] = 3072 if task == "mapping" else 4096
            payload["provider"] = {"max_price": {"prompt": 0, "completion": 0, "request": 0, "image": 0}}
        response = httpx.post(CHAT_URL[provider] + "/chat/completions",
                              headers={"Authorization": f"Bearer {key}"}, json=payload, timeout=timeout)
        response.raise_for_status()
        return response.json()["choices"][0]["message"]["content"] or ""

    def ask(self, task: Task, prompt: str, schema: type[Result], *,
            videos: tuple[Path, ...] = (), images: tuple[Path, ...] = (),
            budget: Callable[[float], float] | None = None) -> Result:
        try:
            return self._ask_remote(task, prompt, schema, videos=videos, images=images, budget=budget)
        except (RouterError, QuotaWaiting):
            if not self.local_model or images or videos or task == "vision":
                raise
            try:
                timeout = budget(30) if budget else 30
                return schema.model_validate_json(local_chat(self.local_model, prompt, schema, timeout))
            except (httpx.HTTPError, CostBlocked, ValidationError, KeyError, TypeError, AttributeError, ValueError) as error:
                logger.info("IA | Ollama local indisponível ({})", type(error).__name__)
            raise

    def _ask_remote(self, task: Task, prompt: str, schema: type[Result], *,
                    videos: tuple[Path, ...], images: tuple[Path, ...],
                    budget: Callable[[float], float] | None) -> Result:
        if videos and (task not in {"vision", "editorial"} or len(videos) > VISION_BATCH_SIZE
                       or sum(v.stat().st_size for v in videos) > 12_000_000):
            raise ValueError(f"Lotes de visão aceitam até {VISION_BATCH_SIZE} prévias e 12 MB.")
        if images and (task != "editorial" or len(images) > 4 or sum(p.stat().st_size for p in images) > 2_000_000):
            raise ValueError("A curadoria aceita até quatro quadros JPEG e 2 MB por bloco.")
        if task == "mapping" and len(prompt.encode("utf-8")) > MAPPING_PROMPT_BYTES:
            raise ValueError(f"O prompt de mapeamento excede {MAPPING_PROMPT_BYTES} bytes.")
        failures = []
        max_timeout = VISION_READ_TIMEOUT if videos else 90
        modality: Modality = "video" if videos else "image" if images else "text"
        routes = ROUTES["vision"] if videos else ROUTES[task]
        if task == "editorial":
            deadline = monotonic() + (105 if videos else 50)
            max_timeout = 65 if videos else 25
            parent_budget = budget

            def editorial_budget(seconds: float) -> float:
                remaining = min(seconds, deadline - monotonic())
                if remaining <= 0:
                    details = " | ".join(failures[-4:])
                    raise RouterError("Tempo limite deste bloco de curadoria atingido." + (f" {details}" if details else ""))
                return parent_budget(remaining) if parent_budget else remaining

            budget = editorial_budget
            if modality == "text":
                routes = ROUTES["mapping"]
        for provider in routes:
            if provider == "groq" and modality != "text":
                continue
            keys = self.keys[provider]
            if not keys:
                continue
            if not allowed(provider, "inference"):
                failures.append(f"{provider}: bloqueado pela política R$0")
                continue
            if provider == "openrouter":
                self.quota.check(provider)
            blocked_keys = [self._key_block(provider, position) for position in range(len(keys))]
            if all(blocked_keys):
                failures.append(f"{provider}: todas as chaves em pausa ou indisponíveis")
                continue
            for model in self._models(provider, budget, modality):
                model_key = (provider, model, modality, schema)
                if self._model_cooldown.get(model_key, 0) > monotonic():
                    continue
                # Troca de chave entre lotes e em caso de indisponibilidade da chave corrente.
                for _ in keys:
                    position = self.indices[provider] % len(keys)
                    self.indices[provider] += 1
                    if (provider, model, position) in self._missing_models:
                        continue
                    if self._key_block(provider, position):
                        continue
                    if provider == "gemini":
                        if model != GEMINI_PRIMARY and model not in self._gemini_catalogs.get(position, ()):
                            continue
                    if provider == "groq":
                        available = self._groq_catalogs[position]
                        if (available is not None and model not in available
                                or available is None and model in GROQ_LEGACY):
                            continue
                    timeout = budget(max_timeout) if budget else max_timeout
                    if self.heartbeat:
                        self.heartbeat(f"{provider} · {model} · chave {position + 1}")
                    try:
                        arguments = (provider, model, keys[position].get_secret_value(), prompt, schema, videos, timeout, task)
                        response = self._request(*arguments, images=images) if images else self._request(*arguments)
                        self._rate_streak.pop((provider, position), None)
                        return schema.model_validate_json(response)
                    except Exception as error:
                        status = _status(error)
                        if status == 409:
                            category = "inline_conflict" if provider == "gemini" and (videos or images) else "request_conflict"
                            log_conflict(provider, "generateContent" if provider == "gemini" else "chat/completions", category)
                        if provider == "openrouter" and status == 429 and not _upstream_rate_limit(error):
                            delay = min(30 * 86400, max(_retry_seconds(error), 86400 if _daily_quota(error) else 65))
                            raise self.quota.defer(provider, datetime.now(UTC) + timedelta(seconds=delay)) from None
                        if status is None and not isinstance(
                            error, (*READ_TIMEOUTS, httpx.HTTPError, ValidationError, KeyError, ValueError),
                        ):
                            raise
                        if isinstance(error, READ_TIMEOUTS):
                            detail = f"timeout de leitura (limite de {timeout:.0f}s)"
                        else:
                            detail = f"HTTP {status}" if status else type(error).__name__
                        upstream_limit = provider == "openrouter" and status == 429 and _upstream_rate_limit(error)
                        if not upstream_limit:
                            if action := self._key_failure(provider, position, error, status):
                                detail += f" · {action}"
                        payment_block = provider == "openrouter" and status == 402
                        pause_model = (upstream_limit or payment_block or isinstance(error, (ValidationError, KeyError))
                                       or status in {400, 409, 502, 503, 504})
                        if payment_block:
                            detail += " · solicitação recusada com teto R$0"
                        if pause_model:
                            wait = max(MODEL_COOLDOWN, _retry_seconds(error))
                            self._model_cooldown[model_key] = monotonic() + wait
                            detail += f" · modelo em pausa por {wait:.0f}s para este tipo de resposta"
                    failures.append(f"{provider}/{model}: {detail}")
                    logger.warning("IA | {} | modelo {} | chave {} | {} | prompt={} bytes",
                                   provider, model, position + 1, detail, len(prompt.encode("utf-8")))
                    if status == 404:
                        self._missing_models.add((provider, model, position))
                    if status == 413 or pause_model:
                        break
        gemini = self.keys["gemini"]
        if gemini and task in {"editorial", "vision"} and all(
            position in self._gemini_daily or position in self._gemini_disabled for position in range(len(gemini))
        ) and self._gemini_daily:
            reset = min(self._gemini_daily.values()).astimezone(ZoneInfo("America/Sao_Paulo"))
            stage = "A confirmação em vídeo ficou pendente." if videos else "A descoberta ficou pendente."
            raise RouterError(f"{stage} Cota diária do Gemini esgotada. Renovação prevista em {reset:%d/%m às %H:%M} "
                              "no horário de Brasília. Os blocos concluídos serão reaproveitados ao retomar.")
        raise RouterError("Nenhuma rota respondeu. " + ("; ".join(failures[-8:]) or "Confira as chaves em Configurações."))
