"""Região automática compartilhada pelos cortes do mesmo streamer."""

from hashlib import sha256
from pathlib import Path
from statistics import median
from collections.abc import Iterable
from tempfile import NamedTemporaryFile
from typing import Literal

from filelock import FileLock
from pydantic import BaseModel, ValidationError

from src.editor.facecam import FacecamBox
from src.editor.layout import VisualLayout
from src.utils.atomic_files import atomic_write_text, replace_file
from src.utils.config import ChannelConfig
from src.utils.paths import PROFILES_DIR


class OverlayProfile(BaseModel):
    version: Literal[2]
    box: FacecamBox
    has_preview: bool = False


def profile_identity(channel: ChannelConfig | None, streamer_slug: str) -> str:
    return channel.streamer_id if channel and channel.streamer_id else streamer_slug


def _path(identity: str) -> Path:
    return PROFILES_DIR / "facecam" / (sha256(identity.encode("utf-8")).hexdigest()[:24] + ".json")


def _read_profile(identity: str) -> OverlayProfile | None:
    try:
        return OverlayProfile.model_validate_json(_path(identity).read_bytes())
    except (OSError, ValidationError):
        return None


def read_facecam(identity: str) -> FacecamBox | None:
    profile = _read_profile(identity)
    return profile.box if profile else None


def facecam_preview(identity: str) -> Path | None:
    path = _path(identity).with_suffix(".jpg")
    profile = _read_profile(identity)
    return path if profile and profile.has_preview and path.is_file() else None


def median_webcam(layouts: Iterable[VisualLayout]) -> FacecamBox | None:
    boxes = [entry.webcam_box for entry in layouts if entry.webcam_box is not None]
    if not boxes:
        return None
    top, left, bottom, right = (median(axis) / 1000 for axis in zip(*boxes, strict=True))
    width, height = right - left, bottom - top
    return FacecamBox(x=left + width * .015, y=top + height * .015,
                      width=width * .97, height=height * .97)


def lock_facecam(identity: str, box: FacecamBox, preview: Path | None = None, *,
                 replace_existing: bool = False) -> FacecamBox:
    path = _path(identity)
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path.with_suffix(".lock")), timeout=2):
        if not replace_existing and (existing := read_facecam(identity)):
            return existing
        has_preview = preview is not None and preview.stat().st_size <= 2 * 1024 * 1024
        if preview is not None and has_preview:
            with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as scratch:
                scratch.write(preview.read_bytes())
            staged = Path(scratch.name)
            try:
                replace_file(staged, path.with_suffix(".jpg"))
            finally:
                staged.unlink(missing_ok=True)
        atomic_write_text(path, OverlayProfile(version=2, box=box, has_preview=has_preview).model_dump_json() + "\n")
        return box
