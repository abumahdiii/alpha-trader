"""Price-blocks inputs (parsing/merging), variants A-F and state-machine unit checks."""

from __future__ import annotations

import pandas as pd
import pytest

from alpha_engine.data.schema import Timeframe
from alpha_engine.systems.base import BarContext, LoadedInput, RunSpec
from alpha_engine.systems.orders import CancelOrder, PlaceOrder
from alpha_engine.systems.price_blocks import PriceBlocksSystem, load_block_set, merge_blocks, parse_blocks_csv
from alpha_engine.systems.runner import SystemRunError, run_system_backtest
from fixtures.system_bars import DAY, blocks_csv, flat, frames_from_m15

SYSTEM = PriceBlocksSystem()
START = pd.Timestamp(f"{DAY} 01:00", tz="UTC")
BLOCK = blocks_csv([("X", 3800.0, 3799.0, "blue")])


def run(segments, blocks=BLOCK, variant="Base"):
    frames = frames_from_m15(segments)
    end = START + pd.Timedelta(minutes=15 * len(segments))
    return run_system_backtest(SYSTEM, "XAUUSD.x", START, end, inputs={"blocks": blocks}, variant=variant,
                               frames=frames)


# ------------------------------------------------------------------------------------------- inputs

def test_parse_and_merge_touching_and_overlapping_blocks() -> None:
    data = blocks_csv([
        ("A", 3785.0, 3784.0, "none"), ("B", 3784.0, 3782.0, "red"),  # touching at 3784
        ("C", 3663.0, 3661.0, "blue"), ("D", 3661.0, 3660.0, "red"), ("E", 3662.5, 3662.0, "none"),  # chain
        ("F", 3700.0, 3699.0, "blue_red"),  # alone
        ("G", 3710.0, 3708.0, "blue"), ("H", 3709.0, 3707.5, "none"),  # overlap
    ])
    bs = load_block_set(data)
    by_id = {b.block_id: b for b in bs.blocks}
    assert set(by_id) == {"A+B", "C+D+E", "F", "G+H"}
    assert (by_id["A+B"].upper, by_id["A+B"].lower, by_id["A+B"].importance) == (3785.0, 3782.0, "red")
    assert (by_id["C+D+E"].upper, by_id["C+D+E"].lower, by_id["C+D+E"].importance) == (3663.0, 3660.0, "blue_red")
    assert by_id["F"].importance == "blue_red" and not by_id["F"].merged
    assert by_id["G+H"].lower == 3707.5 and by_id["G+H"].importance == "blue"
    assert len(bs.merges) == 3
    assert by_id["F"].expires_at == pd.Timestamp(f"{DAY} 23:59", tz="UTC") + pd.Timedelta(minutes=1)


def test_blocks_of_different_windows_are_not_merged() -> None:
    a = blocks_csv([("A", 3785.0, 3784.0, "none")], day="2026-12-01")
    b = blocks_csv([("B", 3784.0, 3782.0, "red")], day="2026-12-02")
    rows = parse_blocks_csv(a) + parse_blocks_csv(b)
    assert len(merge_blocks(rows)) == 2


@pytest.mark.parametrize("text, fragment", [
    ("block_id,valid_from,valid_to,upper\nA,2026-12-01 00:00,2026-12-01 23:59,1\n", "lower"),
    ("block_id,valid_from,valid_to,upper,lower\nA,2026-12-01 00:00,2026-12-01 23:59,1,2\n", "upper"),
    ("block_id,valid_from,valid_to,upper,lower,importance\nA,2026-12-01 00:00,2026-12-01 23:59,2,1,green\n", "importance"),
    ("block_id,valid_from,valid_to,upper,lower\nA,2026-12-01 00:00,2026-12-01 23:59,2,1\n"
     "A,2026-12-01 00:00,2026-12-01 23:59,4,3\n", "تکراری"),
])
def test_bad_csv_is_rejected_in_persian(text: str, fragment: str) -> None:
    with pytest.raises(ValueError, match=fragment):
        parse_blocks_csv(text.encode("utf-8"))


def test_real_csv_shape_parses_and_merges() -> None:
    data = ("block_id,valid_from,valid_to,upper,lower,importance\n"
            "20261130-03,2026-11-30 00:00,2026-11-30 23:59,3785.00,3784.00,none\n"
            "20261130-04,2026-11-30 00:00,2026-11-30 23:59,3784.00,3782.00,red\n"
            "20261201-01,2026-12-01 00:00,2026-12-01 23:59,3805.00,3804.00,blue_red\n").encode("utf-8")
    bs = load_block_set(data)
    assert [b.block_id for b in bs.blocks] == ["20261130-03+20261130-04", "20261201-01"]


# --------------------------------------------------------------------------------------- preflight

def test_sanity_check_aborts_when_blocks_are_far_from_price() -> None:
    far = blocks_csv([("X", 4140.0, 4139.0, "blue")])
    with pytest.raises(SystemRunError) as info:
        run([[flat(3805)], [flat(3806)]], blocks=far)
    text = "\n".join(info.value.messages_fa)
    assert DAY in text and "4139.00" in text and "3805.00" in text


def test_unknown_variant_is_rejected() -> None:
    with pytest.raises(SystemRunError, match="نسخه ناشناخته"):
        run([[flat(3805)]], variant="Z")


# ----------------------------------------------------------------------------------------- variants

def test_variant_a_manual_exit_at_2_50() -> None:
    result = run([
        [flat(3805)],
        [(3805, 3805, 3799.6, 3800.5), (3800.5, 3802.6, 3800.5, 3802.4)],
    ], variant="A")
    t = result.trades[0]
    assert t.exit_reason == "MANUAL" and t.exit_price == 3802.5 and t.tp == 3802.5 and t.sl == 3793.0
    assert t.net_pnl == pytest.approx(2.5 - 0.30 - 0.04)


REPEAT = [
    [flat(3805)],
    [(3805, 3805, 3799.6, 3800.5), (3800.5, 3807.2, 3800.5, 3807.0)],  # S1 #1 TP, close 3807 re-arms
    [(3807.0, 3807.0, 3799.7, 3800.2), (3800.2, 3807.1, 3800.2, 3807.0)],  # S1 #2 TP
]


def test_variant_b_one_s1_per_block() -> None:
    base = run(REPEAT)
    b = run(REPEAT, variant="B")
    assert [t.tag for t in base.trades] == ["S1", "S1"]
    assert [t.tag for t in b.trades] == ["S1"]
    assert b.notes["skipped_orders"].get("first_touch_only", 0) >= 1


LOSSES = [
    [flat(3805)],
    # S1 buy 3800 -> SL 3793; close 3792.5 = breakout down -> S2 sell limit 3799
    [(3805, 3805, 3799.8, 3800.2), (3800.2, 3800.2, 3792.5, 3792.5)],
    # S2 sell 3799 -> SL 3806 (2nd loss); close 3806.5 = breakout up
    [(3792.5, 3799.2, 3792.5, 3799.0), (3799.0, 3806.5, 3799.0, 3806.5)],
    # Base: S2 buy limit 3800 fills, open until the end of data
    [(3806.5, 3806.5, 3800.5, 3801.0), (3801.0, 3801.0, 3799.9, 3800.0)],
]


def test_variant_e_daily_loss_cap_stops_new_entries() -> None:
    base = run(LOSSES)
    e = run(LOSSES, variant="E")
    assert [(t.tag, t.exit_reason) for t in base.trades] == [("S1", "SL"), ("S2", "SL"), ("S2", "END_OF_DATA")]
    assert [(t.tag, t.exit_reason) for t in e.trades] == [("S1", "SL"), ("S2", "SL")]
    assert e.notes["halted_days"] == [DAY]
    assert base.notes["halted_days"] == []


def test_variant_f_combines_b_c_e() -> None:
    params, errors = SYSTEM.resolve_params("F")
    assert not errors
    assert params["first_touch_only"] and params["trend_filter"] and params["daily_loss_limit"]
    assert not params["structural_tp"] and params["manual_tp_distance"] == 0
    f = run(LOSSES, variant="F")
    assert [(t.tag, t.exit_reason) for t in f.trades] == [("S1", "SL"), ("S2", "SL")]  # E part
    f2 = run(REPEAT, variant="F")
    assert [t.tag for t in f2.trades] == ["S1"]  # B part


def test_variant_d_structural_take_profit() -> None:
    path = [[flat(3805)], [(3805, 3805, 3799.6, 3800.5), (3800.5, 3806.0, 3800.5, 3806.0)]]
    far = blocks_csv([("X", 3800.0, 3799.0, "blue"), ("W", 3812.0, 3811.0, "red")])
    result = run(path, blocks=far, variant="D")
    t = result.trades[0]
    assert t.tp == 3810.5 and t.sl == 3793.0  # 0.50 before W's lower edge 3811
    near = blocks_csv([("X", 3800.0, 3799.0, "blue"), ("W", 3805.0, 3804.0, "red")])
    refused = run([[flat(3802)], [(3802, 3802, 3799.6, 3800.5)]], blocks=near, variant="D")
    assert [t.ref for t in refused.trades if t.ref == "X"] == []  # 3.50 < SL 7.00 -> no trade
    assert refused.notes["skipped_orders"].get("structural_tp_S1", 0) >= 1
    alone = run([[flat(3805)], [(3805, 3805, 3799.6, 3800.5)]], variant="D")  # no block above
    assert alone.trades == [] and alone.orders_placed == 0


# ------------------------------------------------------------------------------- state-machine units

def _unit(blocks_rows, variant="Base"):
    data = blocks_csv(blocks_rows)
    loaded = {"blocks": LoadedInput(name="blocks", source="mem", sha256="0" * 64, size=len(data),
                                    value=load_block_set(data))}
    params, _ = SYSTEM.resolve_params(variant)
    run_spec = RunSpec(symbol="XAUUSD.x", start=START, end=START + pd.Timedelta(hours=5), variant=variant,
                       costs=SYSTEM.default_costs(params, None))
    return SYSTEM.new_state(params, loaded, run_spec)


def _ctx(minute: int, close: float) -> BarContext:
    t = START + pd.Timedelta(minutes=minute)
    return BarContext(now=t + pd.Timedelta(minutes=15), symbol="XAUUSD.x", decision_timeframe=Timeframe.M15,
                      index=minute // 15, bar={"time": t, "open": close, "high": close, "low": close, "close": close,
                                               "spread": 0}, pending=(), positions=(), frames={}, close_ns={})


def test_reverse_breakout_cancels_s2_and_registers_new_breakout() -> None:
    state = _unit([("X", 3800.0, 3799.0, "blue")])
    bs = state.by_id["X"]
    bs.side, bs.broken_dir, bs.s2_placed, bs.armed = "below", "down", True, False
    bs.pending_order, bs.pending_tag = "S2-X-1", "S2"
    actions = SYSTEM.on_bar_close(state, _ctx(0, 3803.0))
    assert actions[0] == CancelOrder("S2-X-1", "breakout")
    placed = [a for a in actions if isinstance(a, PlaceOrder)]
    assert len(placed) == 1 and placed[0].tag == "S2" and placed[0].side == "buy" and placed[0].price == 3800.0
    assert bs.broken_dir == "up" and state.breakout_log[-1]["direction"] == "up"


def test_variant_c_trend_filter_blocks_s1_against_two_breakouts() -> None:
    rows = [("X", 3800.0, 3799.0, "blue"), ("Y", 3790.0, 3789.0, "red"), ("Z", 3770.0, 3769.0, "none")]
    for variant, expect_cancel in (("C", True), ("Base", False)):
        state = _unit(rows, variant)
        for bid in ("X", "Y", "Z"):
            state.by_id[bid].side = "above"
        state.by_id["X"].armed = state.by_id["Y"].armed = False  # disarmed: no S1 order working on X/Y
        state.by_id["Z"].pending_order, state.by_id["Z"].pending_tag = "S1-Z-1", "S1"
        actions = SYSTEM.on_bar_close(state, _ctx(0, 3780.0))  # X and Y broken down in one close
        cancels = [a for a in actions if isinstance(a, CancelOrder)]
        assert (CancelOrder("S1-Z-1", "trend_filter") in cancels) is expect_cancel
        assert state.trend == "down"
        s2 = [a for a in actions if isinstance(a, PlaceOrder) and a.tag == "S2"]
        assert sorted(a.ref for a in s2) == ["X", "Y"]  # pullbacks are with the trend: allowed
        s1 = [a for a in actions if isinstance(a, PlaceOrder) and a.tag == "S1"]
        if expect_cancel:
            assert s1 == [] and state.skipped.get("trend_filter", 0) == 1  # Z buy (against down) refused
        else:
            assert s1 == []  # Base keeps the existing Z order
    # an opposite breakout ends the trend
    state = _unit(rows, "C")
    state.streak_dir, state.streak = "down", 2
    state.by_id["Z"].side = "below"
    SYSTEM.on_bar_close(state, _ctx(15, 3771.0))
    assert state.trend is None and state.streak_dir == "up"
