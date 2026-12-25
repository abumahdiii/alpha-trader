"""Background backtest jobs of the signals page (user 2026-12-18): days x presets, silent, cancellable.

Independent of the live :class:`~alpha_engine.signals_ui.worker.SessionManager` (no MT5 at all), so a backtest can
run while a live session is on. ONE job at a time; a job is a queue of (day, preset) runs, each saved in its own
folder by :mod:`alpha_engine.signals_ui.backtests`. A failing run (no cache / no block file for that day) is saved
as ``failed`` with a Persian message and the job goes on. Cancel stops between decision bars; the run in progress
is saved as ``cancelled``.

Every run uses the settings page's account settings, stop rules and account rules
(:func:`~alpha_engine.signals_ui.store.session_overrides`, stored as a snapshot in ``meta.json``). The shared daily
account loss limit applies to the run alone (no carry from other runs). No alert of any kind is sent: the runner
gets a :class:`QuietNotifier` (no toast, no beep, nothing in the live event log).

News pause (P9): when the calendar's pause is on, ``entry_filter_for(day)`` (set by the signals app) gives the
filter of that day built from the cached / imported calendar; ``meta.json`` stores it as ``news_pause`` (windows,
sha256, whether the calendar covered the day) and the summary counts the refused signals (``pause_refused``).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pandas as pd

from ..config import Settings
from ..data.cache import OhlcvCache
from ..data.servers import LEGACY_SERVER, ServerDataError, pick_backtest_server
from ..data.symbols import validate_symbol_name
from ..logging_setup import get_logger, is_dev_mode
from ..systems.base import TradingSystem
from ..systems.live import Journal, LiveRefused, LiveSystemRunner, ReplayFeed, day_bounds, run_replay
from ..systems.runner import SystemRunError, load_inputs
from ..tools.live_system import load_replay_frames
from . import backtests as bt
from . import store

logger = get_logger(__name__)

MAX_DAYS = 62
MAX_RUNS = 400
SESSION_ID = "bt"


class QuietNotifier:
    """Backtests never alert (user 2026-12-18): no toast, no beep, no browser notification; counts for tests."""

    def __init__(self) -> None:
        self.calls = 0

    def notify(self, title: str, body: str, *, kind: str, **_: Any) -> None:
        self.calls += 1


def _settings_key(overrides: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(overrides, sort_keys=True, default=str).encode()).hexdigest()[:12]


class BacktestManager:
    def __init__(self, settings: Settings, system: TradingSystem, *, default_symbol: str = "XAUUSD.x") -> None:
        self.settings = settings
        self.system = system
        self.default_symbol = default_symbol
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._cancel = threading.Event()
        self._job: dict[str, Any] | None = None
        # news pause (P9): day -> entry filter of that day (None = pause off); set by the signals app
        self.entry_filter_for: Callable[[dt.date], Any] | None = None

    @property
    def data_dir(self) -> Path:
        return Path(self.settings.data_dir)

    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------------------------------------ public
    def start(self, *, from_date: str, to_date: str | None, presets: Sequence[str], start_local: str | None = None,
              end_local: str | None = None, blocks_pref: str = "channel", blocks_file: str | None = None,
              symbol: str | None = None, server: str | None = None, keep_open: bool = False) -> dict[str, Any]:
        """``server``: whose cached prices are replayed (None = an xChief server with data, else the legacy SGB cache;
        :func:`~alpha_engine.data.servers.pick_backtest_server`). Every run records it in ``meta.json``.
        ``keep_open`` (user 2026-12-25): the end hour only ends NEW entries; open positions run on to their SL/TP or
        the end of the trading day (False = they are closed at the end hour)."""
        with self._lock:
            if self.running():
                raise bt.BacktestError(["یک بک‌تست در حال اجراست؛ صبر کنید تا تمام شود یا آن را لغو کنید."], 409)
            try:
                d0 = store.parse_day(from_date)
                d1 = store.parse_day(to_date) if to_date else d0
                sym = validate_symbol_name(symbol or self.default_symbol)
            except store.StoreError as exc:
                raise bt.BacktestError(exc.messages_fa) from None
            except ValueError as exc:
                raise bt.BacktestError([f"ورودی نامعتبر: {exc}"]) from None
            if d1 < d0:
                raise bt.BacktestError(["روز پایان باید بعد از روز شروع باشد."])
            days = [d0 + dt.timedelta(days=i) for i in range((d1 - d0).days + 1)]
            days = [d for d in days if d.weekday() < 5]  # no gold trading day on Sat/Sun
            if not days:
                raise bt.BacktestError(["در این بازه هیچ روز معاملاتی (دوشنبه تا جمعه) نیست."])
            if len(days) > MAX_DAYS:
                raise bt.BacktestError([f"حداکثر {MAX_DAYS} روز در یک اجرا."])
            presets = list(dict.fromkeys(presets))
            bad = [p for p in presets if p not in self.system.live_presets]
            if not presets or bad:
                raise bt.BacktestError([f"پریست نامعتبر: {', '.join(bad) or '-'} (حداقل یک پریست لایو انتخاب کنید)."])
            if len(days) * len(presets) > MAX_RUNS:
                raise bt.BacktestError([f"حداکثر {MAX_RUNS} اجرا (روز × پریست) در یک بار."])
            if blocks_pref not in bt.BLOCK_PREFS + ("file",):
                raise bt.BacktestError([f"اولویت فایل بلوک نامعتبر: {blocks_pref}"])
            if blocks_pref == "file":
                if len(days) != 1 or not blocks_file:
                    raise bt.BacktestError(["انتخاب یک فایل بلوک مشخص فقط برای اجرای یک‌روزه است."])
                try:
                    store.resolve_blocks_file(self.data_dir, self.system.name, blocks_file)
                except store.StoreError as exc:
                    raise bt.BacktestError(exc.messages_fa) from None
            try:
                data_server, data_symbol = pick_backtest_server(self.data_dir, sym, self.system.timeframes, server)
            except ServerDataError as exc:
                raise bt.BacktestError(exc.messages_fa) from None
            saved = store.read_ui_settings(self.data_dir, self.system.name)
            tz = str(saved.get("display_tz") or "Asia/Tehran")
            bt.zone(tz)  # validates
            if keep_open and not end_local:
                raise bt.BacktestError(["برای باز ماندن پوزیشن‌ها بعد از ساعت پایان، ساعت پایان را مشخص کنید."])
            for hm in (start_local, end_local):
                if hm:
                    bt._parse_hm(hm)
            now = pd.Timestamp.now(tz="UTC")
            job_id = now.strftime("%Y%m%dT%H%M%SZ")
            queue = [(d, p) for d in days for p in presets]
            self._job = {"job_id": job_id, "state": "running", "total": len(queue), "done": 0, "failed": 0,
                         "current": None, "bar": 0, "bars": 0, "run_ids": [], "errors": [], "started_utc":
                         now.strftime("%Y-%m-%dT%H:%M:%SZ"), "finished_utc": None, "tz": tz,
                         "request": {"from_date": d0.isoformat(), "to_date": d1.isoformat(), "presets": presets,
                                     "start_local": start_local, "end_local": end_local, "keep_open": keep_open,
                                     "blocks_pref": blocks_pref, "blocks_file": blocks_file, "symbol": sym,
                                     "server": data_server, "data_symbol": data_symbol}}
            self._cancel.clear()
            self._thread = threading.Thread(target=self._run_job, name="backtest-job",
                                            args=(queue, saved, tz, sym, start_local, end_local, blocks_pref,
                                                  blocks_file, job_id, data_server, data_symbol, keep_open),
                                            daemon=True)
            self._thread.start()
            if is_dev_mode():
                logger.debug("backtest job %s: %d day(s) x %d preset(s), window %s..%s %s, blocks %s, data %s/%s",
                             job_id, len(days), len(presets), start_local, end_local, tz, blocks_pref, data_server,
                             data_symbol)
            return self.status()

    def cancel(self) -> dict[str, Any]:
        self._cancel.set()
        return self.status()

    def wait(self, timeout: float = 60.0) -> bool:
        t = self._thread
        if t is not None:
            t.join(timeout)
        return not self.running()

    def status(self) -> dict[str, Any]:
        job = dict(self._job) if self._job else None
        return {"running": self.running(), "job": job}

    # ------------------------------------------------------------------------------------------ internals
    def _run_job(self, queue: list[tuple[dt.date, str]], saved: dict[str, Any], tz: str, symbol: str,
                 start_local: str | None, end_local: str | None, blocks_pref: str, blocks_file: str | None,
                 job_id: str, data_server: str | None = None, data_symbol: str | None = None,
                 keep_open: bool = False) -> None:
        assert self._job is not None
        try:
            for day, preset in queue:
                if self._cancel.is_set():
                    self._job["state"] = "cancelled"
                    break
                self._job.update(current={"day": day.isoformat(), "preset": preset}, bar=0, bars=0)
                run_id = self.run_one(day, preset, saved=saved, tz=tz, symbol=symbol, start_local=start_local,
                                      end_local=end_local, blocks_pref=blocks_pref, blocks_file=blocks_file,
                                      job_id=job_id, server=data_server, data_symbol=data_symbol, keep_open=keep_open)
                self._job["run_ids"].append(run_id)
                self._job["done"] += 1
            else:
                self._job["state"] = "done"
            if self._cancel.is_set():
                self._job["state"] = "cancelled"
        except Exception as exc:  # noqa: BLE001 - never let the thread die silently
            logger.warning("backtest job %s failed: %s", job_id, exc)
            if is_dev_mode():
                logger.debug("backtest job failure", exc_info=True)
            self._job["state"] = "error"
            self._job["errors"].append(f"خطای داخلی: {exc}")
        finally:
            self._job["current"] = None
            self._job["finished_utc"] = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ")

    def _progress(self, done: int, total: int) -> None:
        if self._job is not None:
            self._job["bar"], self._job["bars"] = done, total

    def run_one(self, day: dt.date, preset: str, *, saved: dict[str, Any], tz: str, symbol: str,
                start_local: str | None, end_local: str | None, blocks_pref: str = "channel",
                blocks_file: str | None = None, job_id: str | None = None,
                now: pd.Timestamp | None = None, server: str | None = None, data_symbol: str | None = None,
                keep_open: bool = False) -> str:
        """Run and save one (day, preset); returns its run id (status done / failed / cancelled). ``server`` /
        ``data_symbol``: the cache read (None = the legacy SGB cache and ``symbol`` itself)."""
        cache = OhlcvCache(self.data_dir, server=server)
        data_symbol = data_symbol or symbol
        now = now if now is not None else pd.Timestamp.now(tz="UTC")
        root = bt.backtests_dir(self.data_dir, self.system.name)
        taken = {p.name for p in root.iterdir()} if root.is_dir() else set()
        run_id = bt.new_run_id(now, day, preset, taken)
        folder = root / run_id
        folder.mkdir(parents=True, exist_ok=False)
        overrides = store.session_overrides(self.system, preset, saved)
        day_loss_pct = float(saved["day_loss_pct"]) if saved.get("day_loss_pct_enabled") else 0.0
        pause = self.entry_filter_for(day) if self.entry_filter_for is not None else None
        pause_info = pause.describe() if pause is not None else None
        key_parts: dict[str, Any] = {**overrides, "day_loss_pct": day_loss_pct}
        if pause_info is not None:  # only then: the settings keys of runs without the pause stay as before
            key_parts["news_pause"] = [pause_info["before_min"], pause_info["after_min"], pause_info["currencies"]]
        if keep_open:  # only then: other runs keep their settings key
            key_parts["keep_open"] = True
        meta: dict[str, Any] = {
            "run_id": run_id, "job_id": job_id, "status": "running", "created_utc": bt._iso(now),
            "system": self.system.name, "system_version": self.system.version, "preset": preset,
            "preset_name_fa": self.system.preset_names_fa.get(preset), "symbol": symbol, "day": day.isoformat(),
            "tz": tz, "start_local": start_local, "end_local": end_local, "keep_open": keep_open,
            "signal_only": True,
            "settings_snapshot": {k: saved.get(k) for k in store.UI_SETTINGS_DEFAULTS if k not in ("preset", "blocks_file",
                                                                                               "console")},
            "overrides": overrides, "settings_key": _settings_key(key_parts), "news_pause": pause_info,
            "day_loss_pct": day_loss_pct or None, "blocks_pref": blocks_pref,
            # whose prices were replayed (section 1.3: caches per server); the legacy cache is the SGB server's
            "data_server": cache.server or LEGACY_SERVER, "data_symbol": data_symbol,
        }
        bt.write_json(folder / "meta.json", meta)
        notifier = QuietNotifier()
        try:
            name = blocks_file if blocks_pref == "file" else bt.pick_blocks(self.data_dir, self.system.name, day,
                                                                            blocks_pref)
            if not name:
                raise bt.BacktestError([f"فایل بلوک روز {day.isoformat()} پیدا نشد."])
            path = store.resolve_blocks_file(self.data_dir, self.system.name, name)
            inputs = load_inputs(self.system, {"blocks": path})
            frames = load_replay_frames(cache, self.system, data_symbol, day)
            # default window = the day's first .. last cached M1 bar (the trading hours of that day)
            m1 = frames[self.system.fill_timeframe]
            default = day_bounds(day)
            if not m1.empty:
                default = (bt.utc_ts(m1["time"].iloc[0]), bt.utc_ts(m1["time"].iloc[-1]) + pd.Timedelta(minutes=1))
            start_utc, end_utc = bt.local_window(day, start_local, end_local, tz, default=default)
            entries_until = end_utc if keep_open else None
            if keep_open:  # the run itself goes on to the end of the trading day
                end_utc = max(end_utc, default[1])
            spec_entry = cache.read_spec(data_symbol)
            journal = Journal(folder, SESSION_ID, fresh=True)
            balance = float(overrides.get("initial_balance") or 1000.0)
            runner = LiveSystemRunner(self.system, preset=preset, symbol=symbol, inputs=inputs, day=day,
                                      started_at=start_utc, journal=journal, notifier=notifier,
                                      symbol_spec=spec_entry[0] if spec_entry else None, replay=True,
                                      start_mode="now", overrides=overrides, end_at=end_utc,
                                      day_limit_usd=balance * day_loss_pct / 100.0 if day_loss_pct else 0.0,
                                      day_start_balance=balance if day_loss_pct else None, entry_filter=pause,
                                      entries_until=entries_until)
            meta.update(blocks_file=name, blocks_sha256=inputs["blocks"].sha256, params=runner.params,
                        params_hash=runner.params_hash, costs=runner.costs.to_dict(), start_utc=bt._iso(start_utc),
                        end_utc=bt._iso(end_utc), start_local_resolved=bt.fmt_local(start_utc, tz),
                        end_local_resolved=bt.fmt_local(end_utc, tz),
                        entries_until_utc=bt._iso(entries_until) if entries_until is not None else None)
            run_replay(runner, ReplayFeed(frames, self.system.decision_timeframe, day),
                       should_stop=self._cancel.is_set, progress=self._progress)
            cancelled = not runner.finished
            trades = runner.session.trades
            bt.write_trades(folder / "trades.csv", trades)
            summary = bt.summarize(trades, balance, signals=len(runner.session.placed_log),
                                   stop_reasons=runner.daily_stop_reasons_fa, start_utc=runner.run.start)
            summary.update(hedge_refused=runner.session.hedge_refused, risk_refused=runner.session.risk_refused)
            if pause is not None:
                summary["pause_refused"] = runner.session.pause_refused
            bt.write_json(folder / "summary.json", summary)
            meta["status"] = "cancelled" if cancelled else "done"
        except (bt.BacktestError, store.StoreError, SystemRunError, LiveRefused) as exc:
            meta.update(status="failed", error_fa=" ".join(exc.messages_fa))
            self._note_failure(day, preset, meta["error_fa"])
        except Exception as exc:  # noqa: BLE001 - one bad day must not stop the job
            logger.warning("backtest run %s failed: %s", run_id, exc)
            if is_dev_mode():
                logger.debug("backtest run failure", exc_info=True)
            meta.update(status="failed", error_fa=f"خطای داخلی: {exc}")
            self._note_failure(day, preset, meta["error_fa"])
        meta["finished_utc"] = bt._iso(pd.Timestamp.now(tz="UTC"))
        meta["alerts_suppressed"] = notifier.calls
        bt.write_json(folder / "meta.json", meta)
        if is_dev_mode():
            logger.debug("backtest run %s %s %s: %s (%d alert(s) suppressed)", run_id, day, preset, meta["status"],
                         notifier.calls)
        return run_id

    def _note_failure(self, day: dt.date, preset: str, message: str) -> None:
        if self._job is not None:
            self._job["failed"] += 1
            self._job["errors"].append(f"{day.isoformat()} {self.system.preset_names_fa.get(preset, preset)}: "
                                       f"{message}")


__all__ = ["BacktestManager", "QuietNotifier"]
