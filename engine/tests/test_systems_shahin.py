"""Shahin v0.1 filters of the price-blocks system (v10, 2026-12-18): sweep, regime, daily signal cap, london_ny window.

All decided on CLOSED M15 bars only; all off by default (older presets unchanged)."""

from __future__ import annotations

import pandas as pd

from alpha_engine.systems.orders import PlaceOrder
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.price_blocks.system import (
    LIVE_PRESET_SHAHIN, SCHEMA, _new_signals, _shahin_context, session_allows,
)

DAY = pd.Timestamp("2026-12-16", tz="UTC")


class _Ctx:
    def __init__(self, bars: pd.DataFrame, now: pd.Timestamp) -> None:
        self._bars, self.now = bars, now

    def bars(self, _tf=None) -> pd.DataFrame:
        return self._bars


def _bars(path: list[tuple[float, float, float]], start: pd.Timestamp = DAY) -> pd.DataFrame:
    """M15 bars from (high, low, close) tuples, one per 15 minutes from ``start``."""
    return pd.DataFrame({"time": [start + pd.Timedelta(minutes=15 * i) for i in range(len(path))],
                         "high": [p[0] for p in path], "low": [p[1] for p in path], "close": [p[2] for p in path]})


ASIA = [(3802.0, 3798.0, 3800.0)] * 28  # 00:00-07:00 UTC: range 3798-3802


def _ctx(after: list[tuple[float, float, float]]) -> _Ctx:
    b = _bars(ASIA + after)
    return _Ctx(b, b["time"].iloc[-1] + pd.Timedelta(minutes=15))


def test_filters_off_by_default_and_on_in_the_preset() -> None:
    d = SCHEMA.defaults()
    assert d["sweep_filter"] is False and d["regime_filter"] is False and d["max_signals_per_day"] == 0
    assert d["session_filter"] == "all"
    preset = PriceBlocksSystem.variants[LIVE_PRESET_SHAHIN]
    assert preset["sweep_filter"] is True and preset["max_signals_per_day"] == 2
    assert preset["entry_ladder"] == "edge2" and not preset["daily_loss_limit"]
    assert LIVE_PRESET_SHAHIN in PriceBlocksSystem.live_presets
    assert PriceBlocksSystem.preset_names_fa[LIVE_PRESET_SHAHIN] == "شاهین"


def test_sweep_buy_needs_a_break_below_the_asian_low_and_a_close_back_above() -> None:
    p = {"sweep_filter": True}
    # broke 3798 (low 3795) and closed back at 3800 -> buy allowed; the high 3802 was not taken -> sell refused
    ok, sweep = _shahin_context(p, _ctx([(3801.0, 3795.0, 3800.0)]))
    assert ok and sweep == {True: True, False: False}
    # broke below but still closes below -> no buy yet
    _, sweep = _shahin_context(p, _ctx([(3799.0, 3795.0, 3796.0)]))
    assert sweep[True] is False
    # mirror: high taken (3805) and close back under 3802 -> sell allowed
    _, sweep = _shahin_context(p, _ctx([(3805.0, 3799.0, 3801.0)]))
    assert sweep == {True: False, False: True}


def test_sweep_refuses_both_sides_before_the_asian_range_is_complete() -> None:
    b = _bars(ASIA[:10])
    _, sweep = _shahin_context({"sweep_filter": True}, _Ctx(b, b["time"].iloc[-1] + pd.Timedelta(minutes=15)))
    assert sweep == {True: False, False: False}


def test_sweep_ignores_bars_of_the_previous_day() -> None:
    prev = _bars([(3900.0, 3700.0, 3800.0)] * 8, start=DAY - pd.Timedelta(hours=2))
    today = _bars(ASIA + [(3801.0, 3799.0, 3800.0)])
    b = pd.concat([prev, today], ignore_index=True)
    _, sweep = _shahin_context({"sweep_filter": True}, _Ctx(b, b["time"].iloc[-1] + pd.Timedelta(minutes=15)))
    assert sweep == {True: False, False: False}  # yesterday's 3700/3900 are not today's Asian range


def test_regime_refuses_a_quiet_market_after_a_big_move() -> None:
    p = {"regime_filter": True, "regime_atr_min": 9.2, "regime_range_max": 45.0}
    big_then_quiet = [(3850.0 - 6 * i, 3840.0 - 6 * i, 3842.0 - 6 * i) for i in range(8)] + \
                     [(3803.0, 3799.0, 3801.0)] * 8  # 4h range ~51 > 45, last 2h ATR ~4 < 9.2
    ok, _ = _shahin_context(p, _Ctx(_bars(big_then_quiet), DAY + pd.Timedelta(hours=4)))
    assert ok is False
    ok, _ = _shahin_context(p, _Ctx(_bars([(3803.0, 3799.0, 3801.0)] * 16), DAY + pd.Timedelta(hours=4)))
    assert ok is True  # quiet but no big move


def test_new_signals_counts_blocks_not_ladder_legs() -> None:
    def order(oid: str) -> PlaceOrder:
        return PlaceOrder(order_id=oid, kind="LIMIT", side="buy", price=3800.0, volume=0.01, sl=3795.0, tag="S1",
                          ref="r")
    acts = [order("S1-20261216-12-1"), order("S1-20261216-12-2"), order("S1-20261216-09+20261216-10-3")]
    assert _new_signals(acts) == 2


def test_london_ny_window() -> None:
    t = lambda hm: pd.Timestamp(f"2026-12-16 {hm}", tz="UTC")  # noqa: E731
    assert not session_allows("london_ny", t("06:45"))
    assert session_allows("london_ny", t("07:00")) and session_allows("london_ny", t("09:45"))
    assert not session_allows("london_ny", t("10:00")) and not session_allows("london_ny", t("12:45"))
    assert session_allows("london_ny", t("13:00")) and not session_allows("london_ny", t("16:30"))
