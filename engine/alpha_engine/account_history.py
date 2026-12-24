"""READ-ONLY deal history of the one MT5 console, for the account report (P2, ``engine_autotrade_plan.md`` section 11).

The report's "real" column needs the user's own (manual) trades and the costs (commission, swap, fee) of every trade,
which only the broker's deal history has. Reading it follows the console probe (:mod:`alpha_engine.consoles`):

* the ``MetaTrader5`` package is one global connection per process, so the history is read in a short-lived child
  (``python -m alpha_engine --deals-read PATH FROM_EPOCH``) that attaches to the RUNNING console (never starts it,
  never logs in) through :class:`~alpha_engine.mt5_adapter.Mt5Adapter`, reads the deals, and disconnects;
* the child calls exactly one function outside the adapter's read-only allow-list: the deal history read. This
  module is the one place besides the order executor that spells it (``tests/test_no_order_calls.py`` checks that it
  holds no other order/position name). No order is placed, checked, modified or listed here;
* only a masked login, the server name, the account type, balance / equity (for the balance curve) and the plain
  numeric deal fields leave the child; never a comment, a name or a password.

Time: deal times are epoch seconds of the broker's SERVER clock. They are converted to UTC in the parent with the
server's offset model (:func:`server_model`): the user-fixed offset of that server, else its fitted model
(``offset_fit.json`` of its cache: DST-aware), else the current offset measured from a fresh quote in the child
(``fixed``: correct only while the broker's DST state is the same as now -- reported as a note).

Worked example (``us_dst(+2)`` server, a buy closed in two parts): entry deal 1.00 lot at server 2026-07-01 12:00
(= 09:00 UTC, DST), exits 0.50 at server 13:00 (+60.00 profit, -2.50 commission) and 0.50 at server 14:00 (+40.00,
-2.50, swap -1.20); entry commission -5.00 -> one position, closed at 11:00 UTC, profit 100.00, commission -10.00,
swap -1.20, net 88.80.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .logging_setup import get_logger, is_dev_mode

logger = get_logger(__name__)

DEALS_FLAG = "--deals-read"
DEALS_TIMEOUT_S = 40.0
# the order executor's magic number (trade_executor.MAGIC; the executor is imported by its own process only, so the
# value is repeated here and a test keeps both equal)
ROBOT_MAGIC = 180002
DEAL_FIELDS = ("ticket", "order", "position_id", "time", "time_msc", "type", "entry", "magic", "reason", "volume",
               "price", "profit", "swap", "commission", "fee")
_INT_FIELDS = frozenset({"ticket", "order", "position_id", "time", "time_msc", "type", "entry", "magic", "reason"})
_READ_LOCK = threading.Lock()


# ----------------------------------------------------------------------------------------------- the child

def _deal_row(d: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in DEAL_FIELDS:
        value = getattr(d, name, 0)
        try:
            out[name] = int(value or 0) if name in _INT_FIELDS else float(value or 0.0)
        except (TypeError, ValueError):
            out[name] = 0 if name in _INT_FIELDS else 0.0
    out["symbol"] = str(getattr(d, "symbol", "") or "")[:32]
    return out


def _read_deals(adapter: Any, date_from: datetime, date_to: datetime) -> Any:
    """The one read outside the adapter's allow-list (see module docstring), under the adapter's process lock."""
    from .mt5_adapter import MT5_LOCK

    module = adapter._module()
    with MT5_LOCK:
        return module.history_deals_get(date_from, date_to)


def read_history(path: str, adapter: Any, start_utc: datetime, *, now: Callable[[], datetime] | None = None,
                 read: Callable[[Any, datetime, datetime], Any] = _read_deals) -> dict[str, Any]:
    """Attach with ``adapter`` (read-only), read the account and the deals since ``start_utc``; always disconnects.

    The history window is padded by two days on both sides (the package compares the dates with the SERVER clock);
    the parent filters after converting to UTC."""
    from .config import mask_login
    from .consoles import path_key
    from .data.timezone import estimate_live_offset
    from .mt5_adapter import TRADE_MODES

    clock = now or (lambda: datetime.now(timezone.utc))
    try:
        status = adapter.connect()
        if status.state != "connected":
            return {"ok": False, "error_fa": "اتصال به کنسول برقرار نشد یا حسابی در آن لاگین نیست."}
        acc, term = adapter._call("account_info"), adapter._call("terminal_info")  # allow-listed, read-only
        if acc is None or term is None or not getattr(acc, "login", None):
            return {"ok": False, "error_fa": "حساب کنسول خوانده نشد."}
        folder = getattr(term, "path", None)
        if folder and path_key(folder) != path_key(Path(path).parent):
            return {"ok": False, "error_fa": "کنسول دیگری پاسخ داد؛ تاریخچه خوانده نشد."}
        t_now = clock()
        raw = read(adapter, start_utc - timedelta(days=2), t_now + timedelta(days=2))
        if raw is None:
            return {"ok": False, "error_fa": "تاریخچه معاملات کنسول خوانده نشد."}
        deals = [_deal_row(d) for d in raw]
        symbols = [d["symbol"] for d in deals if d["symbol"] and d["type"] in (0, 1)]
        live_hours, trusted = None, False
        if symbols:
            tick = adapter._call("symbol_info_tick", max(set(symbols), key=symbols.count))
            live = estimate_live_offset(int(getattr(tick, "time", 0) or 0) if tick is not None else None, t_now)
            live_hours, trusted = live.hours, live.trusted
        return {"ok": True, "account": {
                    "company": str(getattr(acc, "company", "") or ""), "server": str(getattr(acc, "server", "") or ""),
                    "login_masked": mask_login(getattr(acc, "login", None)),
                    "trade_mode": TRADE_MODES.get(getattr(acc, "trade_mode", None), "unknown"),
                    "currency": str(getattr(acc, "currency", "") or ""),
                    "balance": float(getattr(acc, "balance", 0.0) or 0.0),
                    "equity": float(getattr(acc, "equity", 0.0) or 0.0)},
                "read_utc": t_now.isoformat(), "live_offset_hours": live_hours, "live_offset_trusted": trusted,
                "deals": deals}
    finally:
        try:
            adapter.shutdown()
        except Exception:
            if is_dev_mode():
                logger.debug("deals read: shutdown failed", exc_info=True)


def deals_child(path: str, start_epoch: str) -> int:
    """``--deals-read PATH FROM_EPOCH``: one JSON line on stdout. Refuses a console that is not running."""
    from .consoles import path_key, running_terminal_paths

    try:
        start = datetime.fromtimestamp(int(start_epoch), timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        result: dict[str, Any] = {"ok": False, "error_fa": "شروع بازه نامعتبر است."}
    else:
        if path_key(path) not in {path_key(p) for p in running_terminal_paths()}:
            result = {"ok": False, "error_fa": "کنسول باز نیست."}
        else:
            from .config import Settings
            from .mt5_adapter import Mt5Adapter

            try:  # like the console probe: attach only, no .env login of another terminal
                result = read_history(path, Mt5Adapter(Settings(mt5_terminal_path=path), attempts=1), start)
            except Exception as exc:
                result = {"ok": False, "error_fa": f"خواندن تاریخچه ناموفق بود ({type(exc).__name__})."}
    print(json.dumps(result), flush=True)  # ASCII-only: independent of the pipe's encoding
    return 0 if result["ok"] else 1


# ---------------------------------------------------------------------------------------------- the parent

def _child_argv(path: str, start_epoch: int) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, DEALS_FLAG, path, str(start_epoch)]
    return [sys.executable, "-m", "alpha_engine", DEALS_FLAG, path, str(start_epoch)]


def fetch_deals(console: Any, start_utc: datetime, *, run: Callable[..., Any] = subprocess.run) -> dict[str, Any]:
    """Account + deals of a RUNNING console since ``start_utc``, read in a child process (see module docstring)."""
    if not getattr(console, "running", False):
        return {"ok": False, "error_fa": "کنسول باز نیست."}
    with _READ_LOCK:
        try:
            proc = run(_child_argv(console.path, int(start_utc.timestamp())), stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=DEALS_TIMEOUT_S,
                       cwd=str(Path(__file__).resolve().parents[1]),
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error_fa": "کنسول در زمان مجاز پاسخ نداد."}
        except OSError as exc:
            return {"ok": False, "error_fa": f"خواندن تاریخچه اجرا نشد ({type(exc).__name__})."}
    try:
        result = json.loads(proc.stdout.decode("utf-8").strip().splitlines()[-1])
        if not isinstance(result, dict) or "ok" not in result:
            raise ValueError("unexpected output")
    except (ValueError, IndexError, AttributeError):
        result = {"ok": False, "error_fa": "پاسخ کنسول خوانده نشد."}
    if is_dev_mode():
        logger.debug("deals read %s: ok=%s deals=%s", getattr(console, "name", "?"), result.get("ok"),
                     len(result.get("deals") or ()))
    return result


class CachedDeals:
    """``source(start_utc)`` with a short memory, so moving the filters on the page does not attach every time."""

    def __init__(self, source: Callable[[datetime], dict[str, Any]], ttl_s: float = 30.0,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self._source, self._ttl, self._monotonic = source, ttl_s, monotonic
        self._lock = threading.Lock()
        self._last: tuple[float, datetime, dict[str, Any]] | None = None

    def __call__(self, start_utc: datetime, *, fresh: bool = False) -> dict[str, Any]:
        with self._lock:
            last = self._last
            if (not fresh and last is not None and last[1] <= start_utc and last[2].get("ok")
                    and self._monotonic() - last[0] < self._ttl):
                return last[2]
            result = self._source(start_utc)
            self._last = (self._monotonic(), start_utc, result)
            return result


# --------------------------------------------------------------------------------------- server clock -> UTC

def server_model(data_dir: Path | str, server: str | None, legacy_override: float | None,
                 live_hours: float | None, live_trusted: bool) -> tuple[Any, str]:
    """``(OffsetModel | None, source)`` for converting this server's deal times to UTC.

    ``source``: ``override`` (fixed offset of the server: ``server.json``, or ``MT5_SERVER_UTC_OFFSET`` for the
    legacy SGB server), ``fit`` (the DST-aware model fitted on that server's cached bars), ``live`` (the offset
    measured now; fixed), or ``none`` (unknown: deal times cannot be placed)."""
    from .data.servers import cache_root, offset_override
    from .data.timezone import OffsetFit, OffsetModel

    fixed = offset_override(data_dir, server, legacy_override)
    if fixed is not None:
        return OffsetModel.fixed(fixed), "override"
    path = cache_root(data_dir, server) / "offset_fit.json"
    if path.is_file():
        try:
            fit = OffsetFit.model_validate_json(path.read_text(encoding="utf-8"))
            return fit.effective, "fit"
        except (OSError, ValueError):
            if is_dev_mode():
                logger.debug("deals: unreadable offset fit %s", path, exc_info=True)
    if live_hours is not None and live_trusted:
        try:
            return OffsetModel.fixed(float(live_hours)), "live"
        except ValueError:
            pass
    return None, "none"


__all__ = ["CachedDeals", "DEALS_FLAG", "DEAL_FIELDS", "ROBOT_MAGIC", "deals_child", "fetch_deals", "read_history",
           "server_model"]
