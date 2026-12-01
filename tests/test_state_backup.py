import json
import sqlite3
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

import pytest

from src.utils.canonical_state import CanonicalState
from src.utils.state_backup import DATABASE, BackupError, create_snapshot, prune_snapshots, restore_snapshot, verify_snapshot


@pytest.fixture
def live_root(tmp_path: Path) -> Path:
    root = tmp_path / "projeto com espaços"
    state = CanonicalState(root / DATABASE)
    with state.connect(write=True) as connection:
        connection.execute("INSERT INTO migration VALUES ('verificacao')")
    (root / ".env").write_text("EXAMPLE_SECRET=nao-incluir", encoding="utf-8")
    (root / "config.yaml").write_text("brand: Cadim", encoding="utf-8")
    (root / "data/state/telegram_review.json").write_text('{"offset": 123}', encoding="utf-8")
    return root


def test_snapshot_restores_committed_wal_in_isolation(live_root, tmp_path):
    source = CanonicalState(live_root / DATABASE)
    with closing(sqlite3.connect(source.path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("INSERT INTO migration VALUES ('confirmada_no_wal')")
        writer.commit()
        assert source.path.with_name("cadim.sqlite3-wal").stat().st_size > 0
        snapshot = create_snapshot(live_root, tmp_path / "backups")
        writer.execute("INSERT INTO migration VALUES ('posterior')")
        writer.commit()
    destination = tmp_path / "recuperado"
    manifest = restore_snapshot(snapshot, destination)
    assert verify_snapshot(snapshot) == manifest
    assert manifest.rows["migration"] == 2
    assert not (destination / ".env").exists()
    assert (destination / "config.yaml").read_text(encoding="utf-8") == "brand: Cadim"
    assert json.loads((destination / "data/state/telegram_review.json").read_bytes()) == {"offset": 123}
    with CanonicalState(destination / DATABASE).connect() as restored:
        assert restored.execute("SELECT name FROM migration ORDER BY name").fetchall() == [
            ("confirmada_no_wal",), ("verificacao",),
        ]
    with source.connect() as original:
        assert original.execute("SELECT count(*) FROM migration").fetchone() == (3,)
    with pytest.raises(BackupError, match="pasta nova"):
        restore_snapshot(snapshot, destination)


@pytest.mark.parametrize("damage", ["checksum", "traversal", "rows"])
def test_restore_rejects_invalid_archive_before_publishing(live_root, tmp_path, damage):
    snapshot = create_snapshot(live_root, tmp_path / "backups")
    with ZipFile(snapshot) as original:
        contents = {name: original.read(name) for name in original.namelist()}
    if damage == "checksum":
        contents[DATABASE] = b"0" * len(contents[DATABASE])
    elif damage == "traversal":
        contents["../outside.txt"] = b"arquivo externo"
    else:
        manifest = json.loads(contents["manifest.json"])
        manifest["rows"]["publish_job"] = 40
        contents["manifest.json"] = json.dumps(manifest).encode()
    altered = tmp_path / "alterado.zip"
    with ZipFile(altered, "w") as invalid:
        for name, data in contents.items():
            invalid.writestr(name, data)
    with pytest.raises(BackupError):
        restore_snapshot(altered, tmp_path / "recuperado")
    assert not (tmp_path / "recuperado").exists()
    assert not (tmp_path / "outside.txt").exists()


def test_retention_keeps_recent_valid_files_and_ignores_other_backups(live_root, tmp_path):
    directory = tmp_path / "backups"
    snapshots = [create_snapshot(live_root, directory) for _ in range(3)]
    other = directory / "exportacao-manual.zip"
    damaged = directory / "cadim-snapshot-99991128T140405123456Z.zip"
    for path in (other, damaged):
        path.write_bytes(b"arquivo de outro formato")
    assert prune_snapshots(directory, keep=2) == snapshots[:1]
    assert all(path.exists() for path in (*snapshots[1:], other, damaged))
