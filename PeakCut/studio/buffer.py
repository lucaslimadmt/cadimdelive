"""TikTok publishing through Buffer and temporary Cloudinary Free media."""
import re
import time
from datetime import datetime, timezone
from hashlib import sha256
from urllib.parse import urlsplit

import httpx


QUEUE_LIMIT = 10
QUEUE_FULL = "Waiting for a free slot in Buffer."
MAX_VIDEO_BYTES = 100_000_000
BUFFER_URL = "https://api.buffer.com"
ORGS = """query { account { organizations { id limits { channels scheduledPosts } } } }"""
CHANNELS = """query ($input: ChannelsInput!) {
  channels(input: $input) { id service displayName isDisconnected isLocked isQueuePaused }
}"""
QUEUE = """query ($input: PostsInput!, $first: Int!) {
  posts(input: $input, first: $first) { edges { node { id dueAt } } }
}"""
FIELDS = "id status dueAt sentAt externalLink"
CREATE = """mutation ($input: CreatePostInput!) {
  createPost(input: $input) { __typename ... on PostActionSuccess { post { %s } } ... on MutationError { message } }
}""" % FIELDS
POST = "query ($input: PostInput!) { post(input: $input) { %s } }" % FIELDS
DELETE_POST = """mutation ($input: DeletePostInput!) {
  deletePost(input: $input) { __typename ... on DeletePostSuccess { id } }
}"""


class BufferError(RuntimeError):
    """Messages from this module are safe to display without revealing credentials."""


class RetryLater(BufferError):
    """The request can be retried without creating a duplicate."""

    def __init__(self, message, delay=60):
        super().__init__(message)
        self.delay = delay


class Unconfirmed(BufferError):
    """A create request may already have succeeded."""


class QueueFull(RetryLater):
    def __init__(self):
        super().__init__(QUEUE_FULL)


class PostMissing(BufferError):
    """Buffer confirmed that the ID no longer exists."""


def _retry_after(response):
    try:
        return max(30, int(response.headers.get("Retry-After", "60")))
    except ValueError:
        return 60


def _graph(key, query, variables=None, *, create=False):
    error = Unconfirmed if create else RetryLater
    try:
        res = httpx.post(BUFFER_URL, headers={"Authorization": f"Bearer {key}"},
                         json={"query": query, "variables": variables or {}}, timeout=20)
        if res.status_code == 429:
            raise RetryLater("Buffer asked us to slow down. The queue will resume automatically.", _retry_after(res))
        if res.status_code in (401, 403):
            raise BufferError("Buffer could not authorize the request. Check the API key in Connected apps.")
        if res.status_code == 404 and query == POST:
            raise PostMissing
        res.raise_for_status()
        body = res.json()
        if isinstance(body, dict) and body.get("errors"):
            codes = {item.get("extensions", {}).get("code") for item in body["errors"] if isinstance(item, dict)}
            if codes == {"RATE_LIMIT_EXCEEDED"}:
                raise RetryLater("Buffer asked us to slow down. The queue will resume automatically.", _retry_after(res))
            if codes and codes <= {"UNAUTHORIZED", "FORBIDDEN"}:
                raise BufferError("Buffer could not authorize the request. Check the API key in Connected apps.")
            if codes == {"NOT_FOUND"} and query == POST:
                raise PostMissing
        if not isinstance(body, dict) or body.get("errors") or not isinstance(body.get("data"), dict):
            raise ValueError("invalid response")
        return body["data"]
    except (httpx.HTTPError, ValueError):
        raise error("Buffer did not confirm the request. Check the Buffer queue if it persists.") from None


def free_orgs(key):
    orgs = (_graph(key, ORGS).get("account") or {}).get("organizations") or []
    return {org["id"] for org in orgs if org.get("id") and (org.get("limits") or {}).get("scheduledPosts") == QUEUE_LIMIT
            and 1 <= (org["limits"].get("channels") or 0) <= 3}


def channels(key):
    if not key:
        raise ValueError("Enter your Buffer API key.")
    orgs = free_orgs(key)
    if not orgs:
        raise BufferError("Buffer did not confirm a Free organization (10 queued posts per channel).")
    result = []
    for org in sorted(orgs):
        data = _graph(key, CHANNELS, {"input": {"organizationId": org}})
        for ch in data.get("channels") or []:
            if (ch.get("service") == "tiktok" and ch.get("id")
                and not any(ch.get(k) for k in ("isDisconnected", "isLocked", "isQueuePaused"))):
                result.append({"id": ch["id"], "name": ch.get("displayName") or "TikTok", "organization": org})
    return result


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def queue(account):
    data = _graph(account["buffer_key"], QUEUE, {"first": QUEUE_LIMIT, "input": {
        "organizationId": account["buffer_org"],
        "filter": {"channelIds": [account["buffer_channel"]], "status": ["scheduled", "sending"]},
    }})
    try:
        return {edge["node"]["id"]: timestamp(edge["node"].get("dueAt")) for edge in data["posts"]["edges"]}
    except (KeyError, TypeError):
        raise RetryLater("Buffer did not confirm the occupied slots. The clips will stay in PeakCut.") from None


def create_post(account, text, url, due):
    spec = {"channelId": account["buffer_channel"], "text": text[:2200], "schedulingType": "automatic",
            "assets": [{"video": {"url": url}}], "mode": "shareNow" if due is None else "customScheduled"}
    if due is not None:
        spec["dueAt"] = datetime.fromtimestamp(due, timezone.utc).isoformat(timespec="seconds")
    result = _graph(account["buffer_key"], CREATE, {"input": spec}, create=True).get("createPost") or {}
    kind = result.get("__typename")
    if kind in ("LimitReachedError", "PostLimitReachedError"):
        raise QueueFull()
    if kind in ("InvalidInputError", "PostInvalidInputError", "UnauthorizedError", "NotFoundError"):
        raise BufferError("Buffer rejected the post. Check the TikTok connection, caption and video.")
    post = result.get("post") or {}
    if kind != "PostActionSuccess" or not post.get("id"):
        raise Unconfirmed("Buffer did not confirm the post. Check the Buffer queue before sending it again.")
    return post


def remote_post(account, post_id):
    return _graph(account["buffer_key"], POST, {"input": {"id": post_id}}).get("post")


def delete_post(account, post_id):
    result = _graph(account["buffer_key"], DELETE_POST, {"input": {"id": post_id}}).get("deletePost")
    if result != {"__typename": "DeletePostSuccess", "id": post_id}:
        raise BufferError("Buffer did not confirm cancellation. Check the post and try again.")


class Cloudinary:
    def __init__(self, cloud, key, secret):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", cloud) or not key or not secret:
            raise ValueError("Enter the Cloudinary Cloud Name, API Key and API Secret.")
        self.cloud, self.key, self._secret = cloud, key, secret
        self.base = f"https://api.cloudinary.com/v1_1/{cloud}"

    def check(self, size=0):
        try:
            res = httpx.get(f"{self.base}/usage", auth=(self.key, self._secret), timeout=15)
            res.raise_for_status()
            body = res.json()
            limit, used = float(body["credits"]["limit"]), float(body["credits"]["usage"])
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            raise RetryLater("Cloudinary did not confirm its allowance. Check the connection in Connected apps.", 180) from None
        if str(body.get("plan", "")).strip().casefold() != "free" or limit != 25 or not 0 <= used < float("inf"):
            raise BufferError("Cloudinary did not confirm the Free plan and its 25 credits.")
        if limit - used < 1 + size * 3 / 1_000_000_000:
            raise RetryLater("The Cloudinary Free allowance is low. The clip stays in PeakCut.", 3600)

    def _signed(self, **parameters):
        signed = {**parameters, "timestamp": str(int(time.time()))}
        raw = "&".join(f"{k}={signed[k]}" for k in sorted(signed))
        return {**signed, "api_key": self.key, "signature": sha256((raw + self._secret).encode()).hexdigest()}

    def upload(self, path, asset_id):
        try:
            size = path.stat().st_size
        except OSError:
            raise BufferError("The rendered MP4 could not be opened.") from None
        if not 0 < size <= MAX_VIDEO_BYTES:
            raise BufferError("Cloudinary Free accepts MP4s up to 100 MB. Render a smaller clip and retry.")
        self.check(size)
        try:
            with path.open("rb") as file:
                res = httpx.post(f"{self.base}/video/upload",
                                 data=self._signed(public_id=asset_id, overwrite="false", backup="false"),
                                 files={"file": ("clip.mp4", file, "video/mp4")},
                                 timeout=httpx.Timeout(90, connect=15, write=120))
            res.raise_for_status()
            body = res.json()
            url = body.get("secure_url") or ""
            address = urlsplit(url)
            if (body.get("public_id") != asset_id or address.scheme != "https" or address.netloc != "res.cloudinary.com"
                or not address.path.startswith(f"/{self.cloud}/video/upload/")
                or not address.path.endswith(f"/{asset_id}.mp4")):
                raise ValueError("invalid public URL")
            head = httpx.head(url, timeout=15)
            head.raise_for_status()
            if "video/mp4" not in head.headers.get("content-type", "").lower():
                raise ValueError("not an MP4")
            return url
        except (OSError, httpx.HTTPError, ValueError, AttributeError, TypeError):
            raise RetryLater("Cloudinary did not confirm a public MP4. The clip stays in PeakCut.", 180) from None

    def remove(self, asset_id):
        if not re.fullmatch(r"peakcut-buffer/[0-9a-f]{16}-[0-9a-f]{16}", asset_id):
            raise BufferError("The media reference does not belong to the PeakCut Buffer queue.")
        try:
            res = httpx.post(f"{self.base}/video/destroy",
                             data=self._signed(public_id=asset_id, invalidate="true"), timeout=20)
            res.raise_for_status()
            if res.json().get("result") not in ("ok", "not found"):
                raise ValueError("missing confirmation")
        except (httpx.HTTPError, ValueError, AttributeError):
            raise RetryLater("Cloudinary could not remove the temporary copy yet.", 300) from None
