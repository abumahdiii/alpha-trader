"""Order-based trading-system contract: actions, events, records and the execution cost model.

A :class:`~alpha_engine.systems.base.TradingSystem` returns *actions* (:class:`PlaceOrder`,
:class:`CancelOrder`) and receives *events* (:class:`Filled`, :class:`Exited`, :class:`Cancelled`,
:class:`Expired`) from the execution core (:mod:`alpha_engine.systems.execution`). The core is the
simulator in a backtest; later the same contract feeds the live suggestion runner. Nothing in here
talks to a broker: an "order" is a simulated / suggested order only (signal-only rule).

Prices are BID prices of the cached bars (see :mod:`alpha_engine.backtest.costs`).

Cost model (:class:`ExecutionCosts`), price-blocks document method::

    gross_usd  = (exit - entry) * sign * contract_size * volume
    spread_usd = spread_price * contract_size * volume       (ONE spread per round trip)
    commission = commission(volume, commission_per_lot_per_side)   (round trip, backtest/costs.py)
    net_usd    = gross_usd - spread_usd - commission

``spread_price`` = the ENTRY fill bar's ``spread`` column * ``point`` when > 0, else ``fallback_spread``.

Worked example (XAUUSD, contract 100, 0.01 lot, point 0.01): buy limit filled at 3782.00, TP 3789.00,
entry bar spread 0 -> fallback 0.30. gross = 7.00 * 100 * 0.01 = 7.00; spread = 0.30 * 100 * 0.01 = 0.30;
commission = 2.0 * 0.01 * 2 = 0.04; net = 7.00 - 0.30 - 0.04 = 6.66. With a bar spread of 32 points the
spread cost is 0.32 and net = 6.64.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

import pandas as pd

from ..backtest.costs import commission as round_trip_commission

OrderKind = Literal["MARKET", "LIMIT", "STOP"]
Side = Literal["buy", "sell"]

# Exit reasons. TP/SL/MANUAL/END_OF_DATA are the price-blocks document vocabulary; a system may use any
# other label for its take-profit level through ``PlaceOrder.tp_reason``.
EXIT_TP = "TP"
EXIT_SL = "SL"
EXIT_MANUAL = "MANUAL"
EXIT_END_OF_DATA = "END_OF_DATA"
EXIT_INVALIDATED = "INVALIDATED"  # the system closed the position at market: its scenario failed
EXIT_WINDOW_END = "WINDOW_END"  # backtest window end time reached (user 2026-12-18): closed at the last price
EXIT_TRAIL = "TRAIL"  # the stop-loss was hit after the R-step trail had moved it (see RTrail)

CANCEL_BY_SYSTEM = "system"
CANCEL_END_OF_DATA = "end_of_data"
CANCEL_WINDOW_END = "window_end"  # backtest window end time reached (user 2026-12-18)


def side_sign(side: Side) -> int:
    return 1 if side == "buy" else -1


# --------------------------------------------------------------------------------------------- actions

@dataclass(frozen=True)
class RTrail:
    """R-step management of an open position's stop-loss and take-profit (executed by the core).

    ``R`` = ``|fill - initial SL|`` (price units). ``reached`` = the favourable excursion of the bar path, in R,
    rounded DOWN to a multiple of ``step_r``. On every fill bar AFTER the entry bar, once the exits of that bar
    were checked with the CURRENT levels and the position is still open:

    * ``reached >= step_r`` -> SL moves to ``entry + sign * (reached - lock_lag_r) * R`` (never backwards);
    * ``tp_extend`` and ``reached >= tp_extend_from_r`` -> TP moves to ``entry + sign * (reached + tp_ahead_r) * R``
      (never closer).

    The new levels act from the NEXT fill bar (the order of high/low inside one bar is unknown: conservative).

    Worked example (defaults, buy filled at 3800.00, SL 3795.00 -> R 5.00, TP 1.5R = 3807.50): a bar with high
    3802.60 (0.52R -> reached 0.5R) -> SL 3800.00 (entry). A later high 3805.10 (1.02R -> 1R) -> SL 3802.50
    (+0.5R) and TP 3810.00 (2R). High 3807.60 (1.52R -> 1.5R) -> SL 3805.00, TP 3812.50.
    """

    step_r: float = 0.5
    lock_lag_r: float = 0.5
    tp_extend: bool = True
    tp_extend_from_r: float = 1.0
    tp_ahead_r: float = 1.0

    def __post_init__(self) -> None:
        if not (self.step_r > 0):
            raise ValueError("step_r must be > 0")
        if self.lock_lag_r < 0 or self.tp_ahead_r <= 0 or self.tp_extend_from_r <= 0:
            raise ValueError("lock_lag_r must be >= 0, tp_ahead_r and tp_extend_from_r > 0")

    def to_dict(self) -> dict[str, Any]:
        return {"step_r": self.step_r, "lock_lag_r": self.lock_lag_r, "tp_extend": self.tp_extend,
                "tp_extend_from_r": self.tp_extend_from_r, "tp_ahead_r": self.tp_ahead_r}


@dataclass(frozen=True)
class PlaceOrder:
    """Ask the execution core to work a (simulated) order.

    * ``price`` is required for LIMIT/STOP and ignored for MARKET (fills at the next fill bar's open).
    * Stop-loss / take-profit: either absolute (``sl`` / ``tp``) or relative to the ACTUAL fill price
      (``sl_distance`` / ``tp_distance``, > 0). Absolute wins if both are given.
    * ``tp_r_multiple``: take-profit at ``r`` times the initial risk measured at the ACTUAL fill
      (``tp = fill + sign * r * |fill - sl|``); used when neither ``tp`` nor ``tp_distance`` is given.
    * ``tp_reason``: exit label used when the take-profit level is hit (``"TP"``; e.g. ``"MANUAL"`` for a
      planned manual take-profit).
    * ``activate_within``: the order only becomes live once price came within that distance of ``price``
      (checked on the fill-bar path; a bar that activates and touches fills).
    * ``expires_at``: unfilled orders are expired at the first fill bar whose open time is >= this.
    * ``trail``: R-step stop-loss / take-profit management of the position (:class:`RTrail`; needs a SL).
    """

    order_id: str
    kind: OrderKind
    side: Side
    volume: float
    price: float | None = None
    sl: float | None = None
    tp: float | None = None
    sl_distance: float | None = None
    tp_distance: float | None = None
    tp_r_multiple: float | None = None
    tp_reason: str = EXIT_TP
    activate_within: float | None = None
    expires_at: pd.Timestamp | None = None
    tag: str = ""
    ref: str = ""
    meta: Mapping[str, Any] = field(default_factory=dict)
    reason_fa: str = ""
    trail: RTrail | None = None
    # positions with the same ``trail_group`` (the legs of one signal) are trailed TOGETHER: R and the excursion are
    # measured from their volume-weighted entry and initial SL, so every open leg gets the same new SL/TP
    trail_group: str | None = None

    def __post_init__(self) -> None:
        if not self.order_id:
            raise ValueError("order_id must be non-empty")
        if self.kind not in ("MARKET", "LIMIT", "STOP"):
            raise ValueError(f"unknown order kind {self.kind!r}")
        if self.side not in ("buy", "sell"):
            raise ValueError(f"unknown side {self.side!r}")
        if not (self.volume > 0):
            raise ValueError("volume must be > 0")
        if self.kind != "MARKET" and self.price is None:
            raise ValueError(f"{self.kind} order needs a price")
        if self.tp_r_multiple is not None and self.sl is None and self.sl_distance is None:
            raise ValueError("tp_r_multiple needs a stop-loss (sl or sl_distance)")
        if self.trail is not None and self.sl is None and self.sl_distance is None:
            raise ValueError("trail needs a stop-loss (sl or sl_distance)")
        for name in ("sl_distance", "tp_distance", "tp_r_multiple", "activate_within"):
            value = getattr(self, name)
            if value is not None and not (value > 0):
                raise ValueError(f"{name} must be > 0 when given")


@dataclass(frozen=True)
class CancelOrder:
    order_id: str
    reason: str = CANCEL_BY_SYSTEM


@dataclass(frozen=True)
class ClosePosition:
    """Close an open (simulated) position at MARKET: the open of the next fill bar (exit label ``reason``).

    Ignored when the position is already closed by then (its SL/TP on an earlier bar)."""

    position_id: int
    reason: str = EXIT_INVALIDATED


@dataclass(frozen=True)
class ModifyPosition:
    """Move the stop-loss of an open (simulated) position to ``sl`` (absolute price).

    The SL only ever tightens: a level that is not better than the current one is ignored, and so is a position that
    is already closed. Requested while a fill bar is processed (from ``on_event``), it is applied after ALL exits and
    fills of that bar, so it acts from the NEXT fill bar, like :class:`RTrail`; a bar that then opens at/through the
    new SL exits at its open. A stop hit after the move exits with reason ``TRAIL``.

    ``reached_r`` / ``level``: the R step and price that caused the move (reported in :class:`Modified`)."""

    position_id: int
    sl: float
    reached_r: float = 0.0
    level: float | None = None


Action = PlaceOrder | CancelOrder | ClosePosition | ModifyPosition


# ---------------------------------------------------------------------------------------------- events

@dataclass(frozen=True)
class Filled:
    order_id: str
    position_id: int
    time: pd.Timestamp  # open time of the fill bar
    price: float
    side: Side
    sl: float | None
    tp: float | None
    tag: str
    ref: str
    gap_fill: bool  # filled at the bar open because the bar opened beyond the order price


@dataclass(frozen=True)
class Exited:
    order_id: str
    position_id: int
    time: pd.Timestamp  # open time of the exit bar
    price: float
    reason: str
    side: Side
    tag: str
    ref: str
    net_pnl: float
    ambiguous: bool


@dataclass(frozen=True)
class Cancelled:
    order_id: str
    time: pd.Timestamp
    reason: str
    tag: str
    ref: str


@dataclass(frozen=True)
class Expired:
    order_id: str
    time: pd.Timestamp
    tag: str
    ref: str


@dataclass(frozen=True)
class Modified:
    """The core moved the SL and/or TP of an open position (:class:`RTrail` or :class:`ModifyPosition`).

    ``time`` = open time of the bar whose path reached ``reached_r``; the new levels act from the next bar.
    ``level`` = the price at ``reached_r`` (entry + sign * reached_r * R)."""

    order_id: str
    position_id: int
    time: pd.Timestamp
    side: Side
    reached_r: float
    level: float
    sl: float | None
    tp: float | None
    prev_sl: float | None
    prev_tp: float | None
    tag: str
    ref: str


Event = Filled | Exited | Cancelled | Expired | Modified


# -------------------------------------------------------------------------------------- views / records

@dataclass(frozen=True)
class OrderView:
    """Read-only view of a working order (what a system sees in its context)."""

    order_id: str
    kind: OrderKind
    side: Side
    price: float | None
    tag: str
    ref: str
    placed_at: pd.Timestamp
    expires_at: pd.Timestamp | None
    activated: bool


@dataclass(frozen=True)
class PositionView:
    position_id: int
    order_id: str
    side: Side
    volume: float
    entry_time: pd.Timestamp
    entry_price: float
    sl: float | None
    tp: float | None
    tag: str
    ref: str


@dataclass(frozen=True)
class TradeRecord:
    """One closed (simulated) trade."""

    trade_id: int
    order_id: str
    tag: str
    ref: str
    side: Side
    volume: float
    placed_at: pd.Timestamp
    activated_at: pd.Timestamp | None
    entry_time: pd.Timestamp
    entry_price: float
    sl: float | None
    tp: float | None
    exit_time: pd.Timestamp
    exit_price: float
    exit_reason: str
    gross_pnl: float
    spread_cost: float
    commission: float
    net_pnl: float
    ambiguous: bool
    gap_fill: bool
    entry_spread_price: float
    spread_source: Literal["data", "fallback"]
    entry_seq: int  # global event sequence numbers (exact ordering for concurrency counting)
    exit_seq: int
    meta: Mapping[str, Any] = field(default_factory=dict)
    initial_risk_usd: float | None = None  # |fill - sl| x contract x volume at entry (gross); None without SL
    initial_sl: float | None = None  # SL at entry (``sl`` is the FINAL one when a trail moved it)
    initial_tp: float | None = None
    max_favorable_r: float | None = None  # best favourable excursion seen after the entry bar, in R (trail only)
    trail_steps: int = 0  # how many times the trail moved the levels

    @property
    def r_multiple(self) -> float | None:
        """Net PnL in units of the initial risk (``None`` without a positive initial risk)."""
        if self.initial_risk_usd is None or self.initial_risk_usd <= 0:
            return None
        return self.net_pnl / self.initial_risk_usd


# ------------------------------------------------------------------------------------------ cost model

@dataclass(frozen=True)
class ExecutionCosts:
    """Contract size, point and cost assumptions of one run (stored with every result)."""

    contract_size: float = 100.0
    point: float = 0.01
    digits: int = 2
    fallback_spread: float = 0.30  # price units, used when the entry bar's spread column is 0 / missing
    commission_per_lot_per_side: float = 2.0  # 0.04 round trip per 0.01 lot

    def __post_init__(self) -> None:
        if not (self.contract_size > 0) or not (self.point > 0):
            raise ValueError("contract_size and point must be > 0")
        if self.fallback_spread < 0 or self.commission_per_lot_per_side < 0:
            raise ValueError("costs must be >= 0")

    @property
    def zero_cost(self) -> bool:
        return self.fallback_spread == 0 and self.commission_per_lot_per_side == 0

    def spread_price(self, spread_points: int | float) -> tuple[float, Literal["data", "fallback"]]:
        if spread_points and spread_points > 0:
            return float(spread_points) * self.point, "data"
        return self.fallback_spread, "fallback"

    def pnl(self, side: Side, entry: float, exit_: float, volume: float,
            spread_price: float) -> tuple[float, float, float, float]:
        """``(gross, spread_cost, commission, net)`` in account currency."""
        gross = (exit_ - entry) * side_sign(side) * self.contract_size * volume
        spread_cost = spread_price * self.contract_size * volume
        comm = round_trip_commission(volume, self.commission_per_lot_per_side)
        return gross, spread_cost, comm, gross - spread_cost - comm

    def to_dict(self) -> dict[str, Any]:
        return {"contract_size": self.contract_size, "point": self.point, "digits": self.digits,
                "fallback_spread": self.fallback_spread,
                "commission_per_lot_per_side": self.commission_per_lot_per_side,
                "commission_round_trip_per_0_01_lot": round_trip_commission(0.01, self.commission_per_lot_per_side),
                "spread_method": "one spread per trade (entry bar spread * point, else fallback_spread)",
                "zero_cost": self.zero_cost}


__all__ = [
    "Action", "CANCEL_BY_SYSTEM", "CANCEL_END_OF_DATA", "CANCEL_WINDOW_END", "EXIT_WINDOW_END", "CancelOrder", "Cancelled", "ClosePosition",
    "EXIT_END_OF_DATA", "EXIT_INVALIDATED", "EXIT_MANUAL", "EXIT_SL", "EXIT_TP", "EXIT_TRAIL", "Event", "ExecutionCosts", "Exited", "Expired", "Filled", "OrderKind",
    "Modified", "ModifyPosition", "OrderView", "PlaceOrder", "PositionView", "RTrail", "Side", "TradeRecord", "side_sign",
]
