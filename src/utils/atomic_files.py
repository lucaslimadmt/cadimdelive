"""Gravações locais que publicam somente o arquivo completo."""

import os
from pathlib import Path
from tempfile import mkstemp
from time import sleep


def replace_file(source: Path, target: Path) -> None:
    """Tolera um bloqueio breve de leitura no Windows antes de publicar um arquivo."""
    for delay in (0.03, 0.06, 0.12, 0.24, 0.0):
        try:
            source.replace(target)
            return
        except PermissionError as error:
            if not delay or os.name != "nt" or getattr(error, "winerror", None) not in {5, 32, 33}:
                raise
            sleep(delay)


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    pending = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        replace_file(pending, path)
    finally:
        pending.unlink(missing_ok=True)
