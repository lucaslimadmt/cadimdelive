"""Processamento retomável dos pares de mídia e metadados vindos do garimpo."""

import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from loguru import logger
from pydantic import BaseModel, ValidationError

from src.crawler.surgical_downloader import SegmentMetadata
from src.editor.vertical_renderer import RenderError, RenderResult, VerticalRenderer
from src.intelligence.chief_editor import ChiefEditor, EditDecision, EditorialError, EditorialResult, valid_duration
from src.intelligence.transcriber import Transcript, Transcriber, TranscriptionError
from src.utils.atomic_files import atomic_write_text
from src.utils.channel_identity import streamer_slug
from src.utils.config import AppConfig, ChannelsConfig, EnvironmentConfig
from src.utils.media_state import index_export
from src.utils.paths import OUTPUT_DIR, TEMP_DIR
from src.utils.state_manager import StateManager

RAW_SIDECAR = re.compile(r"trecho-\d+-\d+\.json$")


class EditCheckpoint(BaseModel):
    size: int
    modified_ns: int
    transcript: Transcript
    decision_context: str = ""
    result: EditorialResult | None = None


class FinalClip(EditDecision):
    clip_id: str
    source: SegmentMetadata
    editor_model: str
    render: RenderResult


@dataclass
class EditStats:
    exported: int = 0
    rejected: int = 0
    deferred: int = 0
    existing: int = 0


def _save_model(path: Path, model: BaseModel) -> None:
    atomic_write_text(path, model.model_dump_json(indent=2) + "\n")


def _metadata(sidecar: Path) -> SegmentMetadata:
    metadata = SegmentMetadata.model_validate_json(sidecar.read_bytes())
    expected = (metadata.vod.streamer_slug, metadata.vod.id, Path(metadata.media_file).stem)
    actual = (sidecar.parent.parent.name, sidecar.parent.name, sidecar.stem)
    source = sidecar.with_name(metadata.media_file)
    if (
        expected != actual
        or not sidecar.resolve().is_relative_to(TEMP_DIR.resolve())
        or source.resolve().parent != sidecar.parent.resolve()
    ):
        raise ValueError("O trecho e os metadados devem pertencer ao diretório bruto indicado.")
    return metadata


def _clip_paths(metadata: SegmentMetadata) -> tuple[Path, Path]:
    identity = f"{metadata.vod.streamer_slug}/{metadata.vod.id}/{Path(metadata.media_file).stem}"
    clip_id = "clip-" + sha256(identity.encode()).hexdigest()[:24]
    base = OUTPUT_DIR / metadata.vod.streamer_slug / clip_id
    return base.with_suffix(".mp4"), base.with_suffix(".json")


def _completed(output: Path, json_file: Path, source: SegmentMetadata) -> bool:
    try:
        final = FinalClip.model_validate_json(json_file.read_bytes())
        return (
            final.approved and final.clip_id == output.stem and final.source == source
            and output.is_file() and output.stat().st_size > 0
        )
    except (FileNotFoundError, ValidationError):
        return False


def _remove_raw(sidecar: Path, media: Path, checkpoint: Path, source: SegmentMetadata, state: StateManager) -> None:
    # Um VOD com um plano ativo ainda precisa dos arquivos brutos para retomar downloads parciais.
    if (sidecar.parent / "plan.json").is_file() and not state.is_processed(source.vod.streamer_slug, source.vod.id):
        return
    media.unlink(missing_ok=True)
    checkpoint.unlink(missing_ok=True)
    sidecar.unlink(missing_ok=True)


def _load_checkpoint(
    path: Path, media: Path, transcriber: Transcriber, duration: float, *, has_audio: bool,
) -> EditCheckpoint:
    stat = media.stat()
    try:
        saved = EditCheckpoint.model_validate_json(path.read_bytes())
        if (saved.size, saved.modified_ns) == (stat.st_size, stat.st_mtime_ns):
            return saved
    except (FileNotFoundError, ValidationError):
        pass
    transcript = transcriber.transcribe(media, duration) if has_audio else Transcript(language="und", segments=[])
    saved = EditCheckpoint(size=stat.st_size, modified_ns=stat.st_mtime_ns, transcript=transcript)
    _save_model(path, saved)
    return saved


def _topics(channels: ChannelsConfig) -> dict[str, str]:
    topics = {}
    for channel in channels.channels:
        if not channel.topic_filter:
            continue
        try:
            topics.setdefault(streamer_slug(channel), channel.topic_filter)
        except ValueError:
            logger.debug("{} | tema sem identidade de canal, ignorado na edição.", channel.name)
    return topics


def _cleanup_if_enabled(
    config: AppConfig, sidecar: Path, media: Path, checkpoint: Path, source: SegmentMetadata, state: StateManager,
) -> None:
    if config.editing.cleanup_processed_temp:
        try:
            _remove_raw(sidecar, media, checkpoint, source, state)
        except (OSError, ValueError, TimeoutError) as error:
            logger.warning("{} | clipe pronto, limpeza incompleta: {}", media.name, error)


def run_stage_three(config: AppConfig, channels: ChannelsConfig, environment: EnvironmentConfig) -> EditStats:
    stats = EditStats()
    sidecars = sorted(path for path in TEMP_DIR.glob("*/*/trecho-*.json") if RAW_SIDECAR.fullmatch(path.name))
    if not sidecars:
        logger.info("Edição | nenhum trecho bruto em temp.")
        return stats
    if config.clips.min_duration_seconds >= config.clips.max_duration_seconds:
        raise ValueError("A edição exige que a duração mínima seja menor que a máxima.")
    state = StateManager()
    topics = _topics(channels)
    transcriber = Transcriber(eco_mode=config.runtime.notebook_eco_mode)
    editor = ChiefEditor(environment)
    renderer: VerticalRenderer | None = None
    try:
        for sidecar in sidecars:
            try:
                metadata = _metadata(sidecar)
                with state.lock_vod(metadata.vod) as acquired:
                    if not acquired or not sidecar.is_file():
                        continue
                    metadata = _metadata(sidecar)
                    media = sidecar.with_name(metadata.media_file)
                    checkpoint = sidecar.with_suffix(".edit.json")
                    output, output_json = _clip_paths(metadata)
                    if _completed(output, output_json, metadata):
                        with state.database.connect(write=True) as connection:
                            index_export(connection, output, FinalClip.model_validate_json(output_json.read_bytes()))
                        stats.existing += 1
                        _cleanup_if_enabled(config, sidecar, media, checkpoint, metadata, state)
                        continue
                    if not media.is_file():
                        raise FileNotFoundError(f"Mídia bruta ausente: {media.name}")
                    if renderer is None:
                        renderer = VerticalRenderer(config)
                    source = renderer.inspect(media)
                    saved = _load_checkpoint(
                        checkpoint, media, transcriber, source.duration, has_audio=bool(source.audio_codec),
                    )
                    topic = topics.get(metadata.vod.streamer_slug)
                    context = sha256(repr((
                        config.clips.model_dump(), config.brand.model_dump(), topic,
                        metadata.vod.channel, metadata.vod.title,
                    )).encode()).hexdigest()
                    result = saved.result if saved.decision_context == context else None
                    if result is None or (result.decision.approved and not valid_duration(
                        result.decision.start_offset, result.decision.end_offset, source.duration, config.clips,
                    )):
                        result = editor.decide(saved.transcript, metadata, config, duration=source.duration, topic=topic)
                        saved.result = result
                        saved.decision_context = context
                        _save_model(checkpoint, saved)
                    if not result.decision.approved:
                        stats.rejected += 1
                        logger.info("{} | {} | descartado pelo editor", metadata.vod.channel, media.name)
                        continue

                    output.parent.mkdir(parents=True, exist_ok=True)
                    with TemporaryDirectory(prefix=".render-", dir=output.parent) as temporary:
                        rendered = Path(temporary) / "clip.mp4"
                        info = renderer.render(media, rendered, result.decision, source)
                        payload = FinalClip(
                            **result.decision.model_dump(), clip_id=output.stem, source=metadata,
                            editor_model=result.editor_model, render=info,
                        )
                        rendered.replace(output)
                        _save_model(output_json, payload)
                    with state.database.connect(write=True) as connection:
                        index_export(connection, output, payload)
                    stats.exported += 1
                    logger.info("{} | {} | {:.2f}s | {}", metadata.vod.channel, output.name,
                                info.media.duration, "facecam" if info.facecam else "fundo desfocado")
                    _cleanup_if_enabled(config, sidecar, media, checkpoint, metadata, state)
            except FileNotFoundError as error:
                if sidecar.is_file():
                    stats.deferred += 1
                    logger.warning("{} | edição pendente: {}", sidecar.name, error)
            except (EditorialError, RenderError, TranscriptionError, OSError, ValueError) as error:
                stats.deferred += 1
                logger.warning("{} | edição pendente: {}", sidecar.name, error)
    finally:
        if renderer is not None:
            renderer.close()
    logger.info("Edição | {} exportado(s) | {} já pronto(s) | {} descartado(s) | {} pendente(s)",
                stats.exported, stats.existing, stats.rejected, stats.deferred)
    return stats
