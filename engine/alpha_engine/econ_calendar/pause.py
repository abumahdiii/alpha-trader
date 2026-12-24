"""The news pause built from the calendar (P9): the entry filters of :mod:`alpha_engine.systems.news_pause`.

* :func:`session_pause` -- a LIVE session: :class:`CalendarPause` asks the calendar at every decision, so an
  event added by a refresh during the session counts at once. Settings (on/off, minutes, currencies) are taken
  at the session start and stored in the session file (``news_pause``).
* :func:`day_pause` -- a BACKTEST day: a fixed :class:`~alpha_engine.systems.news_pause.NewsPause` from the cached /
  imported events of that day; ``covered`` says whether the calendar knew that day at all.
* :func:`file_pause` -- a ``run_system`` backtest with a historical event file.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pandas as pd

from ..systems.news_pause import NewsPause, PauseWindow, windows_for
from .cache import parse_import
from .events import CalendarEvent, as_utc
from .settings import CalendarSettings

HIGH = frozenset({"high"})


def _timed(events: Sequence[CalendarEvent]) -> list[CalendarEvent]:
    return [e for e in events if not e.all_day]  # an all-day item has no release time to pause around


class CalendarPause:
    """Live entry filter: the windows around the calendar's high-impact events of ``currencies``."""

    def __init__(self, calendar: Any, *, before_min: int, after_min: int, currencies: Sequence[str]) -> None:
        self.calendar = calendar
        self.before = dt.timedelta(minutes=int(before_min))
        self.after = dt.timedelta(minutes=int(after_min))
        self.currencies = tuple(currencies)

    def blocked(self, at: pd.Timestamp) -> PauseWindow | None:
        t = as_utc(pd.Timestamp(at).to_pydatetime())
        # an event at e blocks [e - before, e + after): look for events in (t - after, t + before]
        events = self.calendar.events(t - self.after + dt.timedelta(microseconds=1), t + self.before
                                      + dt.timedelta(microseconds=1), importance=HIGH, currencies=self.currencies)
        for w in windows_for(_timed(events), int(self.before.total_seconds() // 60),
                             int(self.after.total_seconds() // 60)):
            if w.start.value <= pd.Timestamp(t).value < w.end.value:
                return w
        return None

    def describe(self) -> dict[str, Any]:
        return {"enabled": True, "before_min": int(self.before.total_seconds() // 60),
                "after_min": int(self.after.total_seconds() // 60), "currencies": list(self.currencies),
                "importance": "high", "source": "calendar", "covered": True}


def session_pause(calendar: Any, settings: CalendarSettings | None = None) -> CalendarPause | None:
    s = settings or calendar.settings()
    if not s.pause_enabled:
        return None
    return CalendarPause(calendar, before_min=s.pause_before_min, after_min=s.pause_after_min,
                         currencies=s.currencies)


def day_pause(calendar: Any, day: dt.date, settings: CalendarSettings | None = None) -> NewsPause | None:
    """Fixed windows of one UTC day (with the events just outside it whose window reaches in)."""
    s = settings or calendar.settings()
    if not s.pause_enabled:
        return None
    start = dt.datetime.combine(day, dt.time(0, 0), dt.timezone.utc)
    end = start + dt.timedelta(days=1)
    events = calendar.events(start - dt.timedelta(minutes=s.pause_after_min),
                             end + dt.timedelta(minutes=s.pause_before_min), importance=HIGH,
                             currencies=s.currencies)
    return NewsPause.from_events(_timed(events), before_min=s.pause_before_min, after_min=s.pause_after_min,
                                 currencies=s.currencies, source="calendar_cache",
                                 covered=calendar.covered(start, end))


def file_pause(paths: Sequence[Path], *, before_min: int, after_min: int, currencies: Sequence[str]) -> NewsPause:
    """From historical event files (import format of :mod:`.cache`). Raises ``ValueError`` (Persian)."""
    events: list[CalendarEvent] = []
    digest = hashlib.sha256()
    for path in paths:
        data = Path(path).read_bytes()
        digest.update(data)
        found, _ = parse_import(data, Path(path).name)
        events.extend(found)
    wanted = {c.upper() for c in currencies}
    chosen = [e for e in events if e.importance == "high" and (e.currency in wanted or e.currency == "ALL")]
    return NewsPause.from_events(_timed(chosen), before_min=before_min, after_min=after_min, currencies=currencies,
                                 source=f"file:{digest.hexdigest()[:16]}", covered=bool(events))


__all__ = ["CalendarPause", "day_pause", "file_pause", "session_pause"]
