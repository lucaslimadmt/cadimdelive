"""Consulta a agenda, garimpa lives, finaliza e agenda clipes verticais."""

import os
import subprocess
import sys
from argparse import SUPPRESS, ArgumentParser
from pathlib import Path

from filelock import Timeout
from loguru import logger

from src.uploader.schedule import schedule_slots, tomorrow
from src.utils.config import ConfigurationError, load_configuration
from src.utils.execution_lock import RUN_ACTION_ENV, PipelineBusy, inspect_execution, pipeline_execution
from src.utils.paths import ROOT, STATE_DIR, prepare_directories
from src.utils.progress import current_run_id
from src.utils.curation_window import CurationWindow, WindowElapsed
from src.utils.processes import run_bounded


def main() -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--agenda", action="store_true", help="Exibe a grade de amanhã.")
    parser.add_argument("--calibrar", action="store_true", help="Calibra o chat dos canais ativos.")
    parser.add_argument("--garimpar", action="store_true", help="Busca VODs e baixa os trechos candidatos.")
    parser.add_argument("--editar", action="store_true", help="Transforma trechos brutos em clipes verticais.")
    parser.add_argument("--renderizar-curados", action="store_true", help="Renderiza os cortes curados locais em 9:16.")
    parser.add_argument("--fila-edicao", type=Path, help="Limita --renderizar-curados à seleção do painel.")
    parser.add_argument("--somente-clipes-novos", action="store_true", help="Edita apenas cortes sem exportação concluída.")
    parser.add_argument("--coletar-fila", type=Path, help="Coleta a seleção de VODs e lives do painel.")
    parser.add_argument("--curar-fila", type=Path, help="Transcreve e baixa apenas os cortes curados da fila.")
    parser.add_argument("--curar-agendado", type=Path, help="Cura e renderiza uma fila dentro da janela de São Paulo.")
    parser.add_argument("--worker-janela", action="store_true", help=SUPPRESS)
    parser.add_argument("--agendar", action="store_true", help="Agenda os clipes prontos nas plataformas habilitadas.")
    priority = parser.add_mutually_exclusive_group()
    priority.add_argument("--prioridades", action="store_true", help="Agenda apenas prioridades nas vagas de hoje.")
    priority.add_argument("--prioridade-hoje", action="store_true", help="Agenda apenas prioridades nas vagas de hoje.")
    parser.add_argument("--clipe-prioritario", help="Limita a tentativa de agendamento ao clipe aprovado.")
    parser.add_argument("--proxima-vaga", action="store_true", help=SUPPRESS)
    parser.add_argument("--pipeline", action="store_true", help="Executa a curadoria multimodal e a edição até a revisão.")
    parser.add_argument("--fila-pipeline", type=Path, help="Fila explícita para --pipeline.")
    parser.add_argument("--retomar-pendencias", action="store_true", help="Retoma os trabalhos locais que já podem executar.")
    parser.add_argument("--revisar-clipe", type=Path, help="Aplica o ajuste de um clipe e renderiza sua prévia.")
    parser.add_argument("--telegram", action="store_true", help="Acompanha os novos clipes e recebe revisão pelo Telegram.")
    parser.add_argument("--telegram-nuvem", action="store_true", help="Recebe lotes de VODs e revisão pelo Telegram.")
    parser.add_argument("--telegram-teste", action="store_true", help="Verifica o token e o chat sem enviar clipes.")
    parser.add_argument("--telegram-chat-id", action="store_true", help="Identifica o chat privado após /start no bot.")
    parser.add_argument("--login-browser", action="store_true", help="Abre o perfil persistente para login manual.")
    parser.add_argument("--verificar-sessoes", action="store_true", help="Confere os destinos configurados sem transferir mídia.")
    parser.add_argument("--sincronizar-publicacao", action="store_true", help="Confere posts enviados e aplica miniaturas pendentes.")
    parser.add_argument("--conectar-youtube", action="store_true", help="Autoriza a API do YouTube no navegador padrão.")
    parser.add_argument("--listar-canais-buffer", action="store_true", help="Identifica as contas TikTok conectadas no Buffer.")
    args = parser.parse_args()
    priority_only = args.prioridades or args.prioridade_hoje
    if args.clipe_prioritario and not (args.agendar and priority_only):
        parser.error("--clipe-prioritario exige --agendar e --prioridades ou --prioridade-hoje.")
    if args.proxima_vaga and not args.clipe_prioritario:
        parser.error("--proxima-vaga exige --clipe-prioritario.")
    if args.fila_edicao and not args.renderizar_curados:
        parser.error("--fila-edicao exige --renderizar-curados.")
    if args.somente_clipes_novos and not args.renderizar_curados:
        parser.error("--somente-clipes-novos exige --renderizar-curados.")

    try:
        config, channels, environment = load_configuration()
        prepare_directories()
    except (ConfigurationError, OSError) as error:
        if args.curar_fila or args.curar_agendado or args.renderizar_curados:
            logger.exception("Falha na inicialização: {}", error)
        else:
            logger.error("Falha na inicialização: {}", error)
        return 1

    logger.info("{} | configuração válida | {}/{} canais ativos",
                config.brand.brand_name, len(channels.active_channels), len(channels.channels))
    if args.telegram_chat_id:
        from src.uploader.telegram_review import identify_telegram_chat

        return identify_telegram_chat(environment)
    if args.telegram or args.telegram_nuvem or args.telegram_teste:
        from src.uploader.telegram_review import run_telegram_review

        return run_telegram_review(config, channels, environment, cloud=args.telegram_nuvem, check=args.telegram_teste)
    window = None
    if args.curar_agendado:
        try:
            window = CurationWindow.scheduled(config.execution_window)
            if not args.worker_janela:
                run_bounded([sys.executable, str(ROOT / "main.py"), "--curar-agendado",
                             str(args.curar_agendado.resolve()), "--worker-janela"],
                            cwd=ROOT, timeout=window.budget(86_400))
                return 0
        except (WindowElapsed, subprocess.TimeoutExpired) as error:
            logger.warning("Lote agendado | {} Os checkpoints disponíveis foram preservados.", error)
            return 1
        except subprocess.CalledProcessError as error:
            return int(bool(error.returncode))
    if args.agenda:
        day = tomorrow()
        times = ", ".join(slot.strftime("%H:%M") for slot in schedule_slots(config.schedule, day))
        print(f"Prévia de {day:%d/%m/%Y} (America/Sao_Paulo) — {times}")

    actionable = (args.pipeline or args.retomar_pendencias or args.calibrar or args.garimpar or args.editar or args.agendar
                  or args.login_browser or args.verificar_sessoes or args.sincronizar_publicacao
                  or args.conectar_youtube or args.listar_canais_buffer
                  or args.coletar_fila or args.curar_fila or args.curar_agendado
                  or args.renderizar_curados or args.revisar_clipe)
    if not actionable:
        return 0

    from src.pipeline import run_complete, run_stage_three, run_stage_two
    from src.uploader.browser_uploader import BrowserUploader
    from src.uploader.publication import UploadError
    from src.uploader.scheduler import check_publication, run_stage_four

    action = os.getenv(RUN_ACTION_ENV) or (
        "Curar selecionados" if args.curar_fila or args.curar_agendado else
        "Editar em 9:16" if args.renderizar_curados else "Lote da CLI"
    )
    try:
        with pipeline_execution(action, current_run_id(), state_dir=STATE_DIR):
            if args.curar_fila or args.curar_agendado or args.pipeline:
                from src.editor.curated_processing import start_export_round

                start_export_round()
            if (args.curar_fila or args.curar_agendado or args.pipeline
                    or (args.renderizar_curados and not args.somente_clipes_novos)):
                from src.editor.curated_renderer import RENDER_VERSION
                from src.intelligence.curator import MULTIMODAL_VERSIONS, active_editorial_version
                from src.utils.editorial_cleanup import retire_editorial_versions

                retire_editorial_versions(active_editorial_version(environment), RENDER_VERSION,
                                          compatible=MULTIMODAL_VERSIONS, compatible_renders={6, 7, 8, 9, 10, 11})
            if args.login_browser:
                with BrowserUploader(config.publishing.youtube_made_for_kids) as browser:
                    browser.login()
            if args.verificar_sessoes:
                return int(bool(check_publication(config, environment)))
            if args.sincronizar_publicacao:
                from src.uploader.scheduler import sync_publications

                stats = sync_publications(config, environment)
                return int(bool(stats.blocked or stats.issues))
            if args.conectar_youtube:
                from src.uploader.youtube_api import YouTubePublisher

                channel = YouTubePublisher(config.publishing.youtube_made_for_kids).connect()
                logger.success("Publicação | YouTube autorizado | canal {}", channel)
                return 0
            if args.listar_canais_buffer:
                from src.uploader.buffer_api import list_tiktok_channels

                matches = list_tiktok_channels(environment)
                for channel in matches:
                    logger.info("Buffer | TikTok | {} | ID {}", channel.get("displayName") or "Conta TikTok", channel["id"])
                if not matches:
                    logger.warning("Buffer | nenhuma conta TikTok conectada. Conecte a conta no Buffer.")
                return int(not matches)
            if args.pipeline:
                from src.crawler.collection import CollectionQueue

                queue = CollectionQueue.model_validate_json(args.fila_pipeline.read_bytes()) if args.fila_pipeline else None
                return run_complete(config, channels, environment, queue)
            if args.retomar_pendencias:
                from src.pipeline import resume_pending

                return resume_pending(config, channels, environment)
            if args.revisar_clipe:
                from src.editor.curated_processing import RevisionRequest, revise_clip

                request = RevisionRequest.model_validate_json(args.revisar_clipe.read_bytes())
                return revise_clip(request, config, channels)
            failures = 0
            if args.curar_agendado:
                from src.crawler.collection import CollectionQueue
                from src.curation import curate_queue, queued_manifests
                from src.editor.curated_processing import render_curated

                queue = CollectionQueue.model_validate_json(args.curar_agendado.read_bytes())
                try:
                    window.budget(1, editorial=True)
                except WindowElapsed:
                    logger.info("Lote agendado | fase editorial encerrada. Renderizando cortes locais.")
                else:
                    try:
                        failures += curate_queue(queue, config, channels, environment, window=window)
                    except (OSError, ValueError, WindowElapsed):
                        failures += 1
                        logger.exception("Lote agendado | curadoria indisponível; verificando os cortes locais.")
                failures += render_curated(config, channels, window=window, manifests=queued_manifests(queue))
                return int(bool(failures))
            if args.curar_fila:
                from src.crawler.collection import CollectionQueue
                from src.curation import curate_queue

                queue = CollectionQueue.model_validate_json(args.curar_fila.read_bytes())
                failures += curate_queue(queue, config, channels, environment)
            if args.coletar_fila:
                from src.crawler.collection import CollectionQueue, collect_queue

                queue = CollectionQueue.model_validate_json(args.coletar_fila.read_bytes())
                failures += collect_queue(queue, channels, eco_mode=config.runtime.notebook_eco_mode)
            if args.calibrar or args.garimpar:
                failures += run_stage_two(config, channels, mine=args.garimpar).deferred
            if args.editar:
                failures += run_stage_three(config, channels, environment).deferred
            if args.renderizar_curados:
                from src.editor.curated_processing import render_curated

                manifests = None
                if args.fila_edicao:
                    from src.crawler.collection import CollectionQueue
                    from src.curation import queued_manifests

                    queue = CollectionQueue.model_validate_json(args.fila_edicao.read_bytes())
                    manifests = queued_manifests(queue)
                failures += render_curated(config, channels, manifests=manifests, only_pending=args.somente_clipes_novos)
            if args.agendar:
                from src.uploader.telegram_review import notify_publication

                stats = run_stage_four(config, priority_only=priority_only,
                                       clip_id=args.clipe_prioritario, environment=environment,
                                       today_only=args.prioridade_hoje and not args.proxima_vaga)
                notify_publication(environment, stats)
                failures += stats.blocked + stats.same_day_deferred
            return int(bool(failures))
    except PipelineBusy:
        status = inspect_execution(STATE_DIR)
        if status.owner:
            logger.warning("Já existe uma execução em andamento (PID {}). Aguarde o fim do lote.", status.owner.pid)
        else:
            logger.warning("Já existe uma execução em andamento. Aguarde o fim do lote.")
        return 1
    except (OSError, ValueError, Timeout, UploadError) as error:
        if args.curar_fila or args.curar_agendado or args.renderizar_curados:
            logger.exception("Execução bloqueada: {}", error)
        else:
            logger.error("Execução bloqueada: {}", error)
        return 1


if __name__ == "__main__":
    logger.remove()
    logger.add(sys.stderr, diagnose=False)
    if run_id := current_run_id():
        if os.getenv(RUN_ACTION_ENV):
            logger.add(STATE_DIR / "painel_execucao.log", encoding="utf-8", diagnose=False,
                       format="{time:YYYY-MM-DD HH:mm:ss.SSS ZZ} | " + run_id +
                       " | {level} | {name}:{line} - {message}")
    raise SystemExit(main())
