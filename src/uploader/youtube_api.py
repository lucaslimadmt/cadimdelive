"""Autorização local e agendamento oficial de vídeos no YouTube."""

import json
import re
import subprocess
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING

import httplib2
from google.auth.exceptions import GoogleAuthError, RefreshError
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp
from google_auth_oauthlib.flow import InstalledAppFlow, WSGITimeoutError
from googleapiclient.discovery import build
from googleapiclient.errors import Error as GoogleAPIError, HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseUpload
from oauthlib.oauth2 import OAuth2Error
from pydantic import BaseModel, SecretStr
from requests import RequestException

from src.crawler.curation_media import MediaTools
from src.editor.processing import FinalClip
from src.uploader.publication import (
    PlatformUnavailable, PublicationReceipt, UploadError, UploadUnconfirmed, description_for,
)
from src.utils.atomic_files import atomic_write_text
from src.utils.cost_policy import require
from src.utils.paths import PROFILES_DIR
from src.utils.processes import run_bounded

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from googleapiclient.discovery import Resource
    from src.uploader.scheduler import ReadyClip

CLIENT_NAME = "youtube_oauth_client.json"
TOKEN_NAME = "youtube_oauth_token.json"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.readonly"]
_FAILURES = (GoogleAuthError, GoogleAPIError, httplib2.HttpLib2Error, RequestException, OSError, ValueError)
UPLOAD_MARGIN = timedelta(minutes=3)


class DesktopClient(BaseModel):
    client_id: str
    client_secret: SecretStr
    auth_uri: str
    token_uri: str


def _service(credentials: Credentials):
    http = httplib2.Http(timeout=45)
    # O protocolo de upload usa 308 + Range para confirmar partes recebidas.
    http.redirect_codes = http.redirect_codes - {308}
    transport = AuthorizedHttp(credentials, http=http)
    return build("youtube", "v3", http=transport, cache_discovery=False)


def _channel(service: "Resource") -> dict:
    items = service.channels().list(part="id,snippet", mine=True, maxResults=2).execute().get("items", [])
    if len(items) != 1 or not items[0].get("id"):
        raise PlatformUnavailable("A autorização não identificou um canal do YouTube. Reconecte a conta correta.")
    return items[0]


def _availability(error: Exception) -> PlatformUnavailable:
    if isinstance(error, RefreshError) or (isinstance(error, HttpError) and error.resp.status == 401):
        return PlatformUnavailable("A autorização do YouTube expirou ou foi revogada. Use Conectar YouTube.")
    if isinstance(error, HttpError):
        return PlatformUnavailable(f"A API do YouTube respondeu HTTP {error.resp.status}. Confira a API, a cota e o acesso do canal.")
    return PlatformUnavailable(f"A conexão com a API do YouTube falhou ({type(error).__name__}).")


def short_thumbnail(media: Path, ffmpeg_location: str | None) -> bytes:
    try:
        tools = MediaTools.resolve(ffmpeg_location)
        return run_bounded([
            str(tools.ffmpeg), "-nostdin", "-v", "error", "-ss", "1.2", "-i", str(media.resolve()),
            "-vf", "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,setsar=1",
            "-an", "-frames:v", "1", "-q:v", "2", "-c:v", "mjpeg", "-f", "image2pipe", "pipe:1",
        ], cwd=media.parent, timeout=20, capture=True)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise UploadError("Falha ao extrair a miniatura vertical do clipe local.") from error


class YouTubePublisher:
    def __init__(self, made_for_kids: bool | None, *, directory: Path = PROFILES_DIR) -> None:
        self.made_for_kids = made_for_kids
        self.client_file = directory / CLIENT_NAME
        self.token_file = directory / TOKEN_NAME
        self._channel_id: str | None = None

    def connect(self) -> str:
        try:
            document = json.loads(self.client_file.read_bytes())
            desktop = DesktopClient.model_validate(document.get("installed") if isinstance(document, dict) else None)
        except (OSError, ValueError) as error:
            raise PlatformUnavailable(f"Salve o JSON do cliente OAuth do tipo App para computador em data/profiles/{CLIENT_NAME}.") from error
        if (desktop.auth_uri not in {"https://accounts.google.com/o/oauth2/auth", "https://accounts.google.com/o/oauth2/v2/auth"}
            or desktop.token_uri != "https://oauth2.googleapis.com/token"):
            raise PlatformUnavailable("O JSON OAuth não aponta para os endereços oficiais do Google.")
        try:
            flow = InstalledAppFlow.from_client_config(document, SCOPES, autogenerate_code_verifier=True)
            credentials = flow.run_local_server(
                host="127.0.0.1", port=0, timeout_seconds=180, prompt="consent",
                authorization_prompt_message="",
                success_message="Autorização recebida. Volte ao Cadim de Live para conferir o canal.",
            )
            if not credentials.refresh_token or not credentials.has_scopes(SCOPES):
                raise PlatformUnavailable("Autorize o acesso ao canal e a permissão de envio na tela do Google.")
            with closing(_service(credentials)) as service:
                channel = _channel(service)
            atomic_write_text(self.token_file, credentials.to_json())
            return channel.get("snippet", {}).get("title") or channel["id"]
        except (OAuth2Error, WSGITimeoutError, Warning) as error:
            raise PlatformUnavailable("A autorização não foi concluída. Abra Conectar YouTube e autorize o canal correto.") from error
        except _FAILURES as error:
            raise _availability(error) from error

    @contextmanager
    def _session(self) -> "Iterator[Resource]":
        try:
            credentials = Credentials.from_authorized_user_file(str(self.token_file), scopes=SCOPES)
        except (OSError, ValueError) as error:
            raise PlatformUnavailable("Use Conectar YouTube para salvar a autorização neste computador.") from error
        previous = credentials.to_json()
        with closing(_service(credentials)) as service:
            try:
                yield service
            finally:
                updated = credentials.to_json()
                if updated != previous:
                    atomic_write_text(self.token_file, updated)

    def check(self) -> str:
        try:
            with self._session() as service:
                channel = _channel(service)
            if self.made_for_kids is None:
                raise PlatformUnavailable("Defina a opção de conteúdo para crianças nas configurações do YouTube.")
        except _FAILURES as error:
            raise _availability(error) from error
        self._channel_id = channel["id"]
        return channel.get("snippet", {}).get("title") or channel["id"]

    def find_channel_video(self, remote_id: str, channel_id: str | None) -> dict | None:
        try:
            with self._session() as service:
                linked_channel = _channel(service)["id"]
                if channel_id and channel_id != linked_channel:
                    raise UploadError("O canal vinculado é diferente do canal usado no envio anterior. Reconecte o canal correto.")
                response = service.videos().list(part="status,snippet", id=remote_id).execute()
        except _FAILURES as error:
            raise _availability(error) from error
        items = response.get("items") if isinstance(response, dict) else None
        if not isinstance(items, list):
            raise UploadError("O YouTube não confirmou o estado do envio anterior. Tente verificar novamente.")
        if not items:
            return None
        video = items[0]
        if (len(items) != 1 or not isinstance(video, dict) or video.get("id") != remote_id
            or (video.get("snippet") or {}).get("channelId") != linked_channel):
            raise UploadError("O YouTube retornou um vídeo de outro canal. Confira a conexão.")
        if not isinstance(video.get("status"), dict) or not video["status"].get("privacyStatus"):
            raise UploadError("O YouTube não informou a visibilidade do vídeo. Tente verificar novamente.")
        return video

    def require_retry_safe(self, remote_id: str, channel_id: str | None) -> None:
        video = self.find_channel_video(remote_id, channel_id)
        if video is None:
            return
        status = video["status"]
        if status.get("publishAt") or status.get("privacyStatus") != "private":
            raise UploadError("O envio anterior ainda está agendado ou visível no YouTube. Deixe-o privado e retire o horário no Studio.")

    def status(self, remote_id: str, *, expected_slot: datetime | None = None) -> str:
        try:
            with self._session() as service:
                items = service.videos().list(part="status", id=remote_id).execute().get("items", [])
        except _FAILURES as error:
            raise _availability(error) from error
        status = next((item["status"] for item in items if item.get("id") == remote_id and "status" in item), None)
        if status is None:
            raise UploadError("O YouTube não retornou o vídeo para conferir a publicação.")
        if status.get("uploadStatus") in {"deleted", "failed", "rejected"}:
            return "failed"
        if status.get("uploadStatus") != "processed":
            return "pending"
        if status.get("privacyStatus") == "public":
            return "published"
        if status.get("privacyStatus") == "private" and expected_slot and status.get("publishAt"):
            try:
                if datetime.fromisoformat(status["publishAt"]) == expected_slot:
                    return "scheduled"
            except (TypeError, ValueError):
                pass
        return "pending"

    def apply_thumbnail(self, remote_id: str, media: Path, ffmpeg_location: str | None, *,
                        expected_channel: str | None = None) -> bool:
        try:
            with self._session() as service:
                rows = service.videos().list(part="processingDetails,snippet", id=remote_id).execute().get("items", [])
                video = next((row for row in rows if row.get("id") == remote_id), {})
                if not video:
                    raise UploadError("O YouTube não retornou o vídeo para conferir a miniatura.")
                snippet = video.get("snippet", {})
                if expected_channel and snippet.get("channelId") != expected_channel:
                    raise UploadError("O YouTube retornou outro canal. Confira a conexão antes de aplicar a miniatura.")
                if snippet.get("thumbnails", {}).get("shortsAspectRatio"):
                    return True
                processing = video.get("processingDetails", {}).get("processingStatus")
                if processing in {"failed", "terminated"}:
                    raise UploadError("O YouTube interrompeu o processamento antes da miniatura.")
                if processing != "succeeded":
                    return False
                thumbnail = short_thumbnail(media, ffmpeg_location)
                if not thumbnail:
                    raise UploadError("O FFmpeg não encontrou uma imagem para usar como miniatura.")
                image = MediaIoBaseUpload(BytesIO(thumbnail), mimetype="image/jpeg")
                response = service.thumbnails().set(videoId=remote_id, media_body=image).execute()
                if not response.get("items"):
                    raise UploadError("O YouTube não confirmou a miniatura.")
                return True
        except HttpError as error:
            if error.resp.status == 403:
                raise UploadError("O YouTube recusou a miniatura (HTTP 403). Confira a permissão de miniaturas do canal.") from error
            raise _availability(error) from error
        except _FAILURES as error:
            raise _availability(error) from error

    def upload(self, clip: "ReadyClip", slot: datetime, begin: "Callable[[], None]") -> PublicationReceipt:
        require("youtube", "publish")
        metadata = clip.metadata
        info = metadata.render.media if isinstance(metadata, FinalClip) else metadata.media
        if not (0 < info.width <= info.height and 0 < info.duration <= 60):
            raise UploadError("O MP4 precisa ser vertical ou quadrado e ter até 60 segundos para o fluxo automático do Cadim.")
        if not self._channel_id:
            self.check()
        if slot <= datetime.now(UTC) + UPLOAD_MARGIN:
            raise UploadError("O horário está próximo demais para enviar ao YouTube.")
        try:
            media = MediaFileUpload(str(clip.media), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
        except OSError as error:
            raise UploadError("Não foi possível abrir o MP4 para envio ao YouTube.") from error
        title = clip.publication_title
        description = re.sub(r"[<>]", "", description_for(clip)).encode()[:5000].decode(errors="ignore")
        if not title:
            raise UploadError("O título ficou vazio para o YouTube.")
        publish_at = slot.astimezone(UTC).isoformat(timespec="seconds")
        body = {
            "snippet": {"title": title, "description": description, "categoryId": "24"},
            "status": {"privacyStatus": "private", "publishAt": publish_at, "selfDeclaredMadeForKids": self.made_for_kids},
        }
        started = False
        try:
            with self._session() as service:
                request = service.videos().insert(part="snippet,status", body=body, media_body=media)
                begin()
                started = True
                deadline = monotonic() + 1800
                response = None
                while response is None and monotonic() < deadline and slot > datetime.now(UTC) + UPLOAD_MARGIN:
                    _, response = request.next_chunk(num_retries=2)
            remote_id = response.get("id", "") if isinstance(response, dict) else ""
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", remote_id):
                raise UploadError("O YouTube não confirmou o ID do vídeo. Confira o Studio antes de tentar de novo.")
            receipt = PublicationReceipt("youtube_api", remote_id, f"https://youtu.be/{remote_id}", self._channel_id)
            status = response.get("status") or {}
            try:
                confirmed = datetime.fromisoformat(status.get("publishAt") or "")
            except (ValueError, TypeError):
                confirmed = None
            if status.get("privacyStatus") != "private" or confirmed != slot:
                raise UploadUnconfirmed(f"O YouTube não confirmou o horário solicitado para {remote_id}. Confira o Studio.", receipt)
            return receipt
        except _FAILURES as error:
            if not started:
                raise _availability(error) from error
            raise UploadError(f"{_availability(error)} Confira o Studio antes de tentar de novo.") from error
