import os
import shutil
import subprocess
import sys
from pathlib import Path

from src.utils.paths import ROOT


def test_scheduled_launcher_captures_output_and_exit_code_without_a_console(tmp_path: Path):
    launcher = tmp_path / "executar_agenda.py"
    shutil.copyfile(ROOT / launcher.name, launcher)
    (tmp_path / "main.py").write_text(
        "import ctypes, os, sys\n"
        "assert sys.argv[1:] == ['--agendar']\n"
        "if os.name == 'nt':\n"
        "    assert not ctypes.windll.kernel32.GetConsoleWindow()\n"
        "print('Publicação')\n"
        "print('log de erro', file=sys.stderr)\n"
        "raise SystemExit(7)\n",
        encoding="utf-8",
    )
    python = Path(sys.executable)
    if os.name == "nt":
        python = python.with_name("pythonw.exe")
    result = subprocess.run([str(python), str(launcher)], cwd=ROOT, timeout=20)
    assert result.returncode == 7
    logfile, = (tmp_path / "data" / "logs").glob("agenda-*.log")
    assert logfile.read_text(encoding="utf-8").splitlines() == ["Publicação", "log de erro"]
