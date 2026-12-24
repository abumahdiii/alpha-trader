"""How the AI decisions act on a live session (P13): through the execution core's entry filter.

:class:`Board` holds the clamped decisions (:class:`~.decision.Decision`). A decision acts on a decision bar whose close
``at`` satisfies ``start_utc <= at < end_utc``; ``start_utc`` is the time the analysis was FINISHED, so a decision bar
never uses an analysis made after its close (no look-ahead: in live, a replay or a backtest built from the stored
analyses alike).

:class:`AiEntryFilter` wraps the P9 news pause (``inner``, may be None) and adds the core's optional ``review`` hook:

* new signal (``decision=True``) while an applied decision says ``pause`` -> refused, reason ``ai_pause``;
* new signal of a refused side -> refused, ``ai_direction``;
* any new order (a new signal or a follow-up leg) while the risk scale is < 1 -> volume
  ``floor(volume x scale / lot_step) x lot_step``; below ``min_lot`` -> refused (``ai_min_volume``), never rounded up.
  Example: 0.07 lot x 0.5 = 0.035 -> 0.03 lot; 0.01 lot x 0.5 = 0.005 < 0.01 -> refused.

Open positions and orders already working are never touched (the hook only sees NEW orders). Only decisions made in
``apply`` mode act; every decision (also ``shadow``) is evaluated as "would", and for every order the filter writes
one review row (did / would) when the session is a live one (:meth:`AiEntryFilter.bind_session`).
"""

from __future__ import annotations

import datetime as dt
import math
import threading
from collections.abc import Callable, Iterable
from typing import Any

import pandas as pd

from ..logging_setup import get_logger, is_dev_mode
from ..systems.news_pause import CANCEL_AI_DIRECTION, CANCEL_AI_MIN_VOLUME, CANCEL_AI_PAUSE, PauseWindow, Verdict
from .decision import Decision, Effect, combine
from .journal import AiJournal

logger = get_logger(__name__)
EPS = 1e-9


def _utc(at: Any) -> dt.datetime:
    t = pd.Timestamp(at)
    t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
    return t.to_pydatetime()


class Board:
    """Thread-safe list of decisions (the service adds; session filters read)."""

    def __init__(self, decisions: Iterable[Decision] = ()) -> None:
        self._items: list[Decision] = list(decisions)
        self._lock = threading.Lock()

    def add(self, decision: Decision) -> None:
        with self._lock:
            self._items = [d for d in self._items if d.analysis_id != decision.analysis_id] + [decision]

    def decisions(self) -> list[Decision]:
        with self._lock:
            return list(self._items)

    def effect(self, at: dt.datetime, *, applied: bool) -> Effect:
        """``applied``: only decisions made in ``apply`` mode (what acts); else all of them (what WOULD act)."""
        items = self.decisions()
        return combine([d for d in items if d.mode == "apply"] if applied else items, at)

    def prune(self, before: dt.datetime) -> None:
        with self._lock:
            self._items = [d for d in self._items if d.end_utc > before]

    @classmethod
    def from_records(cls, rows: Iterable[dict[str, Any]]) -> Board:
        """From stored analysis rows (``status`` ok + ``decision``); each re-clamped by :meth:`Decision.from_dict`."""
        out: list[Decision] = []
        for row in rows:
            if row.get("status") == "ok" and isinstance(row.get("decision"), dict):
                try:
                    out.append(Decision.from_dict(row["decision"]))
                except (KeyError, ValueError, TypeError):
                    continue
        return cls(out)


def _scaled(volume: float, scale: float, step: float, min_lot: float) -> float | None:
    """Reduced volume, or None when it would be below ``min_lot`` (refuse, never round up)."""
    step = step if step > 0 else 0.01
    units = math.floor(float(volume) * float(scale) / step + 1e-9)
    new = round(units * step, 8)
    return None if new < float(min_lot) - EPS else new


def verdict(effect: Effect, action: Any, *, decision: bool, lot_step: float, min_lot: float) -> tuple[Verdict, str]:
    """``(verdict, action name)`` of one effect on one order."""
    if decision and effect.pause:
        return Verdict(refuse=CANCEL_AI_PAUSE), CANCEL_AI_PAUSE
    if decision and action.side in effect.refuse:
        return Verdict(refuse=CANCEL_AI_DIRECTION), CANCEL_AI_DIRECTION
    if effect.risk_scale < 1.0 - EPS:
        new = _scaled(action.volume, effect.risk_scale, lot_step, min_lot)
        if new is None:
            return Verdict(refuse=CANCEL_AI_MIN_VOLUME), CANCEL_AI_MIN_VOLUME
        if new < float(action.volume) - EPS:
            return Verdict(volume=new), "reduce"
    return Verdict(), "none"


class AiEntryFilter:
    """The live session's entry filter when the AI layer is on (see module docstring)."""

    def __init__(self, inner: Any, board: Board, journal: AiJournal, *,
                 describe_ai: Callable[[], dict[str, Any]] | None = None) -> None:
        self.inner = inner
        self.board = board
        self.journal = journal
        self.session_id: str | None = None
        self.record = False
        self._describe_ai = describe_ai or (lambda: {})
        self.refused = 0
        self.reduced = 0

    def bind_session(self, session_id: str, *, live: bool) -> None:
        """The session the filter belongs to; review rows are written only for live sessions (not replays)."""
        self.session_id = session_id
        self.record = bool(live)

    # P9 pause: unchanged
    def blocked(self, at: pd.Timestamp) -> PauseWindow | None:
        return self.inner.blocked(at) if self.inner is not None else None

    def review(self, action: Any, at: pd.Timestamp, *, decision: bool, lot_step: float, min_lot: float) -> Verdict:
        t = _utc(at)
        did_eff = self.board.effect(t, applied=True)
        would_eff = self.board.effect(t, applied=False)
        did, did_name = verdict(did_eff, action, decision=decision, lot_step=lot_step, min_lot=min_lot)
        would, would_name = verdict(would_eff, action, decision=decision, lot_step=lot_step, min_lot=min_lot)
        if did.refuse:
            self.refused += 1
        elif did.volume is not None:
            self.reduced += 1
        if is_dev_mode():
            logger.debug("ai filter %s %s %s %.2f lot at %s: did=%s would=%s (analyses %s / %s)", action.order_id,
                         "signal" if decision else "follow-up", action.side, action.volume, t, did_name, would_name,
                         did_eff.analyses, would_eff.analyses)
        if self.record and self.session_id:
            try:
                self.journal.add_review({
                    "time_utc": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "session_id": self.session_id,
                    "order_id": action.order_id, "side": action.side, "volume": float(action.volume),
                    "decision": bool(decision),
                    "did": {"action": did_name, "volume": did.volume, "analyses": list(did_eff.analyses)},
                    "would": {"action": would_name, "volume": would.volume, "analyses": list(would_eff.analyses)}})
            except OSError:
                logger.warning("ai news: review row not written")
        return did

    def describe(self) -> dict[str, Any]:
        base = dict(self.inner.describe()) if self.inner is not None else {"enabled": False}
        return {**base, "ai": {"enabled": True, **self._describe_ai()}}


__all__ = ["AiEntryFilter", "Board", "verdict"]
