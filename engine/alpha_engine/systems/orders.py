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

CANCEL_BY_SYSTEM = "system"
CANCEL_END_OF_DATA = "end_of_data"


def side_sign(side: Side) -> int:
    return 1 if side == "buy" else -1


# --------------------------------------------------------------------------------------------- actions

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


Action = PlaceOrder | CancelOrder | ClosePosition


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


Event = Filled | Exited | Cancelled | Expired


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
    "Action", "CANCEL_BY_SYSTEM", "CANCEL_END_OF_DATA", "CancelOrder", "Cancelled", "ClosePosition",
    "EXIT_END_OF_DATA", "EXIT_INVALIDATED", "EXIT_MANUAL", "EXIT_SL", "EXIT_TP", "Event", "ExecutionCosts", "Exited", "Expired", "Filled", "OrderKind",
    "OrderView", "PlaceOrder", "PositionView", "Side", "TradeRecord", "side_sign",
]
