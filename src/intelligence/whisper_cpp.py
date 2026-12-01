"""Integração opcional com whisper.cpp compilado para Vulkan."""

import json
import re
import subprocess
import wave
from functools import lru_cache
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from typing import Any

from src.utils.config import RuntimeConfig
from src.utils.paths import ROOT
from src.utils.processes import run_bounded
from src.utils.progress import ProgressCallback, fraction


def vulkan_files(runtime: RuntimeConfig) -> tuple[Path, Path] | None:
    configured = runtime.whisper_cpp_path
    explicit = (ROOT / Path(configured).expanduser()).resolve() if configured else None
    paths = [(explicit, False)] if explicit else [
        (Path(found).resolve(), legacy)
        for name, legacy in (("whisper-cli", False), ("main.exe", True))
        if (found := which(name))
    ]
    for executable, legacy in paths:
        if not executable.is_file():
            continue
        roots = (
            [(ROOT / Path(runtime.whisper_cpp_models).expanduser()).resolve()]
            if runtime.whisper_cpp_models else [executable.parent / "models", executable.parent.parent / "models"]
        )
        if not legacy and not runtime.whisper_cpp_models:
            roots.append(ROOT / "data/models/whisper.cpp")
        for directory in roots:
            model = directory / f"ggml-{runtime.whisper_model}.bin"
            if model.is_file() and model.stat().st_size:
                return executable, model
    return None


def vulkan_transcribe(executable: Path, model: Path, media: str, duration: float, threads: int, *,
                      on_progress: ProgressCallback | None = None) -> tuple[dict[str, Any], str]:
    backend: list[str] = []
    devices: dict[str, str] = {}
    diagnostics: list[str] = []

    def event(line: str) -> None:
        lower = line.casefold()
        if match := re.search(r"using vulkan(\d*) backend", lower):
            backend.append(match[1] or "0")
        if match := re.search(r"ggml_vulkan:\s*(\d+)\s*=\s*(.*)", lower):
            devices[match[1]] = match[2]
        if "error" in lower or "failed" in lower:
            diagnostics.append(line)
        if on_progress is not None and "progress" in lower and (match := re.search(r"(\d+)\s*%", line)):
            on_progress(fraction(int(match[1]), 100))

    with TemporaryDirectory(prefix="cadim-whisper-cpp-") as scratch:
        output = Path(scratch) / "result"
        run_bounded([
            str(executable), "-m", str(model), "-f", str(Path(media).resolve()),
            "-l", "auto", "-t", str(threads), "-bs", "1", "-bo", "1",
            "-ml", "150", "-sow", "-ojf", "-of", str(output), "-pp",
        ], cwd=executable.parent, timeout=max(15, min(1800, duration * 2)), on_line=event)
        if not backend:
            raise RuntimeError("whisper.cpp não confirmou um dispositivo Vulkan. " + " | ".join(diagnostics[-2:]))
        # Um token BPE pode conter só parte dos bytes de uma letra. Preserve os bytes
        # até a transcrição juntar os tokens da palavra.
        data = json.loads(output.with_suffix(".json").read_text(encoding="utf-8", errors="surrogateescape"))
        if not isinstance(data.get("transcription"), list):
            raise ValueError("O JSON do whisper.cpp não contém a transcrição.")
        label = "AMD Vulkan GPU" if re.search(r"amd|radeon", devices.get(backend[0], "")) else "Vulkan GPU"
        return data, label


@lru_cache(maxsize=8)
def probe_vulkan(executable: Path, model: Path) -> str | None:
    try:
        with TemporaryDirectory(prefix="cadim-vulkan-check-") as scratch:
            sample = Path(scratch) / "sample.wav"
            with wave.open(str(sample), "wb") as writer:
                writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                writer.writeframes(b"\0" * 32000)
            return vulkan_transcribe(executable, model, str(sample), 1, 2)[1]
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None
