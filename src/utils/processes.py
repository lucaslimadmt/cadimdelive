"""Prazo de execução para subprocessos próprios, incluindo os filhos."""

import os
import signal
import subprocess
from collections.abc import Callable
from pathlib import Path
from threading import Event, Thread
from time import monotonic


def run_bounded(args: list[str], *, cwd: Path, timeout: float,
                input_data: bytes | None = None, capture: bool = False,
                on_line: Callable[[str], None] | None = None, cancel: Event | None = None) -> bytes:
    if on_line is not None and (input_data is not None or capture):
        raise ValueError("A leitura em tempo real exige saída por eventos e nenhuma entrada.")
    if cancel is not None and (capture or input_data is not None):
        raise ValueError("Cancelamento em tempo real exige saída herdada ou por eventos.")
    if cancel is not None and cancel.is_set():
        raise subprocess.TimeoutExpired(args, timeout)
    with subprocess.Popen(
        args, cwd=cwd, stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE if capture or on_line is not None else None,
        stderr=subprocess.STDOUT if on_line is not None else subprocess.PIPE if capture else None,
        start_new_session=os.name != "nt",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ) as process:
        listener = None
        errors: list[Exception] = []
        if on_line is not None:
            assert process.stdout is not None

            def read_output() -> None:
                for raw in process.stdout:
                    if not errors:
                        try:
                            on_line(raw.decode("utf-8", errors="replace").rstrip())
                        except Exception as error:
                            errors.append(error)

            listener = Thread(target=read_output, daemon=True)
            listener.start()
        try:
            output = None
            if cancel is not None:
                deadline = monotonic() + timeout
                while process.poll() is None:
                    remaining = deadline - monotonic()
                    if cancel.is_set() or remaining <= 0:
                        raise subprocess.TimeoutExpired(args, timeout)
                    try:
                        process.wait(timeout=min(0.35, remaining))
                    except subprocess.TimeoutExpired:
                        continue
            elif listener is None:
                output, _ = process.communicate(input=input_data, timeout=timeout)
            else:
                process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name == "nt" and process.poll() is None:
                taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
                try:
                    subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            elif os.name != "nt":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if process.poll() is None:
                process.kill()
            raise
        finally:
            if listener is not None:
                listener.join(timeout=3)
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, args)
        if errors:
            raise errors[0]
        return output or b""
