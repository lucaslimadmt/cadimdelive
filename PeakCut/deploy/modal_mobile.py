"""Private instance of the full PeakCut server for the mobile deployment."""
import base64
import os
import re
import secrets
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import modal

ROOT = Path(__file__).resolve().parents[1]
HOST = "https://peakcut-mobile.cadimdelive.workers.dev"
DATA = "/peakcut-mobile-data"
CODE = "/opt/peakcut-mobile"
ACCESS = modal.Secret.from_name("peakcut-mobile-access", required_keys=["PEAKCUT_MOBILE_PASSWORD"])
AI = modal.Secret.from_name("peakcut-mobile-ai", required_keys=["PEAKCUT_AI_KEY"])
app = modal.App("peakcut-mobile", tags={"project": "peakcut-mobile"})
volume = modal.Volume.from_name("peakcut-mobile-data", create_if_missing=True)
image = (
    modal.Image.debian_slim(python_version="3.11")
    .run_commands("apt-get update && apt-get install -y --no-install-recommends "
                  "ffmpeg ca-certificates bzip2 fonts-noto-core fonts-noto-cjk fonts-noto-color-emoji "
                  "&& rm -rf /var/lib/apt/lists/*")
    .pip_install_from_requirements(ROOT / "requirements.txt")
    .env({
        "PEAKCUT_DATA": DATA, "PEAKCUT_PUBLIC_URL": HOST, "PEAKCUT_ACCOUNTS": "0",
        "PEAKCUT_JOB_WORKERS": "1", "PEAKCUT_MAX_JOBS_PER_USER": "1",
        "PEAKCUT_ASR_THREADS": "2", "PEAKCUT_UPDATE_CHECK": "0", "PEAKCUT_MODAL_METER": "0",
        "PEAKCUT_FETCH_MODEL": "0", "PEAKCUT_MAX_VIDEO_HOURS": "0", "PEAKCUT_TRUST_PROXY": "0",
    })
    .add_local_dir(ROOT / "studio", CODE + "/studio", ignore=["**/__pycache__/**"])
    .add_local_dir(ROOT / "web", CODE + "/web")
)


@app.function(image=modal.Image.debian_slim(python_version="3.11").pip_install("httpx==0.28.1"),
              secrets=[ACCESS], max_containers=1, timeout=86400, scaledown_window=5)
def keep_processing(url: str):
    """Keep a request coming while the existing engine has work, even if the phone disconnects."""
    import httpx

    auth = ("cadim", os.environ["PEAKCUT_MOBILE_PASSWORD"])
    idle_since = time.monotonic()
    with httpx.Client(auth=auth, timeout=20, follow_redirects=False) as client:
        while time.monotonic() - idle_since < 90:
            try:
                response = client.get(url.rstrip("/") + "/_mobile/work")
                response.raise_for_status()
                if response.json()["busy"]:
                    idle_since = time.monotonic()
            except (httpx.HTTPError, ValueError, KeyError):
                pass
            time.sleep(15)


def make_app(server_app, web_url):
    from fastapi.responses import JSONResponse
    from starlette.concurrency import run_in_threadpool
    from studio import fetch_model, jobs, live, modal_usage, posting

    password = os.environ["PEAKCUT_MOBILE_PASSWORD"]
    if len(password) < 12:
        raise RuntimeError("PEAKCUT_MOBILE_PASSWORD precisa ter ao menos 12 caracteres.")
    expected = b"Basic " + base64.b64encode(f"cadim:{password}".encode())
    public_host = urlsplit(HOST).netloc.encode()
    watchdog = None
    usage = {}

    def refresh_usage(fresh=True):
        if not fresh and time.time() - usage.get("checked_at", 0) < 60:
            return {"limit": 25, **usage}
        try:
            summary = modal.Workspace.from_context().billing.summary()
            used = float(summary.metered_cost)
            if not 0 <= used < float("inf"):
                raise ValueError
            usage.update(available=True, used=used, updated_at=time.time())
        except Exception:
            usage["available"] = False
        usage["checked_at"] = time.time()
        return {"limit": 25, **usage}

    modal_usage.status = lambda: refresh_usage(fresh=False)

    async def mobile(scope, receive, send):
        nonlocal watchdog
        if scope["type"] != "http":
            return await server_app(scope, receive, send)
        headers = dict(scope["headers"])
        if not secrets.compare_digest(headers.get(b"authorization", b""), expected):
            return await JSONResponse({"detail": "Entre para abrir o PeakCut."}, 401,
                                      headers={"WWW-Authenticate": 'Basic realm="PeakCut Mobile"',
                                               "Cache-Control": "no-store"})(scope, receive, send)
        path, method = scope["path"], scope["method"]
        if path == "/_mobile/work":
            def busy():
                return bool(live.active() or posting.busy_uploads() or any(
                    state["doing"] for state in fetch_model.state.values()
                ) or any(
                    job["status"] in ("queued", "running") or any(
                        c["status"] in ("queued", "rendering") for c in job.get("clips", [])
                    ) for job in jobs.all_jobs()
                ))
            return await JSONResponse({"busy": await run_in_threadpool(busy)},
                                      headers={"Cache-Control": "no-store"})(scope, receive, send)
        starts_work = method == "POST" and (
            path in {"/api/jobs", "/api/upload"} or path.startswith(("/api/live", "/api/speech/"))
            or re.fullmatch(r"/api/(?:upload/[^/]+/finish|jobs/[^/]+/(?:clip-anyway|clips/[^/]+/(?:render|copy)))", path)
        )
        if starts_work:
            budget = await run_in_threadpool(refresh_usage)
            if not budget["available"] or budget["used"] >= 24:
                return await JSONResponse(
                    {"detail": "Consumo do Modal indisponível ou sem margem no limite mensal."}, 503
                )(scope, receive, send)
            if watchdog is not None:
                try:
                    await watchdog.get.aio(timeout=0)
                except TimeoutError:
                    pass
                except Exception:
                    watchdog = None
                else:
                    watchdog = None
            if watchdog is None:
                watchdog = await keep_processing.spawn.aio(web_url)
        # PeakCut's local-owner mode validates Host even behind an HTTPS proxy.
        scope = {**scope, "scheme": "https", "headers": [(k, v) for k, v in scope["headers"] if k != b"host"]
                 + [(b"host", public_host)]}
        return await server_app(scope, receive, send)

    return mobile


@app.function(image=image, cpu=(2, 2), memory=(16384, 16384), max_containers=1,
              scaledown_window=90, volumes={DATA: volume}, secrets=[AI, ACCESS])
@modal.concurrent(max_inputs=8)
@modal.asgi_app(label="peakcut-full")
def peakcut():
    sys.path.insert(0, CODE)
    from studio.server import app as server_app

    return make_app(server_app, peakcut.get_web_url())
