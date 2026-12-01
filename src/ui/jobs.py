"""Processos da CLI e leitura incremental dos logs para o painel."""

import os
import re
from datetime import datetime
import subprocess
import sys
from pathlib import Path
from threading import Lock
from uuid import uuid4

from filelock import FileLock, Timeout
import streamlit as st

from src.uploader.scheduler import UPLOAD_LOCK
from src.utils.execution_lock import RUN_ACTION_ENV, RUN_RECOVERY_ENV, ExecutionStatus, inspect_execution
from src.utils.paths import LOGS_DIR, ROOT, STATE_DIR
from src.utils.atomic_files import atomic_write_text
from src.utils.progress import RUN_ID_ENV

CURATE_ACTION = "Curar selecionados"
RENDER_ACTION = "Editar em 9:16"
PIPELINE_ACTION = "Pipeline completa"
REVIEW_ACTION = "Reeditar clipe"
RESUME_ACTION = "Retomar pendências"

ACTIONS = {
    "Garimpar": "--garimpar",
    CURATE_ACTION: "--curar-fila",
    RENDER_ACTION: "--renderizar-curados",
    "Editar trechos do garimpo": "--editar",
    "Agendar": "--agendar",
    PIPELINE_ACTION: "--pipeline",
    RESUME_ACTION: "--retomar-pendencias",
    REVIEW_ACTION: "--revisar-clipe",
    "Abrir login no navegador": "--login-browser",
    "Verificar sessões": "--verificar-sessoes",
    "Sincronizar publicação": "--sincronizar-publicacao",
    "Conectar YouTube": "--conectar-youtube",
    "Listar contas do Buffer": "--listar-canais-buffer",
}
LOG_FILE = STATE_DIR / "painel_execucao.log"
PENDING_PUBLICATIONS = "cadim-pending-publications"


class JobRunner:
    def __init__(self) -> None:
        self._lock = Lock()
        self.process: subprocess.Popen | None = None
        self.name = ""
        self.run_id: str | None = None
        self.launch_failed = False
        self._recovery = os.getenv(RUN_RECOVERY_ENV)

    def _check_shared(self, *, manual: bool = False) -> ExecutionStatus:
        status = inspect_execution(STATE_DIR, manual=manual)
        if status.recovered:
            self._recovery = status.recovered
        return status

    @staticmethod
    def _blocked(status: ExecutionStatus) -> str:
        if status.owner:
            return f"O processo PID {status.owner.pid} ainda está executando o lote. Aguarde a conclusão."
        return "O Windows ainda indica que a trava está ocupada por outro processo. Aguarde a conclusão."

    def status(self) -> tuple[str, bool, int | None]:
        name, running, code, _ = self.execution()
        return name, running, code

    def execution(self) -> tuple[str, bool, int | None, str | None]:
        with self._lock:
            code = self.process.poll() if self.process else 1 if self.launch_failed else None
            if self.process is not None and code is None:
                return self.name, True, None, self.run_id
            shared = self._check_shared()
            if shared.busy:
                if owner := shared.owner:
                    return owner.action, True, None, owner.run_id
                return "Tarefa anterior", True, None, None
            return self.name, False, code, self.run_id

    def start(self, name: str, *args: str) -> None:
        with self._lock:
            if self.process is not None and self.process.poll() is None:
                raise RuntimeError("Já há uma ação do painel em execução.")
            status = self._check_shared()
            if status.busy:
                raise RuntimeError(self._blocked(status))
            self.name, self.run_id = name, uuid4().hex
            self.process = None
            self.launch_failed = True
            environment = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8", LOGURU_COLORIZE="NO")
            environment[RUN_ID_ENV] = self.run_id
            environment[RUN_ACTION_ENV] = name
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            path = LOGS_DIR / f"{self.run_id}.log"
            with LOG_FILE.open("ab") as history:
                history.write(f"\n[{datetime.now().astimezone().isoformat(timespec='seconds')}] {name} | {self.run_id} | {path.name}\n".encode())
                if self._recovery:
                    history.write(f"{self._recovery}\n".encode())
            with path.open("xb") as log:
                log.write(f"{name}\n".encode())
                if self._recovery:
                    log.write(f"{self._recovery}\n".encode())
                log.flush()
                self.process = subprocess.Popen(
                    [sys.executable, str(ROOT / "main.py"), ACTIONS[name], *args], cwd=ROOT, env=environment,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
            self.launch_failed = False
            self._recovery = None

    def reset_previous(self) -> str:
        with self._lock:
            if self.process is not None and self.process.poll() is None:
                raise RuntimeError("O lote do painel ainda está em execução. Aguarde a conclusão.")
            status = self._check_shared(manual=True)
            if status.busy:
                raise RuntimeError(self._blocked(status))
            self.process = None
            self.name = ""
            self.run_id = None
            self.launch_failed = False
            return status.recovered or "Estado da execução anterior limpo. A fila está disponível."


@st.cache_resource
def runner() -> JobRunner:
    return JobRunner()


def _start_pending_publication(job: JobRunner) -> str | None:
    pending = st.session_state.get(PENDING_PUBLICATIONS, [])
    if not pending or job.status()[1]:
        return None
    try:
        with FileLock(str(UPLOAD_LOCK), timeout=0):
            pass
        clip_id = pending[0]
        job.start("Agendar", "--prioridades", "--clipe-prioritario", clip_id)
    except (Timeout, RuntimeError):
        return None
    pending.pop(0)
    st.session_state["job_was_running"] = True
    return clip_id


def schedule_priority(clip_id: str, job: JobRunner) -> bool:
    pending = st.session_state.setdefault(PENDING_PUBLICATIONS, [])
    if clip_id not in pending:
        pending.append(clip_id)
    return _start_pending_publication(job) == clip_id


@st.fragment(run_every=2)
def continue_publications() -> None:
    try:
        started = _start_pending_publication(runner())
    except OSError:
        st.warning("A aprovação está salva. O painel vai tentar iniciar o agendamento novamente.")
        return
    if started:
        st.rerun(scope="app")


def _recent_logs(run_id: str | None = None) -> tuple[str, list[str]]:
    try:
        selected = LOGS_DIR / f"{run_id}.log" if run_id and re.fullmatch(r"[a-f0-9]{32}", run_id) else None
        if selected is None or not selected.is_file():
            selected = max(LOGS_DIR.glob("*.log"), key=lambda item: item.stat().st_mtime_ns, default=LOG_FILE)
        with selected.open("rb") as file:
            action = file.readline().decode("utf-8", errors="replace").strip()
            body = file.tell()
            size = file.seek(0, os.SEEK_END)
            start = max(body, size - 65536)
            file.seek(start)
            if start > body:
                file.readline()
            return action, file.read().decode("utf-8", errors="replace").splitlines()[-120:]
    except OSError:
        return "", []


@st.fragment(run_every=1)
def show_jobs(section: str) -> None:
    job = runner()
    name, running, code, run_id = job.execution()
    if name not in ACTIONS:
        name = "Tarefa anterior" if running else ""
        if not running:
            code = None
    if section == "generation":
        if (running or (code is not None and code != 0)) and st.button("Destravar execução anterior"):
            try:
                st.session_state["saved_notice"] = job.reset_previous()
            except (OSError, RuntimeError) as error:
                st.warning(str(error))
            else:
                st.session_state.pop("job_was_running", None)
                st.rerun(scope="app")
        job_button(PIPELINE_ACTION, primary=True)
        job_button(RESUME_ACTION)
        with st.expander("Controles atuais de execução"):
            st.caption("Ações legadas de garimpo e edição.")
            left, right = st.columns(2)
            with left:
                job_button("Garimpar")
            with right:
                job_button("Editar trechos do garimpo")
    elif section == "connections":
        a, b, c = st.columns(3)
        with a:
            job_button("Conectar YouTube")
        with b:
            job_button("Listar contas do Buffer")
        with c:
            job_button("Verificar sessões")
    else:
        left, center, right = st.columns(3)
        with left:
            job_button("Abrir login no navegador")
        with center:
            job_button("Verificar sessões")
        with right:
            job_button("Agendar")
        job_button("Sincronizar publicação")
        st.caption("Entre nas contas no perfil do Cadim e feche as abas abertas pelo painel. "
                   "Verificar sessões confere os destinos configurados sem enviar clipes.")
    if running:
        st.session_state["job_was_running"] = True
        st.info(f"{name} em execução. Os logs são atualizados automaticamente.")
    elif st.session_state.pop("job_was_running", False):
        if name == PIPELINE_ACTION and code == 0:
            st.session_state["cadim-next-page"] = "Aprovação"
            st.session_state["saved_notice"] = "Pipeline concluída. Confira os clipes disponíveis para revisão."
        st.rerun(scope="app")
    elif code == 0:
        st.success(f"{name} concluída.")
    elif code is not None:
        st.warning(f"{name} terminou com pendências. Consulte o log.")
    action, lines = _recent_logs(run_id)
    if lines and (action in ACTIONS or action == "Editar (9:16)"):
        visible = [line for line in lines if not any(
            marker in line.casefold() for marker in ("calibra", "_prepare_profile", "perfil de chat")
        )]
        with st.expander("Log da execução", expanded=running):
            st.code("\n".join(visible), language=None, wrap_lines=True)


def job_button(name: str, *, primary: bool = False) -> None:
    job = runner()
    if st.button(name, key=f"job-{name}", disabled=job.status()[1], type="primary" if primary else "secondary", width="stretch"):
        try:
            args: tuple[str, ...] = ()
            if name == PIPELINE_ACTION and (path := save_selected_queue()):
                args = ("--fila-pipeline", str(path))
            job.start(name, *args)
            st.session_state["job_was_running"] = True
        except (OSError, RuntimeError, ValueError) as error:
            st.error(str(error))
        else:
            st.rerun(scope="app")


def save_selected_queue() -> Path | None:
    from src.crawler.collection import CollectionQueue
    from src.ui.inventory import QUEUE

    selected = st.session_state.get(QUEUE, [])
    if not selected:
        return None
    filters = st.session_state.get("curation-filters", {})
    items = []
    for item in selected:
        mode, categories = filters.get(item.item.key, (item.curation_mode, item.categories))
        items.append(item.model_copy(update={"curation_mode": mode or item.curation_mode, "categories": categories}))
    path = STATE_DIR / "filas" / f"{uuid4().hex}.json"
    atomic_write_text(path, CollectionQueue(items=items).model_dump_json())
    return path
