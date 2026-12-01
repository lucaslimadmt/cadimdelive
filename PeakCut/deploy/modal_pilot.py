"""Private Modal worker for validating the PeakCut engine before deploying the mobile panel."""
import json
import os
import base64
import binascii
import math
import re
import secrets
import shutil
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path

import modal

ROOT = Path(__file__).resolve().parents[1]
STATE = "/peakcut-pilot"
APP_SOURCE = "/opt/peakcut"
WORKER_TIMEOUT_SECONDS = 24 * 3600
PILOT_USAGE_CUTOFF = Decimal("24")

app = modal.App("peakcut-mobile-pilot", tags={"project": "peakcut-mobile"})
volume = modal.Volume.from_name("peakcut-mobile-pilot", create_if_missing=True)
queue = modal.Dict.from_name("peakcut-mobile-queue", create_if_missing=True)
image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("ffmpeg", "ca-certificates", "bzip2", "fonts-noto-core", "fonts-noto-cjk", "fonts-noto-color-emoji")
    .pip_install_from_requirements(ROOT / "requirements.txt")
    .add_local_dir(ROOT / "studio", f"{APP_SOURCE}/studio", ignore=["**/__pycache__/**"])
    .env({
        "PEAKCUT_DATA": STATE,
        "PEAKCUT_ACCOUNTS": "0",
        "PEAKCUT_JOB_WORKERS": "1",
        "PEAKCUT_ASR_THREADS": "2",
        "PEAKCUT_FETCH_MODEL": "0",
        "PEAKCUT_UPDATE_CHECK": "0",
        "PEAKCUT_MAX_VIDEO_HOURS": "0",
    })
)


def validate_input(url, metadata):
    from studio import media

    if len(url) > 500 or not media.site_allowed(url):
        raise ValueError("Use um link de VOD do YouTube, Twitch ou Kick.")
    if metadata["kind"] != "video" or metadata.get("is_live"):
        raise ValueError("O piloto aceita um VOD finalizado.")
    duration = metadata.get("duration")
    if not duration or duration <= 0:
        raise ValueError("Use um VOD com duração confirmada.")


@app.function(
    image=image, cpu=(2, 2), memory=(16384, 16384),
    timeout=WORKER_TIMEOUT_SECONDS, max_containers=1,
    volumes={STATE: volume}, secrets=[modal.Secret.from_name("peakcut-mobile-ai")],
)
def process_vod(url: str) -> dict:
    sys.path.insert(0, APP_SOURCE)
    from studio import ai, auth, ctx, db, fetch_model, jobs, media, render, safe

    if len(url) > 500 or not media.site_allowed(url):
        raise ValueError("Use um link de VOD do YouTube, Twitch ou Kick.")
    validate_input(url, media.info(url))
    db.init()
    owner = auth.local_user()
    with ctx.as_user(owner.id):
        if not ai.ready():
            raise RuntimeError("Configure o provedor, a chave e o modelo de IA no Secret do piloto.")
        fetch_model.ensure("pt")
        render.install_fonts()
        job = jobs.create(
            {"type": "url", "url": url, "name": url},
            {"lang": "pt", "cap_lang": "pt"},
            enqueue=False,
        )
        try:
            jobs._run_job(job)
        except Exception as error:
            jobs._set(job, status="error", stage="Stopped", error=safe.friendly(error))
        finally:
            volume.commit()
        return {
            "id": job["id"],
            "status": job["status"],
            "error": job.get("error"),
            "clips": [{"id": c["id"], "title": c.get("title"), "file": c.get("file")}
                      for c in job["clips"] if c["status"] == "done"],
        }


def make_panel():
    from fastapi import Body, FastAPI, HTTPException, Request
    from fastapi.responses import FileResponse, JSONResponse

    panel = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    password = os.environ["PEAKCUT_MOBILE_PASSWORD"]
    usage = {}

    @panel.middleware("http")
    async def require_login(request: Request, call_next):
        header = request.headers.get("authorization", "")
        try:
            credentials = base64.b64decode(header.removeprefix("Basic "), validate=True)
        except (ValueError, binascii.Error):
            credentials = b""
        if not header.startswith("Basic ") or not secrets.compare_digest(credentials, f"cadim:{password}".encode()):
            return JSONResponse({"detail": "Entre para abrir o piloto."}, status_code=401,
                                headers={"WWW-Authenticate": 'Basic realm="PeakCut Mobile"'})
        response = await call_next(request)
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def fetch_usage(fresh=False):
        if not fresh and usage and time.monotonic() - usage["checked"] < 60:
            return usage["data"]
        try:
            result = modal.Workspace.from_context().billing.summary()
            used = float(result.metered_cost)
            if not math.isfinite(used) or used < 0:
                raise ValueError
            data = {"used": used, "limit": 25, "available": True}
        except Exception:
            data = {**usage.get("data", {}), "limit": 25, "available": False}
        usage.update(checked=time.monotonic(), data=data)
        return data

    def latest():
        state = queue.get("latest") or {}
        if state.get("status") == "running":
            try:
                result = modal.FunctionCall.from_id(state["call"]).get(timeout=0)
            except TimeoutError:
                pass
            except Exception:
                state.update(status="error", error="A tarefa parou. Consulte os logs do piloto no Modal.")
                queue["latest"] = state
            else:
                state.update(result)
                queue["latest"] = state
        return {key: value for key, value in state.items() if key != "call"}

    @panel.get("/")
    def home():
        return FileResponse("/opt/peakcut-mobile.html", media_type="text/html")

    @panel.get("/status")
    def status():
        return {"usage": fetch_usage(), "job": latest()}

    @panel.post("/jobs", status_code=202)
    def submit(request: Request, body: dict = Body(...)):
        if request.headers.get("x-peakcut-mobile") != "1":
            raise HTTPException(403)
        from urllib.parse import urlsplit
        url = str(body.get("url", "")).strip()
        try:
            parsed = urlsplit(url)
            host = parsed.hostname or ""
        except ValueError:
            host = ""
        if len(url) > 500 or not host or parsed.scheme != "https" or parsed.username or parsed.password or not any(
            host == name or host.endswith("." + name) for name in ("twitch.tv", "youtube.com", "youtu.be", "kick.com")
        ):
            raise HTTPException(400, "Cole um link HTTPS válido de YouTube, Twitch ou Kick.")
        if latest().get("status") == "running":
            raise HTTPException(409, "Já tem um VOD em andamento.")
        budget = fetch_usage(fresh=True)
        if not budget["available"] or budget["used"] >= float(PILOT_USAGE_CUTOFF):
            raise HTTPException(503, "Consumo indisponível ou sem margem no limite do Modal.")
        call = process_vod.spawn(url)
        queue["latest"] = {"call": call.object_id, "status": "running"}
        return {"status": "running"}

    @panel.get("/clips/{job_id}/{name}")
    def clip(job_id: str, name: str):
        job = latest()
        if not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{10}", job_id) or job.get("id") != job_id:
            raise HTTPException(404)
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.mp4", name) or not any(c["file"] == name for c in job.get("clips", [])):
            raise HTTPException(404)
        volume.reload()
        path = next(Path(STATE).glob(f"users/*/jobs/{job_id}/clips/{name}"), None)
        if not path or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, media_type="video/mp4")

    return panel


panel_image = (modal.Image.debian_slim(python_version="3.11")
               .pip_install("fastapi==0.162.5")
               .add_local_file(ROOT / "deploy" / "mobile_pilot.html", "/opt/peakcut-mobile.html"))


@app.function(image=panel_image, max_containers=1, scaledown_window=15,
              volumes={STATE: volume.with_mount_options(read_only=True)},
              secrets=[modal.Secret.from_name("peakcut-mobile-access")])
@modal.asgi_app(label="peakcut-mobile")
def mobile_panel():
    return make_panel()


@app.local_entrypoint()
def main(url: str):
    executable = shutil.which("modal")
    if not executable:
        raise RuntimeError("O comando modal precisa estar disponível para conferir o consumo.")
    result = subprocess.run(
        [executable, "billing", "summary", "--json"],
        capture_output=True, encoding="utf-8", check=True, timeout=15,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    used = Decimal(str(json.loads(result.stdout)["metered_cost"]))
    if not used.is_finite() or not 0 <= used < PILOT_USAGE_CUTOFF:
        raise RuntimeError("Sem margem abaixo do limite de US$ 25. Confira Usage & Billing no Modal.")
    print(json.dumps(process_vod.remote(url), ensure_ascii=False, indent=2))
