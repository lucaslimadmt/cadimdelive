"""Orçamento do lote agendado, no fuso de São Paulo."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from src.utils.config import ExecutionWindow

SAO_PAULO = ZoneInfo("America/Sao_Paulo")


class WindowElapsed(RuntimeError):
    """O orçamento da janela terminou."""


@dataclass(frozen=True)
class CurationWindow:
    cutoff: datetime
    end: datetime

    @classmethod
    def scheduled(cls, settings: ExecutionWindow, now: datetime | None = None) -> "CurationWindow":
        now = (now or datetime.now(SAO_PAULO)).astimezone(SAO_PAULO)
        start = datetime.combine(now.date(), settings.start_hour, SAO_PAULO)
        end = datetime.combine(now.date(), settings.end_hour, SAO_PAULO)
        if not start <= now < end:
            raise WindowElapsed("A execução agendada está fora da janela de São Paulo.")
        return cls(max(start, end - timedelta(minutes=5)), end)

    def budget(self, maximum: float, *, editorial: bool = False, reserve: float = 0) -> float:
        limit = self.cutoff if editorial else self.end
        remaining = (limit - datetime.now(limit.tzinfo)).total_seconds() - reserve
        if remaining <= 0:
            raise WindowElapsed("Limite da janela atingido. Os blocos salvos ficam disponíveis para retomada.")
        return min(maximum, remaining)
