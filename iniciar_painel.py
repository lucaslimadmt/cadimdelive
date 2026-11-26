"""Inicia o painel Streamlit no computador local."""

import os
import subprocess
import sys
from importlib.util import find_spec

from loguru import logger

from src.utils.execution_lock import RUN_RECOVERY_ENV, inspect_execution
from src.utils.paths import ROOT


def main() -> int:
    if find_spec("streamlit") is None:
        print("Instale as dependências com python -m pip install -r requirements.txt.", file=sys.stderr)
        return 1

    command = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(ROOT / "src" / "ui" / "painel.py"),
        "--server.address=127.0.0.1",
        "--server.port=8501",
        "--browser.gatherUsageStats=false",
    ]
    try:
        environment = os.environ.copy()
        try:
            status = inspect_execution()
            if status.recovered:
                environment[RUN_RECOVERY_ENV] = status.recovered
        except OSError as error:
            logger.warning("Não foi possível conferir o registro de execução do painel: {}", error)
        return subprocess.run(command, cwd=ROOT, check=False, env=environment).returncode
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
