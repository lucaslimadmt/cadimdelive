"""Retira versões antigas do catálogo ativo, preservando os arquivos fonte."""

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from loguru import logger

from src.utils.atomic_files import replace_file
from src.utils.paths import OUTPUT_DIR, ROOT, TEMP_DIR

_CURATED_NAME = re.compile(r"curado-[0-9a-f]{24}")
EDITORIAL_ARCHIVE = ROOT / "data" / "retired_editorial"


def _payload(path: Path) -> dict:
    try:
        document = json.loads(path.read_bytes())
        return document if isinstance(document, dict) else {}
    except (OSError, ValueError):
        return {}


def retire_editorial_versions(
    editorial_version: str, render_version: int, *,
    temp: Path = TEMP_DIR, output: Path = OUTPUT_DIR, archive: Path = EDITORIAL_ARCHIVE,
    compatible: set[str] | None = None, compatible_renders: set[int] | None = None,
) -> tuple[int, int]:
    archive_root = archive.resolve()
    batch = archive_root / f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}"
    manifests = exports = 0

    def safe(path: Path, root: Path) -> bool:
        return path.resolve() == path.absolute() and path.resolve().is_relative_to(root)

    def retire(path: Path, root: Path, category: str) -> bool:
        if not path.exists() or not safe(path, root):
            return False
        target = batch / category / path.relative_to(root)
        try:
            if not safe(target, archive_root):
                return False
            target.parent.mkdir(parents=True, exist_ok=True)
            replace_file(path, target)
            return True
        except OSError as error:
            logger.warning("Migração editorial | mantendo {} no local: {}", path.name, error)
            return False

    temp, output = temp.resolve(), output.resolve()
    for path in temp.glob("*/*/curated_clips.json"):
        if not safe(path, temp):
            continue
        current = _payload(path)
        if not current or current.get("editorial_version") in {editorial_version, *(compatible or ())}:
            continue
        if "vod" not in current or "clips" not in current:
            continue
        if retire(path, temp, "temp"):
            manifests += 1
    for directory in temp.glob("*/*"):
        if not directory.is_dir() or not safe(directory, temp):
            continue
        for name in ("gemini_blocks", "gemini_scenes"):
            cache = directory / name
            if not safe(cache, temp):
                continue
            # Também cobre a disposição antiga, anterior às pastas por versão.
            checkpoints = list(cache.glob("*.json"))
            for version in cache.iterdir() if cache.is_dir() else ():
                if (version.is_dir() and version.name != editorial_version and safe(version, temp)
                    and re.fullmatch(r"[a-z][a-z0-9-]*-v[0-9]+", version.name)):
                    checkpoints.extend(version.glob("*.json"))
            for legacy in checkpoints:
                if re.fullmatch(r"[0-9a-f]{64}", legacy.stem):
                    retire(legacy, temp, "temp")
    for path in output.glob("*/curado-*.json"):
        if not _CURATED_NAME.fullmatch(path.stem) or not safe(path, output):
            continue
        metadata = _payload(path)
        if metadata.get("kind") != "curated" or metadata.get("clip_id") != path.stem:
            continue
        if metadata.get("render_version", 2) in {render_version, *(compatible_renders or ())}:
            continue
        media = path.with_suffix(".mp4")
        if media.exists() and not retire(media, output, "output"):
            continue
        if retire(path, output, "output"):
            exports += 1
    if batch.exists():
        logger.info("Migração editorial | {} curadoria(s) e {} exportação(ões) antigas arquivadas em {}",
                    manifests, exports, batch)
    return manifests, exports
