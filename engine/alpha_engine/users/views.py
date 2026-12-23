"""What a ``user`` account sees of a signal, and its volume for the user's own balance and risk (P7).

**Sanitized row** (:func:`public_row`): time, side, order kind, entry, SL, TP, expiry, the system's reason and the
virtual outcome (fill, SL moves, exit, result) -- never the admin's volume, real orders, account, console, preset
parameters or the admin's own tracking.

**Volume** (:func:`signal_volumes`): the engine's risk formula :func:`alpha_engine.risk.sizing.size_position`
(floor to the 0.01 lot step, rejected below the minimum lot or above the balance as margin) with the user's balance,
risk (% of the balance or fixed dollars), leverage and the session's contract size; ``tick_size = 0.01`` and
``tick_value = contract x 0.01``, so one lot moves ``contract`` dollars per 1.0 of price. A signal with several
orders (ladder legs) splits the user's risk like the engine does: each leg gets the share of the admin's risk
``|entry - SL| x contract x volume`` it carries.

Worked example (gold, contract 100, balance 1000, risk 1 % = 10.00 $, leverage 100): buy limit 3801.60, SL 3797.50
-> 4.10 x 100 = 410 $ per lot -> raw 0.0244 -> **0.02 lot**, real risk 8.20 $, margin 0.02 x 100 x 3801.6 / 100 =
76.03 $. Fixed 25 $ instead: 2.5 % -> raw 0.0610 -> **0.06 lot**, risk 24.60 $. Two legs whose admin risks are 5.70 $
and 7.00 $ (shares 0.449 / 0.551): leg 1 gets 4.49 $, leg 2 5.51 $ of the 10 $.

**Virtual result for the user:** the system's virtual net P&L (costs included, linear in the volume) x
``user volume / admin volume``: admin 0.02 lot +12.40 $ -> the user's 0.06 lot: +37.20 $.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ..risk.sizing import size_position
from .db import User
from .texts import T

PUBLIC_FIELDS = ("date", "session_id", "order_id", "placed_utc", "placed_tehran", "side", "kind", "entry_price",
                 "ref_price", "sl", "tp", "tp_note", "expires_utc", "reason_fa", "virtual_status", "fill_utc",
                 "fill_price", "exit_utc", "exit_price", "exit_reason", "cancel_reason", "cur_sl", "cur_tp", "moves",
                 "last_move_utc", "risk_usd_001", "reward_usd_001")
LOT_STEP, LOT_MIN, LOT_MAX = 0.01, 0.01, 100.0
TICK = 0.01


def public_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {k: row.get(k) for k in PUBLIC_FIELDS}


def _f(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None  # NaN -> None


def entry_of(row: Mapping[str, Any]) -> float | None:
    return _f(row.get("entry_price")) if _f(row.get("entry_price")) is not None else _f(row.get("ref_price"))


def risk_pct_of(user: User) -> float | None:
    """The user's risk as % of the balance (fixed dollars converted), None without a balance."""
    if user.balance is None or user.balance <= 0:
        return None
    if user.risk_mode == "usd":
        return user.risk_value / user.balance * 100.0
    return user.risk_value


def size_leg(user: User, entry: float, sl: float, contract: float, share: float = 1.0) -> dict[str, Any]:
    pct = risk_pct_of(user)
    if pct is None:
        return {"accepted": False, "volume": None, "reason_fa": T["balance_needed"]}
    res = size_position(balance=float(user.balance or 0), risk_pct=pct * share, entry=entry, stop_loss=sl,
                        tick_value=contract * TICK, tick_size=TICK, volume_min=LOT_MIN, volume_step=LOT_STEP,
                        volume_max=LOT_MAX, contract_size=contract, leverage=user.leverage)
    return {"accepted": res.accepted, "volume": res.volume if res.accepted else None,
            "risk_usd": round(res.actual_risk, 2), "risk_budget_usd": round(res.risk_amount, 2),
            "margin_usd": round(res.margin, 2), "reason_fa": res.reason_fa, "warnings_fa": list(res.warnings)}


def signal_volumes(user: User, rows: Sequence[Mapping[str, Any]], contract: float) -> list[dict[str, Any]]:
    """One sizing per row of a signal (the risk split over its legs, see the module docstring)."""
    risks: list[float] = []
    for row in rows:
        entry, sl, vol = entry_of(row), _f(row.get("sl")), _f(row.get("volume"))
        risks.append(abs(entry - sl) * contract * vol if entry is not None and sl is not None and vol else 0.0)
    total = sum(risks)
    out: list[dict[str, Any]] = []
    for row, risk in zip(rows, risks):
        entry, sl = entry_of(row), _f(row.get("sl"))
        share = risk / total if total > 0 else 1.0 / len(rows)
        if entry is None or sl is None:
            out.append({"accepted": False, "volume": None, "reason_fa": T["bad_number"], "share": share})
            continue
        out.append({**size_leg(user, entry, sl, contract, share), "share": round(share, 4)})
    return out


def user_virtual_pnl(row: Mapping[str, Any], user_volume: float | None) -> float | None:
    pnl, vol = _f(row.get("virtual_pnl")), _f(row.get("volume"))
    if pnl is None or not vol or not user_volume:
        return None
    return round(pnl * user_volume / vol, 2)


__all__ = ["PUBLIC_FIELDS", "entry_of", "public_row", "risk_pct_of", "signal_volumes", "size_leg",
           "user_virtual_pnl"]
