"""Read the Modal workspace's monthly usage without starting workloads."""
import json
import math
import os
import shutil
import subprocess
import threading
import time

from . import config

_lock = threading.Lock()
_checked = float("-inf")
_last = None
_available = False


def _read(executable):
    result = subprocess.run(
        [executable, "billing", "summary", "--json"],
        capture_output=True, encoding="utf-8", errors="replace", check=True, timeout=8,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    used = float(json.loads(result.stdout)["metered_cost"])
    if not math.isfinite(used) or used < 0:
        raise ValueError("Invalid Modal usage")
    return {"used": used, "updated_at": time.time()}


def status():
    setting = config.env("PEAKCUT_MODAL_METER", "")
    if setting != "1" and (setting or config.ACCOUNTS):
        return None
    executable = shutil.which("modal")
    if not executable and not setting:
        return None
    try:
        limit = float(config.env("PEAKCUT_MODAL_USAGE_LIMIT", "25"))
        if not math.isfinite(limit) or limit <= 0:
            raise ValueError
    except ValueError:
        limit = None

    global _checked, _last, _available
    with _lock:
        if time.monotonic() - _checked >= 60:
            try:
                if executable:
                    _last = _read(executable)
                _available = bool(executable)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
                _available = False
            _checked = time.monotonic()
        return {"limit": limit, "available": _available, **(_last or {})}
