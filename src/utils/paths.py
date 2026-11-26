"""Caminhos do projeto, independentes do diretório de execução."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROFILES_DIR = ROOT / "data" / "profiles"
STATE_DIR = ROOT / "data" / "state"
LOGS_DIR = ROOT / "data" / "logs"
TEMP_DIR = ROOT / "temp"
OUTPUT_DIR = ROOT / "output"


def prepare_directories() -> None:
    for directory in (PROFILES_DIR, STATE_DIR, TEMP_DIR, OUTPUT_DIR):
        directory.mkdir(parents=True, exist_ok=True)
