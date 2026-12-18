"""Account rule "no hedging" (``no_hedge``, user 2026-12-18): never a buy and a sell position open at the same time.

A Market order against an open position is refused when placed; a working Limit whose fill would open against an open
position is cancelled instead of filled. Same-side orders and the rule switched off are unchanged."""

from __future__ import annotations

from typing import Any, ClassVar

import pandas as pd

from alpha_engine.data.schema import Timeframe
from alpha_engine.signals_ui import store
from alpha_engine.strategy.params import ParamSchema
from alpha_engine.systems.account import ACCOUNT_PARAM_SPECS, CANCEL_NO_HEDGE
from alpha_engine.systems.base import BarContext, RunSpec, TradingSystem
from alpha_engine.systems.execution import SystemSession
from alpha_engine.systems.live import CANCEL_REASONS_FA, LIVE_OVERRIDABLE
from alpha_engine.systems.orders import Cancelled, PlaceOrder
from fixtures.system_bars import DAY, flat, frames_from_m15

START = pd.Timestamp(f"{DAY} 01:00", tz="UTC")


def _buy() -> PlaceOrder:
    return PlaceOrder(order_id="buy1", kind="MARKET", side="buy", volume=0.01, sl_distance=5.0, tag="T", ref="r")


def _sell_market() -> PlaceOrder:
    return PlaceOrder(order_id="sell_mkt", kind="MARKET", side="sell", volume=0.01, sl_distance=5.0, tag="T", ref="r")


def _sell_limit() -> PlaceOrder:
    return PlaceOrder(order_id="sell_lim", kind="LIMIT", side="sell", price=3801.0, volume=0.01, sl=3806.0,
                      tag="T", ref="r")


def _buy_more() -> PlaceOrder:
    return PlaceOrder(order_id="buy2", kind="MARKET", side="buy", volume=0.01, sl_distance=5.0, tag="T", ref="r")


class _Script(TradingSystem):
    """Test system: the actions of ``SCRIPT[i]`` at the i-th decision close."""

    name: ClassVar[str] = "script"
    version: ClassVar[int] = 1
    title_fa: ClassVar[str] = "آزمایشی"
    timeframes: ClassVar[tuple[Timeframe, ...]] = (Timeframe.M1, Timeframe.M15)
    decision_timeframe: ClassVar[Timeframe] = Timeframe.M15
    fill_timeframe: ClassVar[Timeframe] = Timeframe.M1
    param_schema: ClassVar[ParamSchema] = ParamSchema(list(ACCOUNT_PARAM_SPECS))
    SCRIPT: ClassVar[dict[int, list[Any]]] = {}

    def new_state(self, params, inputs, run) -> dict[str, Any]:
        return {"i": 0}

    def on_bar_close(self, state, ctx: BarContext):
        out = [f() for f in self.SCRIPT.get(state["i"], [])]
        state["i"] += 1
        return out


# bar 0 close: market buy (fills at 3800 on bar 1); bar 1 close: market sell + sell limit 3801 + another buy;
# bar 2 touches 3801 with the buy still open (its SL 3795 is far)
_Script.SCRIPT = {0: [_buy], 1: [_sell_market, _sell_limit, _buy_more]}
SEGMENTS = [[flat(3800)], [flat(3800)], [(3800, 3801.5, 3800, 3801.0)], [flat(3801)]]


def session(no_hedge: bool) -> SystemSession:
    system = _Script()
    frames = frames_from_m15(SEGMENTS, start=str(START.tz_localize(None)))
    end = START + pd.Timedelta(minutes=15 * len(SEGMENTS))
    clean, errors = system.resolve_params("Base", {"no_hedge": no_hedge})
    assert not errors, errors
    spec = RunSpec(symbol="XAUUSD.x", start=START, end=end, variant="Base", costs=system.default_costs(clean, None))
    s = SystemSession(system, clean, {}, spec)
    s.sync(frames, end)
    s.finish(frames, end)
    return s


def _cancels(s: SystemSession) -> dict[str, str]:
    return {e.order_id: e.reason for e in s.events if isinstance(e, Cancelled)}


def test_no_hedge_refuses_the_opposite_market_and_cancels_the_opposite_limit() -> None:
    s = session(no_hedge=True)
    cancels = _cancels(s)
    assert cancels.get("sell_mkt") == CANCEL_NO_HEDGE  # refused when placed: a buy is open
    assert cancels.get("sell_lim") == CANCEL_NO_HEDGE  # touched while the buy is open: withdrawn, not filled
    assert s.hedge_refused == 2
    sides = sorted(t.side for t in s.trades)
    assert sides == ["buy", "buy"]  # the same-side second buy is allowed; nothing on the sell side


def test_without_the_rule_both_sides_open() -> None:
    s = session(no_hedge=False)
    assert CANCEL_NO_HEDGE not in _cancels(s).values() and s.hedge_refused == 0
    assert sorted(t.side for t in s.trades) == ["buy", "buy", "sell", "sell"]


def test_setting_maps_to_the_parameter_and_is_live_overridable() -> None:
    assert store.session_stop_params({})["no_hedge"] is False
    assert store.session_stop_params({"no_hedge_enabled": True})["no_hedge"] is True
    assert "no_hedge" in LIVE_OVERRIDABLE and CANCEL_NO_HEDGE in CANCEL_REASONS_FA
