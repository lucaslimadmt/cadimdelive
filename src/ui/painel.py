"""Painel de operação diária do Cadim de Live."""

from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from filelock import Timeout
import streamlit as st

from src.editor.curated_processing import CuratedExport, RevisionRequest, relative_adjustment, revision_media, save_clip_text
from src.editor.layout import VisualLayout
from src.intelligence.scoring import Feedback
from src.ui.design import badge, empty, header
from src.ui.curation import show_queue
from src.ui.exports import exported_at, show_exports
from src.ui.gallery import show_gallery
from src.ui.inventory import show_dashboard
from src.ui.jobs import REVIEW_ACTION, continue_publications, runner, schedule_priority, show_jobs
from src.ui.settings import show_settings
from src.ui.streamers import group_streamers, show_streamers
from src.uploader.publication import UploadError, description_for
from src.uploader.schedule import PUBLICATION_TIMEZONE, same_day_slot, schedule_slots
from src.uploader.scheduler import (
    DESTINATIONS, RECOVERABLE, Destination, ReadyClip, UploadRecord, UploadStore, ready_clips, sync_clip_thumbnail,
)
from src.uploader.telegram_review import load_review_state
from src.utils.atomic_files import atomic_write_text
from src.utils.paths import STATE_DIR
from src.utils.config import AppConfig, ConfigurationError, load_configuration

PAGES = ("Dashboard", "Streamers", "Gerar Clipes", "Aprovação", "Agendados", "Publicados", "Galeria", "Configurações")
NAV = "cadim-nav"
DESTINATION_NAMES = {"youtube": "YouTube", "tiktok": "TikTok"}
STATUSES = {
    "review": ("Aguardando OK", "amber"), "approved": ("Aprovado", "blue"),
    "scheduled": ("Agendado", "green"), "discarded": ("Descartado", ""),
    "published": ("Publicado", "green"), "uploading": ("Envio a conferir", "amber"),
    "uncertain": ("Sem confirmação", "amber"),
    "copyright_review": ("Privado · Revisar direitos", "amber"),
}


def _preview(clip: ReadyClip) -> None:
    st.video(str(clip.media))
    st.code(description_for(clip, platform="tiktok"), language=None, wrap_lines=True)


def _generation() -> None:
    st.header("Gerar Clipes")
    left, right = st.columns([1, 1], gap="medium")
    with left, st.container(border=True, key="vod-card"):
        st.subheader("VODs Selecionados")
        show_queue()
    with right, st.container(border=True, key="generated-card"):
        st.subheader("Clipes Gerados")
        show_exports()
        show_jobs("generation")


def _review_status(record: UploadRecord | None) -> tuple[str, str]:
    return STATUSES[record.status] if record else STATUSES["review"]


def _clip_revision(metadata: CuratedExport, *, disabled: bool) -> None:
    source = metadata.source
    if source.raw_start_seconds is None or source.raw_end_seconds is None:
        return
    vod = source.vod
    raw = revision_media(source)
    if raw is None:
        return
    key = metadata.clip_id
    prior = metadata.adjustment.layout if metadata.adjustment else None
    modes = ("inherit", "split_webcam", "full_cam_irl")
    labels = {"inherit": "Usar cadastro / automático", "split_webcam": "Webcam + gameplay", "full_cam_irl": "IRL / cena inteira"}
    with st.expander("Ajustar este clipe"):
        if st.checkbox("Visualizar vídeo bruto", key=f"raw-{key}"):
            st.video(str(raw))
        mode = st.selectbox("Layout deste clipe", modes, index=modes.index(prior.layout_mode) if prior else 0,
                            format_func=labels.__getitem__, key=f"layout-{key}", disabled=disabled)
        duration = source.end_seconds - source.start_seconds
        first, last = source.editable_window
        minimum = first - source.start_seconds
        maximum = last - source.start_seconds
        prefix = f"revision-{key}-{metadata.render_id}"
        offset_key, duration_key = f"{prefix}-offset", f"{prefix}-duration"
        if offset_key not in st.session_state:
            st.session_state[offset_key] = 0.0
            st.session_state[duration_key] = duration

        def adjust(start_delta: float = 0, end_delta: float = 0) -> None:
            offset = st.session_state[offset_key]
            end = offset + st.session_state[duration_key]
            offset = max(minimum, offset + start_delta)
            st.session_state[offset_key] = offset
            st.session_state[duration_key] = max(1.0, min(maximum, end + end_delta) - offset)

        st.caption(f"Duração atual: {duration:.1f}s".replace(".", ","))
        buttons = st.columns(3)
        for column, label, args in zip(buttons, ("-5s início", "+5s fim", "+15s fim"),
                                       ((-5, 0), (0, 5), (0, 15)), strict=True):
            column.button(label, key=f"{prefix}-{label}", disabled=disabled, on_click=adjust, args=args)
        a, b = st.columns(2)

        def clamp_duration() -> None:
            allowed = maximum - st.session_state[offset_key]
            st.session_state[duration_key] = min(allowed, st.session_state[duration_key])

        offset = a.number_input("Início do corte (s)", min_value=minimum, max_value=maximum - 1,
                                step=.1, format="%.1f", key=offset_key, disabled=disabled, on_change=clamp_duration)
        final_duration = b.number_input("Duração final (s)", min_value=1.0,
                                        max_value=max(1.0, maximum - offset), step=.1, format="%.1f",
                                        key=duration_key, disabled=disabled)
        hook = st.text_input("Gancho", value=metadata.hook_phrase, key=f"{prefix}-hook", max_chars=88,
                             disabled=disabled, help="Gancho manual de 2 a 10 palavras.")
        speech_subtitles = st.checkbox("Legendas de fala", value=metadata.speech_subtitles, key=f"{prefix}-speech",
                                       disabled=disabled, help="Aparecem em faixa própria e usam a transcrição salva.")
        region = None
        if mode == "split_webcam":
            box = prior.facecam() if prior else metadata.facecam
            top, left, bottom, right = ((box.y, box.x, box.y + box.height, box.x + box.width) if box
                                         else (0.05, 0.70, 0.35, 0.98))
            columns = st.columns(4)
            region = tuple(column.number_input(label, 0, 1000, min(1000, round(value * 1000)), step=5,
                                               disabled=disabled, key=f"{prefix}-{label}")
                           for column, label, value in zip(columns, ("Topo", "Esquerda", "Base", "Direita"),
                                                           (top, left, bottom, right), strict=True))
        if st.button("Renderizar só este clipe", key=f"{prefix}-submit", disabled=disabled):
            try:
                layout = None if mode == "inherit" else VisualLayout(layout_mode=mode, webcam_box=region)
                adjustment = relative_adjustment(source, offset, final_duration).model_copy(update={"layout": layout})
                request = RevisionRequest(streamer_slug=vod.streamer_slug, vod_id=vod.id, stem=source.clip_stem,
                                          adjustment=adjustment,
                                          hook_phrase=hook if hook != metadata.hook_phrase else None,
                                          speech_subtitles=speech_subtitles)
                path = STATE_DIR / "filas" / f"revisao-{uuid4().hex}.json"
                atomic_write_text(path, request.model_dump_json())
                runner().start(REVIEW_ACTION, str(path))
                st.session_state["job_was_running"] = True
            except (OSError, RuntimeError, ValueError) as error:
                st.error(str(error))
            else:
                st.rerun()


def _clip_text(metadata: CuratedExport, *, disabled: bool) -> None:
    with st.expander("Editar título e descrição"):
        with st.form(f"copy-{metadata.clip_id}-{metadata.render_id}"):
            title = st.text_input("Título do acontecimento", value=metadata.title, max_chars=140, disabled=disabled)
            caption = st.text_area("Descrição da postagem", value=metadata.caption, max_chars=680, disabled=disabled)
            submitted = st.form_submit_button("Salvar texto", disabled=disabled)
        if submitted:
            try:
                save_clip_text(metadata, title, caption)
            except (OSError, ValueError, Timeout) as error:
                st.error(str(error))
            else:
                st.session_state["saved_notice"] = "Título e descrição salvos."
                st.rerun()


def _streamer_name(clip: ReadyClip) -> str:
    return clip.publication_name or clip.metadata.source.vod.channel or clip.metadata.source.vod.streamer_slug


def _clip_section(clip: ReadyClip, records: dict[str, UploadRecord], telegram_ids: set[str], now: datetime) -> str:
    related = [records.get(clip.record(platform, "review").key) for platform in DESTINATIONS]
    statuses = {record.status for record in related if record and not clip.approval_stale(record)}
    if "scheduled" in statuses:
        return "Agendados"
    if "published" in statuses:
        return "Publicados"
    if statuses == {"discarded"}:
        return "Rejeitados"
    if clip.metadata.clip_id in telegram_ids:
        return "Enviados ao Telegram"
    if exported_at(clip) > now - timedelta(days=1):
        return "Vídeos editados"
    if statuses & (RECOVERABLE | {"approved", "copyright_review"}):
        return "Pendências anteriores"
    return ""


def _approval(config: AppConfig, page: str = "Aprovação") -> None:
    st.header(page)
    try:
        store = UploadStore()
        records = store.records()
    except (OSError, ValueError, Timeout) as error:
        st.error(f"Não foi possível carregar a fila. {error}")
        return
    telegram_ids = set()
    if page == "Aprovação":
        try:
            telegram_ids = {delivery.clip_id for delivery in load_review_state().deliveries.values()}
        except (OSError, ValueError):
            st.warning("Histórico do Telegram indisponível. Os clipes editados continuam disponíveis.")
    clips = list(ready_clips())
    now = datetime.now(PUBLICATION_TIMEZONE)
    sections = {}
    for index, clip in enumerate(clips):
        section = _clip_section(clip, records, telegram_ids, now)
        sections.setdefault(section, []).append((index, clip))
    selected_sections = ("Enviados ao Telegram", "Vídeos editados", "Pendências anteriores", "Rejeitados") if page == "Aprovação" else (page,)
    local = {(clip.metadata.source.vod.streamer_slug, clip.metadata.clip_id) for clip in clips}
    archived_status = {"Agendados": "scheduled", "Publicados": "published"}.get(page)
    archived = [record for record in records.values()
                if record.status == archived_status and (record.streamer_slug, record.clip_id) not in local]
    names = {record.streamer_slug: record.streamer_slug for record in archived}
    names.update({clip.metadata.source.vod.streamer_slug: _streamer_name(clip) for clip in clips})
    options = ({_streamer_name(clip) for section in selected_sections for _, clip in sections.get(section, [])}
               | {names[record.streamer_slug] for record in archived})
    streamer = st.selectbox("Streamer", [None, *sorted(options, key=str.casefold)], key=f"filter-{page}",
                            format_func=lambda name: name or "Todos os streamers")
    running = runner().status()[1]
    if running and page == "Aprovação":
        st.caption("Há uma tarefa em andamento. Você pode revisar outros clipes enquanto ela termina.")
    platforms = config.publishing.platforms
    next_slots = {platform: same_day_slot(config.schedule, {r.slot for r in records.values() if r.platform == platform and r.slot}, now)
                  for platform in platforms}
    with st.expander("Controles de publicação"):
        show_jobs("publishing")
    recovery_cards: set[str] = set()
    for section in selected_sections:
        visible = [(index, clip) for index, clip in sections.get(section, [])
                   if streamer is None or _streamer_name(clip) == streamer]
        if section == "Rejeitados":
            _rejected_clips(store, visible, running=running)
            continue
        if section == "Pendências anteriores" and not visible:
            continue
        if section != page:
            st.subheader(section)
        if section == "Vídeos editados":
            st.caption("Últimas 24 horas. Os arquivos continuam na Galeria.")
        if not visible and not (section == page and archived):
            empty("Nenhum clipe nesta lista.")
        state = {"Agendados": "scheduled", "Publicados": "published"}.get(section)

        def order(item: tuple[int, ReadyClip]) -> datetime:
            clip = item[1]
            dates = [record.slot or record.updated_at for platform in DESTINATIONS
                     if (record := records.get(clip.record(platform, "review").key)) and record.status == state]
            return min(dates) if dates else exported_at(clip)

        visible.sort(key=order, reverse=section != "Agendados")
        _review_cards(config, store, records, visible, next_slots, recovery_cards, running=running)
    if archived:
        rows = [{"Clipe": record.title, "Streamer": names[record.streamer_slug],
                 "Plataforma": DESTINATION_NAMES[record.platform],
                 "Horário": record.slot.astimezone(PUBLICATION_TIMEZONE).strftime("%d/%m %H:%M") if record.slot else ""}
                for record in archived if streamer is None or names[record.streamer_slug] == streamer]
        if rows:
            st.dataframe(rows, hide_index=True)
    if page == "Agendados":
        _publication_grid(config, records, streamer, names)
    statuses = {"scheduled"} if page == "Agendados" else RECOVERABLE if page == "Aprovação" else set()
    conference = {key: record for key, record in records.items()
                  if record.status in statuses and (streamer is None or names.get(record.streamer_slug) == streamer)}
    _reconcile(store, conference, recovery_cards, running=running)


def _review_cards(config: AppConfig, store: UploadStore, records: dict[str, UploadRecord],
                  clips: list[tuple[int, ReadyClip]], next_slots: dict[Destination, datetime | None],
                  recovery_cards: set[str], *, running: bool) -> None:
    platforms = config.publishing.platforms
    for index, clip in clips:
        related = [records.get(clip.record(platform, "review").key) for platform in DESTINATIONS]
        badges = []
        for platform, record in zip(DESTINATIONS, related, strict=True):
            if platform not in platforms and not record:
                continue
            label, tone = _review_status(None if clip.approval_stale(record) else record)
            if record and record.status == "approved" and not clip.approval_stale(record):
                label = "Reserva" if record.queue == "estoque_reserva" else "Na fila"
            if record and record.status == "scheduled" and record.slot:
                label += " · " + record.slot.astimezone(PUBLICATION_TIMEZONE).strftime("%d/%m %H:%M")
            if record and record.thumbnail_status == "pending":
                label += " · Miniatura pendente"
            elif record and record.thumbnail_status == "applied":
                label += " · Miniatura aplicada"
            badges.append(badge(f"{DESTINATION_NAMES[platform]} · {label}", tone))
        with st.container(border=True, key=f"approval-card-{index}"):
            st.subheader(clip.metadata.title)
            st.caption(clip.metadata.source.vod.channel)
            st.caption(f"Título para publicação · {clip.publication_title}")
            if badges:
                st.html('<div class="cadim-badges">' + "".join(badges) + "</div>")
            for record in related:
                if record and record.provider == "buffer" and record.remote_id and record.status in RECOVERABLE | {"scheduled", "published"}:
                    _refresh_buffer_card(store, record, running=running)
                if record and record.status in RECOVERABLE:
                    recovery_cards.add(record.key)
                    _transfer_recovery(store, record, running=running, location="card")
                elif record and record.status in {"scheduled", "published", "copyright_review"} and record.can_verify_youtube:
                    if record.status == "copyright_review":
                        st.caption("Confira os avisos de direitos autorais no Studio. Agende pelo Studio após concluir a revisão.")
                        st.link_button("Abrir revisão no YouTube Studio", _studio_url(record), key=f"copyright-{record.key}")
                    _refresh_youtube_card(store, record, running=running)
                    if record.thumbnail_status == "pending":
                        _thumbnail_button(store, record, clip, config, running=running)
            with st.expander("Prévia do clipe"):
                if st.checkbox("Carregar vídeo", key=f"preview-{index}"):
                    _preview(clip)
            if isinstance(clip.metadata, CuratedExport):
                if source := getattr(clip.metadata, "community_clip", None):
                    st.caption(source.label)
                    st.link_button("Abrir clipe original", str(source.url), key=f"community-{index}")
                if clip.metadata.event_summary:
                    st.caption(clip.metadata.event_summary)
                if all(record is None or record.status in {"review", "approved"} for record in related):
                    _clip_text(clip.metadata, disabled=running)
                    _clip_revision(clip.metadata, disabled=running)
            pending = [platform for platform, record in zip(DESTINATIONS, related, strict=True)
                       if platform in platforms and (record is None or record.status == "review" or clip.approval_stale(record))]
            retry_platforms = [
                platform
                for platform, record in zip(DESTINATIONS, related, strict=True)
                if platform in platforms and record and record.status == "approved" and record.queue == "prioridade"
                and not clip.approval_stale(record)
            ]
            discardable = any(platform in platforms and (record is None or record.status in {"review", "approved"})
                              for platform, record in zip(DESTINATIONS, related, strict=True))
            if not (pending or retry_platforms or discardable):
                continue
            observation = st.text_area("Observação / Motivo da avaliação", key=f"feedback-{index}",
                                       max_chars=1500, disabled=not (pending or discardable))
            priority, reserve, discard = st.columns(3)
            approve = priority.button("Aprovar e agendar", key=f"priority-{index}", type="primary",
                                      disabled=not pending, width="stretch")
            approve_reserve = reserve.button("Aprovar (Guardar na Reserva)", key=f"reserve-{index}",
                                              disabled=not pending, width="stretch")
            reject = discard.button("Rejeitar", key=f"reject-{index}", disabled=not discardable,
                                    width="stretch")
            if retry_platforms:
                retry = st.button(
                    "Agendar clipe aprovado",
                    key=f"retry-priority-{index}",
                )
            else:
                retry = False
            times = [f"{DESTINATION_NAMES[platform]} · {next_slots[platform]:%d/%m às %H:%M}"
                     for platform in platforms if platform in pending + retry_platforms and next_slots[platform]]
            if times:
                st.caption("Próxima vaga hoje · " + " · ".join(times))
            elif pending or retry_platforms:
                st.caption("Sem vaga hoje na janela de publicação.")
            if retry:
                try:
                    started = schedule_priority(clip.metadata.clip_id, runner())
                except (OSError, RuntimeError) as error:
                    st.warning(str(error))
                else:
                    if not started:
                        st.session_state["saved_notice"] = "Clipe na fila. O agendamento começa quando a tarefa atual liberar."
                    st.rerun()
            if approve or approve_reserve or reject:
                try:
                    feedback = Feedback(
                        clip_id=clip.metadata.clip_id, approved=not reject, observation=observation.strip(),
                        title=clip.metadata.title[:140], phase=getattr(clip.metadata, "phase", ""),
                        features=getattr(clip.metadata, "features", None),
                    )
                    store.review_clip(clip, list(DESTINATIONS) if reject else pending,
                                      "discarded" if reject else "approved",
                                      queue="estoque_reserva" if approve_reserve else "prioridade", feedback=feedback)
                    notice = "Clipe rejeitado." if reject else "Clipe guardado na reserva." if approve_reserve else "Clipe aprovado e colocado na fila."
                    if approve:
                        try:
                            if not schedule_priority(clip.metadata.clip_id, runner()):
                                notice = "Aprovação salva. O agendamento começa quando a tarefa atual liberar."
                        except (OSError, RuntimeError) as error:
                            notice = f"Prioridade salva na fila. O agendamento ainda está pendente. {error}"
                    st.session_state["saved_notice"] = notice
                except (OSError, ValueError, Timeout) as error:
                    st.error(f"Não foi possível atualizar a fila. {error}")
                else:
                    st.rerun()


def _rejected_clips(store: UploadStore, clips: list[tuple[int, ReadyClip]], *, running: bool) -> None:
    if not clips:
        return
    with st.expander(f"Rejeitados ({len(clips)})"):
        for _, clip in sorted(clips, key=lambda item: exported_at(item[1]), reverse=True):
            label, action = st.columns([3, 2])
            label.write(clip.metadata.title)
            if action.button("Restaurar clipe", key=f"restore-{clip.metadata.clip_id}", disabled=running):
                try:
                    store.restore_clip(clip)
                except (OSError, ValueError, Timeout) as error:
                    st.error(str(error))
                else:
                    st.session_state["saved_notice"] = "Clipe restaurado para revisão."
                    st.rerun()


def _publication_grid(config: AppConfig, records: dict[str, UploadRecord], streamer: str | None,
                      names: dict[str, str]) -> None:
    platforms = config.publishing.platforms
    with st.expander("Agenda de publicação"):
        day = st.date_input("Data · São Paulo", value=datetime.now(PUBLICATION_TIMEZONE).date())
        occupied = {(item.slot.astimezone(PUBLICATION_TIMEZONE), item.platform): item
                    for item in records.values() if item.slot and
                    item.slot.astimezone(PUBLICATION_TIMEZONE).date() == day}
        if not platforms and not occupied:
            st.caption("Nenhuma plataforma habilitada.")
        else:
            slots = sorted(set(schedule_slots(config.schedule, day)) | {slot for slot, _ in occupied})
            rows = []
            for slot in slots:
                row = {"Horário": slot.strftime("%H:%M")}
                for platform in DESTINATIONS:
                    if item := occupied.get((slot, platform)):
                        row[DESTINATION_NAMES[platform]] = (f"{_review_status(item)[0]} · {item.title}"
                                                            if streamer is None or names.get(item.streamer_slug) == streamer
                                                            else "Ocupado")
                    elif platform in platforms:
                        compatible = platform != "tiktok" or slot.minute % 5 == 0
                        row[DESTINATION_NAMES[platform]] = "Livre" if compatible else "—"
                rows.append(row)
            st.dataframe(rows, hide_index=True)

def _studio_url(record: UploadRecord) -> str:
    if record.platform == "youtube":
        if record.remote_id:
            return f"https://studio.youtube.com/video/{quote(record.remote_id, safe='')}/edit"
        return "https://studio.youtube.com/"
    if record.provider == "buffer":
        return "https://publish.buffer.com/"
    return "https://www.tiktok.com/tiktokstudio"


def _refresh_youtube_card(store: UploadStore, record: UploadRecord, *, running: bool) -> None:
    key = f"refresh-youtube-{record.key}-{record.updated_at.isoformat()}"
    checked = False
    if not record.remote_channel_id:
        checked = st.checkbox("A conta vinculada é a mesma usada para enviar este vídeo.",
                              key=f"{key}-channel", disabled=running)
    if st.button("Verificar no YouTube", key=key,
                 disabled=running or not (record.remote_channel_id or checked)):
        try:
            with st.spinner("Consultando este vídeo no YouTube…"):
                st.session_state["saved_notice"] = store.refresh_youtube_attempt(record, studio_checked=checked)
        except (OSError, ValueError, Timeout, UploadError) as error:
            st.warning(str(error))
        else:
            st.rerun()
    if record.status == "scheduled" and record.can_verify_youtube and record.remote_channel_id:
        _transfer_recovery(store, record, running=running, location="card")


def _refresh_buffer_card(store: UploadStore, record: UploadRecord, *, running: bool) -> None:
    key = f"refresh-buffer-{record.key}-{record.updated_at.isoformat()}"
    if st.button("Verificar no Buffer", key=key, disabled=running):
        try:
            st.session_state["saved_notice"] = store.refresh_buffer_attempt(record)
        except (OSError, ValueError, Timeout, UploadError) as error:
            st.warning(str(error))
        else:
            st.rerun()


def _thumbnail_button(store: UploadStore, record: UploadRecord, clip: ReadyClip, config: AppConfig, *,
                      running: bool) -> None:
    if st.button("Sincronizar miniatura", key=f"thumbnail-{record.key}-{record.remote_id}", disabled=running):
        try:
            with st.spinner("Conferindo o processamento e a miniatura…"):
                applied = sync_clip_thumbnail(store, record, clip, config)
        except (OSError, ValueError, Timeout, UploadError) as error:
            st.warning(str(error))
        else:
            if applied:
                st.session_state["saved_notice"] = "Miniatura aplicada ao vídeo no YouTube."
                st.rerun()
            st.info("O YouTube ainda está processando o vídeo. A miniatura continua pendente.")


def _transfer_recovery(store: UploadStore, record: UploadRecord, *, running: bool, location: str) -> None:
    platform = DESTINATION_NAMES[record.platform]
    key = f"recover-{location}-{record.key}-{record.updated_at.isoformat()}"
    verified = bool(record.can_verify_youtube and record.remote_channel_id)
    checked = False
    if verified:
        st.caption(f"{platform} · o Cadim confere o envio anterior antes de liberar a fila.")
    else:
        if location == "card":
            target = "Buffer" if record.provider == "buffer" else platform
            st.link_button(f"Conferir envio no {target}", _studio_url(record), key=f"{key}-open")
        confirmed_on = "Buffer e no TikTok" if record.provider == "buffer" else platform
        checked = st.checkbox(
            f"Conferi no {confirmed_on} que o envio anterior foi removido ou está privado e sem horário.",
            key=f"{key}-checked", disabled=running,
        )
    if st.button(f"Autorizar novo envio · {platform}", key=key, disabled=running or not (verified or checked)):
        try:
            with st.spinner("Conferindo o envio anterior…"):
                store.recover_transfer(record, studio_checked=checked)
        except (OSError, ValueError, Timeout, UploadError) as error:
            st.warning(str(error))
            if verified:
                st.link_button(f"Conferir envio no {platform}", _studio_url(record), key=f"{key}-open")
        else:
            next_step = ("Use Agendar para processar a reserva." if record.queue == "estoque_reserva"
                         else "Clique em Agendar clipe aprovado.")
            st.session_state["saved_notice"] = f"{platform} voltou para a fila com a aprovação anterior. {next_step}"
            st.rerun()


def _reconcile(store: UploadStore, options: dict[str, UploadRecord], recovery_cards: set[str], *,
               running: bool) -> None:
    if not options:
        return
    with st.expander("Conferência no Studio"):
        key = st.selectbox("Envio para conferir", list(options), index=None,
                           format_func=lambda key: f"{options[key].title} · {DESTINATION_NAMES[options[key].platform]}")
        if key is None:
            return
        record = options[key]
        st.link_button(f"Abrir {DESTINATION_NAMES[record.platform]}", _studio_url(record), key=f"studio-{key}")
        verified = st.checkbox("Conferi este clipe diretamente na plataforma", key=f"verified-{key}", disabled=running)
        actions = ("published",) if record.status == "scheduled" else ("scheduled", "published")
        labels = {"scheduled": "Confirmar agendamento", "published": "Marcar como publicado"}
        for action in actions:
            if st.button(labels[action], disabled=not verified, key=f"{key}-{action}"):
                try:
                    store.review_action(key, action)
                except (OSError, ValueError, Timeout) as error:
                    st.error(str(error))
                else:
                    st.session_state["saved_notice"] = "Fila atualizada."
                    st.rerun()
        if record.status in RECOVERABLE:
            if key in recovery_cards:
                st.caption("O botão Autorizar novo envio está no card deste clipe.")
            else:
                _transfer_recovery(store, record, running=running, location="conference")


def main() -> None:
    st.set_page_config(page_title="Cadim de Live", layout="wide")
    try:
        config, channels, env = load_configuration()
    except ConfigurationError as error:
        st.error(str(error))
        return

    header(config.brand.brand_name, config.brand.handle)
    st.session_state.setdefault(NAV, PAGES[0])
    if target := st.session_state.pop("cadim-next-page", None):
        st.session_state[NAV] = target
    page = st.segmented_control("Navegação principal", PAGES, required=True,
                                label_visibility="collapsed", key=NAV, width="stretch", wrap=True)
    if notice := st.session_state.pop("saved_notice", None):
        st.success(notice)
    continue_publications()
    if page == "Configurações":
        show_settings(config, env)
    elif page in {"Aprovação", "Agendados", "Publicados"}:
        _approval(config, page)
    elif page == "Galeria":
        show_gallery()
    else:
        groups = group_streamers(channels)
        if page == "Streamers":
            show_streamers(config, groups)
        elif page == "Gerar Clipes":
            _generation()
        else:
            show_dashboard(groups, env)


if __name__ == "__main__":
    main()
