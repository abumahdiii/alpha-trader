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

Daily stop with open risk (opt-in: ``daily_stop_open_risk`` and a loss limit: ``daily_loss_stop_pct`` > 0 and/or
the shared daily limit below)
---------------------------------------------------------------------------------------
A new order is refused (``Cancelled``, reason ``day_risk``) when the WORST case of the UTC day would pass the daily
loss stop: ``closed day P&L - (current risk of the open positions + risk of the working orders) - (risk + estimated
costs of the new order) <= -daily_loss_stop_pct % x day-start balance`` (or ``<= -day_limit_usd - carry_pnl`` for
the shared limit; the tighter one wins). The current risk of a position is 0 once its
SL is at/beyond the entry. Worked example: balance 1000, stop 3 % (-30), today -19.20 closed, one open position still
risking 8.00; a new order risking 15.00 + 0.62 costs -> -19.20 - 8.00 - 15.62 = -42.82 <= -30 -> refused; a new order
risking 2.00 + 0.30 -> -29.50 -> accepted.

Shared daily account loss limit (opt-in, runtime only: ``day_limit_usd`` > 0 on the guard)
-------------------------------------------------------------------------------------
Not a system parameter (so presets, ``params_hash`` and the live "continue" matching are unchanged): the live
runner sets it for the run's UTC day (``limit_day``). A prop/competition account has ONE daily loss limit for all
sessions of the day, so the loss of the day's EARLIER sessions (``carry_pnl``, from the user's report or the virtual
result) is carried in: ``carry_pnl + day_pnl <= -day_limit_usd`` -> stop (reason ``day_loss``), independent of the
per-session rules above (whichever is hit first stops the session). With ``daily_stop_open_risk`` the worst-case
check uses the TIGHTER of the session stop (if on) and the shared limit (if on).

Worked example: day-start balance 2500, shared limit 7 % -> 175.00 USD. The morning session lost -120.40, so the
evening session starts with carry -120.40 and 54.60 of room. Its exits -30.00 then -25.10: -120.40 - 55.10 =
-175.50 <= -175.00 -> stopped (``day_loss``). With the open-risk check on and the session stop at 3 % of the
session balance 2500 (-75.00) on too: after the -30.00 exit, nothing else open, a new order risking 20.00 + 0.62
costs -> session worst case -30.00 - 20.62 = -50.62 > -75.00 and shared worst case -120.40 - 50.62 = -171.02 >
-175.00 -> accepted; one risking 25.00 + 0.62 -> session -55.62 (fine) but shared -176.02 <= -175.00 -> refused
(``day_risk``): the shared limit is the tighter one here.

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
CANCEL_NO_HEDGE = "no_hedge"  # account rule "no hedging" (user 2026-12-18)
STOP_DAY_LOSS = "day_loss"  # the shared daily account loss limit (carry of earlier sessions)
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
    ParamSpec(name="no_hedge", type="bool", default=False, label_fa="منع هج (خرید و فروش هم‌زمان ممنوع)",
              description_fa="وقتی پوزیشنی در یک جهت باز است، سفارش Market جهت مخالف رد و سفارش Limit جهت مخالف به‌جای "
                             "پر شدن لغو می‌شود"),
)


@dataclass(frozen=True)
class AccountConfig:
    initial_balance: float = 1000.0
    daily_loss_stop_pct: float = 0.0
    daily_profit_stop_pct: float = 0.0
    max_open_risk_pct: float = 0.0
    daily_stop_open_risk: bool = False
    no_hedge: bool = False

    @classmethod
    def from_params(cls, params: Mapping[str, Any]) -> AccountConfig:
        return cls(initial_balance=float(params.get("initial_balance", 1000.0)),
                   daily_loss_stop_pct=float(params.get("daily_loss_stop_pct", 0.0)),
                   daily_profit_stop_pct=float(params.get("daily_profit_stop_pct", 0.0)),
                   max_open_risk_pct=float(params.get("max_open_risk_pct", 0.0)),
                   daily_stop_open_risk=bool(params.get("daily_stop_open_risk", False)),
                   no_hedge=bool(params.get("no_hedge", False)))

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
    stopped: dict[dt.date, str] = field(default_factory=dict)  # day -> "loss" | "profit" | "day_loss"
    # shared daily account loss limit (runtime, not a param): loss of the day's earlier sessions + USD limit;
    # both apply to ``limit_day`` only (None = every day). ``day_limit_usd`` 0 = off.
    carry_pnl: float = 0.0
    day_limit_usd: float = 0.0
    limit_day: dt.date | None = None

    def shared(self, day: dt.date) -> tuple[float, float]:
        """``(carry, limit USD)`` of the shared daily limit on ``day`` (``(0, 0)`` = off that day)."""
        if self.day_limit_usd > 0 and (self.limit_day is None or self.limit_day == day):
            return self.carry_pnl, self.day_limit_usd
        return 0.0, 0.0

    def on_exit(self, day: dt.date, net_pnl: float, balance_before: float) -> str | None:
        """Account one closed trade; return the stop reason when this exit triggers a NEW stop."""
        if self.day != day:
            self.day, self.day_start_balance, self.day_pnl = day, balance_before, 0.0
        self.day_pnl += net_pnl
        if day in self.stopped:
            return None
        carry, limit = self.shared(day)
        if limit > 0 and carry + self.day_pnl <= -limit + EPS:  # checked first: it also refuses new sessions today
            self.stopped[day] = STOP_DAY_LOSS
            return STOP_DAY_LOSS
        if not self.config.guard_enabled:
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

    def loss_floors(self, day: dt.date, balance: float) -> list[float]:
        """The day-P&L floors (negative USD, on THIS run's closed day P&L) of every active loss limit on ``day``:
        the session stop ``-pct x day-start balance`` and the shared ``-limit - carry``. Empty = no loss limit."""
        start_balance, _ = self.today(day, balance)
        out = []
        if self.config.daily_loss_stop_pct > 0:
            out.append(-self.config.daily_loss_stop_pct / 100.0 * start_balance)
        carry, limit = self.shared(day)
        if limit > 0:
            out.append(-limit - carry)
        return out

    def blocked(self, day: dt.date) -> bool:
        return day in self.stopped


def pct_to_price_distance(balance: float, pct: float, contract_size: float, volume: float,
                          digits: int | None = None) -> float:
    """Price distance worth ``pct`` % of ``balance`` for ``volume`` lots (gross, before costs)."""
    if not (contract_size > 0 and volume > 0):
        raise ValueError("contract_size and volume must be > 0")
    distance = balance * pct / 100.0 / (contract_size * volume)
    return round(distance, digits) if digits is not None else distance


__all__ = ["ACCOUNT_PARAM_SPECS", "AccountConfig", "CANCEL_ACCOUNT_GUARD", "CANCEL_DAY_RISK", "CANCEL_NO_HEDGE", "CANCEL_RISK_BUDGET", "DailyAccountGuard",
           "STOP_DAY_LOSS", "pct_to_price_distance"]
