"""Plans by number of signals (P7, user 2026-12-23) and which signal each user may see.

Plans: ``free`` / ``pro`` / ``ultra`` with a daily signal cap the admin edits (defaults 1 / 3 / unlimited). The admin
gives a plan for a duration (``1m`` / ``3m`` / ``1y`` / ``permanent``; no payment). After the expiry the user is on
``free`` again (:func:`effective_plan`, judged at the signal's placement time).

**What is one signal.** A suggestion row is one ORDER; one signal can have several orders (ladder legs ``S1L2``,
the add-on ``S1P``, the two limits of a no-confirmation entry, which share the placement time). :func:`group_signals`
joins a row to the latest earlier signal of the same session, block and side when its strategy tag is a leg / add-on
tag, or when it was placed at the same moment. Warm-up rows (bars replayed before the live start, never announced)
are not signals for the users. The key ``<first session>:<first order id>`` stays the same when a later session
continues the day (``continued_from``).

**Who sees what** (:func:`decide`): per user and UTC journal day, the signals are walked in placement order; a
signal placed before the user was created is never shown; otherwise it is shown while the count of shown signals of
that day is below the cap of the user's effective plan, else hidden (reason ``cap``). The decision is STORED
(``signal_access``) the first time it is made -- at the signal's alert (Telegram fan-out) or at the user's first
look -- and never changes: a later plan change affects later signals only, and the follow-ups (SL action, fill,
result) of a shown signal keep coming to the end.

Worked example (pro, cap 3; user created 08:30 UTC; the day's signals 08:00, 09:00, 09:00 leg 2, 10:00, 11:00,
12:00): 08:00 is before joining (no decision); 09:00 (+ its leg 2: one signal), 10:00 and 11:00 are shown (3 of
3); 12:00 is hidden (``cap``). If the admin now raises pro to 5, 12:00 stays hidden and a 13:00 signal is shown.
"""

from __future__ import annotations

import calendar
import datetime as dt
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..logging_setup import get_logger, is_dev_mode
from .db import PLANS, User, UserError, UserStore, iso, parse_iso

logger = get_logger(__name__)

DURATIONS = ("1m", "3m", "1y", "permanent")
DURATION_MONTHS = {"1m": 1, "3m": 3, "1y": 12}
PLAN_NAMES_FA = {"free": "رایگان", "pro": "پرو", "ultra": "اولترا"}
_LEG_TAG = re.compile(r"(L\d+|P)$")


def add_months(ts: dt.datetime, months: int) -> dt.datetime:
    """Same day and time ``months`` later, clamped to the month's last day (Nov 30 + 3 months = Feb 28)."""
    total = ts.month - 1 + months
    year, month = ts.year + total // 12, total % 12 + 1
    day = min(ts.day, calendar.monthrange(year, month)[1])
    return ts.replace(year=year, month=month, day=day)


def plan_expiry(duration: str, start: dt.datetime) -> str | None:
    """UTC expiry of a plan given at ``start`` for ``duration`` (None = permanent).

    ``plan_expiry("1m", 2026-12-23T10:00Z)`` -> ``"2027-01-23T10:00:00Z"``; ``"1y"`` -> ``"2027-12-23T10:00:00Z"``."""
    if duration not in DURATIONS:
        raise UserError(f"مدت پلن باید یکی از {', '.join(DURATIONS)} باشد.")
    if duration == "permanent":
        return None
    return iso(add_months(start, DURATION_MONTHS[duration]))


def effective_plan(user: User, at: dt.datetime) -> str:
    """The plan in force at ``at``: the given one until its expiry, then ``free``."""
    expires = parse_iso(user.plan_expires_utc)
    if user.plan not in PLANS or (expires is not None and at >= expires):
        return "free"
    return user.plan


def cap_text(cap: int | None) -> str:
    return "نامحدود" if cap is None else str(cap)


@dataclass
class Signal:
    key: str
    day: str
    placed_utc: str
    session_id: str
    block: str
    side: str
    orders: list[tuple[str, str]] = field(default_factory=list)  # (session_id, order_id) of each row
    rows: list[dict[str, Any]] = field(default_factory=list)


def _seq(order_id: str) -> int:
    tail = order_id.rsplit("-", 1)[-1]
    return int(tail) if tail.isdigit() else 0


def _order_key(row: Mapping[str, Any]) -> tuple[str, bool, str, int]:
    """Placement time, then the first leg before its extra legs, then the journal / order sequence."""
    return (str(row.get("placed_utc") or ""), bool(_LEG_TAG.search(str(row.get("strategy") or ""))),
            str(row.get("logged_utc") or ""), _seq(str(row.get("order_id") or "")))


def group_signals(day: str, rows: Iterable[Mapping[str, Any]]) -> list[Signal]:
    """The day's signals (oldest first) from the suggestion rows of :func:`~alpha_engine.signals_ui.store.
    day_suggestions` (any order). Warm-up rows are left out."""
    ordered = sorted((dict(r) for r in rows if (r.get("phase") or "") != "warmup"), key=_order_key)
    out: list[Signal] = []
    for row in ordered:
        sid = str(row.get("session_id") or "")
        origin = str(row.get("continued_from") or sid)
        block, side = str(row.get("block") or ""), str(row.get("side") or "")
        placed = str(row.get("placed_utc") or "")
        is_leg = bool(_LEG_TAG.search(str(row.get("strategy") or "")))
        parent = next((s for s in reversed(out) if s.session_id == origin and s.block == block and s.side == side), None)
        if parent is not None and (is_leg or parent.placed_utc == placed):
            parent.orders.append((sid, str(row.get("order_id") or "")))
            parent.rows.append(row)
            continue
        sig = Signal(key=f"{origin}:{row.get('order_id') or ''}", day=day, placed_utc=placed, session_id=origin,
                     block=block, side=side)
        sig.orders.append((sid, str(row.get("order_id") or "")))
        sig.rows.append(row)
        out.append(sig)
    return out


def signal_of(signals: Sequence[Signal], session_id: str, order_id: str) -> Signal | None:
    for sig in signals:
        if (session_id, order_id) in sig.orders:
            return sig
    return None


def decide(store: UserStore, day: str, signals: Sequence[Signal], users: Sequence[User] | None = None
           ) -> list[tuple[User, Signal]]:
    """Store the missing decisions of ``users`` (default: every ``user`` account) for ``signals``; returns the NEWLY
    shown pairs (the Telegram fan-out sends exactly these)."""
    users = list(store.users("user") if users is None else users)
    if not users or not signals:
        return []
    with store.lock:  # one decision pass at a time: a signal is never reported twice
        caps = store.plan_caps()
        new_rows: list[tuple[int, str, str, bool, str, str]] = []
        shown_new: list[tuple[User, Signal]] = []
        for user in users:
            if user.role != "user":
                continue
            known = store.decisions(user.id, day)
            count = sum(1 for v in known.values() if v)
            for sig in signals:
                if sig.key in known or not sig.placed_utc or sig.placed_utc < user.created_utc:
                    continue
                placed = parse_iso(sig.placed_utc)
                plan = effective_plan(user, placed) if placed is not None else "free"
                cap = caps.get(plan)
                if user.disabled:
                    new_rows.append((user.id, day, sig.key, False, "disabled", plan))
                elif cap is None or count < cap:
                    new_rows.append((user.id, day, sig.key, True, "plan", plan))
                    shown_new.append((user, sig))
                    count += 1
                else:
                    new_rows.append((user.id, day, sig.key, False, "cap", plan))
                known[sig.key] = new_rows[-1][3]
        store.record_decisions(new_rows)
    if is_dev_mode() and new_rows:
        logger.debug("plans: %s: %d decision(s), %d newly shown", day, len(new_rows), len(shown_new))
    return shown_new


__all__ = ["DURATIONS", "PLAN_NAMES_FA", "Signal", "add_months", "cap_text", "decide", "effective_plan",
           "group_signals", "plan_expiry", "signal_of"]
