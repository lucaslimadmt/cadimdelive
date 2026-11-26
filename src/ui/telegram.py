"""Controle do processo de revisão pelo Telegram no painel."""

import os
import subprocess
import sys
from collections import deque
from threading import Lock

import streamlit as st
from filelock import FileLock, Timeout

from src.uploader.telegram_review import LOCK_NAME, run_telegram_review
from src.utils.config import load_configuration
from src.utils.paths import LOGS_DIR, ROOT, STATE_DIR

BOT_LOG = LOGS_DIR / "telegram" / "worker.log"


class TelegramWorker:
    def __init__(self) -> None:
        self.process: subprocess.Popen | None = None
        self._lock = Lock()

    def running(self) -> bool:
        if self.process is not None and self.process.poll() is None:
            return True
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        try:
            with FileLock(str(STATE_DIR / LOCK_NAME), timeout=0):
                return False
        except Timeout:
            return True

    def start(self) -> None:
        with self._lock:
            if self.running():
                raise RuntimeError("O bot do Telegram já está em execução.")
            BOT_LOG.parent.mkdir(parents=True, exist_ok=True)
            with BOT_LOG.open("ab") as log:
                self.process = subprocess.Popen(
                    [sys.executable, str(ROOT / "main.py"), "--telegram"],
                    cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    env=dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8", LOGURU_COLORIZE="NO"),
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )


@st.cache_resource
def telegram_worker() -> TelegramWorker:
    return TelegramWorker()


@st.fragment(run_every=3)
def show_telegram(configured: bool) -> None:
    st.markdown("**Revisão pelo Telegram**")
    if not configured:
        st.caption("Salve o token e o Chat ID acima e envie /start na conversa do bot antes de iniciar.")
        return
    worker = telegram_worker()
    try:
        running = worker.running()
        if st.button("Iniciar bot do Telegram", disabled=running):
            worker.start()
            st.rerun()
        if st.button("Testar conexão do Telegram"):
            with st.spinner("Verificando token e chat..."):
                if run_telegram_review(*load_configuration(), check=True):
                    st.error("Conexão falhou. Confira o token, o Chat ID e se você enviou /start ao bot.")
                else:
                    st.success("Token e chat confirmados.")
    except (OSError, RuntimeError, ValueError) as error:
        st.error(f"Não foi possível iniciar ou verificar o bot. {error}")
        return
    st.caption("Processo do bot em execução." if running else "Bot parado.")
    st.caption("Com o PC ligado, novos clipes chegam para revisão. Envie /pendentes para recuperar clipes antigos.")
    try:
        with BOT_LOG.open(encoding="utf-8", errors="replace") as log:
            lines = deque(log, maxlen=12)
    except OSError:
        return
    with st.expander("Log do Telegram"):
        st.code("".join(lines), language=None, wrap_lines=True)
