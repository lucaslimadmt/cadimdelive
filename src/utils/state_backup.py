"""Snapshots portáteis do estado local, com restauração em pasta nova."""

import hashlib
import json
import re
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from src.utils.atomic_files import replace_file
from src.utils.canonical_state import SCHEMA_VERSION

DATABASE = "data/state/cadim.sqlite3"
SIDECARS = (
    "config.yaml", "canais.yaml", "data/state/telegram_review.json",
    "data/state/provider_quotas.json",
)
MANIFEST = "manifest.json"
FORMAT = "cadim-state-v1"
SNAPSHOT_NAME = re.compile(r"cadim-snapshot-\d{8}T\d{12}Z\.zip")
MAX_BYTES = 64 * 1024 * 1024
MAX_MANIFEST = 16 * 1024
TABLES = (
    "migration", "vod", "vod_result", "job", "job_execution", "candidate", "clip",
    "revision", "artifact", "feedback", "publish_job",
)


class BackupError(RuntimeError):
    """A cópia ou restauração não pôde ser validada."""


class SnapshotFile(BaseModel):
    size: int = Field(gt=0, le=MAX_BYTES)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class SnapshotManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: str
    created_at: AwareDatetime
    sqlite_version: int
    rows: dict[str, int]
    files: dict[str, SnapshotFile]


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _database_report(path: Path) -> tuple[int, dict[str, int]]:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as database:
        version = database.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION:
            raise BackupError(f"Versão do SQLite incompatível com esta instalação do Cadim ({version}).")
        if database.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise BackupError("A verificação de integridade do SQLite falhou.")
        if database.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise BackupError("O SQLite contém relações inválidas.")
        rows = {table: database.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in TABLES}
    return version, rows


def _copy_database(source: Path, destination: Path) -> None:
    expires_at = monotonic() + 30

    def check_deadline(_status: int, remaining: int, _total: int) -> None:
        if remaining and monotonic() >= expires_at:
            raise BackupError("O SQLite permaneceu ocupado. Tente criar o snapshot após o lote atual.")

    destination.parent.mkdir(parents=True)
    with closing(sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True, timeout=3)) as original, closing(
        sqlite3.connect(destination)
    ) as copy:
        if original.execute("PRAGMA page_count").fetchone()[0] * original.execute(
            "PRAGMA page_size"
        ).fetchone()[0] > MAX_BYTES:
            raise BackupError("O SQLite excede o limite de tamanho do snapshot.")
        original.backup(copy, pages=256, progress=check_deadline)
        copy.execute("PRAGMA journal_mode=DELETE")


def create_snapshot(root: Path, directory: Path) -> Path:
    """Copia o SQLite online e os arquivos auxiliares permitidos."""
    root = root.resolve()
    directory = directory.resolve()
    source = root / DATABASE
    if not source.is_file() or source.resolve() != source:
        raise BackupError("Banco canônico local não encontrado no diretório do projeto.")
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".cadim-snapshot-", dir=directory) as staging:
        stage = Path(staging)
        database = stage / DATABASE
        _copy_database(source, database)
        version, rows = _database_report(database)
        paths = [DATABASE]
        for name in SIDECARS:
            auxiliary = root / name
            if not auxiliary.exists():
                continue
            if not auxiliary.is_file() or auxiliary.resolve() != auxiliary or auxiliary.stat().st_size > MAX_BYTES:
                raise BackupError(f"Arquivo auxiliar inválido para o snapshot: {name}.")
            destination = stage / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(auxiliary, destination)
            if name.endswith(".json"):
                json.loads(destination.read_bytes())
            paths.append(name)
        if sum((stage / name).stat().st_size for name in paths) > MAX_BYTES:
            raise BackupError("O conjunto de arquivos excede o limite de tamanho do snapshot.")
        now = datetime.now(UTC)
        manifest = SnapshotManifest(
            format=FORMAT, created_at=now, sqlite_version=version, rows=rows,
            files={name: SnapshotFile(size=(stage / name).stat().st_size, sha256=sha256(stage / name)) for name in paths},
        )
        pending = stage / "snapshot.zip"
        with ZipFile(pending, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr(MANIFEST, manifest.model_dump_json(indent=2))
            for name in paths:
                archive.write(stage / name, arcname=name)
        if pending.stat().st_size > MAX_BYTES:
            raise BackupError("O ZIP excede o limite de tamanho do snapshot.")
        target = directory / f"cadim-snapshot-{now:%Y%m%dT%H%M%S%fZ}.zip"
        replace_file(pending, target)
    return target


def _read_manifest(archive: ZipFile) -> SnapshotManifest:
    members = archive.infolist()
    names = {member.filename for member in members}
    if (len(members) != len(names) or MANIFEST not in names
            or not names <= {MANIFEST, DATABASE, *SIDECARS}
            or archive.getinfo(MANIFEST).file_size > MAX_MANIFEST
            or sum(member.file_size for member in members) > MAX_BYTES + MAX_MANIFEST):
        raise BackupError("O ZIP contém caminhos inválidos ou excede o limite de tamanho.")
    manifest = SnapshotManifest.model_validate_json(archive.read(MANIFEST))
    if manifest.format != FORMAT or DATABASE not in manifest.files or names != {MANIFEST, *manifest.files}:
        raise BackupError("O manifesto não corresponde aos arquivos do snapshot.")
    return manifest


def _unpack_snapshot(path: Path, destination: Path) -> SnapshotManifest:
    if path.stat().st_size > MAX_BYTES:
        raise BackupError("O ZIP excede o limite de tamanho do snapshot.")
    try:
        with ZipFile(path) as archive:
            manifest = _read_manifest(archive)
            for name, expected in manifest.files.items():
                file = destination / name
                if archive.getinfo(name).file_size != expected.size:
                    raise BackupError(f"Tamanho divergente no snapshot: {name}.")
                file.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(name) as original, file.open("xb") as restored:
                    shutil.copyfileobj(original, restored)
                if sha256(file) != expected.sha256:
                    raise BackupError(f"Checksum divergente no snapshot: {name}.")
            (destination / MANIFEST).write_bytes(archive.read(MANIFEST))
    except (BadZipFile, NotImplementedError, ValueError) as error:
        raise BackupError("O ZIP ou o manifesto do snapshot está inválido.") from error
    if _database_report(destination / DATABASE) != (manifest.sqlite_version, manifest.rows):
        raise BackupError("O conteúdo do SQLite não corresponde ao manifesto.")
    return manifest


def verify_snapshot(path: Path) -> SnapshotManifest:
    with TemporaryDirectory(prefix="cadim-check-") as temporary:
        return _unpack_snapshot(path, Path(temporary))


def restore_snapshot(path: Path, destination: Path) -> SnapshotManifest:
    """Publica a restauração somente depois de verificar o pacote inteiro."""
    destination = destination.resolve()
    if destination.exists():
        raise BackupError("Escolha uma pasta nova para restaurar o snapshot.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".cadim-restore-", dir=destination.parent) as temporary:
        stage = Path(temporary) / "restored"
        manifest = _unpack_snapshot(path, stage)
        if destination.exists():
            raise BackupError("A pasta da restauração já existe.")
        stage.rename(destination)
    return manifest


def prune_snapshots(directory: Path, keep: int) -> list[Path]:
    """Aplica retenção somente às cópias reconhecidas e verificadas."""
    if keep < 1:
        raise ValueError("Mantenha pelo menos um snapshot.")
    removed = []
    verified = 0
    for path in sorted(directory.glob("cadim-snapshot-*.zip"), reverse=True):
        if not SNAPSHOT_NAME.fullmatch(path.name) or path.is_symlink() or not path.is_file():
            continue
        try:
            verify_snapshot(path)
        except (BackupError, OSError, sqlite3.Error):
            continue
        verified += 1
        if verified > keep:
            path.unlink()
            removed.append(path)
    return removed
