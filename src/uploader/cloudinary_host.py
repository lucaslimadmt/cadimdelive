"""Hospedagem temporária dos vídeos aprovados no Cloudinary Free."""

import re
from decimal import Decimal, InvalidOperation
from hashlib import file_digest, sha256
from pathlib import Path
from time import time
from urllib.parse import urlsplit

import httpx

from src.uploader.publication import PlatformUnavailable, UploadError
from src.utils.config import EnvironmentConfig
from src.utils.cost_policy import CostBlocked, require

MAX_VIDEO_BYTES = 100_000_000
FREE_CREDIT_LIMIT = Decimal(25)
BYTES_PER_CREDIT = Decimal(1_000_000_000)
# Reserva um crédito para atualizações atrasadas no relatório e outras leituras do MP4.
CREDIT_MARGIN = Decimal(1)
_ASSET_ID = re.compile(r"cadim/[0-9a-f]{64}")


class CloudinaryHost:
    def __init__(self, environment: EnvironmentConfig) -> None:
        cloud = environment.cloudinary_cloud_name
        if (not cloud or not re.fullmatch(r"[a-zA-Z0-9_-]+", cloud) or not environment.cloudinary_api_key
            or not environment.cloudinary_api_secret):
            raise PlatformUnavailable("Informe o Cloud Name, a API Key e a API Secret do Cloudinary no Cadim.")
        self.cloud = cloud
        self.key = environment.cloudinary_api_key.get_secret_value()
        self.secret = environment.cloudinary_api_secret.get_secret_value()
        self.url = f"https://api.cloudinary.com/v1_1/{cloud}"
        self._remaining_credits: Decimal | None = None

    def check(self) -> None:
        try:
            require("cloudinary", "connection")
            response = httpx.get(f"{self.url}/usage", auth=(self.key, self.secret), timeout=15)
            response.raise_for_status()
            usage = response.json()
        except CostBlocked as error:
            raise PlatformUnavailable(str(error)) from None
        except (httpx.HTTPError, ValueError) as error:
            raise PlatformUnavailable("Falha ao consultar a franquia Cloudinary. Confira a conta e as credenciais.") from error
        try:
            credits = usage["credits"]
            limit, used = Decimal(str(credits["limit"])), Decimal(str(credits["usage"]))
            if str(usage["plan"]).strip().casefold() != "free" or limit != FREE_CREDIT_LIMIT or not used.is_finite() or used < 0:
                raise ValueError
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise PlatformUnavailable("R$0 | O Cloudinary não confirmou o plano Free e seus créditos.") from None
        remaining = limit - used
        self._remaining_credits = remaining if self._remaining_credits is None else min(remaining, self._remaining_credits)
        if self._remaining_credits <= CREDIT_MARGIN:
            raise PlatformUnavailable("Franquia do Cloudinary Free sem margem disponível. O clipe continua na fila do Cadim.")

    def _signed(self, parameters: dict[str, str]) -> dict[str, str]:
        signed = {**parameters, "timestamp": str(int(time()))}
        material = "&".join(f"{key}={signed[key]}" for key in sorted(signed))
        signature = sha256((material + self.secret).encode()).hexdigest()
        return {**signed, "api_key": self.key, "signature": signature}

    def upload(self, media: Path, *, identity: str) -> tuple[str, str]:
        try:
            require("cloudinary", "storage")
        except CostBlocked as error:
            raise PlatformUnavailable(str(error)) from None
        size = media.stat().st_size
        if not 0 < size <= MAX_VIDEO_BYTES:
            raise UploadError("O plano Free do Cloudinary aceita MP4s de até 100 MB. Use um clipe menor para o TikTok.")
        self.check()
        # Débito estimado para armazenamento e dois downloads antes de o relatório refletir o lote.
        estimated_credits = Decimal(size * 3) / BYTES_PER_CREDIT
        assert self._remaining_credits is not None
        if self._remaining_credits - estimated_credits < CREDIT_MARGIN:
            raise PlatformUnavailable("Créditos insuficientes no Cloudinary Free. O clipe continua na fila do Cadim.")
        self._remaining_credits -= estimated_credits
        with media.open("rb") as source:
            digest = file_digest(source, "sha256").hexdigest()
            source.seek(0)
            asset_id = f"cadim/{sha256(f'{identity}/{digest}'.encode()).hexdigest()}"
            try:
                response = httpx.post(
                    f"{self.url}/video/upload",
                    data=self._signed({"public_id": asset_id, "overwrite": "false", "backup": "false"}),
                    files={"file": ("clip.mp4", source, "video/mp4")},
                    timeout=httpx.Timeout(90, connect=15, write=120),
                )
                response.raise_for_status()
                result = response.json()
                url = result.get("secure_url") or ""
                address = urlsplit(url)
            except (httpx.HTTPError, ValueError, AttributeError, TypeError) as error:
                raise PlatformUnavailable("O Cloudinary recusou o MP4 ou não respondeu. Confira a conta e a franquia Free.") from error
        if (result.get("public_id") != asset_id or address.scheme != "https" or address.netloc != "res.cloudinary.com"
            or not address.path.startswith(f"/{self.cloud}/video/upload/") or not address.path.endswith(".mp4")):
            raise UploadError("O Cloudinary não devolveu um link público válido para o MP4.")
        return url, f"{self.cloud}/{asset_id}"

    def remove(self, reference: str) -> None:
        cloud, _, asset_id = reference.partition("/")
        if cloud != self.cloud or not _ASSET_ID.fullmatch(asset_id):
            raise UploadError("A cópia temporária pertence a outro ambiente Cloudinary.")
        try:
            require("cloudinary", "maintenance")
            response = httpx.post(f"{self.url}/video/destroy",
                                  data=self._signed({"public_id": asset_id, "invalidate": "true"}), timeout=20)
            response.raise_for_status()
            if response.json().get("result") not in {"ok", "not found"}:
                raise UploadError("O Cloudinary não confirmou a limpeza da cópia temporária.")
        except CostBlocked as error:
            raise UploadError(str(error)) from None
        except (httpx.HTTPError, ValueError, AttributeError) as error:
            raise UploadError("A limpeza da cópia temporária no Cloudinary ficou pendente.") from error
