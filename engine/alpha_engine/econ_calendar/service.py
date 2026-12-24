"""The economic calendar of the engine (P9): sources, cache, in-memory index, background refresh.

Sources, in order:

1. **MT5's own calendar: not available from Python.** The ``MetaTrader5`` package (5.0.6180, installed) has no
   calendar function at all -- the calendar (``CalendarValueHistory`` ...) exists only inside MQL5 programs. So no
   MT5 read is made for the calendar and no child process is needed. A history file exported by the user (e.g. from
   an MQL5 script) can be dropped into ``data/calendar/import/`` (:mod:`.cache`); it is read like any import.
2. **Forex Factory's weekly feed** (:mod:`.forexfactory`): the main source. Asked at most every
   ``refresh_minutes`` by the background thread; on error the cache stays in use (offline fallback) and the next try
   waits 5, 10, 20 ... up to 60 minutes (or what a 429 asks).

Never blocking: :meth:`EconomicCalendar.events` / :meth:`upcoming` read memory only; the network is touched only
by :meth:`refresh` (the background thread, or the page's "refresh" button) with a 15 s timeout per feed.

Internal API (for the warnings, the news pause and P13 -- the news analysis that comes next)::

    cal.events(start, end, importance={"high"}, currencies={"USD"})   # [start, end), sorted by time
    cal.upcoming(now, dt.timedelta(hours=6), importance={"high"}, currencies={"USD"})
    cal.next_event(now, ...)                                          # first event at/after now, or None
    cal.covered(start, end)                                           # did a fetch / import speak for that range?
    cal.status()                                                      # source, last fetch, error, counts
"""

from __future__ import annotations

import bisect
import datetime as dt
import threading
import time as _time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import httpx

from ..logging_setup import get_logger, is_dev_mode
from .cache import CalendarCache
from .events import CalendarEvent, as_utc, iso_utc, matches, parse_utc
from .forexfactory import FeedError, FeedResult, fetch_week
from .settings import CalendarSettings, SettingsStore

logger = get_logger(__name__)

TICK_S = 30.0
BACKOFF_MIN = (5, 10, 20, 40, 60)
MT5_NOTE_FA = ("تقویم خود MT5 از پایتون در دسترس نیست (پکیج MetaTrader5 تابع تقویم ندارد)؛ "
               "منبع اصلی فارکس فکتوری است.")

Fetcher = Callable[[], FeedResult]
Clock = Callable[[], dt.datetime]


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _set(values: Iterable[str] | None, upper: bool = False) -> frozenset[str] | None:
    if values is None:
        return None
    out = frozenset((v.upper() if upper else v.lower()) for v in values if v)
    return out or None


class EconomicCalendar:
    """See module docstring. ``transport`` (tests: ``httpx.MockTransport``) or ``fetcher`` replace the network."""

    def __init__(self, data_dir: Path | str, *, transport: httpx.BaseTransport | None = None,
                 fetcher: Fetcher | None = None, clock: Clock = _utc_now, xml_tz: str = "UTC") -> None:
        self.data_dir = Path(data_dir)
        self.cache = CalendarCache(self.data_dir)
        self.settings_store = SettingsStore(self.data_dir)
        self.clock = clock
        self.xml_tz = xml_tz
        self._transport = transport
        self._fetcher = fetcher
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._events: list[CalendarEvent] = []
        self._times: list[dt.datetime] = []
        self._loaded = False
        self._import_notes: list[str] = []
        self._fails = 0
        self._next_try: dt.datetime | None = None
        self.version = 0  # +1 at every (re)load; lets callers cache derived data
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._tick_listeners: list[Callable[[dt.datetime], None]] = []

    # ------------------------------------------------------------------------------ settings
    def settings(self) -> CalendarSettings:
        return self.settings_store.read()

    # ------------------------------------------------------------------------------ index
    def reload(self) -> None:
        """Re-read the cache + import files into memory (after a fetch, or when the user added a file)."""
        cached = self.cache.cached_events()
        imported, notes = self.cache.imported_events()
        merged = {e.id: e for e in imported}
        merged.update({e.id: e for e in cached})  # a fetched event wins over the same imported one
        ordered = sorted(merged.values(), key=lambda e: (e.time, e.currency, e.title))
        with self._lock:
            self._events = ordered
            self._times = [e.time for e in ordered]
            self._import_notes = notes
            self._loaded = True
            self.version += 1
        if is_dev_mode():
            logger.debug("calendar loaded: %d cached + %d imported -> %d event(s)", len(cached), len(imported),
                         len(ordered))

    def _ensure(self) -> None:
        if not self._loaded:
            self.reload()

    def events(self, start: dt.datetime, end: dt.datetime, *, importance: Iterable[str] | None = None,
               currencies: Iterable[str] | None = None) -> list[CalendarEvent]:
        """Events with ``start <= time < end`` (UTC), filtered; sorted by time."""
        self._ensure()
        imp, cur = _set(importance), _set(currencies, upper=True)
        with self._lock:
            lo = bisect.bisect_left(self._times, as_utc(start))
            hi = bisect.bisect_left(self._times, as_utc(end))
            return [e for e in self._events[lo:hi] if matches(e, imp, cur)]

    def upcoming(self, now: dt.datetime, horizon: dt.timedelta, *, importance: Iterable[str] | None = None,
                 currencies: Iterable[str] | None = None) -> list[CalendarEvent]:
        """Events in ``[now, now + horizon)``."""
        now = as_utc(now)
        return self.events(now, now + horizon, importance=importance, currencies=currencies)

    def next_event(self, now: dt.datetime, *, importance: Iterable[str] | None = None,
                   currencies: Iterable[str] | None = None,
                   within: dt.timedelta = dt.timedelta(days=8)) -> CalendarEvent | None:
        found = self.upcoming(now, within, importance=importance, currencies=currencies)
        return found[0] if found else None

    def covered(self, start: dt.datetime, end: dt.datetime) -> bool:
        """True when a fetch span touches ``[start, end)`` or any event (of any importance, e.g. from an import
        file) lies in it: the calendar knew that time. False = a pause there could not act."""
        start, end = as_utc(start), as_utc(end)
        if any(s < end and e >= start for s, e, _ in self.cache.spans()):
            return True
        self._ensure()
        with self._lock:
            return bisect.bisect_left(self._times, end) > bisect.bisect_left(self._times, start)

    # ------------------------------------------------------------------------------ refresh
    def _fetch(self) -> FeedResult:
        if self._fetcher is not None:
            return self._fetcher()
        with httpx.Client(transport=self._transport, follow_redirects=True) as client:
            return fetch_week(client, xml_tz=self.xml_tz)

    def refresh(self, *, force: bool = False) -> dict[str, Any]:
        """Ask the feed now (``force``) or when due; merge, reload. Never raises; returns :meth:`status`."""
        now = self.clock()
        if not force and self._next_try is not None and now < self._next_try:
            return self.status()
        if not self._refresh_lock.acquire(blocking=False):
            return self.status()  # another refresh is running
        try:
            state = self.cache.state()
            state["last_try_utc"] = iso_utc(now)
            try:
                result = self._fetch()
            except FeedError as exc:
                self._fails += 1
                wait = BACKOFF_MIN[min(self._fails, len(BACKOFF_MIN)) - 1] * 60.0
                if exc.retry_after_s is not None:
                    wait = max(wait, float(exc.retry_after_s))
                self._next_try = now + dt.timedelta(seconds=wait)
                state.update(last_error_fa=exc.message_fa)
                self.cache.write_state(state)
                if self._fails == 1:  # once per outage, not at every retry (the page shows the error)
                    logger.warning("calendar: feed not read (%s); using the cache", type(exc).__name__)
                if is_dev_mode():
                    logger.debug("calendar: refresh failed (%s), next try %s", exc.message_fa, self._next_try)
                return self.status()
            span = result.span
            if span is not None:
                self.cache.merge(result.events, span, result.source, now)
            state = self.cache.state()
            state.update(last_try_utc=iso_utc(now), last_ok_utc=iso_utc(now), last_error_fa=None,
                         source=result.source, notes_fa=result.notes_fa, skipped=result.skipped,
                         fetched_events=len(result.events))
            self.cache.write_state(state)
            self._fails = 0
            self._next_try = now + dt.timedelta(minutes=self.settings().refresh_minutes)
            self.reload()
            return self.status()
        finally:
            self._refresh_lock.release()

    def due(self) -> bool:
        if self._next_try is None:
            # first refresh after a start: only when the cache is older than the interval
            last = parse_utc(self.cache.state().get("last_ok_utc"))
            if last is not None and self.clock() - last < dt.timedelta(minutes=self.settings().refresh_minutes):
                self._next_try = last + dt.timedelta(minutes=self.settings().refresh_minutes)
                return False
            return True
        return self.clock() >= self._next_try

    def status(self) -> dict[str, Any]:
        self._ensure()
        state = self.cache.state()
        last_ok = parse_utc(state.get("last_ok_utc"))
        with self._lock:
            count = len(self._events)
            notes = list(self._import_notes)
        return {"source": state.get("source"), "last_ok_utc": state.get("last_ok_utc"),
                "last_try_utc": state.get("last_try_utc"), "last_error_fa": state.get("last_error_fa"),
                "next_try_utc": iso_utc(self._next_try) if self._next_try else None,
                "offline": bool(state.get("last_error_fa")) or last_ok is None,
                "events_cached": count, "notes_fa": [*(state.get("notes_fa") or []), *notes, MT5_NOTE_FA],
                "mt5_calendar": False}

    # ------------------------------------------------------------------------------ background thread
    def on_tick(self, listener: Callable[[dt.datetime], None]) -> None:
        """``listener(now)`` every :data:`TICK_S` seconds in the background thread (the warnings)."""
        self._tick_listeners.append(listener)

    def tick(self) -> None:
        """One step of the background thread: refresh when due, then the listeners. Never raises."""
        try:
            if self.due():
                self.refresh(force=True)
        except Exception:  # noqa: BLE001 - the thread must survive anything
            if is_dev_mode():
                logger.debug("calendar: refresh step failed", exc_info=True)
        now = self.clock()
        for listener in list(self._tick_listeners):
            try:
                listener(now)
            except Exception:  # noqa: BLE001
                if is_dev_mode():
                    logger.debug("calendar: tick listener failed", exc_info=True)

    def start(self, interval_s: float = TICK_S) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()

        def loop() -> None:
            while not self._stop.is_set():
                started = _time.monotonic()
                self.tick()
                self._stop.wait(max(1.0, interval_s - (_time.monotonic() - started)))

        self._thread = threading.Thread(target=loop, name="calendar", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
        self._thread = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()


__all__ = ["EconomicCalendar", "MT5_NOTE_FA"]
