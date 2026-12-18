"""Backtest window end time (user 2026-12-18): a past-day run stops at the chosen end time, withdraws its limits,
closes open positions at the last price before it (``WINDOW_END``) and never reads a bar at or after it."""

from __future__ import annotations

import datetime as dt

import pandas as pd
import pytest

from alpha_engine.data.schema import Timeframe
from alpha_engine.systems.live import Journal, LiveRefused, LiveSystemRunner, ReplayFeed, run_replay
from alpha_engine.systems.orders import CANCEL_WINDOW_END, EXIT_WINDOW_END, Cancelled
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.runner import load_inputs, run_system_backtest
from fixtures.system_bars import DAY, grid_blocks, random_walk_frames

SYSTEM = PriceBlocksSystem()
PRESET = "XAU-Blocks-Live3-R"  # no TP: positions stay open long, so the window end has something to close
DAY_DATE = dt.date.fromisoformat(DAY)
DAY_START = pd.Timestamp(DAY, tz="UTC")
END = DAY_START + pd.Timedelta(hours=3, minutes=45)  # two trailed buys of the fixture are open then
BLOCKS = grid_blocks()


class Quiet:
    def __init__(self) -> None:
        self.calls = 0

    def notify(self, title: str, body: str, *, kind: str) -> None:
        self.calls += 1


def frames(seed: int = 7) -> dict[Timeframe, pd.DataFrame]:
    return random_walk_frames(seed=seed, start=f"{DAY} 00:00", minutes=24 * 60, vol=0.9)


def replay(tmp_path, data, *, end_at=END, start="00:00", name="w"):
    inputs = load_inputs(SYSTEM, {"blocks": BLOCKS})
    journal = Journal(tmp_path / name, "t1", fresh=True)
    runner = LiveSystemRunner(SYSTEM, preset=PRESET, symbol="XAUUSD.x", inputs=inputs, day=DAY_DATE,
                              started_at=pd.Timestamp(f"{DAY} {start}", tz="UTC"), journal=journal,
                              notifier=Quiet(), replay=True, start_mode="now", end_at=end_at)
    run_replay(runner, ReplayFeed(data, SYSTEM.decision_timeframe, DAY_DATE))
    return runner


def test_window_end_closes_at_the_last_price_and_equals_the_backtest_of_the_window(tmp_path) -> None:
    data = frames()
    runner = replay(tmp_path, data)
    trades = runner.session.trades
    assert trades and all(t.exit_time < END for t in trades)
    at_end = [t for t in trades if t.exit_reason == EXIT_WINDOW_END]
    assert at_end, "fixture must leave a position open at the window end"
    m1 = data[Timeframe.M1]
    last = m1[m1["time"] < END].iloc[-1]
    for t in at_end:
        assert t.exit_time == pd.Timestamp(last["time"]) and t.exit_price == pytest.approx(float(last["close"]))
    # same trades and money as a plain backtest of [00:00, 03:45) (only the exit label differs)
    batch = run_system_backtest(SYSTEM, "XAUUSD.x", DAY_START, END, inputs={"blocks": BLOCKS}, variant=PRESET,
                                frames=data)
    assert len(batch.trades) == len(trades)
    assert sum(t.net_pnl for t in trades) == pytest.approx(sum(t.net_pnl for t in batch.trades), abs=1e-6)
    assert runner.finished


def test_limits_left_at_the_window_end_are_withdrawn_with_their_own_reason(tmp_path) -> None:
    runner = replay(tmp_path, frames())
    reasons = {e.reason for e in runner.session.events if isinstance(e, Cancelled)}
    assert "end_of_data" not in reasons  # the day did not end: the window did
    assert runner.session.pending_views() == () and runner.session.position_views() == ()
    # an order placed at the last decision close before the end is still working there: withdrawn as window_end
    late = [e for e in runner.session.events if isinstance(e, Cancelled) and e.time >= END - pd.Timedelta(minutes=1)]
    assert all(e.reason == CANCEL_WINDOW_END for e in late)


def test_no_bar_after_the_window_end_is_read(tmp_path) -> None:
    data = frames()
    changed = {tf: df.copy() for tf, df in data.items()}
    for df in changed.values():  # wild prices after the end: must change nothing
        late = df["time"] >= END
        for col in ("open", "high", "low", "close"):
            df.loc[late, col] = df.loc[late, col] * 3
    a, b = replay(tmp_path, data, name="a"), replay(tmp_path, changed, name="b")
    key = [(t.entry_time, t.exit_time, round(t.net_pnl, 6), t.exit_reason) for t in a.session.trades]
    assert key == [(t.entry_time, t.exit_time, round(t.net_pnl, 6), t.exit_reason) for t in b.session.trades]


def test_full_day_window_keeps_the_old_end_of_day_behaviour(tmp_path) -> None:
    runner = replay(tmp_path, frames(), end_at=None)
    assert runner.window_end == runner.day_end
    assert all(t.exit_reason != EXIT_WINDOW_END for t in runner.session.trades)


def test_window_end_must_be_after_the_start(tmp_path) -> None:
    with pytest.raises(LiveRefused):
        replay(tmp_path, frames(), start="13:00")
    with pytest.raises(LiveRefused):
        replay(tmp_path, frames(), end_at=DAY_START)
