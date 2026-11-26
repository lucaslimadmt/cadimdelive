"""Armazenamento local das referências vocais confirmadas."""

import re
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from filelock import FileLock
from numpy.typing import NDArray

from src.utils.atomic_files import replace_file
from src.utils.config import ChannelConfig
from src.utils.paths import ROOT

VOICEPRINTS_DIR = ROOT / "data" / "voiceprints"
Embedding = NDArray[np.float32]


def voiceprint_path(channel: ChannelConfig, directory: Path | None = None, *, identity: str | None = None) -> Path:
    identity = identity or channel.streamer_id or (
        "legacy-" + sha256(f"{channel.platform}/{channel.url}".encode()).hexdigest()[:20]
    )
    slug = re.sub(r"[^a-z0-9]+", "-", identity.casefold()).strip("-")[:48] or "streamer"
    digest = sha256(identity.encode("utf-8")).hexdigest()[:12]
    return (directory if directory is not None else VOICEPRINTS_DIR) / f"{slug}-{digest}.npy"


def normalize_embedding(vector: NDArray) -> Embedding:
    if (not isinstance(vector, np.ndarray) or vector.ndim != 1
        or not 2 <= vector.size <= 2048 or vector.dtype.kind not in "fi"):
        raise ValueError("Formato de perfil vocal inválido.")
    array = np.asarray(vector, dtype=np.float32)
    norm = float(np.linalg.norm(array))
    if not np.isfinite(norm) or norm <= 1e-8:
        raise ValueError("Perfil vocal sem vetor utilizável.")
    return array / norm


def load_voiceprint(path: Path) -> Embedding | None:
    try:
        if path.stat().st_size > 16_384:
            raise ValueError("Perfil vocal excede o tamanho esperado.")
        return normalize_embedding(np.load(path, allow_pickle=False))
    except FileNotFoundError:
        return None
    except EOFError as error:
        raise ValueError("O arquivo do perfil vocal está incompleto.") from error


def save_voiceprint(path: Path, vector: NDArray) -> Path:
    embedding = normalize_embedding(vector)
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path.with_suffix(".lock")), timeout=4), TemporaryDirectory(dir=path.parent) as scratch:
        staged = Path(scratch) / "voiceprint.npy"
        np.save(staged, embedding, allow_pickle=False)
        replace_file(staged, path)
    return path
