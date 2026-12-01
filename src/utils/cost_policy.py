"""Trava R$0 e estado local de cotas para os provedores do Cadim."""

import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from filelock import FileLock, Timeout
from pydantic import AwareDatetime, TypeAdapter, ValidationError

from src.utils.atomic_files import atomic_write_text
from src.utils.paths import STATE_DIR


class CostBlocked(RuntimeError):
    """A operação não tem custo zero verificável."""


class QuotaWaiting(RuntimeError):
    def __init__(self, provider: str, retry_after: datetime) -> None:
        self.provider, self.retry_after = provider, retry_after
        super().__init__(f"WAITING_QUOTA | {provider} | retomar após {retry_after.isoformat()}")


# As operações marcadas como consulta não criam mídia nem transferem arquivos.
PROVIDERS = {
    "local": frozenset({"inference", "asr", "render"}),
    "openrouter": frozenset({"inference", "catalog", "connection"}),
    "youtube": frozenset({"publish", "connection"}),
    "drive": frozenset({"backup"}),  # CLI exige projeto Standard sem billing antes de chamar a API.
    "telegram": frozenset({"standard"}),
    "buffer": frozenset({"connection", "publish"}),  # BufferPublisher confirma a franquia antes do envio.
    "gemini": frozenset(),
    "groq": frozenset(),
    "cloudinary": frozenset({"connection", "storage", "maintenance"}),
    "r2": frozenset(),
}


def allowed(provider: str, operation: str) -> bool:
    return operation in PROVIDERS.get(provider, ())


def require(provider: str, operation: str) -> None:
    if not allowed(provider, operation):
        raise CostBlocked(f"R$0 | {provider} | {operation} bloqueada: custo zero não verificável.")


def free_openrouter_model(model: str) -> bool:
    return model == "openrouter/free" or re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+:free", model) is not None


def zero_pricing(prices: object) -> bool:
    if not isinstance(prices, dict) or not {"prompt", "completion"} <= prices.keys():
        return False
    try:
        return all(not isinstance(value, bool) and Decimal(str(value)) == 0 for value in prices.values())
    except InvalidOperation:
        return False


_QUOTAS = TypeAdapter(dict[str, AwareDatetime])


class QuotaStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else STATE_DIR / "provider_quotas.json"
        self.lock = FileLock(str(self.path.with_suffix(".lock")), timeout=3)

    def _read(self) -> dict[str, datetime]:
        try:
            return _QUOTAS.validate_json(self.path.read_bytes())
        except FileNotFoundError:
            return {}

    def check(self, provider: str) -> None:
        try:
            with self.lock:
                reset = self._read().get(provider)
        except (OSError, ValidationError, Timeout):
            raise CostBlocked("R$0 | estado de cotas indisponível. Nenhuma inferência externa foi iniciada.") from None
        if reset and datetime.now(UTC) < reset:
            raise QuotaWaiting(provider, reset)

    def defer(self, provider: str, reset: datetime) -> QuotaWaiting:
        try:
            with self.lock:
                quotas = self._read()
                quotas[provider] = reset = max(quotas.get(provider, reset), reset)
                atomic_write_text(self.path, _QUOTAS.dump_json(quotas).decode("utf-8") + "\n")
        except (OSError, ValidationError, Timeout):
            raise CostBlocked("R$0 | não foi possível gravar o bloqueio de cota.") from None
        return QuotaWaiting(provider, reset)
