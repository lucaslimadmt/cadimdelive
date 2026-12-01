"""Validação do YAML e leitura das opções de ambiente."""

import os
import re
from datetime import time
from pathlib import Path
from typing import Annotated, Literal, Self, TypeVar

import yaml
from dotenv import dotenv_values
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    SecretStr,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from src.utils.paths import ROOT

NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
HexColor = Annotated[str, StringConstraints(pattern=r"^#[0-9A-Fa-f]{6}$")]
PositiveInt = Annotated[int, Field(strict=True, gt=0)]
Platform = Literal["twitch", "kick", "youtube"]
Model = TypeVar("Model", bound=BaseModel)


class ConfigurationError(ValueError):
    """Falha de leitura ou validação da configuração local."""


class ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class BrandConfig(ConfigModel):
    brand_name: NonEmptyText
    handle: NonEmptyText
    slogan: NonEmptyText
    font_family: NonEmptyText
    primary_text_color: HexColor
    highlight_color: HexColor
    banner_bg_color: HexColor


class ClipConfig(ConfigModel):
    min_duration_seconds: PositiveInt
    max_duration_seconds: PositiveInt

    @model_validator(mode="after")
    def check_duration_range(self) -> Self:
        if self.min_duration_seconds > self.max_duration_seconds:
            raise ValueError("A duração mínima deve ser menor ou igual à máxima.")
        return self


class RuntimeConfig(ConfigModel):
    notebook_eco_mode: bool = Field(strict=True)
    review_before_upload: bool = Field(strict=True)
    ffmpeg_location: NonEmptyText | None = None
    hardware_video: bool = True
    whisper_model: Literal["tiny", "base", "small"] = "base"
    whisper_cpu_threads: PositiveInt | None = None
    whisper_cpp_path: NonEmptyText | None = None
    whisper_cpp_models: NonEmptyText | None = None


class EditingConfig(ConfigModel):
    cleanup_processed_temp: bool = Field(default=True, strict=True)
    speech_subtitles: bool = Field(default=False, strict=True)
    review_retention_days: Annotated[int, Field(ge=1, le=365)] = 7


class ScheduleConfig(ConfigModel):
    start_hour: time
    end_hour: time
    interval_minutes: PositiveInt
    max_uploads_per_run: PositiveInt | None = Field(default=None, exclude=True)
    auto_shutdown: bool = Field(strict=True)

    @field_validator("start_hour", "end_hour", mode="before")
    @classmethod
    def parse_hour(cls, value: object) -> time:
        if isinstance(value, str) and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9](?::00)?", value):
            value = time.fromisoformat(value)
        if isinstance(value, time) and not (value.second or value.microsecond or value.tzinfo):
            return value
        raise ValueError('Use o formato "HH:MM" de 24 horas.')

    @model_validator(mode="after")
    def check_schedule_range(self) -> Self:
        if self.start_hour > self.end_hour:
            raise ValueError("O início deve ser anterior ou igual ao fim da janela diária.")
        return self


class PublishingConfig(ConfigModel):
    platforms: list[Literal["youtube", "tiktok"]] = Field(default_factory=lambda: ["youtube", "tiktok"])
    youtube_made_for_kids: bool | None = Field(default=None, strict=True)
    youtube_publisher: Literal["studio", "api"] = "studio"
    youtube_max_duration_seconds: Annotated[int, Field(strict=True, ge=5, le=60)] = 60
    tiktok_publisher: Literal["studio", "buffer"] = "studio"
    tiktok_media_host: Literal["r2", "cloudinary"] = "r2"

    @field_validator("platforms")
    @classmethod
    def unique_platforms(cls, platforms: list[Literal["youtube", "tiktok"]]) -> list[Literal["youtube", "tiktok"]]:
        return list(dict.fromkeys(platforms))


class CalibrationConfig(ConfigModel):
    kick_vods_limit: Annotated[int, Field(strict=True, ge=1, le=10)] = 3


class ExecutionWindow(ConfigModel):
    start_hour: time = time(5)
    end_hour: time = time(6, 5)

    @model_validator(mode="after")
    def check_range(self) -> Self:
        if self.start_hour >= self.end_hour:
            raise ValueError("O início da execução deve ser anterior ao horário de corte.")
        return self


class AppConfig(ConfigModel):
    brand: BrandConfig
    clips: ClipConfig
    runtime: RuntimeConfig
    schedule: ScheduleConfig
    editing: EditingConfig = Field(default_factory=EditingConfig)
    publishing: PublishingConfig = Field(default_factory=PublishingConfig)
    calibration: CalibrationConfig = Field(default_factory=CalibrationConfig)
    execution_window: ExecutionWindow = Field(default_factory=ExecutionWindow)


class FacecamRegion(ConfigModel):
    x: Annotated[float, Field(ge=0, lt=1)]
    y: Annotated[float, Field(ge=0, lt=1)]
    width: Annotated[float, Field(ge=0.05, le=1)]
    height: Annotated[float, Field(ge=0.05, le=1)]

    @model_validator(mode="after")
    def within_frame(self) -> Self:
        if self.x + self.width > 1.000001 or self.y + self.height > 1.000001:
            raise ValueError("O recorte da facecam deve caber dentro do quadro original.")
        return self


class StreamerPresentation(ClipConfig):
    framing: Literal["auto", "facecam", "central"] = "auto"
    facecam: FacecamRegion | None = None


def category_terms(value: str | list[str]) -> list[str]:
    terms = value.split(",") if isinstance(value, str) else value
    return list({term.strip().casefold(): term.strip() for term in terms if term.strip()}.values())


class ChannelConfig(ConfigModel):
    name: NonEmptyText
    publication_name: Annotated[NonEmptyText, Field(max_length=60)] | None = None
    platform: Platform
    url: HttpUrl
    active: bool = Field(strict=True)
    clips_quota: PositiveInt
    topic_filter: NonEmptyText | None = None
    calibrated: bool = Field(strict=True)
    streamer_id: str | None = None
    presentation: StreamerPresentation | None = None
    preferred_categories: list[NonEmptyText] = Field(default_factory=list)
    curation_mode: Literal["full", "filtered"] = "full"

    @field_validator("preferred_categories", mode="before")
    @classmethod
    def parse_categories(cls, value: object) -> object:
        if value is None:
            return []
        return category_terms(value) if isinstance(value, str) or (
            isinstance(value, list) and all(isinstance(term, str) for term in value)
        ) else value

    @model_validator(mode="after")
    def default_mode(self) -> Self:
        if not self.preferred_categories:
            self.curation_mode = "full"
        return self


class ChannelsConfig(ConfigModel):
    channels: list[ChannelConfig]

    @property
    def active_channels(self) -> list[ChannelConfig]:
        return [channel for channel in self.channels if channel.active]


class EnvironmentConfig(ConfigModel):
    gemini_api_key: SecretStr | None = None
    gemini_api_keys: tuple[SecretStr, ...] = ()
    groq_api_keys: tuple[SecretStr, ...] = ()
    openrouter_api_keys: tuple[SecretStr, ...] = ()

    @property
    def multimodal(self) -> bool:
        return bool(self.gemini_api_keys or self.groq_api_keys or self.openrouter_api_keys or self.ollama_local_enabled)

    @field_validator("gemini_api_keys", "groq_api_keys", "openrouter_api_keys", mode="before")
    @classmethod
    def parse_keys(cls, value: object) -> object:
        if isinstance(value, str):
            return tuple(dict.fromkeys(key.strip() for key in value.split(",") if key.strip()))
        return value
    ollama_model: NonEmptyText = "qwen2.5:3b"
    ollama_local_enabled: bool = False
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: NonEmptyText | None = None
    twitch_client_id: NonEmptyText | None = None
    twitch_client_secret: SecretStr | None = None
    buffer_api_key: SecretStr | None = None
    buffer_tiktok_channel_id: NonEmptyText | None = None
    cloudinary_cloud_name: NonEmptyText | None = None
    cloudinary_api_key: SecretStr | None = None
    cloudinary_api_secret: SecretStr | None = None
    r2_account_id: NonEmptyText | None = None
    r2_access_key_id: SecretStr | None = None
    r2_secret_access_key: SecretStr | None = None
    r2_bucket: NonEmptyText | None = None
    r2_public_url: NonEmptyText | None = None


def read_yaml(path: Path, model: type[Model]) -> Model:
    try:
        content = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
        return model.model_validate(content)
    except (OSError, UnicodeError, yaml.YAMLError, ValidationError) as error:
        raise ConfigurationError(f"{path.name} — {error}") from error


def load_environment() -> EnvironmentConfig:
    path = ROOT / ".env"
    try:
        values = dotenv_values(path) if path.exists() else {}
        return EnvironmentConfig.model_validate(
            {
                "gemini_api_key": os.getenv("GEMINI_API_KEY", values.get("GEMINI_API_KEY")) or None,
                "gemini_api_keys": os.getenv("GEMINI_API_KEYS", values.get("GEMINI_API_KEYS")) or "",
                "groq_api_keys": os.getenv("GROQ_API_KEYS", values.get("GROQ_API_KEYS")) or "",
                "openrouter_api_keys": os.getenv("OPENROUTER_API_KEYS", values.get("OPENROUTER_API_KEYS")) or "",
                "ollama_model": os.getenv("OLLAMA_MODEL", values.get("OLLAMA_MODEL")) or "qwen2.5:3b",
                "ollama_local_enabled": os.getenv("OLLAMA_LOCAL_ENABLED", values.get("OLLAMA_LOCAL_ENABLED")) or "false",
                "telegram_bot_token": os.getenv("TELEGRAM_BOT_TOKEN", values.get("TELEGRAM_BOT_TOKEN")) or None,
                "telegram_chat_id": os.getenv("TELEGRAM_CHAT_ID", values.get("TELEGRAM_CHAT_ID")) or None,
                "twitch_client_id": os.getenv("TWITCH_CLIENT_ID", values.get("TWITCH_CLIENT_ID")) or None,
                "twitch_client_secret": os.getenv("TWITCH_CLIENT_SECRET", values.get("TWITCH_CLIENT_SECRET")) or None,
                **{key.lower(): os.getenv(key, values.get(key)) or None for key in (
                    "BUFFER_API_KEY", "BUFFER_TIKTOK_CHANNEL_ID", "R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID",
                    "R2_SECRET_ACCESS_KEY", "R2_BUCKET", "R2_PUBLIC_URL",
                    "CLOUDINARY_CLOUD_NAME", "CLOUDINARY_API_KEY", "CLOUDINARY_API_SECRET",
                )},
            }
        )
    except (OSError, UnicodeError, ValidationError) as error:
        raise ConfigurationError(f".env — {error}") from error


def load_configuration() -> tuple[AppConfig, ChannelsConfig, EnvironmentConfig]:
    return (
        read_yaml(ROOT / "config.yaml", AppConfig),
        read_yaml(ROOT / "canais.yaml", ChannelsConfig),
        load_environment(),
    )
