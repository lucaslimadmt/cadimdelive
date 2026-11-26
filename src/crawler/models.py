"""Metadados normalizados de um VOD."""

import re
from datetime import date
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, Field, HttpUrl, field_validator, model_validator

from src.utils.config import NonEmptyText, Platform
from src.crawler.engagement import Signal

StreamerSlug = Annotated[str, Field(pattern=r"^(twitch|kick|youtube)-[a-z0-9_-]+-[a-f0-9]{12}$")]
FinitePositive = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class Chapter(BaseModel):
    start_time: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    end_time: FinitePositive
    title: str
    category: str | None = None

    @model_validator(mode="after")
    def ordered(self) -> "Chapter":
        if self.end_time <= self.start_time:
            raise ValueError("O capítulo deve ter duração positiva.")
        return self


class Vod(BaseModel):
    id: str
    streamer_slug: StreamerSlug
    channel: NonEmptyText
    platform: Platform
    title: NonEmptyText
    url: HttpUrl
    duration_seconds: FinitePositive
    date: date | None
    started_at: AwareDatetime | None = None
    platform_channel_id: str | None = None
    category: str | None = None
    chapters: list[Chapter] = Field(default_factory=list)
    signals: list[Signal] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def validate_path_component(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value) or re.fullmatch(
            r"CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]", value, re.IGNORECASE
        ):
            raise ValueError("Identificador de VOD inválido para um caminho local.")
        return value
