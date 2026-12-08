"""Execution core + price-blocks Base scenarios on hand-made M1/M15 fixtures (no MT5)."""

from __future__ import annotations

import pandas as pd
import pytest

from alpha_engine.systems.execution import SystemSession
from alpha_engine.systems.orders import Cancelled, ExecutionCosts, Expired
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.runner import load_inputs, run_system_backtest
from alpha_engine.systems.base import RunSpec
from fixtures.system_bars import DAY, blocks_csv, flat, frames_from_m15

SYSTEM = PriceBlocksSystem()
BLOCK = blocks_csv([("X", 3800.0, 3799.0, "blue")])
START = pd.Timestamp(f"{DAY} 01:00", tz="UTC")


def run(segments, blocks=BLOCK, variant="Base", spread=0, end=None):
    frames = frames_from_m15(segments, spread=spread)
    end = end or START + pd.Timedelta(minutes=15 * len(segments))
    return run_system_backtest(SYSTEM, "XAUUSD.x", START, end, inputs={"blocks": blocks}, variant=variant,
                               frames=frames)


def session_for(segments, blocks=BLOCK, variant="Base"):
    frames = frames_from_m15(segments)
    end = START + pd.Timedelta(minutes=15 * len(segments))
    params, _ = SYSTEM.resolve_params(variant)
    inputs = load_inputs(SYSTEM, {"blocks": blocks})
    run_spec = RunSpec(symbol="XAUUSD.x", start=START, end=end, variant=variant,
                       costs=SYSTEM.default_costs(params, None))
    session = SystemSession(SYSTEM, params, inputs, run_spec)
    session.sync(frames, end)
    return session, frames, end


# --------------------------------------------------------------------------------------- cost model

def test_cost_model_worked_example() -> None:
    costs = ExecutionCosts()  # contract 100, fallback 0.30, 0.04 per 0.01 lot
    assert costs.spread_price(0) == (0.30, "fallback")
    assert costs.spread_price(32) == pytest.approx((0.32, "data"))
    gross, spread, comm, net = costs.pnl("buy", 3782.00, 3789.00, 0.01, 0.30)
    assert (gross, spread, comm) == pytest.approx((7.00, 0.30, 0.04))
    assert net == pytest.approx(6.66)
    assert costs.pnl("sell", 3800.0, 3807.0, 0.01, 0.32)[3] == pytest.approx(-7.36)


# ------------------------------------------------------------------------------------------ S1 basics

def test_s1_take_profit_nets_6_66() -> None:
    result = run([
        [flat(3805)],  # close above -> buy limit 3800 placed
        [(3805, 3805, 3800.8, 3801.5), (3801.5, 3801.5, 3799.6, 3800.5), (3800.5, 3807.2, 3800.5, 3807.0)],
    ])
    first = result.trades[0]
    assert (first.tag, first.ref, first.side) == ("S1", "X", "buy")
    assert first.entry_price == 3800.0 and first.sl == 3793.0 and first.tp == 3807.0
    assert first.entry_time == START + pd.Timedelta(minutes=16)
    assert first.exit_reason == "TP" and first.exit_price == 3807.0 and not first.ambiguous
    assert first.gross_pnl == pytest.approx(7.0)
    assert first.net_pnl == pytest.approx(6.66)
    assert first.activated_at == START + pd.Timedelta(minutes=15)  # low 3801.5 is within 1.00 of 3800
    assert first.spread_source == "fallback"


def test_bar_spread_column_is_used_when_present() -> None:
    result = run([
        [flat(3805)],
        [(3805, 3805, 3799.6, 3800.5), (3800.5, 3807.2, 3800.5, 3807.0)],
    ], spread=32)
    assert result.trades[0].net_pnl == pytest.approx(7.0 - 0.32 - 0.04)
    assert result.trades[0].spread_source == "data"


def test_sl_and_tp_in_one_bar_is_sl_first_and_ambiguous() -> None:
    result = run([
        [flat(3805)],
        [(3805, 3805, 3799.6, 3800.5), (3800.5, 3808.0, 3792.0, 3800.0)],
    ])
    t = result.trades[0]
    assert t.exit_reason == "SL" and t.exit_price == 3793.0 and t.ambiguous
    assert t.net_pnl == pytest.approx(-7.34)
    assert result.ambiguous_count >= 1


def test_gap_through_limit_fills_at_open_and_levels_follow_the_fill() -> None:
    result = run([
        [flat(3805)],
        [(3798.0, 3799.0, 3797.5, 3798.5), (3798.5, 3805.3, 3798.5, 3805.2)],
    ])
    t = result.trades[0]
    assert t.entry_price == 3798.0 and t.gap_fill
    assert (t.sl, t.tp) == (3791.0, 3805.0)
    assert t.exit_reason == "TP" and t.exit_price == 3805.0


def test_entry_bar_checks_only_the_stop() -> None:
    # entry bar reaches the TP (3807) but it is ignored on that bar; the stop on the entry bar is taken
    tp_ignored = run([
        [flat(3805)],
        [(3801.0, 3808.0, 3799.5, 3806.0), (3806.0, 3806.5, 3805.0, 3806.0), (3806.0, 3807.1, 3805.5, 3807.0)],
    ])
    t = tp_ignored.trades[0]
    assert t.entry_time == START + pd.Timedelta(minutes=15)
    assert t.exit_time == START + pd.Timedelta(minutes=17) and t.exit_reason == "TP" and not t.ambiguous

    sl_on_entry = run([
        [flat(3805)],
        [(3802.0, 3802.0, 3792.0, 3795.0)],
    ])
    t = sl_on_entry.trades[0]
    assert t.entry_time == t.exit_time and t.exit_reason == "SL" and t.ambiguous and t.exit_price == 3793.0


def test_gap_through_stop_exits_at_open() -> None:
    result = run([
        [flat(3805)],
        [(3805, 3805, 3799.6, 3800.5), (3790.0, 3791.0, 3789.0, 3790.5)],
    ])
    t = result.trades[0]
    assert t.exit_reason == "SL" and t.exit_price == 3790.0 and not t.ambiguous


def test_end_of_data_closes_at_last_close() -> None:
    result = run([
        [flat(3805)],
        [(3805, 3805, 3799.6, 3800.5), (3800.5, 3802.0, 3800.0, 3801.7)],
    ])
    t = result.trades[-1]
    assert t.exit_reason == "END_OF_DATA" and t.exit_price == 3801.7
    assert t.exit_time == START + pd.Timedelta(minutes=29)


# ------------------------------------------------------------------------------------------ rearm

def test_rearm_needs_a_close_away_from_the_edge() -> None:
    segments = [
        [flat(3805)],
        [(3805, 3805, 3799.6, 3800.5), (3800.5, 3807.2, 3800.5, 3807.0), (3807.0, 3807.0, 3800.5, 3800.5)],
    ]
    session, frames, _ = session_for(segments)
    bs = session.state.by_id["X"]
    assert len(session.trades) == 1 and not bs.armed  # closed 0.50 above the edge: not re-armed
    assert session.pending_views() == ()

    session2, _, _ = session_for(segments + [[flat(3801.2)]])
    bs2 = session2.state.by_id["X"]
    assert bs2.armed  # 1.20 >= 1.00 away -> armed, new S1 working
    assert [o.tag for o in session2.pending_views()] == ["S1"]


# --------------------------------------------------------------------------------------- breakouts / S2

def test_breakout_with_open_trade_defers_s2_until_close() -> None:
    result = run([
        [flat(3805)],
        # buy filled at 3800, M15 closes 3796 (< lower 3799): breakout down while the trade is open
        [(3805, 3805, 3799.6, 3799.8), (3799.8, 3799.8, 3796.0, 3796.0)],
        # the S1 stop (3793) is hit; close 3794 -> S2 sell limit at 3799 now
        [(3796.0, 3796.0, 3792.8, 3794.0)],
        # pullback to 3799 fills the S2 sell, then the TP 3792
        [(3794.0, 3799.3, 3794.0, 3799.0), (3799.0, 3799.0, 3791.5, 3792.0)],
    ])
    tags = [(t.tag, t.side, t.exit_reason) for t in result.trades]
    assert tags == [("S1", "buy", "SL"), ("S2", "sell", "TP")]
    s2 = result.trades[1]
    assert s2.entry_price == 3799.0 and (s2.sl, s2.tp) == (3806.0, 3792.0)
    assert s2.placed_at == START + pd.Timedelta(minutes=45)  # only after the S1 trade closed


def test_clean_breakout_places_s2_from_next_bar() -> None:
    result = run([
        [flat(3805)],
        [(3805, 3805, 3799.6, 3800.5), (3800.5, 3807.2, 3800.5, 3807.0), (3807.0, 3807.0, 3800.5, 3800.5)],
        [(3800.5, 3800.5, 3797.0, 3797.0)],  # disarmed block broken down: S2 sell limit at 3799
        [(3797.0, 3799.1, 3797.0, 3798.8), (3798.8, 3798.8, 3791.8, 3791.9)],
    ])
    assert [(t.tag, t.exit_reason) for t in result.trades] == [("S1", "TP"), ("S2", "TP")]
    assert result.trades[1].placed_at == START + pd.Timedelta(minutes=45)
    assert result.notes["breakouts_down"] == 1


def test_valid_to_cancels_pending_but_open_trade_continues() -> None:
    blocks = blocks_csv([("X", 3800.0, 3799.0, "blue"), ("Y", 3820.0, 3819.0, "red")], valid_to="01:44")
    session, frames, end = session_for([
        [flat(3805)],
        [(3805, 3805, 3799.6, 3800.5)],
        [flat(3801)],
        [flat(3802), (3802, 3807.3, 3802, 3807.0)],  # 01:45-02:00: after expiry the trade still runs to TP
    ], blocks=blocks)
    session.finish(frames, end)
    expired = [e for e in session.events if isinstance(e, Expired)]
    assert {e.ref for e in expired} >= {"Y"}
    assert all(e.time == pd.Timestamp(f"{DAY} 01:45", tz="UTC") for e in expired)
    trade = session.trades[0]
    assert trade.ref == "X" and trade.exit_reason == "TP" and trade.exit_time > pd.Timestamp(f"{DAY} 01:45", tz="UTC")


def test_block_inside_at_start_waits_for_first_close_outside() -> None:
    session, _, _ = session_for([[flat(3799.5)], [flat(3799.6)]])
    assert session.state.by_id["X"].side is None and session.orders_placed == 0
    session2, _, _ = session_for([[flat(3799.5)], [flat(3803.0)]])
    assert session2.state.by_id["X"].side == "above" and session2.orders_placed == 1


def test_end_of_data_cancels_working_orders() -> None:
    session, frames, end = session_for([[flat(3805)]])
    session.finish(frames, end)
    assert any(isinstance(e, Cancelled) and e.reason == "end_of_data" for e in session.events)
    assert session.pending_views() == ()
