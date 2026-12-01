"""Cópia opcional de snapshots para um Google Drive no nível Standard."""

import json
import re
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import httplib2
from filelock import FileLock
from google.auth.exceptions import GoogleAuthError
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp
from google_auth_oauthlib.flow import InstalledAppFlow, WSGITimeoutError
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload
from oauthlib.oauth2 import OAuth2Error
from requests import RequestException

from src.utils.atomic_files import atomic_write_text, replace_file
from src.utils.cost_policy import CostBlocked, require
from src.utils.state_backup import FORMAT, MAX_BYTES, SNAPSHOT_NAME, BackupError, sha256, verify_snapshot

CLIENT = "drive_oauth_client.json"
TOKEN = "drive_oauth_token.json"
SCOPE = "https://www.googleapis.com/auth/drive.file"
FILE_FIELDS = "id,name,size,sha256Checksum,appProperties,trashed,ownedByMe,shared"
FILE_ID = re.compile(r"[A-Za-z0-9_-]+")
DIGEST = re.compile(r"[a-f0-9]{64}")
TOKEN_URI = "https://oauth2.googleapis.com/token"
DOWNLOAD_CHUNK = 1024 * 1024


class DriveBackups:
    def __init__(self, profiles: Path, *, standard_without_billing: bool = False) -> None:
        require("drive", "backup")
        if not standard_without_billing:
            raise CostBlocked("R$0 | Confirme o projeto Drive Standard sem faturamento antes de usar a API.")
        self.profiles = profiles

    def _service(self, credentials: Credentials):
        if credentials.token_uri != TOKEN_URI or not credentials.refresh_token or not credentials.has_scopes([SCOPE]):
            raise BackupError("A autorização do Drive está inválida. Execute drive-conectar.")
        http = httplib2.Http(timeout=45)
        http.redirect_codes -= {308}
        return build("drive", "v3", http=AuthorizedHttp(credentials, http=http), cache_discovery=False)

    def connect(self) -> None:
        try:
            document = json.loads((self.profiles / CLIENT).read_bytes())
            client = document["installed"]
            if (client["token_uri"] != TOKEN_URI or client["auth_uri"] not in {
                "https://accounts.google.com/o/oauth2/auth", "https://accounts.google.com/o/oauth2/v2/auth",
            }):
                raise ValueError("endpoints OAuth incompatíveis")
            flow = InstalledAppFlow.from_client_config(document, [SCOPE], autogenerate_code_verifier=True)
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise BackupError(f"Salve o cliente OAuth de desktop do Drive em data/profiles/{CLIENT}.") from error
        try:
            credentials = flow.run_local_server(
                host="127.0.0.1", port=0, timeout_seconds=180, prompt="consent",
                authorization_prompt_message="", success_message="Acesso ao Drive autorizado. Volte ao Cadim de Live.",
            )
            with closing(self._service(credentials)) as service:
                self._available_bytes(service)
            atomic_write_text(self.profiles / TOKEN, credentials.to_json())
        except (OAuth2Error, WSGITimeoutError, RequestException, Warning) as error:
            raise BackupError("A autorização do Drive não foi concluída.") from error

    def _authorized_service(self):
        try:
            document = json.loads((self.profiles / TOKEN).read_bytes())
            if document.get("scopes") != [SCOPE]:
                raise ValueError("escopo inesperado")
            credentials = Credentials.from_authorized_user_info(document, [SCOPE])
        except (AttributeError, ValueError, OSError) as error:
            raise BackupError("A autorização do Drive não está disponível. Execute drive-conectar.") from error
        return closing(self._service(credentials))

    @staticmethod
    def _available_bytes(service) -> int:
        quota = service.about().get(fields="storageQuota(limit,usage)").execute().get("storageQuota", {})
        try:
            limit, usage = int(quota["limit"]), int(quota["usage"])
            if limit <= 0 or usage < 0:
                raise ValueError
        except (KeyError, TypeError, ValueError) as error:
            raise CostBlocked("R$0 | O Drive não informou uma franquia de armazenamento verificável.") from error
        return max(0, limit - usage)

    @staticmethod
    def _digest(item: dict) -> str:
        properties = item.get("appProperties") or {}
        digest = properties.get("cadim_sha256", "")
        if (not item.get("ownedByMe") or item.get("shared") or item.get("trashed")
                or not SNAPSHOT_NAME.fullmatch(item.get("name", "")) or properties.get("cadim_format") != FORMAT
                or not DIGEST.fullmatch(digest) or item.get("sha256Checksum") != digest):
            raise BackupError("O arquivo no Drive não é um snapshot privado e verificável do Cadim.")
        return digest

    @classmethod
    def _files(cls, service, digest: str | None = None) -> list[dict]:
        query = f"trashed = false and 'me' in owners and appProperties has {{ key='cadim_format' and value='{FORMAT}' }}"
        if digest is not None:
            query += f" and appProperties has {{ key='cadim_sha256' and value='{digest}' }}"
        files = []
        page_token = None
        while True:
            response = service.files().list(
                q=query, fields=f"nextPageToken,files({FILE_FIELDS})", pageToken=page_token, pageSize=100,
            ).execute()
            for item in response.get("files", []):
                try:
                    cls._digest(item)
                except BackupError:
                    continue
                files.append(item)
            page_token = response.get("nextPageToken")
            if not page_token:
                return sorted(files, key=lambda item: item["name"], reverse=True)

    def upload(self, archive: Path) -> str:
        verify_snapshot(archive)
        if not SNAPSHOT_NAME.fullmatch(archive.name):
            raise BackupError("Mantenha o nome gerado pelo Cadim para enviar a cópia ao Drive.")
        digest = sha256(archive)
        size = archive.stat().st_size
        with FileLock(str(self.profiles / "drive_backup.lock"), timeout=3), self._authorized_service() as service:
            existing = self._files(service, digest)
            if existing:
                return existing[0]["id"]
            if self._available_bytes(service) < size:
                raise CostBlocked("R$0 | Espaço insuficiente na franquia atual do Drive. Snapshot local preservado.")
            with archive.open("rb") as content:
                media = MediaIoBaseUpload(content, mimetype="application/zip", resumable=True)
                result = service.files().create(
                    body={"name": archive.name, "appProperties": {"cadim_format": FORMAT, "cadim_sha256": digest}},
                    media_body=media, fields=FILE_FIELDS,
                ).execute()
            if self._digest(result) != digest:
                raise BackupError("O checksum da cópia no Drive diverge do snapshot local.")
            return result["id"]

    def list_backups(self) -> list[dict]:
        with self._authorized_service() as service:
            return self._files(service)

    def download(self, file_id: str, directory: Path) -> Path:
        if not FILE_ID.fullmatch(file_id):
            raise BackupError("Informe o ID do arquivo exibido por drive-listar.")
        with self._authorized_service() as service:
            item = service.files().get(fileId=file_id, fields=FILE_FIELDS).execute()
            digest = self._digest(item)
            size = int(item.get("size", 0))
            if not 0 < size <= MAX_BYTES:
                raise BackupError("O arquivo do Drive excede o limite do snapshot ou está vazio.")
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / item["name"]
            if target.exists():
                if sha256(target) != digest:
                    raise BackupError("Já existe um arquivo local diferente com o nome do snapshot.")
                verify_snapshot(target)
                return target
            with TemporaryDirectory(prefix=".cadim-drive-", dir=directory) as temporary:
                pending = Path(temporary) / "snapshot.zip"
                with pending.open("wb") as content:
                    download = MediaIoBaseDownload(content, service.files().get_media(fileId=file_id), chunksize=DOWNLOAD_CHUNK)
                    done = False
                    while not done:
                        _, done = download.next_chunk()
                        if content.tell() > size:
                            raise BackupError("O download excedeu o tamanho anunciado pelo Drive.")
                if pending.stat().st_size != size or sha256(pending) != digest:
                    raise BackupError("A cópia recuperada do Drive está incompleta ou corrompida.")
                verify_snapshot(pending)
                if target.exists():
                    raise BackupError("O destino local do snapshot passou a existir durante o download.")
                replace_file(pending, target)
        return target


def drive_error(error: Exception) -> str:
    if isinstance(error, HttpError):
        return f"Drive respondeu HTTP {error.resp.status}. Confira a autorização, a API e a franquia do projeto Standard."
    return f"Conexão com o Drive indisponível ({type(error).__name__})."


DRIVE_ERRORS = (GoogleAuthError, HttpError, httplib2.HttpLib2Error, RequestException)
