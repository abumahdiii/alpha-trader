"""News pause (P9): the entry filter of the execution core on fixture bars, the live calendar filter, the backtest
menu and ``run_system`` (no MT5, no network)."""

from __future__ import annotations

import datetime as dt
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from alpha_engine.data.cache import CacheMeta, OhlcvCache
from alpha_engine.econ_calendar import CalendarEvent, EconomicCalendar
from alpha_engine.econ_calendar.forexfactory import FeedError
from alpha_engine.econ_calendar.pause import CalendarPause, day_pause, file_pause, session_pause
from alpha_engine.signals_ui import store
from alpha_engine.signals_ui.app import create_app
from alpha_engine.signals_ui.backtest_jobs import BacktestManager
from alpha_engine.signals_ui.worker import SessionManager
from alpha_engine.systems.news_pause import CANCEL_NEWS_PAUSE, NewsPause, windows_for
from alpha_engine.systems.orders import Cancelled
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.runner import run_system_backtest
from alpha_engine.tools import run_system as run_system_tool
from fixtures.system_bars import DAY, blocks_csv, flat, frames_from_m15, grid_blocks, random_walk_frames

SYSTEM = PriceBlocksSystem()
UTC = dt.timezone.utc
P1 = "XAU-Blocks-Live1"
D0 = pd.Timestamp(DAY, tz="UTC")
D1 = D0 + pd.Timedelta(days=1)


def ev(t: pd.Timestamp, title: str = "NFP", currency: str = "USD", importance: str = "high",
       all_day: bool = False) -> CalendarEvent:
    return CalendarEvent(time=t.to_pydatetime(), currency=currency, importance=importance, title=title,
                         all_day=all_day)


def offline() -> None:
    raise FeedError("offline")


# ----------------------------------------------------------------------------------------- the windows

def test_window_bounds_worked_example() -> None:
    nfp = D0 + pd.Timedelta(hours=13, minutes=30)
    pause = NewsPause.from_events([ev(nfp), ev(nfp + pd.Timedelta(minutes=30), "ISM")], before_min=15, after_min=15,
                                  currencies=["USD"])
    at = lambda hm: D0 + pd.Timedelta(hm if hm.count(":") == 2 else hm + ":00")  # noqa: E731
    assert pause.blocked(at("13:14:59")) is None
    assert pause.blocked(at("13:15")).title == "NFP" and pause.blocked(at("13:30")).title == "NFP"
    assert pause.blocked(at("13:45")).title == "ISM"  # the next window starts where the first ends
    assert pause.blocked(at("14:14")).title == "ISM" and pause.blocked(at("14:15")) is None
    info = pause.describe()
    assert info["windows"] == 2 and info["before_min"] == 15 and info["covered"] and len(info["windows_sha256"]) == 16
    assert windows_for([ev(nfp)], 0, 0) == []  # 0 / 0 blocks nothing


def test_overlapping_windows_and_naive_times() -> None:
    a, b = D0 + pd.Timedelta(hours=13), D0 + pd.Timedelta(hours=13, minutes=5)
    pause = NewsPause.from_events([ev(a, "long"), ev(b, "short")], before_min=60, after_min=60, currencies=["USD"])
    assert pause.blocked(pd.Timestamp(f"{DAY} 13:50")).title in ("long", "short")  # naive = UTC
    assert pause.blocked(D0 + pd.Timedelta(hours=14, minutes=4)).title == "short"
    assert pause.blocked(D0 + pd.Timedelta(hours=14, minutes=5)) is None


# ------------------------------------------------------------------------------------- execution core

S1_TP = [[flat(3805)],  # 01:15 close above the block -> buy limit 3800 (the S1_TP scenario of test_systems_execution)
         [(3805, 3805, 3800.8, 3801.5), (3801.5, 3801.5, 3799.6, 3800.5), (3800.5, 3807.2, 3800.5, 3807.0)]]
BLOCK = blocks_csv([("X", 3800.0, 3799.0, "blue")])
START = pd.Timestamp(f"{DAY} 01:00", tz="UTC")


def run_s1(pause: NewsPause | None):
    return run_system_backtest(SYSTEM, "XAUUSD.x", START, START + pd.Timedelta(minutes=30), inputs={"blocks": BLOCK},
                               frames=frames_from_m15(S1_TP), news_pause=pause)


def test_signal_at_a_paused_decision_is_refused_on_fixture_bars() -> None:
    free = run_s1(None)
    assert len(free.trades) == 1 and free.trades[0].exit_reason == "TP" and "news_pause" not in free.notes
    paused = run_s1(NewsPause.from_events([ev(START + pd.Timedelta(minutes=20))], before_min=10, after_min=10,
                                          currencies=["USD"]))
    assert paused.trades == []  # the 01:15 decision lies in 01:10..01:30
    assert paused.notes["news_pause"]["refused_orders"] == 1
    assert paused.notes["news_pause"]["before_min"] == 10
    # a window that ends right at the decision (01:00..01:15) does not block it
    edge = run_s1(NewsPause.from_events([ev(START + pd.Timedelta(minutes=5))], before_min=5, after_min=10,
                                        currencies=["USD"]))
    assert len(edge.trades) == 1 and edge.notes["news_pause"]["refused_orders"] == 0


def test_open_positions_and_working_orders_are_untouched() -> None:
    # the order is placed at 01:15 (no pause); the pause 01:20..01:40 covers its fill and its TP: same trade
    pause = NewsPause.from_events([ev(START + pd.Timedelta(minutes=30))], before_min=10, after_min=10,
                                  currencies=["USD"])
    paused, free = run_s1(pause), run_s1(None)
    assert [(t.entry_time, t.exit_time, t.net_pnl) for t in paused.trades] == \
        [(t.entry_time, t.exit_time, t.net_pnl) for t in free.trades]


def test_random_walk_day_no_signal_inside_a_window_and_empty_filter_changes_nothing() -> None:
    frames = random_walk_frames(seed=7, start=f"{DAY} 00:00", minutes=24 * 60, vol=0.9)
    run = lambda pause: run_system_backtest(SYSTEM, "XAUUSD.x", D0, D1, inputs={"blocks": grid_blocks()},  # noqa: E731
                                            variant=P1, frames=frames, news_pause=pause)
    free = run(None)
    empty = run(NewsPause([], before_min=15, after_min=15, currencies=["USD"]))
    assert [(t.entry_time, t.net_pnl) for t in empty.trades] == [(t.entry_time, t.net_pnl) for t in free.trades]
    assert free.trades, "the fixture day must trade"
    first = pd.Timestamp(free.trades[0].placed_at)
    events = [ev(first.floor("15min") + pd.Timedelta(minutes=15 * k)) for k in range(0, 8)]
    pause = NewsPause.from_events(events, before_min=15, after_min=15, currencies=["USD"])
    paused = run(pause)
    assert paused.notes["news_pause"]["refused_orders"] >= 1
    for t in paused.trades:  # every trade's order was placed outside the windows
        assert pause.blocked(pd.Timestamp(t.placed_at)) is None


# ----------------------------------------------------------------------------------- calendar filters

def test_live_calendar_pause_follows_the_calendar_and_settings(tmp_path: Path) -> None:
    cal = EconomicCalendar(tmp_path, fetcher=offline)
    folder = tmp_path / "calendar" / "import"
    folder.mkdir(parents=True)
    (folder / "day.json").write_text(json.dumps([
        ev(D0 + pd.Timedelta(hours=13, minutes=30)).to_dict(),
        ev(D0 + pd.Timedelta(hours=9), "German PMI", "EUR").to_dict(),
        ev(D0 + pd.Timedelta(hours=11), "Retail Sales", "USD", "medium").to_dict(),
        ev(D0, "Holiday", "USD", "high", all_day=True).to_dict()]), encoding="utf-8")
    assert session_pause(cal) is None and day_pause(cal, D0.date()) is None  # default OFF
    cal.settings_store.update({"pause_enabled": True, "pause_before_min": 10, "pause_after_min": 20})
    live = session_pause(cal)
    assert isinstance(live, CalendarPause) and live.describe()["after_min"] == 20
    at = lambda hm: D0 + pd.Timedelta(hm if hm.count(":") == 2 else hm + ":00")  # noqa: E731
    assert live.blocked(at("13:20")).title == "NFP" and live.blocked(at("13:49")) is not None
    assert live.blocked(at("13:19")) is None and live.blocked(at("13:50")) is None
    assert live.blocked(at("09:00")) is None and live.blocked(at("11:00")) is None  # EUR / medium
    assert live.blocked(at("00:00")) is None  # all-day item: no release time
    day = day_pause(cal, D0.date())
    assert day.covered and day.describe()["windows"] == 1 and day.blocked(at("13:35")).title == "NFP"
    assert not day_pause(cal, dt.date(2026, 11, 3)).covered  # no calendar data that day: reported


def test_file_pause_and_run_system_cli(tmp_path: Path, make_settings) -> None:
    f = tmp_path / "w49.csv"
    f.write_text("time_utc,currency,importance,title\n"
                 f"{DAY}T01:20:00Z,USD,high,NFP\n{DAY}T01:20:00Z,EUR,high,ECB\n", encoding="utf-8")
    pause = file_pause([f], before_min=10, after_min=10, currencies=["USD"])
    assert pause.describe()["windows"] == 1 and pause.describe()["source"].startswith("file:")

    data_dir = tmp_path / "data"
    cache = OhlcvCache(data_dir)
    for tf, frame in frames_from_m15(S1_TP).items():
        cache.write("XAUUSD.x", tf, frame, CacheMeta(symbol="XAUUSD.x", timeframe=tf.value, source="seed",
                                                     fetched_at_utc="2026-12-08T00:00:00Z"))
    blocks = tmp_path / "blocks.csv"
    blocks.write_bytes(BLOCK)
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    out = io.StringIO()
    base = ["--system", "price_blocks", "--symbol", "XAUUSD.x", "--start", f"{DAY}T01:00", "--end", f"{DAY}T01:30",
            "--input", f"blocks={blocks}"]
    assert run_system_tool.run([*base, "--out", str(tmp_path / "a"), "--news-pause", "10,10", "--calendar-file", str(f)],
                               settings=settings, out=out) == 0
    run_json = json.loads((tmp_path / "a" / "run.json").read_text(encoding="utf-8"))
    assert "news_pause" in json.dumps(run_json) and '"refused_orders": 1' in json.dumps(run_json)
    assert run_system_tool.run([*base, "--news-pause", "x"], settings=settings, out=out) == 2


# ------------------------------------------------------------------------------- live session + backtest menu

@pytest.fixture
def page(tmp_path, make_settings):
    data_dir = tmp_path / "data"
    cache = OhlcvCache(data_dir)
    frames = random_walk_frames(seed=7, start=f"{DAY} 00:00", minutes=24 * 60, vol=0.9)
    for tf, frame in frames.items():
        cache.write("XAUUSD.x", tf, frame, CacheMeta(symbol="XAUUSD.x", timeframe=tf.value, source="seed",
                                                     fetched_at_utc="2026-12-08T00:00:00Z"))
    folder = store.blocks_dir(data_dir, SYSTEM.name)
    folder.mkdir(parents=True)
    (folder / f"blocks_{DAY}_channel.csv").write_bytes(grid_blocks())
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    mgr = SessionManager(settings, notifier_factory=lambda: None, echo=io.StringIO())
    btm = BacktestManager(settings, mgr.system)
    cal = EconomicCalendar(data_dir, fetcher=offline)
    client = TestClient(create_app(settings, mgr, btm, calendar=cal))
    off = {"stop_consec_enabled": False, "stop_losses_enabled": False, "stop_loss_pct_enabled": False,
           "stop_profit_pct_enabled": False, "day_loss_pct_enabled": False}
    assert client.post("/api/settings", json={"initial_balance": 1000, **off}).status_code == 200
    yield SimpleNamespace(client=client, btm=btm, mgr=mgr, cal=cal, data=data_dir, frames=frames)
    btm.cancel()
    btm.wait(30)
    mgr.stop(timeout=10)


def _job(page: Any) -> dict[str, Any]:
    r = page.client.post("/api/backtests", json={"from_date": DAY, "presets": [P1]})
    assert r.status_code == 200, r.text
    assert page.btm.wait(60)
    job = page.client.get("/api/backtests/job").json()["job"]
    return page.client.get(f"/api/backtests/{job['run_ids'][0]}").json()


def test_backtest_menu_applies_the_pause_and_records_it(page) -> None:
    free = _job(page)
    assert free["meta"]["news_pause"] is None and "pause_refused" not in free["summary"]
    first = pd.Timestamp(free["trades"][0]["entry_utc"]).floor("15min")
    events = [ev(first + pd.Timedelta(minutes=15 * k)) for k in range(-2, 6)]
    folder = page.data / "calendar" / "import"
    folder.mkdir(parents=True)
    (folder / "hist.json").write_text(json.dumps([e.to_dict() for e in events]), encoding="utf-8")
    page.cal.reload()
    assert page.client.post("/api/calendar/settings", json={"pause_enabled": True}).status_code == 200
    paused = _job(page)
    meta = paused["meta"]
    assert meta["news_pause"]["enabled"] and meta["news_pause"]["windows"] == 8 and meta["news_pause"]["covered"]
    assert meta["settings_key"] != free["meta"]["settings_key"]
    assert paused["summary"]["pause_refused"] >= 1
    # the same filter through the plain backtest gives the same trades (one code path)
    expected = run_system_backtest(SYSTEM, "XAUUSD.x", D0, D1, inputs={"blocks": grid_blocks()}, variant=P1,
                                   frames=page.frames, news_pause=day_pause(page.cal, D0.date()),
                                   params=store.session_overrides(SYSTEM, P1, store.read_ui_settings(page.data,
                                                                                                     SYSTEM.name)))
    assert len(paused["trades"]) == len(expected.trades)
    assert paused["summary"]["pause_refused"] == expected.notes["news_pause"]["refused_orders"]


def test_new_live_sessions_get_the_pause_from_the_settings(page) -> None:
    assert page.mgr.entry_filter_factory() is None
    page.client.post("/api/calendar/settings", json={"pause_enabled": True, "pause_before_min": 5})
    live = page.mgr.entry_filter_factory()
    assert isinstance(live, CalendarPause) and live.describe()["before_min"] == 5
    day = page.btm.entry_filter_for(D0.date())
    assert isinstance(day, NewsPause) and not day.covered  # no calendar data for that day in this test


def test_live_runner_journals_a_refused_signal_with_the_persian_reason(tmp_path: Path) -> None:
    from alpha_engine.systems.live import CANCEL_REASONS_FA, Journal, LiveSystemRunner, ReplayFeed, run_replay
    from alpha_engine.systems.runner import load_inputs

    frames = random_walk_frames(seed=7, start=f"{DAY} 00:00", minutes=24 * 60, vol=0.9)
    free = run_system_backtest(SYSTEM, "XAUUSD.x", D0, D1, inputs={"blocks": grid_blocks()}, variant=P1,
                               frames=frames)
    placed = sorted({pd.Timestamp(t.placed_at) for t in free.trades})
    pause = NewsPause.from_events([ev(placed[0])], before_min=15, after_min=15, currencies=["USD"])
    journal = Journal(tmp_path / "j", "bt", fresh=True)
    runner = LiveSystemRunner(SYSTEM, preset=P1, symbol="XAUUSD.x",
                              inputs=load_inputs(SYSTEM, {"blocks": grid_blocks()}), day=D0.date(), started_at=D0,
                              journal=journal, notifier=SimpleNamespace(notify=lambda *a, **k: None), replay=True,
                              start_mode="now", entry_filter=pause)
    assert runner.session_info()["news_pause"]["windows"] == 1
    run_replay(runner, ReplayFeed(frames, SYSTEM.decision_timeframe, D0.date()))
    refused = [e for e in runner.session.events if isinstance(e, Cancelled) and e.reason == CANCEL_NEWS_PAUSE]
    assert refused and runner.session.pause_refused == len(refused)
    assert all(pause.blocked(e.time) is not None for e in refused)
    rows = (tmp_path / "j" / "events.csv").read_text(encoding="utf-8-sig")
    assert CANCEL_NEWS_PAUSE in rows  # journal-only: the refused order was never suggested
    assert CANCEL_REASONS_FA[CANCEL_NEWS_PAUSE].startswith("توقف خبری")
    assert json.loads(next((tmp_path / "j").glob("session-*.json")).read_text(encoding="utf-8"))["news_pause"]
