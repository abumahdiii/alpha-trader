"""Mixed style (price_blocks v11, user 2026-12-18): every order is split into a quick part with a fixed TP and the rest
with the strategy's own trail. Off by default; on in the XAU-Blocks-Mix preset."""

from __future__ import annotations

import pandas as pd
import pytest

from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.price_blocks.system import LIVE_PRESET_MIX, SCHEMA
from alpha_engine.systems.runner import run_system_backtest
from fixtures.system_bars import DAY, grid_blocks, random_walk_frames

SYSTEM = PriceBlocksSystem()
START = pd.Timestamp(f"{DAY} 01:00", tz="UTC")
END = pd.Timestamp(f"{DAY} 21:00", tz="UTC")


def _run(**params):
    return run_system_backtest(SYSTEM, "XAUUSD.x", START, END, inputs={"blocks": grid_blocks()},
                               variant="XAU-Blocks-Live3-R", frames=random_walk_frames(),
                               params={"initial_balance": 5000.0, **params})


def test_off_by_default_and_on_in_the_preset() -> None:
    d = SCHEMA.defaults()
    assert d["split_enabled"] is False and d["split_quick_share"] == 0.5 and d["split_quick_rr"] == 1.0
    preset = SYSTEM.variants[LIVE_PRESET_MIX]
    assert preset["split_enabled"] is True and preset["split_quick_rr"] == 1.5 and preset["trail"] is True
    assert LIVE_PRESET_MIX in SYSTEM.live_presets and SYSTEM.preset_names_fa[LIVE_PRESET_MIX] == "ترکیبی"
    # v2 (2026-12-22): + the round-number filter; the Mix before it stays as the comparison variant Mix-1
    assert preset["round_filter"] is True and preset["round_step"] == 10.0 and preset["round_min_dist"] == 2.0
    old = SYSTEM.variants["XAU-Blocks-Mix-1"]
    assert not old.get("round_filter") and old["split_enabled"] is True and old["split_quick_rr"] == 1.5
    assert "XAU-Blocks-Mix-1" not in SYSTEM.live_presets


def test_every_signal_gets_a_quick_twin_with_the_same_entry_and_sl() -> None:
    base, mix = _run(), _run(split_enabled=True)
    assert base.trades and len(mix.trades) > len(base.trades)
    quick = [t for t in mix.trades if t.meta.get("split") == "quick"]
    trail = {(t.entry_time, t.side, t.initial_sl): t for t in mix.trades if t.meta.get("split") == "trail"}
    assert quick
    for q in quick:
        main = trail.get((q.entry_time, q.side, q.initial_sl))
        assert main is not None, q.order_id  # same entry bar, side and SL as its trail part
        assert abs(q.volume - main.volume) < 0.011  # 50/50 (odd volumes: the trail part keeps the extra lot)
        assert q.exit_reason != "TRAIL"  # the quick part has no trail


def test_too_small_volume_is_not_split() -> None:
    mix = _run(split_enabled=True, initial_balance=100.0)  # 0.01-lot orders: both parts would be < 0.01
    assert all(t.meta.get("split") is None for t in mix.trades)


def test_v12_options_are_off_by_default_and_change_the_quick_part() -> None:
    d = SCHEMA.defaults()
    assert d["split_quick_trail"] is False and d["split_free_block"] is False
    assert not SYSTEM.variants[LIVE_PRESET_MIX].get("split_quick_trail")
    trailed = _run(split_enabled=True, split_quick_trail=True)
    quick = [t for t in trailed.trades if t.meta.get("split") == "quick"]
    assert quick and all(t.exit_reason in ("TP", "TRAIL", "SL", "INVALIDATED", "END_OF_DATA") for t in quick)
    free = _run(split_enabled=True, split_free_block=True)
    assert len({t.entry_time for t in free.trades}) >= len({t.entry_time for t in _run(split_enabled=True).trades})


@pytest.mark.parametrize("params", [{"split_enabled": True}, {"exit_plan": "1.5_3", "exit_fixed_sl": True}])
def test_a_stop_on_the_entry_bar_counts_the_loss_of_every_part(params) -> None:
    """v18 regression: the main part's stop on the entry bar withdrew the still unfilled twin, so half of the loss was
    missing. Every split signal must have the volume it was placed with."""
    hits = 0
    for seed in range(1, 9):
        res = run_system_backtest(SYSTEM, "XAUUSD.x", START, END, inputs={"blocks": grid_blocks()},
                                  variant="XAU-Blocks-Live3-R", frames=random_walk_frames(seed=seed),
                                  params={"initial_balance": 10000.0, "sl_buffer": 0.5, "max_open_risk_pct": 0.0, **params})
        groups: dict = {}
        for t in res.trades:
            groups.setdefault(t.meta["signal_id"], []).append(t)
        for g in groups.values():
            if any(t.exit_reason == "SL" and t.exit_time == t.entry_time for t in g):
                hits += 1
                assert len(g) == 2 and all(t.exit_reason == "SL" and t.net_pnl < 0 for t in g)
    assert hits
