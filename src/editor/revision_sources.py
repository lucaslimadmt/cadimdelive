"""Guarda somente o insumo necessário para reeditar cada corte."""

import os
import re
from datetime import UTC, datetime, timedelta
from hashlib import file_digest
from pathlib import Path
from shutil import copy2
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from filelock import Timeout
from loguru import logger
from pydantic import AwareDatetime, BaseModel, ValidationError

from src.crawler.models import Vod
from src.curation import CuratedVod, TranscriptArtifact
from src.editor.facecam import FacecamBox
from src.intelligence.curator import CuratedClip
from src.utils.atomic_files import atomic_write_text, replace_file
from src.utils.config import AppConfig
from src.utils.paths import ROOT
from src.utils.state_manager import StateManager

if TYPE_CHECKING:
    from src.uploader.scheduler import UploadRecord

REVISION_DIR = ROOT / "data" / "revision_sources"
MANIFEST = "curated_clips.json"


class RevisionSource(BaseModel):
    clip_id: str
    raw_file: str
    raw_size: int
    raw_mtime_ns: int
    retained_at: AwareDatetime
    facecam: FacecamBox | None
    subtitles: bool
    transcript_origin: Literal["youtube", "whisper"] | None
    destinations: list[Literal["youtube", "tiktok"]]


def retained_manifest(streamer: str, vod_id: str, stem: str) -> Path:
    if (not all(re.fullmatch(r"[A-Za-z0-9_-]+", value) for value in (streamer, vod_id, stem))
        or not re.fullmatch(r"corte-\d{9,}-\d{9,}", stem)):
        raise ValueError("Identidade inválida para guardar a fonte da revisão.")
    path = REVISION_DIR / streamer / vod_id / stem / MANIFEST
    if path.resolve() != path.absolute() or not path.resolve().is_relative_to(REVISION_DIR.resolve()):
        raise ValueError("A fonte de revisão deve ficar dentro de revision_sources.")
    return path


def _digest(path: Path) -> bytes:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").digest()


def _keep_file(source: Path, target: Path) -> None:
    if target.resolve() != target.absolute():
        raise ValueError("A fonte de revisão aponta para fora do arquivo esperado.")
    stat = source.stat()
    if target.is_file():
        existing = target.stat()
        if existing.st_size == stat.st_size and existing.st_mtime_ns == stat.st_mtime_ns:
            if source.samefile(target) or _digest(source) == _digest(target):
                return
    target.parent.mkdir(parents=True, exist_ok=True)
    pending = target.parent / f".media-{uuid4().hex}.tmp"
    try:
        try:
            os.link(source, pending)
        except OSError:
            copy2(source, pending)
            if _digest(source) != _digest(pending):
                raise OSError("A cópia da fonte falhou na verificação de integridade.")
        replace_file(pending, target)
    finally:
        pending.unlink(missing_ok=True)


def retained_input(artifact: CuratedVod, clip: CuratedClip, filename: str) -> Path | None:
    if not filename or Path(filename).name != filename:
        return None
    manifest = retained_manifest(artifact.vod.streamer_slug, artifact.vod.id, clip.media_stem)
    try:
        saved = CuratedVod.model_validate_json(manifest.read_bytes())
        source = RevisionSource.model_validate_json(manifest.with_name("source.json").read_bytes())
        if (saved.vod.id != artifact.vod.id or saved.vod.streamer_slug != artifact.vod.streamer_slug
            or saved.snapshot != artifact.snapshot or saved.editorial_version != artifact.editorial_version
            or len(saved.clips) != 1 or saved.clips[0].raw_window != clip.raw_window or source.raw_file != filename):
            return None
        media = manifest.parent / "clips_raw" / filename
        if media.resolve() != media.absolute() or not media.is_file():
            return None
        stat = media.stat()
        return media if (stat.st_size, stat.st_mtime_ns) == (source.raw_size, source.raw_mtime_ns) else None
    except (OSError, ValidationError):
        return None


def keep_revision_source(artifact: CuratedVod, clip: CuratedClip, media: Path, *, clip_id: str,
                         transcript: TranscriptArtifact | None, facecam: FacecamBox | None, subtitles: bool,
                         destinations: list[Literal["youtube", "tiktok"]]) -> Path:
    path = retained_manifest(artifact.vod.streamer_slug, artifact.vod.id, clip.media_stem)
    target = path.parent / "clips_raw" / media.name
    _keep_file(media, target)
    if transcript is not None:
        left, right = clip.raw_window
        segments = [
            span.model_copy(update={"words": [word for word in span.words if word.end > left and word.start < right]})
            for span in transcript.segments if span.end > left and span.start < right
        ]
        copy = transcript.model_copy(update={"segments": segments, "peaks": []})
        atomic_write_text(path.with_name("transcript.json"), copy.model_dump_json())
    stat = target.stat()
    source = RevisionSource(clip_id=clip_id, raw_file=target.name, raw_size=stat.st_size, raw_mtime_ns=stat.st_mtime_ns,
                            retained_at=datetime.now(UTC), facecam=facecam, subtitles=subtitles,
                            transcript_origin=transcript.origin if transcript else None, destinations=destinations)
    atomic_write_text(path.with_name("source.json"), source.model_dump_json())
    saved = artifact.model_copy(update={"clips": [clip], "downloaded": {clip.media_stem: media.name}})
    atomic_write_text(path, saved.model_dump_json())
    return target


def sweep_revision_sources(config: AppConfig, records: dict[str, "UploadRecord"], *, now: datetime | None = None) -> int:
    if not config.editing.cleanup_processed_temp or not REVISION_DIR.is_dir():
        return 0
    terminal_at = (now or datetime.now(UTC)) - timedelta(days=config.editing.review_retention_days)
    by_clip: dict[tuple[str, str], list["UploadRecord"]] = {}
    for record in records.values():
        by_clip.setdefault((record.streamer_slug, record.clip_id), []).append(record)
    released = 0
    state = StateManager()
    for path in REVISION_DIR.glob(f"*/*/*/{MANIFEST}"):
        try:
            if path.resolve() != path.absolute():
                continue
            metadata = RevisionSource.model_validate_json(path.with_name("source.json").read_bytes())
            related = by_clip.get((path.parents[2].name, metadata.clip_id), [])
            required = set(metadata.destinations or config.publishing.platforms)
            if not related or not required.issubset({record.platform for record in related}):
                continue
            if any(record.status not in {"published", "discarded"} or record.updated_at > terminal_at
                   or (record.slot is not None and record.slot > terminal_at) for record in related):
                continue
            if metadata.retained_at > terminal_at or Path(metadata.raw_file).name != metadata.raw_file:
                continue
            artifact = CuratedVod.model_validate_json(path.read_bytes())
            if len(artifact.clips) != 1 or path != retained_manifest(
                artifact.vod.streamer_slug, artifact.vod.id, artifact.clips[0].media_stem,
            ):
                continue
            with state.lock_vod(artifact.vod) as acquired:
                if not acquired:
                    continue
                media = path.parent / "clips_raw" / metadata.raw_file
                if media.resolve() != media.absolute():
                    continue
                media.unlink(missing_ok=True)
                for file in (path, path.with_name("source.json"), path.with_name("transcript.json")):
                    file.unlink(missing_ok=True)
                released += 1
        except (OSError, ValueError, Timeout) as error:
            logger.warning("Retenção | fonte preservada ou limpeza pendente ({})", type(error).__name__)
    return released
