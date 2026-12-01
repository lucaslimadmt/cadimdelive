"""Executa a curadoria da seleção do painel, com retomada por VOD."""

import subprocess
from collections.abc import Callable
from functools import partial as bind
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout, as_completed
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from typing import Annotated, Literal, TypeVar
from time import monotonic

from loguru import logger
from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from src.crawler.collection import CollectionPlan, CollectionQueue, QueueItem, _source, plan_for
from src.crawler.chapters import Window
from src.crawler.chat_replay import ReplayIndex, collect_replay
from src.crawler.curation_media import IncompleteMedia, MediaTools, download_media, probe_media
from src.crawler.engagement import community_signals
from src.crawler.models import Vod
from src.crawler.video_samples import VideoSamples
from src.crawler.surgical_downloader import vod_directory
from src.crawler.youtube_captions import native_transcript
from src.intelligence.acoustics import AudioMap, VocalPeak, prepare_audio, remap
from src.intelligence.community import combine_cuts, community_cuts, contextualize_hooks, needs_community_copy, needs_community_hook
from src.intelligence.curator import (
    CURRENT_EDITORIAL_VERSIONS, HOOK_DISPLAY_SECONDS, MODEL, CuratedClip, GeminiCurator, GeminiQuota,
    active_editorial_version, clean_event_title, current_rules, opening_terms, validate_hook, validate_opening_hook,
)
from src.intelligence.editorial import EDITORIAL_RECIPE_REVISION, EditorialMoment, PartialEditorial
from src.intelligence.multimodal import curate_multimodal
from src.intelligence.llm_router import LLMRouter
from src.transcriber.speakers import Speakers, identify_speakers
from src.transcriber.voiceprints import voiceprint_path
from src.intelligence.scene_review import review_scene
from src.editor.facecam import FacecamDetector, sample_positions
from src.editor.facecam_profile import lock_facecam, profile_identity, read_facecam
from src.intelligence.transcriber import SpeechSegment, Transcript, Transcriber
from src.utils.atomic_files import atomic_write_text, replace_file
from src.utils.canonical_state import CanonicalState
from src.utils.channel_identity import streamer_channel_groups, streamer_slug
from src.utils.cost_policy import QuotaWaiting
from src.utils.config import AppConfig, ChannelConfig, ChannelsConfig, EnvironmentConfig
from src.utils.curation_window import CurationWindow, WindowElapsed
from src.utils.job_engine import JobEngine, Lease
from src.utils.media_state import candidate_key, index_cuts
from src.utils.paths import ROOT, TEMP_DIR
from src.utils.performance import measure
from src.utils.processes import run_bounded
from src.utils.progress import ProgressCallback, current_run_id, fraction, paced_progress
from src.utils.state_manager import ProcessedVod, StateManager

STEPS = ("Áudio", "Whisper", "Gemini", "Cortes baixados")
STEP_LABELS = ("Baixando áudio", "Transcrevendo com Whisper", "Analisando blocos no Gemini", "Baixando cortes")
MULTIMODAL_STEPS = ("Áudio e chat", "Transcrição e locutores", "Busca em contexto", "Confirmação visual",
                    "Seleção final", "Cortes finais")
TRANSCRIPTION_CHUNK_SECONDS = 900
ASR_CHECKPOINT_VERSION = 1
Model = TypeVar("Model", bound=BaseModel)
CurationStatus = Literal["running", "done", "pending", "skipped", "sem_bons_momentos", "analise_incompleta", "WAITING_QUOTA"]


class CurationProgress(BaseModel):
    completed: Annotated[int, Field(ge=0, le=4)] = 0
    step: Annotated[int | None, Field(ge=1, le=6)] = None
    eta_seconds: float | None = None
    status: CurationStatus = "running"
    retry_after: AwareDatetime | None = None
    message: str = ""
    run_id: str | None = None
    fraction: Annotated[float, Field(ge=0, le=1)] = 0.0
    detail: str = ""
    updated_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))


class TranscriptArtifact(Transcript):
    snapshot: str
    duration_seconds: float
    windows: list[Window] | None = None
    whisper_model: str = "base"
    origin: Literal["youtube", "whisper"] = "whisper"
    peaks: list[VocalPeak] = Field(default_factory=list)


class TranscriptChunk(Transcript):
    peaks: list[VocalPeak] = Field(default_factory=list)


class CuratedVod(BaseModel):
    vod: Vod
    recipe: str
    snapshot: str
    model: str = MODEL
    hook_display_seconds: Literal[4] = HOOK_DISPLAY_SECONDS
    clips: list[CuratedClip]
    downloaded: dict[str, str] = Field(default_factory=dict)
    complete: bool = True
    editorial_version: str | None = None


class CandidateDecision(BaseModel):
    moment: EditorialMoment
    stage: str
    reason: str


@dataclass
class WarmAudio:
    scratch: TemporaryDirectory
    path: Path
    mapping: AudioMap
    peaks: list[VocalPeak]


def _chunks(window: CurationWindow | None) -> int:
    return 120 if window else TRANSCRIPTION_CHUNK_SECONDS


def _extract_wav(audio: Path, chunk: Path, start: float, length: float, tools: MediaTools,
                 window: CurationWindow | None, *, cancel: Event | None = None) -> None:
    run_bounded([
        str(tools.ffmpeg), "-nostdin", "-v", "error", "-y", "-ss", str(start), "-i", str(audio),
        "-t", str(length), "-vn", "-ac", "1", "-ar", "16000", "-threads", "1", str(chunk),
    ], cwd=ROOT, timeout=window.budget(300, editorial=True) if window else 300, cancel=cancel)


def _load(path: Path, model: type[Model]) -> Model | None:
    try:
        return model.model_validate_json(path.read_bytes())
    except (FileNotFoundError, ValidationError):
        return None


def _save(path: Path, value: BaseModel) -> None:
    atomic_write_text(path, value.model_dump_json(indent=2) + "\n")


def _save_cuts(path: Path, value: CuratedVod, database: CanonicalState | None = None) -> None:
    _save(path, value)
    index_cuts(database or CanonicalState(), path, value)


def _resume_editorial(previous: list[CuratedClip], confirmed: list[CuratedClip]) -> list[CuratedClip]:
    # Um lote incompleto ainda não tem evidência para substituir um corte já entregue.
    kept = [clip for clip in previous if clip.community_clip is None]
    for clip in confirmed:
        if not any(clip.start_time < old.end_time and old.start_time < clip.end_time for old in kept):
            kept.append(clip)
    return kept


def _download_curated_cuts(plan: CollectionPlan, directory: Path, artifact: CuratedVod, tools: MediaTools, *,
                           eco: bool, version: str, window: CurationWindow | None,
                           report: Callable[[float, str], None], clips: list[CuratedClip] | None = None,
                           database: CanonicalState | None = None) -> None:
    clips = artifact.clips if clips is None else clips
    if not clips:
        return
    lock = Lock()
    fractions = [0.0] * len(clips)

    def progress(index: int, value: float) -> None:
        with lock:
            fractions[index] = max(fractions[index], value)
            report(sum(fractions) / len(fractions), f"Cortes concluídos: {fractions.count(1.0)}/{len(fractions)}")

    def transfer(index: int, clip: CuratedClip) -> Path:
        logger.info("{} | {} | baixando corte {}/{} ({}–{})", artifact.vod.channel, artifact.vod.id,
                    index + 1, len(fractions), clip.start_hms, clip.end_hms)
        args = (plan, directory / "clips_raw", clip.raw_media_stem(version), tools)
        options = dict(audio=False, eco_mode=eco, section=clip.raw_window, window=window,
                       on_progress=paced_progress(lambda value: progress(index, min(.99, value))))
        try:
            media, _ = download_media(*args, **options)
        except IncompleteMedia:
            logger.warning("{} | {} | faixa incompleta; tentando o mesmo intervalo em até 360p",
                           artifact.vod.id, clip.media_stem)
            media, _ = download_media(*args, **options, height_limit=360, max_seconds=90)
        return media

    failure = None
    with ThreadPoolExecutor(max_workers=1 if eco else 2) as pool:
        jobs = {pool.submit(transfer, i, clip): (i, clip) for i, clip in enumerate(clips)}
        for job in as_completed(jobs):
            index, clip = jobs[job]
            try:
                media = job.result()
            except (OSError, ValueError, subprocess.SubprocessError, WindowElapsed) as error:
                failure = failure or error
                logger.warning("{} | corte {} ficou pendente ({})", artifact.vod.id, clip.media_stem,
                               type(error).__name__)
                continue
            artifact.downloaded[clip.media_stem] = media.name
            _save_cuts(directory / "curated_clips.json", artifact, database)
            progress(index, 1.0)
    if failure:
        raise failure


def _snapshot(item: QueueItem) -> str:
    media = item.item
    duration = media.duration_seconds if media.kind == "live" else "final"
    windows = item.windows()
    scope = f"|{windows!r}" if item.curation_mode == "filtered" and windows != [(0, media.duration_seconds)] else ""
    return sha256(f"{media.archive_url or media.page_url}|{duration}{scope}".encode()).hexdigest()[:20]


def _directory(item: QueueItem) -> Path:
    media = item.item
    identity = media.archive_id if media.kind == "live" else media.id
    return TEMP_DIR / media.streamer_slug / (identity or media.id)


def _progress_path(item: QueueItem, directory: Path) -> Path:
    return directory / f"curation-{_snapshot(item)}.json"


def curation_job_key(item: QueueItem) -> str:
    media = item.item
    return f"curation/{media.platform}/{media.archive_id or media.id}/{_snapshot(item)}"


def recover_saved_requests(engine: JobEngine, *, temp: Path | None = None) -> int:
    """Reanexa apenas pedidos legados cuja seleção corresponde ao trabalho interrompido."""
    database = engine.database
    with database.connect() as connection:
        pending = dict(connection.execute(
            """SELECT key, payload FROM job WHERE kind='curation'
               AND status IN ('running', 'pending', 'analise_incompleta', 'WAITING_QUOTA')
               AND NOT EXISTS (SELECT 1 FROM job_execution WHERE job_key=job.key)""",
        ))
    if not pending:
        return 0
    queues = database.path.parent / "filas"
    cache = temp if temp is not None else TEMP_DIR
    requests: dict[str, QueueItem] = {}
    paths = [(path, queues) for path in queues.glob("*.json")]
    paths.extend((path, cache) for path in cache.glob("*/*/plan.json"))
    timestamps = []
    for path, root in paths:
        try:
            if path.resolve().is_relative_to(root.resolve()):
                timestamps.append((path.stat().st_mtime_ns, path))
        except OSError:
            continue
    for _, path in sorted(timestamps, reverse=True):
        try:
            data = path.read_bytes()
            items = ([CollectionPlan.model_validate_json(data).snapshot] if path.name == "plan.json"
                     else CollectionQueue.model_validate_json(data).items)
        except (OSError, ValidationError):
            continue
        for item in items:
            key = curation_job_key(item)
            if key in pending:
                requests.setdefault(key, item)
    with database.connect(write=True) as connection:
        for key, item in requests.items():
            progress = CurationProgress.model_validate_json(pending[key])
            engine.enqueue_in(connection, key, "curation", progress.status, progress, item,
                              quota_until=progress.retry_after if progress.status == "WAITING_QUOTA" else None)
    return len(requests)


def read_progress(item: QueueItem) -> CurationProgress | None:
    database = CanonicalState()
    if database.path.is_file():
        with database.connect() as connection:
            row = connection.execute("SELECT payload FROM job WHERE key = ?", (curation_job_key(item),)).fetchone()
            if row is not None:
                return CurationProgress.model_validate_json(row[0])
    return _load(_progress_path(item, _directory(item)), CurationProgress)


def read_curated(item: QueueItem) -> CuratedVod | None:
    artifact = _load(_directory(item) / "curated_clips.json", CuratedVod)
    return artifact if artifact and artifact.snapshot == _snapshot(item) and artifact.editorial_version in CURRENT_EDITORIAL_VERSIONS else None


def queued_manifests(queue: CollectionQueue) -> set[Path]:
    return {_directory(snapshot) / "curated_clips.json" for snapshot in queue.items if read_curated(snapshot)}


def _learn_facecam(sampler: VideoSamples, directory: Path, vod: Vod, channel: ChannelConfig, *, eco: bool) -> None:
    if channel.presentation and (channel.presentation.facecam or channel.presentation.framing == "central"):
        return
    identity = profile_identity(channel, vod.streamer_slug)
    if read_facecam(identity):
        return
    detector = FacecamDetector(offline=True)
    try:
        with TemporaryDirectory(prefix=".curation-facecam-", dir=directory) as scratch:
            frames = sampler.capture(sample_positions(vod.duration_seconds), Path(scratch))
            if len(frames) >= 7 and (box := detector.detect_frames(frames, eco_mode=eco)):
                lock_facecam(identity, box, frames[len(frames) // 2])
    except Exception as error:
        logger.info("{} | amostra de facecam indisponível ({})", vod.id, type(error).__name__)
    finally:
        detector.close()


def local_cut(item: QueueItem, filename: str) -> Path | None:
    if not filename or Path(filename).name != filename:
        return None
    directory = _directory(item) / "clips_raw"
    path = directory / filename
    if path.is_file() and path.resolve().is_relative_to(directory.resolve()):
        return path
    if (artifact := read_curated(item)) is not None:
        from src.editor.revision_sources import retained_input

        for clip in artifact.clips:
            if artifact.downloaded.get(clip.media_stem) == filename:
                return retained_input(artifact, clip, filename)
    return None


def has_local_cut(item: QueueItem, filename: str) -> bool:
    return local_cut(item, filename) is not None


def save_hook(item: QueueItem, stem: str, value: str) -> None:
    phrase = validate_hook(clean_event_title(value), min_words=2)
    directory = _directory(item)
    artifact = read_curated(item)
    if not artifact:
        raise ValueError("A curadoria mudou. Atualize a tela e tente novamente.")
    with StateManager().lock_vod(artifact.vod) as acquired:
        if not acquired:
            raise ValueError("Aguarde a conclusão da execução para editar o gancho.")
        artifact = read_curated(item)
        if not artifact:
            raise ValueError("A curadoria mudou. Atualize a tela e tente novamente.")
        for clip in artifact.clips:
            if clip.media_stem == stem:
                transcript = _load(directory / "transcript.json", TranscriptArtifact)
                opening = opening_terms(transcript, clip.start_time, clip.end_time) if transcript else []
                hook = validate_opening_hook(phrase, opening, min_words=2)
                clip.hook_phrase = hook.upper() if clip.vision else hook
                clip.hook_is_manual = True
                _save_cuts(directory / "curated_clips.json", artifact)
                return
    raise ValueError("O corte indicado não está mais disponível.")


def _transcribe(audio: Path, duration: float, directory: Path, tools: MediaTools,
                transcriber: Transcriber, on_progress: ProgressCallback | None = None, *,
                offset: float = 0, peaks: list[VocalPeak] | None = None, warm: WarmAudio | None = None,
                window: CurationWindow | None = None, checkpoint_root: Path | None = None) -> Transcript:
    language = "und"
    result: list[SpeechSegment] = []
    identity = None
    if checkpoint_root is not None:
        stat = audio.stat()
        identity = (ASR_CHECKPOINT_VERSION, audio.resolve(), stat.st_size, stat.st_mtime_ns,
                    offset, transcriber.model_name, peaks is not None)
    with TemporaryDirectory(prefix=".whisper-", dir=directory) as scratch:
        chunk = Path(scratch) / "speech.wav"
        size = _chunks(window)
        for start in range(0, int(duration + 0.999), size):
            length = min(size, duration - start)
            if length <= 0:
                break
            logger.info("{} | Whisper | {:.0f}–{:.0f}s de {:.0f}s", directory.name, start, start + length, duration)
            def report(value: float) -> None:
                if window and value < 1.0:
                    window.budget(1, editorial=True)
                if on_progress is not None:
                    on_progress(fraction(start + value * length, duration))

            report(0)
            checkpoint = None
            if identity is not None:
                digest = sha256(repr((*identity, start, length)).encode()).hexdigest()
                checkpoint = checkpoint_root / f"asr-{digest}.json"
            if checkpoint is not None and (saved := _load(checkpoint, TranscriptChunk)) is not None:
                logger.info("{} | Whisper | bloco {:.0f}–{:.0f}s recuperado", directory.name, start, start + length)
                if language == "und" and saved.segments:
                    language = saved.language
                result.extend(saved.segments)
                if peaks is not None:
                    peaks.extend(saved.peaks)
                report(1.0)
                continue
            mapping = None
            source = chunk
            measured: list[VocalPeak] = []
            if start == 0 and warm and peaks is not None:
                source, mapping = warm.path, warm.mapping
                measured = warm.peaks
            else:
                with measure("áudio → WAV", directory.name):
                    _extract_wav(audio, chunk, start, length, tools, window)
                if peaks is not None:
                    source = Path(scratch) / "compact.wav"
                    with measure("compactação e energia", directory.name):
                        mapping, measured = prepare_audio(chunk, source, tools, offset + start, window=window)
            if mapping is not None and not mapping.duration:
                transcript = Transcript(language="und", segments=[])
            else:
                with measure("Whisper", directory.name):
                    transcript = transcriber.transcribe(str(source), mapping.duration if mapping is not None else length,
                                                        on_progress=report if on_progress or window else None)
            if mapping is not None and mapping.duration:
                transcript = remap(transcript, mapping)
            if language == "und" and transcript.segments:
                language = transcript.language
            position = 0 if mapping is not None else offset + start
            completed = []
            for segment in transcript.segments:
                words = [word.model_copy(update={"start": word.start + position, "end": word.end + position})
                         for word in segment.words]
                completed.append(segment.model_copy(update={
                    "start": segment.start + position, "end": segment.end + position, "words": words,
                }))
            if checkpoint is not None:
                _save(checkpoint, TranscriptChunk(language=transcript.language, segments=completed, peaks=measured))
            result.extend(completed)
            if peaks is not None:
                peaks.extend(measured)
            report(1.0)
    return Transcript(language=language, segments=result)


def _audio(plan: CollectionPlan, directory: Path, signature: str, tools: MediaTools, *,
           eco: bool, on_progress: ProgressCallback, section: Window | None = None,
           window: CurationWindow | None = None, cancel: Event | None = None) -> tuple[Path, float]:
    fixed = directory / "audio.m4a"
    receipt = directory / "audio.snapshot"
    try:
        saved = receipt.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        saved = None
    # As versões anteriores já podiam ter concluído o download com um nome por janela.
    previous = directory / f"audio-{signature}.m4a"
    candidates = (fixed, previous) if saved in {None, signature} else (previous,)
    expected = section[1] - section[0] if section else plan.end_seconds
    for path in candidates:
        try:
            if not path.is_file() or not path.stat().st_size:
                continue
            duration = probe_media(path, tools, audio=True)
        except (OSError, ValueError, subprocess.SubprocessError):
            logger.opt(exception=True).debug("Áudio local inválido ou indisponível: {}", path.name)
            continue
        if expected - 8 <= duration <= expected + 2:
            if path != fixed:
                replace_file(path, fixed)
            atomic_write_text(receipt, signature + "\n")
            logger.info("{} | reutilizando audio.m4a ({:.1f}s)", directory.name, duration)
            on_progress(1.0)
            return fixed, duration
    path, duration = download_media(plan, directory, "audio", tools, audio=True, eco_mode=eco,
                                    reuse_existing=False, on_progress=on_progress, section=section,
                                    window=window, editorial=True, cancel=cancel)
    if path != fixed and path.is_file():
        raise ValueError("A extração não produziu audio.m4a.")
    atomic_write_text(receipt, signature + "\n")
    return path, duration


def _window_audio(plan: CollectionPlan, directory: Path, signature: str, tools: MediaTools, *,
                  windows: list[Window], eco: bool, on_progress: ProgressCallback,
                  window: CurationWindow | None = None, cancel: Event | None = None) -> list[tuple[Path, float, float]]:
    total = sum(end - start for start, end in windows)
    captured = 0.0
    items = []
    for index, (start, end) in enumerate(windows):
        requested = end - start
        folder = directory / "audio_sections" / signature / str(index)
        audio, actual = _audio(plan, folder, signature, tools, eco=eco, section=(start, end),
                               window=window, cancel=cancel,
                               on_progress=lambda value: on_progress(fraction(captured + value * requested, total)))
        items.append((audio, start, min(actual, requested)))
        captured += requested
    return items


def _window_transcript(audio_files: list[tuple[Path, float, float]], tools: MediaTools,
                       transcriber: Transcriber, on_progress: ProgressCallback, *,
                       peaks: list[VocalPeak] | None = None, warm: WarmAudio | None = None,
                       window: CurationWindow | None = None, checkpoint_root: Path | None = None) -> Transcript:
    total = sum(duration for _, _, duration in audio_files)
    processed = 0.0
    combined = Transcript(language="und", segments=[])
    for index, (path, start, duration) in enumerate(audio_files):
        partial = _transcribe(path, duration, path.parent, tools, transcriber,
                              lambda value: on_progress(fraction(processed + value * duration, total)), offset=start,
                              peaks=peaks, warm=warm if index == 0 else None, window=window, checkpoint_root=checkpoint_root)
        if combined.language == "und" and partial.segments:
            combined.language = partial.language
        combined.segments.extend(partial.segments)
        processed += duration
    return combined


@dataclass
class Prepared:
    transcript: TranscriptArtifact | None
    audio: list[tuple[Path, float, float]]
    warm: WarmAudio | None = None
    reused_transcript: bool = False


def _prepare(plan: CollectionPlan, directory: Path, signature: str, tools: MediaTools, config: AppConfig,
             windows: list[Window], on_progress: ProgressCallback, *, prefetch: bool = False,
             window: CurationWindow | None = None, cancel: Event | None = None) -> Prepared:
    cached = _load(directory / "transcript.json", TranscriptArtifact)
    model = config.runtime.whisper_model
    if cached and cached.snapshot == signature and (cached.origin == "youtube" or cached.whisper_model == model):
        logger.info("{} | transcrição reaproveitada", plan.snapshot.item.id)
        return Prepared(cached, [], reused_transcript=True)
    if window:
        window.budget(1, editorial=True)
    source = plan.snapshot.item
    partial = windows != [(0, plan.end_seconds)]
    if source.platform == "youtube":
        native = native_transcript(str(source.archive_url or source.page_url), directory, windows,
                                   timeout=window.budget(45, editorial=True) if window else 45, cancel=cancel)
        if native:
            logger.info("{} | usando legendas nativas em português", source.id)
            return Prepared(TranscriptArtifact(snapshot=signature, duration_seconds=plan.end_seconds,
                                                language=native.language, segments=native.segments, origin="youtube",
                                                windows=windows if partial else None, whisper_model=model), [])
    eco = config.runtime.notebook_eco_mode
    if partial:
        files = _window_audio(plan, directory, signature, tools, windows=windows, eco=eco,
                              on_progress=on_progress, window=window, cancel=cancel)
    else:
        path, length = _audio(plan, directory, signature, tools, eco=eco, on_progress=on_progress,
                              window=window, cancel=cancel)
        files = [(path, 0, min(length, plan.end_seconds))]
    result = Prepared(None, files)
    if prefetch and (cancel is None or not cancel.is_set()):
        path, start, duration = files[0]
        scratch = TemporaryDirectory(prefix=".whisper-prefetch-", dir=directory)
        wav, compact = Path(scratch.name) / "original.wav", Path(scratch.name) / "compact.wav"
        try:
            _extract_wav(path, wav, 0, min(_chunks(window), duration), tools, window, cancel=cancel)
            mapping, peaks = prepare_audio(wav, compact, tools, start, window=window, cancel=cancel)
        except Exception:
            scratch.cleanup()
            raise
        result.warm = WarmAudio(scratch, compact, mapping, peaks)
    return result


def curate_queue(queue: CollectionQueue, config: AppConfig, channels: ChannelsConfig, environment: EnvironmentConfig,
                 *, window: CurationWindow | None = None, recovery: bool = False) -> int:
    stop = Event()
    with (ThreadPoolExecutor(max_workers=1, thread_name_prefix="cadim-audio") as worker,
          ThreadPoolExecutor(max_workers=1, thread_name_prefix="cadim-chat") as chat_worker):
        try:
            return _curate_queue(queue, config, channels, environment, window, worker, chat_worker, stop, recovery=recovery)
        finally:
            stop.set()


def _curate_queue(queue: CollectionQueue, config: AppConfig, channels: ChannelsConfig, environment: EnvironmentConfig,
                  window: CurationWindow | None, worker: ThreadPoolExecutor, chat_worker: ThreadPoolExecutor,
                  stop: Event, *, recovery: bool) -> int:
    tools = MediaTools.resolve(config.runtime.ffmpeg_location)
    if not environment.multimodal and not (environment.gemini_api_key or environment.gemini_api_keys):
        raise ValueError("Configure a chave Gemini em Configurações para iniciar a curadoria textual.")
    version = active_editorial_version(environment)
    multimodal = environment.multimodal
    eco = config.runtime.notebook_eco_mode
    state = StateManager()
    engine = JobEngine(state.database)
    transcriber = Transcriber(eco_mode=eco, prefer_cuda=True, runtime=config.runtime)
    curator = GeminiCurator(environment, window)
    router = LLMRouter(environment) if multimodal else None
    voice_identities: dict[tuple[str, str], str] = {}
    if multimodal:
        for identity, sources in streamer_channel_groups(channels.channels).items():
            for source in sources.values():
                voice_identities.setdefault((source.platform, str(source.url)), identity)
    active = {}
    for channel in channels.active_channels:
        try:
            active.setdefault(streamer_slug(channel), channel)
        except ValueError:
            continue
    failures = 0
    run_id = current_run_id()
    with state.database.connect(write=True) as connection:
        for snapshot in queue.items:
            engine.enqueue_in(connection, curation_job_key(snapshot), "curation", "pending",
                              CurationProgress(status="pending", message="Na fila de curadoria.", run_id=run_id), snapshot)
    prefetched = None
    stage_averages: list[float | None] = [None] * 6

    def prefetch(item: QueueItem) -> Prepared | None:
        plan = plan_for(item)
        source = _source(plan, channels)
        windows = item.windows()
        if not windows or (not item.force and item.item.history_ids &
                           state.processed_inventory(editorial_version=version)):
            return None
        with state.lock_vod(source) as acquired:
            if not acquired:
                return None
            with measure("preparação antecipada", source.id):
                return _prepare(plan, vod_directory(source), _snapshot(item), tools, config, windows,
                                lambda _: None, prefetch=True, window=window, cancel=stop)

    for item_index, snapshot in enumerate(queue.items):
        previous_future, prefetched = prefetched, None
        completed = 0
        step = 1 if multimodal else None
        stage_start = monotonic()
        stage_value = 0.0
        duration = sum(end - start for start, end in snapshot.windows())
        defaults = (max(30, duration / 20), max(45, duration / 3), 110, 950, 90, 450)
        estimates = tuple((average * duration if index < 2 else average) if average is not None else defaults[index]
                          for index, average in enumerate(stage_averages))
        prepared = None
        stop_replay = Event()
        progress_path = _progress_path(snapshot, _directory(snapshot))
        job_key = curation_job_key(snapshot)
        vod_key: str | None = None
        lease: Lease | None = None
        heartbeat = ExitStack()

        def report(value: float = 0.0, detail: str = "", *,
                   status: CurationStatus = "running", message: str = "", retry_after: datetime | None = None,
                   result: ProcessedVod | None = None, failure: str | None = None) -> None:
            nonlocal stage_value
            eta = None
            if step is not None and status == "running":
                stage_value = max(stage_value, value)
                value = stage_value
                elapsed = monotonic() - stage_start
                estimate = elapsed / value if 0.05 <= value < 1 and elapsed >= 1 else estimates[step - 1]
                eta = max(0, estimate * (1 - value)) + sum(estimates[step:])
            progress = CurationProgress(completed=completed, step=step, eta_seconds=eta, retry_after=retry_after,
                                        fraction=value, detail=detail, status=status, message=message, run_id=run_id)
            if lease is None:
                return
            with state.database.connect(write=True) as connection:
                if not engine.owns(connection, lease):
                    return
                if result is not None:
                    state.complete_in(connection, result)
                state.database.save_job(connection, job_key, "curation", status, progress, vod_key=vod_key,
                                        run_id=run_id or lease.token, updated_at=progress.updated_at.isoformat())
                if status != "running":
                    outcome = ("succeeded" if status in {"done", "skipped", "sem_bons_momentos"}
                               else "waiting_quota" if retry_after is not None else "retry_wait")
                    engine.finish_in(connection, lease, outcome,
                                     failure=(failure or status) if outcome != "succeeded" else None, retry_at=retry_after)
            try:
                _save(progress_path, progress)
            except OSError as error:
                logger.warning("Fila | {} | cópia de progresso indisponível ({})", job_key, type(error).__name__)

        def phase(number: int, value: float, detail: str) -> None:
            nonlocal step, stage_start, stage_value
            if step != number:
                if step is not None and (elapsed := monotonic() - stage_start):
                    if elapsed > 3 and stage_value > 0.2:
                        measured = elapsed / max(1, duration) if step <= 2 else elapsed
                        prior = stage_averages[step - 1]
                        stage_averages[step - 1] = measured if prior is None else 0.6 * prior + 0.4 * measured
                step, stage_start, stage_value = number, monotonic(), 0.0
            report(value, detail)

        try:
            with state.database.connect(write=True) as connection:
                lease = engine.claim_in(connection, job_key, manual=not recovery,
                                        request=snapshot if not recovery else None)
            if lease is None:
                if recovery and engine.status(job_key) == "succeeded":
                    continue
                failures += 1
                logger.info("Fila | {} | aguardando a cota, a execução atual ou o próximo horário de tentativa.", job_key)
                continue
            heartbeat.enter_context(engine.heartbeat(lease))
            plan = plan_for(snapshot)
            vod = _source(plan, channels)
            windows = snapshot.windows()
            if not windows:
                raise ValueError("Nenhum capítulo ou categoria corresponde ao filtro. Use Live completa para este item.")
            partial = windows != [(0, plan.end_seconds)]
            channel = active[vod.streamer_slug]
            if previous_future:
                try:
                    prepared = previous_future.result()
                except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
                    logger.info("{} | preparação em segundo plano adiada: {}", vod.id, error)
            with state.lock_vod(vod) as acquired:
                if not acquired:
                    raise ValueError("Este VOD já está em uso.")
                directory = vod_directory(vod)
                progress_path = _progress_path(snapshot, directory)
                with state.database.connect(write=True) as connection:
                    vod_key = state.database.upsert_vod(connection, vod)
                    initial = CurationProgress(step=step, run_id=run_id)
                    state.database.save_job(connection, job_key, "curation", initial.status, initial, vod_key=vod_key,
                                            run_id=run_id or lease.token, updated_at=initial.updated_at.isoformat())
                if (not snapshot.force and snapshot.item.history_ids &
                    state.processed_inventory(editorial_version=version)):
                    previous = _load(progress_path, CurationProgress)
                    completed = 4 if previous and previous.status == "done" else 0
                    report(1.0, status="skipped", message="Já consta no histórico.")
                    logger.info("{} | {} | já processado, ignorado", vod.channel, vod.id)
                    continue
                signature = _snapshot(snapshot)
                artifact_path = directory / "curated_clips.json"
                artifact = _load(artifact_path, CuratedVod)
                if artifact and (artifact.snapshot != signature or artifact.editorial_version != version):
                    artifact = None
                if artifact:
                    index_cuts(state.database, artifact_path, artifact)
                signals = vod.signals
                popular = [clip for clip in artifact.clips if clip.community_clip] if artifact else []
                if vod.platform == "twitch" and not (environment.twitch_client_id and environment.twitch_client_secret):
                    logger.info("{} | informe Twitch Client ID e Client Secret em Configurações para buscar clipes da comunidade", vod.id)
                elif vod.platform in {"kick", "twitch"}:
                    try:
                        signals = community_signals(
                            vod, channel, live_alias=snapshot.item.id if snapshot.item.kind == "live" else None,
                            timeout=window.budget(18, editorial=True) if window else 18,
                        )
                    except WindowElapsed:
                        pass
                    if any(signal.community_clip for signal in signals):
                        popular = community_cuts(signals, windows)
                    logger.info("{} | {} | {} clipe(s) da comunidade vinculados ao VOD", vod.channel, vod.id, len(popular))
                    if popular:
                        artifact = artifact or CuratedVod(vod=vod, recipe="", snapshot=signature, clips=[],
                                                          complete=False, editorial_version=version)
                        previous = {clip.media_stem: clip for clip in artifact.clips}
                        for index, clip in enumerate(popular):
                            if (saved := previous.get(clip.media_stem)) and saved.community_clip and saved.raw_window == clip.raw_window:
                                hook = clip.hook_phrase if needs_community_hook(saved) else saved.hook_phrase
                                popular[index] = clip.model_copy(update={"hook_phrase": hook, "adjustment": saved.adjustment,
                                                                         "hook_is_manual": saved.hook_is_manual,
                                                                         "title": saved.title, "caption": saved.caption,
                                                                         "event_summary": saved.event_summary})
                        artifact.clips = combine_cuts(popular, [clip for clip in artifact.clips if not clip.community_clip])
                        artifact.downloaded = {clip.media_stem: artifact.downloaded[clip.media_stem] for clip in artifact.clips
                                               if clip.media_stem in artifact.downloaded
                                               and previous[clip.media_stem].raw_window == clip.raw_window}
                        _save_cuts(artifact_path, artifact, state.database)
                        try:
                            _download_curated_cuts(plan, directory, artifact, tools, eco=eco, version=version, window=window,
                                                   report=lambda value, detail: report(value, f"Comunidade · {detail}"),
                                                   clips=popular, database=state.database)
                        except (OSError, ValueError, subprocess.SubprocessError) as error:
                            logger.warning("{} | download da comunidade pendente ({})", vod.id, type(error).__name__)
                transcript_path = directory / "transcript.json"
                report()
                replay = None
                chat_progress = 0.0

                def update_chat(value: float, stopped: Event = stop_replay) -> None:
                    nonlocal chat_progress
                    if not stopped.is_set():
                        chat_progress = value

                def audio_progress(value: float) -> None:
                    if multimodal:
                        report(.72 * value + .25 * chat_progress, "Baixando áudio e replay")
                    else:
                        report(value)

                if multimodal:
                    replay_timeout = min(900, max(90, duration / 30))
                    if window:
                        replay_timeout = window.budget(replay_timeout, editorial=True)
                    replay = chat_worker.submit(collect_replay, vod, directory, timeout=replay_timeout, progress=update_chat, cancel=stop_replay)
                if prepared is None:
                    with measure("preparação do VOD", vod.id):
                        prepared = _prepare(plan, directory, signature, tools, config, windows,
                                            paced_progress(audio_progress), window=window)
                if not eco and item_index + 1 < len(queue.items):
                    next_item = queue.items[item_index + 1]
                    if _directory(next_item) != _directory(snapshot):
                        prefetched = worker.submit(prefetch, next_item)
                if multimodal:
                    speaker_cache = directory / "multimodal" / "speakers" / signature
                    legacy_speaker_cache = directory / "multimodal" / "multimodal-v9" / signature
                    if legacy_speaker_cache.is_dir() and not speaker_cache.exists():
                        speaker_cache = legacy_speaker_cache
                    phase(2, 0.0, "Transcrevendo e identificando locutores")
                if prepared.transcript:
                    transcript = prepared.transcript
                else:
                    completed = 1
                    report()
                    peaks: list[VocalPeak] = []
                    coverage = [(start, start + length) for _, start, length in prepared.audio] if partial else None
                    actual = vod.duration_seconds if partial else prepared.audio[0][2]
                    speech = _window_transcript(prepared.audio, tools, transcriber,
                                                paced_progress(lambda value: report(value * .75) if multimodal else report(value)),
                                                peaks=peaks, warm=prepared.warm, window=window,
                                                checkpoint_root=directory / "asr_chunks")
                    transcript = TranscriptArtifact(snapshot=signature, duration_seconds=actual,
                                                    language=speech.language, segments=speech.segments, windows=coverage,
                                                    whisper_model=config.runtime.whisper_model, peaks=peaks)
                if not prepared.reused_transcript:
                    _save(transcript_path, transcript)
                for chunk_path in (directory / "asr_chunks").glob("asr-*.json"):
                    try:
                        chunk_path.unlink(missing_ok=True)
                    except OSError:
                        logger.debug("Whisper | {} | limpeza do checkpoint adiada.", vod.id)
                with state.database.connect(write=True) as connection:
                    if transcript_path.is_file():
                        state.database.save_artifact(connection, job_key, "transcript", transcript_path, vod_key=vod_key)
                    for audio_path in {entry[0] for entry in prepared.audio} | {directory / "audio.m4a"}:
                        if audio_path.is_file():
                            state.database.save_artifact(connection, job_key, "audio", audio_path, vod_key=vod_key)
                completed = 2
                if router and artifact and any(needs_community_copy(clip) for clip in popular):
                    report(detail="Personalizando os ganchos dos clipes da comunidade")
                    try:
                        contextualize_hooks(popular, transcript, directory, artifact.downloaded, router, tools,
                                            streamer=channel.publication_name or vod.channel,
                                            budget=(lambda value: window.budget(value, editorial=True)) if window else None)
                    except OSError as error:
                        logger.warning("{} | cache do gancho da comunidade indisponível ({})", vod.id, type(error).__name__)
                    else:
                        _save_cuts(artifact_path, artifact, state.database)
                speakers = Speakers()
                if multimodal and transcript.segments:
                    phase(2, .75, "Separando locutores com VAD e referência local")

                    def speaker_audio():
                        if prepared.audio:
                            return prepared.audio
                        phase(2, .75, "Recuperando áudio para identificação de locutores")
                        if partial:
                            return _window_audio(plan, directory, signature, tools, windows=windows,
                                                 eco=eco, on_progress=lambda _: None, window=window)
                        path, length = _audio(plan, directory, signature, tools, eco=eco,
                                              on_progress=lambda _: None, window=window)
                        return [(path, 0, min(length, plan.end_seconds))]

                    seconds = min(21600, max(120, duration * 1.5))
                    with measure("locutores", vod.id):
                        speakers = identify_speakers(
                            speaker_audio, tools.ffmpeg, speaker_cache, transcript=transcript,
                            profile=voiceprint_path(channel, identity=voice_identities.get((channel.platform, str(channel.url)))),
                            timeout=window.budget(seconds, editorial=True) if window else seconds,
                            progress=lambda value: phase(2, .75 + value * .25, "Identificando locutores"),
                        )
                if multimodal:
                    if not speakers.turns:
                        logger.info("{} | voz de referência indisponível; sinais vocais serão tratados como ausentes.", vod.id)
                    try:
                        chat = replay.result(timeout=0)
                    except FutureTimeout:
                        chat = _load(directory / "chat_index.json", ReplayIndex) or ReplayIndex()
                        logger.info("{} | replay ainda em segundo plano; usando {} segundos já indexados.",
                                    vod.id, len(chat.seconds))
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
                        chat = ReplayIndex()
                        logger.warning("{} | chat indisponível; seguindo com fala e imagem ({}).", vod.id,
                                       type(error).__name__)
                    phase(3, .0, "Buscando momentos na linha do tempo")
                else:
                    report()
                rules = current_rules(channel.presentation or config.clips)
                recipe_parts = (MODEL, signature, channel.clips_quota, channel.topic_filter,
                                rules.min_duration_seconds, rules.max_duration_seconds, version)
                if multimodal:
                    recipe_parts += (EDITORIAL_RECIPE_REVISION, speakers.cache_key, speakers.backend, speakers.reference)
                if config.runtime.whisper_model != "base":
                    recipe_parts += (config.runtime.whisper_model,)
                recipe = sha256(repr(recipe_parts).encode()).hexdigest()
                sampler = VideoSamples(plan, tools, window)
                partial_reason = ""
                quota = None
                if (not artifact or artifact.editorial_version != version or artifact.recipe != recipe
                    or not artifact.complete):
                    logger.info("{} | {} | curadoria {}", vod.channel, vod.id, "multimodal" if multimodal else "textual")
                    if router is not None:
                        def record(moment: EditorialMoment, status: str, stage: str, reason: str) -> None:
                            with state.database.connect(write=True) as connection:
                                key = candidate_key(vod_key, version, signature, moment.source_id)
                                state.database.save_candidate(connection, key, vod_key, "editorial", status,
                                                              CandidateDecision(moment=moment, stage=stage, reason=reason),
                                                              job_key=job_key)

                        try:
                            clips = curate_multimodal(
                                plan, transcript, transcript.windows or [(0, min(plan.end_seconds, transcript.duration_seconds))],
                                chat, speakers, signals, router, tools, directory / "multimodal" / version / signature,
                                window=window, progress=phase, theme=channel.topic_filter or "", record=record,
                                streamer=channel.publication_name or vod.channel,
                            )
                        except PartialEditorial as error:
                            partial_reason = str(error)
                            prior_clips = artifact.clips if artifact and artifact.recipe == recipe else []
                            clips = _resume_editorial(prior_clips, error.clips)
                            if isinstance(error.__cause__, QuotaWaiting):
                                quota = error.__cause__
                            logger.warning("{} | {} corte(s) editorial(is) disponível(is) após pausa | {}",
                                           vod.id, len(clips), partial_reason)
                    else:
                        clips = curator.curate(vod.model_copy(update={"duration_seconds": transcript.duration_seconds}),
                                               channel, rules, transcript, directory / "gemini_blocks" / version,
                                               windows=transcript.windows, peaks=transcript.peaks,
                                               signals=signals, review_scene=bind(review_scene, sampler=sampler, curator=curator,
                                                                                 directory=directory / "gemini_scenes" / version),
                                               on_progress=lambda blocks, total: report(
                                                   fraction(blocks, total), f"{blocks}/{total}" if total else "",
                                               ))
                    clips = combine_cuts(popular, clips)
                    previous = {clip.media_stem: clip for clip in artifact.clips} if artifact else {}
                    clips = [clip.model_copy(update={"hook_phrase": saved.hook_phrase, "hook_is_manual": True})
                             if not clip.community_clip and (saved := previous.get(clip.media_stem)) and saved.hook_is_manual
                             else clip for clip in clips]
                    downloaded = {clip.media_stem: artifact.downloaded[clip.media_stem] for clip in clips
                                  if clip.media_stem in previous and previous[clip.media_stem].raw_window == clip.raw_window
                                  and clip.media_stem in artifact.downloaded}
                    artifact = CuratedVod(vod=vod, recipe=recipe, snapshot=signature, clips=clips,
                                          complete=curator.complete and not partial_reason, downloaded=downloaded,
                                          editorial_version=version)
                    _save_cuts(artifact_path, artifact, state.database)
                completed = 3
                if multimodal:
                    phase(6, 0.0, "Baixando cortes validados")
                    with measure("cortes localizados", vod.id):
                        _download_curated_cuts(plan, directory, artifact, tools, eco=eco, version=version,
                                               window=window, report=report, database=state.database)
                elif outstanding := [clip for clip in popular if clip.media_stem not in artifact.downloaded]:
                    _download_curated_cuts(plan, directory, artifact, tools, eco=eco, version=version,
                                           window=window, report=report, clips=outstanding, database=state.database)
                else:
                    report()
                has_media = False
                for index, clip in enumerate(() if multimodal else [item for item in artifact.clips if not item.community_clip], 1):
                    logger.info("{} | {} | baixando corte {}/{} ({}–{})", vod.channel, vod.id,
                                index, len(artifact.clips), clip.start_hms, clip.end_hms)
                    total = len(artifact.clips)
                    report(fraction(index - 1, total), f"{index}/{total}")
                    def cut_progress(value: float, current: int = index, count: int = total) -> None:
                        report(fraction(current - 1 + value, count), f"{current}/{count}")

                    media, _ = download_media(
                        plan, directory / "clips_raw", clip.media_stem, tools, audio=False, eco_mode=eco,
                        section=clip.raw_window, on_progress=paced_progress(cut_progress), window=window,
                    )
                    artifact.downloaded[clip.media_stem] = media.name
                    has_media |= media.is_file()
                    _save_cuts(artifact_path, artifact, state.database)
                    cut_progress(1.0)
                if has_media and not multimodal:
                    _learn_facecam(sampler, directory, vod, channel, eco=eco)
                if not artifact.complete:
                    failures += 1
                    if partial_reason:
                        report(status="WAITING_QUOTA" if quota else "analise_incompleta", message=partial_reason,
                               retry_after=quota.retry_after if quota else None)
                        continue
                    report(status="pending", message="Cortes disponíveis baixados. Restam blocos para a próxima janela.")
                    break
                empty_review = multimodal and not artifact.clips
                result = ProcessedVod(
                    vod=vod, clips_count=len(artifact.clips), method="curation", editorial_version=version,
                    outcome="sem_bons_momentos" if empty_review else ("downloaded" if artifact.clips else "no_peaks"),
                )
                completed = 4
                if empty_review:
                    report(1.0, status="sem_bons_momentos", message="Análise concluída. Nenhum momento passou no crivo.",
                           result=result)
                else:
                    report(1.0, status="done", message=f"{len(artifact.clips)} corte(s) pronto(s).", result=result)
                logger.info("{} | {} | curadoria concluída com {} corte(s)", vod.channel, vod.id, len(artifact.clips))
        except Exception as error:
            failures += 1
            message = str(error) if not isinstance(error, subprocess.SubprocessError) else (
                "Uma transferência ou ferramenta de mídia falhou. Consulte as linhas anteriores."
            )
            logger.exception("{} | {} | curadoria pendente: {}", snapshot.item.platform, snapshot.item.id, message)
            try:
                if isinstance(error, QuotaWaiting):
                    report(status="WAITING_QUOTA", message=message, retry_after=error.retry_after, failure=type(error).__name__)
                else:
                    report(status="analise_incompleta" if multimodal else "pending", message=message, failure=type(error).__name__)
            except OSError:
                logger.exception("Não foi possível salvar o progresso de {}.", snapshot.item.id)
            if isinstance(error, (GeminiQuota, WindowElapsed)):
                break
        finally:
            stop_replay.set()
            heartbeat.close()
            if prepared and prepared.warm:
                prepared.warm.scratch.cleanup()
    return int(bool(failures))
