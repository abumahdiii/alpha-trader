"""Backtest menu of the signals page (user 2026-12-18): local time window, silent background jobs (days x presets),
one folder per run (history), legacy replays read-only, aggregate and compare. No MT5: a seeded cache."""

from __future__ import annotations

import datetime as dt
import io
import json
import shutil
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from alpha_engine.data.cache import CacheMeta, OhlcvCache
from alpha_engine.data.schema import Timeframe
from alpha_engine.signals_ui import backtests as bt
from alpha_engine.signals_ui import store
from alpha_engine.signals_ui.app import create_app
from alpha_engine.signals_ui.backtest_jobs import BacktestManager
from alpha_engine.signals_ui.worker import SessionManager
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.runner import run_system_backtest
from fixtures.system_bars import DAY, grid_blocks, random_walk_frames

SYSTEM = PriceBlocksSystem()
P1, P3 = "XAU-Blocks-Live1", "XAU-Blocks-Live3-R"
ALL_OFF = {"stop_consec_enabled": False, "stop_losses_enabled": False, "stop_loss_pct_enabled": False,
           "stop_profit_pct_enabled": False, "day_loss_pct_enabled": False}


class Recorder:
    def __init__(self) -> None:
        self.calls: list[Any] = []

    def notify(self, title: str, body: str, *, kind: str, **_: Any) -> None:
        self.calls.append(kind)


def day_frames(day: str = DAY) -> dict[Timeframe, pd.DataFrame]:
    return random_walk_frames(seed=7, start=f"{day} 00:00", minutes=24 * 60, vol=0.9)


@pytest.fixture
def env(tmp_path, make_settings):
    data_dir = tmp_path / "data"
    cache = OhlcvCache(data_dir)
    frames = day_frames()
    for tf, frame in frames.items():
        cache.write("XAUUSD.x", tf, frame, CacheMeta(symbol="XAUUSD.x", timeframe=tf.value, source="seed",
                                                     fetched_at_utc="2026-12-08T00:00:00Z"))
    blocks = store.blocks_dir(data_dir, SYSTEM.name)
    blocks.mkdir(parents=True)
    (blocks / f"blocks_{DAY}_channel.csv").write_bytes(grid_blocks())
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    rec = Recorder()
    mgr = SessionManager(settings, notifier_factory=lambda: rec, echo=io.StringIO())
    btm = BacktestManager(settings, mgr.system)
    client = TestClient(create_app(settings, mgr, btm))
    assert client.post("/api/settings", json={"initial_balance": 1000, "display_tz": "Asia/Tehran",
                                              **ALL_OFF}).status_code == 200
    yield {"client": client, "btm": btm, "mgr": mgr, "data": data_dir, "rec": rec, "frames": frames}
    btm.cancel()
    btm.wait(30)
    mgr.stop(timeout=10)


def run_job(env, **body: Any) -> dict[str, Any]:
    r = env["client"].post("/api/backtests", json={"from_date": DAY, "presets": [P1], **body})
    assert r.status_code == 200, r.text
    assert env["btm"].wait(60)
    job = env["client"].get("/api/backtests/job").json()["job"]
    assert job["state"] == "done", job
    return job


# ----------------------------------------------------------------------------------------------- time window

def test_local_tehran_times_map_into_the_trading_day() -> None:
    day = dt.date.fromisoformat(DAY)
    assert bt.local_to_utc(day, "09:00", "Asia/Tehran") == pd.Timestamp(f"{DAY} 05:30", tz="UTC")
    assert bt.local_to_utc(day, "02:00", "Asia/Tehran") == pd.Timestamp(f"{DAY} 22:30", tz="UTC")  # next local day
    start, end = bt.local_window(day, "09:00", "03:30", "Asia/Tehran")  # 03:30 Tehran = 24:00 UTC
    assert (start, end) == (pd.Timestamp(f"{DAY} 05:30", tz="UTC"), pd.Timestamp(DAY, tz="UTC") + pd.Timedelta(days=1))
    with pytest.raises(bt.BacktestError):
        bt.local_window(day, "12:00", "10:00", "Asia/Tehran")
    with pytest.raises(bt.BacktestError):
        bt.local_to_utc(day, "25:00", "UTC")


def test_day_info_reports_first_and_last_bar_in_local_time(env) -> None:
    info = env["client"].get(f"/api/backtests/day-info?date={DAY}").json()
    assert info["cached"] and info["first_utc"] == f"{DAY}T00:00:00Z"
    assert info["first_local_hm"] == "03:30" and info["end_local_hm"] == "03:30"  # whole UTC day in Tehran time
    assert info["blocks_pick"]["channel"] == f"blocks_{DAY}_channel.csv"
    empty = env["client"].get("/api/backtests/day-info?date=2026-11-03").json()
    assert not empty["cached"] and empty["blocks"] == []


# ----------------------------------------------------------------------------------------------- jobs

def test_job_runs_silently_and_matches_the_plain_backtest(env) -> None:
    job = run_job(env)
    assert len(job["run_ids"]) == 1 and job["failed"] == 0
    assert env["rec"].calls == []  # no live notifier call at all (no toast, no beep)
    assert env["client"].get("/api/events?after=0").json()["events"] == []  # nothing in the live event log
    run = env["client"].get(f"/api/backtests/{job['run_ids'][0]}").json()
    meta, summary = run["meta"], run["summary"]
    assert meta["status"] == "done" and meta["preset"] == P1 and meta["system_version"] == SYSTEM.version
    assert meta["start_utc"] == f"{DAY}T00:00:00Z" and meta["tz"] == "Asia/Tehran"
    assert meta["settings_snapshot"]["initial_balance"] == 1000 and meta["overrides"]["daily_loss_limit"] is False
    assert meta["alerts_suppressed"] > 0  # the runner did alert -- into the quiet notifier
    expected = run_system_backtest(SYSTEM, "XAUUSD.x", pd.Timestamp(DAY, tz="UTC"),
                                   pd.Timestamp(DAY, tz="UTC") + pd.Timedelta(days=1),
                                   inputs={"blocks": grid_blocks()}, variant=P1, frames=env["frames"],
                                   params=store.session_overrides(SYSTEM, P1, store.read_ui_settings(env["data"],
                                                                                                     SYSTEM.name)))
    assert summary["trades"] == len(expected.trades) == len(run["trades"])
    assert summary["net_pnl"] == pytest.approx(sum(t.net_pnl for t in expected.trades), abs=0.01)
    assert summary["equity"][0]["pnl"] == 0.0 and summary["equity"][-1]["pnl"] == pytest.approx(summary["net_pnl"])
    assert not summary["stopped"]  # no stop rule ticked: never stops


def test_window_in_local_time_and_close_at_the_end(env) -> None:
    # 06:00..10:00 Tehran = 02:30..06:30 UTC
    job = run_job(env, presets=[P3], start_local="06:00", end_local="10:00")
    run = env["client"].get(f"/api/backtests/{job['run_ids'][0]}").json()
    assert run["meta"]["start_utc"] == f"{DAY}T02:30:00Z" and run["meta"]["end_utc"] == f"{DAY}T06:30:00Z"
    assert all(t["exit_utc"] < f"{DAY}T06:30:00Z" for t in run["trades"])
    assert all(t["entry_utc"] >= f"{DAY}T02:30:00Z" for t in run["trades"])


def test_stop_rules_from_the_settings_are_applied(env) -> None:
    env["client"].post("/api/settings", json={"stop_consec_enabled": True, "stop_consec_count": 1})
    job = run_job(env, presets=[P3])
    s = env["client"].get(f"/api/backtests/{job['run_ids'][0]}").json()["summary"]
    assert s["stopped"] and s["stop_reasons"]
    assert not any(r[:4].isdigit() for r in s["stop_reasons"])  # the Persian reason, not the UTC day


def test_multi_day_job_with_a_missing_day_and_several_presets(env) -> None:
    # 2026-11-30 (Mon) has no cache/blocks; 2026-12-01 (Tue) has; the weekend is skipped
    r = env["client"].post("/api/backtests", json={"from_date": "2026-11-28", "to_date": DAY, "presets": [P1, P3]})
    assert r.status_code == 200, r.text
    assert env["btm"].wait(60)
    job = env["client"].get("/api/backtests/job").json()["job"]
    assert job["state"] == "done" and job["total"] == 4 and job["failed"] == 2 and len(job["run_ids"]) == 4
    assert any("2026-11-30" in e for e in job["errors"])
    runs = env["client"].get("/api/backtests?from=2026-11-01&to=2026-12-31&legacy=false").json()["runs"]
    assert {(r["day"], r["status"]) for r in runs} == {("2026-11-30", "failed"), (DAY, "done")}


def test_second_job_is_refused_while_one_runs_and_cancel_works(env) -> None:
    btm = env["btm"]
    env["client"].post("/api/backtests", json={"from_date": DAY, "presets": [P1, P3]})
    second = env["client"].post("/api/backtests", json={"from_date": DAY, "presets": [P1]})
    if btm.running():
        assert second.status_code == 409
    env["client"].post("/api/backtests/job/cancel")
    assert btm.wait(60)
    assert env["client"].get("/api/backtests/job").json()["job"]["state"] in ("cancelled", "done")


def test_bad_requests(env) -> None:
    c = env["client"]
    assert c.post("/api/backtests", json={"from_date": DAY, "presets": ["V2-E"]}).status_code == 400
    assert c.post("/api/backtests", json={"from_date": "2026-12-05", "to_date": "2026-12-06",
                                          "presets": [P1]}).status_code == 400  # weekend only
    assert c.post("/api/backtests", json={"from_date": DAY, "presets": [P1],
                                          "start_local": "9am"}).status_code == 400
    assert c.post("/api/backtests", json={"from_date": DAY, "to_date": "2026-12-02", "presets": [P1],
                                          "blocks_pref": "file", "blocks_file": "x.csv"}).status_code == 400


# ----------------------------------------------------------------------------------------------- history

def test_history_keeps_every_run_and_delete_removes_only_own_runs(env) -> None:
    a = run_job(env)["run_ids"][0]
    b = run_job(env)["run_ids"][0]
    assert a != b
    runs = env["client"].get(f"/api/backtests?from={DAY}&to={DAY}&legacy=false").json()["runs"]
    assert {r["run_id"] for r in runs} == {a, b}
    assert env["client"].delete(f"/api/backtests/{a}").status_code == 200
    assert not (bt.backtests_dir(env["data"], SYSTEM.name) / a).exists()
    assert env["client"].delete("/api/backtests/..%2F..%2Fevil").status_code in (400, 404)


def test_legacy_replay_journals_are_listed_read_only(env, tmp_path) -> None:
    c, data = env["client"], env["data"]
    c.post("/api/blocks", files={"file": ("blocks.csv", grid_blocks(), "text/csv")})
    r = c.post("/api/session/start", json={"preset": P1, "blocks_file": "blocks.csv", "mode": "replay",
                                           "replay_date": DAY})
    assert r.status_code == 200, r.text
    assert env["mgr"].wait(30)
    runs = c.get(f"/api/backtests?from={DAY}&to={DAY}").json()["runs"]
    legacy = [x for x in runs if x["legacy"]]
    assert len(legacy) == 1 and legacy[0]["preset"] == P1 and legacy[0]["summary"]["trades"] >= 1
    detail = c.get(f"/api/backtests/{legacy[0]['run_id']}").json()
    assert detail["meta"]["legacy"] and len(detail["trades"]) == legacy[0]["summary"]["trades"]
    assert c.delete(f"/api/backtests/{legacy[0]['run_id']}").status_code == 400
    assert (store.live_dir(data, SYSTEM.name) / f"replay-{DAY}").is_dir()


# ----------------------------------------------------------------------------------------------- aggregate

def test_aggregate_uses_the_latest_run_per_day_and_preset(env) -> None:
    run_job(env, presets=[P1, P3])
    run_job(env, presets=[P1])
    agg = env["client"].get(f"/api/backtests/aggregate?from={DAY}&to={DAY}").json()
    rows = {r["preset"]: r for r in agg["rows"]}
    assert set(rows) == {P1, P3} and rows[P1]["runs"] == 1 and rows[P1]["days"] == 1
    assert rows[P1]["avg_day"] == rows[P1]["net_pnl"]
    every = env["client"].get(f"/api/backtests/aggregate?from={DAY}&to={DAY}&dedupe=all").json()
    assert {r["preset"]: r["runs"] for r in every["rows"]}[P1] == 2
    csv_text = env["client"].get(f"/api/backtests/export.csv?from={DAY}&to={DAY}").text
    assert "avg_day" in csv_text and P3 in csv_text


def test_aggregate_math_over_days() -> None:
    def row(day, net, trades, wins, preset=P1, created="1"):
        return {"day": day, "preset": preset, "created_utc": created, "run_id": f"{day}{created}", "status": "done",
                "settings_key": "k", "summary": {"net_pnl": net, "trades": trades, "wins": wins,
                                                 "losses": trades - wins, "gross_win": max(net, 0) + 1,
                                                 "gross_loss": 1 - min(net, 0), "signals": trades,
                                                 "initial_balance": 1000, "avg_r": None, "stopped": False}}
    agg = bt.aggregate([row("2026-12-01", 10, 2, 1), row("2026-12-02", -4, 2, 0), row("2026-12-03", 6, 1, 1),
                        row("2026-12-01", 99, 1, 1, created="0")])  # older run of 12-01: ignored
    r = agg["rows"][0]
    assert (r["days"], r["net_pnl"], r["avg_day"], r["median_day"]) == (3, 12, 4, 6)
    assert (r["best_day"], r["worst_day"], r["positive_days_pct"], r["max_dd_days"]) == (10, -4, 66.7, 4)
    assert r["win_rate"] == 40.0 and not r["mixed_settings"]


def test_compare_returns_the_curves_of_the_chosen_runs(env) -> None:
    job = run_job(env, presets=[P1, P3])
    cmp_ = env["client"].get(f"/api/backtests/compare?run_ids={','.join(job['run_ids'])}").json()
    assert [i["preset"] for i in cmp_["items"]] == [P1, P3]
    assert all(i["summary"]["equity"] for i in cmp_["items"]) and cmp_["tz"] == "Asia/Tehran"


# ----------------------------------------------------------------------------------------------- merged journal

def test_day_view_lists_live_sessions_only(env) -> None:
    from alpha_engine.systems.live import Journal
    data = env["data"]
    folder = Journal.dir_for(data, SYSTEM.name, dt.date.fromisoformat(DAY), replay=False)
    folder.mkdir(parents=True)
    head = "session_id,logged_utc,phase,event,time_utc,order_id,strategy,block,side,kind,price,sl,tp,volume,net_pnl,reason,message_fa\n"
    rows = [f"100000,{DAY}T10:00:00Z,live,start,{DAY}T10:00:00Z,,,,,,,,,,,,شروع",
            f"100000,{DAY}T11:00:00Z,live,exit,{DAY}T11:00:00Z,o1,S1,B,buy,MARKET,3800,,,0.01,-5.5,SL,خروج",
            f"100000,{DAY}T11:00:00Z,live,daily_stop,{DAY}T11:00:00Z,,,,,,,,,,,daily_loss_limit,توقف",
            f"100000,{DAY}T11:01:00Z,live,summary,{DAY}T11:00:00Z,,,,,,,,,,,,خلاصه",
            f"130000,{DAY}T13:00:00Z,live,start,{DAY}T13:00:00Z,,,,,,,,,,,,شروع",
            f"130000,{DAY}T14:00:00Z,live,summary,{DAY}T14:00:00Z,,,,,,,,,,,,خلاصه"]
    (folder / "events.csv").write_text(head + "\n".join(rows) + "\n", encoding="utf-8-sig")
    run_job(env)  # a backtest of the same day never shows in the journal
    c = env["client"]
    assert c.get("/api/days").json()["days"] == [DAY]
    view = c.get(f"/api/day?date={DAY}").json()
    s = {x["session_id"]: x for x in view["sessions"]}
    assert set(s) == {"100000", "130000"}
    assert s["100000"]["end_kind"] == "stop_rule" and s["100000"]["virtual_pnl"] == -5.5 and s["100000"]["exits"] == 1
    assert s["130000"]["end_kind"] == "manual" and s["130000"]["source"] == "signal"
    assert all(e["source"] == "signal" for e in view["events"]) and len(view["events"]) == 6
