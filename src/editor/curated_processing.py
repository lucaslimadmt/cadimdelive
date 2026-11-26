"""Exportação local retomável de cortes aprovados na curadoria."""

import re
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Annotated, Literal

from filelock import FileLock
from urllib.parse import unquote
from uuid import UUID, uuid4

from loguru import logger
from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from src.crawler.curation_media import MediaTools
from src.crawler.engagement import CommunityClip
from src.crawler.models import StreamerSlug, Vod
from src.crawler.surgical_downloader import MEDIA_SUFFIXES
from src.curation import CuratedVod, TranscriptArtifact
from src.editor.curated_renderer import RENDER_VERSION, CleanMedia, inspect_source, render_cut
from src.editor.facecam import FacecamBox, FacecamDetector
from src.editor.facecam_profile import lock_facecam, profile_identity, read_facecam
from src.editor.vertical_renderer import RenderError
from src.intelligence.community import community_title_hook, needs_community_hook
from src.intelligence.curator import (
    CURRENT_EDITORIAL_VERSIONS, MULTIMODAL_VERSIONS, ClipAdjustment, CuratedClip, Title,
    opening_terms, validate_opening_hook,
)
from src.intelligence.scoring import Features
from src.utils.atomic_files import atomic_write_text, replace_file
from src.utils.channel_identity import channel_path, streamer_slug
from src.utils.config import AppConfig, ChannelConfig, ChannelsConfig
from src.utils.curation_window import CurationWindow, WindowElapsed
from src.utils.paths import OUTPUT_DIR, STATE_DIR, TEMP_DIR
from src.utils.progress import ProgressCallback, current_run_id, paced_progress
from src.utils.state_manager import StateManager
from src.utils.temp_cleanup import clean_rendered_vod

PROGRESS_FILE = STATE_DIR / "renderizacao_curados.json"


class CuratedSource(BaseModel):
    vod: Vod
    start_seconds: float
    end_seconds: float
    media_file: str
    raw_start_seconds: float | None = None
    raw_end_seconds: float | None = None

    @property
    def clip_stem(self) -> str:
        return Path(self.media_file).stem.split("-multimodal-v", maxsplit=1)[0]


class CuratedExport(BaseModel):
    kind: Literal["curated"] = "curated"
    approved: Literal[True] = True
    requires_manual_approval: bool = False
    adjustment: ClipAdjustment | None = None
    clip_id: str
    source: CuratedSource
    title: str
    hook_phrase: str
    hook_display_seconds: Literal[4] = 4
    caption: str
    viral_score: float = Field(default=0, ge=0, le=100)
    channel_url: str | None = None
    duration_seconds: float
    phase: str = ""
    event_summary: str | None = None
    community_clip: CommunityClip | None = None
    features: Features | None = None
    media_path: str
    render_id: UUID
    rendered_at: AwareDatetime
    media: CleanMedia
    facecam: FacecamBox | None
    fingerprint: str
    recipe: str = ""
    render_version: int = 2
    editorial_version: str | None = None
    file_size: int
    file_modified_ns: int

    @property
    def description(self) -> str:
        return self.caption

    @property
    def hashtags(self) -> list[str]:
        return list(dict.fromkeys(re.findall(r"(?<!\w)#[\w]+", self.caption)))

    def matches_media(self, path: Path) -> bool:
        stat = path.stat()
        return (self.file_size, self.file_modified_ns) == (stat.st_size, stat.st_mtime_ns)


class ExportProgress(BaseModel):
    index: int = Field(default=0, ge=0)
    total: int = Field(ge=0)
    title: str = ""
    status: Literal["rendering", "exported", "existing", "pending", "done"]
    failures: int = 0
    fraction: float = Field(default=0.0, ge=0, le=1)
    eta_seconds: float | None = None
    run_id: str | None = None
    updated_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))


class ExportRound(BaseModel):
    run_id: str | None = None
    media_paths: list[str] = Field(default_factory=list)


def _save(path: Path, model: BaseModel) -> None:
    atomic_write_text(path, model.model_dump_json(indent=2) + "\n")


def read_export_progress() -> ExportProgress | None:
    try:
        return ExportProgress.model_validate_json(PROGRESS_FILE.read_bytes())
    except (OSError, ValidationError):
        return None


def read_export_round() -> ExportRound | None:
    try:
        return ExportRound.model_validate_json(PROGRESS_FILE.with_name("rodada_clipes.json").read_bytes())
    except (OSError, ValidationError):
        return None


def start_export_round() -> ExportRound:
    round_ = ExportRound(run_id=current_run_id())
    _save(PROGRESS_FILE.with_name("rodada_clipes.json"), round_)
    return round_


def _artifact(path: Path) -> CuratedVod:
    artifact = CuratedVod.model_validate_json(path.read_bytes())
    if (not path.resolve().is_relative_to(TEMP_DIR.resolve())
        or (path.parent.parent.name, path.parent.name) != (artifact.vod.streamer_slug, artifact.vod.id)):
        raise ValueError("O manifesto está fora do diretório de origem.")
    return artifact


def _jobs(manifests: set[Path] | None = None) -> tuple[list[tuple[Path, str]], int]:
    jobs = []
    invalid = 0
    for path in sorted(TEMP_DIR.glob("*/*/curated_clips.json") if manifests is None else manifests):
        try:
            artifact = _artifact(path)
            if artifact.editorial_version not in CURRENT_EDITORIAL_VERSIONS:
                logger.info("{} | curadoria anterior preservada; atualize a seleção para aplicar a versão atual.", artifact.vod.id)
                continue
            jobs.extend((path, clip.media_stem) for clip in artifact.clips if clip.media_stem in artifact.downloaded)
        except (OSError, ValueError) as error:
            invalid += 1
            logger.warning("{} | manifesto de curadoria ignorado: {}", path.parent.name, error)
    return jobs, invalid


def _input(path: Path, artifact: CuratedVod, clip: CuratedClip) -> Path:
    filename = artifact.downloaded.get(clip.media_stem, "")
    directory = path.parent / "clips_raw"
    media = directory / filename
    allowed = {clip.media_stem}
    if artifact.editorial_version:
        allowed.add(clip.raw_media_stem(artifact.editorial_version))
    if (media.name != filename or media.stem not in allowed or media.suffix.lower() not in MEDIA_SUFFIXES
        or not directory.resolve().is_relative_to(path.parent.resolve())
        or media.resolve().parent != directory.resolve()):
        raise ValueError("O corte bruto não corresponde ao arquivo local indicado no manifesto.")
    if not media.is_file() or not media.stat().st_size:
        raise FileNotFoundError(f"Corte bruto ausente: {filename}")
    return media


def _streamer_credit(vod: Vod, channel: ChannelConfig | None) -> str:
    if channel:
        path = unquote(channel_path(channel))
    elif vod.platform == "kick":
        path = unquote((vod.url.path or "").strip("/").split("/")[0])
    else:
        path = ""
    if path:
        return f"YouTube · {path}" if "/" in path else "@" + path.lstrip("@")
    return vod.channel


def _layout(clip: CuratedClip, channel: ChannelConfig | None, identity: str) -> tuple[FacecamBox | None, bool, bool]:
    """Retorna região, decisão de layout e exigência de webcam configurada."""
    if clip.adjustment and clip.adjustment.layout:
        return clip.adjustment.layout.facecam(), True, False
    presentation = channel.presentation if channel else None
    if presentation:
        if presentation.framing == "central":
            return None, True, False
        if presentation.facecam:
            return FacecamBox(**presentation.facecam.model_dump()), True, False
        if presentation.framing == "facecam":
            box = read_facecam(identity)
            return box, box is not None, True
    if clip.vision:
        return clip.vision.facecam(), True, False
    box = read_facecam(identity)
    return box, box is not None, False


class RevisionRequest(BaseModel):
    streamer_slug: StreamerSlug
    vod_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,100}$")]
    stem: Annotated[str, Field(pattern=r"^corte-[0-9]{9,}-[0-9]{9,}$")]
    adjustment: ClipAdjustment
    title: Title | None = None
    hook_phrase: str | None = None
    caption: Annotated[str, Field(min_length=1, max_length=680)] | None = None


def relative_adjustment(source: CuratedSource, offset: float, duration: float) -> ClipAdjustment:
    start = round(source.start_seconds + offset, 6)
    end = round(start + duration, 6)
    raw_start = source.start_seconds if source.raw_start_seconds is None else source.raw_start_seconds
    raw_end = source.end_seconds if source.raw_end_seconds is None else source.raw_end_seconds
    if not raw_start - 1e-6 <= start < end <= raw_end + 1e-6:
        raise ValueError("O ajuste ultrapassa a margem do vídeo bruto.")
    return ClipAdjustment(start_time=max(raw_start, start), end_time=min(raw_end, end))


def _clip_id(vod: Vod, stem: str) -> str:
    identity = f"{vod.streamer_slug}/{vod.id}/{stem}"
    return "curado-" + sha256(identity.encode()).hexdigest()[:24]


def revise_clip(request: RevisionRequest, config: AppConfig, channels: ChannelsConfig) -> int:
    from src.uploader.scheduler import UPLOAD_LOCK, UploadStore

    path = TEMP_DIR / request.streamer_slug / request.vod_id / "curated_clips.json"
    if not path.resolve().is_relative_to(TEMP_DIR.resolve()):
        raise ValueError("O manifesto de revisão está fora de temp.")
    with FileLock(str(UPLOAD_LOCK), timeout=0):
        artifact = _artifact(path)
        if artifact.editorial_version not in CURRENT_EDITORIAL_VERSIONS:
            raise ValueError("O corte pertence a uma versão antiga da curadoria.")
        clip_id = _clip_id(artifact.vod, request.stem)
        if any(record.clip_id == clip_id and record.streamer_slug == request.streamer_slug and record.status != "review"
               for record in UploadStore().records().values()):
            raise ValueError("Este clipe já foi decidido na revisão.")
        with StateManager().lock_vod(artifact.vod) as acquired:
            if not acquired:
                raise ValueError("O VOD está em uso.")
            artifact = _artifact(path)
            for index, clip in enumerate(artifact.clips):
                if clip.media_stem == request.stem:
                    _input(path, artifact, clip)
                    title = request.title.strip() if request.title is not None else clip.title
                    hook = clip.hook_phrase
                    if request.hook_phrase is not None:
                        transcript_path = path.parent / "transcript.json"
                        transcript = TranscriptArtifact.model_validate_json(transcript_path.read_bytes()) if transcript_path.is_file() else None
                        opening = (opening_terms(transcript, request.adjustment.start_time, request.adjustment.end_time)
                                   if transcript else [])
                        hook = validate_opening_hook(request.hook_phrase, opening).upper()
                    caption = clip.caption
                    if request.caption is not None:
                        caption = request.caption.strip()
                        if not re.search(r"(?:^|\s)#[\w]+", caption):
                            caption += " #CadimDeLive"
                    artifact.clips[index] = CuratedClip.model_validate({
                        **clip.model_dump(), "adjustment": request.adjustment.model_dump(),
                        "title": title, "hook_phrase": hook, "caption": caption,
                    })
                    _save(path, artifact)
                    break
            else:
                raise ValueError("O corte informado não está mais disponível.")
        return render_curated(config, channels, manifests={path}, only_stem=request.stem)


def _export(path: Path, artifact: CuratedVod, clip: CuratedClip, channel: ChannelConfig | None,
            tools: MediaTools, detector: FacecamDetector, config: AppConfig,
            on_progress: ProgressCallback, window: CurationWindow | None = None) -> CuratedExport | None:
    vod = artifact.vod
    credit = _streamer_credit(vod, channel)
    clip_id = _clip_id(vod, clip.media_stem)
    parent = OUTPUT_DIR / vod.streamer_slug
    if not parent.resolve().is_relative_to(OUTPUT_DIR.resolve()):
        raise ValueError("A pasta do streamer deve ficar dentro de output.")
    output = parent / f"{clip_id}.mp4"
    manifest = output.with_suffix(".json")
    identity = profile_identity(channel, vod.streamer_slug)
    box, decided, needs_box = _layout(clip, channel, identity)
    raw_start, raw_end = clip.raw_window
    start = clip.adjustment.start_time if clip.adjustment else clip.start_time
    end = clip.adjustment.end_time if clip.adjustment else clip.end_time

    def recipe_for(region: FacecamBox | None) -> str:
        return sha256(repr((RENDER_VERSION, clip.model_dump(), credit, region.model_dump() if region else None,
                            config.brand.model_dump(), config.runtime.notebook_eco_mode,
                            config.runtime.hardware_video)).encode()).hexdigest()

    previous = None
    try:
        candidate = CuratedExport.model_validate_json(manifest.read_bytes())
        if candidate.matches_media(output):
            previous = candidate
    except (FileNotFoundError, ValidationError):
        pass
    needs_hook = needs_community_hook(clip)
    if previous and (previous.render_version != RENDER_VERSION or needs_hook):
        from src.uploader.scheduler import RESERVED, UploadStore

        statuses = {record.status for record in UploadStore().records().values()
                    if record.clip_id == clip_id and record.streamer_slug == vod.streamer_slug}
        # A versão 8 tinha legendas gravadas. Reexportá-la exige nova aprovação;
        # versões que podem já estar no Studio continuam protegidas.
        if statuses & RESERVED or ((needs_hook or previous.render_version != 8) and statuses - {"review"}):
            return None
    if needs_hook:
        clip = clip.model_copy(update={"hook_phrase": community_title_hook(clip.title)})
    recipe = recipe_for(box)
    try:
        source = _input(path, artifact, clip)
    except FileNotFoundError:
        if previous and previous.recipe == recipe:
            return None
        if previous:
            raise ValueError("O bruto foi limpo. Para aplicar a alteração, reprocese este VOD pelo Dashboard.") from None
        raise
    stat = source.stat()
    fingerprint = sha256(repr((recipe, stat.st_size, stat.st_mtime_ns)).encode()).hexdigest()
    if previous and previous.fingerprint == fingerprint:
        return None
    info = inspect_source(tools, source)
    if abs(info.duration - (raw_end - raw_start)) > 2.1:
        raise RenderError("A duração do corte bruto diverge do intervalo salvo na curadoria.")
    eco = config.runtime.notebook_eco_mode
    if box is None and not decided:
        box = detector.detect(source, start - raw_start, min(info.duration, end - raw_start), eco_mode=eco)
        if box:
            box = lock_facecam(identity, box)
            recipe = recipe_for(box)
            fingerprint = sha256(repr((recipe, stat.st_size, stat.st_mtime_ns)).encode()).hexdigest()
    if needs_box and box is None:
        raise RenderError("O streamer está em split fixo. Configure a região da webcam para exportar.")
    if clip.raw_start is not None or clip.adjustment:
        end = min(end, raw_start + info.duration)
        if end - start < 1 or (clip.adjustment is None and end < clip.reaction_end):
            raise RenderError("O bruto local não contém o intervalo solicitado.")
        info = info.model_copy(update={"duration": end - start})
    parent.mkdir(parents=True, exist_ok=True)
    render_id, timestamp = uuid4(), datetime.now(UTC)
    with TemporaryDirectory(prefix=".curado-", dir=parent) as scratch:
        staged = Path(scratch) / "clip.mp4"
        media = render_cut(tools, source, staged, info, facecam=box, brand=config.brand,
                           streamer=credit, hook=clip.hook_phrase, title=clip.title,
                           render_id=render_id, rendered_at=timestamp, eco=eco, on_progress=on_progress,
                           hardware=config.runtime.hardware_video, window=window, source_offset=start - raw_start,
                           subject_x=clip.vision.subject_x if clip.vision else None)
        stat = staged.stat()
        payload = CuratedExport(
            clip_id=clip_id, source=CuratedSource(vod=vod, start_seconds=start, end_seconds=end, media_file=source.name,
                                                raw_start_seconds=raw_start, raw_end_seconds=raw_end),
            requires_manual_approval=artifact.editorial_version in MULTIMODAL_VERSIONS,
            adjustment=clip.adjustment,
            title=clip.title, hook_phrase=clip.hook_phrase, caption=clip.caption, duration_seconds=media.duration,
            viral_score=clip.viral_score, channel_url=str(channel.url) if channel else None,
            phase=clip.phase, event_summary=clip.event_summary, community_clip=clip.community_clip, features=clip.features,
            media_path=f"{vod.streamer_slug}/{output.name}", render_id=render_id, rendered_at=timestamp,
            media=media, facecam=box, fingerprint=fingerprint, recipe=recipe, render_version=RENDER_VERSION,
            editorial_version=artifact.editorial_version,
            file_size=stat.st_size, file_modified_ns=stat.st_mtime_ns,
        )
        draft = staged.with_suffix(".json")
        _save(draft, payload)
        replace_file(staged, output)
        replace_file(draft, manifest)
    return payload


def render_curated(config: AppConfig, channels: ChannelsConfig, *, window: CurationWindow | None = None,
                   manifests: set[Path] | None = None, only_stem: str | None = None) -> int:
    round_ = start_export_round() if only_stem is None else None
    tools = MediaTools.resolve(config.runtime.ffmpeg_location)
    sources = {}
    for channel in channels.channels:
        try:
            sources.setdefault(streamer_slug(channel), channel)
        except ValueError:
            continue
    jobs, failures = _jobs(manifests)
    if only_stem:
        jobs = [(path, stem) for path, stem in jobs if stem == only_stem]
        if not jobs:
            raise ValueError("Nenhum bruto deste clipe está disponível para edição.")
    run_id = current_run_id()
    state = StateManager()
    detector = FacecamDetector(offline=True)
    completed: dict[Path, set[str]] = {}
    average_seconds = None
    try:
        for index, (path, stem) in enumerate(jobs, 1):
            title = stem
            try:
                if window:
                    window.budget(1, reserve=8)
                artifact = _artifact(path)
                with state.lock_vod(artifact.vod) as acquired:
                    if not acquired:
                        raise ValueError("O corte está em uso.")
                    artifact = _artifact(path)
                    clip = next((entry for entry in artifact.clips if entry.media_stem == stem), None)
                    if not clip:
                        raise ValueError("O corte mudou desde a leitura da fila.")
                    title = clip.title
                    started = monotonic()
                    duration = clip.end_time - clip.start_time

                    def report(value: float, current: int = index, label: str = title) -> None:
                        typical = average_seconds if average_seconds is not None else duration
                        elapsed = monotonic() - started
                        predicted = elapsed / value if value >= .05 and elapsed >= 1 else typical
                        eta = predicted * (1 - value) + typical * (len(jobs) - current)
                        _save(PROGRESS_FILE, ExportProgress(
                            index=current, total=len(jobs), title=label, status="rendering",
                            fraction=value, eta_seconds=eta, run_id=run_id, failures=failures,
                        ))

                    report(0.0)
                    logger.info("Renderização | {}/{} | {}", index, len(jobs), title)
                    result = _export(path, artifact, clip, sources.get(artifact.vod.streamer_slug), tools, detector,
                                     config, paced_progress(report), window)
                    if result:
                        elapsed = monotonic() - started
                        average_seconds = elapsed if average_seconds is None else .65 * average_seconds + .35 * elapsed
                        if round_ is not None:
                            round_.media_paths.append(result.media_path)
                            _save(PROGRESS_FILE.with_name("rodada_clipes.json"), round_)
                    rendered = completed.setdefault(path, set())
                    rendered.add(stem)
                    if (artifact.complete and not any(entry.raw_start is not None for entry in artifact.clips)
                        and config.editing.cleanup_processed_temp
                        and all(entry.media_stem in rendered for entry in artifact.clips)):
                        try:
                            freed = clean_rendered_vod(path.parent, root=TEMP_DIR, preserve_audio=True)
                            logger.info("Renderização | {} | {} bytes temporários liberados", artifact.vod.id, freed)
                        except (OSError, ValueError) as error:
                            logger.warning("Renderização | exportações prontas; limpeza pendente: {}", error)
                status = "exported" if result else "existing"
                logger.info("Renderização | {} | {}", title,
                            f"{result.media_path} · {result.media.encoder}" if result else "já atualizado")
            except (OSError, ValueError, RenderError, TimeoutError, WindowElapsed) as error:
                failures += 1
                status = "pending"
                logger.exception("Renderização | {} | pendente: {}", title, error)
            _save(PROGRESS_FILE, ExportProgress(index=index, total=len(jobs), title=title, status=status,
                                                failures=failures, fraction=1.0, run_id=run_id))
            if status == "pending" and window:
                try:
                    window.budget(1, reserve=8)
                except WindowElapsed:
                    break
    finally:
        detector.close()
    _save(PROGRESS_FILE, ExportProgress(index=len(jobs), total=len(jobs), status="done", failures=failures,
                                        fraction=1.0, run_id=run_id))
    logger.info("Renderização | {} corte(s) local(is) | {} pendência(s)", len(jobs), failures)
    return int(bool(failures))
