"""Confirmação de amostras de voz no cadastro de streamers."""

import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import streamlit as st
from pydantic import ValidationError

from src.crawler.curation_media import MediaTools, probe_media
from src.transcriber.speakers import VoiceSuggestion, confirm_voiceprint, preview_reference
from src.transcriber.voiceprints import load_voiceprint, voiceprint_path
from src.utils.channel_identity import streamer_slug
from src.utils.config import AppConfig, ChannelConfig
from src.utils.paths import TEMP_DIR

MAX_SAMPLE_BYTES = 25 * 1024 * 1024


def _local_audio(sources: list[ChannelConfig]) -> dict[Path, VoiceSuggestion | None]:
    files = {}
    root = TEMP_DIR.resolve()
    for source in sources:
        try:
            parent = TEMP_DIR / streamer_slug(source)
        except ValueError:
            continue
        for directory in parent.iterdir() if parent.is_dir() and parent.resolve().is_relative_to(root) else ():
            if not directory.is_dir() or not directory.resolve().is_relative_to(root):
                continue
            media = [directory / "audio.m4a", *directory.glob("audio_sections/*/*/audio.m4a")]
            options = {path.resolve(): None for path in media if path.is_file() and path.resolve().is_relative_to(root)}
            for entry in directory.glob("multimodal/*/*/voice-suggestion.json"):
                try:
                    if not entry.resolve().is_relative_to(root):
                        continue
                    suggestion = VoiceSuggestion.model_validate_json(entry.read_bytes())
                    path = suggestion.media.resolve()
                    if path in options:
                        options[path] = suggestion
                except (OSError, ValidationError):
                    continue
            files.update(options)
    return files


def show_voice_profile(config: AppConfig, identity: str, sources: list[ChannelConfig]) -> None:
    profile = voiceprint_path(sources[0], identity=identity)
    with st.expander("Perfil de voz do streamer"):
        try:
            confirmed = load_voiceprint(profile) is not None
        except (OSError, ValueError):
            confirmed = False
            st.warning("O arquivo do perfil atual está inválido. Confirme uma nova amostra.")
        if confirmed:
            st.success("Referência vocal confirmada")
        else:
            st.info("Referência vocal ainda sem confirmação")
        st.caption("Escolha de 15 a 30 segundos em que só o streamer fala. O perfil fica neste computador.")
        mode = st.radio("Origem da referência", ("Enviar trecho", "Usar áudio de um VOD"), horizontal=True,
                        key=f"voice-mode-{identity}")
        upload = None
        media = None
        start, duration = 0.0, None
        try:
            if mode == "Enviar trecho":
                upload = st.file_uploader("Trecho de áudio ou vídeo", type=["wav", "mp3", "m4a", "mp4", "mov", "webm", "mkv", "ogg", "flac"],
                                          key=f"voice-upload-{identity}")
            else:
                local = _local_audio(sources)
                options = sorted(local, key=lambda path: (local[path] is not None, path.stat().st_mtime_ns), reverse=True)
                if not options:
                    st.caption("Nenhum audio.m4a local deste streamer está disponível.")
                    return
                media = st.selectbox("Áudio local", options, key=f"voice-source-{identity}",
                                     format_func=lambda path: (f"{path.relative_to(TEMP_DIR.resolve()).as_posix()}"
                                                               + (" · trecho sugerido" if local[path] else "")))
                tools = MediaTools.resolve(config.runtime.ffmpeg_location)
                maximum = probe_media(media, tools, audio=True)
                if maximum < 15:
                    st.warning("Este áudio tem menos de 15 segundos.")
                    return
                suggestion = local[media]
                start_default = min(suggestion.start if suggestion else 0.0, maximum - 15)
                suffix = media.relative_to(TEMP_DIR.resolve()).as_posix()
                start = st.number_input("Início no arquivo (s)", 0.0, maximum - 15, start_default, step=.5,
                                        key=f"voice-start-{suffix}")
                maximum_duration = min(30., max(15., maximum - start))
                initial = min(suggestion.duration if suggestion else 20., maximum_duration)
                duration = st.number_input("Duração da referência (s)", 15., maximum_duration, initial, step=.5,
                                           key=f"voice-duration-{suffix}")
                if st.button("Ouvir referência", key=f"voice-preview-{identity}"):
                    st.audio(preview_reference(media, tools.ffmpeg, start, duration), format="audio/wav")
                if suggestion:
                    st.caption("O trecho inicial foi sugerido automaticamente. Ouça antes de confirmar.")
            consent = st.checkbox("Confirmei que só o streamer fala neste trecho", key=f"voice-consent-{identity}")
            if st.button("Confirmar referência vocal", disabled=not consent or not (upload or media),
                         key=f"voice-confirm-{identity}"):
                tools = MediaTools.resolve(config.runtime.ffmpeg_location)
                with st.spinner("Calculando perfil vocal local…"):
                    if upload:
                        if upload.size > MAX_SAMPLE_BYTES:
                            raise ValueError("O trecho enviado deve ter até 25 MB.")
                        with TemporaryDirectory(dir=TEMP_DIR) as scratch:
                            sample = Path(scratch) / ("sample" + Path(upload.name).suffix.lower())
                            sample.write_bytes(upload.getvalue())
                            confirm_voiceprint(sample, tools.ffmpeg, profile)
                    elif media:
                        confirm_voiceprint(media, tools.ffmpeg, profile, start=start, duration=duration)
                st.session_state["saved_notice"] = "Referência vocal confirmada."
                st.rerun()
        except (OSError, ValueError, TimeoutError, subprocess.SubprocessError) as error:
            st.error(str(error))
