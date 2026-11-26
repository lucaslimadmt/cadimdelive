"""Normalização de capítulos do extrator e seleção de janelas absolutas."""

from math import isfinite
from typing import Any

from src.crawler.models import Chapter

Window = tuple[float, float]


def _name(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("name") or value.get("title")
    return value.strip() if isinstance(value, str) and value.strip() else None


def content_metadata(info: dict, duration: float) -> tuple[str | None, list[Chapter]]:
    categories = info.get("categories") or ()
    category = _name(info.get("category"))
    if not category and isinstance(categories, (list, tuple)):
        category = next((name for entry in categories if (name := _name(entry))), None)
    try:
        limit = float(duration)
    except (TypeError, ValueError):
        return category, []
    entries = []
    for raw in info.get("chapters") or info.get("segments") or ():
        if not isinstance(raw, dict):
            continue
        try:
            start = float(raw.get("start_time", raw.get("start")))
        except (TypeError, ValueError):
            continue
        if isfinite(start) and 0 <= start < limit:
            entries.append((start, raw))
    entries.sort(key=lambda row: row[0])
    chapters = []
    for index, (start, entry) in enumerate(entries):
        following = entries[index + 1][0] if index + 1 < len(entries) else limit
        try:
            raw_end = entry.get("end_time", entry.get("end"))
            end = min(following, float(raw_end) if raw_end is not None else following)
        except (TypeError, ValueError):
            continue
        group = _name(entry.get("category"))
        title = _name(entry.get("title")) or _name(entry.get("name")) or group
        if title and isfinite(end) and end > start:
            chapters.append(Chapter(start_time=start, end_time=end, title=title, category=group))
    return category, chapters


def category_windows(chapters: list[Chapter], category: str | None, terms: list[str],
                     duration: float) -> list[Window]:
    needles = [value.strip().casefold() for value in terms if value.strip()]

    def matches(*labels: str | None) -> bool:
        return any(term in label.casefold() for term in needles for label in labels if label)

    if not chapters:
        return [(0, duration)] if matches(category) and duration > 0 else []
    intervals = sorted((chapter.start_time, min(chapter.end_time, duration)) for chapter in chapters
                       if chapter.start_time < duration and matches(chapter.title, chapter.category))
    joined: list[Window] = []
    for start, end in intervals:
        if joined and start <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(joined[-1][1], end))
        else:
            joined.append((start, end))
    return joined
