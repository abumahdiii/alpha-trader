"""Multi-part exits (price_blocks v13, roadmap E1 / ideas I7-I8): parts with the same entry and SL, each closing at
its own R level; optional runner without TP; optional fixed SL (no R-step trail). Off by default."""

from __future__ import annotations

import pandas as pd

from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.price_blocks.system import EXIT_PLANS, SCHEMA, _part_units
from alpha_engine.systems.runner import run_system_backtest
from fixtures.system_bars import DAY, grid_blocks, random_walk_frames

SYSTEM = PriceBlocksSystem()
START = pd.Timestamp(f"{DAY} 01:00", tz="UTC")
END = pd.Timestamp(f"{DAY} 21:00", tz="UTC")


def _run(**params):
    return run_system_backtest(SYSTEM, "XAUUSD.x", START, END, inputs={"blocks": grid_blocks()},
                               variant="XAU-Blocks-Live3-R", frames=random_walk_frames(),
                               params={"initial_balance": 10000.0, **params})


def test_defaults_are_off_and_plans_are_listed() -> None:
    d = SCHEMA.defaults()
    assert d["exit_plan"] == "off" and d["exit_weights"] == "equal"
    assert d["exit_runner"] is False and d["exit_fixed_sl"] is False
    assert EXIT_PLANS["1_2_3"] == (1.0, 2.0, 3.0)


def test_part_units_largest_remainder() -> None:
    assert _part_units(4, [1, 1, 1, 1]) == [1, 1, 1, 1]
    assert _part_units(5, [1, 1]) in ([3, 2], [2, 3]) and sum(_part_units(5, [1, 1])) == 5
    assert _part_units(2, [1, 1, 1]).count(0) == 1  # too small: one part dropped
    assert _part_units(10, [3, 2, 1]) == [5, 3, 2]


def test_parts_share_entry_and_sl_and_close_at_their_level() -> None:
    res = _run(exit_plan="1_2", exit_runner=True, exit_fixed_sl=True)
    parts = [t for t in res.trades if t.meta.get("split")]
    assert parts and {t.meta["split"] for t in parts} <= {"tp1", "tp2", "runner"}
    groups: dict = {}
    for t in parts:
        groups.setdefault((t.entry_time, t.side, t.initial_sl), []).append(t)
    assert any(len(g) == 3 for g in groups.values())
    for t in parts:
        assert t.exit_reason != "TRAIL"  # fixed SL: no R-step exits
        if t.exit_reason == "TP":
            r = float(t.meta["split"][2:])
            assert abs((t.r_multiple or 0) - r) < 0.15, (t.meta["split"], t.r_multiple)


def test_off_is_unchanged() -> None:
    a, b = _run(), _run(exit_plan="off")
    assert [(t.entry_time, t.net_pnl) for t in a.trades] == [(t.entry_time, t.net_pnl) for t in b.trades]
