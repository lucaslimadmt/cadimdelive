"""Fila de curadoria, progresso por VOD e edição do gancho."""

from html import escape
from datetime import UTC, datetime
from uuid import uuid4

import streamlit as st

from src.crawler.collection import CollectionQueue, QueueItem
from src.curation import CurationProgress, MULTIMODAL_STEPS, STEPS, STEP_LABELS, local_cut, read_curated, read_progress, save_hook
from src.intelligence.curator import clock_text
from src.ui.design import badge, empty
from src.ui.inventory import QUEUE, show_content_tags
from src.ui.jobs import CURATE_ACTION, PIPELINE_ACTION, RENDER_ACTION, RESUME_ACTION, runner
from src.ui.streamers import PLATFORMS
from src.utils.atomic_files import atomic_write_text
from src.utils.paths import STATE_DIR
from src.utils.config import category_terms
from src.utils.progress import progress_label


def visible_progress(progress: CurationProgress | None, action: str, run_id: str | None,
                     *, running: bool) -> CurationProgress | None:
    if progress and run_id and action in {CURATE_ACTION, PIPELINE_ACTION, RENDER_ACTION, RESUME_ACTION} and progress.run_id != run_id:
        if progress.status not in {"done", "sem_bons_momentos"} or (running and action in {CURATE_ACTION, PIPELINE_ACTION, RESUME_ACTION}):
            return None
    return progress


def _launch(items: list[QueueItem]) -> None:
    queue = CollectionQueue(items=items)
    path = STATE_DIR / "filas" / f"{uuid4().hex}.json"
    atomic_write_text(path, queue.model_dump_json())
    runner().start(CURATE_ACTION, str(path))
    st.rerun(scope="app")


@st.fragment(run_every=1)
def show_queue() -> None:
    selected: list[QueueItem] = st.session_state.get(QUEUE, [])
    if not selected:
        empty("Selecione as transmissões no Dashboard.")
        return
    job = runner()
    action, running, _, run_id = job.execution()
    switched = st.session_state.pop("curation-switch-full", None)
    if switched:
        st.session_state[f"scope-{switched}"] = "full"
    start_job = st.button(CURATE_ACTION, type="primary", disabled=running, width="stretch")
    configured = []
    for snapshot in selected:
        item = snapshot.item
        st.html(f'<p class="cadim-name">{escape(item.title)}</p>')
        mode = f"Live · início até {clock_text(item.duration_seconds or 0)}" if item.kind == "live" else "VOD finalizado"
        label = f"{PLATFORMS[item.platform]} · {mode} · {item.archive_id or item.id}"
        if snapshot.force:
            label += " · Reprocessamento autorizado"
        st.caption(label)
        show_content_tags(item)
        # Retém as opções do item quando o usuário muda de aba e volta.
        mode_key, terms_key = f"scope-{item.key}", f"categories-{item.key}"
        prior_mode, prior_terms = st.session_state.get("curation-filters", {}).get(
            item.key, (snapshot.curation_mode, snapshot.categories),
        )
        default_index = None if switched == item.key else int(prior_mode == "filtered")
        choice = st.selectbox("Modo de curadoria", ("full", "filtered"), index=default_index,
                              format_func=lambda value: "Live completa" if value == "full" else "Filtrar categorias",
                              key=mode_key, disabled=running)
        terms = prior_terms
        if choice == "filtered":
            terms = category_terms(st.text_input("Categorias para esta execução", ", ".join(prior_terms),
                                                 key=terms_key, disabled=running))
        st.session_state.setdefault("curation-filters", {})[item.key] = (choice, terms)
        snapshot = snapshot.model_copy(update={"curation_mode": choice, "categories": terms})
        configured.append(snapshot)
        if choice == "filtered":
            windows = snapshot.windows()
            if windows:
                st.caption(f"{len(windows)} intervalo(s) · {clock_text(sum(end - start for start, end in windows))}")
            elif not running:
                st.warning("Nenhum capítulo ou categoria corresponde ao filtro.")
                if st.button("Rodar este item em Live completa", key=f"full-{item.key}"):
                    try:
                        st.session_state["curation-switch-full"] = item.key
                        _launch([snapshot.model_copy(update={"curation_mode": "full"})])
                    except (OSError, RuntimeError, ValueError) as error:
                        st.error(str(error))
        try:
            progress, artifact = read_progress(snapshot), read_curated(snapshot)
        except OSError:
            st.warning("Não foi possível ler os arquivos desta curadoria.")
            continue
        progress = visible_progress(progress, action, run_id, running=running)
        completed = progress.completed if progress else 0
        active = bool(action in {CURATE_ACTION, PIPELINE_ACTION, RESUME_ACTION} and running and progress and progress.status == "running")
        labels = MULTIMODAL_STEPS if progress and progress.step else STEPS
        stage = (len(labels) if progress.status in {"done", "sem_bons_momentos"} else progress.step - 1) if progress and progress.step else completed
        st.html('<div class="cadim-steps">' + "".join(
            badge(f"{step} ✓" if index < stage else step, "green" if index < stage
                  else "blue" if active and index == stage else "")
            for index, step in enumerate(labels)
        ) + "</div>")
        if active and progress.step:
            elapsed = (datetime.now(UTC) - progress.updated_at).total_seconds()
            remaining = max(0, (progress.eta_seconds or 0) - elapsed)
            eta = f"ETA ~{clock_text(remaining)}" if remaining > 1 else "Estimativa em atualização"
            detail = " · ".join(part for part in (progress.detail, eta) if part)
            st.progress(progress.fraction, text=progress_label(
                f"{progress.step}/6 · {labels[progress.step - 1]}", progress.fraction, detail,
            ))
        elif active and completed < len(STEP_LABELS):
            st.progress(progress.fraction, text=progress_label(STEP_LABELS[completed], progress.fraction, progress.detail))
        elif running and action in {CURATE_ACTION, PIPELINE_ACTION, RESUME_ACTION} and not progress:
            st.progress(0.0, text=progress_label("Aguardando na fila", 0.0))
        elif progress and progress.status in {"done", "sem_bons_momentos"}:
            st.progress(1.0, text=progress_label("Curadoria concluída", 1.0, progress.message))
        elif progress and progress.message:
            if progress.status in {"pending", "analise_incompleta", "WAITING_QUOTA"}:
                if not running:
                    st.warning(progress.message)
                else:
                    st.caption("Aguardando o encerramento do lote.")
            else:
                st.caption(progress.message)
        elif progress and progress.status == "running" and not active:
            st.caption("Execução interrompida. Use Retomar pendências quando a fila liberar.")
        if not artifact:
            continue
        for clip in artifact.clips:
            duration = clip.end_time - clip.start_time
            # Um painel já aberto pode manter o modelo anterior durante a recarga do Streamlit.
            source = getattr(clip, "community_clip", None)
            with st.expander(f"Comunidade · {clip.title}" if source else clip.title):
                kind = source.label if source else f"Curadoria Cadim · nota {clip.viral_score:g}/100"
                st.caption(f"{clip.start_hms} → {clip.end_hms} · {duration:.1f}s · {kind}")
                if source:
                    st.link_button("Abrir clipe original", str(source.url), key=f"source-{item.key}-{clip.media_stem}")
                st.write(clip.reason)
                st.markdown("**Descrição sugerida para postagem**")
                st.text(clip.caption)
                filename = artifact.downloaded.get(clip.media_stem)
                status = "Aguardando download"
                if filename:
                    media = local_cut(snapshot, filename)
                    status = "Corte baixado" if media else "Bruto ausente no disco"
                    if media and st.checkbox("Assistir ao corte bruto", key=f"raw-{item.key}-{clip.media_stem}"):
                        st.video(str(media), start_time=int(clip.start_time - clip.raw_window[0]))
                st.caption(status)
                with st.form(f"hook-{item.key}-{clip.media_stem}"):
                    hook = st.text_input("Gancho dos primeiros 4 segundos", value=clip.hook_phrase,
                                         max_chars=88 if clip.vision else 64, disabled=running,
                                         help="Gancho manual de 2 a 10 palavras.")
                    if st.form_submit_button("Salvar gancho", disabled=running):
                        try:
                            save_hook(snapshot, clip.media_stem, hook)
                        except (OSError, ValueError) as error:
                            st.error(str(error))
                        else:
                            st.success("Gancho salvo.")
    if start_job:
        try:
            _launch(configured)
        except (OSError, RuntimeError, ValueError) as error:
            st.error(str(error))
