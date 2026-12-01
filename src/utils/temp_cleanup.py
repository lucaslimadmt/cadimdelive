"""Limpeza limitada aos temporários do projeto."""

import re
from pathlib import Path
from shutil import rmtree
from collections.abc import Iterator

from filelock import FileLock

from src.utils.paths import STATE_DIR, TEMP_DIR

_SCRATCH = (".curation-", ".whisper-", ".collect-", ".download-")
_AUDIO = re.compile(r"audio(?:-[a-f0-9]{20})?\.(?:m4a|mka|wav|mp3|aac|ogg|opus|flac|mp4|mkv|webm|ts)$")
_VOD_STATE = {"audio.snapshot", "transcript.json", "curated_clips.json", "plan.json"}


def _linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _tree(path: Path) -> Iterator[Path]:
    try:
        children = list(path.iterdir())
    except FileNotFoundError:
        return
    for child in children:
        if _linked(child):
            continue
        yield child
        if child.is_dir():
            yield from _tree(child)


def temp_size(root: Path = TEMP_DIR) -> int:
    if not root.is_dir() or _linked(root):
        return 0
    size = 0
    for item in _tree(root):
        try:
            if item.is_file():
                size += item.stat().st_size
        except FileNotFoundError:
            continue
    return size


def _remove(path: Path, root: Path) -> int:
    resolved = path.resolve()
    if _linked(path) or resolved == root or not resolved.is_relative_to(root):
        raise ValueError("O alvo da limpeza está fora de temp.")
    if path.is_dir():
        size = sum(_last_link_size(item) for item in _tree(path) if item.is_file())
        rmtree(path)
        return size
    if path.is_file():
        size = _last_link_size(path)
        path.unlink()
        return size
    return 0


def _last_link_size(path: Path) -> int:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return 0
    return stat.st_size if stat.st_nlink <= 1 else 0


def _recoverable(folder: Path) -> bool:
    return any(path.name in _VOD_STATE or path.name.startswith("curation-") for path in folder.iterdir())


def clean_temp(*, all_files: bool = False, root: Path = TEMP_DIR, state_dir: Path = STATE_DIR) -> int:
    """Limpa a área toda ou apenas sobras reconhecíveis que não servem à retomada."""
    if not root.is_dir() or _linked(root):
        return 0
    with FileLock(str(state_dir / "pipeline_run.lock"), timeout=0):
        root = root.resolve()
        if all_files:
            targets = [path for path in root.iterdir() if path.name != ".gitkeep" and not _linked(path)]
        else:
            targets = []
            for path in _tree(root):
                if path.is_dir() and (
                    path.name.startswith(_SCRATCH) or
                    (path.parent == root and re.fullmatch(r"tmp[a-z0-9_]{8}", path.name) and not any(path.iterdir()))
                ):
                    targets.append(path)
                elif path.is_file() and (
                    path.suffix in {".part", ".ytdl", ".tmp"} or
                    (_AUDIO.fullmatch(path.name) and path.parent.parent.parent == root and not _recoverable(path.parent))
                ):
                    targets.append(path)
        return sum(_remove(path, root) for path in targets if path.exists())


def clean_rendered_vod(directory: Path, *, root: Path = TEMP_DIR, preserve_audio: bool = False) -> int:
    base = root.resolve()
    if _linked(root) or _linked(directory) or not directory.resolve().is_relative_to(base) or directory.resolve() == base:
        raise ValueError("O diretório do VOD está fora de temp.")
    caches = set() if preserve_audio else {"audio_sections", "audio.snapshot"}
    return sum(_remove(path, base) for path in directory.iterdir() if not _linked(path) and (
        path.name in caches or path.name == "clips_raw"
        or path.name.startswith(_SCRATCH) or (not preserve_audio and _AUDIO.fullmatch(path.name))
    ))


def readable_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f}".replace(".", ",") + f" {unit}"
        value /= 1024
    return f"{value} GB"
