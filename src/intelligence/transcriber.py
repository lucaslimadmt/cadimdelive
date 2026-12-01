"""Transcrição do intervalo bruto com timestamps relativos à mídia."""

import os
import subprocess
from inspect import Parameter, signature
from pathlib import Path
from typing import Annotated, Any, Self

from loguru import logger
from pydantic import BaseModel, Field, model_validator

from src.utils.paths import ROOT
from src.utils.config import RuntimeConfig
from src.utils.curation_window import WindowElapsed
from src.utils.progress import ProgressCallback, fraction
from src.intelligence.whisper_cpp import probe_vulkan, vulkan_files, vulkan_transcribe

Offset = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class SpeechSpan(BaseModel):
    start: Offset
    end: Offset
    text: str

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.end < self.start:
            raise ValueError("O fim da fala deve suceder o início.")
        return self


class SpeechSegment(SpeechSpan):
    words: list[SpeechSpan]


class Transcript(BaseModel):
    language: str
    segments: list[SpeechSegment]

    @property
    def words(self) -> list[SpeechSpan]:
        return sorted((word for segment in self.segments for word in segment.words),
                      key=lambda word: (word.start, word.end))


class TranscriptionError(RuntimeError):
    """Falha na leitura do áudio ou na inferência do Whisper."""


def whisper_threads(total: int | None, notebook: bool, *, limit: int | None = None) -> int:
    cores = max(1, total or 1)
    available = max(1, round(cores * 0.65)) if notebook else cores
    return min(available, limit) if limit is not None else available


def _supported_options(transcribe: Any, **options: Any) -> dict[str, Any]:
    parameters = signature(transcribe).parameters
    arbitrary = any(parameter.kind == Parameter.VAR_KEYWORD for parameter in parameters.values())
    named = {name for name, parameter in parameters.items()
             if parameter.kind in {Parameter.POSITIONAL_OR_KEYWORD, Parameter.KEYWORD_ONLY}}
    return {name: value for name, value in options.items() if value is not None and (arbitrary or name in named)}


def _decode_pyav(path: str, sample_rate: int) -> Any:
    import av
    import numpy as np

    resampler = av.AudioResampler(format="fltp", layout="mono", rate=sample_rate)
    frames = []
    with av.open(path, mode="r") as source:
        for frame in source.decode(audio=0):
            frame.pts = None
            frames.extend(sample.to_ndarray().ravel() for sample in resampler.resample(frame))
        frames.extend(sample.to_ndarray().ravel() for sample in resampler.resample(None))
    return np.concatenate(frames) if frames else np.empty(0, dtype=np.float32)


class Transcriber:
    def __init__(self, *, eco_mode: bool, prefer_cuda: bool = False, runtime: RuntimeConfig | None = None) -> None:
        self.eco_mode = eco_mode
        self._model: Any = None
        self._device = "cpu"
        self._try_cuda = prefer_cuda or not eco_mode
        self._decode_locally = False
        self.model_name = runtime.whisper_model if runtime else ("small" if eco_mode else "base")
        self._runtime_configured = runtime is not None
        total, notebook = os.cpu_count(), bool(runtime and runtime.notebook_eco_mode)
        self._auto_threads = whisper_threads(total, notebook)
        self.threads = whisper_threads(total, notebook, limit=runtime.whisper_cpu_threads if runtime else None)
        self._vulkan = vulkan_files(runtime) if runtime else None
        self._batch: Any = None

    def _load(self) -> None:
        import ctranslate2
        from faster_whisper import WhisperModel

        device = "cpu"
        if self._try_cuda and ctranslate2.get_cuda_device_count() > 0:
            if "float16" in ctranslate2.get_supported_compute_types("cuda"):
                device = "cuda"
        size = "medium" if device == "cuda" and not self._runtime_configured else self.model_name
        compute = "float16" if device == "cuda" else "int8"
        self._device = device
        threads = self.threads if device == "cpu" else self._auto_threads
        logger.info("Whisper | {} | {} | {} | {} threads", size, device, compute, threads)
        self._model = WhisperModel(
            size, device=device, compute_type=compute,
            cpu_threads=threads,
            download_root=str(ROOT / "data" / "models" / "whisper"),
        )
        self._batch = None
        if self._runtime_configured:
            from faster_whisper import BatchedInferencePipeline

            self._batch = BatchedInferencePipeline(model=self._model)

    def _infer(self, media: str, duration: float, on_progress: ProgressCallback | None = None) -> Transcript:
        if self._model is None:
            self._load()
        call = (self._batch or self._model).transcribe
        options = _supported_options(
            call, word_timestamps=True, vad_filter=True,
            beam_size=1, best_of=1, batch_size=16 if self._batch else None,
        )
        def decoded() -> Any:
            extractor = getattr(self._model, "feature_extractor", None)
            return _decode_pyav(str(media), getattr(extractor, "sampling_rate", 16000))

        try:
            if self._batch:
                self._batch.last_speech_timestamp = 0.0
            segments, info = call(decoded() if self._decode_locally or self._batch else str(media), **options)
        except TypeError as error:
            if self._decode_locally or "unexpected keyword argument 'metadata_errors'" not in str(error):
                raise
            logger.info("Whisper | usando decodificação compatível com PyAV 19.")
            self._decode_locally = True
            segments, info = call(decoded(), **options)
        result: list[SpeechSegment] = []
        for segment in segments:
            start, end = max(0, segment.start), min(duration, segment.end)
            if on_progress is not None:
                on_progress(fraction(end, duration))
            if end <= start:
                continue
            words = [
                SpeechSpan(start=max(0, word.start), end=min(duration, word.end), text=word.word.strip())
                for word in segment.words or ()
                if word.word and word.word.strip() and word.start is not None and word.end is not None
                and min(duration, word.end) > max(0, word.start)
            ]
            result.append(SpeechSegment(start=start, end=end, text=(segment.text or "").strip(), words=words))
        if on_progress is not None:
            on_progress(1.0)
        return Transcript(language=getattr(info, "language", None) or "und", segments=result)

    def transcribe(self, media: Path | str, duration: float, *,
                   on_progress: ProgressCallback | None = None) -> Transcript:
        if self._vulkan:
            try:
                raw, device = vulkan_transcribe(*self._vulkan, str(media), duration, self._auto_threads,
                                                on_progress=on_progress)
                result = _cpp_transcript(raw, duration)
                logger.info("Whisper | {} | {}", self.model_name, device)
                if on_progress is not None:
                    on_progress(1.0)
                return result
            except WindowElapsed:
                raise
            except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError):
                logger.opt(exception=True).warning("Whisper | Vulkan indisponível; usando faster-whisper.")
                self._vulkan = None
        try:
            return self._infer(str(media), duration, on_progress)
        except WindowElapsed:
            raise
        except Exception as error:
            logger.exception("Whisper | falha em {} ao ler {}", self._device, media)
            # Uma instalação com GPU pode ainda estar sem as DLLs CUDA/cuDNN.
            if self._try_cuda and (self._device == "cuda" or self._model is None):
                logger.warning("Whisper | CUDA indisponível ou falha na inicialização; tentando CPU.")
                self._try_cuda = False
                self._model = None
                try:
                    return self._infer(str(media), duration, on_progress)
                except Exception as cpu_error:
                    logger.exception("Whisper | falha também em CPU ao ler {}", media)
                    raise TranscriptionError("Whisper falhou em CPU. Consulte o traceback no log da execução.") from cpu_error
            raise TranscriptionError("Whisper falhou. Consulte o traceback no log da execução.") from error


def _cpp_text(text: str) -> str:
    return text.encode("utf-8", errors="surrogateescape").decode("utf-8", errors="replace")


def _cpp_transcript(raw: dict[str, Any], duration: float) -> Transcript:
    segments = []
    for entry in raw["transcription"]:
        times = entry["offsets"]
        start, end = max(0, times["from"] / 1000), min(duration, times["to"] / 1000)
        text = _cpp_text(entry["text"]).strip()
        if end <= start or not text:
            continue
        tokens: list[tuple[float, float, str]] = []
        for token in entry.get("tokens", []):
            value, offsets = token["text"], token.get("offsets")
            if not offsets or not value.strip() or value.startswith("[_"):
                continue
            left, right = max(start, offsets["from"] / 1000), min(end, offsets["to"] / 1000)
            if right <= left:
                continue
            if tokens and not value[0].isspace():
                word_start, word_end, word_text = tokens[-1]
                tokens[-1] = (word_start, max(word_end, right), word_text + value)
            else:
                tokens.append((left, right, value.strip()))
        words = [SpeechSpan(start=left, end=right, text=_cpp_text(word)) for left, right, word in tokens]
        segments.append(SpeechSegment(start=start, end=end, text=text, words=words or [
            SpeechSpan(start=start, end=end, text=text),
        ]))
    return Transcript(language=raw.get("result", {}).get("language") or "und", segments=segments)


def whisper_engine(runtime: RuntimeConfig) -> str:
    if (files := vulkan_files(runtime)) and (label := probe_vulkan(*files)):
        return label
    try:
        import ctranslate2

        if ctranslate2.get_cuda_device_count() > 0 and "float16" in ctranslate2.get_supported_compute_types("cuda"):
            return "NVIDIA CUDA"
    except (ImportError, OSError, RuntimeError, ValueError):
        pass
    threads = whisper_threads(os.cpu_count(), runtime.notebook_eco_mode, limit=runtime.whisper_cpu_threads)
    return f"CPU Turbo ({threads} threads)"
