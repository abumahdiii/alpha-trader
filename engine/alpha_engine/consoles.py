"""MT5 consoles (terminals) on this PC: discovery and a read-only account probe (roadmap E3).

Discovery (:func:`discover`) never talks to a terminal. It merges the running ``terminal64.exe`` processes, the
``Program Files*\\<folder>\\terminal64.exe`` installs and the install folders that MetaTrader records in
``%APPDATA%\\MetaQuotes\\Terminal\\<id>\\origin.txt``.

Probe (:func:`probe`): reads the account TYPE of one console that is already RUNNING. Two facts shape it:

* the ``MetaTrader5`` package is one global connection per process, so attaching from the UI process would cut a
  running live session off its feed -> the probe runs in a short-lived child (``python -m alpha_engine
  --console-probe PATH``);
* ``initialize(path)`` STARTS a terminal that is closed -> a console that is not running is never probed (checked
  again in the child right before attaching).

The child goes through :class:`~alpha_engine.mt5_adapter.Mt5Adapter`, so only its read-only functions can be called,
with no login/password (attach only). Only a masked login leaves it; balance and holder name are never read out.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .logging_setup import get_logger, is_dev_mode

logger = get_logger(__name__)

TERMINAL_EXE = "terminal64.exe"
PROBE_FLAG = "--console-probe"
PROBE_TIMEOUT_S = 25.0
MARGIN_MODES = {0: "netting", 1: "exchange", 2: "hedge"}  # ACCOUNT_MARGIN_MODE_RETAIL_NETTING/EXCHANGE/RETAIL_HEDGING
_PROBE_LOCK = threading.Lock()


@dataclass(frozen=True)
class Console:
    """One installed or running terminal. ``name`` is its install folder (usually the broker's name)."""

    path: str
    name: str
    running: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def path_key(path: str | os.PathLike[str]) -> str:
    """Comparison key of a Windows path (case and slashes do not matter)."""
    return os.path.normcase(os.path.normpath(str(path)))


def running_terminal_paths() -> list[str]:
    """Full paths of the running ``terminal64.exe`` processes ([] when not on Windows)."""
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes

    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi.EnumProcesses.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    psapi.EnumProcesses.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                    ctypes.POINTER(wintypes.DWORD)]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    size = 1024
    while True:
        pids = (wintypes.DWORD * size)()
        used = wintypes.DWORD()
        if not psapi.EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(used)):
            return []
        if used.value < ctypes.sizeof(pids):
            break
        size *= 2
    out: list[str] = []
    for pid in pids[:used.value // ctypes.sizeof(wintypes.DWORD)]:
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            continue
        try:
            buf = ctypes.create_unicode_buffer(32768)
            length = wintypes.DWORD(len(buf))
            if (kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(length))
                    and buf.value.lower().endswith("\\" + TERMINAL_EXE)):
                out.append(buf.value)
        finally:
            kernel32.CloseHandle(handle)
    return out


def _origin_folder(path: Path) -> str | None:
    """Install folder in an ``origin.txt`` (UTF-16 with BOM; older builds wrote UTF-8)."""
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig").strip("\x00\r\n\t ")
    except (OSError, UnicodeError):
        return None
    return text or None


def installed_terminal_paths(environ: Mapping[str, str] | None = None) -> list[str]:
    """Existing ``terminal64.exe`` files of the usual install places."""
    env = os.environ if environ is None else environ
    out: list[str] = []
    for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        if env.get(var):
            try:
                out.extend(str(p) for p in sorted(Path(env[var]).glob(f"*/{TERMINAL_EXE}")))
            except OSError:
                continue
    if env.get("APPDATA"):
        root = Path(env["APPDATA"]) / "MetaQuotes" / "Terminal"
        try:
            origins = sorted(root.glob("*/origin.txt"))
        except OSError:
            origins = []
        for origin in origins:
            folder = _origin_folder(origin)
            if folder:
                exe = Path(folder) / TERMINAL_EXE
                try:
                    if exe.is_file():
                        out.append(str(exe))
                except OSError:
                    continue
    return out


def discover(*, running: Iterable[str] | None = None, installed: Iterable[str] | None = None) -> list[Console]:
    """All consoles, running ones first, then by name; one row per path."""
    run = list(running_terminal_paths() if running is None else running)
    inst = list(installed_terminal_paths() if installed is None else installed)
    live = {path_key(p) for p in run}
    found: dict[str, Console] = {}
    for p in [*run, *inst]:
        key = path_key(p)
        if key not in found:
            found[key] = Console(path=os.path.normpath(p), name=Path(p).parent.name, running=key in live)
    rows = sorted(found.values(), key=lambda c: (not c.running, c.name.lower(), c.path.lower()))
    if is_dev_mode():
        logger.debug("consoles: %s", [(c.name, c.running) for c in rows])
    return rows


def find(path: str, consoles: Iterable[Console]) -> Console | None:
    key = path_key(path)
    return next((c for c in consoles if path_key(c.path) == key), None)


# ----------------------------------------------------------------------------------------------- probe

def describe_account(path: str, acc: Any, term: Any) -> dict[str, Any]:
    """Account type of the console at ``path`` from the package's raw ``account_info`` / ``terminal_info`` results."""
    from .config import mask_login
    from .mt5_adapter import TRADE_MODES

    if acc is None or term is None:
        return {"ok": False, "error_fa": "اطلاعات حساب از کنسول خوانده نشد."}
    # the package may attach to another terminal: never show its account under this console's name
    folder = getattr(term, "path", None)
    if folder and path_key(folder) != path_key(Path(path).parent):
        return {"ok": False, "error_fa": "کنسول دیگری پاسخ داد؛ نوع حساب این کنسول معلوم نشد."}
    return {"ok": True, "company": str(getattr(acc, "company", "") or ""),
            "server": str(getattr(acc, "server", "") or ""), "login_masked": mask_login(getattr(acc, "login", None)),
            # binds a permission to login + server (trade_permission.py); kept on this PC, not shown on the page
            "account_key": hashlib.sha256(f"{getattr(acc, 'server', '')}|{getattr(acc, 'login', '')}".encode()).hexdigest(),
            "trade_mode": TRADE_MODES.get(getattr(acc, "trade_mode", None), "unknown"),
            "margin_mode": MARGIN_MODES.get(getattr(acc, "margin_mode", None), "unknown"),
            "connected": bool(getattr(term, "connected", False)),
            "algo_trading": bool(getattr(term, "trade_allowed", False)),
            "account_trade_allowed": bool(getattr(acc, "trade_allowed", False)
                                          and getattr(acc, "trade_expert", False))}


def read_account(path: str, adapter: Any) -> dict[str, Any]:
    """Attach with ``adapter`` (read-only) and describe the logged-in account; always disconnects."""
    try:
        status = adapter.connect()
        if status.state != "connected":
            return {"ok": False, "error_fa": "اتصال به این کنسول برقرار نشد یا حسابی در آن لاگین نیست."}
        # allow-listed, read-only
        return describe_account(path, adapter._call("account_info"), adapter._call("terminal_info"))
    finally:
        try:
            adapter.shutdown()
        except Exception:
            if is_dev_mode():
                logger.debug("console probe: shutdown failed", exc_info=True)


def probe_child(path: str) -> int:
    """``--console-probe PATH``: one JSON line on stdout. Refuses a console that is not running."""
    if path_key(path) not in {path_key(p) for p in running_terminal_paths()}:
        result: dict[str, Any] = {"ok": False, "error_fa": "این کنسول باز نیست."}
    else:
        from .config import Settings
        from .mt5_adapter import Mt5Adapter

        try:  # fresh settings: the .env login/password belong to the data terminal and must not be used here
            result = read_account(path, Mt5Adapter(Settings(mt5_terminal_path=path), attempts=1))
        except Exception as exc:
            result = {"ok": False, "error_fa": f"خواندن حساب ناموفق بود ({type(exc).__name__})."}
    print(json.dumps(result), flush=True)  # ASCII-only: independent of the pipe's encoding
    return 0 if result["ok"] else 1


def _child_argv(path: str) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, PROBE_FLAG, path]
    return [sys.executable, "-m", "alpha_engine", PROBE_FLAG, path]


def probe(console: Console, *, run: Callable[..., Any] = subprocess.run) -> dict[str, Any]:
    """Account type of a running console, read in a child process (see module docstring)."""
    if not console.running:
        return {"ok": False, "error_fa": "این کنسول باز نیست."}
    with _PROBE_LOCK:
        try:
            proc = run(_child_argv(console.path), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.DEVNULL, timeout=PROBE_TIMEOUT_S, cwd=str(Path(__file__).resolve().parents[1]),
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error_fa": "کنسول در زمان مجاز پاسخ نداد."}
        except OSError as exc:
            return {"ok": False, "error_fa": f"بررسی کنسول اجرا نشد ({type(exc).__name__})."}
    try:
        result = json.loads(proc.stdout.decode("utf-8").strip().splitlines()[-1])
        if not isinstance(result, dict) or "ok" not in result:
            raise ValueError("unexpected probe output")
    except (ValueError, IndexError):
        result = {"ok": False, "error_fa": "پاسخ کنسول خوانده نشد."}
    if is_dev_mode():
        logger.debug("console probe %s: ok=%s mode=%s", console.name, result.get("ok"), result.get("trade_mode"))
    return result


__all__ = ["Console", "PROBE_FLAG", "discover", "find", "installed_terminal_paths", "path_key", "probe", "probe_child",
           "describe_account", "read_account", "running_terminal_paths"]
