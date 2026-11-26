"""Exclusão mútua da pipeline e recuperação de registros interrompidos."""

import ctypes
import os
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

from filelock import FileLock, Timeout
from loguru import logger
from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from src.utils.atomic_files import atomic_write_text
from src.utils.paths import STATE_DIR

RUN_ACTION_ENV = "CADIM_PANEL_RUN_ACTION"
RUN_RECOVERY_ENV = "CADIM_PANEL_RUN_RECOVERY"
LOCK_NAME = "pipeline_run.lock"
RECORD_NAME = "pipeline_run.json"


class ExecutionOwner(BaseModel):
    pid: int = Field(gt=0, le=0xFFFFFFFF)
    started_at: AwareDatetime
    process_created: int | None = None
    action: str = "Lote anterior"
    run_id: str | None = None


@dataclass(frozen=True)
class ExecutionStatus:
    busy: bool
    owner: ExecutionOwner | None = None
    recovered: str | None = None


class PipelineBusy(RuntimeError):
    """A trava da pipeline está em uso."""


@lru_cache(maxsize=1)
def _kernel32():
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    api.OpenProcess.restype = wintypes.HANDLE
    api.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    api.GetExitCodeProcess.restype = wintypes.BOOL
    api.GetProcessTimes.argtypes = (wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4))
    api.GetProcessTimes.restype = wintypes.BOOL
    api.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.CloseHandle.argtypes = (wintypes.HANDLE,)
    api.CloseHandle.restype = wintypes.BOOL
    return api


def process_status(pid: int) -> tuple[bool | None, int | None]:
    """Informa se o PID está ativo e sua criação, quando disponível."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False, None
        except OSError:
            return None, None
        return True, None
    api = _kernel32()
    query_and_wait = 0x1000 | 0x00100000
    handle = api.OpenProcess(query_and_wait, False, pid)
    if not handle:
        return (False if ctypes.get_last_error() == 87 else None), None
    try:
        code = wintypes.DWORD()
        if not api.GetExitCodeProcess(handle, ctypes.byref(code)):
            return None, None
        if code.value != 259 or api.WaitForSingleObject(handle, 0) == 0:
            return False, None
        created, ended, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if api.GetProcessTimes(handle, *(ctypes.byref(value) for value in (created, ended, kernel, user))):
            return True, (created.dwHighDateTime << 32) | created.dwLowDateTime
        return True, None
    finally:
        api.CloseHandle(handle)


def _owner_alive(owner: ExecutionOwner) -> bool | None:
    alive, created = process_status(owner.pid)
    if alive and created is not None and owner.process_created is not None and created != owner.process_created:
        return False
    return alive


def _read_record(record: Path) -> ExecutionOwner | None:
    try:
        return ExecutionOwner.model_validate_json(record.read_bytes())
    except (OSError, ValidationError):
        return None


def _clear_unlocked_record(record: Path, *, manual: bool = False) -> str | None:
    try:
        data = record.read_bytes()
    except FileNotFoundError:
        return None
    try:
        owner = ExecutionOwner.model_validate_json(data)
    except ValidationError:
        message = "Registro incompleto da execução anterior removido."
    else:
        alive = _owner_alive(owner)
        if alive is False:
            message = f"Trava órfã da execução anterior limpa (PID {owner.pid})."
        else:
            message = f"Registro anterior sem trava do sistema removido (PID {owner.pid})."
    record.unlink()
    if manual:
        message = f"Desbloqueio manual. {message}"
    logger.info(message)
    return message


def inspect_execution(state_dir: Path = STATE_DIR, *, manual: bool = False) -> ExecutionStatus:
    lock_path = state_dir / LOCK_NAME
    record = state_dir / RECORD_NAME
    if not lock_path.exists() and not record.exists():
        return ExecutionStatus(busy=False)
    try:
        with FileLock(str(lock_path), timeout=0):
            return ExecutionStatus(busy=False, recovered=_clear_unlocked_record(record, manual=manual))
    except Timeout:
        owner = _read_record(record)
        # O bloqueio do sistema é a autoridade, inclusive para processos legados sem registro.
        return ExecutionStatus(busy=True, owner=owner if owner and _owner_alive(owner) is not False else None)


@contextmanager
def pipeline_execution(action: str, run_id: str | None, *, state_dir: Path = STATE_DIR) -> Iterator[ExecutionOwner]:
    record = state_dir / RECORD_NAME
    lock = FileLock(str(state_dir / LOCK_NAME))
    try:
        lock.acquire(timeout=0.25, poll_interval=0.025)
    except Timeout as error:
        raise PipelineBusy from error
    try:
        _clear_unlocked_record(record)
        pid = os.getpid()
        owner = ExecutionOwner(pid=pid, started_at=datetime.now(UTC), process_created=process_status(pid)[1],
                               action=action, run_id=run_id)
        atomic_write_text(record, owner.model_dump_json() + "\n")
        try:
            yield owner
        finally:
            try:
                record.unlink(missing_ok=True)
            except OSError as error:
                logger.warning("Registro de execução será conferido na próxima abertura: {}", error)
    finally:
        lock.release()
