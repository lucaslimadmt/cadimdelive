"""Persistência local das preferências do painel."""

from pathlib import Path
from tempfile import TemporaryDirectory

from dotenv import set_key
from filelock import FileLock
from pydantic import BaseModel
import yaml

from src.utils.atomic_files import atomic_write_text
from src.utils.config import AppConfig, read_yaml
from src.utils.paths import ROOT, STATE_DIR


def save_yaml(path: Path, model: BaseModel) -> None:
    atomic_write_text(path, yaml.safe_dump(model.model_dump(mode="json", exclude_none=True),
                                         allow_unicode=True, sort_keys=False))


def save_settings(sections: dict[str, dict[str, object]]) -> None:
    path = ROOT / "config.yaml"
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with FileLock(str(STATE_DIR / "config.lock"), timeout=5):
        current = read_yaml(path, AppConfig).model_dump(mode="json")
        for section, updates in sections.items():
            current[section].update(updates)
        save_yaml(path, AppConfig.model_validate(current))


def save_integrations(gemini: str, telegram: str, chat_id: str) -> bool:
    values = {key: value.strip() for key, value in {
        "GEMINI_API_KEY": gemini, "TELEGRAM_BOT_TOKEN": telegram, "TELEGRAM_CHAT_ID": chat_id,
    }.items() if value.strip()}
    return save_environment_values(values)


def save_environment_values(values: dict[str, str]) -> bool:
    if not values:
        return False
    if any("\r" in value or "\n" in value for value in values.values()):
        raise ValueError("Preencha cada credencial em uma única linha.")

    path = ROOT / ".env"
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with FileLock(str(STATE_DIR / "env.lock"), timeout=5), TemporaryDirectory(dir=STATE_DIR) as temporary:
        draft = Path(temporary) / ".env"
        if path.exists():
            draft.write_bytes(path.read_bytes())
        for key, value in values.items():
            set_key(str(draft), key, value, quote_mode="always")
        atomic_write_text(path, draft.read_text(encoding="utf-8"))
    return True
