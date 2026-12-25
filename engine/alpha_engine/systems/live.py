"""Live SUGGESTION runner for order-based trading systems (signal-only: nothing here ever trades).

The live runner drives the very same :class:`~alpha_engine.systems.execution.SystemSession` as the backtest, one
UTC day at a time, and turns what the session does into Persian suggestions for the user, who trades by hand:

* a new working order (:attr:`SystemSession.placed_log`) -> "پیشنهاد ورود Buy/Sell <symbol>" (Limit price, or
  "همین الان در قیمت بازار" for a MARKET/confirmation entry, plus the current bid/ask), SL, TP, volume, strategy,
  block, expiry and the system's reason;
* ``Cancelled`` / ``Expired`` -> the suggestion is withdrawn; ``Exited`` -> virtual close with its net P&L;
* ``Modified`` (R-step trail) -> "move your SL/TP" alert (the user manages the real position by hand);
  ``Filled`` -> journal + console only (the virtual entry the backtest would have made);
* a session stop (core account guard or the system's own loss-count cap) -> "توقف پیشنهادها در این جلسه"; a new session counts from zero.
  Exception: the shared daily account loss limit (``day_limit_usd`` with ``day_carry_pnl``, the loss of the day's
  earlier sessions OF THE SAME ACCOUNT, ``day_group``; stop reason ``day_loss``) belongs to that account for the whole
  UTC day -- new sessions of that account are refused too; another account starts its own group.

Only the system's :attr:`~alpha_engine.systems.base.TradingSystem.live_presets` may run live, and the system's
``live_readiness`` hook must accept the inputs (price blocks: at least one block valid today).

Warm-up
-------
The session starts at 00:00 UTC of the day and first replays the closed bars up to the start time (rounded down to
the decision timeframe). Everything produced by that warm-up is journal-only (phase ``warmup``); then ONE start
notice lists the orders still working and the virtual positions still open, so the user knows the current picture.
From then on, every newly detected order/event is alerted (phase ``live``/``replay``) -- detection-based: an event
that happened between the warm-up cut and the first live poll is still alerted (the user never heard of it).

Equality with the backtest: the session is ``RunSpec(start=00:00, end=24:00)`` of the day, the frames are the
cached bars of that day, and ``sync`` only processes CLOSED decision bars, so warm-up + the live steps + the final
``finish`` produce exactly the trades of ``run_system_backtest`` over the same day (tested). Positions still open
at 24:00 are closed virtually at the last price (``END_OF_DATA``) in the session -- in reality the user manages them.

Feeds
-----
* :class:`Mt5Feed` (live): per poll, ``MarketDataService.update`` for M1 and M15 (read-only ``copy_rates``,
  incremental) with ``now_utc`` = the UTC time of the broker's last tick (``symbol_info_tick``) -- never later than
  the server clock, so a still-forming bar can never look closed; decisions use the bars that closed by the
  decision boundary at or before that time.
* :class:`ReplayFeed`: a cached day, revealed one decision close at a time (no MT5 import, no connection).

Scheduling (live): poll at every FILL-timeframe boundary + 5 s (every minute for M1), so virtual fills and exits
(SL/TP, early exits) are reported within about a minute -- :meth:`SystemSession.advance` processes the closed fill
bars of the decision bar still forming, with the same result as the batch. Decisions (new suggestions) still come
at the decision boundaries; while a decision bar is not in yet the poll is retried at +20 s, +60 s and +180 s.
``poll_now`` (the page's "check now" button) forces an immediate poll. MT5 errors never escape the loop: they are reported once, retried with a
backoff (10, 20, 30, 60 s) and logged under DEV_MODE; Ctrl+C prints and journals the day summary.

Worked example (V2 confirmation, block 3800/3799, sl_buffer 1.5, rr 2): the 10:15-10:30 M15 bar touches 3800 and
closes at 3801.50 -> at the 10:30 poll the session places a MARKET buy. Suggestion: "همین الان در قیمت بازار
(Bid 3801.60 / Ask 3801.90)", SL 3797.50 (3799 - 1.5), TP ~= 3801.60 + 2 x (3801.60 - 3797.50) = 3809.80 (the
backtest measures 2R from its actual fill, the 10:30 M1 open). If the 10:52 M1 bar trades down to 3797.50 the next
poll reports "بستن مجازی ... حد ضرر" with net = (3797.50 - fill) x 100 x 0.01 - 0.30 - 0.04.
"""

from __future__ import annotations

import base64
import csv
import datetime as dt
import inspect
import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TextIO
from xml.sax.saxutils import escape as xml_escape

import pandas as pd

from ..data.schema import Timeframe, iso_z
from ..data.symbols import SymbolSpec
from ..logging_setup import get_logger, is_dev_mode
from ..strategy.params import params_hash
from .account import CANCEL_ACCOUNT_GUARD, CANCEL_DAY_RISK, CANCEL_NO_HEDGE, CANCEL_RISK_BUDGET, STOP_DAY_LOSS
from .news_pause import CANCEL_AI_DIRECTION, CANCEL_AI_MIN_VOLUME, CANCEL_AI_PAUSE, CANCEL_NEWS_PAUSE, EntryFilter
from .base import LoadedInput, RunSpec, TradingSystem
from .execution import SystemSession
from .orders import (
    CANCEL_BY_SYSTEM,
    CANCEL_END_OF_DATA,
    CANCEL_ENTRY_END,
    CANCEL_WINDOW_END,
    EXIT_END_OF_DATA,
    EXIT_WINDOW_END,
    EXIT_DAY_CLOSE,
    EXIT_INVALIDATED,
    EXIT_MANUAL,
    EXIT_PARTIAL,
    EXIT_SL,
    EXIT_TRAIL,
    EXIT_TP,
    Cancelled,
    Event,
    Exited,
    Expired,
    Filled,
    Modified,
    PartialClosed,
    PlaceOrder,
    side_sign,
)

logger = get_logger(__name__)

POLL_OFFSETS_S = (5, 20, 60, 180)  # seconds after a decision boundary
RECONNECT_BACKOFF_S = (10, 20, 30, 60)
POWERSHELL_APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"

CANCEL_REASONS_FA = {
    "breakout": "شکست بلوک",
    "trend_filter": "فیلتر روند",
    "daily_loss_limit": "سقف ضرر روزانه",
    CANCEL_ACCOUNT_GUARD: "محافظ روزانه حساب",
    CANCEL_RISK_BUDGET: "سقف ریسک پوزیشن‌های باز",
    CANCEL_DAY_RISK: "ضرر احتمالی روز به حد توقف روزانه می‌رسید",
    CANCEL_NO_HEDGE: "منع هج: پوزیشن باز در جهت مخالف",
    CANCEL_NEWS_PAUSE: "توقف خبری: نزدیک رویداد مهم اقتصادی",
    CANCEL_AI_PAUSE: "هوش مصنوعی اخبار: توقف سیگنال تازه",
    CANCEL_AI_DIRECTION: "هوش مصنوعی اخبار: این جهت فعلا رد می‌شود",
    CANCEL_AI_MIN_VOLUME: "هوش مصنوعی اخبار: حجم کم‌شده کمتر از حداقل لات بود",
    CANCEL_END_OF_DATA: "پایان روز",
    CANCEL_WINDOW_END: "پایان بازه",
    CANCEL_ENTRY_END: "پایان ساعت سیگنال جدید",
    CANCEL_BY_SYSTEM: "تصمیم سیستم",
    "moved_away": "قیمت از بلوک دور شد",
    "day_close": "بستن شبانه",
}
EXIT_REASONS_FA = {EXIT_TP: "حد سود", EXIT_SL: "حد ضرر", EXIT_MANUAL: "خروج دستی", EXIT_END_OF_DATA: "پایان روز (مجازی)",
                   EXIT_WINDOW_END: "پایان بازه",
                   EXIT_DAY_CLOSE: "بستن شبانه",
                   EXIT_INVALIDATED: "سناریو باطل شد", EXIT_TRAIL: "حد ضرر جابه‌جاشده",
                   EXIT_PARTIAL: "بستن بخشی"}
# Params the user may change for a live session (settings page); everything else is the preset.
LIVE_OVERRIDABLE = ("initial_balance", "max_open_risk_pct", "risk_pct",
                    # fixed-step ladder of Live3-S2 (user 2026-12-11)
                    "ladder_step", "ladder_sl_step", "ladder_ratio",
                    # no-confirmation two-limit entry of Live3-NC (user 2026-12-11)
                    "pending_arm", "pending_near_share",
                    # session auto-stop rules of the settings page (user 2026-12-11); 0 = rule off
                    "daily_loss_limit", "max_consecutive_losses", "max_daily_losses",
                    "daily_loss_stop_pct", "daily_profit_stop_pct",
                    # worst-case daily check with the open risk (user 2026-12-15)
                    "daily_stop_open_risk",
                    # account rule "no hedging" (user 2026-12-18)
                    "no_hedge",
                    # P12 automatic management and the ladder split (2026-12-23; all off in every preset)
                    "ladder_split", "ladder_w1", "ladder_w2", "ladder_w3",
                    "be_trigger", "be_at_r", "be_lock", "be_lock_unit", "be_scope",
                    "partial_close", "partial_at", "partial_share",
                    "trail_kind", "trail_start", "trail_distance", "trail_atr_period", "trail_min_move")


class LiveRefused(ValueError):
    """The live session cannot start; ``messages_fa`` are shown as-is."""

    def __init__(self, messages_fa: Sequence[str]) -> None:
        self.messages_fa = list(messages_fa)
        super().__init__("\n".join(self.messages_fa))


class FeedUnavailable(RuntimeError):
    """The data source is down for this poll (MT5 disconnected, update failed); retried later."""


def _ts(value: Any) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def floor_to(ts: pd.Timestamp, tf: Timeframe) -> pd.Timestamp:
    return _ts(ts).floor(f"{tf.seconds}s")


def _fmt_price(value: float | None, digits: int) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


# ------------------------------------------------------------------------------------------- notifier

class Notifier(Protocol):
    """``notify(title, body, *, kind)``; a notifier may also accept ``en=`` (one English console line)."""

    def notify(self, title: str, body: str, *, kind: str) -> None: ...


def accepts_en(notifier: Any) -> bool:
    return _accepts(notifier, "en")


def accepts_toast(notifier: Any) -> bool:
    return _accepts(notifier, "toast")


def accepts_data(notifier: Any) -> bool:
    """The notifier takes ``data=`` (the alert's journal row: side, kind, price, sl, tp, volume, net_pnl, ...)."""
    return _accepts(notifier, "data")


def _accepts(notifier: Any, name: str) -> bool:
    try:
        return name in inspect.signature(notifier.notify).parameters
    except (TypeError, ValueError, AttributeError):
        return False


def _default_beep() -> None:
    try:
        import winsound

        winsound.MessageBeep(winsound.MB_ICONASTERISK)
    except Exception:  # not Windows / no sound device
        sys.stdout.write("\a")
        sys.stdout.flush()


@dataclass
class ConsoleNotifier:
    """Prints every alert (and beeps). The fallback of :class:`ToastNotifier`."""

    out: TextIO = field(default_factory=lambda: sys.stdout)
    beep: Callable[[], None] | None = _default_beep

    def notify(self, title: str, body: str, *, kind: str, en: str | None = None) -> None:
        """One English line when ``en`` is given (the console is English); else the title and body as before."""
        stamp = pd.Timestamp.now(tz="UTC").strftime("%H:%M:%S")
        if en is not None:
            print(f"[{stamp} UTC] {kind.upper():<7} {en}", file=self.out)
        else:
            print(f"\n[{stamp} UTC] *** {title} ***", file=self.out)
            for line in body.splitlines():
                print(f"    {line}", file=self.out)
        self.out.flush()
        if self.beep is not None:
            try:
                self.beep()
            except Exception:
                if is_dev_mode():
                    logger.debug("beep failed", exc_info=True)


def toast_script(title: str, body: str, app_id: str = POWERSHELL_APP_ID) -> str:
    """PowerShell (5.1, built-in WinRT) that shows one toast. Texts are XML-escaped (no quotes survive), so the
    single-quoted here-string cannot be broken by the content."""
    entities = {'"': "&quot;", "'": "&apos;"}
    xml = ("<toast><visual><binding template=\"ToastGeneric\">"
           f"<text>{xml_escape(title, entities)}</text>"
           + (f"<text>{xml_escape(body, entities)}</text>" if body else "") +
           "</binding></visual><audio src=\"ms-winsoundevent:Notification.Default\"/></toast>")
    return (
        "$ErrorActionPreference = 'Stop'\n"
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] "
        "| Out-Null\n"
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null\n"
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
        f"$xml.LoadXml(@'\n{xml}\n'@)\n"
        "$toast = New-Object Windows.UI.Notifications.ToastNotification $xml\n"
        f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{app_id}').Show($toast)\n"
    )


def toast_command(title: str, body: str, app_id: str = POWERSHELL_APP_ID) -> list[str]:
    encoded = base64.b64encode(toast_script(title, body, app_id).encode("utf-16-le")).decode("ascii")
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded]


def _run_hidden(cmd: list[str]) -> int:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    done = subprocess.run(cmd, capture_output=True, timeout=30, creationflags=flags, check=False)  # noqa: S603
    if done.returncode != 0 and is_dev_mode():
        logger.debug("toast powershell rc=%s stderr=%s", done.returncode,
                     done.stderr.decode("utf-8", "replace")[:500] if done.stderr else "")
    return int(done.returncode)


@dataclass
class ToastNotifier:
    """Console line + beep always; a Windows toast for the important kinds (background thread, never blocks the
    loop). Any toast failure is logged under DEV_MODE and answered with an extra beep (the console has the text).
    ``toast=(title, body)`` is the short text for the toast (details stay on the web page and the journal)."""

    console: ConsoleNotifier = field(default_factory=ConsoleNotifier)
    runner: Callable[[list[str]], int] = _run_hidden
    kinds: frozenset[str] = frozenset({"order", "cancel", "exit", "stop", "start", "modify", "partial",
                                       "calendar"})  # calendar: the economic-event warning of the page (P9)
    background: bool = True
    failures: int = 0

    def notify(self, title: str, body: str, *, kind: str, en: str | None = None,
               toast: tuple[str, str] | None = None) -> None:
        self.console.notify(title, body, kind=kind, en=en)
        if kind not in self.kinds:
            return
        cmd = toast_command(*(toast or (title, body)))
        if self.background:
            threading.Thread(target=self._show, args=(cmd,), name="toast", daemon=True).start()
        else:
            self._show(cmd)

    def _show(self, cmd: list[str]) -> None:
        try:
            rc = self.runner(cmd)
            ok = rc == 0
        except Exception:
            ok = False
            if is_dev_mode():
                logger.debug("toast failed", exc_info=True)
        if not ok:
            self.failures += 1
            logger.warning("Windows toast failed; the alert is on the console")
            if self.console.beep is not None:
                try:
                    self.console.beep()
                except Exception:
                    pass


# -------------------------------------------------------------------------------------------- journal

EVENT_COLUMNS = ("session_id", "logged_utc", "phase", "event", "time_utc", "order_id", "strategy", "block", "side",
                 "kind", "price", "sl", "tp", "volume", "net_pnl", "reason", "message_fa")
SUGGESTION_COLUMNS = ("session_id", "logged_utc", "phase", "order_id", "placed_utc", "strategy", "block", "side",
                      "kind", "entry_price", "market_bid", "market_ask", "ref_price", "ref_source", "sl", "tp",
                      "tp_note", "volume", "expires_utc", "reason_fa", "preset", "params_hash")


class Journal:
    """``events.csv`` + ``suggestions.csv`` (UTF-8 with BOM, header once, append) + one ``session-<id>.json``.

    Live journals go to ``<data>/systems/<system>/live/<YYYY-MM-DD>/`` and are APPENDED (restarts on the same day
    add rows with a new ``session_id``). Replays go to ``.../live/replay-<YYYY-MM-DD>/`` and start fresh each run,
    so a replay can never mix with a real live journal."""

    def __init__(self, directory: Path, session_id: str, *, fresh: bool = False) -> None:
        self.dir = directory
        self.session_id = session_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.dir / "events.csv"
        self.suggestions_path = self.dir / "suggestions.csv"
        if fresh:
            for path in (self.events_path, self.suggestions_path):
                if path.exists():
                    path.unlink()
        self._lock = threading.Lock()

    @staticmethod
    def dir_for(data_dir: Path, system: str, day: dt.date, replay: bool) -> Path:
        name = f"replay-{day.isoformat()}" if replay else day.isoformat()
        return Path(data_dir) / "systems" / system / "live" / name

    def _append(self, path: Path, columns: Sequence[str], row: Mapping[str, Any]) -> None:
        with self._lock:
            new = not path.exists() or path.stat().st_size == 0
            with path.open("a", encoding="utf-8-sig" if new else "utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=list(columns), extrasaction="ignore")
                if new:
                    writer.writeheader()
                writer.writerow({c: ("" if row.get(c) is None else row.get(c)) for c in columns})

    def event(self, row: Mapping[str, Any]) -> None:
        self._append(self.events_path, EVENT_COLUMNS, {"session_id": self.session_id, "logged_utc": _now_iso(), **row})

    def suggestion(self, row: Mapping[str, Any]) -> None:
        self._append(self.suggestions_path, SUGGESTION_COLUMNS,
                     {"session_id": self.session_id, "logged_utc": _now_iso(), **row})

    def write_session(self, info: Mapping[str, Any]) -> Path:
        path = self.dir / f"session-{self.session_id}.json"
        path.write_text(json.dumps(info, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        return path


def _now_iso() -> str:
    return pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------------------------- feeds

@dataclass
class Snapshot:
    frames: dict[Timeframe, pd.DataFrame]  # the day's CLOSED bars known now
    until: pd.Timestamp  # decisions may be taken for bars that closed at or before this
    bid: float | None = None
    ask: float | None = None
    tick_utc: pd.Timestamp | None = None
    source: str = "mt5"
    fill_until: pd.Timestamp | None = None  # fill bars that closed by this may be processed (live minute updates)


def day_bounds(day: dt.date) -> tuple[pd.Timestamp, pd.Timestamp]:
    start = pd.Timestamp(day.isoformat(), tz="UTC")
    return start, start + pd.Timedelta(days=1)


def closed_frames(frames: Mapping[Timeframe, pd.DataFrame], at: pd.Timestamp) -> dict[Timeframe, pd.DataFrame]:
    """Bars of each timeframe that have CLOSED by ``at`` (``open + timeframe <= at``)."""
    return {tf: f.loc[f["time"] + tf.delta <= at].reset_index(drop=True) for tf, f in frames.items()}


class ReplayFeed:
    """A cached day revealed one decision close at a time (no MT5)."""

    def __init__(self, frames: Mapping[Timeframe, pd.DataFrame], decision_tf: Timeframe, day: dt.date) -> None:
        start, end = day_bounds(day)
        self.frames = {tf: f.loc[(f["time"] >= start) & (f["time"] < end)].reset_index(drop=True)
                       for tf, f in frames.items()}
        self.decision_tf = decision_tf
        self.day = day

    def closes(self) -> list[pd.Timestamp]:
        dec = self.frames[self.decision_tf]
        return [_ts(t) + self.decision_tf.delta for t in dec["time"]]

    def snapshot(self, at: pd.Timestamp) -> Snapshot:
        frames = closed_frames(self.frames, at)
        return Snapshot(frames=frames, until=_ts(at), source="replay")


class Mt5Feed:
    """Live data through :class:`~alpha_engine.market_data.MarketDataService` (read-only, incremental updates)."""

    def __init__(self, market: Any, symbol: str, timeframes: Sequence[Timeframe], decision_tf: Timeframe,
                 day: dt.date, clock: Callable[[], dt.datetime] | None = None,
                 fill_tf: Timeframe | None = None) -> None:
        self.market = market
        self.fill_tf = fill_tf
        self.symbol = symbol
        self.timeframes = tuple(timeframes)
        self.decision_tf = decision_tf
        self.day = day
        self.clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))

    def _connected(self) -> bool:
        adapter = self.market.adapter
        if adapter is None:
            return False
        if adapter.connected:
            return True
        ok = bool(adapter.ensure_connected(min_interval=0.0))
        if is_dev_mode():
            logger.debug("live feed: MT5 reconnect attempt -> %s", "connected" if ok else "failed")
        return ok

    def snapshot(self, at: pd.Timestamp) -> Snapshot:
        from ..data.timezone import OffsetError
        from ..mt5_adapter import Mt5Error

        if not self._connected():
            raise FeedUnavailable("MT5 is not connected")
        try:
            model = self.market.effective_model()
            tick = self.market.adapter.tick(self.symbol)
            bid = ask = None
            tick_utc: pd.Timestamp | None = None
            if tick is not None:
                tick_utc = pd.Timestamp(int(model.server_to_utc([tick.server_time])[0]), unit="s", tz="UTC")
                bid, ask = (tick.bid or None), (tick.ask or None)
            pc_now = _ts(at)
            # The broker's last tick is never later than its clock: bars closed by then ARE closed. Without a tick
            # (market closed) the PC clock is used; nothing new can close then anyway.
            server_now = tick_utc if tick_utc is not None else pc_now
            start, end = day_bounds(self.day)
            for tf in self.timeframes:
                meta = self.market.cache.read_meta(self.symbol, tf)
                since = (pd.Timestamp(meta.requested_start_utc) if meta is not None and meta.requested_start_utc
                         else start - pd.Timedelta(days=1))
                result = self.market.update(self.symbol, tf, start=_ts(since).to_pydatetime(),
                                            now_utc=server_now.to_pydatetime())
                if is_dev_mode():
                    logger.debug("live feed: %s %s +%d bar(s) (full=%s, forming dropped %d), last %s", self.symbol,
                                 tf.value, result.rows_added, result.full, result.dropped_forming,
                                 result.meta.last_bar_utc)
            frames: dict[Timeframe, pd.DataFrame] = {}
            for tf in self.timeframes:
                cached = self.market.cache.read(self.symbol, tf)
                if cached is None:
                    raise FeedUnavailable(f"no cached {tf.value} data after the update")
                frame = cached[0]
                frames[tf] = frame.loc[(frame["time"] >= start) & (frame["time"] < end)].reset_index(drop=True)
        except (Mt5Error, OffsetError, OSError) as exc:
            raise FeedUnavailable(f"{type(exc).__name__}: {exc}") from exc
        until = floor_to(server_now, self.decision_tf)
        if is_dev_mode():
            logger.debug("live feed snapshot: pc=%s tick_utc=%s server_now=%s until=%s bid=%s ask=%s", pc_now,
                         tick_utc, server_now, until, bid, ask)
        fill_until = floor_to(server_now, self.fill_tf) if self.fill_tf is not None else None
        return Snapshot(frames=closed_frames(frames, server_now), until=until, bid=bid, ask=ask, tick_utc=tick_utc,
                        source="mt5", fill_until=fill_until)


# ------------------------------------------------------------------------------------------- runner

@dataclass
class Alert:
    kind: str  # order | cancel | exit | fill | modify | stop | start | summary | error
    title: str
    body: str
    phase: str
    en: str = ""  # one English line for the console
    toast: tuple[str, str] | None = None  # short Windows-toast text (title, body); None -> title and body


class LiveSystemRunner:
    """One system x live preset x symbol x UTC day; see the module docstring."""

    def __init__(self, system: TradingSystem, *, preset: str, symbol: str, inputs: Mapping[str, LoadedInput],
                 day: dt.date, started_at: pd.Timestamp, journal: Journal, notifier: Notifier,
                 symbol_spec: SymbolSpec | None = None, replay: bool = False, start_mode: str = "day",
                 overrides: Mapping[str, Any] | None = None, run_from: pd.Timestamp | None = None,
                 continues: Sequence[str] = (), day_carry_pnl: float = 0.0, day_limit_usd: float = 0.0,
                 day_start_balance: float | None = None, day_group: str | None = None,
                 end_at: pd.Timestamp | None = None, entry_filter: EntryFilter | None = None,
                 entries_until: pd.Timestamp | None = None) -> None:
        if start_mode not in ("day", "now", "continue"):
            raise ValueError(f"unknown start_mode {start_mode!r}")
        if (start_mode == "continue") != (run_from is not None):
            raise ValueError("start_mode 'continue' needs run_from (and only it)")
        if preset not in system.live_presets:
            allowed = "، ".join(system.live_presets) or "هیچ"
            raise LiveRefused([f"نسخه «{preset}» برای لایو مجاز نیست؛ فقط پریست‌های لایو اجرا می‌شوند ({allowed})."])
        overrides = {k: v for k, v in (overrides or {}).items() if v is not None}
        bad = sorted(set(overrides) - set(LIVE_OVERRIDABLE))
        if bad:
            raise LiveRefused([f"این تنظیمات در لایو قابل تغییر نیستند: {', '.join(bad)}"])
        overrides = {k: v for k, v in overrides.items() if k in system.param_schema.names}
        params, errors = system.resolve_params(preset, overrides)
        if errors:
            raise LiveRefused(errors)
        self.system = system
        self.preset = preset
        self.symbol = symbol
        self.inputs = dict(inputs)
        self.day = day
        self.day_start, self.day_end = day_bounds(day)
        # backtest window end (user 2026-12-18): nothing after it is read; open positions close there (WINDOW_END)
        self.window_end = self.day_end if end_at is None else min(self.day_end, floor_to(_ts(end_at), Timeframe.M1))
        if self.window_end <= self.day_start:
            raise LiveRefused(["ساعت پایان باید داخل همان روز معاملاتی باشد."])
        self.started_at = _ts(started_at)
        self.replay = replay
        self.phase_live = "replay" if replay else "live"
        self.journal = journal
        self.notifier = notifier
        self._notifier_en = accepts_en(notifier)
        self.overrides = dict(overrides)
        self.params = params
        self.params_hash = params_hash(params)
        problems = system.live_readiness(params, self.inputs, self.day_start if replay else
                                         max(self.started_at, self.day_start), self.day_end)
        if problems:
            raise LiveRefused(problems)
        self.costs = system.default_costs(params, symbol_spec)
        self.digits = self.costs.digits
        # start_mode "day": the session is the whole UTC day (warm-up replays 00:00 -> start; equals the backtest of
        # the day). start_mode "now" (user decision 2026-12-08, the CLI default): the session starts at the start
        # time rounded down to the decision timeframe -- trades, losses and the daily guard before the user pressed
        # start do not count; it equals a backtest from that time to the end of the day.
        self.start_mode = start_mode
        # start_mode "continue" (user decision 2026-12-11): a restart on the same day re-runs from the run start of the
        # day's earlier session (same preset, params and blocks) -- the same orders, ids, open positions, busy blocks,
        # open risk and daily counts, as if that session had never stopped.
        self.continues = tuple(continues)
        if start_mode == "continue":
            run_start = min(max(self.day_start, floor_to(_ts(run_from), system.decision_timeframe)),
                            floor_to(self.started_at, system.decision_timeframe))
        elif start_mode == "day":
            run_start = self.day_start
        else:
            run_start = max(self.day_start, floor_to(self.started_at, system.decision_timeframe))
        if self.window_end <= run_start:
            raise LiveRefused(["ساعت پایان باید بعد از ساعت شروع باشد."])
        # end time of NEW entries (user 2026-12-25; None = off): limits are withdrawn there, open positions run on
        # until the end of the run. Runtime only, so params_hash is unchanged.
        self.entries_until = None if entries_until is None else floor_to(_ts(entries_until), Timeframe.M1)
        if self.entries_until is not None and self.entries_until <= run_start:
            raise LiveRefused(["ساعت پایان سیگنال جدید باید بعد از ساعت شروع باشد."])
        self._entry_end_told = False
        self.run = RunSpec(symbol=symbol, start=run_start, end=self.window_end, variant=preset, costs=self.costs)
        # shared daily account loss limit (user 2026-12-15; 0 = off): the loss of this UTC day's earlier sessions
        # (carry) counts against one limit for the whole day; runtime only, so params_hash is unchanged
        self.day_carry_pnl = float(day_carry_pnl)
        self.day_limit_usd = max(0.0, float(day_limit_usd))
        self.day_start_balance = None if day_start_balance is None else float(day_start_balance)
        # day-account group (user 2026-12-15): id of the first session of this account today (None = this session)
        self.day_group = str(day_group) if day_group else journal.session_id
        self.session = SystemSession(system, params, self.inputs, self.run, day_carry_pnl=self.day_carry_pnl,
                                     day_limit_usd=self.day_limit_usd, entry_filter=entry_filter,
                                     entries_until=self.entries_until)
        # news pause (P9; None = off): runtime filter, not a parameter, so params_hash is unchanged
        self.entry_filter = entry_filter
        self.until: pd.Timestamp | None = None
        self.warmed_up = False
        self.finished = False
        self.alerts: list[Alert] = []
        self._placed_idx = 0
        self._event_idx = 0
        self._stops_seen: set[str] = set()
        self._stop_why: dict[str, str] = {}  # UTC day -> Persian stop reason (backtest summaries)
        self._announced: set[str] = set()
        self._part_alerts: set[tuple[Any, ...]] = set()  # one alert per entry, not per TP part
        self._closed_net = 0.0  # running net of the exits drained so far (for "جمع امروز")
        self._prefix = "[بازپخش] " if replay else ""
        self.last_bid: float | None = None
        self.last_ask: float | None = None
        self.last_tick_utc: pd.Timestamp | None = None
        # real orders of a permitted live session (roadmap E5): an object with ``on_batch`` (trade_bridge.TradeBridge);
        # None = signal only. Never called in the warm-up or a replay.
        self.trader: Any | None = None

    # -------------------------------------------------------------------------------- lifecycle
    @property
    def closed_net(self) -> float:
        """Net P&L of the virtual exits alerted so far today (the "جمع امروز" of the exit alerts)."""
        return self._closed_net

    @property
    def daily_stops(self) -> list[str]:
        """UTC days on which a daily stop was detected (empty = trading allowed)."""
        return sorted(self._stops_seen)

    @property
    def daily_stop_reasons_fa(self) -> list[str]:
        """The Persian reason of each detected stop, in day order (shown in the backtest results)."""
        return [self._stop_why.get(d, d) for d in sorted(self._stops_seen)]

    def session_info(self) -> dict[str, Any]:
        info = {"system": self.system.name, "system_version": self.system.version, "preset": self.preset,
                "preset_title_fa": self.system.variant_titles_fa.get(self.preset, self.preset),
                "symbol": self.symbol, "day": self.day.isoformat(), "mode": self.phase_live,
                "started_at_utc": iso_z(self.started_at), "session_id": self.journal.session_id,
                "params": self.params, "params_hash": self.params_hash, "overrides": self.overrides,
                "inputs": {k: {"source": v.source, "sha256": v.sha256, "files": list(v.files)}
                           for k, v in self.inputs.items()},
                "costs": self.costs.to_dict(), "signal_only": self.trader is None, "start_mode": self.start_mode,
                "run_start_utc": iso_z(self.run.start), "continues": list(self.continues),
                "day_start_balance": self.day_start_balance, "day_carry_pnl": round(self.day_carry_pnl, 2),
                "day_limit_usd": round(self.day_limit_usd, 2), "day_group": self.day_group}
        if self.entries_until is not None:
            info["entries_until_utc"] = iso_z(self.entries_until)
        if self.entry_filter is not None:  # news pause (P9): only when on, so older session files look the same
            desc = dict(self.entry_filter.describe())
            ai = desc.pop("ai", None)  # the AI news layer (P13) wraps the pause: its own key
            if desc.get("enabled", True):
                info["news_pause"] = desc
            if ai:
                info["ai_news"] = ai
        return info

    def warm_up(self, snapshot: Snapshot) -> list[Alert]:
        """Replay the closed bars up to the start (journal-only), then announce the current picture once."""
        if self.warmed_up:
            raise RuntimeError("already warmed up")
        problems = self.system.preflight(self.params, self.inputs, snapshot.frames, self.run)
        if problems:
            raise LiveRefused(problems)
        self.journal.write_session(self.session_info())
        cut = min(floor_to(self.started_at, self.system.decision_timeframe), snapshot.until)
        processed = self.session.sync(snapshot.frames, cut) if cut > self.run.start else 0
        self.until = cut
        self._drain("warmup", snapshot)
        self.warmed_up = True
        if is_dev_mode():
            logger.debug("live warm-up %s %s %s: %d decision bar(s) to %s, %d order(s), %d event(s)", self.system.name,
                         self.preset, self.day, processed, cut, len(self.session.placed_log), len(self.session.events))
        pending, positions = self.session.pending_views(), self.session.position_views()
        lines = [f"سیستم {self.system.title_fa} — {self.system.variant_titles_fa.get(self.preset, self.preset)}",
                 f"نماد {self.symbol}، روز {self.day.isoformat()} (UTC)، شروع {self.started_at:%H:%M} UTC",
                 (f"گرم‌کردن تا {cut:%H:%M} UTC: {len(self.session.trades)} معامله مجازی بسته‌شده، "
                  f"{len(pending)} سفارش فعال، {len(positions)} پوزیشن مجازی باز." if self.start_mode == "day" else
                  f"ادامه جلسه {', '.join(self.continues) or '-'} از {self.run.start:%H:%M} UTC: "
                  f"{len(self.session.trades)} معامله مجازی بسته‌شده، {len(pending)} سفارش فعال، "
                  f"{len(positions)} پوزیشن مجازی باز (بلوک‌های مشغول و شمارش ضرر روزانه ادامه دارند)."
                  if self.start_mode == "continue" else
                  f"شروع تازه از {self.run.start:%H:%M} UTC: معاملات و ضررهای پیش از شروع حساب نمی‌شوند.")]
        for o in pending:
            price = "بازار" if o.kind == "MARKET" else _fmt_price(o.price, self.digits)
            lines.append(f"سفارش فعال: {o.tag} {o.side.capitalize()} {o.kind} در {price} روی بلوک {o.ref} "
                         f"(تا {_hm(o.expires_at)})")
        for p in positions:
            lines.append(f"پوزیشن مجازی باز: {p.tag} {p.side.capitalize()} از {_fmt_price(p.entry_price, self.digits)} "
                         f"SL {_fmt_price(p.sl, self.digits)} TP {_fmt_price(p.tp, self.digits)}")
        lines.append("فقط پیشنهاد است؛ هیچ سفارشی ارسال نمی‌شود." if self.trader is None else
                     "معامله خودکار روشن است؛ سیگنال‌ها در حساب معامله هم اجرا می‌شوند.")
        alert = Alert("start", f"{self._prefix}شروع پیشنهاددهی لایو {self.symbol}", "\n".join(lines), self.phase_live,
                      toast=(f"{self._prefix}سیگنال‌دهی شروع شد", ""),
                      en=f"START {self.system.name}/{self.preset} {self.symbol} {self.day.isoformat()} from "
                         f"{self.run.start:%H:%M} UTC: {len(pending)} working order(s), {len(positions)} open "
                         f"position(s); balance {self.session.balance:,.2f}, "
                         f"{'signal-only' if self.trader is None else 'REAL ORDERS ON'}")
        self._emit_alert(alert, journal_row={"event": "start", "time_utc": iso_z(self.started_at)})
        return [alert]

    def step(self, snapshot: Snapshot) -> list[Alert]:
        """Process every decision bar that closed by ``snapshot.until`` (idempotent) and alert what is new."""
        if not self.warmed_up:
            raise RuntimeError("warm_up first")
        if self.finished:
            return []
        until = min(snapshot.until, self.window_end)
        processed = self.session.sync(snapshot.frames, until)
        if self.until is None or until > self.until:
            self.until = until
        minutes = 0
        if snapshot.fill_until is not None:
            minutes = self.session.advance(snapshot.frames, min(snapshot.fill_until, self.window_end))
        self._remember_market(snapshot)
        new = self._drain(self.phase_live, snapshot)
        if is_dev_mode():
            logger.debug("live step %s until=%s fill_until=%s: %d decision bar(s), %d fill bar(s), %d alert(s), "
                         "balance %.2f", self.preset, until, snapshot.fill_until, processed, minutes, len(new),
                         self.session.balance)
        return new

    def _remember_market(self, snapshot: Snapshot) -> None:
        if snapshot.bid is not None:
            self.last_bid, self.last_ask, self.last_tick_utc = snapshot.bid, snapshot.ask, snapshot.tick_utc

    def market_view(self) -> dict[str, Any]:
        """Current picture for the page: price, open virtual positions (floating P&L, distance to SL/TP, what to
        do), working orders, balance and open risk. Read-only; floating P&L is gross, on the bid."""
        bid, ask = self.last_bid, self.last_ask
        price = bid if bid is not None else self.session.last_price
        size = self.costs.contract_size
        orders = self._orders_by_id()
        positions = []
        for p in self.session.position_views():
            sign = side_sign(p.side)
            floating = None if price is None else round((price - p.entry_price) * sign * size * p.volume, 2)
            to_sl = None if (price is None or p.sl is None) else round((price - p.sl) * sign, self.digits)
            to_tp = None if (price is None or p.tp is None) else round((p.tp - price) * sign, self.digits)
            action, action_fa = None, None
            if to_sl is not None and to_sl <= 0:
                action, action_fa = "sl_hit", "قیمت به حد ضرر رسید؛ پوزیشن را ببندید."
            elif to_tp is not None and to_tp <= 0:
                action, action_fa = "tp_hit", "قیمت به حد سود رسید؛ پوزیشن را ببندید."
            elif to_sl is not None and p.sl is not None and abs(p.entry_price - p.sl) > 0 and \
                    to_sl <= 0.25 * abs(p.entry_price - p.sl):
                action, action_fa = "near_sl", "نزدیک حد ضرر است."
            order = orders.get(p.order_id)
            positions.append({
                "order_id": p.order_id, "side": p.side, "volume": p.volume, "entry_utc": iso_z(p.entry_time),
                "entry_price": p.entry_price, "sl": p.sl, "tp": p.tp, "strategy": p.tag, "block": p.ref,
                "floating_usd": floating, "to_sl": to_sl, "to_tp": to_tp, "action": action, "action_fa": action_fa,
                "risk_usd": None if p.sl is None else round(abs(p.entry_price - p.sl) * size * p.volume, 2),
                "reason_fa": order.reason_fa if order is not None else ""})
        pending = [{"order_id": o.order_id, "kind": o.kind, "side": o.side, "price": o.price, "strategy": o.tag,
                    "block": o.ref, "placed_utc": iso_z(o.placed_at),
                    "expires_utc": iso_z(_ts(o.expires_at)) if o.expires_at is not None else None}
                   for o in self.session.pending_views()]
        budget = self.session.risk_budget_usd()
        return {"bid": bid, "ask": ask, "tick_utc": iso_z(self.last_tick_utc) if self.last_tick_utc is not None else None,
                "last_price": price, "balance": round(self.session.balance, 2),
                "initial_balance": float(self.params.get("initial_balance", 0.0)),
                "open_risk_usd": round(self.session.open_risk_usd(), 2),
                "risk_budget_usd": None if budget is None else round(budget, 2),
                "max_open_risk_pct": float(self.params.get("max_open_risk_pct", 0.0)),
                "positions": positions, "pending": pending,
                "actions": [p for p in positions if p["action"] in ("sl_hit", "tp_hit")]}

    def end_of_day(self, frames: Mapping[Timeframe, pd.DataFrame]) -> list[Alert]:
        """Day over: process the rest, close virtually (END_OF_DATA, as the backtest) and print the summary."""
        if self.finished:
            return []
        end = self.window_end
        self.session.sync(frames, end)
        if end < self.day_end:  # backtest window ended early: limits withdrawn, positions closed at the last price
            self.session.finish(frames, end, exit_reason=EXIT_WINDOW_END, cancel_reason=CANCEL_WINDOW_END)
        else:
            self.session.finish(frames, end)
        self.finished = True
        snapshot = Snapshot(frames=dict(frames), until=end, source=self.phase_live)
        out = self._drain(self.phase_live, snapshot)
        out.append(self.summary(final=True))
        return out

    def summary(self, *, final: bool) -> Alert:
        trades = self.session.trades
        net = sum(t.net_pnl for t in trades)
        wins = sum(1 for t in trades if t.net_pnl > 0)
        live_trades = [t for t in trades if t.exit_reason != EXIT_END_OF_DATA]
        lines = [f"{len(trades)} معامله مجازی بسته‌شده ({wins} سود)، خالص {net:+.2f} دلار "
                 f"(موجودی مجازی {self.session.balance:,.2f}).",
                 f"پیشنهادهای ورود امروز: {len(self.session.placed_log)}."]
        if final and len(live_trades) != len(trades):
            lines.append(f"{len(trades) - len(live_trades)} پوزیشن تا پایان روز باز ماند و مجازی با آخرین قیمت بسته "
                         "شد؛ پوزیشن واقعی را خودتان مدیریت کنید.")
        working_limits: list[Any] = []
        if not final:
            pending, positions = self.session.pending_views(), self.session.position_views()
            lines.append(f"هنوز {len(pending)} سفارش فعال و {len(positions)} پوزیشن مجازی باز است.")
            working_limits = [o for o in pending if o.kind != "MARKET" and o.order_id in self._announced]
        stops = sorted(self._stops_seen)
        if stops:
            lines.append("توقف روزانه: " + "، ".join(stops))
        title = f"{self._prefix}خلاصه روز {self.day.isoformat()} — {self.symbol}" + ("" if final else " (توقف با Ctrl+C)")
        alert = Alert("summary", title, "\n".join(lines), self.phase_live,
                      en=f"SUMMARY {self.day.isoformat()} {self.symbol}: {len(trades)} virtual trade(s), {wins} win(s), "
                         f"net {net:+.2f}, balance {self.session.balance:,.2f}, suggestions "
                         f"{len(self.session.placed_log)}{'' if final else ' (stopped)'}")
        self._emit_alert(alert, journal_row={"event": "summary", "time_utc": iso_z(self.until or self.day_start),
                                             "net_pnl": round(net, 2)})
        if working_limits:
            self._limits_left_alert(working_limits)
        return alert

    def _limits_left_alert(self, orders: list[Any]) -> None:
        """Manual stop with suggested limits still working: the user must delete them in MT5 (no auto window end)."""
        rows = [f"{o.side.capitalize()} {o.kind.capitalize()} در {_fmt_price(o.price, self.digits)} (بلوک {o.ref})"
                for o in orders]
        body = ("جلسه متوقف شد ولی این سفارش‌ها هنوز در انتظارند؛ اگر در MT5 گذاشته‌اید، حذفشان کنید:\n"
                + "\n".join(rows))
        title = f"{self._prefix}حذف Limitهای باز {self.symbol}"
        prices = "، ".join(_fmt_price(o.price, self.digits) for o in orders)
        alert = Alert("cancel", title, body, self.phase_live, toast=(title, f"حذف کنید: {prices}"),
                      en=f"STOPPED with {len(orders)} working limit(s): "
                         + ", ".join(f"{o.side} {o.kind.lower()} {_fmt_price(o.price, self.digits)}" for o in orders)
                         + " - delete them in MT5")
        self._emit_alert(alert, journal_row={"event": "limits_left", "time_utc": iso_z(self.until or self.day_start)},
                         notify=True)

    # ------------------------------------------------------------------------------- detection
    def _drain(self, phase: str, snapshot: Snapshot) -> list[Alert]:
        items: list[tuple[pd.Timestamp, int, int, Any]] = []
        seq = 0
        for order, placed_at in self.session.placed_log[self._placed_idx:]:
            items.append((placed_at, 0, seq, ("placed", order, placed_at)))
            seq += 1
        self._placed_idx = len(self.session.placed_log)
        for event in self.session.events[self._event_idx:]:
            items.append((_ts(event.time), 1, seq, ("event", event)))
            seq += 1
        self._event_idx = len(self.session.events)
        items.sort(key=lambda x: (x[0], x[1], x[2]))
        if self.trader is not None and phase == "live":
            self._trade(items, snapshot)  # before the alerts: an order must not wait for a toast
        out: list[Alert] = []
        for _, _, _, item in items:
            alert = (self._on_placed(item[1], item[2], phase, snapshot) if item[0] == "placed"
                     else self._on_event(item[1], phase))
            if alert is not None:
                out.append(alert)
        out.extend(self._check_stops(phase))
        out.extend(self._check_entry_end(phase, snapshot))
        return out

    def _check_entry_end(self, phase: str, snapshot: Snapshot) -> list[Alert]:
        """One alert when the end time of new entries is reached (the session goes on for the open positions)."""
        end = self.entries_until
        if end is None or self._entry_end_told or self.finished:
            return []
        if max(snapshot.until, snapshot.fill_until or snapshot.until) < end:
            return []
        self._entry_end_told = True
        n = len(self.session.position_views())
        left = f"{n} پوزیشن باز تا حد ضرر یا حد سود خود دنبال می‌شود." if n else "پوزیشن بازی نمانده است."
        body = ("ساعت پایان سیگنال جدید رسید؛ سفارش‌های در انتظار لغو شد و در این جلسه پیشنهاد جدیدی داده نمی‌شود. "
                f"{left} تا وقتی پوزیشن باز دارید جلسه را متوقف نکنید.")
        toast = (f"{self._prefix}پایان سیگنال جدید", left)
        alert = Alert("stop", toast[0], body, phase, toast=toast,
                      en=f"END OF NEW ENTRIES {end:%H:%M} UTC: {n} open position(s) still followed")
        self._emit_alert(alert, journal_row={"event": "entry_end", "time_utc": iso_z(end)}, notify=phase != "warmup")
        return [alert] if phase != "warmup" else []

    def _trade(self, items: Sequence[tuple[pd.Timestamp, int, int, Any]], snapshot: Snapshot) -> None:
        """Hand the new orders and events to the trade bridge; it never breaks the signal loop."""
        assert self.trader is not None
        fill = snapshot.frames.get(self.system.fill_timeframe)

        def ref_price(at: pd.Timestamp) -> float | None:
            """Close of the last fill bar before ``at``: the price the decision was made on."""
            if fill is None or not len(fill):
                return None
            before = fill.loc[fill["time"] < at, "close"]
            return float(before.iloc[-1]) if len(before) else None

        try:
            self.trader.on_batch([i[3] for i in items], levels=lambda o, bid: self._levels(o, bid)[:2], ref_price=ref_price,
                                 quote=(snapshot.bid, snapshot.tick_utc))
        except Exception:
            logger.exception("live: trade bridge failed")

    def _orders_by_id(self) -> dict[str, PlaceOrder]:
        return {o.order_id: o for o, _ in self.session.placed_log}

    def _levels(self, order: PlaceOrder, ref: float | None) -> tuple[float | None, float | None, str]:
        """Indicative SL/TP for a suggestion: from the limit price, or from ``ref`` for a market entry."""
        base = order.price if order.kind != "MARKET" else ref
        sign = side_sign(order.side)
        sl = order.sl
        if sl is None and order.sl_distance is not None and base is not None:
            sl = round(base - sign * order.sl_distance, self.digits)
        note = ""
        tp = order.tp
        if tp is None and base is not None:
            if order.tp_distance is not None:
                tp = round(base + sign * order.tp_distance, self.digits)
            elif order.tp_r_multiple is not None and sl is not None:
                tp = round(base + sign * order.tp_r_multiple * abs(base - sl), self.digits)
                note = f"{order.tp_r_multiple:g}R از قیمت ورود"
        if order.kind == "MARKET" and tp is not None and order.tp is None:
            note = (note + "؛ " if note else "") + "تقریبی، از قیمت فعلی"
        return sl, tp, note

    def _first_of_parts(self, order: PlaceOrder | None, what: str, time: Any, reason: str = "") -> bool:
        """The TP parts of one entry (``meta.part_root``, six take-profits) act together: only the first of the same
        kind, bar and reason is announced; the others are journal rows only. True for every other order."""
        root = order.meta.get("part_root") if order is not None and order.meta else None
        if root is None:
            return True
        key = (root, what, str(time), reason)
        if key in self._part_alerts:
            return False
        self._part_alerts.add(key)
        return True

    def _parts_of(self, order: PlaceOrder) -> list[PlaceOrder]:
        root = order.meta.get("part_root") if order.meta else None
        return [] if root is None else [o for o, _ in self.session.placed_log if o.meta and o.meta.get("part_root") == root]

    def _on_placed(self, order: PlaceOrder, placed_at: pd.Timestamp, phase: str, snapshot: Snapshot) -> Alert | None:
        side = order.side.capitalize()
        bid, ask = snapshot.bid, snapshot.ask
        if bid is not None:
            ref, ref_source = float(bid), "bid"
        else:
            dec = snapshot.frames.get(self.system.decision_timeframe)
            fill = snapshot.frames.get(self.system.fill_timeframe)
            last = fill if fill is not None and len(fill) else dec
            ref = float(last["close"].iloc[-1]) if last is not None and len(last) else None
            ref_source = "last_close"
        sl, tp, tp_note = self._levels(order, ref)
        late = self.until is not None and placed_at < self.until - self.system.decision_timeframe.delta
        if order.kind == "MARKET":
            market = (f"Bid {_fmt_price(bid, self.digits)} / Ask {_fmt_price(ask, self.digits)}" if bid is not None
                      else f"آخرین close {_fmt_price(ref, self.digits)}")
            entry_line = f"ورود: همین الان در قیمت بازار ({market})"
        else:
            entry_line = f"ورود: {side} {order.kind.capitalize()} در {_fmt_price(order.price, self.digits)}"
        tp_text = "ندارد (خروج فقط با حد ضرر پله‌ای)" if tp is None and order.trail is not None else _fmt_price(tp, self.digits)
        lines = [entry_line,
                 f"حد ضرر: {_fmt_price(sl, self.digits)} | حد سود: {tp_text}"
                 + (f" ({tp_note})" if tp_note else ""),
                 f"حجم: {order.volume:g} لات | استراتژی: {order.tag} | بلوک: {order.ref}",
                 f"اعتبار تا: {_hm(order.expires_at)} UTC | زمان پیشنهاد: {placed_at:%H:%M} UTC"]
        leg = order.meta.get("leg") if order.meta else None
        if leg:
            lines.append(f"پله {leg} از {order.meta.get('legs')} سیگنال {order.meta.get('signal_id', '')}"
                         f" | ریسک برنامه‌ریزی‌شده ≈ {order.meta.get('risk_usd', 0):.2f} دلار")
        if order.meta and order.meta.get("risk_warning"):
            lines.append(f"هشدار حجم: حجم محاسبه‌شده کمتر از حداقل بود؛ با {order.volume:g} لات ریسک واقعی ≈ "
                         f"{order.meta.get('risk_pct_actual', 0):.2f}٪ موجودی است.")
        if order.trail is not None:
            lines.append("مدیریت پله‌ای: در +0.5R حد ضرر به نقطه ورود، از آن به بعد هر 0.5R جلوتر"
                         + ("؛ از 1R حد سود همیشه 1R جلوتر از آخرین پله" if order.trail.tp_extend and tp is not None
                            else "؛ حد سود ندارد") + ". هر جابه‌جایی جدا اعلام می‌شود."
                         + (" R از میانگین ورود پله‌های پرشده حساب می‌شود و حد ضرر جدید برای همه پله‌های باز یکی است."
                            if order.trail_group else ""))
        parts = sorted(self._parts_of(order), key=lambda o: o.tp_r_multiple or 0.0)
        if len(parts) > 1:
            steps = [f"{o.volume:g} لات → {_fmt_price(self._levels(o, ref)[1], self.digits)}" for o in parts]
            lines.append(f"این ورود {len(parts)} بخش دارد (کل {sum(o.volume for o in parts):g} لات)؛ حد سودها: "
                         + "، ".join(steps) + ". بعد از حد سود اول، حد ضرر بقیه به نقطه ورود می‌رود و جدا اعلام می‌شود.")
        if order.reason_fa:
            lines.append(f"دلیل: {order.reason_fa}")
        if late:
            lines.append("توجه: این پیشنهاد با تاخیر رسید (قطعی داده)؛ پیش از ورود وضعیت فعلی بازار را ببینید.")
        title = f"{self._prefix}پیشنهاد ورود {side} {self.symbol}"
        where = (f"market (bid {_fmt_price(bid, self.digits)} / ask {_fmt_price(ask, self.digits)})"
                 if order.kind == "MARKET" else f"{order.kind.lower()} {_fmt_price(order.price, self.digits)}")
        if order.kind == "MARKET":
            entry = ask if order.side == "buy" and ask is not None else ref
        else:
            entry = order.price
        short_title = f"{self._prefix}{side} {order.kind.capitalize()} {self.symbol}"
        short_body = f"نقطه ورود: {_fmt_price(entry, self.digits)}" + (" (با تاخیر)" if late else "")
        if order.meta and order.meta.get("entry_mode") == "pending" and order.meta.get("leg") == 1:
            # no-confirmation signal: one toast names both limits (leg 2 follows as its own row)
            sibling = next((o for o, _ in self.session.placed_log if o.meta
                            and o.meta.get("signal_id") == order.meta.get("signal_id") and o.meta.get("leg") == 2), None)
            if sibling is not None:
                short_body = (f"دو Limit: {_fmt_price(order.price, self.digits)} و "
                              f"{_fmt_price(sibling.price, self.digits)}" + (" (با تاخیر)" if late else ""))
        if len(parts) > 1:
            short_body += f" | {sum(o.volume for o in parts):g} لات در {len(parts)} حد سود"
        alert = Alert("order", title, "\n".join(lines), phase, toast=(short_title, short_body),
                      en=f"ENTRY {side.upper()} {self.symbol} {where} SL {_fmt_price(sl, self.digits)} TP "
                         f"{_fmt_price(tp, self.digits)} vol {order.volume:g} {order.tag} block {order.ref} "
                         f"id {order.order_id}{' (late)' if late else ''}")
        self._announced.add(order.order_id)
        notify = phase != "warmup" and self._first_of_parts(order, "order", placed_at)
        self.journal.suggestion({
            "phase": phase, "order_id": order.order_id, "placed_utc": iso_z(placed_at), "strategy": order.tag,
            "block": order.ref, "side": order.side, "kind": order.kind, "entry_price": order.price,
            "market_bid": bid, "market_ask": ask, "ref_price": ref, "ref_source": ref_source, "sl": sl, "tp": tp,
            "tp_note": tp_note, "volume": order.volume,
            "expires_utc": iso_z(_ts(order.expires_at)) if order.expires_at is not None else None,
            "reason_fa": order.reason_fa, "preset": self.preset, "params_hash": self.params_hash})
        self._emit_alert(alert, journal_row={"event": "order", "time_utc": iso_z(placed_at), "order_id": order.order_id,
                                             "strategy": order.tag, "block": order.ref, "side": order.side,
                                             "kind": order.kind, "price": order.price, "sl": sl, "tp": tp,
                                             "volume": order.volume}, notify=notify)
        return alert if notify else None

    def _on_event(self, event: Event, phase: str) -> Alert | None:
        orders = self._orders_by_id()
        order = orders.get(event.order_id)
        base_row: dict[str, Any] = {"time_utc": iso_z(_ts(event.time)), "order_id": event.order_id,
                                    "strategy": event.tag, "block": event.ref,
                                    "side": order.side if order else getattr(event, "side", None),
                                    "kind": order.kind if order else None,
                                    "volume": order.volume if order else None}
        first = self._first_of_parts(order, type(event).__name__, event.time, getattr(event, "reason", ""))
        loud = phase != "warmup" and first
        if isinstance(event, Filled):
            text = (f"ورود مجازی {event.side.capitalize()} {self.symbol} در {_fmt_price(event.price, self.digits)} "
                    f"({event.time:%H:%M} UTC)، SL {_fmt_price(event.sl, self.digits)}، TP "
                    f"{_fmt_price(event.tp, self.digits)} — {event.tag} بلوک {event.ref}")
            alert = Alert("fill", f"{self._prefix}ورود مجازی", text, phase,
                          en=f"FILL  {event.side.upper()} {self.symbol} @ {_fmt_price(event.price, self.digits)} "
                             f"({event.time:%H:%M} UTC) SL {_fmt_price(event.sl, self.digits)} TP "
                             f"{_fmt_price(event.tp, self.digits)} {event.tag} block {event.ref} (virtual)")
            self._emit_alert(alert, journal_row={**base_row, "event": "fill", "price": event.price, "sl": event.sl,
                                                 "tp": event.tp, "reason": "gap_fill" if event.gap_fill else ""},
                             notify=loud)
            return alert if loud else None
        if isinstance(event, Exited):
            self._closed_net += event.net_pnl
            day_net = self._closed_net
            reason = EXIT_REASONS_FA.get(event.reason, event.reason)
            title = f"{self._prefix}بستن مجازی {event.side.capitalize()} {self.symbol} — {reason}"
            body = (f"خروج در {_fmt_price(event.price, self.digits)} ({event.time:%H:%M} UTC)، سود/زیان خالص "
                    f"{event.net_pnl:+.2f} دلار{' (کندل مبهم)' if event.ambiguous else ''}\n"
                    f"{event.tag} بلوک {event.ref} | جمع امروز: {day_net:+.2f} دلار")
            if event.reason == EXIT_INVALIDATED:
                title = f"{self._prefix}خروج زودتر {event.side.capitalize()} {self.symbol} — سناریو باطل شد"
                body = ("کندل ۱۵ دقیقه‌ای برخلاف پوزیشن آن طرف بلوک بسته شد؛ پوزیشن را همین الان در قیمت بازار "
                        "ببندید.\n" + body)
            if event.reason == EXIT_INVALIDATED:
                short = (f"{self._prefix}همین الان ببندید: {event.side.capitalize()} {self.symbol}", "سناریو باطل شد")
            else:
                short = (f"{self._prefix}خروج {event.side.capitalize()} {self.symbol} — {reason}",
                         f"{event.net_pnl:+.2f}$")
            if event.reason == EXIT_DAY_CLOSE:
                body = "ساعت بستن شبانه رسید؛ پوزیشن را همین الان در قیمت بازار ببندید.\n" + body
                short = (f"{self._prefix}همین الان ببندید: {event.side.capitalize()} {self.symbol}", "بستن شبانه")
            root = order.meta.get("part_root") if order is not None and order.meta else None
            same = [t for t in self.session.trades if root is not None and t.meta.get("part_root") == root
                    and t.exit_reason == event.reason and _ts(t.exit_time) == _ts(event.time)]
            if len(same) > 1:  # the parts of one entry that left together: one alert with their sum
                total, lots = sum(t.net_pnl for t in same), sum(t.volume for t in same)
                body += f"\n{len(same)} بخش این ورود با هم بسته شدند: {lots:g} لات، جمع {total:+.2f} دلار."
                if event.reason not in (EXIT_INVALIDATED, EXIT_DAY_CLOSE):
                    short = (short[0], f"{total:+.2f}$ ({len(same)} بخش)")
            alert = Alert("exit", title, body, phase, toast=short,
                          en=f"EXIT  {event.side.upper()} {self.symbol} @ {_fmt_price(event.price, self.digits)} "
                             f"({event.time:%H:%M} UTC) {event.reason} net {event.net_pnl:+.2f} "
                             f"{'(ambiguous) ' if event.ambiguous else ''}day {day_net:+.2f} {event.tag} block "
                             f"{event.ref} (virtual)")
            self._emit_alert(alert, journal_row={**base_row, "event": "exit", "price": event.price,
                                                 "net_pnl": round(event.net_pnl, 2), "reason": event.reason},
                             notify=loud)
            return alert if loud else None
        if isinstance(event, PartialClosed):
            # P12 automatic partial close: the profit locked by this part counts in the day like an exit
            self._closed_net += event.net_pnl
            side = event.side.capitalize()
            title = f"{self._prefix}بستن بخشی {side} {self.symbol} — {event.volume:g} لات"
            body = (f"{event.volume:g} لات در {_fmt_price(event.price, self.digits)} ({event.time:%H:%M} UTC) بسته شد، "
                    f"سود قطعی {event.net_pnl:+.2f} دلار؛ {event.remaining:g} لات با همان حد ضرر و سود باز است.\n"
                    f"{event.tag} بلوک {event.ref} | سفارش {event.order_id} | جمع امروز: {self._closed_net:+.2f} دلار")
            alert = Alert("partial", title, body, phase,
                          toast=(f"{self._prefix}بستن بخشی {side} {self.symbol}", f"{event.net_pnl:+.2f}$ قطعی شد"),
                          en=f"PART  {event.side.upper()} {self.symbol} {event.volume:g} lot @ "
                             f"{_fmt_price(event.price, self.digits)} ({event.time:%H:%M} UTC) net {event.net_pnl:+.2f} "
                             f"left {event.remaining:g} {event.tag} block {event.ref} (virtual)")
            self._emit_alert(alert, journal_row={**base_row, "event": "partial", "price": event.price,
                                                 "volume": event.volume, "net_pnl": round(event.net_pnl, 2),
                                                 "reason": f"{event.reason} {event.volume:g}/{event.remaining:g}"},
                             notify=phase != "warmup")
            return alert if phase != "warmup" else None
        if isinstance(event, Modified):
            side = event.side.capitalize()
            parts = []
            if event.sl != event.prev_sl:
                parts.append(f"حد ضرر را به {_fmt_price(event.sl, self.digits)} ببرید "
                             f"(قبلی {_fmt_price(event.prev_sl, self.digits)})")
            if event.tp != event.prev_tp:
                parts.append(f"حد سود را به {_fmt_price(event.tp, self.digits)} ببرید "
                             f"(قبلی {_fmt_price(event.prev_tp, self.digits)})")
            title = f"{self._prefix}جابه‌جایی SL/TP {side} {self.symbol} — رسید به {event.reached_r:g}R"
            body = (f"قیمت به {_fmt_price(event.level, self.digits)} رسید ({event.time:%H:%M} UTC).\n" + "\n".join(parts)
                    + f"\n{event.tag} بلوک {event.ref} | سفارش {event.order_id}")
            if order is not None and order.meta and order.meta.get("part_root"):
                body += "\nبرای همه بخش‌های باز همین ورود."
            pos = next((x for x in self.session.position_views() if x.position_id == event.position_id), None)
            entry = f" ورود {_fmt_price(pos.entry_price, self.digits)}" if pos is not None else ""
            short = (f"{self._prefix}{side} {self.symbol}{entry}: {event.reached_r:g}R",
                     " / ".join(x for x in (f"SL → {_fmt_price(event.sl, self.digits)}"
                                            if event.sl != event.prev_sl else "",
                                            f"TP → {_fmt_price(event.tp, self.digits)}"
                                            if event.tp != event.prev_tp else "") if x))
            alert = Alert("modify", title, body, phase, toast=short,
                          en=f"MOVE  {event.side.upper()} {self.symbol} reached {event.reached_r:g}R "
                             f"@ {_fmt_price(event.level, self.digits)} SL {_fmt_price(event.prev_sl, self.digits)}->"
                             f"{_fmt_price(event.sl, self.digits)} TP {_fmt_price(event.prev_tp, self.digits)}->"
                             f"{_fmt_price(event.tp, self.digits)} {event.tag} block {event.ref} (virtual)")
            self._emit_alert(alert, journal_row={**base_row, "event": "modify", "price": event.level, "sl": event.sl,
                                                 "tp": event.tp, "reason": f"{event.reached_r:g}R"}, notify=loud)
            return alert if loud else None
        if isinstance(event, (Cancelled, Expired)):
            expired = isinstance(event, Expired)
            reason = "expired" if expired else event.reason
            announced = event.order_id in self._announced
            reason_fa = "پایان اعتبار" if expired else CANCEL_REASONS_FA.get(event.reason, event.reason)
            if announced:
                title = f"{self._prefix}{'انقضای' if expired else 'لغو'} پیشنهاد {event.tag} {self.symbol}"
                body = f"پیشنهاد {event.order_id} (بلوک {event.ref}) {'منقضی' if expired else 'لغو'} شد: {reason_fa}."
                if order is not None and order.kind != "MARKET":
                    body += f"\nسفارش {order.kind.capitalize()} در {_fmt_price(order.price, self.digits)} را حذف کنید."
            else:
                title = f"{self._prefix}پیشنهاد صادر نشد"
                body = f"سفارش {event.order_id} (بلوک {event.ref}) پذیرفته نشد: {reason_fa}."
            # an order refused before it was ever suggested (daily stop) is journal-only
            notify = loud and announced
            if order is not None and announced and len(self._parts_of(order)) > 1:
                body += "\nهمه بخش‌های این ورود با هم لغو شدند."
            what = " ".join(x for x in ((order.side.capitalize(), order.kind.capitalize()) if order is not None
                                        else ()) + (self.symbol,))
            short = (f"{self._prefix}{'منقضی' if expired else 'لغو'}: {what}",
                     f"سفارش {_fmt_price(order.price, self.digits)} را حذف کنید"
                     if order is not None and order.kind != "MARKET" else "")
            alert = Alert("cancel", title, body, phase, toast=short,
                          en=f"{'EXPIRE' if expired else 'CANCEL'} {event.order_id} block {event.ref} ({reason})"
                             f"{'' if announced else ' - never suggested'}")
            self._emit_alert(alert, journal_row={**base_row, "event": "expire" if expired else "cancel",
                                                 "reason": reason}, notify=notify)
            return alert if notify else None
        return None

    def _check_stops(self, phase: str) -> list[Alert]:
        days = {d.isoformat(): r for d, r in self.session.guard.stopped.items()}
        notes = self.system.state_notes(self.session.state) or {}
        for d in notes.get("halted_days", []) or []:
            days.setdefault(str(d), "daily_loss_limit")
        out: list[Alert] = []
        for day, reason in sorted(days.items()):
            if day in self._stops_seen:
                continue
            self._stops_seen.add(day)
            why = self._stop_reason_fa(reason)
            self._stop_why[day] = why
            if reason == STOP_DAY_LOSS:
                # the shared daily account limit belongs to the whole UTC day: new sessions today are refused too
                body = (f"{why} رسید؛ همه پیشنهادهای در انتظار لغو شد و تا پایان روز (روز UTC، ساعت ۰۳:۳۰ تهران) "
                        "پیشنهاد جدیدی داده نمی‌شود. برای همین حساب امروز جلسه جدید شروع نمی‌شود. "
                        "برای حساب دیگر، جلسه را شروع کنید و «حساب دیگر» را انتخاب کنید. "
                        "پوزیشن‌های باز را خودتان مدیریت کنید.")
                toast = (f"{self._prefix}توقف پیشنهادها برای این حساب تا پایان روز", "حد ضرر روزانه حساب پر شد")
                en = (f"DAY STOP {day} ({reason}): daily account loss limit reached, no new session of this account "
                      "today")
            else:
                # the stop belongs to THIS session only (start_mode "now"): a new session counts from zero
                body = (f"{why} رسید؛ همه پیشنهادهای در انتظار لغو شد و در این جلسه پیشنهاد جدیدی داده نمی‌شود. "
                        "برای ادامه در ساعت دیگر، جلسه را متوقف و دوباره شروع کنید (شمارش از صفر). "
                        "پوزیشن‌های باز را خودتان مدیریت کنید.")
                toast = (f"{self._prefix}توقف پیشنهادها در این جلسه", "برای ادامه، جلسه جدید شروع کنید")
                en = f"SESSION STOP {day} ({reason}): no new suggestions in this session"
            alert = Alert("stop", toast[0], body, phase, toast=toast, en=en)
            self._emit_alert(alert, journal_row={"event": "daily_stop", "time_utc": iso_z(self.until or self.day_start),
                                                 "reason": reason}, notify=phase != "warmup")
            if phase != "warmup":
                out.append(alert)
        return out

    def _stop_reason_fa(self, reason: str) -> str:
        p = self.params
        if reason == "loss":
            return f"حد ضرر جلسه ({float(p.get('daily_loss_stop_pct', 0)):g}٪ موجودی)"
        if reason == "profit":
            return f"حد سود جلسه ({float(p.get('daily_profit_stop_pct', 0)):g}٪ موجودی)"
        if reason == STOP_DAY_LOSS:
            return (f"حد ضرر روزانه حساب ({self.day_limit_usd:.2f}$؛ ضرر جلسه‌های قبلی امروز "
                    f"{self.day_carry_pnl:+.2f}$)")
        if reason == "daily_loss_limit":
            parts = []
            if int(p.get("max_consecutive_losses", 0) or 0) > 0:
                parts.append(f"{int(p['max_consecutive_losses'])} ضرر پشت‌سرهم")
            if int(p.get("max_daily_losses", 0) or 0) > 0:
                parts.append(f"{int(p['max_daily_losses'])} ضرر در جلسه")
            return "سقف تعداد ضرر" + (f" ({' یا '.join(parts)})" if parts else "")
        return reason

    def _emit_alert(self, alert: Alert, *, journal_row: Mapping[str, Any], notify: bool | None = None) -> None:
        do_notify = (alert.phase != "warmup") if notify is None else notify
        self.journal.event({"phase": alert.phase, **journal_row, "message_fa": f"{alert.title}: {alert.body}"})
        if is_dev_mode():
            logger.debug("live alert [%s/%s] notify=%s %s | %s", alert.phase, alert.kind, do_notify, alert.title,
                         alert.body.replace("\n", " | "))
        if not do_notify:
            return
        self.alerts.append(alert)
        extra: dict[str, Any] = {}
        if self._notifier_en and alert.en:
            extra["en"] = alert.en
        if alert.toast is not None and accepts_toast(self.notifier):
            extra["toast"] = alert.toast
        if accepts_data(self.notifier):
            extra["data"] = dict(journal_row)
        try:
            self.notifier.notify(alert.title, alert.body, kind=alert.kind, **extra)
        except Exception:  # a notifier must never break the loop
            logger.warning("notifier failed for %s", alert.kind)
            if is_dev_mode():
                logger.debug("notifier failure", exc_info=True)


def _hm(value: Any) -> str:
    if value is None:
        return "-"
    return f"{_ts(value):%H:%M}"


# -------------------------------------------------------------------------------------------- drivers

def run_replay(runner: LiveSystemRunner, feed: ReplayFeed, *, speed: float = 0.0,
               sleep: Callable[[float], None] = time.sleep,
               should_stop: Callable[[], bool] | None = None,
               progress: Callable[[int, int], None] | None = None) -> list[Alert]:
    """Warm up to ``runner.started_at``, then step through every later decision close, then end the day (or the
    backtest window). ``should_stop`` (checked between bars) abandons the run WITHOUT ending it (cancelled);
    ``progress(done, total)`` reports the decision bars."""
    out = runner.warm_up(feed.snapshot(floor_to(runner.started_at, runner.system.decision_timeframe)))
    # only the closes after the warm-up and within the window (user 2026-12-18): later bars are never read
    closes = [c for c in feed.closes() if (runner.until or runner.day_start) < c <= runner.window_end]
    for done, close in enumerate(closes, start=1):
        if should_stop is not None and should_stop():
            return out
        if progress is not None:
            progress(done, len(closes))
        out.extend(runner.step(feed.snapshot(close)))
        if speed > 0:
            sleep(speed)
    out.extend(runner.end_of_day(feed.frames))
    return out


@dataclass
class LiveLoopState:
    """Progress of :func:`run_live`; pass your own instance to watch it from another thread (the signals UI)."""

    down_since: pd.Timestamp | None = None
    attempts: int = 0
    polls: int = 0
    errors: int = 0
    last_poll_at: pd.Timestamp | None = None
    next_poll_at: pd.Timestamp | None = None
    last_error: str | None = None
    stopped: bool = False  # ended by ``should_stop`` (not by the end of the day)


def next_poll_time(now: pd.Timestamp, processed_until: pd.Timestamp | None, tf: Timeframe,
                   fill_tf: Timeframe | None = None) -> pd.Timestamp:
    """First poll time strictly after ``now`` (= the last poll): decision boundary + 5 s, retries at +20/+60/+180 s
    while that boundary is not processed yet, else the next decision boundary + 5 s. With ``fill_tf`` (live minute
    updates) also every fill boundary + 5 s, whichever comes first."""
    boundary = floor_to(now, tf)
    target = boundary + tf.delta + pd.Timedelta(seconds=POLL_OFFSETS_S[0])
    if processed_until is None or processed_until < boundary:
        for offset in POLL_OFFSETS_S:
            t = boundary + pd.Timedelta(seconds=offset)
            if t > now:
                target = t
                break
    if fill_tf is not None:
        fb = floor_to(now, fill_tf) + pd.Timedelta(seconds=POLL_OFFSETS_S[0])
        if fb <= now:
            fb += fill_tf.delta
        target = min(target, fb)
    return target


def run_live(runner: LiveSystemRunner, feed: Mt5Feed, *, clock: Callable[[], pd.Timestamp],
             sleep: Callable[[float], None] = time.sleep, out: TextIO | None = None,
             max_polls: int | None = None, state: LiveLoopState | None = None,
             should_stop: Callable[[], bool] | None = None, poll_now: Callable[[], bool] | None = None,
             minute_updates: bool = True) -> list[Alert]:
    """The live loop (module docstring). Returns the alerts; ends at the end of the UTC day (or ``max_polls``, or
    as soon as ``should_stop()`` is true -- checked before every wait and poll; then ``state.stopped`` is set and
    the day is NOT finished, the caller prints the interim summary as for Ctrl+C)."""
    out = out or sys.stdout
    state = state if state is not None else LiveLoopState()
    stop_requested = should_stop or (lambda: False)
    alerts: list[Alert] = []
    tf = runner.system.decision_timeframe
    fill_tf = runner.system.fill_timeframe if minute_updates else None
    poll_requested = poll_now or (lambda: False)
    grace = pd.Timedelta(seconds=POLL_OFFSETS_S[0])
    last_frames: dict[Timeframe, pd.DataFrame] | None = None

    last_poll_at = clock()

    def poll() -> Snapshot | None:
        nonlocal last_frames, last_poll_at
        state.polls += 1
        last_poll_at = clock()
        state.last_poll_at = last_poll_at
        try:
            snap = feed.snapshot(clock())
        except FeedUnavailable as exc:
            state.errors += 1
            state.last_error = str(exc)
            delay = RECONNECT_BACKOFF_S[min(state.attempts, len(RECONNECT_BACKOFF_S) - 1)]
            state.attempts += 1
            if state.down_since is None:
                state.down_since = clock()
                print(f"MT5 connection or data unavailable; retrying every few seconds ({exc}).", file=out)
                runner.journal.event({"phase": runner.phase_live, "event": "error", "time_utc": iso_z(clock()),
                                      "reason": "mt5_down", "message_fa": str(exc)})
            logger.warning("live: data unavailable (attempt %d, retry in %d s)", state.attempts, delay)
            if is_dev_mode():
                logger.debug("live: feed failure detail: %s", exc, exc_info=True)
            sleep(delay)
            return None
        if state.down_since is not None:
            print(f"MT5 connection restored (down since {state.down_since:%H:%M:%S} UTC).", file=out)
            runner.journal.event({"phase": runner.phase_live, "event": "reconnected", "time_utc": iso_z(clock())})
            state.down_since, state.attempts = None, 0
            state.last_error = None  # recovered (the outage stays in the journal and the console)
        last_frames = snap.frames
        return snap

    while not runner.warmed_up:
        if max_polls is not None and state.polls >= max_polls:
            return alerts
        if stop_requested():
            state.stopped = True
            return alerts
        snap = poll()
        if snap is not None:
            alerts.extend(runner.warm_up(snap))
    while True:
        if max_polls is not None and state.polls >= max_polls:
            break
        if stop_requested():
            state.stopped = True
            break
        now = clock()
        if now >= runner.day_end + grace:
            snap = poll()
            if snap is None and last_frames is None:
                continue
            frames = snap.frames if snap is not None else last_frames
            assert frames is not None
            try:
                alerts.extend(runner.end_of_day(frames))
            except Exception:
                logger.exception("live: end-of-day processing failed")
            break
        # scheduled from the LAST poll (recomputing from "now" would keep sliding the target ahead)
        target = next_poll_time(last_poll_at, runner.until, tf, fill_tf)
        state.next_poll_at = target
        wait = (target - now).total_seconds()
        if wait > 0 and not poll_requested():
            sleep(min(wait, 30.0))
            continue
        snap = poll()
        if snap is None:
            continue
        try:
            alerts.extend(runner.step(snap))
        except Exception as exc:  # never crash the loop on one bad step
            state.errors += 1
            state.last_error = f"{type(exc).__name__}: {exc}"
            logger.exception("live: step failed")
            runner.journal.event({"phase": runner.phase_live, "event": "error", "time_utc": iso_z(clock()),
                                  "reason": type(exc).__name__, "message_fa": str(exc)})
            sleep(POLL_OFFSETS_S[1])
    return alerts


__all__ = ["Alert", "ConsoleNotifier", "EVENT_COLUMNS", "FeedUnavailable", "Journal", "LIVE_OVERRIDABLE",
           "LiveLoopState", "LiveRefused", "accepts_data", "accepts_en", "accepts_toast",
           "LiveSystemRunner", "Mt5Feed", "Notifier", "ReplayFeed", "SUGGESTION_COLUMNS", "Snapshot", "ToastNotifier",
           "closed_frames", "day_bounds", "floor_to", "next_poll_time", "run_live", "run_replay", "toast_command",
           "toast_script"]
