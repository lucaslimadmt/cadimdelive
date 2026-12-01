from contextlib import nullcontext
from unittest.mock import MagicMock

import pytest

from src.utils.canonical_state import CanonicalState
from src.utils.cost_policy import CostBlocked
from src.utils.drive_backup import DriveBackups
from src.utils.state_backup import DATABASE, FORMAT, BackupError, create_snapshot, sha256


@pytest.fixture
def storage(tmp_path, monkeypatch):
    with CanonicalState(tmp_path / DATABASE).connect():
        pass
    archive = create_snapshot(tmp_path, tmp_path / "backup")
    drive = DriveBackups(tmp_path, standard_without_billing=True)
    service = MagicMock()
    monkeypatch.setattr(drive, "_authorized_service", lambda: nullcontext(service))
    return drive, service, archive


def _item(archive):
    digest = sha256(archive)
    return {
        "id": "remote-file", "name": archive.name, "size": str(archive.stat().st_size),
        "appProperties": {"cadim_format": FORMAT, "cadim_sha256": digest},
        "sha256Checksum": digest, "ownedByMe": True, "shared": False, "trashed": False,
    }


def test_drive_requires_standard_project(tmp_path):
    with pytest.raises(CostBlocked, match="Standard"):
        DriveBackups(tmp_path)


@pytest.mark.parametrize("quota", [{}, {"limit": "1000", "usage": "999"}])
def test_upload_blocks_unknown_or_insufficient_space(storage, quota):
    drive, service, archive = storage
    service.files().list().execute.return_value = {"files": []}
    service.about().get().execute.return_value = {"storageQuota": quota}
    with pytest.raises(CostBlocked, match="franquia"):
        drive.upload(archive)
    service.files().create.assert_not_called()
    assert archive.is_file()


def test_upload_verifies_checksum_and_reuses_existing_backup(storage):
    drive, service, archive = storage
    item = _item(archive)
    service.about().get().execute.return_value = {"storageQuota": {"limit": "10000000", "usage": "20"}}
    service.files().create().execute.return_value = item
    service.files().create.reset_mock()
    service.files().list().execute.side_effect = [{"files": []}, {"files": [item]}]
    assert drive.upload(archive) == drive.upload(archive) == item["id"]
    service.files().create.assert_called_once()
    body = service.files().create.call_args.kwargs["body"]
    assert body == {"name": archive.name, "appProperties": item["appProperties"]}


@pytest.mark.parametrize("damaged", [False, True])
def test_download_publishes_only_verified_snapshot(storage, tmp_path, monkeypatch, damaged):
    drive, service, archive = storage
    item = _item(archive)
    service.files().get().execute.return_value = item
    contents = archive.read_bytes()

    class Download:
        def __init__(self, file, request, *, chunksize):
            self.file = file

        def next_chunk(self):
            self.file.write(contents[:-1] + b"x" if damaged else contents)
            return None, True

    monkeypatch.setattr("src.utils.drive_backup.MediaIoBaseDownload", Download)
    destination = tmp_path / "retorno-drive"
    if damaged:
        with pytest.raises(BackupError, match="corrompida"):
            drive.download(item["id"], destination)
        assert list(destination.iterdir()) == []
    else:
        assert drive.download(item["id"], destination).read_bytes() == contents
