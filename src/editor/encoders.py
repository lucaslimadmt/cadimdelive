"""Seleção do encoder com teste real do dispositivo local."""

import re
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Literal

from src.utils.paths import ROOT
from src.utils.processes import run_bounded

VideoEncoder = Literal["h264_amf", "h264_qsv", "h264_nvenc", "libx264"]
ENCODER_LABELS = {"h264_amf": "AMD AMF (h264_amf)", "h264_qsv": "Intel Quick Sync (h264_qsv)",
                  "h264_nvenc": "NVIDIA NVENC", "libx264": "CPU (libx264)"}


def encoder_args(encoder: VideoEncoder, *, eco: bool) -> list[str]:
    if encoder == "h264_amf":
        return ["-c:v", encoder, "-quality", "quality", "-rc", "cqp", "-qp_i", "20", "-qp_p", "22"]
    if encoder == "h264_nvenc":
        return ["-c:v", encoder, "-preset", "p5", "-rc", "constqp", "-qp", "21"]
    if encoder == "h264_qsv":
        return ["-c:v", encoder, "-preset", "medium", "-global_quality", "21"]
    return ["-c:v", encoder, "-preset", "superfast" if eco else "veryfast", "-crf", "20"]


@lru_cache(maxsize=8)
def select_encoder(ffmpeg: Path, *, enabled: bool = True) -> VideoEncoder:
    if enabled:
        try:
            tools = run_bounded([str(ffmpeg), "-hide_banner", "-encoders"], cwd=ROOT, timeout=5, capture=True)
        except (OSError, subprocess.SubprocessError):
            return "libx264"
        for encoder in ("h264_amf", "h264_qsv", "h264_nvenc"):
            if not re.search(rb"(?m)^\s*V\S+\s+" + encoder.encode() + rb"\s", tools):
                continue
            try:
                run_bounded([
                    str(ffmpeg), "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "color=black:s=1080x1920:r=30", "-frames:v", "2",
                    *encoder_args(encoder, eco=False), "-pix_fmt", "nv12" if encoder == "h264_qsv" else "yuv420p",
                    "-f", "null", "-",
                ], cwd=ROOT, timeout=12, capture=True)
            except (OSError, subprocess.SubprocessError):
                continue
            return encoder
    return "libx264"
