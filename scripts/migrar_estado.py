"""Importa legados e indexa arquivos locais sem alterar a mídia ou a agenda remota."""

import argparse
from contextlib import ExitStack
from pathlib import Path
from sqlite3 import Connection

from filelock import FileLock
from loguru import logger
from pydantic import ValidationError

from src.curation import CurationProgress, CuratedVod
from src.intelligence.scoring import CALIBRATION_DIR, CalibrationStore, Feedback, History
from src.uploader.scheduler import UploadLedger, UploadRecord, UploadStore, ready_clips
from src.uploader.telegram_generation import GenerationBatch, TelegramGeneration
from src.utils.atomic_files import atomic_write_text
from src.utils.canonical_state import CanonicalState
from src.utils.config import ChannelsConfig
from src.utils.execution_lock import LOCK_NAME
from src.utils.media_state import candidate_key, index_cuts, index_export
from src.utils.paths import OUTPUT_DIR, STATE_DIR, TEMP_DIR
from src.utils.state_manager import ProcessedState, ProcessedVod, StateManager


def _verify(connection: Connection) -> None:
    if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
        raise RuntimeError("A verificação de integridade do SQLite falhou.")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise RuntimeError("Foram encontradas relações inválidas no banco.")


def migrate(state_dir: Path, calibration_dir: Path, output: Path, temp: Path) -> dict[str, int]:
    state = StateManager(state_dir / "processed_vods.json")
    state.processed_inventory()
    uploads = UploadStore(state_dir / "scheduled_clips.json")
    uploads.records()
    generation = TelegramGeneration(state_dir, ChannelsConfig(channels=[]), ready=False)
    try:
        generation.load()
    finally:
        generation.close()

    database = state.database
    links: dict[tuple[str, str, str | None, str], str] = {}
    for path in sorted(temp.glob("*/*/curated_clips.json")):
        try:
            artifact = CuratedVod.model_validate_json(path.read_bytes())
            vod = artifact.vod
            if (path.parent.parent.name, path.parent.name) != (vod.streamer_slug, vod.id):
                raise ValueError("manifesto fora da pasta do VOD")
            if not path.resolve().is_relative_to(temp.resolve()):
                raise ValueError("manifesto fora de temp")
        except (OSError, ValueError) as error:
            logger.warning("Migração | manifesto {} ignorado ({})", path.parent.name, type(error).__name__)
            continue
        vod_key = f"{vod.platform}/{vod.id}"
        for clip in artifact.clips:
            key = candidate_key(vod_key, artifact.editorial_version, artifact.snapshot,
                                clip.editorial_candidate_id or clip.media_stem)
            links[(vod.streamer_slug, vod.id, artifact.editorial_version, clip.media_stem)] = key
        with database.connect(write=True) as connection:
            database.upsert_vod(connection, vod)
            for progress_file in path.parent.glob("curation-*.json"):
                snapshot = progress_file.stem.removeprefix("curation-")
                try:
                    progress = CurationProgress.model_validate_json(progress_file.read_bytes())
                except (OSError, ValidationError):
                    logger.warning("Migração | progresso inválido em {}", progress_file.name)
                    continue
                job_key = f"curation/{vod_key}/{snapshot}"
                if connection.execute("SELECT 1 FROM job WHERE key = ?", (job_key,)).fetchone() is None:
                    database.save_job(connection, job_key, "curation", progress.status, progress, vod_key=vod_key,
                                      run_id=progress.run_id, updated_at=progress.updated_at.isoformat())
            for kind, observed in (("audio", path.parent / "audio.m4a"), ("transcript", path.parent / "transcript.json")):
                if observed.is_file():
                    database.save_artifact(connection, f"curation/{vod_key}/{artifact.snapshot}", kind,
                                           observed, vod_key=vod_key)
        index_cuts(database, path, artifact)

    for clip in ready_clips(output):
        source = clip.metadata.source
        lookup = getattr(source, "clip_stem", "")
        version = getattr(clip.metadata, "editorial_version", None)
        cut_key = links.get((source.vod.streamer_slug, source.vod.id, version, lookup))
        with database.connect(write=True) as connection:
            index_export(connection, clip.media, clip.metadata, cut_key=cut_key)

    with database.connect(write=True) as connection:
        CalibrationStore(calibration_dir, database=database).import_history(connection)
        _verify(connection)
        tables = ("vod", "vod_result", "job", "candidate", "clip", "revision", "feedback", "artifact", "publish_job")
        return {table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in tables}


def export_legacy(state_dir: Path, destination: Path) -> None:
    database = CanonicalState(state_dir / "cadim.sqlite3")
    if not database.path.is_file():
        raise FileNotFoundError("O banco da Fase Dois ainda não existe.")
    with database.connect() as connection:
        connection.execute("BEGIN")
        _verify(connection)
        processed = ProcessedState()
        for payload, in connection.execute("SELECT payload FROM vod_result"):
            item = ProcessedVod.model_validate_json(payload)
            processed.channels.setdefault(item.vod.streamer_slug, {})[item.vod.id] = item
        schedule = UploadLedger(clips={key: UploadRecord.model_validate_json(payload)
                                       for key, payload in connection.execute("SELECT key, payload FROM publish_job")})
        history = History(choices=[Feedback.model_validate_json(payload) for payload, in connection.execute(
            "SELECT payload FROM feedback WHERE active = 1 ORDER BY sequence",
        )])
        batch = connection.execute(
            "SELECT payload FROM job WHERE kind = 'telegram_batch' ORDER BY updated_at DESC LIMIT 1",
        ).fetchone()
    destination.mkdir(parents=True, exist_ok=False)
    files = {
        "state/processed_vods.json": processed,
        "state/scheduled_clips.json": schedule,
        "calibration/history.json": history,
    }
    if batch:
        files["state/telegram_batch.json"] = GenerationBatch.model_validate_json(batch[0])
    for name, data in files.items():
        atomic_write_text(destination / name, data.model_dump_json(indent=2) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--estado", type=Path, default=STATE_DIR)
    parser.add_argument("--calibracao", type=Path, default=CALIBRATION_DIR)
    parser.add_argument("--output", type=Path, default=OUTPUT_DIR)
    parser.add_argument("--temp", type=Path, default=TEMP_DIR)
    parser.add_argument("--exportar-legados", type=Path, metavar="PASTA_NOVA")
    args = parser.parse_args()
    args.estado.mkdir(parents=True, exist_ok=True)
    with ExitStack() as locks:
        for name in (LOCK_NAME, "scheduler_run.lock", "telegram_review.lock", "telegram_generation.lock"):
            locks.enter_context(FileLock(str(args.estado / name), timeout=0))
        if args.exportar_legados:
            export_legacy(args.estado, args.exportar_legados)
            logger.info("Migração | arquivos legados exportados para {}", args.exportar_legados)
            return
        stats = migrate(args.estado, args.calibracao, args.output, args.temp)
    for key, count in stats.items():
        logger.info("Migração | {} | {}", key, count)


if __name__ == "__main__":
    main()
