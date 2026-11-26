"""Cadastro de streamers com fontes compatíveis com a lista legada."""

from dataclasses import dataclass
from io import BytesIO
from uuid import uuid4

from filelock import FileLock, Timeout
from PIL import Image, ImageDraw
import streamlit as st

from src.editor.facecam_profile import facecam_preview, lock_facecam, profile_identity, read_facecam
from src.intelligence.curator import MAX_CLIP_SECONDS, MIN_CLIP_SECONDS, current_rules
from src.ui.config_forms import save_yaml
from src.ui.voices import show_voice_profile
from src.utils.channel_identity import HOSTS, streamer_channel_groups, streamer_slug
from src.utils.config import (
    AppConfig, ChannelConfig, ChannelsConfig, FacecamRegion, Platform, StreamerPresentation, category_terms, read_yaml,
)
from src.utils.paths import ROOT, STATE_DIR

PLATFORMS: dict[Platform, str] = {"kick": "Kick", "youtube": "YouTube", "twitch": "Twitch"}
FRAMING = {"auto": "Automático", "facecam": "Priorizar facecam", "central": "Full-Cam IRL (tela cheia)"}


@dataclass
class Streamer:
    identity: str
    name: str
    channels: dict[Platform, ChannelConfig]

    @property
    def active(self) -> bool:
        return any(channel.active for channel in self.channels.values())


def group_streamers(channels: ChannelsConfig) -> list[Streamer]:
    return [Streamer(identity, next(iter(sources.values())).name, sources)
            for identity, sources in streamer_channel_groups(channels.channels).items()]


def _channel_url(platform: Platform, entry: str) -> str:
    value = entry.strip()
    if "://" in value:
        return value
    if value.startswith((HOSTS[platform] + "/", "www." + HOSTS[platform] + "/")):
        return "https://" + value
    if platform == "youtube":
        if len(value) == 24 and value.startswith("UC"):
            return f"https://www.youtube.com/channel/{value}"
        if value.startswith("channel/"):
            return f"https://www.youtube.com/{value}"
        return f"https://www.youtube.com/@{value.lstrip('@')}"
    return f"https://{HOSTS[platform]}/{value.lstrip('@')}"


def save_streamer(original: Streamer | None, replacement: list[ChannelConfig]) -> None:
    path = ROOT / "canais.yaml"
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with FileLock(str(STATE_DIR / "canais.lock"), timeout=5):
        channels = read_yaml(path, ChannelsConfig)
        current = None
        old_indexes = []
        if original is not None:
            current = next((group for group in group_streamers(channels) if group.identity == original.identity), None)
            if current is None or {
                p: c.model_dump(exclude={"calibrated"}) for p, c in current.channels.items()
            } != {p: c.model_dump(exclude={"calibrated"}) for p, c in original.channels.items()}:
                raise ValueError("O cadastro foi alterado. Recarregue o painel antes de salvar.")
            old_indexes = [i for i, channel in enumerate(channels.channels)
                           if any(channel is old for old in current.channels.values())]

        other = [channel for i, channel in enumerate(channels.channels) if i not in old_indexes]
        for index, channel in enumerate(replacement):
            slug = streamer_slug(channel)
            for registered in other:
                try:
                    registered_slug = streamer_slug(registered)
                except ValueError:
                    continue
                if slug == registered_slug:
                    raise ValueError(f"Este canal de {PLATFORMS[channel.platform]} já foi cadastrado.")
            if current and (prior := current.channels.get(channel.platform)):
                try:
                    same_source = streamer_slug(prior) == slug
                except ValueError:
                    same_source = False
                replacement[index] = channel.model_copy(update={"calibrated": prior.calibrated and same_source})
        at = min(old_indexes) if old_indexes else len(other)
        other[at:at] = replacement
        save_yaml(path, ChannelsConfig(channels=other))


def show_streamers(config: AppConfig, groups: list[Streamer]) -> None:
    st.header("Streamers")
    left, right = st.columns([.9, 2.1], gap="large")
    by_id = {group.identity: group for group in groups}
    with left, st.container(border=True, key="streamer-list"):
        st.subheader("Cadastros")
        selected = st.radio(
            "Streamer para editar", [*by_id, ""], label_visibility="collapsed",
            format_func=lambda key: by_id[key].name if key else "Novo streamer",
            key="streamer-editor-selection",
        )
    group = by_id.get(selected)
    sources = group.channels if group else {}
    framing = next((source.presentation for source in sources.values() if source.presentation), None)
    preferences = next((source for source in sources.values() if source.preferred_categories), None)
    publication_name = next((source.publication_name for source in sources.values() if source.publication_name), "")
    rules = current_rules(framing or config.clips)
    minimum, maximum = rules.min_duration_seconds, rules.max_duration_seconds
    identity = group.identity if group else "new"
    profile = None
    for source in sources.values():
        try:
            key = profile_identity(source, streamer_slug(source))
        except ValueError:
            continue
        if region := read_facecam(key):
            profile = (region, facecam_preview(key))
            break
    with right, st.container(border=True, key="streamer-form"):
        st.subheader("Editar streamer" if group else "Novo streamer")
        with st.expander("Prévia da webcam"):
            uploaded = st.file_uploader("Quadro de referência opcional", type=["jpg", "jpeg", "png"],
                                        key=f"facecam-preview-{identity}")
            preview_box = (framing.facecam if framing and framing.facecam else None) or (profile[0] if profile else None)
            try:
                preview = uploaded.getvalue() if uploaded else (profile[1].read_bytes() if profile and profile[1] else None)
                if preview:
                    image = Image.open(BytesIO(preview)).convert("RGB")
                    image.thumbnail((760, 460))
                    if preview_box:
                        image_width, image_height = image.size
                        ImageDraw.Draw(image).rectangle((
                            round(preview_box.x * image_width), round(preview_box.y * image_height),
                            round((preview_box.x + preview_box.width) * image_width),
                            round((preview_box.y + preview_box.height) * image_height),
                        ), outline="#38BDF8", width=3)
                    st.image(image)
            except (OSError, ValueError):
                st.warning("Não foi possível abrir o quadro de referência.")
            if profile:
                st.caption("A região automática fica travada para este streamer. Um ajuste manual passa a ter prioridade.")
        with st.form(f"streamer-form-{identity}", border=False):
            name = st.text_input("Nome", group.name if group else "", key=f"streamer-name-{identity}")
            publish_as = st.text_input("Nome nas postagens", publication_name, max_chars=60,
                                       help="Em branco, usa o nome do cadastro.")
            st.caption("Preencha os links ou nomes de usuário das plataformas usadas.")
            urls = {platform: st.text_input(
                label, str(sources[platform].url) if platform in sources else "",
                placeholder="https://… ou @usuário", key=f"source-{identity}-{platform}",
            ) for platform, label in PLATFORMS.items()}
            options = list(FRAMING)
            frame = st.selectbox("Enquadramento 9:16 / facecam", options,
                                 index=options.index(framing.framing) if framing else 0, format_func=FRAMING.__getitem__)
            box = framing.facecam if framing else None
            reference = box or (profile[0] if profile else None)
            with st.expander("Recorte manual da facecam"):
                manual = st.checkbox("Usar coordenadas personalizadas", value=box is not None)
                st.caption("Porcentagens do vídeo original, medidas a partir do canto superior esquerdo.")
                x_col, y_col, width_col, height_col = st.columns(4)
                x = x_col.number_input("X (%)", 0.0, 95.0, reference.x * 100 if reference else 72.0, step=1.0)
                y = y_col.number_input("Y (%)", 0.0, 95.0, reference.y * 100 if reference else 5.0, step=1.0)
                width = width_col.number_input("Largura (%)", 5.0, 100.0, reference.width * 100 if reference else 25.0, step=1.0)
                height = height_col.number_input("Altura (%)", 5.0, 100.0, reference.height * 100 if reference else 25.0, step=1.0)
            min_col, max_col = st.columns(2)
            minimum = min_col.number_input("Duração mínima (s)", min_value=MIN_CLIP_SECONDS, max_value=MAX_CLIP_SECONDS, step=1, value=minimum)
            maximum = max_col.number_input("Duração máxima (s)", min_value=MIN_CLIP_SECONDS, max_value=MAX_CLIP_SECONDS, step=1, value=maximum)
            default_mode = st.selectbox("Curadoria padrão", ("full", "filtered"),
                                        index=int(bool(preferences and preferences.curation_mode == "filtered")),
                                        format_func=lambda value: "Live completa" if value == "full" else "Filtrar categorias")
            categories = st.text_input("Categorias preferidas", ", ".join(preferences.preferred_categories) if preferences else "",
                                       placeholder="Just Chatting, GTA, Esports")
            active = {}
            quotas = {}
            topics = {}
            with st.expander("Controles por plataforma"):
                for platform, label in PLATFORMS.items():
                    prior = sources.get(platform)
                    enabled, quota, topic = st.columns([1, 1, 2])
                    active[platform] = enabled.checkbox(f"{label} ativo", prior.active if prior else True)
                    quotas[platform] = quota.number_input(f"Cota · {label}", min_value=1, step=1,
                                                          value=prior.clips_quota if prior else 2)
                    topics[platform] = topic.text_input(f"Filtro de assunto · {label}",
                                                        prior.topic_filter or "" if prior else "")
            submitted = st.form_submit_button("Salvar streamer", type="primary")
        if submitted:
            try:
                preference = StreamerPresentation(
                    framing=frame, min_duration_seconds=minimum, max_duration_seconds=maximum,
                    facecam=FacecamRegion(x=x/100, y=y/100, width=width/100, height=height/100) if manual else None,
                )
                streamer_id = identity if group else uuid4().hex
                replacement = [
                    ChannelConfig(
                        name=name, publication_name=publish_as.strip() or None,
                        platform=platform, url=_channel_url(platform, url), active=active[platform],
                        clips_quota=quotas[platform], topic_filter=topics[platform].strip() or None,
                        calibrated=False, streamer_id=streamer_id, presentation=preference,
                        preferred_categories=category_terms(categories), curation_mode=default_mode,
                    ) for platform, url in urls.items() if url.strip()
                ]
                if not replacement:
                    raise ValueError("Informe pelo menos um link ou nome de usuário.")
                if profile and preview_box and not read_facecam(streamer_id):
                    lock_facecam(streamer_id, profile[0], profile[1])
                save_streamer(group, replacement)
            except (ValueError, OSError, Timeout) as error:
                st.error(str(error))
            else:
                st.session_state["saved_notice"] = "Streamer salvo."
                st.rerun()

        if group:
            show_voice_profile(config, group.identity, list(group.channels.values()))
            with st.expander("Remover cadastro"):
                confirmed = st.checkbox("Confirmo a remoção desse cadastro", key=f"confirm-{identity}")
                if st.button("Remover streamer", disabled=not confirmed, key=f"remove-{identity}"):
                    try:
                        save_streamer(group, [])
                    except (ValueError, OSError, Timeout) as error:
                        st.error(str(error))
                    else:
                        st.session_state["saved_notice"] = "Streamer removido."
                        st.rerun()
