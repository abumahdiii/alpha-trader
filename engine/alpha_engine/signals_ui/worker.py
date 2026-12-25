"""Background session of the signals UI: ONE live (or replay) suggestion session at a time (signal-only).

The worker reuses the CLI pieces unchanged -- :func:`alpha_engine.tools.live_system.build_live_runner` (runner +
journal exactly as the CLI builds them), :func:`~alpha_engine.tools.live_system.connect_live_feed` (read-only MT5
attach) and the loops :func:`~alpha_engine.systems.live.run_live` / :func:`~alpha_engine.systems.live.run_replay`
-- and only adds:

* :class:`EventLog`: an in-memory, sequence-numbered list of alerts and console lines the page polls
  (``/api/events?after=<seq>``);
* :class:`UiNotifier`: every alert goes to the event log AND to the usual notifier (console + beep + Windows toast,
  the same alerts as the CLI);
* a stop flag: the live loop checks it before every wait/poll and its waits are ``Event.wait`` (a Stop is
  immediate); a replay with a speed stops between bars. On Stop the interim day summary is printed, as on Ctrl+C;
* :meth:`SessionManager.refresh` ("check now"): wakes the live loop for an immediate poll and returns the market
  picture (:meth:`LiveSystemRunner.market_view`) once that poll is done;
* account settings (balance, open-risk budget) from the settings page passed to the runner as overrides;
* the shared daily account loss limit (``day_loss_pct``, user 2026-12-15): at every start (fresh, continue, replay)
  the loss of the day's earlier sessions (:func:`~alpha_engine.signals_ui.store.day_carry`, without the sessions a
  "continue" rebuilds) is carried into the runner; a start is refused when it already used the whole limit, and the
  status reports ``day_guard`` (limit, carry, this session's closed P&L). Example: base 2500, 7 % -> 175.00; the
  morning lost 180.00 -> an evening start is refused until the next UTC day (03:30 Tehran);
* account discipline (P10, :mod:`.discipline`): every live session counts for an account; day / week / month loss
  caps and profit targets warn (page, toast, Telegram) and, once reached, label the new suggestions «بعد از حد» and
  hold new automatic orders for the rest of the period (``status.discipline``).

The day ends at 24:00 UTC exactly as in the CLI; then the session is over (``ended_reason = "day_end"``) and a new
day needs a new start (with that day's block file).
"""

from __future__ import annotations

import datetime as dt
import io
import logging
import sys
import threading
from collections import deque
from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pandas as pd

from .. import consoles
from ..config import Settings
from ..data.cache import OhlcvCache
from ..data.schema import iso_z
from ..data.symbols import validate_symbol_name
from ..logging_setup import ROOT_LOGGER_NAME, get_logger, is_dev_mode
from ..systems.account import STOP_DAY_LOSS
from ..systems.base import TradingSystem
from ..systems.live import (
    ConsoleNotifier,
    LiveLoopState,
    LiveRefused,
    LiveSystemRunner,
    Notifier,
    accepts_en,
    accepts_toast,
    ReplayFeed,
    ToastNotifier,
    run_live,
    run_replay,
)
from ..systems.registry import default_registry
from ..systems.runner import SystemRunError, load_inputs
from ..tools.live_system import _parse_hm, build_live_runner, connect_live_feed, load_replay_frames
from ..trade_bridge import TradeBridge, TradeError
from . import discipline, store
from .backtests import BacktestError, local_to_utc
from .discipline_rules import AFTER_LIMIT_FA

logger = get_logger(__name__)

DEFAULT_SYSTEM = "price_blocks"
DEFAULT_SYMBOL = "XAUUSD.x"
EVENT_LOG_SIZE = 3000
DAY_END_MESSAGE_FA = "روز تمام شد؛ فایل بلوک روز جدید را انتخاب و شروع کنید."
DAY_LIMIT_EPS = 1e-9


class StartRefused(ValueError):
    """``status_code`` 400 (bad request / refused inputs) or 409 (a session is already running)."""

    def __init__(self, messages_fa: list[str], status_code: int = 400) -> None:
        self.messages_fa = list(messages_fa)
        self.status_code = status_code
        super().__init__("\n".join(self.messages_fa))


class _StopRequested(Exception):
    pass


def _now_iso() -> str:
    return pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------------------------- event log

class EventLog:
    """Thread-safe ring of ``{seq, time_utc, kind, title, body}`` (seq strictly increasing, never reused).

    Listeners (:meth:`subscribe`, e.g. the Telegram bot) get a copy of every new event, after the lock; they must be
    quick and a failing listener never breaks the caller."""

    def __init__(self, size: int = EVENT_LOG_SIZE) -> None:
        self._items: deque[dict[str, Any]] = deque(maxlen=size)
        self._seq = 0
        self._lock = threading.Lock()
        self._listeners: list[Callable[[dict[str, Any]], None]] = []

    def add(self, kind: str, title: str, body: str = "", **extra: Any) -> int:
        with self._lock:
            self._seq += 1
            item = {"seq": self._seq, "time_utc": _now_iso(), "kind": kind, "title": title, "body": body, **extra}
            self._items.append(item)
            seq, listeners = self._seq, list(self._listeners)
        for listener in listeners:
            try:
                listener(dict(item))
            except Exception:  # noqa: BLE001 - a listener must never break the session
                if is_dev_mode():
                    logger.debug("signals ui: event listener failed", exc_info=True)
        return seq

    def subscribe(self, listener: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def unsubscribe(self, listener: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def since(self, after: int, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            items = [dict(i) for i in self._items if i["seq"] > after]
        return items[-limit:] if len(items) > limit else items

    @property
    def last_seq(self) -> int:
        return self._seq


@dataclass
class UiNotifier:
    """Alert -> event log, then the usual notifier (console/beep/toast). A notifier failure never breaks the loop."""

    log: EventLog
    inner: Notifier | None
    session_id: str = ""
    # notification settings of the settings page (user 2026-12-18), read at EVERY alert so a change applies at once:
    # notify_toast_enabled (Windows toast) / notify_sound_enabled (beep); the page row is always written
    prefs: Callable[[], Mapping[str, Any]] | None = None
    # account discipline of the live session (P10): labels suggestions made after a limit, re-checked after results
    discipline: discipline.Monitor | None = None

    def _target(self) -> Notifier | None:
        target = self.inner
        if target is None or self.prefs is None:
            return target
        try:
            p = self.prefs()
        except Exception:  # noqa: BLE001 - unreadable settings: notify as before
            if is_dev_mode():
                logger.debug("signals ui: notification settings unreadable", exc_info=True)
            return target
        if not p.get("notify_toast_enabled", True) and isinstance(target, ToastNotifier):
            target = target.console  # console line (+ beep) only
        if not p.get("notify_sound_enabled", True):
            if isinstance(target, ToastNotifier):
                target = replace(target, console=replace(target.console, beep=None))
            elif isinstance(target, ConsoleNotifier):
                target = replace(target, beep=None)
        return target

    def notify(self, title: str, body: str, *, kind: str, en: str | None = None,
               toast: tuple[str, str] | None = None, data: Mapping[str, Any] | None = None) -> None:
        # the page keeps the full text; ``alert`` + the short text and the structured row (journal fields) are for
        # the event listeners (Telegram)
        fields: dict[str, Any] = {"alert": True}
        monitor = self.discipline
        if monitor is not None and kind == "order" and data is not None and data.get("order_id"):
            labels = monitor.label(str(data["order_id"]))
            if labels:
                tag = f"«{AFTER_LIMIT_FA}» "
                title = tag + title
                body = f"{body}\n{AFTER_LIMIT_FA}: {'، '.join(labels)} — معامله خودکار انجام نمی‌شود."
                toast = (tag + toast[0], toast[1]) if toast is not None else None
                data = {**data, "after_limit": labels}
                fields["after_limit"] = labels
        if toast is not None:
            fields["short"] = list(toast)
        if data is not None:
            fields["data"] = dict(data)
        self.log.add(kind, title, body, session_id=self.session_id, **fields)
        target = self._target()
        if target is None:
            if monitor is not None and kind in ("exit", "partial"):
                monitor.evaluate(force=True)
            return
        extra: dict[str, Any] = {}
        if en is not None and accepts_en(target):
            extra["en"] = en
        if toast is not None and accepts_toast(target):
            extra["toast"] = toast
        try:
            target.notify(title, body, kind=kind, **extra)
        except Exception:
            logger.warning("signals ui: notifier failed for %s", kind)
            if is_dev_mode():
                logger.debug("notifier failure", exc_info=True)
        finally:
            if monitor is not None and kind in ("exit", "partial"):
                monitor.evaluate(force=True)  # a result changed the P&L: warn now, not at the next page poll


class LogStream(io.TextIOBase):
    """``print(..., file=stream)`` target: each line becomes a ``log`` event and is echoed to the console."""

    def __init__(self, log: EventLog, echo: Any = None) -> None:
        super().__init__()
        self._log = log
        self._echo = echo
        self._buf = ""

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        if self._echo is not None:
            try:
                self._echo.write(text)
                self._echo.flush()
            except (OSError, ValueError, UnicodeError):
                pass
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                self._log.add("log", line.strip())
        return len(text)


class _ErrorHandler(logging.Handler):
    """WARNING+ records of the ``alpha_engine`` loggers -> ``error`` events (message only, already redacted)."""

    def __init__(self, log: EventLog) -> None:
        super().__init__(level=logging.WARNING)
        self._log = log

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._log.add("error", record.getMessage())
        except Exception:  # a log handler must never raise
            pass


# ---------------------------------------------------------------------------------------------- manager

def _default_notifier(no_toast: bool) -> Notifier:
    console = ConsoleNotifier(out=sys.stdout)
    return console if no_toast else ToastNotifier(console=console)


class SessionManager:
    """Owns the one background session; every public method is thread-safe."""

    def __init__(self, settings: Settings, *, system: TradingSystem | None = None,
                 notifier_factory: Callable[[], Notifier | None] | None = None,
                 adapter_factory: Callable[[], Any] | None = None, replay_speed: float = 0.0,
                 echo: Any = None, no_toast: bool = False,
                 bridge_factory: Callable[..., TradeBridge] = TradeBridge) -> None:
        sys_obj = system or default_registry.get(DEFAULT_SYSTEM)
        if not isinstance(sys_obj, TradingSystem):
            raise TypeError(f"{DEFAULT_SYSTEM} is not an order-based trading system")
        self.settings = settings
        self.system: TradingSystem = sys_obj
        self.log = EventLog()
        self._notifier_factory = notifier_factory or (lambda: _default_notifier(no_toast))
        self._adapter_factory = adapter_factory
        self.replay_speed = float(replay_speed)
        self._echo = echo if echo is not None else sys.stdout
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()  # set by stop() and refresh(): ends the current wait of the live loop
        self._refresh = threading.Event()
        self._thread: threading.Thread | None = None
        self._runner: LiveSystemRunner | None = None
        self._loop_state = LiveLoopState()
        self._info: dict[str, Any] = {}
        self._day_guard: dict[str, Any] = {}  # shared daily account limit of the current session ({} = off)
        self._mt5: dict[str, Any] = {"state": "not_used"}
        self._trade: dict[str, Any] | None = None  # trade permission of the current session (None = signal only)
        self._console: str | None = None  # the ONE console of the live session (None = MT5_TERMINAL_PATH)
        self._bridge_factory = bridge_factory
        self._bridge: TradeBridge | None = None  # real orders of the current (or last) permitted session
        self._handler: _ErrorHandler | None = None
        # news pause (P9): called at every start, returns the entry filter of the new session (None = pause off);
        # set by the signals app from the calendar settings
        self.entry_filter_factory: Callable[[], Any] | None = None
        self._discipline: discipline.Monitor | None = None  # account discipline of the live session (P10)

    @property
    def data_dir(self) -> Path:
        return Path(self.settings.data_dir)

    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def new_notifier(self) -> Notifier | None:
        """A fresh console / beep / toast notifier like a session's (the calendar warnings use one too)."""
        return self._notifier_factory()

    # ------------------------------------------------------------------------------------ start
    def start(self, *, preset: str, blocks_file: str, mode: str = "live", replay_date: str | None = None,
              from_time: str | None = None, symbol: str | None = None,
              overrides: dict[str, Any] | None = None, resume: str = "fresh",
              day_loss_pct: float | None = None, day_account: str = "ask",
              trade_gate: Callable[[], tuple[dict[str, Any] | None, dict[str, Any] | None]] | None = None,
              console: str | None = None, entry_end: tuple[str, str] | None = None,
              account_hint: tuple[str | None, str | None] | None = None) -> dict[str, Any]:
        """``resume`` (live only; user decision 2026-12-11): ``fresh`` = start from now; ``continue`` = continue the
        day's latest session (same orders, busy blocks, open risk, daily counts); ``ask`` = when that session left
        orders/positions open, start nothing and return ``choice_needed`` so the page can ask the user.
        ``day_loss_pct`` (None/0 = off): the shared daily account loss limit, % of the day-start balance.
        ``day_account`` (user decision 2026-12-15; only with ``day_loss_pct`` and earlier sessions that day, never on
        "continue", which keeps the continued session's group): ``ask`` = return ``day_account_choice`` so the page
        asks which account this session is for; ``new`` = another account (own group, from zero); a group id = the
        same account as that group (refused when its limit is already used).
        ``trade_gate`` (live only, roadmap E4) is called last, when nothing else is left to ask: it returns
        ``(permission, question)``; a question starts nothing and is returned as ``trade_choice``. With a permission
        the executor is started (E5) and the volumes are sized on the SMALLER of the balance setting and the real
        equity; a session whose executor does not start is refused, never silently run without trading.
        ``console`` (live only; safety rule section 1.3): the path of the ONE console the prices are read from; the
        executor uses the permission's console, which the caller checked to be the same. None = ``MT5_TERMINAL_PATH``.
        ``entry_end`` (``("HH:MM", time zone)``, user 2026-12-25; None = off): from that time on no new entry, open
        positions are followed to their SL/TP. On "continue" see :meth:`_entries_until`.
        ``account_hint`` (live only, P10): ``(account key, masked login)`` of the saved permission when it belongs to
        this console: a signal-only session then counts for the same account as the trading ones."""
        with self._lock:
            if resume not in ("fresh", "continue", "ask"):
                raise StartRefused([f"حالت شروع نامعتبر: {resume}"])
            if self.running():
                raise StartRefused(["یک جلسه در حال اجراست؛ اول آن را متوقف کنید."], status_code=409)
            if mode not in ("live", "replay"):
                raise StartRefused([f"حالت نامعتبر: {mode}"])
            if preset not in self.system.live_presets:
                allowed = "، ".join(self.system.live_presets) or "هیچ"
                raise StartRefused([f"نسخه «{preset}» برای لایو مجاز نیست ({allowed})."])
            try:
                sym = validate_symbol_name(symbol or DEFAULT_SYMBOL)
                path = store.resolve_blocks_file(self.data_dir, self.system.name, blocks_file)
                replay_day = store.parse_day(replay_date) if mode == "replay" else None
                from_offset = _parse_hm(from_time or "00:00") if mode == "replay" else pd.Timedelta(0)
            except store.StoreError as exc:
                raise StartRefused(exc.messages_fa) from None
            except ValueError as exc:
                raise StartRefused([f"ورودی نامعتبر: {exc}"]) from None
            try:
                loaded = load_inputs(self.system, {"blocks": path})
            except SystemRunError as exc:
                raise StartRefused(exc.messages_fa) from None
            frames = None
            if replay_day is not None:
                try:
                    frames = load_replay_frames(OhlcvCache(self.data_dir), self.system, sym, replay_day)
                except SystemRunError as exc:
                    raise StartRefused(exc.messages_fa) from None
            notifier = UiNotifier(self.log, self._notifier_factory(),
                                  prefs=lambda: store.read_ui_settings(self.data_dir, self.system.name))
            now = pd.Timestamp.now(tz="UTC")
            entry_filter = self.entry_filter_factory() if self.entry_filter_factory is not None else None
            until = self._entries_until(entry_end, replay_day or now.date())
            built: dict[str, Any] = {}  # arguments of the last build (built again with the real equity when trading)

            def build(**kw: Any) -> tuple[LiveSystemRunner, Any]:
                built.clear()
                built.update(preset=preset, symbol=sym, inputs=loaded, settings=self.settings, notifier=notifier,
                             overrides=overrides, now=now, entry_filter=entry_filter,
                             **{"entries_until": None if kw.get("start_mode") == "continue" else until, **kw})
                return build_live_runner(self.system, **built)

            journal_day = replay_day or now.date()
            pct = float(day_loss_pct) if day_loss_pct and float(day_loss_pct) > 0 else 0.0
            own_balance = self._own_balance(preset, overrides)
            day_guard: dict[str, Any] = {}
            if replay_day is not None:
                # decided BEFORE the build: a replay journal starts fresh (the earlier replay's rows are its carry)
                day_guard, choice = self._day_account(pct, own_balance, journal_day, True, day_account)
                if choice is not None:
                    return {**self.status(), "day_account_choice": choice}
            if until is not None and until <= now and replay_day is None:
                until_fresh, until = until, None  # maybe a "continue": built without it first, checked below
            else:
                until_fresh = None
            try:
                runner, spec = build(replay_day=replay_day, from_offset=from_offset, start_mode="now",
                                     **self._day_kwargs(day_guard))
                cand = None
                if replay_day is None and resume != "fresh":
                    blocks_in = runner.inputs.get("blocks")
                    cand = store.continue_candidate(self.data_dir, self.system.name, runner.day, preset=preset,
                                                    params_hash=runner.params_hash,
                                                    blocks_sha256=blocks_in.sha256 if blocks_in is not None else None)
                if resume == "ask" and cand is not None:
                    if is_dev_mode():
                        logger.debug("signals ui: start needs a choice: %s", cand)
                    return {**self.status(), "choice_needed": cand}
                if resume == "continue":
                    if cand is None:
                        raise StartRefused(["جلسه قبلی امروز کار بازی ندارد که ادامه داده شود؛ شروع تازه بزنید."])
                    if not cand["continuable"]:
                        raise StartRefused(["ادامه جلسه قبلی ممکن نیست:", *cand["reasons_fa"]])
                    # same account as the continued session (its group); the continued sessions are replayed
                    # inside the new one: not carried
                    if pct > 0:
                        group = cand.get("day_group") or cand["session_id"]
                        carry = store.day_carry(self.data_dir, self.system.name, journal_day, group=group,
                                                exclude_sessions=tuple(cand["continues"]))
                        first = next((g["first_started_utc"] for g in store.day_groups(
                            self.data_dir, self.system.name, journal_day) if g["group"] == group), None)
                        day_guard = self._day_limit(pct, carry["day_start_balance"] or own_balance,
                                                    carry["carry_pnl"], group, first)
                        self._check_day_limit(day_guard)
                    else:
                        day_guard = {"group": cand.get("day_group") or cand["session_id"]}
                    run_from = pd.Timestamp(cand["run_start_utc"] or cand["started_at_utc"])
                    old = cand.get("entries_until_utc")
                    runner, spec = build(start_mode="continue", run_from=run_from, continues=tuple(cand["continues"]),
                                         entries_until=self._continued_until(until_fresh or until, old, now),
                                         **self._day_kwargs(day_guard))
                elif replay_day is None:
                    if until_fresh is not None:
                        raise StartRefused(["ساعت پایان سیگنال جدید امروز گذشته است؛ آن را در تنظیمات عوض یا خاموش کنید."])
                    day_guard, choice = self._day_account(pct, own_balance, journal_day, False, day_account)
                    if choice is not None:
                        return {**self.status(), "day_account_choice": choice}
                    if day_guard:  # the runner was built without the limit/group: build it again with them
                        runner, spec = build(start_mode="now", **self._day_kwargs(day_guard))
            except LiveRefused as exc:
                raise StartRefused(exc.messages_fa) from None
            permission: dict[str, Any] | None = None
            if replay_day is None and trade_gate is not None:
                permission, question = trade_gate()
                if question is not None:
                    return {**self.status(), "trade_choice": question}
            bridge: TradeBridge | None = None
            monitor: list[discipline.Monitor] = []  # set below, once the session id is known
            if permission is not None:
                bridge = self._bridge_factory(
                    permission, symbol=sym, contract_size=runner.costs.contract_size,
                    max_risk_pct=float(runner.params.get("max_open_risk_pct") or 0.0),
                    report=lambda title, body, alarm: self._trade_report(notifier, title, body, alarm),
                    hold=lambda: monitor[0].hold_reason() if monitor else None)
                try:
                    balance = round(min(bridge.connect(), own_balance), 2)
                    if resume != "continue" and balance != own_balance:
                        overrides = {**(overrides or {}), "initial_balance": balance}
                        if day_guard.get("limit_usd") is not None and not day_guard.get("group"):
                            day_guard = self._day_limit(pct, balance, 0.0, None, None)
                        kw = {k: v for k, v in built.items() if k in ("start_mode",)}
                        runner, spec = build(**kw, **self._day_kwargs(day_guard))
                    bridge.attach(runner.journal.session_id, runner.journal.dir)
                except TradeError as exc:
                    raise StartRefused(["معامله خودکار شروع نشد: " + exc.message_fa,
                                        "مشکل را رفع کنید، یا جلسه را فقط با سیگنال شروع کنید."]) from None
                except LiveRefused as exc:
                    bridge.finish("جلسه شروع نشد.")
                    raise StartRefused(exc.messages_fa) from None
                except BaseException:
                    bridge.finish("جلسه شروع نشد.")
                    raise
                runner.trader = bridge
            notifier.session_id = runner.journal.session_id
            bind = getattr(entry_filter, "bind_session", None)  # the AI news layer (P13) records per live session
            if callable(bind):
                bind(runner.journal.session_id, live=replay_day is None)
            self._discipline = None
            if replay_day is None:
                monitor.append(self._discipline_monitor(runner, notifier, permission, console, account_hint))
                notifier.discipline = self._discipline = monitor[0]
            self._trade = permission
            self._bridge = bridge
            self._console = console if replay_day is None else None
            self._stop.clear()
            self._wake.clear()
            self._refresh.clear()
            self._runner = runner
            self._day_guard = dict(day_guard)
            if self._day_guard.get("limit_usd") is not None:
                self._day_guard["group"] = runner.day_group
                self._day_guard["group_started_utc"] = (self._day_guard.get("group_started_utc")
                                                        or iso_z(runner.started_at))
            elif self._day_guard:
                self._day_guard = {}  # day limit off: only the group was passed
            self._loop_state = LiveLoopState()
            self._mt5 = {"state": "not_used"} if replay_day is not None else {"state": "connecting"}
            self._info = {"mode": mode, "preset": preset,
                          "preset_title_fa": self.system.variant_titles_fa.get(preset, preset), "symbol": sym,
                          "day": runner.day.isoformat(), "blocks_file": path.name,
                          "session_id": runner.journal.session_id, "started_at_utc": iso_z(runner.started_at),
                          "started_wall_utc": _now_iso(), "ended_at_utc": None, "ended_reason": None,
                          "message_fa": None, "last_error": None, "console": self._console}
            self.log.add("session", f"شروع جلسه {'بازپخش' if replay_day else 'لایو'} {sym} — {preset}",
                         f"روز {runner.day.isoformat()}، فایل بلوک {path.name}"
                         + ("" if spec is not None else f"؛ مشخصات نماد {sym} در کش نیست (digits=2 فرض شد)"),
                         session_id=runner.journal.session_id)
            self._attach_handler()
            if self._discipline is not None:
                self._discipline_start(self._discipline, runner.journal.session_id)
            target = self._run_replay if frames is not None else self._run_live
            args = (runner, frames) if frames is not None else (runner,)
            self._thread = threading.Thread(target=self._guard, args=(target, *args), name="signals-session",
                                            daemon=True)
            self._thread.start()
            if is_dev_mode():
                logger.debug("signals ui: session %s started (%s, %s, %s)", runner.journal.session_id, mode, preset,
                             sym)
            return self.status()

    # -------------------------------------------------------------------------- discipline (P10)
    def _discipline_monitor(self, runner: LiveSystemRunner, notifier: UiNotifier, permission: dict[str, Any] | None,
                            console: str | None, hint: tuple[str | None, str | None] | None) -> discipline.Monitor:
        key, shown = (permission["account_key"], permission["account"].get("login_masked")) if permission else \
            (hint or (None, None))
        account = discipline.account_key(key, console)

        def say(title: str, body: str, short: tuple[str, str], data: Mapping[str, Any]) -> None:
            notifier.notify(title, body, kind="discipline", toast=short, data=data)

        balance = float(runner.params.get("initial_balance") or self._own_balance(runner.preset, None))
        mon = discipline.Monitor(self.data_dir, self.system.name, account=account,
                                 account_fa=str(shown or "حساب این کنسول (فقط سیگنال)"),
                                 session_id=runner.journal.session_id, balance=balance,
                                 prefs=lambda: store.read_ui_settings(self.data_dir, self.system.name), notify=say)
        mon.register()
        if is_dev_mode():
            logger.debug("signals ui: discipline account %s for session %s (balance %.2f)", account,
                         runner.journal.session_id, balance)
        return mon

    def _discipline_start(self, mon: discipline.Monitor, session_id: str) -> None:
        view = mon.evaluate(force=True)
        if view.get("held"):
            self.log.add("discipline", f"«{AFTER_LIMIT_FA}»: " + "، ".join(view["reasons_fa"]),
                         "سیگنال‌ها با برچسب می‌آیند و معامله خودکار تا پایان دوره پوزیشن تازه‌ای باز نمی‌کند.",
                         session_id=session_id)

    def discipline_touch(self) -> None:
        """A result was reported by the user (tracking): check the limits now."""
        mon = self._discipline
        if mon is not None and self.running():
            mon.evaluate(force=True)

    # ------------------------------------------------------------------------- shared daily limit
    @staticmethod
    def _entries_until(entry_end: tuple[str, str] | None, day: dt.date) -> pd.Timestamp | None:
        """The end time of new entries of trading day ``day`` in UTC (same rule as the backtest page's end hour)."""
        if entry_end is None:
            return None
        try:
            return local_to_utc(day, *entry_end)
        except BacktestError as exc:
            raise StartRefused(exc.messages_fa) from None

    @staticmethod
    def _continued_until(new: pd.Timestamp | None, old: str | None, now: pd.Timestamp) -> pd.Timestamp | None:
        """End time of new entries of a continued session: its past is replayed, so it must not change.

        * the earlier session already reached its end time -> that time stays (nothing is added afterwards);
        * else the current setting, but never before now (a trade of the past must not disappear)."""
        if old is not None and pd.Timestamp(old) <= now:
            return pd.Timestamp(old)
        return None if new is None else max(new, now)

    def _own_balance(self, preset: str, overrides: dict[str, Any] | None) -> float:
        balance = (overrides or {}).get("initial_balance")
        if balance is None:
            params, _ = self.system.resolve_params(preset)
            balance = params.get("initial_balance", 1000.0)
        return float(balance)

    @staticmethod
    def _day_limit(pct: float, base: float, carry_pnl: float, group: str | None,
                   group_started_utc: str | None) -> dict[str, Any]:
        """The shared daily limit of one day-account group (``group`` None = a new group: this session)."""
        limit = float(base) * float(pct) / 100.0
        out = {"pct": float(pct), "base": round(float(base), 2), "limit_usd": round(limit, 2),
               "carry_pnl": round(float(carry_pnl), 2), "group": group, "group_started_utc": group_started_utc}
        out["left_usd"] = round(out["limit_usd"] + out["carry_pnl"], 2)
        out["full"] = out["carry_pnl"] <= -out["limit_usd"] + DAY_LIMIT_EPS
        if is_dev_mode():
            logger.debug("signals ui: shared daily limit group %s: %.2f%% of %.2f = %.2f, carry %.2f", group, pct,
                         base, limit, out["carry_pnl"])
        return out

    def _day_account(self, pct: float, own_balance: float, day: dt.date, replay: bool,
                     day_account: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """``(day guard, choice)`` for a fresh start: no limit -> ``({}, None)``; no earlier session today -> a new
        group; ``ask`` -> the choice payload of every account group of the day; ``new`` / a group id -> its guard."""
        if pct <= 0:
            return {}, None
        groups = store.day_groups(self.data_dir, self.system.name, day, replay=replay)
        views = []
        for g in groups:
            v = self._day_limit(pct, g["day_start_balance"] or own_balance, g["carry_pnl"], g["group"],
                                g["first_started_utc"])
            views.append({**v, "first_started_tehran": g["first_started_tehran"], "preset": g["preset"],
                          "sessions": g["sessions"]})
        if not views or day_account == "new":
            return self._day_limit(pct, own_balance, 0.0, None, None), None
        if day_account == "ask":
            if is_dev_mode():
                logger.debug("signals ui: start needs a day-account choice: %s", views)
            return {}, {"pct": pct, "groups": views}
        chosen = next((v for v in views if v["group"] == day_account), None)
        if chosen is None:
            raise StartRefused([f"حساب انتخاب‌شده ({day_account}) در جلسه‌های امروز پیدا نشد؛ دوباره شروع کنید."])
        self._check_day_limit(chosen)
        return {k: chosen[k] for k in ("pct", "base", "limit_usd", "carry_pnl", "group", "group_started_utc",
                                       "left_usd", "full")}, None

    @staticmethod
    def _check_day_limit(day_guard: dict[str, Any]) -> None:
        if day_guard and day_guard.get("limit_usd") is not None and \
                day_guard["carry_pnl"] <= -day_guard["limit_usd"] + DAY_LIMIT_EPS:
            raise StartRefused([f"حد ضرر روزانه این حساب امروز پر شده است: ضرر امروز {-day_guard['carry_pnl']:.2f}$ "
                                f"از سقف {day_guard['limit_usd']:.2f}$. برای همین حساب جلسه جدید تا فردا (روز UTC "
                                "بعد، ساعت ۰۳:۳۰ تهران) شروع نمی‌شود؛ برای حساب دیگر «حساب دیگر (از صفر)» را "
                                "انتخاب کنید."])

    @staticmethod
    def _day_kwargs(day_guard: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if day_guard.get("group"):
            out["day_group"] = day_guard["group"]
        if day_guard.get("limit_usd") is not None:
            out.update(day_carry_pnl=day_guard["carry_pnl"], day_limit_usd=day_guard["limit_usd"],
                       day_start_balance=day_guard["base"])
        return out

    def _day_guard_view(self, runner: LiveSystemRunner | None) -> dict[str, Any]:
        dg = self._day_guard
        if runner is None or not dg:
            return {"enabled": False}
        guard = runner.session.guard
        session_pnl = guard.day_pnl if guard.day == runner.day else 0.0
        used = -(dg["carry_pnl"] + session_pnl)
        return {"enabled": True, "group": dg.get("group"), "group_started_utc": dg.get("group_started_utc"),
                "group_started_tehran": store.tehran(dg.get("group_started_utc")),
                "pct": dg["pct"], "base": dg["base"], "limit_usd": dg["limit_usd"],
                "carry_pnl": dg["carry_pnl"], "session_pnl": round(session_pnl, 2), "used_usd": round(used, 2),
                "left_usd": round(dg["limit_usd"] - used, 2),
                "stopped": guard.stopped.get(runner.day) == STOP_DAY_LOSS}

    def _attach_handler(self) -> None:
        self._detach_handler()
        self._handler = _ErrorHandler(self.log)
        logging.getLogger(ROOT_LOGGER_NAME).addHandler(self._handler)

    def _detach_handler(self) -> None:
        if self._handler is not None:
            logging.getLogger(ROOT_LOGGER_NAME).removeHandler(self._handler)
            self._handler = None

    # ------------------------------------------------------------------------------------ worker
    def _guard(self, target: Callable[..., None], *args: Any) -> None:
        try:
            target(*args)
        except Exception as exc:  # the worker must always end cleanly and report
            msg = f"{type(exc).__name__}: {exc}"
            logger.error("signals ui: session failed: %s", msg)
            if is_dev_mode():
                logger.debug("session failure", exc_info=True)
            self._end("error", f"جلسه با خطا متوقف شد: {msg}", error=msg)
        finally:
            self._finish_trade("جلسه تمام شد.")
            self._detach_handler()
            if not self._info.get("ended_reason"):
                self._end("stopped", "جلسه متوقف شد.")

    def _stop_sleep(self, seconds: float) -> None:
        if self._stop.wait(seconds):
            raise _StopRequested

    def _run_replay(self, runner: LiveSystemRunner, frames: Any) -> None:
        feed = ReplayFeed(frames, self.system.decision_timeframe, runner.day)
        try:
            run_replay(runner, feed, speed=self.replay_speed, sleep=self._stop_sleep)
        except _StopRequested:
            if runner.warmed_up and not runner.finished:
                runner.summary(final=False)
            self._end("stopped", "بازپخش متوقف شد.")
            return
        except LiveRefused as exc:
            self._end("refused", " ".join(exc.messages_fa), error=" ".join(exc.messages_fa))
            return
        self._end("day_end", "بازپخش روز تمام شد.")

    def _run_live(self, runner: LiveSystemRunner) -> None:
        adapter = self._adapter_factory() if self._adapter_factory is not None else None
        out = LogStream(self.log, self._echo)
        try:
            try:
                adapter, status, feed = connect_live_feed(consoles.console_settings(self.settings, self._console),
                                                          self.system, runner.symbol, runner.day, adapter)
            except Exception as exc:
                self._mt5 = {"state": "error", "login_masked": None}
                raise RuntimeError(f"اتصال به MT5 ناموفق: {exc}") from exc
            # masked login only -- never the server/login pair or anything else from the account
            self._mt5 = {"state": status.state, "login_masked": status.login_masked}
            if feed is None:
                self._end("mt5_unavailable",
                          "اتصال به ترمینال MT5 برقرار نشد؛ ترمینال را باز و لاگین کنید و دوباره شروع کنید.",
                          error=f"MT5 state={status.state}")
                return
            print(f"Live suggestions {self.system.name} / {runner.preset} on {runner.symbol} for "
                  f"{runner.day.isoformat()} started "
                  f"({'signal-only: no order is sent' if runner.trader is None else 'REAL ORDERS ON'}).", file=out)
            if self._bridge is not None:
                def fresh_bid() -> float | None:
                    """The console's bid at this moment (the snapshot's is older by the time the bars took to load)."""
                    tick = feed.market.adapter.tick(feed.symbol)
                    return (tick.bid or None) if tick is not None else None

                self._bridge.attach(runner.journal.session_id, runner.journal.dir, fresh_bid)
            try:
                run_live(runner, feed, clock=lambda: pd.Timestamp.now(tz="UTC"), sleep=self._sleep, out=out,
                         state=self._loop_state, should_stop=self._stop.is_set, poll_now=self._take_refresh)
            except LiveRefused as exc:
                self._end("refused", " ".join(exc.messages_fa), error=" ".join(exc.messages_fa))
                return
            if runner.finished:
                self._end("day_end", DAY_END_MESSAGE_FA)
            else:
                if runner.warmed_up:
                    runner.summary(final=False)
                self._end("stopped", "جلسه لایو متوقف شد.")
        finally:
            if adapter is not None:
                try:
                    adapter.shutdown()
                except Exception:
                    if is_dev_mode():
                        logger.debug("adapter shutdown failed", exc_info=True)

    def _sleep(self, seconds: float) -> None:
        if self._wake.wait(seconds):
            self._wake.clear()

    def _take_refresh(self) -> bool:
        if self._refresh.is_set():
            self._refresh.clear()
            return True
        return False

    def refresh(self, timeout: float = 20.0) -> dict[str, Any]:
        """"Check now": poll MT5 immediately (live only) and return status + market picture after that poll."""
        if self.running() and self._info.get("mode") == "live":
            before = self._loop_state.polls
            self._refresh.set()
            self._wake.set()
            deadline = pd.Timestamp.now(tz="UTC") + pd.Timedelta(seconds=timeout)
            while self._loop_state.polls <= before and self.running() and pd.Timestamp.now(tz="UTC") < deadline:
                threading.Event().wait(0.2)
            if is_dev_mode():
                logger.debug("signals ui: refresh poll %s (polls %d -> %d)",
                             "done" if self._loop_state.polls > before else "timed out", before, self._loop_state.polls)
        return self.status()

    def market(self) -> dict[str, Any] | None:
        runner = self._runner
        if runner is None or not runner.warmed_up:
            return None
        try:
            return runner.market_view()
        except RuntimeError:  # a container changed size while being read; the next poll gets it
            return None

    def _end(self, reason: str, message_fa: str, *, error: str | None = None) -> None:
        if self._info.get("ended_reason"):
            return
        self._info.update(ended_reason=reason, ended_at_utc=_now_iso(), message_fa=message_fa)
        if error:
            self._info["last_error"] = error
        self.log.add("error" if error else "session", message_fa, "", session_id=self._info.get("session_id"),
                     ended_reason=reason)
        if is_dev_mode():
            logger.debug("signals ui: session %s ended (%s)", self._info.get("session_id"), reason)

    def session_info(self) -> dict[str, Any]:
        """Cheap view of the current (or last) session for event listeners: mode, preset (+ Persian name), trading."""
        info = self._info
        preset = info.get("preset")
        return {"mode": info.get("mode"), "preset": preset, "running": self.running(),
                "preset_name_fa": getattr(self.system, "preset_names_fa", {}).get(preset, preset) if preset else None,
                "trading": self._trade is not None}

    # ---------------------------------------------------------------------------- trade permission
    @property
    def trade_permission(self) -> dict[str, Any] | None:
        """Permission of the RUNNING session (None = signal only)."""
        return self._trade if self.running() else None

    def revoke_trade(self) -> bool:
        """Instant stop: our limits are withdrawn, our positions closed, and the running session continues as signal
        only; True when it had a permission."""
        had, self._trade = self.trade_permission is not None, None
        self._finish_trade("توقف فوری معامله.")
        if self._runner is not None:
            self._runner.trader = None
        if had:
            self.log.add("session", "اجازه معامله این جلسه لغو شد؛ جلسه فقط با سیگنال ادامه دارد.", "",
                         session_id=self._info.get("session_id"))
        return had

    def _finish_trade(self, reason_fa: str) -> None:
        bridge = self._bridge
        if bridge is None:
            return
        try:
            bridge.finish(reason_fa)
        except Exception:  # the executor closes everything itself once our end of the pipe is gone
            logger.error("signals ui: ending the real orders failed; check the trade console")
            if is_dev_mode():
                logger.debug("trade finish failure", exc_info=True)

    def _trade_report(self, notifier: UiNotifier, title: str, body: str, alarm: bool) -> None:
        """Journal row of a real order; a problem is also announced (toast / sound, per the settings)."""
        if alarm:
            notifier.notify(title, body, kind="trade", toast=(title, body))
        else:
            self.log.add("trade", title, body, session_id=notifier.session_id)
        mon = notifier.discipline
        if mon is not None and title.startswith("نتیجه واقعی"):
            mon.evaluate(force=True)  # a real result changed the P&L

    # ------------------------------------------------------------------------------------- stop
    def stop(self, timeout: float = 15.0) -> dict[str, Any]:
        thread = self._thread
        if thread is None or not thread.is_alive():
            return self.status()
        self._stop.set()
        self._wake.set()
        if self._bridge is not None and not self._bridge.finished and timeout >= 15.0:
            timeout = 90.0  # positions are being closed: answer only when the result is known
        thread.join(timeout)
        return self.status()

    def wait(self, timeout: float = 30.0) -> bool:
        """Test helper: wait for the session thread to end; True when it did."""
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    # ----------------------------------------------------------------------------------- status
    def status(self) -> dict[str, Any]:
        runner = self._runner
        st = self._loop_state
        running = self.running()
        mt5 = dict(self._mt5)
        if running and mt5.get("state") == "connected" and st.down_since is not None:
            mt5["state"] = "disconnected"
        out: dict[str, Any] = {
            "running": running, "system": self.system.name, "signal_only": not (running and self._trade),
            "live_presets": list(self.system.live_presets),
            "preset_titles_fa": {p: self.system.variant_titles_fa.get(p, p) for p in self.system.live_presets},
            "preset_names_fa": {p: getattr(self.system, "preset_names_fa", {}).get(p, p)
                                for p in self.system.live_presets},
            "preset_hints_fa": {p: getattr(self.system, "preset_hints_fa", {}).get(p, "")
                                for p in self.system.live_presets},
            "default_symbol": DEFAULT_SYMBOL, "now_utc": _now_iso(), "mt5": mt5, "last_seq": self.log.last_seq,
            **{k: self._info.get(k) for k in ("mode", "preset", "preset_title_fa", "symbol", "day", "blocks_file",
                                              "session_id", "started_at_utc", "ended_at_utc", "ended_reason",
                                              "message_fa", "console")},
            "last_poll_utc": iso_z(st.last_poll_at) if st.last_poll_at is not None else None,
            "next_check_utc": iso_z(st.next_poll_at) if running and st.next_poll_at is not None else None,
            "last_error": self._info.get("last_error") or st.last_error,
            "polls": st.polls, "daily_stop": False, "daily_stop_days": [], "virtual_pnl_today": 0.0,
            "suggestions_today": 0, "processed_until_utc": None, "market": None, "overrides": {},
            "day_guard": {"enabled": False},
            # like ``mt5``: never the server name here
            "trade_session": ({k: self._trade["account"].get(k) for k in ("company", "login_masked", "trade_mode")}
                              if running and self._trade else None),
            "trade_live": self._bridge.view() if self._bridge is not None else None,
        }
        if runner is not None:
            try:
                stops = runner.daily_stops
            except RuntimeError:  # the set grew while being read; next poll gets it
                stops = []
            out.update(daily_stop=bool(stops), daily_stop_days=stops, virtual_pnl_today=round(runner.closed_net, 2),
                       suggestions_today=len(runner.session.placed_log),
                       processed_until_utc=iso_z(runner.until) if runner.until is not None else None,
                       market=self.market(), overrides=dict(runner.overrides))
        out["day_guard"] = self._day_guard_view(runner)
        mon = self._discipline
        out["discipline"] = mon.view() if mon is not None and running else {"enabled": False}
        return out


def today_utc() -> dt.date:
    return pd.Timestamp.now(tz="UTC").date()


__all__ = ["DAY_END_MESSAGE_FA", "DEFAULT_SYMBOL", "DEFAULT_SYSTEM", "EventLog", "LogStream", "SessionManager",
           "StartRefused", "UiNotifier", "today_utc"]
