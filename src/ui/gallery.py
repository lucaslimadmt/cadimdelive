"""Galeria dos clipes locais, incluindo exportações arquivadas."""

from hashlib import sha256
from itertools import chain
from pathlib import Path
from uuid import UUID

import streamlit as st

from src.editor.curated_processing import CuratedExport
from src.ui.design import empty
from src.ui.exports import exported_at, group_by_streamer, show_clip_preview
from src.ui.streamers import PLATFORMS
from src.uploader.schedule import PUBLICATION_TIMEZONE
from src.uploader.scheduler import ReadyClip, ready_clips
from src.utils.editorial_cleanup import EDITORIAL_ARCHIVE
from src.utils.paths import OUTPUT_DIR

PAGE_SIZE = 12


def gallery_clips(output: Path = OUTPUT_DIR, archive: Path = EDITORIAL_ARCHIVE) -> list[ReadyClip]:
    root = archive.resolve()
    archived = [folder for folder in sorted(root.glob("*/output"), reverse=True)
                if folder.is_dir() and folder.resolve().is_relative_to(root)]
    clips: dict[tuple[str, str, UUID | None], ReadyClip] = {}
    for clip in chain.from_iterable(ready_clips(folder) for folder in (output, *archived)):
        metadata = clip.metadata
        revision = metadata.render_id if isinstance(metadata, CuratedExport) else None
        clips.setdefault((metadata.source.vod.streamer_slug, metadata.clip_id, revision), clip)
    return sorted(clips.values(), key=exported_at, reverse=True)


@st.dialog("Prévia do clipe", width="medium")
def _preview(clip: ReadyClip) -> None:
    show_clip_preview(clip)


def show_gallery() -> None:
    st.header("Galeria")
    clips = gallery_clips()
    if not clips:
        empty("Nenhum clipe salvo na galeria.")
        return
    groups = dict(group_by_streamer(clips))
    left, right = st.columns(2)
    with left:
        streamer = st.selectbox("Streamer", [None, *groups], key="gallery-streamer",
                                format_func=lambda value: value if value is not None else "Todos os streamers")
    with right:
        query = st.text_input("Buscar pelo título", key="gallery-query").strip().casefold()
    visible = [clip for clip in (groups[streamer] if streamer else clips) if query in clip.metadata.title.casefold()]
    if not visible:
        empty("Nenhum clipe corresponde à busca.")
        return
    st.caption(f"{len(visible)} {'clipe' if len(visible) == 1 else 'clipes'}")
    pages = (len(visible) + PAGE_SIZE - 1) // PAGE_SIZE
    page = (st.selectbox("Página", range(1, pages + 1), key="gallery-page") if pages > 1 else 1) - 1
    active = OUTPUT_DIR.resolve()
    for name, group in group_by_streamer(visible[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]):
        st.subheader(name)
        for offset in range(0, len(group), 3):
            for column, clip in zip(st.columns(3), group[offset:offset + 3]):
                platform = PLATFORMS[clip.metadata.source.vod.platform]
                day = exported_at(clip).astimezone(PUBLICATION_TIMEZONE).strftime("%d/%m/%Y")
                archived = " · Arquivado" if not clip.media.is_relative_to(active) else ""
                key = sha256(str(clip.media).encode()).hexdigest()[:20]
                with column, st.container(border=True, key=f"gallery-clip-{key}"):
                    st.text(clip.metadata.title)
                    st.caption(f"{platform} · {day}{archived}")
                    if st.button("Assistir", key=f"gallery-play-{key}", width="stretch"):
                        _preview(clip)
