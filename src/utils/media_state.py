"""Registro transacional da linhagem dos artefatos locais."""

from pathlib import Path
from sqlite3 import Connection
from typing import TYPE_CHECKING

from src.utils.canonical_state import CanonicalState

if TYPE_CHECKING:
    from src.curation import CuratedVod
    from src.editor.curated_processing import CuratedExport
    from src.editor.processing import FinalClip


def candidate_key(vod_key: str, version: str | None, snapshot: str, candidate_id: str) -> str:
    return f"{vod_key}/{version or 'legacy'}/{snapshot}/{candidate_id}"


def index_cuts(database: CanonicalState, path: Path, artifact: "CuratedVod") -> None:
    with database.connect(write=True) as connection:
        vod_key = database.upsert_vod(connection, artifact.vod)
        owner = f"{vod_key}/{artifact.snapshot}"
        job = connection.execute("SELECT key FROM job WHERE key = ?", (f"curation/{owner}",)).fetchone()
        database.save_artifact(connection, owner, "curation_manifest", path, vod_key=vod_key)
        for clip in artifact.clips:
            key = candidate_key(vod_key, artifact.editorial_version, artifact.snapshot,
                                clip.editorial_candidate_id or clip.media_stem)
            database.save_candidate(connection, key, vod_key, "community" if clip.community_clip else "editorial",
                                    "curated", clip, job_key=job[0] if job else None)
            filename = artifact.downloaded.get(clip.media_stem)
            if filename and Path(filename).name == filename:
                media = path.parent / "clips_raw" / filename
                if media.is_file():
                    database.save_artifact(connection, key, "clip_source", media, vod_key=vod_key)


def index_export(connection: Connection, media: Path, export: "CuratedExport | FinalClip",
                 *, cut_key: str | None = None) -> None:
    database = CanonicalState
    vod = export.source.vod
    vod_key = database.upsert_vod(connection, vod)
    key = f"{vod.streamer_slug}/{export.clip_id}"
    render = getattr(export, "render_id", None)
    render_id = str(render) if render else "legacy"
    timestamp = getattr(export, "rendered_at", None)
    database.upsert_clip(connection, key, vod_key=vod_key, candidate_key=cut_key, render_id=render_id)
    connection.execute(
        """UPDATE revision SET rendered_at = ?, payload = ?, candidate_key = ?
           WHERE clip_key = ? AND render_id = ? AND payload IS NULL""",
        (timestamp.isoformat() if timestamp else None, export.model_dump_json(), cut_key, key, render_id),
    )
    owner = f"{key}/{render_id}"
    for kind, path in (("rendered_video", media), ("render_manifest", media.with_suffix(".json"))):
        database.save_artifact(connection, owner, kind, path, vod_key=vod_key, clip_key=key, render_id=render_id)
