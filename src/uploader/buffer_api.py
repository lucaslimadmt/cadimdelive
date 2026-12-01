"""Agenda os clipes aprovados no TikTok pelo Buffer."""

import re
from datetime import UTC, datetime, timedelta
from hashlib import file_digest
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

import boto3
import httpx
from boto3.exceptions import S3UploadFailedError
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from src.uploader.cloudinary_host import CloudinaryHost
from src.uploader.publication import (
    PlatformUnavailable, PublicationReceipt, UploadError, UploadRejected, UploadUnconfirmed, description_for,
)
from src.utils.config import EnvironmentConfig
from src.utils.cost_policy import CostBlocked, require

if TYPE_CHECKING:
    from collections.abc import Callable
    from src.uploader.scheduler import ReadyClip

BUFFER_URL = "https://api.buffer.com"
BUFFER_FREE_QUEUE_LIMIT = 10
CHANNEL = """query VerifyChannel($input: ChannelInput!) {
  channel(input: $input) { id organizationId service displayName isDisconnected isLocked isQueuePaused }
}"""
SCHEDULED_POSTS = """query ScheduledPosts($input: PostsInput!, $first: Int!) {
  posts(input: $input, first: $first) { edges { node { dueAt } } }
}"""
ORGANIZATIONS = """query ListOrganizations {
  account { organizations { id limits { channels scheduledPosts } } }
}"""
CHANNELS = """query ListChannels($input: ChannelsInput!) {
  channels(input: $input) { id service displayName isDisconnected }
}"""
CREATE_POST = """mutation ScheduleClip($input: CreatePostInput!) {
  createPost(input: $input) {
    __typename
    ... on PostActionSuccess { post { id status dueAt } }
    ... on MutationError { message }
  }
}"""
POST_STATUS = """query CheckPost($input: PostInput!) {
  post(input: $input) { id status }
}"""


class BufferQueueFull(UploadRejected):
    """O Buffer recusou o agendamento por limite de fila ou de publicações."""


def _graph(api_key: str, query: str, variables: dict | None = None) -> dict:
    try:
        operation = "connection" if query in {CHANNEL, SCHEDULED_POSTS, ORGANIZATIONS, CHANNELS, POST_STATUS} else "publish"
        require("buffer", operation)
        response = httpx.post(BUFFER_URL, headers={"Authorization": f"Bearer {api_key}"},
                              json={"query": query, "variables": variables or {}}, timeout=25)
        if response.status_code in {401, 403}:
            raise PlatformUnavailable("A chave do Buffer foi recusada. Confira a chave e reconecte a conta se necessário.")
        if response.status_code == 429:
            raise PlatformUnavailable("O Buffer limitou as chamadas. A fila será retomada em outro lote.")
        response.raise_for_status()
        body = response.json()
    except CostBlocked as error:
        raise PlatformUnavailable(str(error)) from None
    except (httpx.HTTPError, ValueError) as error:
        raise UploadError(f"Falha na API do Buffer ({type(error).__name__}).") from error
    if not isinstance(body, dict) or body.get("errors") or not isinstance(body.get("data"), dict):
        raise UploadError("O Buffer não confirmou a operação. Confira a fila no Buffer.")
    return body["data"]


def list_tiktok_channels(environment: EnvironmentConfig) -> list[dict]:
    if not environment.buffer_api_key:
        raise PlatformUnavailable("Configure BUFFER_API_KEY para listar as contas do Buffer.")
    key = environment.buffer_api_key.get_secret_value()
    account = _graph(key, ORGANIZATIONS).get("account") or {}
    result = []
    for organization in account.get("organizations", []):
        channels = _graph(key, CHANNELS, {"input": {"organizationId": organization["id"]}}).get("channels", [])
        result.extend(channel for channel in channels if channel.get("service") == "tiktok")
    return result


class BufferPublisher:
    def __init__(self, environment: EnvironmentConfig, *, media_host: Literal["r2", "cloudinary"] = "r2") -> None:
        if not environment.buffer_api_key or not environment.buffer_tiktok_channel_id:
            raise PlatformUnavailable("Configure a chave do Buffer e o ID da conta TikTok.")
        self.api_key = environment.buffer_api_key.get_secret_value()
        self.channel_id = environment.buffer_tiktok_channel_id
        self._environment = environment
        self._media_host = media_host
        self._cloudinary: CloudinaryHost | None = None
        self._checked = False
        self._organization_id: str | None = None

    def _check_publication_policy(self) -> None:
        try:
            require("buffer", "publish")
            require(self._media_host, "storage")
        except CostBlocked as error:
            raise PlatformUnavailable(str(error)) from None

    def _verify_free_limits(self, organization_id: str) -> None:
        account = _graph(self.api_key, ORGANIZATIONS).get("account") or {}
        try:
            organization = next(org for org in account["organizations"] if org["id"] == organization_id)
            limits = organization["limits"]
            if (type(limits["channels"]) is not int or not 1 <= limits["channels"] <= 3
                or type(limits["scheduledPosts"]) is not int or limits["scheduledPosts"] != BUFFER_FREE_QUEUE_LIMIT):
                raise ValueError
        except (KeyError, StopIteration, TypeError, ValueError):
            raise PlatformUnavailable("R$0 | O Buffer não confirmou os limites do plano Free para este canal.") from None

    def _configure_r2(self) -> None:
        try:
            require("r2", "storage")
        except CostBlocked as error:
            raise PlatformUnavailable(str(error)) from None
        environment = self._environment
        if not all((environment.r2_account_id, environment.r2_access_key_id, environment.r2_secret_access_key,
                    environment.r2_bucket, environment.r2_public_url)):
            raise PlatformUnavailable("Configure a hospedagem R2 para publicar no TikTok pelo Buffer.")
        assert environment.r2_access_key_id and environment.r2_secret_access_key
        self.bucket = environment.r2_bucket
        self.public_url = (environment.r2_public_url or "").rstrip("/")
        try:
            origin = urlsplit(self.public_url)
        except ValueError as error:
            raise PlatformUnavailable("Informe uma URL pública HTTPS válida para o bucket R2.") from error
        if (origin.scheme != "https" or not origin.hostname or origin.username or origin.query or origin.fragment
            or origin.path or not re.fullmatch(r"[0-9a-f]{32}", environment.r2_account_id or "")):
            raise PlatformUnavailable("Confira o ID da conta R2 e a URL pública HTTPS do bucket, sem caminho.")
        self._storage = boto3.client(
            "s3", endpoint_url=f"https://{environment.r2_account_id}.r2.cloudflarestorage.com",
            aws_access_key_id=environment.r2_access_key_id.get_secret_value(),
            aws_secret_access_key=environment.r2_secret_access_key.get_secret_value(),
            region_name="auto", config=Config(connect_timeout=10, read_timeout=45,
                                               retries={"total_max_attempts": 2, "mode": "standard"}),
        )

    def check(self) -> str:
        self._check_publication_policy()
        try:
            channel = _graph(self.api_key, CHANNEL, {"input": {"id": self.channel_id}}).get("channel")
            if not channel or channel.get("service") != "tiktok":
                raise PlatformUnavailable("O canal configurado no Buffer não é uma conta TikTok disponível.")
            if channel.get("isDisconnected") or channel.get("isLocked") or channel.get("isQueuePaused"):
                raise PlatformUnavailable("Reconecte a conta TikTok ou retome a fila no Buffer.")
            if self._media_host == "cloudinary":
                organization_id = channel.get("organizationId")
                if not isinstance(organization_id, str) or not organization_id:
                    raise PlatformUnavailable("O Buffer não informou a organização do canal TikTok.")
                self._verify_free_limits(organization_id)
                self._cloudinary = CloudinaryHost(self._environment)
                self._cloudinary.check()
            else:
                self._configure_r2()
                self._storage.head_bucket(Bucket=self.bucket)
        except (BotoCoreError, ClientError) as error:
            raise PlatformUnavailable("O Cadim não conseguiu acessar o bucket R2. Confira as permissões da chave.") from error
        self._organization_id = channel.get("organizationId")
        self._checked = True
        return channel.get("displayName") or channel["id"]

    def scheduled_times(self) -> list[datetime | None]:
        """Consulta até o limite da fila Free, incluindo agendamentos feitos fora do Cadim."""
        if not self._checked:
            self.check()
        if not self._organization_id:
            raise UploadError("O Buffer não informou a organização da conta TikTok.")
        data = _graph(self.api_key, SCHEDULED_POSTS, {
            "first": BUFFER_FREE_QUEUE_LIMIT,
            "input": {
                "organizationId": self._organization_id,
                "filter": {"status": ["scheduled", "sending"], "channelIds": [self.channel_id]},
            },
        })
        try:
            return [self._scheduled_time(edge["node"]["dueAt"]) for edge in data["posts"]["edges"]]
        except (KeyError, TypeError, ValueError) as error:
            raise UploadError("O Buffer não confirmou os horários ocupados na fila.") from error

    @staticmethod
    def _scheduled_time(value: str | None) -> datetime | None:
        if value is None:
            return None
        slot = datetime.fromisoformat(value)
        if slot.utcoffset() is None:
            raise ValueError("Horário do Buffer sem fuso.")
        return slot

    def _host_clip(self, clip: "ReadyClip") -> tuple[str, str | None]:
        reference = None
        try:
            if self._cloudinary:
                identity = f"{clip.metadata.source.vod.streamer_slug}/{clip.metadata.clip_id}"
                url, reference = self._cloudinary.upload(clip.media, identity=identity)
            else:
                # O hash do MP4 mantém a mesma chave em retomadas.
                with clip.media.open("rb") as source:
                    digest = file_digest(source, "sha256").hexdigest()
                key = f"cadim/{digest}.mp4"
                url = f"{self.public_url}/{key}"
                self._storage.upload_file(str(clip.media), self.bucket, key,
                                          ExtraArgs={"ContentType": "video/mp4", "CacheControl": "public, max-age=300"})
            response = httpx.head(url, timeout=15)
            response.raise_for_status()
            if "video/mp4" not in response.headers.get("content-type", "").lower():
                raise UploadError("O link público da hospedagem não retornou um arquivo MP4.")
        except (BotoCoreError, ClientError, S3UploadFailedError, httpx.HTTPError) as error:
            raise PlatformUnavailable("O MP4 não ficou acessível pelo link público. Confira a hospedagem.") from error
        return url, reference

    def remote_status(self, remote_id: str) -> str:
        post = _graph(self.api_key, POST_STATUS, {"input": {"id": remote_id}}).get("post")
        if not post or post.get("id") != remote_id or not isinstance(post.get("status"), str):
            raise UploadError("O Buffer não retornou o status da postagem.")
        return post["status"]

    def status(self, remote_id: str) -> str:
        return {"sent": "published", "error": "failed"}.get(self.remote_status(remote_id), "pending")

    def upload(self, clip: "ReadyClip", slot: datetime, begin: "Callable[[], None]") -> PublicationReceipt:
        self._check_publication_policy()
        if not self._checked:
            self.check()
        try:
            url, reference = self._host_clip(clip)
        except OSError as error:
            raise UploadError("Não foi possível preparar o MP4 local para o Buffer.") from error
        if slot <= datetime.now(UTC) + timedelta(minutes=1):
            raise UploadError("O horário ficou próximo demais enquanto o vídeo era hospedado.")
        spec = {
            "channelId": self.channel_id, "text": f"{clip.publication_title}\n\n{description_for(clip, platform='tiktok')}"[:2200],
            "schedulingType": "automatic", "mode": "customScheduled",
            "dueAt": slot.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "assets": [{"video": {"url": url}}],
        }
        begin()
        try:
            post_result = _graph(self.api_key, CREATE_POST, {"input": spec}).get("createPost")
        except PlatformUnavailable as error:
            raise UploadRejected(str(error)) from error
        if not isinstance(post_result, dict):
            raise UploadError("O Buffer não confirmou a criação do post. Confira a fila antes de reenviar.")
        result_type = post_result.get("__typename")
        if result_type in {"PostLimitReachedError", "LimitReachedError"}:
            raise BufferQueueFull("O Buffer atingiu o limite de agendamentos. O clipe continua na fila do Cadim.")
        rejected = {
            "PostInvalidInputError": "O Buffer recusou os campos do post. Confira a conta, o texto e o vídeo.",
            "UnauthorizedError": "O Buffer recusou a operação na conta TikTok. Revise as permissões.",
            "NotFoundError": "O Buffer não encontrou o canal de publicação selecionado.",
        }
        if result_type in rejected:
            raise UploadRejected(rejected[result_type])
        post = post_result.get("post")
        if not isinstance(post, dict) or not post.get("id"):
            raise UploadError("O Buffer não devolveu o ID do post. Confira a fila antes de reenviar.")
        try:
            confirmed = datetime.fromisoformat(post.get("dueAt") or "")
        except (TypeError, ValueError):
            confirmed = None
        receipt = PublicationReceipt("buffer", post["id"], cloudinary_asset=reference)
        if post.get("status") != "scheduled" or confirmed != slot:
            raise UploadUnconfirmed(f"O Buffer não confirmou o horário solicitado. Confira o post {post['id']} na fila.", receipt)
        return receipt
