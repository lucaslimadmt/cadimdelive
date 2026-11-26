"""Consulta, seleção e encaminhamento dos itens de mídia do painel."""

from datetime import UTC, datetime
from html import escape

from filelock import Timeout
import streamlit as st

from src.crawler.collection import QueueItem
from src.crawler.inventory import MediaItem, SourceInventory, inspect_channels, newest_first
from src.intelligence.curator import active_editorial_version, clock_text
from src.ui.design import badge, empty
from src.ui.streamers import PLATFORMS, Streamer
from src.uploader.schedule import PUBLICATION_TIMEZONE
from src.utils.channel_identity import streamer_slug
from src.utils.config import Platform
from src.utils.config import EnvironmentConfig
from src.utils.state_manager import StateManager

SELECTED = "cadim-selected-media"
RESULTS = "cadim-inventory"
QUEUE = "cadim-collection-queue"
ROW_WIDTHS = [.4, 2.7, 2.5, 1.75]
TONES = {"AO VIVO": "green", "NOVO VOD": "blue", "PROCESSADO": ""}


def _set_choice(identity: str, widget: str) -> None:
    selected = set(st.session_state.get(SELECTED, ()))
    if st.session_state[widget]:
        selected.add(identity)
    else:
        selected.discard(identity)
    st.session_state[SELECTED] = selected


def _age(item: MediaItem) -> str:
    if item.started_at:
        date = item.started_at.astimezone(PUBLICATION_TIMEZONE)
        minutes = int((datetime.now(UTC) - item.started_at).total_seconds() // 60)
        if minutes < 1:
            relative = "agora"
        elif minutes < 60:
            relative = f"há {minutes} min"
        elif minutes < 1440:
            relative = f"há {minutes // 60} h"
        else:
            relative = f"há {minutes // 1440} d"
        return f"{date:%d/%m às %H:%M} · {relative}"
    if item.published_on:
        return f"{item.published_on:%d/%m/%Y}"
    return "Horário indisponível"


def _available(item: MediaItem) -> bool:
    return bool(item.duration_seconds and (item.kind == "vod" or (item.archive_url and item.archive_id)))


def vod_duration_label(item: MediaItem) -> str:
    if item.duration_seconds is None:
        return "Duração indisponível"
    hours, remainder = divmod(item.duration_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    duration = f"{hours}h {minutes:02d}min" if hours else f"{minutes}min {seconds:02d}s"
    return f"Tempo de live · {duration}" if item.kind == "live" else f"Duração · {duration}"


def show_content_tags(item: MediaItem) -> None:
    if item.category:
        st.caption(f"Categoria · {item.category}")
    if item.chapters:
        with st.popover(f"Capítulos ({len(item.chapters)})", key=f"chapters-{item.key}"):
            for chapter in item.chapters:
                label = f"{chapter.category} · " if chapter.category and chapter.category != chapter.title else ""
                st.text(f"{clock_text(chapter.start_time)}–{clock_text(chapter.end_time)} · {label}{chapter.title}")


def _render_item(item: MediaItem, processed: set[tuple[Platform, str]], force: bool, group: Streamer,
                 index: int) -> QueueItem | None:
    status = item.status(processed)
    repeat = status == "PROCESSADO"
    eligible = _available(item) and (not repeat or force)
    selected = st.session_state.get(SELECTED, set())
    if not eligible and item.key in selected:
        selected = selected - {item.key}
        st.session_state[SELECTED] = selected
    with st.container(key=f"cadim-row-{index}"):
        control, owner, source, condition = st.columns(ROW_WIDTHS)
        key = f"pick-{item.key}"
        if not eligible and st.session_state.get(key):
            st.session_state[key] = False
        checked = control.checkbox(
            f"Selecionar {item.title}", value=eligible and item.key in selected,
            key=key, disabled=not eligible, label_visibility="collapsed", on_change=_set_choice, args=(item.key, key),
        )
        owner.html(f'<p class="cadim-name">{escape(group.name)}</p>')
        owner.caption(item.title)
        source.html('<div class="cadim-badges">' + badge(PLATFORMS[item.platform]) + "</div>")
        source.caption(f"{item.id} · {_age(item)}")
        source.caption(vod_duration_label(item))
        with source:
            show_content_tags(item)
        condition.html(badge(status, TONES[status]))
        if repeat and item.kind == "live":
            condition.html(badge("AO VIVO", "green"))
        if not _available(item):
            condition.caption("Coleta indisponível desde o início.")
        elif repeat and force:
            condition.caption("Reprocessamento autorizado para seleção.")
        elif repeat:
            condition.caption("Bloqueado pelo histórico.")
    channel = group.channels[item.platform]
    return QueueItem(item=item, force=repeat, curation_mode=channel.curation_mode,
                     categories=channel.preferred_categories) if checked and eligible else None


def _handoff(items: list[QueueItem]) -> None:
    st.session_state[QUEUE] = items
    st.session_state["cadim-nav"] = "Gerar Clipes"


def show_dashboard(groups: list[Streamer], environment: EnvironmentConfig) -> None:
    st.header("Transmissões recentes")
    channels = [channel for group in groups for channel in group.channels.values() if channel.active]
    label = "Atualizar consulta" if RESULTS in st.session_state else "Consultar transmissões"
    if st.button(label, disabled=not channels, key="refresh-inventory"):
        with st.spinner("Consultando as plataformas dos canais ativos…"):
            st.session_state[RESULTS] = inspect_channels(channels)
    if not groups:
        empty("Nenhum streamer cadastrado. Adicione um na aba Streamers.")
        return
    try:
        processed = StateManager().processed_inventory(editorial_version=active_editorial_version(environment))
    except (OSError, ValueError, Timeout) as error:
        st.error(f"Não foi possível validar o histórico de VODs. {error}")
        return
    force = st.checkbox("Permitir selecionar itens já processados", key="cadim-force-media")
    results: dict[str, SourceInventory] = st.session_state.get(RESULTS, {})
    selected = []
    index = 0
    with st.container(border=True, key="dashboard-list"):
        with st.container(key="dashboard-head"):
            headings = st.columns(ROW_WIDTHS)
            for column, heading in zip(headings[1:], ("Streamer / Conteúdo", "Plataforma / Horário e duração", "Status"), strict=True):
                column.html(f'<p class="cadim-field">{heading}</p>')
        for group in groups:
            inventories = []
            notes = []
            for channel in group.channels.values():
                platform = PLATFORMS[channel.platform]
                if not channel.active:
                    notes.append(f"{platform} pausado")
                    continue
                try:
                    result = results.get(streamer_slug(channel))
                except ValueError:
                    notes.append(f"{platform} com URL inválida")
                    continue
                if result:
                    inventories.append(result)
                    notes.extend(f"{platform} · {message}" for message in result.errors)
                else:
                    notes.append(f"{platform} aguardando consulta")
            items = newest_first(item for result in inventories for item in result.items)
            if items:
                if choice := _render_item(items[0], processed, force, group, index):
                    selected.append(choice)
                index += 1
                if len(items) > 1:
                    with st.expander(f"Outras transmissões de {group.name}"):
                        for item in items[1:]:
                            if choice := _render_item(item, processed, force, group, index):
                                selected.append(choice)
                            index += 1
            else:
                with st.container(key=f"cadim-row-{index}"):
                    _, name, platforms, status = st.columns(ROW_WIDTHS)
                    name.html(f'<p class="cadim-name">{escape(group.name)}</p>')
                    platforms.caption(" · ".join(PLATFORMS[p] for p in group.channels))
                    if not group.active:
                        label = "Pausado"
                    elif any(result.errors for result in inventories):
                        label = "Consulta parcial" if any(not result.errors for result in inventories) else "Consulta indisponível"
                    elif inventories:
                        label = "Sem transmissão recente"
                    else:
                        label = "Aguardando consulta"
                    status.html(badge(label))
                index += 1
            for note in notes:
                st.caption(note)
    with st.container(border=True, key="dashboard-footer"):
        count_col, action_col = st.columns([1, 1], vertical_alignment="center")
        count = len(selected)
        count_col.markdown(f"**{count} {'selecionado' if count == 1 else 'selecionados'}**")
        action_col.button(
            "Continuar para Gerar Clipes", type="primary", width="stretch", disabled=not selected,
            on_click=_handoff, args=(selected,),
        )

