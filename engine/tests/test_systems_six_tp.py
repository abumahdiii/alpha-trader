"""Six take-profits (price_blocks v17, user 2026-12-24): 40/20/10/10/10/10 %, SL to the entry after TP1 only, edge
limit withdrawn at TP1, daily close; one live alert per entry instead of one per part. Fixtures only, no MT5."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import pandas as pd
import pytest

from alpha_engine.systems.live import Journal, LiveSystemRunner, ReplayFeed, run_replay
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.price_blocks.system import (EXIT_PLANS, LIVE_PRESET_SIX1, LIVE_PRESET_SIX2, SCHEMA,
                                                      WEIGHTS_40_20_10, _low_first_units)
from alpha_engine.systems.runner import load_inputs, run_system_backtest
from fixtures.system_bars import DAY, grid_blocks, random_walk_frames

SYSTEM = PriceBlocksSystem()
START = pd.Timestamp(f"{DAY} 01:00", tz="UTC")
END = pd.Timestamp(f"{DAY} 23:00", tz="UTC")
LEVELS = EXIT_PLANS["2_3.5_5_6.5_8_9.5"]


def _run(variant: str, seed: int = 7, **params: Any):
    return run_system_backtest(SYSTEM, "XAUUSD.x", START, END, inputs={"blocks": grid_blocks()}, variant=variant,
                               frames=random_walk_frames(seed=seed),
                               params={"initial_balance": 20000.0, "round_filter": False, **params})


def _entries(trades) -> dict[str, list]:
    out: dict[str, list] = defaultdict(list)
    for t in trades:
        out[t.meta["part_root"]].append(t)
    return out


@pytest.mark.parametrize("total, units", [(1, [1, 0, 0, 0, 0, 0]), (2, [1, 1, 0, 0, 0, 0]), (3, [1, 1, 1, 0, 0, 0]),
                                          (5, [2, 1, 1, 1, 0, 0]), (10, [4, 2, 1, 1, 1, 1]), (20, [8, 4, 2, 2, 2, 2])])
def test_small_volumes_leave_at_the_low_take_profits(total, units) -> None:
    assert _low_first_units(total, list(WEIGHTS_40_20_10)) == units
    assert all(sum(_low_first_units(n, list(WEIGHTS_40_20_10))) == n for n in range(1, 200))


def test_defaults_are_off_and_the_presets_are_named() -> None:
    d = SCHEMA.defaults()
    assert d["exit_be_first"] is False and d["day_close_min"] == 0
    for name, fa in ((LIVE_PRESET_SIX2, "کوهنورد"), (LIVE_PRESET_SIX1, "فاتح")):
        p, errors = SYSTEM.resolve_params(name)
        assert not errors and SYSTEM.preset_names_fa[name] == fa and name in SYSTEM.live_presets
        assert p["exit_be_first"] and p["day_close_min"] == 1305 and p["round_filter"] and not p["trail"]
    assert SYSTEM.resolve_params(LIVE_PRESET_SIX2)[0]["entry_ladder"] == "edge2"
    assert SYSTEM.resolve_params(LIVE_PRESET_SIX1)[0]["entry_ladder"] == "single"


@pytest.mark.parametrize("variant", [LIVE_PRESET_SIX2, LIVE_PRESET_SIX1])
def test_stop_moves_to_the_own_entry_after_tp1_only(variant) -> None:
    moved = tp1s = 0
    for seed in (1, 3, 7):
        for parts in _entries(_run(variant, seed).trades).values():
            first = next(t for t in parts if t.meta["split"] == "tp2")
            assert {float(t.meta["split"][2:]) for t in parts} == set(LEVELS[:len(parts)])  # low TPs first
            assert len({(t.entry_time, t.entry_price, t.initial_sl) for t in parts}) == 1
            for t in parts:
                if t.exit_reason == "TRAIL":
                    moved += 1
                    assert first.exit_reason == "TP" and t.exit_time > first.exit_time
                    assert t.sl == pytest.approx(t.entry_price, abs=0.006)  # never further than the entry
                if t.exit_reason == "SL":
                    assert first.exit_reason != "TP" or t.exit_time == first.exit_time
            tp1s += first.exit_reason == "TP"
    assert moved and tp1s


def test_two_entries_share_the_risk_two_to_one_and_the_limit_dies_with_tp1() -> None:
    both = 0
    for seed in (1, 3, 7):
        sig: dict[str, dict[int, list]] = defaultdict(lambda: defaultdict(list))
        for t in _run(LIVE_PRESET_SIX2, seed).trades:
            sig[t.meta["signal_id"]][t.meta["leg"]].append(t)
        for legs in sig.values():
            if len(legs) < 2:
                continue
            both += 1
            v1, v2 = (sum(t.volume for t in legs[k]) for k in (1, 2))
            assert v1 / v2 == pytest.approx(2.0, rel=0.25)
            hit = [t.exit_time for t in legs[1] if t.meta["split"] == "tp2" and t.exit_reason == "TP"]
            assert not hit or legs[2][0].entry_time <= hit[0]
    assert both


def test_day_close_flattens_and_blocks_new_entries() -> None:
    at = pd.Timestamp(f"{DAY} 12:00", tz="UTC")
    seen = 0
    for seed in (1, 3, 7):
        trades = _run(LIVE_PRESET_SIX2, seed, day_close_min=720).trades
        assert trades and all(t.entry_time < at and t.exit_time <= at for t in trades)
        closed = [t for t in trades if t.exit_reason == "DAY_CLOSE"]
        assert all(t.exit_time == at for t in closed)
        seen += len(closed)
    assert seen


class Recorder:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def notify(self, title: str, body: str, *, kind: str = "", **kw: Any) -> None:
        self.sent.append((kind, title, body))


def test_live_announces_an_entry_once_not_per_part(tmp_path) -> None:
    path = tmp_path / "b.csv"
    path.write_bytes(grid_blocks(low=3755.0))
    note = Recorder()
    runner = LiveSystemRunner(SYSTEM, preset=LIVE_PRESET_SIX2, symbol="XAUUSD.x",
                              inputs=load_inputs(SYSTEM, {"blocks": path}), day=START.date(), started_at=START,
                              journal=Journal(tmp_path / "j", "s1"), notifier=note, start_mode="now",
                              overrides={"initial_balance": 20000.0})
    run_replay(runner, ReplayFeed(random_walk_frames(), SYSTEM.decision_timeframe, START.date()))
    placed = [o for o, _ in runner.session.placed_log]
    roots = {o.meta["part_root"] for o in placed}
    orders = [b for k, _, b in note.sent if k == "order"]
    assert len(orders) == len(roots) < len(placed)
    assert any("این ورود 6 بخش دارد" in b for b in orders)
    entries = _entries(runner.session.trades)
    exits = {(r, t.exit_time, t.exit_reason) for r, ts in entries.items() for t in ts}
    assert sum(k == "exit" for k, _, _ in note.sent) == len(exits)


def test_a_stop_on_the_entry_bar_hits_every_part_of_the_entry() -> None:
    """Regression: the first part's stop on the entry bar used to withdraw the other MARKET parts, hiding their loss."""
    from fixtures.system_bars import grid_blocks as blocks

    hits = 0
    for seed in range(1, 9):
        res = run_system_backtest(SYSTEM, "XAUUSD.x", START, END, inputs={"blocks": blocks()}, variant=LIVE_PRESET_SIX1,
                                  frames=random_walk_frames(seed=seed),
                                  params={"initial_balance": 20000.0, "round_filter": False, "sl_buffer": 0.5,
                                          "max_open_risk_pct": 0.0})
        assert not res.notes["cancelled_orders"] or all(t.exit_reason != "SL" or t.exit_time != t.entry_time
                                                         for t in res.trades)
        for parts in _entries(res.trades).values():
            first = [t for t in parts if t.exit_reason == "SL" and t.exit_time == t.entry_time]
            if first:
                hits += 1
                assert len(first) == len(parts) >= 5
    assert hits
