"""Entradas para garimpo e edição, com isolamento de falhas por VOD."""

from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256

import yaml
from filelock import FileLock, Timeout
from loguru import logger
from pydantic import BaseModel, TypeAdapter, ValidationError
from yt_dlp.utils import DownloadError

from src.crawler.collection import CollectionQueue, QueueItem, plan_for
from src.crawler.inventory import inspect_channels, newest_first
from src.crawler.models import Vod
from src.crawler.surgical_downloader import SegmentDownloadError, download_segment, vod_directory
from src.crawler.vod_finder import find_recent_vods
from src.editor.processing import run_stage_three as run_stage_three
from src.intelligence import ChatRateLimited, ChatUnavailable
from src.intelligence.chat_profiles import load_profile, mark_calibrated, save_profile
from src.intelligence.chat_radar import (
    ChatProfile,
    ChatSummary,
    ClipCandidate,
    calibrate_profile,
    detect_peaks,
    fallback_profile,
    summarize_chat,
)
from src.utils.atomic_files import atomic_write_text
from src.utils.channel_identity import streamer_slug
from src.utils.config import AppConfig, ChannelConfig, ChannelsConfig, EnvironmentConfig, read_yaml
from src.utils.canonical_state import CanonicalState
from src.utils.job_engine import JobEngine
from src.utils.paths import ROOT, STATE_DIR
from src.utils.performance import measure
from src.utils.progress import current_run_id
from src.utils.state_manager import ProcessedVod, StateManager

CANDIDATES = TypeAdapter(list[ClipCandidate])
LOCAL_ERRORS = (OSError, ValueError, Timeout)


@dataclass
class MiningStats:
    completed: int = 0
    deferred: int = 0
    segments: int = 0


def _prepare_profile(
    channel: ChannelConfig, slug: str, vods: list[Vod], *, reuse_summaries: bool, sample_limit: int,
) -> tuple[ChatProfile | None, dict[str, ChatSummary | ChatUnavailable], bool]:
    summaries: dict[str, ChatSummary | ChatUnavailable] = {}
    with FileLock(str(STATE_DIR / f"{slug}.calibration.lock"), timeout=0):
        current_channels = read_yaml(ROOT / "canais.yaml", ChannelsConfig)
        current = next((item for item in current_channels.active_channels if item.url == channel.url
                        and item.platform == channel.platform), None)
        if current is None:
            return None, {}, True
        profile = load_profile(slug)
        if profile is not None and profile.source != "fallback" and current.calibrated:
            logger.info("{} | perfil de chat disponível", channel.name)
            return profile, summaries, False

        samples: list[ChatSummary] = []
        blocked = False
        partial_messages = 0
        calibration_vods = vods[:sample_limit]
        for index, vod in enumerate(calibration_vods):
            try:
                if channel.platform == "kick":
                    logger.info("Kick | {} | lendo replay do VOD {} ({}/{})",
                                channel.name, vod.id, index + 1, len(calibration_vods))
                    summary = summarize_chat(vod, allow_partial=True)
                    if summary.interruption is not None:
                        partial_messages += summary.message_count
                        if summary.usable_for_calibration:
                            samples.append(summary)
                            logger.info("Kick | VOD {} | aproveitando {} janela(s) parciais da leitura",
                                        vod.id, len(summary.observed))
                        elif summary.message_count:
                            logger.warning("Kick | VOD {} | dados parciais abaixo do mínimo de calibração", vod.id)
                        if isinstance(summary.interruption, ChatRateLimited):
                            raise summary.interruption
                        if reuse_summaries:
                            summaries[vod.id] = summary.interruption
                        continue
                else:
                    summary = summarize_chat(vod)
            except ChatRateLimited as error:
                blocked = True
                logger.warning(
                    "{} | VOD {} | demais replays adiados: {} Aguarde alguns minutos antes de recalibrar"
                    " e reduza o lote se o limite persistir.",
                    channel.name, vod.id, error,
                )
                if reuse_summaries:
                    summaries.update((pending.id, error) for pending in vods[index:])
                break
            except ChatUnavailable as error:
                logger.warning("{} | calibração ignorou o VOD {}: {}", channel.name, vod.id, error)
                if reuse_summaries:
                    summaries[vod.id] = error
                continue
            samples.append(summary)
            if reuse_summaries:
                summaries[vod.id] = summary

        if not samples:
            if channel.platform == "kick" and blocked:
                if profile is None and partial_messages == 0:
                    profile = fallback_profile(slug)
                    save_profile(profile)
                    logger.warning("Kick | {} | perfil base provisório salvo após HTTP 429 sem dados", channel.name)
                if profile is not None:
                    if profile.source == "fallback":
                        if current.calibrated:
                            mark_calibrated(slug, calibrated=False)
                        logger.warning("Kick | {} | usando perfil provisório; calibração continua pendente", channel.name)
                    else:
                        logger.warning("Kick | {} | mantendo o perfil existente ({})", channel.name, profile.source)
                    return profile, summaries, True
            logger.warning("{} | calibração adiada: nenhuma amostra suficiente para calcular o perfil", channel.name)
            return None, summaries, True
        profile = calibrate_profile(slug, samples)
        save_profile(profile)
        pending_status = False
        try:
            mark_calibrated(slug)
        except (*LOCAL_ERRORS, yaml.YAMLError) as error:
            pending_status = True
            logger.warning("{} | perfil salvo, falha ao atualizar canais.yaml: {}", channel.name, error)
        logger.info(
            "{} | chat calibrado com {} VOD(s), {} janela(s){} | {:.1f} ± {:.1f} mensagens/{} s | pico a partir de {}",
            channel.name, len(samples), profile.sample_windows,
            " (inclui replay parcial)" if profile.source == "partial" else "",
            profile.mean_messages, profile.stddev_messages, profile.window_seconds, profile.peak_threshold,
        )
        return profile, summaries, pending_status


def _get_candidates(
    config: AppConfig, channel: ChannelConfig, vod: Vod, profile: ChatProfile,
    cached: ChatSummary | ChatUnavailable | None,
) -> list[ClipCandidate]:
    path = vod_directory(vod) / "plan.json"
    try:
        candidates = sorted(CANDIDATES.validate_json(path.read_bytes()), key=lambda item: item.start_seconds)
        valid_lengths = all(
            config.clips.min_duration_seconds - 1e-6
            <= candidate.end_seconds - candidate.start_seconds
            <= config.clips.max_duration_seconds + 1e-6
            and candidate.end_seconds <= vod.duration_seconds
            for candidate in candidates
        )
        disjoint = all(
            left.end_seconds <= right.start_seconds for left, right in zip(candidates, candidates[1:])
        )
        if 0 < len(candidates) <= channel.clips_quota and valid_lengths and disjoint:
            return candidates
    except FileNotFoundError:
        pass
    except ValidationError:
        logger.warning("{} | VOD {}: plano inválido, repetindo a análise", channel.name, vod.id)
    if isinstance(cached, ChatUnavailable):
        raise cached
    summary = cached if cached is not None and cached.window_seconds == profile.window_seconds else (
        summarize_chat(vod, profile.window_seconds)
    )
    candidates = detect_peaks(summary, profile, config.clips, channel.clips_quota)
    if candidates:
        atomic_write_text(path, CANDIDATES.dump_json(candidates, indent=2).decode("utf-8") + "\n")
    return candidates


def _mine_vods(
    config: AppConfig, channel: ChannelConfig, vods: list[Vod], profile: ChatProfile,
    summaries: dict[str, ChatSummary | ChatUnavailable], state: StateManager, stats: MiningStats,
) -> None:
    for vod in vods:
        try:
            with state.claim(vod) as claimed:
                if not claimed:
                    continue
                if vod.duration_seconds < config.clips.min_duration_seconds:
                    candidates = []
                else:
                    candidates = _get_candidates(config, channel, vod, profile, summaries.get(vod.id))
                downloaded = 0
                for candidate in candidates:
                    try:
                        segment = download_segment(vod, candidate, eco_mode=config.runtime.notebook_eco_mode)
                    except (SegmentDownloadError, OSError) as error:
                        logger.warning(
                            "{} | VOD {} | trecho de {:.1f}s pendente: {}",
                            channel.name, vod.id, candidate.start_seconds, error,
                        )
                    else:
                        downloaded += 1
                        logger.info("{} | VOD {} | {}", channel.name, vod.id, segment.media_file)
                if downloaded != len(candidates):
                    stats.deferred += 1
                    continue
                state.mark_completed(ProcessedVod(
                    vod=vod, outcome="downloaded" if downloaded else "no_peaks", clips_count=downloaded,
                ))
                stats.completed += 1
                stats.segments += downloaded
                logger.info("{} | VOD {} concluído com {} trecho(s)", channel.name, vod.id, downloaded)
        except ChatRateLimited as error:
            stats.deferred += 1
            logger.warning("{} | consultas restantes adiadas: {}", channel.name, error)
            return
        except (ChatUnavailable, *LOCAL_ERRORS) as error:
            stats.deferred += 1
            logger.warning("{} | VOD {} pendente: {}", channel.name, vod.id, error)


def run_stage_two(
    config: AppConfig, channels: ChannelsConfig, *, mine: bool
) -> MiningStats:
    stats = MiningStats()
    if not channels.active_channels:
        logger.info("Nenhum canal ativo em canais.yaml.")
        return stats
    state = StateManager() if mine else None
    seen: set[str] = set()
    for channel in channels.active_channels:
        try:
            slug = streamer_slug(channel)
            if slug in seen:
                logger.warning("{} | entrada duplicada em canais.yaml", channel.name)
                continue
            seen.add(slug)
            profile = load_profile(slug) if channel.calibrated else None
            summaries: dict[str, ChatSummary | ChatUnavailable] = {}
            if profile is None or profile.source == "fallback":
                limit = config.calibration.kick_vods_limit if channel.platform == "kick" else 10
                vods = find_recent_vods(channel) if mine else find_recent_vods(channel, limit=limit)
                profile, summaries, deferred = _prepare_profile(
                    channel, slug, vods, reuse_summaries=mine, sample_limit=limit,
                )
                if deferred:
                    stats.deferred += 1
            elif state is not None:
                vods = find_recent_vods(channel, state=state)
            else:
                logger.info("{} | perfil de chat disponível", channel.name)
                continue
            if state is not None and profile is not None:
                unprocessed = state.processed_ids(slug)
                pending = [vod for vod in vods if vod.id not in unprocessed]
                logger.info("{} | {} VOD(s) pendente(s) na lista recente", channel.name, len(pending))
                _mine_vods(config, channel, pending, profile, summaries, state, stats)
        except (DownloadError, ChatUnavailable, *LOCAL_ERRORS) as error:
            logger.warning("{} | canal adiado: {}", channel.name, error)
            stats.deferred += 1
    if mine:
        logger.info(
            "Garimpo | {} VOD(s) concluído(s) | {} trecho(s) | {} VOD(s) com falha nesta execução",
            stats.completed, stats.segments, stats.deferred,
        )
    return stats


class PipelineProgress(BaseModel):
    total: int
    status: str


def run_complete(
    config: AppConfig, channels: ChannelsConfig, environment: EnvironmentConfig, queue: CollectionQueue | None = None,
    *, recovery: bool = False,
) -> int:
    from src.curation import curate_queue, curation_job_key, queued_manifests
    from src.editor.curated_processing import render_curated
    from src.intelligence.curator import EDITORIAL_VERSION

    if not environment.multimodal:
        raise ValueError("Configure Gemini, Groq ou OpenRouter para executar a pipeline multimodal.")
    discovery_pending = False
    if queue is None:
        active = {streamer_slug(channel): channel for channel in channels.active_channels}
        processed = StateManager().processed_inventory(editorial_version=EDITORIAL_VERSION)
        items = []
        for slug, inventory in inspect_channels(channels.active_channels).items():
            if inventory.errors:
                discovery_pending = True
                for error in inventory.errors:
                    logger.warning("{} | descoberta parcial: {}", slug, error)
            channel = active[slug]
            for item in newest_first(inventory.items):
                if item.history_ids & processed:
                    continue
                snapshot = QueueItem(item=item, curation_mode=channel.curation_mode, categories=channel.preferred_categories)
                try:
                    plan_for(snapshot)
                except ValueError as error:
                    logger.info("{} | {} | origem descartada: {}", slug, item.id, error)
                    continue
                if snapshot.windows():
                    items.append(snapshot)
                    break
        if not items:
            logger.info("Pipeline | nenhuma transmissão nova disponível para curadoria.")
            return int(discovery_pending)
        queue = CollectionQueue(items=items)
    identity = tuple((curation_job_key(item), item.force) for item in queue.items)
    key = "pipeline/" + sha256(repr(identity).encode()).hexdigest()
    engine = JobEngine(CanonicalState())
    initial = PipelineProgress(total=len(queue.items), status="pending")
    run_id = current_run_id()
    with engine.database.connect(write=True) as connection:
        engine.enqueue_in(connection, key, "pipeline", initial.status, initial, queue)
        lease = engine.claim_in(connection, key, manual=not recovery, request=queue if not recovery else None)
        if lease is None:
            logger.info("Fila | pipeline já ativa ou aguardando horário de retomada.")
            return 1
        engine.database.save_job(connection, key, "pipeline", "running", initial.model_copy(update={"status": "running"}),
                                 updated_at=datetime.now(UTC).isoformat(), run_id=run_id or lease.token)
    logger.info("Pipeline multimodal | {} transmissão(ões) | destino: revisão manual", len(queue.items))
    pending = rendered_pending = 0
    with engine.heartbeat(lease), measure("lote local até revisão", key):
        try:
            options = {"recovery": True} if recovery else {}
            pending = curate_queue(queue, config, channels, environment, **options)
            manifests = queued_manifests(queue)
            rendered_pending = render_curated(config, channels, manifests=manifests, **options) if manifests else 0
        except (OSError, RuntimeError, ValueError) as error:
            logger.exception("Fila | pipeline interrompida ({})", type(error).__name__)
            pending = 1
        quota = engine.quota_deadline([curation_job_key(item) for item in queue.items]) if pending else None
        incomplete = bool(pending or rendered_pending or discovery_pending)
        status = "WAITING_QUOTA" if quota else "pending" if incomplete else "done"
        with engine.database.connect(write=True) as connection:
            outcome = "waiting_quota" if quota else "retry_wait" if incomplete else "succeeded"
            if engine.finish_in(connection, lease, outcome, retry_at=quota,
                                failure="stage_pending" if incomplete else None):
                engine.database.save_job(connection, key, "pipeline", status, initial.model_copy(update={"status": status}),
                                         updated_at=datetime.now(UTC).isoformat(), run_id=run_id or lease.token)
    logger.info("Pipeline | clipes disponíveis em Aprovação | pendências de curadoria={}, de edição={}", pending, rendered_pending)
    return int(bool(pending or rendered_pending or discovery_pending))


def resume_pending(config: AppConfig, channels: ChannelsConfig, environment: EnvironmentConfig) -> int:
    from src.curation import curate_queue, recover_saved_requests
    from src.editor.curated_processing import RenderWork, read_export_round, render_curated, start_export_round

    engine = JobEngine(CanonicalState())
    if attached := recover_saved_requests(engine):
        logger.info("Fila | {} trabalho(s) anterior(es) reencontrado(s) na seleção salva.", attached)
    failures = 0
    recovered = 0
    for job in engine.due("pipeline"):
        queue = CollectionQueue.model_validate_json(job.request)
        failures += run_complete(config, channels, environment, queue, recovery=True)
        recovered += 1
    remaining = engine.due("curation")
    if remaining:
        queue = CollectionQueue(items=[QueueItem.model_validate_json(job.request) for job in remaining])
        failures += curate_queue(queue, config, channels, environment, recovery=True)
        recovered += len(remaining)
    renders = engine.due("render")
    if renders:
        current_round = read_export_round()
        if current_round is None or current_round.run_id != current_run_id() or not recovered:
            start_export_round()
    for job in renders:
        work = RenderWork.model_validate_json(job.request)
        try:
            failures += render_curated(config, channels, manifests={work.manifest()}, only_stem=work.stem, recovery=True)
        except ValueError:
            with engine.database.connect(write=True) as connection:
                if lease := engine.claim_in(connection, job.key):
                    engine.finish_in(connection, lease, "failed", failure="source_missing")
            logger.warning("Fila | {} | revisão sem o arquivo de origem; confira o bruto.", job.key)
            failures += 1
        recovered += 1
    logger.info("Fila | {} tarefa(s) retomada(s) | {} pendência(s). Tarefas em espera mantêm o horário registrado.",
                recovered, failures)
    return int(bool(failures))
