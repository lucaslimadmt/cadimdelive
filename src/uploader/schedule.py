"""Cálculo da grade local de publicação."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from src.utils.config import ScheduleConfig

PUBLICATION_TIMEZONE = ZoneInfo("America/Sao_Paulo")


def tomorrow() -> date:
    return datetime.now(PUBLICATION_TIMEZONE).date() + timedelta(days=1)


def schedule_slots(settings: ScheduleConfig, day: date) -> list[datetime]:
    """Gera todos os horários da janela diária."""
    start_minutes = settings.start_hour.hour * 60 + settings.start_hour.minute
    end_minutes = settings.end_hour.hour * 60 + settings.end_hour.minute
    count = 1 + (end_minutes - start_minutes) // settings.interval_minutes
    start = datetime.combine(day, settings.start_hour, tzinfo=PUBLICATION_TIMEZONE)
    return [start + timedelta(minutes=index * settings.interval_minutes) for index in range(count)]


def same_day_slot(settings: ScheduleConfig, occupied: set[datetime], now: datetime, *, waiting: int = 1) -> datetime | None:
    """Encaixa prioridades no dia, reduzindo o intervalo quando a fila exige."""
    local = now.astimezone(PUBLICATION_TIMEZONE)
    start = datetime.combine(local.date(), settings.start_hour, tzinfo=PUBLICATION_TIMEZONE)
    end = datetime.combine(local.date(), settings.end_hour, tzinfo=PUBLICATION_TIMEZONE)
    earliest = max(start, local + timedelta(minutes=20))
    step = timedelta(minutes=5)
    first = earliest.replace(second=0, microsecond=0)
    first += timedelta(minutes=(-first.minute) % 5)
    if first < earliest:
        first += step
    if first > end:
        return None

    preferred = min(settings.interval_minutes, 24 * 60)
    minimum = min(preferred, 10)
    intervals = [*range(preferred, minimum, -5), minimum]
    reservations = sorted(slot for slot in occupied if first - timedelta(minutes=preferred) <= slot <= end + timedelta(minutes=preferred))
    for minutes in intervals:
        gap = timedelta(minutes=minutes)
        available: list[datetime] = []
        slot = first
        while slot <= end:
            if (not available or slot - available[-1] >= gap) and all(abs(slot - reserved) >= gap for reserved in reservations):
                available.append(slot)
                if len(available) >= waiting:
                    return available[0]
            slot += step
        if minutes == minimum and available:
            return available[0]
    return None
