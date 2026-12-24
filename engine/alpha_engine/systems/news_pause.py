"""News pause (P9): no NEW signal from X minutes before to Y minutes after a high-impact economic event.

A session/system filter of the execution core (:class:`~alpha_engine.systems.execution.SystemSession`, keyword
``entry_filter``): an order a system places AT A DECISION BAR CLOSE whose close time lies in a pause window is refused
with a ``Cancelled`` event, reason :data:`CANCEL_NEWS_PAUSE` (the same path as the daily account guard, so the
system learns that its order was not taken). Not affected: orders that already work or positions that are open
(they run to their own exits), and orders a system places in reaction to a fill of an existing signal (extra
ladder legs, pyramiding): they are not new signals.

The filter is the same object in live sessions, in the backtest menu (one day replayed through the live runner)
and in ``run_system`` backtests, so the effect is measured with the very code that runs live. Default: OFF
(``entry_filter=None`` -- the trades are exactly as before).

A window is ``[event - before, event + after)``. Worked example: NFP at 13:30 UTC, before 15, after 15 ->
window 13:15 <= t < 13:45. With M15 decisions, the closes 13:15 and 13:30 may not open a signal; 13:45 may. Two
events 30 minutes apart (13:30 and 14:00) give two windows 13:15..13:45 and 13:45..14:15 -- no gap between them.
"""

from __future__ import annotations

import bisect
import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import pandas as pd

CANCEL_NEWS_PAUSE = "news_pause"
# P13 (AI news analysis, :mod:`alpha_engine.ai_news`): the optional ``review`` hook of an entry filter may refuse an
# order with one of these reasons, or make its volume SMALLER (never larger: the core ignores a larger volume)
CANCEL_AI_PAUSE = "ai_pause"  # no new signal while the analysis says "pause"
CANCEL_AI_DIRECTION = "ai_direction"  # the analysis refuses this direction (buy or sell) for new signals
CANCEL_AI_MIN_VOLUME = "ai_min_volume"  # the reduced volume would be below the minimum lot: refused, never rounded up
AI_CANCEL_REASONS = (CANCEL_AI_PAUSE, CANCEL_AI_DIRECTION, CANCEL_AI_MIN_VOLUME)


@dataclass(frozen=True)
class Verdict:
    """Answer of an entry filter's optional ``review(action, at, *, decision, lot_step, min_lot)`` hook.

    ``refuse``: a cancel reason (the order is refused with a ``Cancelled`` event); ``volume``: a smaller volume for
    the order (None = unchanged). The execution core enforces "only more cautious": a volume that is not strictly
    smaller than the order's, or not > 0, is ignored."""

    refuse: str | None = None
    volume: float | None = None


@dataclass(frozen=True)
class PauseWindow:
    start: pd.Timestamp  # inclusive, UTC
    end: pd.Timestamp  # exclusive, UTC
    event_time: pd.Timestamp
    currency: str
    title: str

    def label_fa(self) -> str:
        return f"{self.currency} {self.title} ({self.event_time:%H:%M} UTC)"


class EntryFilter(Protocol):
    """What the execution core asks before a new signal: the window that blocks ``at`` (None = allowed)."""

    def blocked(self, at: pd.Timestamp) -> PauseWindow | None: ...

    def describe(self) -> dict[str, Any]: ...

    # optional (P13): ``review(action, at, *, decision, lot_step, min_lot) -> Verdict | None`` for EVERY order the
    # system places (``decision`` = placed at a decision bar close, i.e. a new signal); see :class:`Verdict`


def _utc(value: Any) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def windows_for(events: Iterable[Any], before_min: int, after_min: int) -> list[PauseWindow]:
    """Pause windows of ``events`` (objects with ``time``, ``currency``, ``title``; already filtered), sorted."""
    before, after = pd.Timedelta(minutes=int(before_min)), pd.Timedelta(minutes=int(after_min))
    out = []
    for e in events:
        t = _utc(e.time)
        if before + after <= pd.Timedelta(0):
            continue  # 0 / 0: an empty window blocks nothing
        out.append(PauseWindow(start=t - before, end=t + after, event_time=t, currency=str(e.currency),
                               title=str(e.title)))
    return sorted(out, key=lambda w: (w.start, w.end))


class NewsPause:
    """A fixed list of windows (backtests: built from a historical event file or the calendar cache)."""

    def __init__(self, windows: Sequence[PauseWindow], *, before_min: int, after_min: int,
                 currencies: Sequence[str], source: str = "", covered: bool = True) -> None:
        self.windows = sorted(windows, key=lambda w: (w.start, w.end))
        self._starts = [w.start.value for w in self.windows]
        self.before_min, self.after_min = int(before_min), int(after_min)
        self.currencies = tuple(currencies)
        self.source = source
        self.covered = bool(covered)  # False: no calendar data for (part of) the period -> the pause could not act
        self._span_ns = max((w.end.value - w.start.value for w in self.windows), default=0)

    @classmethod
    def from_events(cls, events: Iterable[Any], *, before_min: int, after_min: int, currencies: Sequence[str],
                    source: str = "", covered: bool = True) -> NewsPause:
        return cls(windows_for(events, before_min, after_min), before_min=before_min, after_min=after_min,
                   currencies=currencies, source=source, covered=covered)

    def blocked(self, at: pd.Timestamp) -> PauseWindow | None:
        t = _utc(at).value
        k = bisect.bisect_right(self._starts, t)
        # windows may overlap: look back over every window that started at or before t
        for w in reversed(self.windows[:k]):
            if w.start.value <= t < w.end.value:
                return w
            if t - w.start.value > self._span_ns:  # started longer ago than the longest window lasts
                break
        return None

    def describe(self) -> dict[str, Any]:
        """Provenance stored with every run that used the pause."""
        digest = hashlib.sha256(json.dumps([[w.start.isoformat(), w.end.isoformat(), w.currency, w.title]
                                            for w in self.windows]).encode("utf-8")).hexdigest()[:16]
        return {"enabled": True, "before_min": self.before_min, "after_min": self.after_min,
                "currencies": list(self.currencies), "importance": "high", "windows": len(self.windows),
                "windows_sha256": digest, "source": self.source, "covered": self.covered}


__all__ = ["AI_CANCEL_REASONS", "CANCEL_AI_DIRECTION", "CANCEL_AI_MIN_VOLUME", "CANCEL_AI_PAUSE", "CANCEL_NEWS_PAUSE",
           "EntryFilter", "NewsPause", "PauseWindow", "Verdict", "windows_for"]
