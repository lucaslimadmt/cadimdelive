"""Exportação local retomável de cortes aprovados na curadoria."""

import re
from contextlib import ExitStack
from datetime import UTC, datetime
from functools import lru_cache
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
from src.editor.audio_alignment import AudioAlignment, measure_alignment
from src.editor.curated_renderer import RENDER_VERSION, CleanMedia, inspect_source, render_cut
from src.editor.facecam import FacecamBox, FacecamDetector
from src.editor.facecam_profile import lock_facecam, profile_identity, read_facecam
from src.editor.revision_sources import keep_revision_source, retained_input, retained_manifest
from src.editor.vertical_renderer import RenderError
from src.intelligence.community import community_title_hook, needs_community_hook
from src.intelligence.curator import (
    CURRENT_EDITORIAL_VERSIONS, MULTIMODAL_VERSIONS, ClipAdjustment, CuratedClip, Title,
    clean_event_title, opening_terms, validate_opening_hook,
)
from src.intelligence.scoring import Features
from src.utils.atomic_files import atomic_write_text, replace_file
from src.utils.canonical_state import CanonicalState
from src.utils.channel_identity import channel_path, streamer_slug
from src.utils.config import AppConfig, ChannelConfig, ChannelsConfig
from src.utils.curation_window import CurationWindow, WindowElapsed
from src.utils.editorial_cleanup import EDITORIAL_ARCHIVE
from src.utils.job_engine import JobEngine, Lease
from src.utils.media_state import candidate_key, index_cuts, index_export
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
    audio_alignment: AudioAlignment | None = None

    @property
    def editable_window(self) -> tuple[float, float]:
        left = self.start_seconds if self.raw_start_seconds is None else self.raw_start_seconds
        right = self.end_seconds if self.raw_end_seconds is None else self.raw_end_seconds
        if self.audio_alignment:
            origin = left + self.audio_alignment.shift_seconds
            left = max(left, origin)
            right = min(right, origin + self.audio_alignment.raw_duration_seconds)
        return left, right

    @property
    def clip_stem(self) -> str:
        stem = Path(self.media_file).stem
        match = re.match(r"^corte-\d{9,}-\d{9,}", stem)
        return match[0] if match else stem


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
    subtitle_origin: Literal["youtube", "whisper"] | None = None
    speech_subtitles: bool = False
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


class RenderWork(BaseModel):
    streamer_slug: StreamerSlug
    vod_id: str
    stem: str

    def manifest(self) -> Path:
        path = (TEMP_DIR / self.streamer_slug / self.vod_id / "curated_clips.json").resolve()
        if not path.is_relative_to(TEMP_DIR.resolve()):
            raise ValueError("O manifesto de retomada está fora de temp.")
        return path if path.is_file() else retained_manifest(self.streamer_slug, self.vod_id, self.stem)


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
    identity = artifact.vod.streamer_slug, artifact.vod.id
    if (path.resolve().is_relative_to(TEMP_DIR.resolve()) and (path.parent.parent.name, path.parent.name) == identity):
        return artifact
    if len(artifact.clips) == 1 and path.resolve() == retained_manifest(*identity, artifact.clips[0].media_stem).resolve():
        return artifact
    raise ValueError("O manifesto está fora do diretório de origem.")


def _jobs(manifests: set[Path] | None = None) -> tuple[list[tuple[Path, Vod, str]], int]:
    jobs = []
    invalid = 0
    for path in sorted(TEMP_DIR.glob("*/*/curated_clips.json") if manifests is None else manifests):
        try:
            artifact = _artifact(path)
            if artifact.editorial_version not in CURRENT_EDITORIAL_VERSIONS:
                logger.info("{} | curadoria anterior preservada; atualize a seleção para aplicar a versão atual.", artifact.vod.id)
                continue
            jobs.extend((path, artifact.vod, clip.media_stem) for clip in artifact.clips if clip.media_stem in artifact.downloaded)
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
    retained = retained_manifest(artifact.vod.streamer_slug, artifact.vod.id, clip.media_stem)
    if path.resolve() == retained.resolve() or not media.is_file() or not media.stat().st_size:
        if preserved := retained_input(artifact, clip, filename):
            return preserved
        raise FileNotFoundError(f"Corte bruto ausente: {filename}")
    return media


def revision_media(source: CuratedSource) -> Path | None:
    filename = Path(source.media_file)
    if filename.name != source.media_file or filename.suffix.lower() not in MEDIA_SUFFIXES:
        return None
    vod = source.vod
    raw = TEMP_DIR / vod.streamer_slug / vod.id / "clips_raw" / filename
    if raw.resolve().is_relative_to(TEMP_DIR.resolve()) and raw.is_file():
        return raw
    try:
        saved = retained_manifest(vod.streamer_slug, vod.id, source.clip_stem)
        artifact = _artifact(saved)
        clip = artifact.clips[0]
        expected = (source.raw_start_seconds, source.raw_end_seconds)
        if (None in expected or clip.raw_window == expected):
            return retained_input(artifact, clip, source.media_file)
    except (OSError, ValueError, IndexError):
        pass
    return None


@lru_cache(maxsize=3)
def _parse_transcript(path: Path, _mtime: int, _size: int) -> TranscriptArtifact:
    return TranscriptArtifact.model_validate_json(path.read_bytes())


def _clip_transcript(path: Path, artifact: CuratedVod, clip: CuratedClip) -> TranscriptArtifact | None:
    retained = retained_manifest(artifact.vod.streamer_slug, artifact.vod.id, clip.media_stem)
    for candidate in (path.with_name("transcript.json"), retained.with_name("transcript.json")):
        try:
            stat = candidate.stat()
            transcript = _parse_transcript(candidate, stat.st_mtime_ns, stat.st_size)
        except (OSError, ValidationError):
            continue
        if transcript.snapshot == artifact.snapshot:
            left, right = clip.raw_window
            return transcript.model_copy(update={"peaks": [], "segments": [
                segment.model_copy(update={"words": [word for word in segment.words if word.end > left and word.start < right]})
                for segment in transcript.segments if segment.end > left and segment.start < right
            ]})
    return None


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
    if clip.vision and (clip.vision.facecam() or clip.phase != "Gameplay"):
        return clip.vision.facecam(), True, False
    return None, False, False


class RevisionRequest(BaseModel):
    streamer_slug: StreamerSlug
    vod_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,100}$")]
    stem: Annotated[str, Field(pattern=r"^corte-[0-9]{9,}-[0-9]{9,}$")]
    adjustment: ClipAdjustment
    title: Title | None = None
    hook_phrase: str | None = None
    caption: Annotated[str, Field(min_length=1, max_length=680)] | None = None
    speech_subtitles: bool | None = None


def relative_adjustment(source: CuratedSource, offset: float, duration: float) -> ClipAdjustment:
    start = round(source.start_seconds + offset, 6)
    end = round(start + duration, 6)
    raw_start, raw_end = source.editable_window
    if not raw_start - 1e-6 <= start < end <= raw_end + 1e-6:
        raise ValueError("O ajuste ultrapassa a margem do vídeo bruto.")
    return ClipAdjustment(start_time=max(raw_start, start), end_time=min(raw_end, end))


def _clip_id(vod: Vod, stem: str) -> str:
    identity = f"{vod.streamer_slug}/{vod.id}/{stem}"
    return "curado-" + sha256(identity.encode()).hexdigest()[:24]


def _previous_export(output: Path) -> CuratedExport | None:
    try:
        previous = CuratedExport.model_validate_json(output.with_suffix(".json").read_bytes())
        if (previous.clip_id == output.stem and previous.source.vod.streamer_slug == output.parent.name
                and previous.media_path == f"{output.parent.name}/{output.name}"
                and previous.file_size > 0 and output.is_file() and previous.matches_media(output)):
            return previous
    except (FileNotFoundError, ValidationError):
        pass
    return None


def save_clip_text(metadata: CuratedExport, title: str, caption: str) -> None:
    """Atualiza o texto de publicação sem reexportar o MP4."""
    from src.uploader.scheduler import UPLOAD_LOCK, UploadStore

    title, caption = clean_event_title(title), caption.strip()
    if not 1 <= len(title) <= 140 or not 1 <= len(caption) <= 680:
        raise ValueError("Preencha o título e a descrição para salvar.")
    vod = metadata.source.vod
    output = OUTPUT_DIR / vod.streamer_slug / f"{_clip_id(vod, metadata.source.clip_stem)}.mp4"
    if not output.resolve().is_relative_to(OUTPUT_DIR.resolve()):
        raise ValueError("O destino do clipe está fora da pasta de saída.")
    with FileLock(str(UPLOAD_LOCK), timeout=0):
        current = _previous_export(output)
        if current is None or current.render_id != metadata.render_id or current.clip_id != metadata.clip_id:
            raise ValueError("O clipe mudou. Atualize o painel antes de salvar o texto.")
        store = UploadStore()
        if any(record.clip_id == current.clip_id and record.streamer_slug == vod.streamer_slug
               and record.status not in {"review", "approved"} for record in store.records().values()):
            raise ValueError("O clipe já tem um envio ou decisão final registrada.")
        state = StateManager()
        with state.lock_vod(vod) as acquired:
            if not acquired:
                raise ValueError("O VOD está em uso.")
            stem = current.source.clip_stem
            path = RenderWork(streamer_slug=vod.streamer_slug, vod_id=vod.id, stem=stem).manifest()
            try:
                artifact = _artifact(path)
            except (OSError, ValueError):
                artifact = None
            if artifact:
                for clip in artifact.clips:
                    if clip.media_stem == stem:
                        clip.title, clip.caption = title, caption
                        _save(path, artifact)
                        index_cuts(state.database, path, artifact)
                        break
            updated = current.model_copy(update={"title": title, "caption": caption})
            _save(output.with_suffix(".json"), updated)
            with state.database.connect(write=True) as connection:
                index_export(connection, output, updated)
                connection.execute("UPDATE revision SET payload = ? WHERE clip_key = ? AND render_id = ?",
                                   (updated.model_dump_json(), f"{vod.streamer_slug}/{current.clip_id}", str(current.render_id)))


def revise_clip(request: RevisionRequest, config: AppConfig, channels: ChannelsConfig) -> int:
    from src.uploader.scheduler import UPLOAD_LOCK, UploadStore

    path = RenderWork(streamer_slug=request.streamer_slug, vod_id=request.vod_id, stem=request.stem).manifest()
    with FileLock(str(UPLOAD_LOCK), timeout=0):
        state = StateManager()
        artifact = _artifact(path)
        if artifact.editorial_version not in CURRENT_EDITORIAL_VERSIONS:
            raise ValueError("O corte pertence a uma versão antiga da curadoria.")
        clip_id = _clip_id(artifact.vod, request.stem)
        if any(record.clip_id == clip_id and record.streamer_slug == request.streamer_slug and record.status not in {"review", "approved"}
               for record in UploadStore().records().values()):
            raise ValueError("Este clipe já foi decidido na revisão.")
        with state.lock_vod(artifact.vod) as acquired:
            if not acquired:
                raise ValueError("O VOD está em uso.")
            artifact = _artifact(path)
            for index, clip in enumerate(artifact.clips):
                if clip.media_stem == request.stem:
                    _input(path, artifact, clip)
                    title = request.title.strip() if request.title is not None else clip.title
                    hook = clip.hook_phrase
                    if request.hook_phrase is not None:
                        transcript = _clip_transcript(path, artifact, clip)
                        opening = (opening_terms(transcript, request.adjustment.start_time, request.adjustment.end_time)
                                   if transcript else [])
                        hook = validate_opening_hook(clean_event_title(request.hook_phrase), opening, min_words=2).upper()
                    caption = clip.caption
                    if request.caption is not None:
                        caption = request.caption.strip()
                        if not re.search(r"(?:^|\s)#[\w]+", caption):
                            caption += " #CadimDeLive"
                    artifact.clips[index] = CuratedClip.model_validate({
                        **clip.model_dump(), "adjustment": request.adjustment.model_dump(),
                        "title": title, "hook_phrase": hook, "caption": caption,
                        "hook_is_manual": request.hook_phrase is not None or clip.hook_is_manual,
                        "speech_subtitles": request.speech_subtitles if request.speech_subtitles is not None else clip.speech_subtitles,
                    })
                    _save(path, artifact)
                    index_cuts(state.database, path, artifact)
                    break
            else:
                raise ValueError("O corte informado não está mais disponível.")
        return render_curated(config, channels, manifests={path}, only_stem=request.stem)


def _finish_export(output: Path, staging: Path, expected: str) -> CuratedExport | None:
    draft = staging / "clip.json"
    try:
        payload = CuratedExport.model_validate_json(draft.read_bytes())
    except FileNotFoundError:
        return None
    if payload.clip_id != expected or payload.media_path != f"{output.parent.name}/{output.name}":
        raise ValueError("A revisão pendente não corresponde ao destino.")
    staged = staging / "clip.mp4"
    if staged.is_file():
        if not payload.matches_media(staged):
            raise ValueError("O arquivo da revisão pendente diverge do manifesto.")
        replace_file(staged, output)
    if not payload.matches_media(output):
        raise ValueError("A mídia da revisão pendente não está disponível.")
    replace_file(draft, output.with_suffix(".json"))
    for leftover in staging.glob(".clip.json.*.tmp"):
        leftover.unlink(missing_ok=True)
    staging.rmdir()
    return payload


def _export(path: Path, artifact: CuratedVod, clip: CuratedClip, channel: ChannelConfig | None,
            tools: MediaTools, detector: FacecamDetector, config: AppConfig,
            on_progress: ProgressCallback, window: CurationWindow | None = None, *,
            database: CanonicalState, manual_revision: bool = False) -> CuratedExport | None:
    vod = artifact.vod
    credit = _streamer_credit(vod, channel)
    clip_id = _clip_id(vod, clip.media_stem)
    parent = OUTPUT_DIR / vod.streamer_slug
    if not parent.resolve().is_relative_to(OUTPUT_DIR.resolve()):
        raise ValueError("A pasta do streamer deve ficar dentro de output.")
    output = parent / f"{clip_id}.mp4"
    staging = parent / f".{clip_id}.pending"
    if staging.is_symlink() or staging.is_junction():
        raise ValueError("A revisão pendente deve estar dentro da pasta de saída.")
    vod_key = f"{vod.platform}/{vod.id}"
    cut_key = candidate_key(vod_key, artifact.editorial_version, artifact.snapshot,
                            clip.editorial_candidate_id or clip.media_stem)
    identity = profile_identity(channel, vod.streamer_slug)
    box, decided, needs_box = _layout(clip, channel, identity)
    raw_start, raw_end = clip.raw_window
    start = clip.adjustment.start_time if clip.adjustment else clip.start_time
    end = clip.adjustment.end_time if clip.adjustment else clip.end_time
    speech_subtitles = config.editing.speech_subtitles if clip.speech_subtitles is None else clip.speech_subtitles
    transcript = _clip_transcript(path, artifact, clip)
    caption_digest = (sha256(transcript.model_dump_json().encode()).hexdigest()
                      if speech_subtitles and transcript is not None else None)

    def recipe_for(region: FacecamBox | None) -> str:
        return sha256(repr((RENDER_VERSION, clip.model_dump(exclude={"editorial_candidate_id"}), credit, region.model_dump() if region else None,
                            config.brand.model_dump(), config.runtime.notebook_eco_mode,
                            config.runtime.hardware_video, speech_subtitles, caption_digest)).encode()).hexdigest()

    previous = _previous_export(output)
    if previous:
        with database.connect(write=True) as connection:
            index_export(connection, output, previous,
                         cut_key=cut_key if previous.editorial_version == artifact.editorial_version else None)
    if (staging / "clip.json").is_file():
        if previous:
            from src.uploader.scheduler import RESERVED, UploadStore

            if any(record.clip_id == clip_id and record.streamer_slug == vod.streamer_slug and record.status in RESERVED
                   for record in UploadStore().records().values()):
                return None
        recovered = _finish_export(output, staging, clip_id)
        if recovered:
            with database.connect(write=True) as connection:
                index_export(connection, output, recovered,
                             cut_key=cut_key if recovered.editorial_version == artifact.editorial_version else None)
            logger.info("Renderização | {} | revisão pronta recuperada do disco.", clip_id)
            if recovered.recipe == recipe_for(recovered.facecam):
                return recovered
            previous = recovered
    needs_hook = needs_community_hook(clip)
    if previous and (previous.render_version != RENDER_VERSION or needs_hook):
        from src.uploader.scheduler import RESERVED, UploadStore

        statuses = {record.status for record in UploadStore().records().values()
                    if record.clip_id == clip_id and record.streamer_slug == vod.streamer_slug}
        # A versão 8 tinha legendas gravadas. Reexportá-la exige nova aprovação;
        # versões que podem já estar no Studio continuam protegidas.
        editable = {"review", "approved"} if manual_revision else {"review"}
        if statuses & RESERVED or ((needs_hook or previous.render_version != 8) and statuses - editable):
            return None
    if needs_hook:
        hook = clean_event_title(clip.hook_phrase)
        if not hook or hook.casefold() in {"destaque da comunidade", "o destaque escolhido pela comunidade"}:
            hook = community_title_hook(clip.title)
        clip = clip.model_copy(update={"hook_phrase": hook})
    if not decided and previous is not None and previous.recipe == recipe_for(previous.facecam):
        box, decided = previous.facecam, True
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
        if retained_input(artifact, clip, source.name) is None:
            keep_revision_source(artifact, clip, source, clip_id=clip_id, transcript=transcript,
                                 facecam=previous.facecam, subtitles=previous.speech_subtitles,
                                 destinations=config.publishing.platforms)
        return None
    info = inspect_source(tools, source)
    if abs(info.duration - (raw_end - raw_start)) > 2.1:
        raise RenderError("A duração do corte bruto diverge do intervalo salvo na curadoria.")
    alignment = previous.source.audio_alignment if previous and (
        previous.source.raw_start_seconds, previous.source.raw_end_seconds, previous.source.media_file
    ) == (raw_start, raw_end, source.name) else None
    if alignment is None or not alignment.matches(artifact.snapshot, stat.st_size, stat.st_mtime_ns):
        alignment = measure_alignment(tools, source, TEMP_DIR / vod.streamer_slug / vod.id, artifact.snapshot,
                                      raw_start, info.duration, window)
    origin = raw_start + (alignment.shift_seconds if alignment else 0.)
    if alignment and alignment.shift_seconds:
        logger.info("Edição | {} | início real do bruto ajustado em {:+.3f}s pelo áudio",
                    clip_id, alignment.shift_seconds)
    if clip.raw_start is not None or clip.adjustment or alignment:
        if start < origin - .08:
            raise RenderError("O início solicitado não está no bruto local. Escolha um início posterior ou baixe o trecho novamente.")
        start, end = max(start, origin), min(end, origin + info.duration)
        if end - start < 1 or (clip.adjustment is None and end + .08 < clip.reaction_end):
            raise RenderError("O bruto local não contém o intervalo solicitado.")
    eco = config.runtime.notebook_eco_mode
    if box is None and not decided:
        hint = read_facecam(identity)
        box = detector.detect(source, start - origin, min(info.duration, end - origin), eco_mode=eco, hint=hint)
        if box:
            lock_facecam(identity, box)
            recipe = recipe_for(box)
            fingerprint = sha256(repr((recipe, stat.st_size, stat.st_mtime_ns)).encode()).hexdigest()
    if needs_box and box is None:
        raise RenderError("O streamer está em split fixo. Configure a região da webcam para exportar.")
    logger.info("Edição | {} | layout {}", clip_id, "webcam acima / gameplay abaixo" if box else "cena inteira")
    if clip.raw_start is not None or clip.adjustment or alignment:
        info = info.model_copy(update={"duration": end - start})
    if speech_subtitles and transcript is None:
        logger.warning("Edição | {} | legenda de fala indisponível para este intervalo.", clip_id)
    retained = keep_revision_source(artifact, clip, source, clip_id=clip_id, transcript=transcript,
                                    facecam=box, subtitles=speech_subtitles, destinations=config.publishing.platforms)
    parent.mkdir(parents=True, exist_ok=True)
    render_id, timestamp = uuid4(), datetime.now(UTC)
    staging.mkdir(exist_ok=True)
    staged = staging / "clip.mp4"
    staged.unlink(missing_ok=True)
    with TemporaryDirectory(prefix=".curado-", dir=parent) as scratch:
        rendered = Path(scratch) / "clip.mp4"
        media = render_cut(tools, source, rendered, info, facecam=box, brand=config.brand,
                           streamer=credit, hook=clip.hook_phrase, title=clip.title,
                           render_id=render_id, rendered_at=timestamp, eco=eco, on_progress=on_progress,
                           hardware=config.runtime.hardware_video, window=window, source_offset=start - origin,
                           subject_x=clip.vision.subject_x if clip.vision else None,
                           transcript=transcript if speech_subtitles else None, transcript_start=start)
        if speech_subtitles and transcript is not None and not media.caption_events:
            logger.info("Edição | {} | nenhuma fala legendável no intervalo final.", clip_id)
        replace_file(rendered, staged)
    stat = staged.stat()
    payload = CuratedExport(
            clip_id=clip_id, source=CuratedSource(vod=vod, start_seconds=start, end_seconds=end, media_file=source.name,
                                                raw_start_seconds=raw_start, raw_end_seconds=raw_end,
                                                audio_alignment=alignment),
            requires_manual_approval=artifact.editorial_version in MULTIMODAL_VERSIONS,
            adjustment=clip.adjustment,
            title=clip.title, hook_phrase=clip.hook_phrase, caption=clip.caption, duration_seconds=media.duration,
            viral_score=clip.viral_score, channel_url=str(channel.url) if channel else None,
            phase=clip.phase, event_summary=clip.event_summary, community_clip=clip.community_clip, features=clip.features,
            media_path=f"{vod.streamer_slug}/{output.name}", render_id=render_id, rendered_at=timestamp,
            media=media, facecam=box, fingerprint=fingerprint, recipe=recipe, render_version=RENDER_VERSION,
            editorial_version=artifact.editorial_version,
            speech_subtitles=speech_subtitles, subtitle_origin=transcript.origin if media.caption_events and transcript else None,
            file_size=stat.st_size, file_modified_ns=stat.st_mtime_ns,
    )
    _save(staged.with_suffix(".json"), payload)
    _finish_export(output, staging, clip_id)
    with database.connect(write=True) as connection:
        index_export(connection, output, payload, cut_key=cut_key)
        key = f"{vod.streamer_slug}/{clip_id}"
        database.save_artifact(connection, f"{key}/{render_id}", "revision_source", retained,
                               vod_key=vod_key, clip_key=key, render_id=str(render_id))
    return payload


def render_curated(config: AppConfig, channels: ChannelsConfig, *, window: CurationWindow | None = None,
                   manifests: set[Path] | None = None, only_stem: str | None = None, recovery: bool = False,
                   only_pending: bool = False) -> int:
    round_ = start_export_round() if only_stem is None else read_export_round() if recovery else None
    run_id = current_run_id()
    jobs, failures = _jobs(manifests)
    if only_stem:
        jobs = [job for job in jobs if job[2] == only_stem]
        if not jobs:
            raise ValueError("Nenhum bruto deste clipe está disponível para edição.")
    completed: dict[Path, set[str]] = {}
    if only_pending:
        archive = EDITORIAL_ARCHIVE.resolve()
        roots = [OUTPUT_DIR.resolve(), *(folder for folder in archive.glob("*/output")
                                         if folder.is_dir() and folder.resolve().is_relative_to(archive))]
        pending = []
        for path, vod, stem in jobs:
            relative = Path(vod.streamer_slug) / f"{_clip_id(vod, stem)}.mp4"
            try:
                exists = any(_previous_export(root / relative) is not None for root in roots)
            except OSError as error:
                logger.warning("Renderização | {} | edição existente não pôde ser conferida: {}", stem, error)
                failures += 1
                continue
            if exists:
                completed.setdefault(path, set()).add(stem)
            else:
                pending.append((path, vod, stem))
        jobs = pending
        logger.info("Renderização | {} já editado(s) | {} aguardando edição", sum(map(len, completed.values())), len(jobs))
    if not jobs:
        _save(PROGRESS_FILE, ExportProgress(total=0, status="done", failures=failures, fraction=1.0, run_id=run_id))
        return int(bool(failures))
    tools = MediaTools.resolve(config.runtime.ffmpeg_location)
    sources = {}
    for channel in channels.channels:
        try:
            sources.setdefault(streamer_slug(channel), channel)
        except ValueError:
            continue
    state = StateManager()
    engine = JobEngine(state.database)
    with state.database.connect(write=True) as connection:
        for _, vod, stem in jobs:
            key = f"render/{vod.streamer_slug}/{_clip_id(vod, stem)}"
            engine.enqueue_in(connection, key, "render", "pending",
                              ExportProgress(total=len(jobs), title=stem, status="pending", run_id=run_id),
                              RenderWork(streamer_slug=vod.streamer_slug, vod_id=vod.id, stem=stem),
                              vod_key=state.database.upsert_vod(connection, vod))
    detector = FacecamDetector(offline=True)
    indexed: set[Path] = set()
    average_seconds = None
    try:
        for index, (path, _, stem) in enumerate(jobs, 1):
            title = stem
            lease: Lease | None = None
            heartbeat = ExitStack()
            failure = None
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
                    if path not in indexed:
                        index_cuts(state.database, path, artifact)
                        indexed.add(path)
                    vod_key = f"{artifact.vod.platform}/{artifact.vod.id}"
                    job_key = f"render/{artifact.vod.streamer_slug}/{_clip_id(artifact.vod, stem)}"
                    initial = ExportProgress(index=index, total=len(jobs), title=title, status="rendering", run_id=run_id)
                    with state.database.connect(write=True) as connection:
                        lease = engine.claim_in(connection, job_key, manual=not recovery)
                        if lease is None:
                            status_row = connection.execute(
                                "SELECT state FROM job_execution WHERE job_key=?", (job_key,),
                            ).fetchone()
                            failures += int(status_row != ("succeeded",))
                            continue
                        state.database.save_job(connection, job_key, "render", initial.status, initial, vod_key=vod_key,
                                                run_id=run_id or lease.token, updated_at=initial.updated_at.isoformat())
                    heartbeat.enter_context(engine.heartbeat(lease))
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
                                     config, paced_progress(report), window, database=state.database,
                                     manual_revision=only_stem is not None and not recovery)
                    if result:
                        elapsed = monotonic() - started
                        average_seconds = elapsed if average_seconds is None else .65 * average_seconds + .35 * elapsed
                        if round_ is not None:
                            round_.media_paths.append(result.media_path)
                            _save(PROGRESS_FILE.with_name("rodada_clipes.json"), round_)
                    rendered = completed.setdefault(path, set())
                    rendered.add(stem)
                    if (artifact.complete and path.resolve().is_relative_to(TEMP_DIR.resolve())
                        and config.editing.cleanup_processed_temp
                        and all(entry.media_stem in rendered and retained_input(
                            artifact, entry, artifact.downloaded.get(entry.media_stem, "")
                        ) is not None for entry in artifact.clips)):
                        try:
                            freed = clean_rendered_vod(path.parent, root=TEMP_DIR)
                            logger.info("Renderização | {} | {} bytes temporários liberados", artifact.vod.id, freed)
                        except (OSError, ValueError) as error:
                            logger.warning("Renderização | exportações prontas; limpeza pendente: {}", error)
                status = "exported" if result else "existing"
                logger.info("Renderização | {} | {}", title,
                            f"{result.media_path} · {result.media.encoder}" if result else "já atualizado")
            except (OSError, ValueError, RenderError, TimeoutError, WindowElapsed) as error:
                failures += 1
                status = "pending"
                failure = type(error).__name__
                logger.exception("Renderização | {} | pendente: {}", title, error)
            finally:
                heartbeat.close()
            progress = ExportProgress(index=index, total=len(jobs), title=title, status=status,
                                      failures=failures, fraction=1.0, run_id=run_id)
            if lease is not None:
                with state.database.connect(write=True) as connection:
                    if engine.finish_in(connection, lease, "retry_wait" if failure else "succeeded", failure=failure):
                        state.database.save_job(connection, lease.key, "render", status, progress, vod_key=vod_key,
                                                run_id=run_id or lease.token, updated_at=progress.updated_at.isoformat())
            _save(PROGRESS_FILE, progress)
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
