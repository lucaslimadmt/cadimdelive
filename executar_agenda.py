"""Executa a agenda do Windows sem abrir uma janela de terminal."""

import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from traceback import print_exc


def run_agenda(project: Path) -> int:
    logs = project / "data" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
    python = Path(sys.executable)
    if python.name.casefold() == "pythonw.exe":
        python = python.with_name("python.exe")

    with (logs / f"agenda-{timestamp}.log").open("x", encoding="utf-8") as log:
        try:
            result = subprocess.run(
                [str(python), str(project / "main.py"), "--agendar"],
                cwd=project, env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"},
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                check=False,
            )
            return result.returncode
        except OSError:
            print_exc(file=log)
            return 1


if __name__ == "__main__":
    raise SystemExit(run_agenda(Path(__file__).resolve().parent))
