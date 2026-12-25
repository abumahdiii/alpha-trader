"""End of new entries (user 2026-12-25): from the chosen time on nothing new is entered and working limits are
withdrawn (``entry_end``), but open positions keep running to their own SL / TP / trail or the end of the day."""

from __future__ import annotations

import datetime as dt

import pandas as pd
import pytest

from alpha_engine.data.schema import Timeframe
from alpha_engine.signals_ui import store
from alpha_engine.signals_ui.worker import SessionManager, StartRefused
from alpha_engine.systems.live import CANCEL_REASONS_FA, Journal, LiveRefused, LiveSystemRunner, ReplayFeed, run_replay
from alpha_engine.systems.orders import CANCEL_ENTRY_END, EXIT_WINDOW_END, Cancelled, Filled
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.runner import load_inputs, run_system_backtest
from fixtures.system_bars import DAY, grid_blocks, random_walk_frames
from test_signals_backtests import P1, P3, env, run_job  # noqa: F401  (env is a fixture)

SYSTEM = PriceBlocksSystem()
START = pd.Timestamp(DAY, tz="UTC")
CUT = START + pd.Timedelta(hours=3, minutes=45)
DAY_END = START + pd.Timedelta(days=1)
PRESETS = ("XAU-Blocks-Live3-R", "XAU-Blocks-Live3-E2", "XAU-Blocks-Live3-NC", "XAU-Blocks-Mix", "XAU-Blocks-Six-E2")


class Rec:
    def __init__(self) -> None:
        self.titles: list[str] = []

    def notify(self, title: str, body: str, *, kind: str) -> None:
        self.titles.append(title)


@pytest.fixture(scope="module")
def data() -> dict[Timeframe, pd.DataFrame]:
    return random_walk_frames(seed=7, start=f"{DAY} 00:00", minutes=24 * 60, vol=0.9)


def batch(data, preset, cut=None):
    return run_system_backtest(SYSTEM, "XAUUSD.x", START, DAY_END, inputs={"blocks": grid_blocks()}, variant=preset,
                               frames=data, entries_until=cut)


def replay(tmp_path, data, preset, cut):
    rec = Rec()
    runner = LiveSystemRunner(SYSTEM, preset=preset, symbol="XAUUSD.x",
                              inputs=load_inputs(SYSTEM, {"blocks": grid_blocks()}), day=dt.date.fromisoformat(DAY),
                              started_at=START, journal=Journal(tmp_path / preset, "t1", fresh=True), notifier=rec,
                              replay=True, start_mode="now", entries_until=cut)
    run_replay(runner, ReplayFeed(data, SYSTEM.decision_timeframe, dt.date.fromisoformat(DAY)))
    return runner, rec


def key(trades):
    return [(t.entry_time, t.exit_time, round(t.net_pnl, 6), t.exit_reason) for t in trades]


@pytest.mark.parametrize("preset", PRESETS)
def test_no_entry_after_the_cutoff_and_live_equals_backtest(tmp_path, data, preset) -> None:
    b = batch(data, preset, CUT)
    runner, rec = replay(tmp_path, data, preset, CUT)
    assert key(b.trades) == key(runner.session.trades)
    assert all(t.entry_time < CUT for t in b.trades)
    assert not [e for e in runner.session.events if isinstance(e, Filled) and e.time >= CUT]
    assert not [t for t in b.trades if t.exit_reason == EXIT_WINDOW_END]
    assert runner.session.entry_end_refused == b.notes["entries_until"]["refused_orders"]
    late = [e for e in runner.session.events if isinstance(e, Cancelled) and e.time >= CUT]
    assert all(e.reason == CANCEL_ENTRY_END for e in late if e.reason != "first_leg_cancelled")
    # entries before the cutoff are those of the full day
    full = {t.entry_time for t in batch(data, preset).trades if t.entry_time < CUT}
    assert {t.entry_time for t in b.trades} == full
    assert sum("پایان سیگنال جدید" in t for t in rec.titles) == 1
    assert runner.session_info()["entries_until_utc"] == f"{DAY}T03:45:00Z"


def test_open_positions_run_past_the_cutoff(data) -> None:
    b = batch(data, "XAU-Blocks-Live3-R", CUT)
    assert [t for t in b.trades if t.exit_time >= CUT], "fixture must leave a position open at the cutoff"


def test_working_limits_are_withdrawn_at_the_cutoff(tmp_path, data) -> None:
    seen = 0
    for hour in range(2, 20, 2):
        cut = START + pd.Timedelta(hours=hour, minutes=7)  # not a decision time: the fill bar must do it
        runner, _ = replay(tmp_path / str(hour), data, "XAU-Blocks-Live3-NC", cut)
        placed = {o.order_id for o, at in runner.session.placed_log}
        off = [e for e in runner.session.events if isinstance(e, Cancelled) and e.reason == CANCEL_ENTRY_END
               and e.order_id in placed]
        seen += len(off)
        assert all(e.time == cut for e in off)
        assert runner.session.pending_views() == ()
    assert seen, "fixture must have a working limit at one of the cutoffs"


def test_off_changes_nothing_and_cutoff_must_be_after_the_start(tmp_path, data) -> None:
    b = batch(data, "XAU-Blocks-Mix")
    assert "entries_until" not in b.notes and key(b.trades) == key(batch(data, "XAU-Blocks-Mix", DAY_END).trades)
    with pytest.raises(LiveRefused):
        replay(tmp_path, data, "XAU-Blocks-Mix", START)
    assert CANCEL_ENTRY_END in CANCEL_REASONS_FA


# ------------------------------------------------------------------------------------- backtest page

def test_backtest_job_keeps_positions_open(env) -> None:  # noqa: F811
    window = {"presets": [P3], "start_local": "03:30", "end_local": "07:15"}  # 00:00..03:45 UTC
    closed = env["client"].get(f"/api/backtests/{run_job(env, **window)['run_ids'][0]}").json()
    run = env["client"].get(f"/api/backtests/{run_job(env, **window, keep_open=True)['run_ids'][0]}").json()
    assert run["meta"]["keep_open"] is True and run["meta"]["entries_until_utc"] == f"{DAY}T03:45:00Z"
    assert run["meta"]["end_utc"] == f"{(START + pd.Timedelta(days=1)).date()}T00:00:00Z"
    assert all(t["entry_utc"] < f"{DAY}T03:45:00Z" for t in run["trades"])
    assert any(t["exit_utc"] >= f"{DAY}T03:45:00Z" for t in run["trades"])
    assert closed["meta"]["entries_until_utc"] is None and closed["meta"]["settings_key"] != run["meta"]["settings_key"]
    rows = env["client"].get("/api/backtests").json()["runs"]
    assert {r["entries_until_utc"] for r in rows} == {None, f"{DAY}T03:45:00Z"}


def test_keep_open_needs_an_end_hour(env) -> None:  # noqa: F811
    r = env["client"].post("/api/backtests", json={"from_date": DAY, "presets": [P1], "keep_open": True})
    assert r.status_code == 400


# ------------------------------------------------------------------------------------- live setting

def test_setting_is_validated_and_reaches_the_session(env) -> None:  # noqa: F811
    client, mgr = env["client"], env["mgr"]
    assert store.UI_SETTINGS_DEFAULTS["entry_end_enabled"] is False
    assert client.post("/api/settings", json={"entry_end_local": "25:00"}).status_code == 400
    r = client.post("/api/settings", json={"entry_end_enabled": True, "entry_end_local": "07:15"})
    assert r.status_code == 200
    saved = store.read_ui_settings(env["data"], SYSTEM.name)
    assert saved["entry_end_enabled"] is True and saved["entry_end_local"] == "07:15"
    mgr.start(preset=P3, blocks_file=f"blocks_{DAY}_channel.csv", mode="replay", replay_date=DAY,
              entry_end=("07:15", "Asia/Tehran"))
    assert mgr._runner.entries_until == CUT
    assert mgr.wait(60)


def test_a_continued_session_never_changes_its_past() -> None:
    now = pd.Timestamp(f"{DAY} 12:00", tz="UTC")
    past, future = now - pd.Timedelta(hours=1), now + pd.Timedelta(hours=1)
    f = SessionManager._continued_until
    assert f(future, past.isoformat(), now) == past  # the end time was already reached
    assert f(None, past.isoformat(), now) == past
    assert f(None, future.isoformat(), now) is None and f(None, None, now) is None
    assert f(future, None, now) == future
    assert f(past, None, now) == now  # trades of the last hour stay


def test_late_fresh_start_is_refused(env) -> None:  # noqa: F811
    now = pd.Timestamp.now(tz="UTC")
    if now.hour == 0 and now.minute < 2:
        pytest.skip("no past minute today")
    today = now.strftime("%Y-%m-%d")
    path = store.blocks_dir(env["data"], SYSTEM.name) / f"blocks_{today}_channel.csv"
    path.write_bytes(grid_blocks().replace(DAY.encode(), today.encode()))
    with pytest.raises(StartRefused) as e:
        env["mgr"].start(preset=P3, blocks_file=path.name, entry_end=("00:00", "UTC"))
    assert "گذشته" in " ".join(e.value.messages_fa)
