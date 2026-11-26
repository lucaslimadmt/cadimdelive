"""Desligamento opcional após um pipeline bem-sucedido."""

import os
import subprocess
import sys
from pathlib import Path

from loguru import logger


def schedule_shutdown(*, enabled: bool, completed_work: bool, blocked: bool) -> bool:
    if not enabled:
        return False
    if blocked or not completed_work:
        logger.info("Desligamento não agendado. O pipeline tem pendências ou não concluiu trabalho novo.")
        return False
    if sys.platform != "win32":
        logger.warning("Desligamento automático disponível somente no Windows.")
        return False
    executable = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "shutdown.exe"
    try:
        subprocess.run([str(executable), "/s", "/t", "60"], check=True, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as error:
        logger.error("Não foi possível agendar o desligamento ({})", type(error).__name__)
        return False
    logger.warning("Desligamento em 60 segundos. Para cancelar, execute shutdown /a em outro terminal.")
    return True
