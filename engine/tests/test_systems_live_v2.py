"""Live v2 (2026-12-09): early exit on a failed scenario, open-risk budget, minute updates, live overrides and the
signals-UI settings / manual-exit tracking (fixtures only, no MT5)."""

from __future__ import annotations

import datetime as dt

import pandas as pd
import pytest

from alpha_engine.data.schema import Timeframe
from alpha_engine.systems.account import CANCEL_RISK_BUDGET, AccountConfig
from alpha_engine.systems.base import RunSpec
from alpha_engine.systems.execution import SystemSession
from alpha_engine.systems.live import (
    Journal,
    LiveRefused,
    LiveSystemRunner,
    Snapshot,
    closed_frames,
    floor_to,
    next_poll_time,
)
from alpha_engine.systems.orders import EXIT_INVALIDATED, Cancelled
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.runner import load_inputs, run_system_backtest
from alpha_engine.signals_ui import store
from fixtures.system_bars import DAY, blocks_csv, flat, frames_from_m15, grid_blocks, random_walk_frames

SYSTEM = PriceBlocksSystem()
BLOCK = blocks_csv([("X", 3800.0, 3799.0, "blue")])
START = pd.Timestamp(f"{DAY} 01:00", tz="UTC")
LIVE2 = "XAU-Blocks-Live2"

# side above -> confirmation bar (touches 3800, closes 3801 >= 3800.5) -> market buy filled at 3801.0, SL 3796.5;
# that bar closes at 3798.0 below the block (breakout down, SL not touched) -> close at the next M1 open 3798.2
INVALIDATION = [
    [flat(3805)],
    [(3805.0, 3805.0, 3799.8, 3801.0)],
    [(3801.0, 3801.5, 3797.2, 3798.0)],
    [(3798.2, 3799.0, 3798.0, 3798.5), (3798.5, 3798.6, 3798.4, 3798.5)],
]


def run(segments, variant, params=None, blocks=BLOCK):
    frames = frames_from_m15(segments)
    end = START + pd.Timedelta(minutes=15 * len(segments))
    return run_system_backtest(SYSTEM, "XAUUSD.x", START, end, inputs={"blocks": blocks}, variant=variant,
                               params=params, frames=frames)


# ---------------------------------------------------------------------------------- invalidation exit

def test_breakout_against_the_position_closes_it_at_the_next_open() -> None:
    result = run(INVALIDATION, "Live1-X")
    t = result.trades[0]
    assert (t.side, t.entry_price, t.sl) == ("buy", 3801.0, 3796.5)
    assert t.exit_reason == EXIT_INVALIDATED and t.exit_price == 3798.2
    assert t.exit_time == START + pd.Timedelta(minutes=45) and not t.ambiguous
    assert t.net_pnl == pytest.approx((3798.2 - 3801.0) - 0.30 - 0.04)


def test_without_the_rule_the_position_keeps_running() -> None:
    result = run(INVALIDATION, "XAU-Blocks-Live1")
    t = result.trades[0]
    assert t.exit_reason == "END_OF_DATA"


def test_live2_equals_live1_plus_the_rule_and_a_10_pct_budget() -> None:
    p1, _ = SYSTEM.resolve_params("XAU-Blocks-Live1")
    p2, _ = SYSTEM.resolve_params(LIVE2)
    assert {k for k in p1 if p1[k] != p2[k]} == {"invalidation_exit", "max_open_risk_pct"}
    assert p2["invalidation_exit"] is True and p2["max_open_risk_pct"] == 10.0
    assert LIVE2 in SYSTEM.live_presets and SYSTEM.version == 12


# ------------------------------------------------------------------------------------- risk budget

def test_risk_budget_worked_example() -> None:
    cfg = AccountConfig(initial_balance=1000.0, max_open_risk_pct=10.0)
    assert cfg.risk_budget(1000.0) == pytest.approx(100.0)
    assert AccountConfig().risk_budget(1000.0) is None


def test_order_over_the_budget_is_refused() -> None:
    # estimated risk = (3801.0 close - 3796.5 SL) x 100 x 0.01 = 4.50 USD; budget 0.4 % of 1000 = 4.00 USD
    refused = run(INVALIDATION, LIVE2, params={"max_open_risk_pct": 0.4})
    assert refused.trades == []
    allowed = run(INVALIDATION, LIVE2, params={"max_open_risk_pct": 0.5})
    assert len(allowed.trades) == 1 and allowed.trades[0].exit_reason == EXIT_INVALIDATED


def test_budget_refusal_is_a_cancelled_event_and_counts() -> None:
    frames = frames_from_m15(INVALIDATION)
    end = START + pd.Timedelta(minutes=60)
    params, errors = SYSTEM.resolve_params(LIVE2, {"max_open_risk_pct": 0.4})
    assert not errors
    session = SystemSession(SYSTEM, params, load_inputs(SYSTEM, {"blocks": BLOCK}),
                            RunSpec(symbol="XAUUSD.x", start=START, end=end, variant=LIVE2,
                                    costs=SYSTEM.default_costs(params, None)))
    session.sync(frames, end)
    assert session.risk_refused == 1
    assert [e.reason for e in session.events if isinstance(e, Cancelled)] == [CANCEL_RISK_BUDGET]
    # the last bar confirms a sell (SL 3802.5, risk 4.00 <= 4.00): accepted and still working at the end
    assert session.risk_budget_usd() == pytest.approx(4.0) and session.open_risk_usd() == pytest.approx(4.0)


# ---------------------------------------------------------------------------------- minute updates

@pytest.mark.parametrize("variant", ["XAU-Blocks-Live1", LIVE2, "Base"])
def test_minute_by_minute_advance_equals_the_batch(variant: str) -> None:
    frames = random_walk_frames(seed=11, start=f"{DAY} 00:00", minutes=10 * 60, vol=0.9)
    blocks = grid_blocks()
    start = pd.Timestamp(f"{DAY} 00:00", tz="UTC")
    end = start + pd.Timedelta(hours=10)
    batch = run_system_backtest(SYSTEM, "XAUUSD.x", start, end, inputs={"blocks": blocks}, variant=variant,
                                frames=frames)
    params, _ = SYSTEM.resolve_params(variant)
    session = SystemSession(SYSTEM, params, load_inputs(SYSTEM, {"blocks": blocks}),
                            RunSpec(symbol="XAUUSD.x", start=start, end=end, variant=variant,
                                    costs=SYSTEM.default_costs(params, None)))
    t = start
    while t <= end:
        known = closed_frames(frames, t)
        session.sync(known, floor_to(t, Timeframe.M15))
        session.advance(known, t)
        t += pd.Timedelta(minutes=1)
    session.finish(frames, end)
    assert batch.trades and session.trades == batch.trades


def test_advance_never_runs_past_the_next_decision() -> None:
    frames = frames_from_m15(INVALIDATION)
    end = START + pd.Timedelta(minutes=60)
    params, _ = SYSTEM.resolve_params("Live1-X")
    session = SystemSession(SYSTEM, params, load_inputs(SYSTEM, {"blocks": BLOCK}),
                            RunSpec(symbol="XAUUSD.x", start=START, end=end, variant="Live1-X",
                                    costs=SYSTEM.default_costs(params, None)))
    # the M15 decision of 01:00-01:15 was not synced: only that bar's own 15 minutes may be processed
    assert session.advance(frames, end) == 15
    assert session.advance(frames, end) == 0
    assert session.decision_bars == 0


def test_poll_schedule_every_minute_with_m15_retries() -> None:
    b = pd.Timestamp(f"{DAY} 10:15", tz="UTC")
    m15, m1 = Timeframe.M15, Timeframe.M1
    assert next_poll_time(b + pd.Timedelta(seconds=6), b - m15.delta, m15, m1) == b + pd.Timedelta(seconds=20)
    assert next_poll_time(b + pd.Timedelta(seconds=30), b, m15, m1) == b + pd.Timedelta(minutes=1, seconds=5)
    assert next_poll_time(b + pd.Timedelta(minutes=14, seconds=10), b, m15, m1) == b + pd.Timedelta(minutes=15,
                                                                                                    seconds=5)


# ------------------------------------------------------------------------------- live runner extras

def _runner(tmp_path, overrides=None):
    frames = random_walk_frames(seed=7, start=f"{DAY} 00:00", minutes=24 * 60, vol=0.9)
    journal = Journal(Journal.dir_for(tmp_path, SYSTEM.name, dt.date.fromisoformat(DAY), replay=True), "t1",
                      fresh=True)

    class Quiet:
        def notify(self, title, body, *, kind, en=None):  # noqa: ANN001
            self.last = en

    runner = LiveSystemRunner(SYSTEM, preset=LIVE2, symbol="XAUUSD.x",
                              inputs=load_inputs(SYSTEM, {"blocks": grid_blocks()}), day=dt.date.fromisoformat(DAY),
                              started_at=pd.Timestamp(f"{DAY} 00:00", tz="UTC"), journal=journal, notifier=Quiet(),
                              replay=True, overrides=overrides)
    return runner, frames


def test_live_overrides_set_balance_and_budget_only(tmp_path) -> None:
    runner, _ = _runner(tmp_path, {"initial_balance": 250.0, "max_open_risk_pct": 4.0})
    assert runner.params["initial_balance"] == 250.0 and runner.params["max_open_risk_pct"] == 4.0
    assert runner.session.risk_budget_usd() == pytest.approx(10.0)
    with pytest.raises(LiveRefused):
        _runner(tmp_path, {"rr": 5.0})


def test_market_view_and_english_console_line(tmp_path) -> None:
    runner, frames = _runner(tmp_path)
    at = pd.Timestamp(f"{DAY} 00:00", tz="UTC")
    runner.warm_up(Snapshot(frames=closed_frames(frames, at), until=at, source="replay"))
    assert runner.notifier.last.startswith("START price_blocks/XAU-Blocks-Live2")
    for minutes in range(15, 6 * 60, 15):
        t = at + pd.Timedelta(minutes=minutes)
        runner.step(Snapshot(frames=closed_frames(frames, t), until=t, bid=3800.0, ask=3800.3, tick_utc=t,
                             source="replay", fill_until=t))
    view = runner.market_view()
    assert view["bid"] == 3800.0 and view["risk_budget_usd"] == pytest.approx(runner.session.balance * 0.10, abs=0.01)
    assert view["open_risk_usd"] <= view["risk_budget_usd"] + 1e-9
    for p in view["positions"]:
        assert {"floating_usd", "to_sl", "to_tp", "action"} <= set(p)
    assert all(ord(c) < 128 for c in runner.notifier.last)  # console lines are English/ASCII


# ----------------------------------------------------------------------------------- UI store

def test_ui_settings_roundtrip_and_validation(tmp_path) -> None:
    assert store.read_ui_settings(tmp_path, "price_blocks")["max_open_risk_pct"] == 10.0
    saved = store.write_ui_settings(tmp_path, "price_blocks", {"initial_balance": 500, "max_open_risk_pct": 3,
                                                               "preset": LIVE2})
    assert saved["initial_balance"] == 500.0 and store.read_ui_settings(tmp_path, "price_blocks")["preset"] == LIVE2
    with pytest.raises(store.StoreError):
        store.write_ui_settings(tmp_path, "price_blocks", {"max_open_risk_pct": 150})


def test_manual_exit_tracking_computes_pnl(tmp_path) -> None:
    day = dt.date.fromisoformat(DAY)
    journal = Journal(Journal.dir_for(tmp_path, "price_blocks", day, replay=False), "120000")
    journal.suggestion({"order_id": "S1-X-1", "placed_utc": f"{DAY}T10:00:00Z", "side": "sell", "kind": "MARKET",
                        "volume": 0.01, "sl": 3805.0, "tp": 3790.0, "ref_price": 3800.0})
    journal.event({"event": "fill", "time_utc": f"{DAY}T10:00:00Z", "order_id": "S1-X-1", "price": 3800.0})
    row = store.upsert_tracking(tmp_path, "price_blocks", {"date": DAY, "session_id": "120000",
                                                           "order_id": "S1-X-1", "status": "closed",
                                                           "actual_exit": 3797.5})
    assert row["actual_entry"] == 3800.0 and row["actual_pnl_usd"] == pytest.approx(2.5)
    total = store.summary(tmp_path, "price_blocks", day, day)["total"]
    assert total["taken"] == 1 and total["actual_net"] == pytest.approx(2.5)
