"""Generic account model and daily account guard for order-based trading systems.

Any system can opt in by adding :data:`ACCOUNT_PARAM_SPECS` to its ``param_schema``; the execution core reads
them through :meth:`AccountConfig.from_params` (missing keys = defaults: balance 1000, guards off).

Account
-------
``balance = initial_balance + sum(net PnL of CLOSED trades)``. Open positions are not marked to market (the
balance a trader sees as "closed balance"). Return % and max drawdown % are relative to ``initial_balance``.

Daily account guard (opt-in: a percentage > 0)
----------------------------------------------
Per UTC day, on the closed-trade net PnL of the trades that EXIT on that day, against the balance at the start
of that day (the closed balance before the day's first exit):

* ``day_pnl <= -daily_loss_stop_pct % x day_start_balance``  -> stop (reason ``loss``),
* ``day_pnl >= +daily_profit_stop_pct % x day_start_balance`` -> stop (reason ``profit``).

On a stop the core cancels every working order and refuses new orders for the rest of that UTC day. Positions
that are already open are NOT closed: they keep running to their own SL/TP/manual exit (their PnL still counts
for the day, so the final day PnL can overshoot the limit). The next UTC day starts clean.

Worked example: balance 1000.00, loss stop 3 % -> limit -30.00. Thirteen losses of -2.34 on one day:
-30.42 <= -30.00 after the 13th -> stopped for the rest of the day.

Open-risk budget (opt-in: ``max_open_risk_pct`` > 0)
---------------------------------------------------
The sum of the initial risks of every OPEN position plus the estimated risk of every WORKING order may never exceed
``max_open_risk_pct`` % of the CLOSED balance. A new order that would go past it is refused by the core (a
``Cancelled`` event with reason ``risk_budget``). Risk of one position/order = ``|entry - SL| x contract_size x
volume`` (gross, no costs); for a MARKET order with an absolute SL the entry is estimated with the last processed
close. Worked example: balance 1000, budget 10 % = 100 USD; 0.01 lot of gold, three open buys risking 9.00, 11.50
and 8.20 (= 28.70 USD) and a new sell risking 12.00 -> 40.70 <= 100 -> accepted. With a 3 % budget (30 USD) the
new sell is refused.

Daily stop with open risk (opt-in: ``daily_stop_open_risk`` and ``daily_loss_stop_pct`` > 0)
---------------------------------------------------------------------------------------
A new order is refused (``Cancelled``, reason ``day_risk``) when the WORST case of the UTC day would pass the daily
loss stop: ``closed day P&L - (current risk of the open positions + risk of the working orders) - (risk + estimated
costs of the new order) <= -daily_loss_stop_pct % x day-start balance``. The current risk of a position is 0 once its
SL is at/beyond the entry. Worked example: balance 1000, stop 3 % (-30), today -19.20 closed, one open position still
risking 8.00; a new order risking 15.00 + 0.62 costs -> -19.20 - 8.00 - 15.62 = -42.82 <= -30 -> refused; a new order
risking 2.00 + 0.30 -> -29.50 -> accepted.

Per-trade percentages
---------------------
:func:`pct_to_price_distance` converts a percentage of the CURRENT closed balance into a price distance for the
order's volume: ``distance = balance x pct / 100 / (contract_size x volume)``, rounded to the symbol digits.
It is GROSS (on price); spread and commission come on top. Worked example: balance 1000, SL 0.2 % = 2.00 USD,
XAUUSD 0.01 lot (contract 100 -> 1 USD per 1.00 price) -> SL distance 2.00; manual exit 0.1 % -> 1.00.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..strategy.params import ParamSpec

CANCEL_ACCOUNT_GUARD = "account_guard"
CANCEL_RISK_BUDGET = "risk_budget"
CANCEL_DAY_RISK = "day_risk"
EPS = 1e-9

ACCOUNT_PARAM_SPECS: tuple[ParamSpec, ...] = (
    ParamSpec(name="initial_balance", type="float", default=1000.0, min=1.0, max=1e12,
              label_fa="موجودی اولیه حساب (دلار)"),
    ParamSpec(name="daily_loss_stop_pct", type="float", default=0.0, min=0.0, max=100.0,
              label_fa="توقف روزانه با ضرر (درصد موجودی ابتدای روز، ۰ = خاموش)"),
    ParamSpec(name="daily_profit_stop_pct", type="float", default=0.0, min=0.0, max=1000.0,
              label_fa="توقف روزانه با سود (درصد موجودی ابتدای روز، ۰ = خاموش)"),
    ParamSpec(name="sl_pct", type="float", default=0.0, min=0.0, max=100.0,
              label_fa="حد ضرر به درصد موجودی (۰ = خاموش)"),
    ParamSpec(name="manual_tp_pct", type="float", default=0.0, min=0.0, max=100.0,
              label_fa="خروج دستی در سود به درصد موجودی (۰ = خاموش)"),
    ParamSpec(name="max_open_risk_pct", type="float", default=0.0, min=0.0, max=100.0,
              label_fa="سقف ریسک پوزیشن‌ها و سفارش‌های باز (درصد موجودی، ۰ = خاموش)"),
    ParamSpec(name="daily_stop_open_risk", type="bool", default=False,
              label_fa="توقف روزانه با حساب ریسک باز",
              description_fa="سفارشی که اگر همه پوزیشن‌های باز و خودش حد ضرر بخورند ضرر روز را به حد توقف روزانه برساند، "
                             "رد می‌شود"),
)


@dataclass(frozen=True)
class AccountConfig:
    initial_balance: float = 1000.0
    daily_loss_stop_pct: float = 0.0
    daily_profit_stop_pct: float = 0.0
    max_open_risk_pct: float = 0.0
    daily_stop_open_risk: bool = False

    @classmethod
    def from_params(cls, params: Mapping[str, Any]) -> AccountConfig:
        return cls(initial_balance=float(params.get("initial_balance", 1000.0)),
                   daily_loss_stop_pct=float(params.get("daily_loss_stop_pct", 0.0)),
                   daily_profit_stop_pct=float(params.get("daily_profit_stop_pct", 0.0)),
                   max_open_risk_pct=float(params.get("max_open_risk_pct", 0.0)),
                   daily_stop_open_risk=bool(params.get("daily_stop_open_risk", False)))

    def risk_budget(self, balance: float) -> float | None:
        """USD budget for open + working risk at ``balance``; ``None`` when the cap is off."""
        return balance * self.max_open_risk_pct / 100.0 if self.max_open_risk_pct > 0 else None

    @property
    def guard_enabled(self) -> bool:
        return self.daily_loss_stop_pct > 0 or self.daily_profit_stop_pct > 0


@dataclass
class DailyAccountGuard:
    config: AccountConfig
    day: dt.date | None = None
    day_start_balance: float = 0.0
    day_pnl: float = 0.0
    stopped: dict[dt.date, str] = field(default_factory=dict)  # day -> "loss" | "profit"

    def on_exit(self, day: dt.date, net_pnl: float, balance_before: float) -> str | None:
        """Account one closed trade; return the stop reason when this exit triggers a NEW stop."""
        if self.day != day:
            self.day, self.day_start_balance, self.day_pnl = day, balance_before, 0.0
        self.day_pnl += net_pnl
        if not self.config.guard_enabled or day in self.stopped:
            return None
        base = self.day_start_balance
        if self.config.daily_loss_stop_pct > 0 and self.day_pnl <= -self.config.daily_loss_stop_pct / 100.0 * base + EPS:
            self.stopped[day] = "loss"
            return "loss"
        if (self.config.daily_profit_stop_pct > 0
                and self.day_pnl >= self.config.daily_profit_stop_pct / 100.0 * base - EPS):
            self.stopped[day] = "profit"
            return "profit"
        return None

    def today(self, day: dt.date, balance: float) -> tuple[float, float]:
        """``(day-start balance, closed P&L)`` of ``day`` (no exit yet that day -> ``(balance, 0)``)."""
        if self.day == day:
            return self.day_start_balance, self.day_pnl
        return balance, 0.0

    def blocked(self, day: dt.date) -> bool:
        return day in self.stopped


def pct_to_price_distance(balance: float, pct: float, contract_size: float, volume: float,
                          digits: int | None = None) -> float:
    """Price distance worth ``pct`` % of ``balance`` for ``volume`` lots (gross, before costs)."""
    if not (contract_size > 0 and volume > 0):
        raise ValueError("contract_size and volume must be > 0")
    distance = balance * pct / 100.0 / (contract_size * volume)
    return round(distance, digits) if digits is not None else distance


__all__ = ["ACCOUNT_PARAM_SPECS", "AccountConfig", "CANCEL_ACCOUNT_GUARD", "CANCEL_DAY_RISK", "CANCEL_RISK_BUDGET", "DailyAccountGuard",
           "pct_to_price_distance"]
