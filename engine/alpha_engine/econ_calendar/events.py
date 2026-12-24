"""One normalized economic-calendar event (P9), whatever the source.

Every source (Forex Factory's weekly feed, a user import file) is turned into :class:`CalendarEvent`:

* ``time`` -- an aware UTC ``datetime`` (sources with a zone or offset are converted at the parser);
* ``currency`` -- upper-case code as the source gives it (``USD``; ``ALL`` for a worldwide item);
* ``importance`` -- ``low`` / ``medium`` / ``high`` (:func:`normalize_importance`); a bank holiday is ``low`` with
  ``holiday=True``;
* ``title``, ``forecast``, ``previous``, ``actual`` -- plain text as published (``""`` = not given);
* ``all_day`` -- the source gave no clock time (FF XML ``All Day`` / ``Tentative``): ``time`` is 00:00 of that day.

``id`` is a short hash of source, currency, title and time, so one event keeps its id across refreshes and a
rescheduled one (new time) is a new event.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

IMPORTANCE_LEVELS = ("low", "medium", "high")
_IMPORTANCE_RANK = {name: i for i, name in enumerate(IMPORTANCE_LEVELS)}
_IMPORTANCE_ALIASES = {
    "high": "high", "3": "high", "red": "high",
    "medium": "medium", "moderate": "medium", "med": "medium", "2": "medium", "orange": "medium",
    "low": "low", "1": "low", "yellow": "low", "none": "low", "0": "low", "non-economic": "low", "gray": "low",
    "holiday": "low",
}
MAX_TEXT = 200


def normalize_importance(value: Any) -> str | None:
    """``"High"`` / ``"Medium"`` / ``"Low"`` (FF), ``3`` / ``2`` / ``1`` (MT5 numbering), ``"moderate"`` ... ->
    ``high`` / ``medium`` / ``low``; None when unknown."""
    return _IMPORTANCE_ALIASES.get(str(value if value is not None else "").strip().lower())


def importance_rank(value: str) -> int:
    return _IMPORTANCE_RANK.get(value, -1)


def as_utc(value: dt.datetime) -> dt.datetime:
    """Aware UTC; a naive value is taken AS UTC (every stored time in the engine is UTC)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def iso_utc(value: dt.datetime) -> str:
    return as_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(text: Any) -> dt.datetime | None:
    """``2026-12-04T13:30:00Z`` / ``...+00:00`` / with any offset -> aware UTC; None when unreadable."""
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        value = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return as_utc(value)


def _text(value: Any) -> str:
    return " ".join(str(value if value is not None else "").split())[:MAX_TEXT]


def event_id(source: str, currency: str, title: str, time: dt.datetime) -> str:
    raw = f"{source}|{currency}|{title}|{iso_utc(time)}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:16]  # noqa: S324 - an identifier, not a security hash


@dataclass(frozen=True)
class CalendarEvent:
    time: dt.datetime
    currency: str
    importance: str
    title: str
    forecast: str = ""
    previous: str = ""
    actual: str = ""
    source: str = "ff"
    all_day: bool = False
    holiday: bool = False
    id: str = field(default="")

    def __post_init__(self) -> None:
        object.__setattr__(self, "time", as_utc(self.time))
        object.__setattr__(self, "currency", _text(self.currency).upper()[:8])
        object.__setattr__(self, "title", _text(self.title))
        for name in ("forecast", "previous", "actual"):
            object.__setattr__(self, name, _text(getattr(self, name))[:40])
        level = normalize_importance(self.importance)
        if level is None:
            raise ValueError(f"unknown importance {self.importance!r}")
        object.__setattr__(self, "importance", level)
        if not self.title or not self.currency:
            raise ValueError("an event needs a title and a currency")
        if not self.id:
            object.__setattr__(self, "id", event_id(self.source, self.currency, self.title, self.time))

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "time_utc": iso_utc(self.time), "currency": self.currency,
                "importance": self.importance, "title": self.title, "forecast": self.forecast,
                "previous": self.previous, "actual": self.actual, "source": self.source, "all_day": self.all_day,
                "holiday": self.holiday}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CalendarEvent:
        """The stored form (:meth:`to_dict`), also the JSON import format. Raises ``ValueError``."""
        time = parse_utc(data.get("time_utc"))
        if time is None:
            raise ValueError(f"bad time_utc {data.get('time_utc')!r}")
        return cls(time=time, currency=str(data.get("currency") or ""), importance=str(data.get("importance") or ""),
                   title=str(data.get("title") or ""), forecast=str(data.get("forecast") or ""),
                   previous=str(data.get("previous") or ""), actual=str(data.get("actual") or ""),
                   source=str(data.get("source") or "import")[:16], all_day=bool(data.get("all_day")),
                   holiday=bool(data.get("holiday")), id=str(data.get("id") or ""))


def matches(event: CalendarEvent, importance: frozenset[str] | None, currencies: frozenset[str] | None) -> bool:
    """``importance`` / ``currencies`` None = any. An ``ALL`` event (worldwide) matches every currency filter."""
    if importance is not None and event.importance not in importance:
        return False
    if currencies is not None and event.currency not in currencies and event.currency != "ALL":
        return False
    return True


__all__ = ["CalendarEvent", "IMPORTANCE_LEVELS", "as_utc", "event_id", "importance_rank", "iso_utc", "matches",
           "normalize_importance", "parse_utc"]
