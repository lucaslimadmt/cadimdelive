"""Private Modal worker for validating the PeakCut engine before deploying the mobile panel."""
import json
import os
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import modal

ROOT = Path(__file__).resolve().parents[1]
STATE = "/peakcut-pilot"
APP_SOURCE = "/opt/peakcut"
MAX_PILOT_HOURS = 16
MAX_PILOT_SECONDS = MAX_PILOT_HOURS * 3600
WORKER_TIMEOUT_SECONDS = 6 * 3600
PILOT_USAGE_CUTOFF = Decimal("24")

app = modal.App("peakcut-mobile-pilot", tags={"project": "peakcut-mobile"})
volume = modal.Volume.from_name("peakcut-mobile-pilot", create_if_missing=True)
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
        "PEAKCUT_MAX_VIDEO_HOURS": str(MAX_PILOT_HOURS),
    })
)


def validate_input(url, metadata):
    from studio import media

    if len(url) > 500 or not media.site_allowed(url):
        raise ValueError("Use um link de VOD do YouTube, Twitch ou Kick.")
    if metadata["kind"] != "video" or metadata.get("is_live"):
        raise ValueError("O piloto aceita um VOD finalizado.")
    duration = metadata.get("duration")
    if not duration or not 0 < duration <= MAX_PILOT_SECONDS:
        raise ValueError(f"Use um VOD com duração confirmada de até {MAX_PILOT_HOURS} horas.")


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
            "clips": [{"id": c["id"], "title": c.get("title"), "file": c.get("file")}
                      for c in job["clips"] if c["status"] == "done"],
        }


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
