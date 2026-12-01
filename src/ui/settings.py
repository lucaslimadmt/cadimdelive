"""Configurações locais e diagnóstico do computador."""

from filelock import Timeout
import streamlit as st

from src.crawler.curation_media import MediaTools
from src.editor.encoders import ENCODER_LABELS, select_encoder
from src.intelligence.llm_router import test_keys
from src.intelligence.transcriber import whisper_engine
from src.intelligence.whisper_cpp import probe_vulkan
from src.ui.config_forms import save_environment_values, save_settings
from src.ui.design import badge
from src.ui.telegram import show_telegram
from src.utils.config import AppConfig, EnvironmentConfig, RuntimeConfig
from src.utils.temp_cleanup import clean_temp, readable_size, temp_size
from src.ui.jobs import runner, show_jobs


@st.cache_data(ttl=60, show_spinner=False)
def system_status(runtime_json: str) -> tuple[bool, str, str]:
    runtime = RuntimeConfig.model_validate_json(runtime_json)
    try:
        tools = MediaTools.resolve(runtime.ffmpeg_location)
    except ValueError:
        tools = None
    encoder = ENCODER_LABELS[select_encoder(tools.ffmpeg, enabled=runtime.hardware_video)] if tools else "Indisponível"
    return tools is not None, encoder, whisper_engine(runtime)


def _save(sections: dict[str, dict[str, object]]) -> None:
    try:
        save_settings(sections)
    except (ValueError, OSError, Timeout) as error:
        st.error(str(error))
    else:
        st.session_state["saved_notice"] = "Configurações salvas."
        st.rerun()


def show_settings(config: AppConfig, env: EnvironmentConfig) -> None:
    st.header("Configurações")
    with st.container(border=True, key="settings-card-api"):
        st.subheader("Chaves de API & Integrações")
        fields = {
            "GEMINI_API_KEYS": ("Gemini", "gemini_api_keys"), "GROQ_API_KEYS": ("Groq", "groq_api_keys"),
            "OPENROUTER_API_KEYS": ("OpenRouter", "openrouter_api_keys"),
        }
        with st.form("integrations", border=False, clear_on_submit=True):
            inputs = {
                variable: st.text_input(f"Chaves {name}", type="password",
                                        placeholder=f"{len(getattr(env, field))} salva(s) · separadas por vírgula")
                for variable, (name, field) in fields.items()
            }
            if env.gemini_api_key and not env.gemini_api_keys:
                st.caption("Uma chave Gemini legada está disponível. Adicione uma lista para configurar o fluxo multimodal.")
            remove = st.multiselect("Limpar listas salvas", list(fields), format_func=lambda key: fields[key][0])
            token = st.text_input("Telegram Bot Token", type="password",
                                  placeholder="Configurado" if env.telegram_bot_token else "Cole o token")
            chat = st.text_input("Chat ID", placeholder="Configurado" if env.telegram_chat_id else "ID do chat")
            twitch_id = st.text_input("Twitch Client ID", placeholder="Configurado" if env.twitch_client_id else "Cole o Client ID")
            twitch_secret = st.text_input("Twitch Client Secret", type="password",
                                          placeholder="Configurado" if env.twitch_client_secret else "Cole o Client Secret")
            st.caption("Campos em branco preservam os valores salvos.")
            submitted = st.form_submit_button("Salvar integrações", type="primary")
            testing = st.form_submit_button("Testar Chaves")
        values = {key: value.strip() for key, value in inputs.items() if value.strip()}
        values.update(dict.fromkeys(remove, ""))
        if submitted:
            values.update({key: value.strip() for key, value in {
                "TELEGRAM_BOT_TOKEN": token, "TELEGRAM_CHAT_ID": chat,
                "TWITCH_CLIENT_ID": twitch_id, "TWITCH_CLIENT_SECRET": twitch_secret,
            }.items() if value.strip()})
            try:
                changed = save_environment_values(values)
            except (ValueError, OSError, Timeout) as error:
                st.error(str(error))
            else:
                if changed:
                    st.session_state.pop("key_checks", None)
                    st.session_state["saved_notice"] = "Integrações salvas localmente."
                    st.rerun()
        if testing:
            data = env.model_dump()
            for variable, (_, field) in fields.items():
                if variable in values:
                    data[field] = values[variable]
            with st.spinner("Verificando credenciais…"):
                st.session_state["key_checks"] = test_keys(EnvironmentConfig.model_validate(data))
        if "key_checks" in st.session_state:
            results = st.session_state["key_checks"]
            if not results:
                st.info("Cadastre ou cole as chaves para testar.")
            for result in results:
                text = f"{result.provider.title()} · chave {result.number} · {result.detail}"
                (st.success if result.ok else st.error)(text)
        show_telegram(bool(env.telegram_bot_token and env.telegram_chat_id))

    with st.container(border=True, key="settings-card-execution"):
        st.subheader("Agendamento de Execução")
        with st.form("execution-window", border=False):
            start, end = st.columns(2)
            start_hour = start.time_input("Horário de início", config.execution_window.start_hour, step=60)
            end_hour = end.time_input("Horário de término / corte", config.execution_window.end_hour, step=60)
            st.caption("Horário de São Paulo. A curadoria agendada reserva os últimos cinco minutos para concluir os cortes.")
            submitted = st.form_submit_button("Salvar janela", type="primary")
        if submitted:
            _save({"execution_window": {"start_hour": start_hour, "end_hour": end_hour}})
        with st.expander("Controles atuais da pipeline e publicação"):
            _existing_settings(config)
        with st.expander("Conexões de publicação"):
            _publishing_connections(config, env)

    with st.container(border=True, key="settings-card-system"):
        st.subheader("Status do Sistema Local")
        if st.button("Verificar agora", key="verify-system"):
            system_status.clear()
            select_encoder.cache_clear()
            probe_vulkan.cache_clear()
        ffmpeg, encoder, whisper = system_status(config.runtime.model_dump_json())
        labels = (
            ("FFmpeg e FFprobe", "Disponíveis" if ffmpeg else "Indisponíveis", "green" if ffmpeg else "amber"),
            ("Encoder de vídeo", encoder, "green" if encoder.startswith(("AMD", "Intel", "NVIDIA")) else ""),
            ("Motor Whisper", whisper, "green" if "CPU" not in whisper else ""),
        )
        for column, (name, status, tone) in zip(st.columns(3), labels, strict=True):
            column.markdown(f"**{name}**")
            column.html(badge(status, tone))
        with st.form("ffmpeg-location", border=False):
            location = st.text_input("Pasta do FFmpeg e FFprobe", value=config.runtime.ffmpeg_location or "",
                                     placeholder="Em branco para usar o PATH")
            hardware = st.checkbox("Acelerar vídeo por hardware", value=config.runtime.hardware_video)
            notebook = st.toggle("Modo Notebook (economia térmica)", value=config.runtime.notebook_eco_mode)
            models = ("tiny", "base", "small")
            model = st.selectbox("Modelo Whisper", models, index=models.index(config.runtime.whisper_model),
                                 format_func={"tiny": "tiny · mais rápido", "base": "base · equilibrado",
                                              "small": "small · maior precisão"}.__getitem__)
            cpu_threads = st.number_input("Limite de threads do Whisper em CPU", min_value=0,
                                          value=config.runtime.whisper_cpu_threads or 0, step=1,
                                          help="Use 0 para automático. O Modo Notebook ainda aplica seu limite térmico.")
            cli = st.text_input("Executável whisper.cpp (Vulkan)", value=config.runtime.whisper_cpp_path or "",
                                placeholder="whisper-cli.exe ou main.exe")
            model_path = st.text_input("Pasta dos modelos GGML", value=config.runtime.whisper_cpp_models or "",
                                       placeholder="Opcional, se a pasta models estiver junto ao executável")
            save_location = st.form_submit_button("Salvar mídia e transcrição")
        if save_location:
            _save({"runtime": {"ffmpeg_location": location.strip() or None, "hardware_video": hardware,
                               "notebook_eco_mode": notebook, "whisper_model": model,
                               "whisper_cpu_threads": int(cpu_threads) or None,
                               "whisper_cpp_path": cli.strip() or None,
                               "whisper_cpp_models": model_path.strip() or None}})
        try:
            occupied = readable_size(temp_size())
            st.caption(f"Arquivos temporários · {occupied}")
            if st.button("Limpar arquivos temporários", disabled=runner().status()[1]):
                freed = clean_temp(all_files=True)
                st.session_state["saved_notice"] = f"Limpeza concluída. Espaço liberado: {readable_size(freed)}."
                st.rerun()
        except Timeout:
            st.warning("Aguarde a execução em andamento para liberar o espaço temporário.")
        except (OSError, ValueError) as error:
            st.error(f"Não foi possível concluir a limpeza. {error}")


def _publishing_connections(config: AppConfig, env: EnvironmentConfig) -> None:
    st.caption("O YouTube renova a autorização da API em segundo plano. "
               "O Buffer precisa de um link público para o MP4 até o horário da postagem no TikTok.")
    st.caption("Para conectar o YouTube, salve o JSON OAuth de App para computador em "
               "`data/profiles/youtube_oauth_client.json` e selecione o canal no navegador.")
    with st.form("publication-routes", border=False):
        youtube_routes = {"studio": "YouTube Studio", "api": "API oficial do YouTube"}
        tiktok_routes = {"studio": "TikTok Studio", "buffer": "Buffer"}
        youtube = st.selectbox("Envio ao YouTube", list(youtube_routes),
                               index=list(youtube_routes).index(config.publishing.youtube_publisher),
                               format_func=youtube_routes.__getitem__)
        youtube_duration = st.number_input("Duração máxima dos Shorts (segundos)", min_value=5, max_value=60,
                                           value=config.publishing.youtube_max_duration_seconds)
        tiktok = st.selectbox("Envio ao TikTok", list(tiktok_routes),
                              index=list(tiktok_routes).index(config.publishing.tiktok_publisher),
                              format_func=tiktok_routes.__getitem__)
        hosts = {"cloudinary": "Cloudinary Free", "r2": "Cloudflare R2"}
        host = st.selectbox("Hospedagem do MP4 para o Buffer", list(hosts),
                            index=list(hosts).index(config.publishing.tiktok_media_host),
                            format_func=hosts.__getitem__)
        save_routes = st.form_submit_button("Salvar métodos de publicação")
    if save_routes:
        _save({"publishing": {"youtube_publisher": youtube, "youtube_max_duration_seconds": youtube_duration,
                              "tiktok_publisher": tiktok, "tiktok_media_host": host}})
    with st.form("buffer-credentials", clear_on_submit=True, border=False):
        common = (
            ("BUFFER_API_KEY", "Chave da API do Buffer", True),
            ("BUFFER_TIKTOK_CHANNEL_ID", "ID da conta TikTok no Buffer", False),
        )
        cloudinary = (
            ("CLOUDINARY_CLOUD_NAME", "Cloud Name", False),
            ("CLOUDINARY_API_KEY", "Cloudinary API Key", True),
            ("CLOUDINARY_API_SECRET", "Cloudinary API Secret", True),
        )
        r2 = (
            ("R2_ACCOUNT_ID", "ID da conta Cloudflare", False),
            ("R2_BUCKET", "Bucket dedicado no R2", False),
            ("R2_ACCESS_KEY_ID", "Access Key ID do R2", True),
            ("R2_SECRET_ACCESS_KEY", "Secret Access Key do R2", True),
            ("R2_PUBLIC_URL", "URL pública HTTPS do bucket", False),
        )
        fields = common + (cloudinary if config.publishing.tiktok_media_host == "cloudinary" else r2)
        values = {}
        for variable, label, secret in fields:
            value = st.text_input(label, type="password" if secret else "default",
                                  placeholder="Configurado" if getattr(env, variable.lower()) else None)
            if value.strip():
                values[variable] = value.strip()
        st.caption("Campos em branco preservam a configuração anterior.")
        save_buffer = st.form_submit_button("Salvar conexão do Buffer")
    if save_buffer:
        try:
            if save_environment_values(values):
                st.session_state["saved_notice"] = "Conexão do Buffer salva localmente."
                st.rerun()
        except (OSError, ValueError, Timeout) as error:
            st.error(str(error))
    show_jobs("connections")


def _existing_settings(config: AppConfig) -> None:
    with st.form("legacy-runtime", border=False):
        review = st.checkbox("Revisar antes de transferir", config.runtime.review_before_upload)
        cleanup = st.checkbox("Liberar temporários após preservar as fontes", config.editing.cleanup_processed_temp)
        speech_subtitles = st.checkbox("Legendas de fala nos novos clipes", config.editing.speech_subtitles)
        retention = st.number_input("Guardar fonte após publicação ou descarte (dias)", min_value=1, max_value=365,
                                    value=config.editing.review_retention_days)
        shutdown = st.checkbox("Desligamento da pipeline legada", config.schedule.auto_shutdown, disabled=True,
                               help="A pipeline multimodal termina com o painel disponível para aprovação.")
        a, b = st.columns(2)
        start = a.time_input("Início da grade de publicação", config.schedule.start_hour, step=60)
        end = b.time_input("Fim da grade de publicação", config.schedule.end_hour, step=60)
        interval = a.number_input("Intervalo preferido (minutos)", min_value=1, value=config.schedule.interval_minutes)
        b.caption("Prioridades ocupam vagas hoje. O Cadim pode aproximar os horários para acomodar o lote.")
        minimum = a.number_input("Duração mínima global (s)", min_value=1, value=config.clips.min_duration_seconds)
        maximum = b.number_input("Duração máxima global (s)", min_value=1, value=config.clips.max_duration_seconds)
        destinations = st.multiselect("Plataformas de publicação", ["youtube", "tiktok"],
                                      default=config.publishing.platforms,
                                      format_func=lambda platform: "YouTube" if platform == "youtube" else "TikTok")
        audience = st.selectbox("Conteúdo do YouTube para crianças", [None, True, False],
                                index=[None, True, False].index(config.publishing.youtube_made_for_kids),
                                format_func=lambda value: {None: "A definir", True: "Sim", False: "Não"}[value])
        submitted = st.form_submit_button("Salvar controles atuais")
    if submitted:
        _save({
            "runtime": {"review_before_upload": review},
            "editing": {"cleanup_processed_temp": cleanup, "speech_subtitles": speech_subtitles,
                        "review_retention_days": int(retention)},
            "schedule": {"start_hour": start, "end_hour": end, "interval_minutes": int(interval),
                         "auto_shutdown": shutdown},
            "clips": {"min_duration_seconds": int(minimum), "max_duration_seconds": int(maximum)},
            "publishing": {"platforms": destinations, "youtube_made_for_kids": audience},
        })
