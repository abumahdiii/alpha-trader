"""Price blocks v8 (2026-12-11): no-confirmation entry ``entry_mode="pending"`` -- two limits (near edge + far
edge) with the Live3-R management, preset ``XAU-Blocks-Live3-NC`` (fixtures only, no MT5)."""

from __future__ import annotations

import datetime as dt

import pandas as pd
import pytest

from alpha_engine.systems.base import RunSpec
from alpha_engine.systems.execution import SystemSession
from alpha_engine.systems.live import LIVE_OVERRIDABLE, Journal, LiveSystemRunner, Snapshot, closed_frames
from alpha_engine.systems.orders import Cancelled, Filled, PlaceOrder, RTrail
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.runner import load_inputs
from alpha_engine.signals_ui import store
from fixtures.system_bars import DAY, blocks_csv, flat, frames_from_m15, grid_blocks, random_walk_frames

SYSTEM = PriceBlocksSystem()
BLOCK = blocks_csv([("X", 3800.0, 3799.0, "blue")])
START = pd.Timestamp(f"{DAY} 01:00", tz="UTC")
NC = "XAU-Blocks-Live3-NC"
BAL = {"initial_balance": 2500.0}


def session(segments, variant=NC, params=None, step=False) -> SystemSession:
    frames = frames_from_m15(segments)
    end = START + pd.Timedelta(minutes=15 * len(segments))
    p, errors = SYSTEM.resolve_params(variant, {**BAL, **(params or {})})
    assert not errors
    run_spec = RunSpec("XAUUSD.x", START, end, variant, SYSTEM.default_costs(p, None))
    s = SystemSession(SYSTEM, p, load_inputs(SYSTEM, {"blocks": BLOCK}), run_spec)
    if step:
        for k in range(1, len(segments) + 1):
            s.sync(frames, START + pd.Timedelta(minutes=15 * k))
    else:
        s.sync(frames, end)
    s.finish(frames, end)
    return s


def placed(s: SystemSession) -> list[PlaceOrder]:
    return [o for o, _ in s.placed_log]


def cancels(s: SystemSession) -> list[tuple[str, str]]:
    return [(e.order_id, e.reason) for e in s.events if isinstance(e, Cancelled) and e.reason != "end_of_data"]


def test_preset_params_and_live() -> None:
    p, _ = SYSTEM.resolve_params(NC)
    assert (p["entry_mode"], p["pending_arm"], p["pending_withdraw_extra"], p["pending_near_share"]) == (
        "pending", 3.0, 2.0, 0.4)
    assert (p["sizing"], p["trail"], p["use_tp"], p["sl_buffer"], p["s2_enabled"], p["invalidation_exit"]) == (
        "risk", True, False, 2.5, False, True)
    assert NC in SYSTEM.live_presets and SYSTEM.version == 10
    assert {"pending_arm", "pending_near_share"} <= set(LIVE_OVERRIDABLE)
    assert SYSTEM.resolve_params("NC-a4")[0]["pending_arm"] == 4.0
    assert SYSTEM.resolve_params("NC-s50")[0]["pending_near_share"] == 0.5


def test_two_limits_prices_stop_and_volumes() -> None:
    # close 3802 (2.00 above 3800 <= 3) -> buy limits 3800 + 3799, SL 3796.50; risk 50: 20/(3.5x100)=0.057 -> 0.05,
    # 30/(2.5x100) = 0.12
    legs = placed(session([[flat(3802)]]))
    assert [(o.kind, o.side, o.price, o.sl, o.volume, o.meta["leg"], o.meta["leg_at"]) for o in legs] == [
        ("LIMIT", "buy", 3800.0, 3796.5, 0.05, 1, "near"), ("LIMIT", "buy", 3799.0, 3796.5, 0.12, 2, "far")]
    assert legs[0].meta["signal_id"] == legs[1].meta["signal_id"] == legs[0].order_id
    assert all(o.trail == RTrail(tp_extend=False) and o.tp_r_multiple is None and o.tp is None for o in legs)
    assert legs[0].meta["entry_mode"] == "pending"


def test_sell_side_mirrors() -> None:
    legs = placed(session([[flat(3797)]]))
    assert [(o.side, o.price, o.sl) for o in legs] == [("sell", 3799.0, 3802.5), ("sell", 3800.0, 3802.5)]


def test_not_placed_while_too_far_then_placed_when_near() -> None:
    s = session([[flat(3805)], [flat(3804)], [flat(3802.5)]])
    legs = placed(s)
    assert len(legs) == 2 and {t for _, t in s.placed_log} == {START + pd.Timedelta(minutes=45)}


def test_setting_changes_distance_and_share() -> None:
    legs = placed(session([[flat(3805)]], params={"pending_arm": 5.0, "pending_near_share": 0.5}))
    # 25/(3.5x100) = 0.071 -> 0.07; 25/(2.5x100) = 0.10
    assert [(o.price, o.volume) for o in legs] == [(3800.0, 0.07), (3799.0, 0.1)]


def test_withdrawn_when_the_market_moves_away_unfilled() -> None:
    s = session([[flat(3802)], [flat(3804.9)], [flat(3805.2)], [flat(3806)]])
    ids = [o.order_id for o in placed(s)]
    assert cancels(s) == [(ids[0], "moved_away"), (ids[1], "moved_away")]  # at 3805.20 (> 3 + 2), not at 3804.90
    assert s.state.skipped["pending_moved_away"] == 1 and not s.trades
    assert not s.state.by_id["X"].busy


def test_withdrawn_signal_is_placed_again_when_price_returns() -> None:
    s = session([[flat(3802)], [flat(3806)], [flat(3802.5)]])
    assert len(placed(s)) == 4 and [r for _, r in cancels(s)] == ["moved_away", "moved_away"]


def test_not_withdrawn_once_a_leg_filled() -> None:
    s = session([[flat(3802)], [(3802.0, 3802.0, 3799.9, 3800.5), (3800.5, 3806.2, 3800.5, 3806.0)]],
                params={"trail": False})
    assert [e.order_id for e in s.events if isinstance(e, Filled)] == [placed(s)[0].order_id]
    assert not [r for _, r in cancels(s) if r == "moved_away"]


def test_leg_two_withdrawn_when_leg_one_exits() -> None:
    # leg 1 fills 3800 (R 3.50), +0.5R (3801.75) -> SL 3800, back to 3800 -> TRAIL; leg 2 (3799) never touched
    s = session([[flat(3802)], [(3802.0, 3802.0, 3799.95, 3800.5), (3800.5, 3802.0, 3800.4, 3801.9),
                                (3801.9, 3801.9, 3799.95, 3800.0)]])
    assert [t.exit_reason for t in s.trades] == ["TRAIL"]
    assert cancels(s) == [(placed(s)[1].order_id, "first_leg_done")]


def test_one_result_per_signal_when_both_legs_lose() -> None:
    # leg 1 fills 3800 in bar 1; bar 2 runs through 3799 AND the SL 3796.50: leg 1's stop is processed first, but
    # leg 2 is kept (price passed it) and fills in the same bar, then stops there too
    s = session([[flat(3802)], [(3802.0, 3802.0, 3799.5, 3799.8), (3799.8, 3799.8, 3796.0, 3796.2)]])
    assert sorted((t.entry_price, t.exit_reason) for t in s.trades) == [(3799.0, "SL"), (3800.0, "SL")]
    assert (s.state.day_losses, s.state.day_consecutive_losses) == (1, 1)


def test_risk_bounds_checked_on_leg_one() -> None:
    s = session([[flat(3802)]], params={"max_risk": 3.0})  # leg 1 risk 3.50
    assert not placed(s) and s.state.skipped["risk_out_of_range_S1"] == 1


def test_no_s2_after_a_breakout() -> None:
    # far-away close below the block (gap-down open) breaks it; pending mode never places a pullback
    s = session([[flat(3810)], [(3790.0, 3790.0, 3789.0, 3789.5)], [flat(3789.5)]])
    assert not placed(s) and s.state.by_id["X"].broken_dir is None and s.state.by_id["X"].side == "below"


def test_bar_by_bar_equals_one_batch() -> None:
    segs = [[flat(3802)], [flat(3806)], [flat(3802.5)], [(3802.5, 3802.6, 3799.5, 3801.0)],
            [(3801.0, 3804.5, 3800.8, 3804.0)], [(3804.0, 3804.1, 3799.0, 3799.4)], [flat(3803)]]
    a, b = session(segs), session(segs, step=True)
    assert [(t.entry_price, t.exit_price, t.exit_reason) for t in a.trades] == \
        [(t.entry_price, t.exit_price, t.exit_reason) for t in b.trades]
    assert [o.order_id for o in placed(a)] == [o.order_id for o in placed(b)]
    assert a.trades, "fixture must trade"


def test_old_modes_unchanged() -> None:
    base = placed(session([[flat(3802)]], variant="Base"))
    assert [(o.kind, o.price, o.volume, o.trail) for o in base] == [("LIMIT", 3800.0, 0.01, None)]


# ------------------------------------------------------------------------------------------ live runner

def _runner(tmp_path, notifier) -> LiveSystemRunner:
    journal = Journal(Journal.dir_for(tmp_path, SYSTEM.name, dt.date.fromisoformat(DAY), replay=True), "nc1",
                      fresh=True)
    return LiveSystemRunner(SYSTEM, preset=NC, symbol="XAUUSD.x", inputs=load_inputs(SYSTEM, {"blocks": grid_blocks()}),
                            day=dt.date.fromisoformat(DAY), started_at=pd.Timestamp(f"{DAY} 00:00", tz="UTC"),
                            journal=journal, notifier=notifier, replay=True,
                            overrides={"pending_arm": 3.0, "pending_near_share": 0.4})


class _Collect:
    def __init__(self) -> None:
        self.seen: list[tuple[str, str, str, tuple[str, str] | None]] = []

    def notify(self, title, body, *, kind, en=None, toast=None):  # noqa: ANN001
        self.seen.append((kind, body, en or "", toast))


def test_runner_stop_with_working_limits_asks_to_delete_them(tmp_path) -> None:
    frames = random_walk_frames(seed=7, start=f"{DAY} 00:00", minutes=24 * 60, vol=0.9)
    notifier = _Collect()
    runner = _runner(tmp_path, notifier)
    at = pd.Timestamp(f"{DAY} 00:00", tz="UTC")
    runner.warm_up(Snapshot(frames=closed_frames(frames, at), until=at, source="replay"))
    working = ()
    for minutes in range(15, 24 * 60, 15):
        t = at + pd.Timedelta(minutes=minutes)
        runner.step(Snapshot(frames=closed_frames(frames, t), until=t, bid=3800.0, ask=3800.3, tick_utc=t,
                             source="replay", fill_until=t))
        working = runner.session.pending_views()
        if working:
            break
    assert working, "fixture must leave a working limit"
    orders = [(k, toast) for k, _, _, toast in notifier.seen if k == "order"]
    assert orders and "دو Limit" in orders[0][1][1]  # one toast names both limits
    runner.summary(final=False)
    left = [(body, en) for k, body, en, _ in notifier.seen if k == "cancel" and en.startswith("STOPPED")]
    assert len(left) == 1
    body, en = left[0]
    assert all(f"{o.price:.2f}" in body for o in working) and all(ord(c) < 128 for c in en)


def test_runner_final_summary_has_no_delete_alert(tmp_path) -> None:
    runner = _runner(tmp_path, _Collect())
    runner.summary(final=True)
    assert not [a for a in runner.alerts if a.kind == "cancel"]


# --------------------------------------------------------------------------------------- page settings

def test_settings_validate_and_store(tmp_path) -> None:
    saved = store.write_ui_settings(tmp_path, SYSTEM.name, {"pending_arm": 4.0, "pending_near_pct": 50})
    assert (saved["pending_arm"], saved["pending_near_pct"]) == (4.0, 50)
    assert store.read_ui_settings(tmp_path, SYSTEM.name)["pending_arm"] == 4.0
    for bad in ({"pending_arm": 30}, {"pending_near_pct": 99}):
        with pytest.raises(store.StoreError):
            store.write_ui_settings(tmp_path, SYSTEM.name, bad)
    fresh = store.read_ui_settings(tmp_path / "other", SYSTEM.name)
    assert (fresh["pending_arm"], fresh["pending_near_pct"]) == (3.0, 40.0)


def test_every_live_preset_has_a_persian_name_and_hint() -> None:
    names, hints = SYSTEM.preset_names_fa, SYSTEM.preset_hints_fa
    assert set(names) == set(hints) == set(SYSTEM.live_presets)
    assert names[NC] == "کمین" and names["XAU-Blocks-Live3-E2"] == "حرفه‌ای"
    assert len(set(names.values())) == len(names) and all(hints.values())
