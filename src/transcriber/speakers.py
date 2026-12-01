"""VAD local, comparação de locutores e métricas acústicas no relógio do VOD."""

import json
import re
import subprocess
import sys
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable
from functools import cached_property
from hashlib import file_digest, sha256
from importlib.util import find_spec
from itertools import accumulate
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from typing import Literal, Self
from unicodedata import normalize

import numpy as np
from filelock import FileLock
from loguru import logger
from pydantic import BaseModel, Field, ValidationError, model_validator

from src.intelligence.transcriber import Transcript
from src.transcriber.voiceprints import Embedding, load_voiceprint, normalize_embedding, save_voiceprint
from src.utils.atomic_files import atomic_write_text
from src.utils.paths import ROOT, TEMP_DIR
from src.utils.processes import run_bounded

RATE = 16_000
CHUNK_SECONDS = 240
MIN_VOICED_SECONDS = 1.25
MODEL = "speechbrain/spkrec-ecapa-voxceleb"
VOICE_VERSION = "ecapa-v1"
Voice = Literal["STREAMER", "PESSOA_PRESENTE", "JOGO_MIDIA", "INCERTO"]
VoiceContext = Literal["presencial", "midia", "incerto"]
VOICE_LABELS: tuple[Voice, ...] = ("STREAMER", "PESSOA_PRESENTE", "JOGO_MIDIA", "INCERTO")
Audio = list[tuple[Path, float, float]]
VoiceEncoder = Callable[[list[Embedding]], list[Embedding]]


def voice_context(label: str) -> VoiceContext:
    name = normalize("NFKD", label.casefold()).encode("ascii", "ignore").decode()
    if re.search(r"\b(?:irl|presencial|com convidad[oa]s?|entrevista presencial|em pessoa|na rua)\b", name):
        return "presencial"
    if re.search(r"\b(?:reacts?|reagindo|cutscenes?|npcs?|dublagem|dialogo do jogo|voz do personagem)\b", name):
        return "midia"
    return "incerto"


def classify_voice(similarity: float | None, context: VoiceContext, *, confirmed: bool,
                   mixed: bool = False) -> Voice:
    if similarity is None or mixed:
        return "INCERTO"
    if similarity >= (0.62 if confirmed else 0.72):
        return "STREAMER"
    if similarity <= 0.30 and confirmed:
        if context == "presencial":
            return "PESSOA_PRESENTE"
        if context == "midia":
            return "JOGO_MIDIA"
    return "INCERTO"


class Turn(BaseModel):
    start: float
    end: float
    speaker: Voice
    level: float | None = None
    pitch: float | None = None
    similarity: float | None = None
    mixed: bool = False


class VoiceSuggestion(BaseModel):
    media: Path
    start: float = Field(ge=0)
    duration: float = Field(ge=15, le=30)


class Speakers(BaseModel):
    turns: list[Turn] = Field(default_factory=list)
    reference: Literal["confirmed", "suggested", "none"] = "none"
    backend: Literal["ecapa", "acoustic"] = "acoustic"
    suggestion: VoiceSuggestion | None = None
    cache_key: str | None = None

    @model_validator(mode="after")
    def order_turns(self) -> Self:
        self.turns.sort(key=lambda turn: turn.start)
        return self

    @cached_property
    def bounds(self) -> tuple[list[float], list[float]]:
        return [turn.start for turn in self.turns], list(accumulate((turn.end for turn in self.turns), max))

    def _nearby(self, start: float, end: float) -> list[Turn]:
        starts, ends = self.bounds
        return self.turns[bisect_right(ends, start):bisect_left(starts, end)]

    def label(self, start: float, end: float, context: VoiceContext = "incerto") -> Voice:
        overlaps = Counter({label: 0.0 for label in VOICE_LABELS})
        for turn in self._nearby(start, end):
            label = self._label(turn, context)
            overlaps[label] += max(0, min(end, turn.end) - max(start, turn.start))
        label, covered = overlaps.most_common(1)[0]
        return label if covered > (end - start) * .5 and end > start else "INCERTO"

    def _label(self, turn: Turn, context: VoiceContext) -> Voice:
        if turn.similarity is not None:
            return classify_voice(turn.similarity, context, confirmed=self.reference == "confirmed", mixed=turn.mixed)
        return turn.speaker

    def strength(self, start: float, end: float, *, context: VoiceContext = "incerto",
                 include_present: bool = False, present_window: tuple[float, float] | None = None) -> float | None:
        available = []
        for label in ("STREAMER", "PESSOA_PRESENTE") if include_present and context == "presencial" else ("STREAMER",):
            population = (self._nearby(*(present_window or (start, end))) if label == "PESSOA_PRESENTE" else self.turns)
            baseline = [turn for turn in population if turn.level is not None and self._label(turn, context) == label]
            nearby = [turn for turn in baseline if turn.end > start and turn.start < end]
            if not nearby:
                continue
            level = median(turn.level for turn in baseline)
            loudness = max(turn.level for turn in nearby) - level
            pitches = [turn.pitch for turn in baseline if turn.pitch]
            typical = median(pitches) if pitches else None
            variation = max((abs(turn.pitch - typical) / typical for turn in nearby if turn.pitch), default=0) if typical else 0
            available.append(min(1.0, max(0.0, loudness) / 20 + .35 * variation))
        return max(available, default=None)

    def linked(self, transcript: Transcript, *, context: VoiceContext = "incerto",
               window: tuple[float, float] | None = None) -> list[list[float | str]]:
        rows = []
        for span in transcript.segments:
            if span.text.strip() and (window is None or window[0] <= span.start < window[1]):
                rows.append([span.start, span.end, f"[{self.label(span.start, span.end, context)}]", span.text])
        return rows


def _python() -> str:
    # Mantém o ambiente auxiliar existente disponível quando os pacotes estão instalados nele.
    external = ROOT / ".venv-diarization" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    if (find_spec("torch") and find_spec("speechbrain")) or not external.is_file():
        return sys.executable
    return str(external)


def _decode(path: Path, ffmpeg: Path, start: float, duration: float) -> Embedding:
    raw = subprocess.check_output([
        str(ffmpeg), "-nostdin", "-v", "error", "-protocol_whitelist", "file",
        "-ss", str(start), "-i", str(path.resolve()), "-t", str(duration),
        "-vn", "-ac", "1", "-ar", str(RATE), "-f", "f32le", "pipe:1",
    ], timeout=90)
    return np.frombuffer(raw, dtype=np.float32).copy()


def _vad(audio: Embedding) -> list[tuple[int, int]]:
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    options = VadOptions(min_speech_duration_ms=200, min_silence_duration_ms=550, speech_pad_ms=0)
    return [(item["start"], item["end"]) for item in get_speech_timestamps(audio, options)] if audio.size else []


def _encoder() -> VoiceEncoder:
    import torch
    from speechbrain.inference.speaker import EncoderClassifier
    from speechbrain.utils.fetching import FetchConfig, LocalStrategy

    device = "cuda" if torch.cuda.is_available() else "cpu"
    torch.set_num_threads(max(1, min(4, torch.get_num_threads())))
    cache = ROOT / "data" / "models" / "ecapa"
    cache.mkdir(parents=True, exist_ok=True)
    with FileLock(str(cache / "model.lock"), timeout=90):
        model = EncoderClassifier.from_hparams(
            source=MODEL, savedir=str(cache), run_opts={"device": device},
            local_strategy=LocalStrategy.COPY,
            fetch_config=FetchConfig(token=False, huggingface_cache_dir=str(cache / "hub")),
        )

    def encode(clips: list[Embedding]) -> list[Embedding]:
        length = max(map(len, clips))
        batch = np.zeros((len(clips), length), dtype=np.float32)
        for index, clip in enumerate(clips):
            batch[index, :len(clip)] = clip
        lengths = torch.tensor([len(clip) / length for clip in clips], device=device)
        with torch.inference_mode():
            result = model.encode_batch(torch.from_numpy(batch).to(device), wav_lens=lengths)
        return [normalize_embedding(row.ravel()) for row in result.detach().cpu().numpy()]

    return encode


def _acoustics(audio: Embedding) -> tuple[float | None, float | None]:
    if not audio.size:
        return None, None
    level = float(20 * np.log10(max(1e-6, np.sqrt(np.mean(audio ** 2)))))
    pitches = []
    for center in np.linspace(.15, .85, 5):
        first = max(0, min(len(audio) - 960, int(len(audio) * center) - 480))
        frame = audio[first:first + 960:4]
        if len(frame) != 240 or float(frame.std()) < .002:
            continue
        frame = (frame - frame.mean()) * np.hanning(len(frame))
        correlation = np.correlate(frame, frame, "full")[len(frame) - 1:]
        lag = int(correlation[10:58].argmax()) + 10
        if correlation[lag] > .45 * correlation[0]:
            pitches.append(RATE / 4 / lag)
    return level, float(median(pitches)) if pitches else None


def _voiced(audio: Embedding, speech: list[tuple[int, int]], start: int, end: int) -> Embedding:
    chunks = [audio[max(left, start):min(right, end)] for left, right in speech if left < end and right > start]
    return np.concatenate(chunks) if chunks else np.empty(0, dtype=np.float32)


def _sample_embedding(audio: Embedding, speech: list[tuple[int, int]], encode: VoiceEncoder) -> Embedding:
    # Exige fala suficiente e concordância entre janelas não sobrepostas.
    voiced = _voiced(audio, speech, 0, len(audio))
    if len(voiced) < 9 * RATE:
        raise ValueError("A amostra precisa conter pelo menos nove segundos de fala limpa.")
    parts = [part for part in np.array_split(voiced, max(3, round(len(voiced) / (4 * RATE)))) if len(part) >= RATE]
    embeddings = np.stack(encode(parts))
    reference = normalize_embedding(embeddings.mean(axis=0))
    if float(np.min(embeddings @ reference)) < .64 or float(np.min(embeddings @ embeddings.T)) < .45:
        raise ValueError("A amostra parece conter vozes diferentes ou fala pouco nítida.")
    return reference


def build_voiceprint(audio: Embedding, destination: Path, encode: VoiceEncoder) -> Path:
    if not 14.95 <= len(audio) / RATE <= 30.05:
        raise ValueError("Envie um trecho de 15 a 30 segundos.")
    return save_voiceprint(destination, _sample_embedding(audio, _vad(audio), encode))


def _suggestion(speech: list[tuple[int, int]]) -> tuple[int, int] | None:
    for left, right in speech:
        if right - left >= 15 * RATE:
            return left, min(right, left + 25 * RATE)
    # Conversa natural pode ter pausas curtas. Procura a primeira janela com fala suficiente.
    for index, (left, right) in enumerate(speech):
        voiced = right - left
        for next_left, next_right in speech[index + 1:]:
            if next_left - right > 2 * RATE or next_right - left > 30 * RATE:
                break
            voiced += next_right - next_left
            right = next_right
            if right - left >= 15 * RATE and voiced >= .65 * (right - left):
                return left, right
    return None


class VoiceJob(BaseModel):
    audio: Audio
    segments: list[tuple[float, float]]
    profile: Path


def _analyse(job: VoiceJob, ffmpeg: Path, progress: Callable[[float], None]) -> Speakers:
    reference = None
    reference_state: Literal["confirmed", "suggested", "none"] = "none"
    try:
        reference = load_voiceprint(job.profile)
        if reference is not None:
            reference_state = "confirmed"
    except (OSError, ValueError) as error:
        print(f"CADIM_VOICE_WARNING Perfil vocal não pôde ser lido ({type(error).__name__}).", flush=True)
    try:
        encode = _encoder()
    except Exception as error:
        print(f"CADIM_VOICE_WARNING SpeechBrain/Torch ou modelo ECAPA indisponível "
              f"({type(error).__name__}). Usando energia e pitch com identidade INCERTO.", flush=True)
        encode = None
    turns = []
    suggestion = None
    total = sum(length for _, _, length in job.audio)
    analysed = 0.0
    segments = sorted(job.segments)
    starts = [start for start, _ in segments]
    ends = list(accumulate((end for _, end in segments), max))
    for media, offset, duration in job.audio:
        for position in range(0, int(np.ceil(duration)), CHUNK_SECONDS):
            length = min(CHUNK_SECONDS, duration - position)
            origin, limit = offset + position, offset + position + length
            spans = segments[bisect_right(ends, origin):bisect_left(starts, limit)]
            seek_reference = reference_state == "none" and suggestion is None and origin < 600
            analysed += length
            if not spans and not seek_reference:
                progress(min(1.0, analysed / total))
                continue
            audio = _decode(media, ffmpeg, position, length)
            speech = _vad(audio)
            if seek_reference:
                proposal = _suggestion(speech)
                if proposal:
                    left, right = proposal
                    if encode:
                        try:
                            reference = _sample_embedding(audio[left:right], [(max(0, lo - left), min(right - left, hi - left))
                                                          for lo, hi in speech if lo < right and hi > left], encode)
                        except ValueError:
                            proposal = None
                        except Exception as error:
                            print(f"CADIM_VOICE_WARNING Falha ao verificar a sugestão ({type(error).__name__}); "
                                  "usando energia/pitch e INCERTO.", flush=True)
                            encode = None
                        else:
                            reference_state = "suggested"
                    if proposal:
                        suggestion = VoiceSuggestion(media=media, start=position + left / RATE, duration=(right - left) / RATE)
                        print("CADIM_VOICE_WARNING Referência vocal sugerida automaticamente, ainda sem confirmação.", flush=True)
            pending: list[tuple[float, float, Embedding]] = []
            for start, end in spans:
                lower, upper = max(start, origin), min(end, limit, origin + len(audio) / RATE)
                if lower < upper:
                    samples = _voiced(audio, speech, round((lower - origin) * RATE), round((upper - origin) * RATE))
                    pending.append((lower, upper, samples))
            for index in range(0, len(pending), 12):
                group = pending[index:index + 12]
                samples_to_compare = []
                for _, _, samples in group:
                    if len(samples) < MIN_VOICED_SECONDS * RATE:
                        samples_to_compare.append([])
                    elif len(samples) >= 4 * RATE:
                        samples_to_compare.append([samples[:3 * RATE], samples[-3 * RATE:]])
                    else:
                        samples_to_compare.append([samples])
                vectors = {}
                if encode and reference is not None:
                    positions = [(i, sample) for i, batch in enumerate(samples_to_compare) for sample in batch]
                    if positions:
                        try:
                            computed = encode([sample for _, sample in positions])
                        except Exception as error:
                            print(f"CADIM_VOICE_WARNING Falha na inferência ECAPA ({type(error).__name__}); "
                                  "usando energia/pitch e INCERTO.", flush=True)
                            encode = None
                        else:
                            for (i, _), embedding in zip(positions, computed, strict=True):
                                vectors.setdefault(i, []).append(embedding)
                for i, (lower, upper, samples) in enumerate(group):
                    level, pitch = _acoustics(samples)
                    parts = vectors.get(i, [])
                    compatible = [part for part in parts if reference is not None and part.shape == reference.shape]
                    similarity = (float(np.clip(median(float(part @ reference) for part in compatible), -1, 1))
                                  if compatible else None)
                    mixed = len(compatible) == 2 and float(compatible[0] @ compatible[1]) < .50
                    turns.append(Turn(start=lower, end=upper, level=level, pitch=pitch, similarity=similarity, mixed=mixed,
                                      speaker=classify_voice(similarity, "incerto", confirmed=reference_state == "confirmed",
                                                             mixed=mixed)))
            progress(min(1.0, analysed / total))
    if reference_state == "none" and suggestion is None:
        print("CADIM_VOICE_WARNING Ainda não há referência confirmada nem trecho inicial limpo para sugerir.", flush=True)
    return Speakers(turns=turns, reference=reference_state, backend="ecapa" if encode else "acoustic", suggestion=suggestion)


def identify_speakers(audio: Audio | Callable[[], Audio], ffmpeg: Path, directory: Path, *,
                      transcript: Transcript, profile: Path, timeout: float,
                      progress: Callable[[float], None] | None = None) -> Speakers:
    spans = [(item.start, item.end) for item in transcript.segments if item.text.strip() and item.end > item.start]
    if not spans:
        return Speakers()
    python = _python()
    try:
        with profile.open("rb") as stream:
            fingerprint = file_digest(stream, "sha256").hexdigest()
    except OSError:
        fingerprint = "sem-perfil"
    signature = sha256(json.dumps([
        VOICE_VERSION, fingerprint, spans, python, bool(find_spec("speechbrain")), bool(find_spec("torch")),
    ]).encode()).hexdigest()
    cache = directory / f"speakers-{signature[:24]}.json"
    backend_available = python != sys.executable or bool(find_spec("speechbrain") and find_spec("torch"))
    if cache.is_file():
        try:
            prior = Speakers.model_validate_json(cache.read_bytes())
            if prior.backend == "ecapa" or not backend_available:
                if prior.backend == "acoustic":
                    logger.warning("SpeechBrain/Torch indisponível. Reutilizando energia e pitch com identidade INCERTO.")
                if prior.reference == "suggested":
                    logger.info("Reutilizando referência vocal automática ainda sem confirmação.")
                return prior.model_copy(update={"cache_key": signature})
        except (OSError, ValidationError):
            pass

    def output(line: str) -> None:
        if line.startswith("CADIM_SPEAKERS ") and progress:
            progress(float(line.split()[1]))
        elif line.startswith("CADIM_VOICE_WARNING "):
            logger.warning("Locutores | {}", line.removeprefix("CADIM_VOICE_WARNING "))

    try:
        sources = audio() if callable(audio) else audio
        if not sources:
            logger.warning("Locutores | áudio indisponível; identidade INCERTO.")
            return Speakers()
        directory.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=directory) as scratch:
            job = Path(scratch) / "speakers_input.json"
            job.write_text(VoiceJob(audio=sources, segments=spans, profile=profile).model_dump_json(),
                           encoding="utf-8")
            run_bounded([python, "-m", "src.transcriber.speakers", "analyse", str(job), str(cache), str(ffmpeg)],
                        cwd=ROOT, timeout=timeout, on_line=output)
        return Speakers.model_validate_json(cache.read_bytes()).model_copy(update={"cache_key": signature})
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        logger.warning("Locutores | não foi possível analisar o áudio ({}); identidade INCERTO.", type(error).__name__)
        return Speakers()


def confirm_voiceprint(media: Path, ffmpeg: Path, profile: Path, *, start: float = 0.0,
                       duration: float | None = None) -> None:
    if start < 0 or duration is not None and not 15 <= duration <= 30:
        raise ValueError("Escolha de 15 a 30 segundos dentro do áudio.")
    with TemporaryDirectory(dir=TEMP_DIR) as scratch:
        status = Path(scratch) / "result.txt"
        try:
            run_bounded([_python(), "-m", "src.transcriber.speakers", "confirm", str(media), str(profile),
                         str(ffmpeg), str(start), str(duration or 31), str(status)], cwd=ROOT, timeout=180,
                        on_line=lambda _: None)
        except subprocess.SubprocessError as error:
            if status.is_file():
                raise ValueError(status.read_text(encoding="utf-8")) from error
            raise ValueError("O processamento da referência excedeu o prazo ou o modelo não está disponível.") from error


def preview_reference(media: Path, ffmpeg: Path, start: float, duration: float) -> bytes:
    if start < 0 or not 15 <= duration <= 30:
        raise ValueError("Escolha de 15 a 30 segundos dentro do áudio.")
    return subprocess.check_output([
        str(ffmpeg), "-nostdin", "-v", "error", "-protocol_whitelist", "file",
        "-ss", str(start), "-i", str(media.resolve()), "-t", str(duration), "-vn", "-ac", "1", "-ar", str(RATE),
        "-c:a", "pcm_s16le", "-f", "wav", "pipe:1",
    ], timeout=30)


if __name__ == "__main__":
    mode, *args = sys.argv[1:]
    if mode == "analyse":
        job_path, destination, ffmpeg = map(Path, args)
        job = VoiceJob.model_validate_json(job_path.read_bytes())
        result = _analyse(job, ffmpeg, lambda value: print(f"CADIM_SPEAKERS {value:.5f}", flush=True))
        atomic_write_text(destination, result.model_dump_json())
        if result.suggestion:
            atomic_write_text(destination.parent / "voice-suggestion.json", result.suggestion.model_dump_json())
    elif mode == "confirm":
        media, profile, ffmpeg, start, duration, status = args
        try:
            samples = _decode(Path(media), Path(ffmpeg), float(start), float(duration))
            build_voiceprint(samples, Path(profile), _encoder())
        except (ImportError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            detail = str(error) if isinstance(error, ValueError) else (
                f"SpeechBrain/Torch, o modelo público ou o áudio estão indisponíveis ({type(error).__name__})."
            )
            atomic_write_text(Path(status), detail)
            raise SystemExit(1) from None
