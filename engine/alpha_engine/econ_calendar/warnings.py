"""Warnings before high-impact events (P9): page, Windows toast and Telegram, ``warn_minutes`` ahead.

:class:`CalendarWatcher` is a tick listener of :class:`~alpha_engine.econ_calendar.service.EconomicCalendar`
(every 30 s in its background thread). An event is due when ``event - warn_minutes <= now < event``; due events
of the settings' currencies with HIGH importance (and a clock time: ``all_day`` items have none) that were not
warned yet are sent as ONE warning per release time (NFP and the unemployment rate at 13:30 = one message). A
warning is sent once: the ids are kept in ``data/calendar/warned.json`` (two days), so a restart does not repeat
it. An app started 5 minutes before the release still warns at once ("5 minutes").

Worked example: warn 15, NFP 13:30 UTC, page zone Tehran. Ticks at 13:14:40 (not due: 15 min 20 s left), 13:15:10
(due: "خبر مهم تا 15 دقیقه دیگر: USD", line "17:00 — USD Non-Farm Employment Change (پیش‌بینی 180K، قبلی 150K)");
13:15:40 (already warned, nothing).
"""

from __future__ import annotations

import datetime as dt
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..logging_setup import get_logger, is_dev_mode
from .cache import calendar_dir, read_json, write_json
from .events import CalendarEvent, iso_utc, parse_utc
from .texts import T

logger = get_logger(__name__)

KEEP_WARNED = dt.timedelta(days=2)


@dataclass(frozen=True)
class CalendarWarning:
    time: dt.datetime  # release time (UTC)
    minutes_left: int
    events: tuple[CalendarEvent, ...]

    @property
    def currencies(self) -> list[str]:
        return sorted({e.currency for e in self.events})

    def texts(self, local: Callable[[dt.datetime], str]) -> tuple[str, str, tuple[str, str]]:
        """``(title, body, (toast title, toast body))``; ``local(t)`` = ``HH:MM`` in the page's zone."""
        cur = ", ".join(self.currencies)
        title = (T["warn_title"].format(minutes=self.minutes_left, currencies=cur) if self.minutes_left > 0
                 else T["warn_title_now"].format(currencies=cur))
        lines = []
        for e in self.events:
            extra = [T[k].format(value=getattr(e, k)) for k in ("forecast", "previous") if getattr(e, k)]
            line = T["warn_line"].format(time=local(e.time), currency=e.currency, title=e.title)
            lines.append(line + (f" ({'، '.join(extra)})" if extra else ""))
        toast = (T["toast_title"].format(currencies=cur, minutes=self.minutes_left),
                 f"{local(self.time)} {self.events[0].title}" + (f" +{len(self.events) - 1}" if len(self.events) > 1
                                                                  else ""))
        return title, "\n".join(lines), toast

    def to_dict(self) -> dict[str, Any]:
        return {"time_utc": iso_utc(self.time), "minutes_left": self.minutes_left,
                "events": [e.to_dict() for e in self.events]}


class CalendarWatcher:
    """See module docstring. ``emit(warning)`` delivers it (the signals app: event log + toast -> Telegram)."""

    def __init__(self, calendar: Any, emit: Callable[[CalendarWarning], None], *,
                 path: Path | None = None) -> None:
        self.calendar = calendar
        self.emit = emit
        self.path = path or calendar_dir(calendar.data_dir) / "warned.json"
        self._lock = threading.Lock()
        self._warned: dict[str, str] | None = None

    def _load(self) -> dict[str, str]:
        if self._warned is None:
            raw = read_json(self.path)
            self._warned = {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
        return self._warned

    def due(self, now: dt.datetime) -> list[CalendarWarning]:
        """The warnings to send at ``now`` (and marks them sent). Pure apart from ``warned.json``."""
        settings = self.calendar.settings()
        if not settings.warn_enabled:
            return []
        lead = dt.timedelta(minutes=settings.warn_minutes)
        found = [e for e in self.calendar.events(now, now + lead, importance={"high"},
                                                 currencies=settings.currencies)
                 if not e.all_day]
        out: list[CalendarWarning] = []
        with self._lock:
            warned = self._load()
            fresh = [e for e in found if e.id not in warned]
            by_time: dict[dt.datetime, list[CalendarEvent]] = {}
            for e in fresh:
                by_time.setdefault(e.time, []).append(e)
            for t, events in sorted(by_time.items()):
                left = max(0, math.ceil((t - now).total_seconds() / 60.0))
                out.append(CalendarWarning(time=t, minutes_left=left, events=tuple(events)))
                for e in events:
                    warned[e.id] = iso_utc(e.time)
            if out:
                cutoff = now - KEEP_WARNED
                for key in [k for k, v in warned.items() if (parse_utc(v) or now) < cutoff]:
                    warned.pop(key, None)
                write_json(self.path, warned)
        if is_dev_mode():
            logger.debug("calendar warnings at %s: %d due event(s), %d new warning(s) (lead %s, %s)", now,
                         len(found), len(out), lead, settings.currencies)
        return out

    def __call__(self, now: dt.datetime) -> None:
        for warning in self.due(now):
            try:
                self.emit(warning)
            except Exception:  # noqa: BLE001 - a failing channel must not stop the others / the thread
                logger.warning("calendar: a warning could not be delivered")
                if is_dev_mode():
                    logger.debug("calendar warning delivery failed", exc_info=True)


__all__ = ["CalendarWarning", "CalendarWatcher"]
