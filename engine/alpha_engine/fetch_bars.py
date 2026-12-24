"""Fill the bar cache for chosen days from ONE running MT5 console (read-only), for the backtest page.

User 2026-12-24: a backtest must not fail because the cache lacks the chosen days, and the bars must come from the
broker that is selected. The bars therefore go to the cache of the server the console is logged in to
(:mod:`alpha_engine.data.servers`), and ``want_server`` (the server chosen on the backtest page) must be that server.

* The read runs in a child process (``--fetch-bars PATH REQUEST_JSON``): the ``MetaTrader5`` package holds one
  connection per process, so a fetch inside the app would cut a running live session off.
* Cached bars are never dropped (:meth:`~alpha_engine.market_data.MarketDataService.fill_range`).
* A terminal downloads old history in the background after the first request, so days that are still missing are
  asked again a few times before they are reported. Days without any bar may simply be holidays.

The child prints JSON lines (ASCII): ``{"event": "step", "timeframe": "M1", "done": 0, "total": 2}`` and at the end
one ``{"ok": true, "server", "symbol", "series": [...], "missing": {"M1": ["2026-08-03", ...]}, "first": {...}}`` or
``{"ok": false, "error_fa": ...}``. Nothing about the account is printed.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pandas as pd

from .config import Settings
from .data.schema import Timeframe
from .logging_setup import get_logger, is_dev_mode

logger = get_logger(__name__)

FETCH_FLAG = "--fetch-bars"
FETCH_TIMEOUT_S = 900.0
MAX_FETCH_DAYS = 800
RETRIES = 4  # requests per timeframe while days are missing (the terminal is still downloading)
RETRY_WAIT_S = 3.0


class FetchError(RuntimeError):
    def __init__(self, message_fa: str, status: int = 400) -> None:
        super().__init__(message_fa)
        self.message_fa, self.status_code = message_fa, status


def weekdays(start: dt.date, end: dt.date) -> list[dt.date]:
    return [d for i in range((end - start).days + 1) if (d := start + dt.timedelta(days=i)).weekday() < 5]


def missing_days(frame: pd.DataFrame | None, days: Sequence[dt.date]) -> list[str]:
    """The ``days`` (UTC) without a single bar in ``frame``."""
    have = set() if frame is None or frame.empty else set(frame["time"].dt.date)
    return [d.isoformat() for d in days if d not in have]


# ----------------------------------------------------------------------------------------------- the child

def fetch(settings: Settings, adapter: Any, *, path: str, symbol: str, timeframes: Sequence[Timeframe],
          start: dt.date, end: dt.date, want_server: str | None = None,
          emit: Callable[[dict[str, Any]], None] = lambda _: None,
          sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Attach with ``adapter``, fill ``timeframes`` for the UTC days ``start..end``; always disconnects."""
    from .consoles import path_key
    from .data.servers import server_slug
    from .data.timezone import OffsetError
    from .mt5_adapter import Mt5Error
    from .tools.live_system import open_market

    try:
        status = adapter.connect()
        if status.state != "connected":
            return {"ok": False, "error_fa": "اتصال به کنسول برقرار نشد یا حسابی در آن لاگین نیست."}
        term = adapter._call("terminal_info")  # allow-listed, read-only
        folder = getattr(term, "path", None)
        if folder and path_key(folder) != path_key(Path(path).parent):
            return {"ok": False, "error_fa": "کنسول دیگری پاسخ داد؛ داده‌ای دریافت نشد."}
        server = str(status.server or "")
        if not server:
            return {"ok": False, "error_fa": "نام سرور بروکر از کنسول خوانده نشد."}
        if want_server and server_slug(want_server) != server_slug(server):
            return {"ok": False, "error_fa": f"کنسول انتخاب‌شده به سرور «{server}» وصل است، ولی در بک‌تست سرور "
                                             f"«{want_server}» انتخاب شده. کنسول را در تنظیمات عوض کنید یا سرور "
                                             "داده را روی «خودکار» بگذارید."}
        market, name = open_market(settings, adapter, server, symbol)
        now = pd.Timestamp(adapter.clock())
        t0 = pd.Timestamp(start.isoformat(), tz="UTC")
        t1 = pd.Timestamp(end.isoformat(), tz="UTC") + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
        days = [d for d in weekdays(start, end) if d <= now.date()]
        series, missing, first = [], {}, {}
        for i, tf in enumerate(timeframes):
            emit({"event": "step", "timeframe": tf.value, "done": i, "total": len(timeframes)})
            added = failed = 0
            gone: list[str] | None = None
            for attempt in range(RETRIES):
                if attempt:
                    sleep(RETRY_WAIT_S)
                try:
                    res = market.fill_range(name, tf, t0.to_pydatetime(), t1.to_pydatetime())
                except OffsetError as exc:
                    logger.warning("fetch bars %s %s: %s", name, tf.value, exc)
                    return {"ok": False, "error_fa": "ساعت سرور بروکر با کش موجود نمی‌خواند یا مشخص نشد؛ برای حفظ "
                                                     "درستی داده چیزی نوشته نشد."}
                except Mt5Error as exc:
                    logger.warning("fetch bars %s %s failed: %s", name, tf.value, exc)
                    if attempt < RETRIES - 1:
                        continue
                    return {"ok": False, "error_fa": f"کنسول برای {name} {tf.value} در این بازه داده‌ای نداد."}
                added, failed = added + res.rows_added, res.failed_chunks
                cached = market.cache.read(name, tf)
                frame = cached[0] if cached else None
                left = missing_days(frame, days)
                if is_dev_mode():
                    logger.debug("fetch bars %s %s try %d: +%d rows, %d day(s) missing, %d failed chunk(s)", name,
                                 tf.value, attempt + 1, res.rows_added, len(left), failed)
                if not left and not failed:
                    gone = left
                    break
                gone = left
            missing[tf.value] = gone or []
            first[tf.value] = str(frame["time"].iloc[0].date()) if frame is not None and len(frame) else None
            series.append({"timeframe": tf.value, "added": added, "failed_chunks": failed})
        return {"ok": True, "server": server, "symbol": name, "series": series, "missing": missing, "first": first,
                "days": len(days)}
    finally:
        try:
            adapter.shutdown()
        except Exception:
            if is_dev_mode():
                logger.debug("fetch bars: shutdown failed", exc_info=True)


def fetch_child(path: str, request: str) -> int:
    """``--fetch-bars PATH REQUEST_JSON``. Refuses a console that is not running (it would be started otherwise)."""
    from .consoles import console_settings, path_key, running_terminal_paths

    def emit(row: dict[str, Any]) -> None:
        print(json.dumps(row), flush=True)

    if path_key(path) not in {path_key(p) for p in running_terminal_paths()}:
        result: dict[str, Any] = {"ok": False, "error_fa": "کنسول باز نیست."}
    else:
        from .config import get_settings
        from .mt5_adapter import Mt5Adapter

        try:
            req = json.loads(request)
            settings = get_settings().model_copy(update={"data_dir": Path(req["data_dir"])})
            settings = console_settings(settings, path)
            result = fetch(settings, Mt5Adapter(settings, attempts=1), path=path, symbol=req["symbol"],
                           timeframes=[Timeframe.parse(t) for t in req["timeframes"]],
                           start=dt.date.fromisoformat(req["start"]), end=dt.date.fromisoformat(req["end"]),
                           want_server=req.get("server"), emit=emit)
        except Exception as exc:  # noqa: BLE001 - reported to the page; never the arguments of the connection
            if is_dev_mode():
                logger.debug("fetch bars failed", exc_info=True)
            result = {"ok": False, "error_fa": f"دریافت داده ناموفق بود ({type(exc).__name__})."}
    emit(result)
    return 0 if result["ok"] else 1


# ---------------------------------------------------------------------------------------------- the parent

def _child_argv(path: str, request: str) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, FETCH_FLAG, path, request]
    return [sys.executable, "-m", "alpha_engine", FETCH_FLAG, path, request]


class BarsFetcher:
    """One background fetch at a time; ``status()`` is polled by the page."""

    def __init__(self, data_dir: Path | str, *, popen: Callable[..., Any] = subprocess.Popen,
                 timeout_s: float = FETCH_TIMEOUT_S) -> None:
        self.data_dir = Path(data_dir)
        self._popen, self._timeout = popen, timeout_s
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._proc: Any = None
        self._job: dict[str, Any] | None = None

    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict[str, Any]:
        return {"running": self.running(), "job": dict(self._job) if self._job else None}

    def start(self, console: Any, *, symbol: str, timeframes: Sequence[Timeframe], start: dt.date, end: dt.date,
              server: str | None = None) -> dict[str, Any]:
        today = pd.Timestamp.now(tz="UTC").date()
        if end < start:
            raise FetchError("روز پایان باید بعد از روز شروع باشد.")
        if start > today:
            raise FetchError("روز شروع در آینده است.")
        if (end - start).days + 1 > MAX_FETCH_DAYS:
            raise FetchError(f"حداکثر {MAX_FETCH_DAYS} روز در یک دریافت.")
        end = min(end, today)
        if not weekdays(start, end):
            raise FetchError("در این بازه هیچ روز معاملاتی (دوشنبه تا جمعه) نیست.")
        request = json.dumps({"data_dir": str(self.data_dir.resolve()), "symbol": symbol, "server": server,
                              "timeframes": [t.value for t in timeframes], "start": start.isoformat(),
                              "end": end.isoformat()})
        with self._lock:
            if self.running():
                raise FetchError("یک دریافت داده در حال اجراست؛ صبر کنید تا تمام شود.", 409)
            self._job = {"state": "running", "console": console.name, "from_date": start.isoformat(),
                         "to_date": end.isoformat(), "step": None, "result": None, "error_fa": None}
            self._thread = threading.Thread(target=self._run, args=(console.path, request), name="bars-fetch",
                                            daemon=True)
            self._thread.start()
        return self.status()

    def wait(self, timeout: float = 30.0) -> bool:
        if self._thread is not None:
            self._thread.join(timeout)
        return not self.running()

    def stop(self) -> None:
        """App shutdown: end our own child (the cache writes are atomic)."""
        proc = self._proc
        if proc is not None and self.running():
            proc.kill()

    def _run(self, path: str, request: str) -> None:
        job = self._job
        assert job is not None
        result: dict[str, Any] | None = None
        timer: threading.Timer | None = None
        timed_out = threading.Event()
        try:
            proc = self._proc = self._popen(
                _child_argv(path, request), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, cwd=str(Path(__file__).resolve().parents[1]),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

            def expire() -> None:
                timed_out.set()
                proc.kill()

            timer = threading.Timer(self._timeout, expire)
            timer.daemon = True
            timer.start()
            for raw in proc.stdout:
                try:
                    row = json.loads(raw.decode("utf-8"))
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                if row.get("event") == "step":
                    job["step"] = {k: row.get(k) for k in ("timeframe", "done", "total")}
                elif "ok" in row:
                    result = row
            proc.wait()
        except OSError as exc:
            result = {"ok": False, "error_fa": f"دریافت داده اجرا نشد ({type(exc).__name__})."}
        finally:
            if timer is not None:
                timer.cancel()
            self._proc = None
        if result is None:
            result = {"ok": False, "error_fa": "کنسول در زمان مجاز پاسخ نداد." if timed_out.is_set()
                      else "پاسخ کنسول خوانده نشد."}
        if result["ok"]:
            job["result"] = {k: v for k, v in result.items() if k != "ok"}
        else:
            job["error_fa"] = str(result.get("error_fa") or "دریافت داده ناموفق بود.")
        job["state"] = "done" if result["ok"] else "error"
        if is_dev_mode():
            logger.debug("bars fetch %s..%s: %s", job["from_date"], job["to_date"], job["state"])


__all__ = ["BarsFetcher", "FETCH_FLAG", "FetchError", "MAX_FETCH_DAYS", "fetch", "fetch_child", "missing_days",
           "weekdays"]
