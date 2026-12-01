"""Ação de renderização offline e prévia dos MP4 gerados."""

import os
import re
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

import streamlit as st

from src.editor.curated_processing import CuratedExport, ExportRound, read_export_progress, read_export_round
from src.intelligence.curator import clock_text
from src.ui.design import empty
from src.ui.jobs import CURATE_ACTION, LOG_FILE, PIPELINE_ACTION, RENDER_ACTION, RESUME_ACTION, REVIEW_ACTION, runner, save_selected_queue
from src.uploader.scheduler import ReadyClip, ready_clips
from src.uploader.publication import description_for
from src.utils.paths import LOGS_DIR, OUTPUT_DIR
from src.utils.progress import fraction, progress_label

GENERATION_ACTIONS = {CURATE_ACTION, PIPELINE_ACTION, RENDER_ACTION, RESUME_ACTION}
_LEGACY_OUTPUT = re.compile(r"\|\s+([\w-]+/[\w-]+\.mp4)\s+·\s+\w+\s*$")


def clip_path(clip: ReadyClip) -> str:
    return f"{clip.media.parent.name}/{clip.media.name}"


def exported_at(clip: ReadyClip) -> datetime:
    if isinstance(clip.metadata, CuratedExport):
        return clip.metadata.rendered_at
    try:
        return datetime.fromtimestamp(clip.media.stat().st_mtime, UTC)
    except OSError:
        return datetime.fromtimestamp(0, UTC)


@lru_cache(maxsize=4)
def legacy_export_round(logs: Path, _stamp: int) -> ExportRound | None:
    """Recupera a rodada concluída antes do registro de exportações existir."""
    try:
        paths = sorted(logs.glob("*.log"), key=lambda path: path.stat().st_mtime_ns, reverse=True)
        for path in paths:
            if not re.fullmatch(r"[a-f0-9]{32}", path.stem):
                continue
            with path.open(encoding="utf-8", errors="replace") as log:
                if log.readline().strip() not in GENERATION_ACTIONS | {"Editar (9:16)"}:
                    continue
                results = []
                for line in log:
                    if "Renderização |" in line and (match := _LEGACY_OUTPUT.search(line)):
                        results.append(match[1])
                return ExportRound(run_id=path.stem, media_paths=list(dict.fromkeys(results)))
    except OSError:
        pass
    return None


def current_export_clips(round_: ExportRound | None, *, action: str, running: bool,
                         run_id: str | None) -> list[ReadyClip]:
    if round_ is None or (running and action in GENERATION_ACTIONS and run_id != round_.run_id):
        return []
    members = set(round_.media_paths)
    return [clip for clip in ready_clips() if clip_path(clip) in members] if members else []


def group_by_streamer(clips: list[ReadyClip]) -> list[tuple[str, list[ReadyClip]]]:
    groups: dict[str, tuple[str, list[ReadyClip]]] = {}
    for clip in clips:
        name = clip.metadata.source.vod.channel.strip() or clip.media.parent.name
        groups.setdefault(name.casefold(), (name, []))[1].append(clip)
    return [groups[key] for key in sorted(groups)]


def show_clip_preview(clip: ReadyClip) -> None:
    metadata = clip.metadata
    st.video(str(clip.media))
    st.text(metadata.title)
    if source := getattr(metadata, "community_clip", None):
        st.caption(source.label)
    hook = metadata.hook_phrase if isinstance(metadata, CuratedExport) else metadata.hook_text
    if hook:
        st.caption(f"Gancho{' · 4 s' if isinstance(metadata, CuratedExport) else ''} · {hook}")
    st.caption("Descrição da postagem")
    st.code(description_for(clip, platform="tiktok"), language=None, wrap_lines=True)


@st.fragment(run_every=1)
def show_exports() -> None:
    job = runner()
    name, running, code, run_id = job.execution()
    if st.button(RENDER_ACTION, type="primary", disabled=running, width="stretch",
                 help="Edita apenas os cortes baixados que ainda não têm uma edição concluída."):
        try:
            path = save_selected_queue()
            job.start(RENDER_ACTION, "--somente-clipes-novos", *(("--fila-edicao", str(path)) if path else ()))
        except (OSError, RuntimeError) as error:
            st.error(str(error))
            name, running, code, run_id = job.execution()
        else:
            st.rerun(scope="app")
    if name in {RENDER_ACTION, PIPELINE_ACTION, RESUME_ACTION, REVIEW_ACTION}:
        saved = read_export_progress()
        progress = saved if saved and saved.run_id == run_id else None
        if running and (name not in {PIPELINE_ACTION, RESUME_ACTION} or progress):
            value, detail = 0.0, ""
            if progress and progress.total:
                advanced = progress.index - 1 + progress.fraction if progress.status == "rendering" else progress.index
                value = fraction(advanced, progress.total)
                detail = f"{progress.index}/{progress.total} · {progress.title}".rstrip(" ·")
                if progress.eta_seconds is not None:
                    elapsed = (datetime.now(UTC) - progress.updated_at).total_seconds()
                    remaining = max(0, progress.eta_seconds - elapsed)
                    detail += f" · ETA ~{clock_text(remaining)}" if remaining else " · Estimativa em atualização"
            st.progress(value, text=progress_label("Renderizando 9:16", value, detail))
        elif code == 0 and progress:
            if name == RENDER_ACTION and not progress.total:
                st.info("Nenhum corte novo aguarda edição.")
            else:
                st.progress(1.0, text=progress_label("Renderização concluída", 1.0))
    round_ = read_export_round()
    if round_ is None:
        try:
            stamp = LOG_FILE.stat().st_mtime_ns
        except OSError:
            stamp = 0
        round_ = legacy_export_round(LOGS_DIR, stamp)
    clips = current_export_clips(round_, action=name, running=running, run_id=run_id)
    if not clips:
        empty("Nenhum clipe novo nesta rodada. Consulte os anteriores na Galeria.")
    for streamer, group in group_by_streamer(clips):
        with st.expander(f"{streamer} · {len(group)} {'clipe' if len(group) == 1 else 'clipes'}", expanded=True):
            options = {clip_path(clip): clip for clip in group}
            selected = st.selectbox(f"Prévia de {streamer}", list(options), index=None,
                                    key=f"generated-preview-{streamer}-{round_.run_id}",
                                    format_func=lambda key: options[key].metadata.title)
            if selected:
                show_clip_preview(options[selected])
    if os.name == "nt" and st.button("Abrir pasta de saída"):
        try:
            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            os.startfile(OUTPUT_DIR)
        except OSError as error:
            st.error(f"Não foi possível abrir a pasta. {error}")
    with st.expander("Caminho da pasta de saída"):
        st.code(str(OUTPUT_DIR), language=None)
