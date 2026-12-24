"""Local signals UI (signal-only): blocks upload/validation, replay sessions through the API, suggestions joined with
the journal, tracking upsert, summary math, CSV export, stop / one session at a time, 127.0.0.1 binding, and the
no-order scan of the new files. No MT5: replays use a seeded cache, the live path uses a fake (down) adapter."""

from __future__ import annotations

import csv
import datetime as dt
import io
import re
import time
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from alpha_engine.data.cache import CacheMeta, OhlcvCache
from alpha_engine.data.schema import Timeframe
from alpha_engine.plugins.validator import BANNED_NAMES, find_violations
from alpha_engine.signals_ui import store
from alpha_engine.signals_ui.app import create_app
from alpha_engine.signals_ui.worker import DAY_END_MESSAGE_FA, SessionManager
from alpha_engine.systems.live import Journal
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.runner import run_system_backtest
from alpha_engine.tools import signals_ui as signals_cli
from fixtures.system_bars import DAY, blocks_csv, grid_blocks, random_walk_frames

PRESET = "XAU-Blocks-Live1"
SYSTEM = PriceBlocksSystem()
ENGINE_DIR = Path(__file__).resolve().parents[1]
PKG = ENGINE_DIR / "alpha_engine" / "signals_ui"


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    def notify(self, title: str, body: str, *, kind: str) -> None:
        self.calls.append((kind, title, body))


def day_frames() -> dict[Timeframe, pd.DataFrame]:
    return random_walk_frames(seed=7, start=f"{DAY} 00:00", minutes=24 * 60, vol=0.9)


def seed_cache(data_dir: Path, frames) -> None:
    cache = OhlcvCache(data_dir)
    for tf, frame in frames.items():
        cache.write("XAUUSD.x", tf, frame, CacheMeta(symbol="XAUUSD.x", timeframe=tf.value, source="seed",
                                                     fetched_at_utc="2026-12-08T00:00:00Z"))


@pytest.fixture
def env(tmp_path, make_settings):
    data_dir = tmp_path / "data"
    seed_cache(data_dir, day_frames())
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    rec = Recorder()

    def build(**kwargs: Any) -> tuple[TestClient, SessionManager]:
        mgr = SessionManager(settings, notifier_factory=lambda: rec, echo=io.StringIO(), **kwargs)
        return TestClient(create_app(settings, mgr)), mgr

    client, mgr = build()
    yield {"client": client, "mgr": mgr, "data": data_dir, "rec": rec, "settings": settings, "build": build}
    mgr.stop(timeout=10)


def upload(client: TestClient, data: bytes, name: str = "blocks.csv"):
    return client.post("/api/blocks", files={"file": (name, data, "text/csv")})


def start_replay(client: TestClient, name: str = "blocks.csv", **extra: Any):
    return client.post("/api/session/start", json={"preset": PRESET, "blocks_file": name, "mode": "replay",
                                                   "replay_date": DAY, **extra})


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


# ------------------------------------------------------------------------------------------------ page

def test_index_page_is_offline_rtl_and_shows_the_safety_banner(env) -> None:
    r = env["client"].get("/")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    html = r.text
    assert 'dir="rtl"' in html and "فقط پیشنهاد است؛ هیچ سفارشی ارسال نمی‌شود" in html
    assert "روز تمام شد؛ فایل بلوک روز جدید را انتخاب و شروع کنید" in html
    assert "بازپخش آزمایشی" not in html and 'data-page="backtest"' in html and 'id="page-trades"' not in html
    assert "خروجی CSV" in html and "ثبت گزارش" in html and 'id="jSessions"' in html and 'id="noHedge"' in html
    assert 'id="ntToast"' in html and 'id="ntBrowser"' in html and 'id="ntSound"' in html
    assert "از این سیگنال استفاده نکردم" in html and "معاملات من" in html and 'id="runBtn"' in html
    assert 'id="displayTz"' in html and "Europe/London" in html and "خارج شدم" not in html
    assert not re.search(r"(src|href)=[\"']https?://", html)  # no CDN / remote asset: works offline


# ---------------------------------------------------------------------------------------------- blocks

def test_upload_valid_blocks_is_saved_and_listed(env) -> None:
    client, data = env["client"], env["data"]
    r = upload(client, grid_blocks())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] and body["name"] == "blocks.csv" and body["blocks_total"] == 11 and not body["replaced"]
    assert body["days"] == [DAY] and any("11 بلوک خوانده شد" in m for m in body["messages_fa"])
    saved = data / "systems" / "price_blocks" / "blocks" / "blocks.csv"
    assert saved.read_bytes() == grid_blocks()
    # today's file: the "today" count is reported
    today = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d")
    r2 = upload(client, blocks_csv([("T1", 3800.0, 3799.0, "blue"), ("T2", 3810.0, 3809.0, "red")], day=today),
                "today.csv")
    assert r2.json()["blocks_today"] == 2
    again = upload(client, grid_blocks())
    assert again.json()["replaced"] and any("جایگزین" in m for m in again.json()["messages_fa"])
    listed = {f["name"]: f for f in client.get("/api/blocks").json()}
    assert set(listed) == {"blocks.csv", "today.csv"}
    assert listed["blocks.csv"]["first_day"] == DAY == listed["blocks.csv"]["last_day"]
    assert listed["today.csv"]["blocks_today"] == 2


def test_upload_raw_body_and_unsafe_names(env) -> None:
    client, data = env["client"], env["data"]
    r = client.post("/api/blocks?filename=..%2F..%2Fevil%20name.csv", content=grid_blocks(),
                    headers={"Content-Type": "application/octet-stream"})
    assert r.status_code == 200 and r.json()["name"] == "evil_name.csv"
    assert (data / "systems" / "price_blocks" / "blocks" / "evil_name.csv").is_file()
    assert not (data / "systems" / "evil name.csv").exists()
    r2 = client.post("/api/blocks", content=grid_blocks(), headers={"Content-Type": "text/csv"})
    assert r2.json()["name"] == f"blocks_{pd.Timestamp.now(tz='UTC'):%Y-%m-%d}.csv"


@pytest.mark.parametrize(("data", "fragment"), [
    (b"block_id,valid_from,upper,lower\nA,2026-12-01 00:00,3800,3799\n", "ستون‌های لازم"),
    (b"block_id,valid_from,valid_to,upper,lower\nA,2026-12-01 00:00,2026-12-01 23:59,3790,3799\n", "کمتر از"),
    (b"", "خالی"),
])
def test_upload_invalid_blocks_is_refused_and_not_saved(env, data: bytes, fragment: str) -> None:
    r = upload(env["client"], data, "bad.csv")
    assert r.status_code == 400
    assert any(fragment in m for m in r.json()["detail"]["messages_fa"])
    assert not (env["data"] / "systems" / "price_blocks" / "blocks" / "bad.csv").exists()


# ------------------------------------------------------------------------------------- replay session

def test_replay_session_end_to_end_matches_journal_and_backtest(env) -> None:
    client, mgr, data, rec = env["client"], env["mgr"], env["data"], env["rec"]
    upload(client, grid_blocks())
    r = start_replay(client)
    assert r.status_code == 200, r.text
    assert r.json()["mode"] == "replay" and r.json()["preset"] == PRESET
    assert mgr.wait(30)
    st = client.get("/api/status").json()
    assert not st["running"] and st["ended_reason"] == "day_end" and st["mt5"]["state"] == "not_used"
    assert st["day"] == DAY and st["session_id"] == "replay-0000" and st["signal_only"] is True
    assert st["preset_names_fa"]["XAU-Blocks-Live3-S2"] == "صبور"
    assert st["preset_names_fa"]["XAU-Blocks-Live3-NC"] == "کمین" and set(st["preset_hints_fa"]) == set(st["live_presets"])

    events = client.get("/api/events?after=0").json()
    kinds = [e["kind"] for e in events["events"]]
    assert kinds[0] == "session" and "start" in kinds and "order" in kinds and "summary" in kinds
    assert events["last_seq"] == events["events"][-1]["seq"]
    later = client.get(f"/api/events?after={events['events'][2]['seq']}").json()["events"]
    assert [e["seq"] for e in later] == [e["seq"] for e in events["events"][3:]]
    assert [c[0] for c in rec.calls] == [k for k in kinds if k not in ("session", "log", "error")]  # same alerts

    jdir = data / "systems" / "price_blocks" / "live" / f"replay-{DAY}"
    journal = read_csv(jdir / "suggestions.csv")
    sug = client.get(f"/api/suggestions?date={DAY}&mode=replay").json()["suggestions"]
    assert len(sug) == len(journal) == kinds.count("order") > 0
    assert {s["order_id"] for s in sug} == {j["order_id"] for j in journal}
    assert [s["placed_utc"] for s in sug] == sorted((s["placed_utc"] for s in sug), reverse=True)  # newest first
    # the virtual outcome equals the backtest of the same day (start_mode "now" from 00:00 == whole day)
    expected = run_system_backtest(SYSTEM, "XAUUSD.x", pd.Timestamp(DAY, tz="UTC"),
                                   pd.Timestamp(DAY, tz="UTC") + pd.Timedelta(days=1),
                                   inputs={"blocks": grid_blocks()}, variant=PRESET, frames=day_frames(),
                                   params=store.session_stop_params({}))  # v9: stops only from the settings page
    closed = [s for s in sug if s["exit_utc"]]
    assert len(closed) == len(expected.trades)
    assert sum(s["virtual_pnl"] for s in closed) == pytest.approx(sum(t.net_pnl for t in expected.trades), abs=0.02)
    assert st["virtual_pnl_today"] == pytest.approx(sum(t.net_pnl for t in expected.trades), abs=0.02)
    for s in sug:
        assert s["virtual_status"] in ("tp", "sl", "eod", "closed", "cancelled", "expired", "open", "pending")
        assert s["placed_tehran"] == store.tehran(s["placed_utc"])
        ref = s["ref_price"] if s["kind"] == "MARKET" else s["entry_price"]
        assert s["risk_usd_001"] == pytest.approx(round(abs(ref - s["sl"]) * 100 * 0.01, 2))
    # the live day is untouched by a replay
    assert client.get(f"/api/suggestions?date={DAY}").json()["suggestions"] == []


def test_replay_refusals(env) -> None:
    client = env["client"]
    upload(client, grid_blocks())
    upload(client, blocks_csv([("X", 3800.0, 3799.0, "blue")], day="2026-11-30"), "other.csv")
    cases = [
        ({"preset": "V2-E", "blocks_file": "blocks.csv", "mode": "replay", "replay_date": DAY}, "مجاز نیست"),
        ({"preset": PRESET, "blocks_file": "nope.csv", "mode": "replay", "replay_date": DAY}, "پیدا نشد"),
        ({"preset": PRESET, "blocks_file": "../blocks.csv", "mode": "replay", "replay_date": DAY}, "نامعتبر"),
        ({"preset": PRESET, "blocks_file": "blocks.csv", "mode": "replay", "replay_date": "2026-11-30"},
         "در کش نیست"),
        ({"preset": PRESET, "blocks_file": "other.csv", "mode": "replay", "replay_date": DAY},
         "هیچ بلوکی برای 2026-12-01"),
        ({"preset": PRESET, "blocks_file": "blocks.csv", "mode": "replay", "replay_date": DAY, "from": "25:00"},
         "HH:MM"),
    ]
    for payload, fragment in cases:
        r = client.post("/api/session/start", json=payload)
        assert r.status_code == 400, payload
        assert any(fragment in m for m in r.json()["detail"]["messages_fa"]), (payload, r.json())
    assert not client.get("/api/status").json()["running"]


def test_only_one_session_at_a_time_and_stop(env) -> None:
    client, mgr = env["build"](replay_speed=0.05)
    try:
        upload(client, grid_blocks())
        assert start_replay(client, **{"from": "06:00"}).status_code == 200
        assert client.get("/api/status").json()["running"]
        busy = start_replay(client)
        assert busy.status_code == 409 and "در حال اجراست" in busy.json()["detail"]["messages_fa"][0]
        t0 = time.monotonic()
        st = client.post("/api/session/stop").json()
        assert time.monotonic() - t0 < 5
        assert not st["running"] and st["ended_reason"] == "stopped"
        kinds = [e["kind"] for e in client.get("/api/events").json()["events"]]
        assert "summary" in kinds  # interim summary, as on Ctrl+C
        # a new session can start after the stop
        assert start_replay(client).status_code == 200
    finally:
        mgr.stop(timeout=10)


def test_live_session_reports_mt5_down_without_crashing(env) -> None:
    class DownAdapter:
        shut = False

        def connect(self) -> Any:
            class S:
                state, server, login_masked, message = "error", "Some-Server", None, "terminal not running"

            return S()

        def shutdown(self) -> None:
            DownAdapter.shut = True

    client, mgr = env["build"](adapter_factory=DownAdapter)
    try:
        today = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d")
        upload(client, blocks_csv([("T1", 3800.0, 3799.0, "blue")], day=today), "today.csv")
        r = client.post("/api/session/start", json={"preset": PRESET, "blocks_file": "today.csv"})
        assert r.status_code == 200, r.text
        assert mgr.wait(15)
        st = client.get("/api/status").json()
        assert st["ended_reason"] == "mt5_unavailable" and st["mt5"] == {"state": "error", "login_masked": None}
        assert "Some-Server" not in str(st)  # the server name is never exposed
        assert "اتصال به ترمینال MT5 برقرار نشد" in st["message_fa"] and DownAdapter.shut
    finally:
        mgr.stop(timeout=10)


def test_day_end_message_constant() -> None:
    assert DAY_END_MESSAGE_FA == "روز تمام شد؛ فایل بلوک روز جدید را انتخاب و شروع کنید."


# --------------------------------------------------------------------------------------------- tracking

def test_track_upsert_and_validation(env) -> None:
    client, mgr, data = env["client"], env["mgr"], env["data"]
    upload(client, grid_blocks())
    start_replay(client)
    assert mgr.wait(30)
    sug = client.get(f"/api/suggestions?date={DAY}&mode=replay").json()["suggestions"]
    first = sug[0]
    base = {"date": DAY, "session_id": first["session_id"], "order_id": first["order_id"]}
    r = client.post("/api/track", json={**base, "status": "taken", "actual_entry": 3801.5, "actual_pnl_usd": 4.2,
                                        "note": "=cmd ورود دستی"})
    assert r.status_code == 200 and not r.json()["replaced"]
    r2 = client.post("/api/track", json={**base, "status": "taken", "actual_exit": 3805.0, "actual_pnl_usd": 3.9})
    assert r2.json()["replaced"]
    rows = read_csv(data / "systems" / "price_blocks" / "live" / "tracking.csv")
    assert len(rows) == 1 and rows[0]["actual_pnl_usd"] == "3.9" and rows[0]["actual_entry"] == ""
    assert tuple(rows[0]) == store.TRACK_COLUMNS
    client.post("/api/track", json={**base, "status": "taken", "note": "=cmd"})
    assert read_csv(data / "systems" / "price_blocks" / "live" / "tracking.csv")[0]["note"] == "'=cmd"
    if len(sug) > 1:
        client.post("/api/track", json={"date": DAY, "session_id": sug[1]["session_id"],
                                        "order_id": sug[1]["order_id"], "status": "skipped"})
        assert len(read_csv(data / "systems" / "price_blocks" / "live" / "tracking.csv")) == 2
    joined = {s["order_id"]: s for s in client.get(f"/api/suggestions?date={DAY}&mode=replay").json()["suggestions"]}
    assert joined[first["order_id"]]["track_status"] == "taken"
    # unknown suggestion / bad status / bad date
    assert client.post("/api/track", json={**base, "order_id": "NOPE", "status": "taken"}).status_code == 400
    assert client.post("/api/track", json={**base, "status": "maybe"}).status_code == 422
    assert client.post("/api/track", json={**base, "date": "08/12/2026", "status": "taken"}).status_code == 400
    assert not list((data / "systems" / "price_blocks" / "live").glob(".tracking.csv.*.tmp"))  # no temp left


# ---------------------------------------------------------------------------------------- summary/export

def _write_worked_example(data: Path) -> None:
    """The store docstring's example: A TP +9.66, B SL -6.34, C cancelled; A and B taken, C skipped."""
    day = dt.date(2026, 12, 7)  # Monday, ISO week 2026-W50
    j = Journal(Journal.dir_for(data, "price_blocks", day, replay=False), "101500")
    j.write_session({"session_id": "101500", "costs": {"contract_size": 100.0}})
    for oid, side in (("A", "buy"), ("B", "sell"), ("C", "buy")):
        j.suggestion({"phase": "live", "order_id": oid, "placed_utc": f"2026-12-07T10:{ord(oid) - 50}:00Z",
                      "strategy": "S1", "block": "X", "side": side, "kind": "MARKET", "ref_price": 3800.0,
                      "sl": 3796.0 if side == "buy" else 3804.0, "tp": 3806.0 if side == "buy" else 3794.0,
                      "volume": 0.01})
    j.event({"phase": "live", "event": "fill", "order_id": "A", "time_utc": "2026-12-07T10:16:00Z", "price": 3800.1})
    j.event({"phase": "live", "event": "exit", "order_id": "A", "time_utc": "2026-12-07T11:00:00Z", "price": 3806.0,
             "net_pnl": 9.66, "reason": "TP"})
    j.event({"phase": "live", "event": "fill", "order_id": "B", "time_utc": "2026-12-07T10:17:00Z", "price": 3800.0})
    j.event({"phase": "live", "event": "exit", "order_id": "B", "time_utc": "2026-12-07T12:00:00Z", "price": 3804.0,
             "net_pnl": -6.34, "reason": "SL"})
    j.event({"phase": "live", "event": "cancel", "order_id": "C", "time_utc": "2026-12-07T10:30:00Z",
             "reason": "breakout"})
    for oid, status, pnl in (("A", "taken", 8.5), ("B", "taken", -7.0), ("C", "skipped", None)):
        store.upsert_tracking(data, "price_blocks", {"date": "2026-12-07", "session_id": "101500", "order_id": oid,
                                                     "status": status, "actual_pnl_usd": pnl})
    # a second day in the same ISO week, one untracked open position
    j2 = Journal(Journal.dir_for(data, "price_blocks", dt.date(2026, 12, 8), replay=False), "080000")
    j2.suggestion({"phase": "live", "order_id": "D", "placed_utc": "2026-12-08T08:15:00Z", "side": "buy",
                   "kind": "LIMIT", "entry_price": 3790.0, "sl": 3787.5, "tp": 3795.0, "volume": 0.01})
    j2.event({"phase": "live", "event": "fill", "order_id": "D", "time_utc": "2026-12-08T08:20:00Z", "price": 3790.0})


def test_summary_math_matches_the_worked_example(env) -> None:
    client, data = env["client"], env["data"]
    _write_worked_example(data)
    r = client.get("/api/summary?from=2026-12-01&to=2026-12-08")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["from"] == "2026-12-01" and body["to"] == "2026-12-08"
    d7 = next(d for d in body["days"] if d["key"] == "2026-12-07")
    assert (d7["suggestions"], d7["taken"], d7["skipped"], d7["untracked"]) == (3, 2, 1, 0)
    assert (d7["virtual_wins"], d7["virtual_losses"], d7["virtual_closed"]) == (1, 1, 2)
    assert d7["virtual_net"] == pytest.approx(3.32) and d7["win_rate"] == pytest.approx(0.5)
    assert d7["actual_net"] == pytest.approx(1.50) and d7["virtual_net_taken"] == pytest.approx(3.32)
    assert d7["diff_actual_vs_virtual"] == pytest.approx(-1.82)
    d8 = next(d for d in body["days"] if d["key"] == "2026-12-08")
    assert d8["suggestions"] == 1 and d8["untracked"] == 1 and d8["win_rate"] is None and d8["virtual_net"] == 0
    assert [w["key"] for w in body["weeks"]] == ["2026-W50"]
    assert body["weeks"][0]["suggestions"] == 4 and body["weeks"][0]["virtual_net"] == pytest.approx(3.32)
    assert body["total"]["actual_net"] == pytest.approx(1.5)
    # outcomes and risk/reward of the joined rows
    rows = {s["order_id"]: s for s in client.get("/api/suggestions?date=2026-12-07").json()["suggestions"]}
    assert rows["A"]["virtual_status"] == "tp" and rows["B"]["virtual_status"] == "sl"
    assert rows["C"]["virtual_status"] == "cancelled" and rows["C"]["cancel_reason"] == "breakout"
    assert rows["A"]["risk_usd_001"] == pytest.approx(4.0) and rows["A"]["reward_usd_001"] == pytest.approx(6.0)
    d = client.get("/api/suggestions?date=2026-12-08").json()["suggestions"][0]
    assert d["virtual_status"] == "open" and d["risk_usd_001"] == pytest.approx(2.5)
    assert d["placed_tehran"] == "11:45"
    assert client.get("/api/summary?from=2026-12-08&to=2026-12-01").status_code == 400


def test_export_csv_columns_and_rows(env) -> None:
    client, data = env["client"], env["data"]
    _write_worked_example(data)
    r = client.get("/api/export.csv?from=2026-12-01&to=2026-12-08")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    assert r.content.startswith("﻿".encode())
    rows = list(csv.DictReader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert tuple(rows[0]) == store.EXPORT_COLUMNS
    assert [x["order_id"] for x in rows] == ["A", "B", "C", "D"]  # oldest first
    a = rows[0]
    assert a["virtual_status"] == "tp" and a["virtual_pnl"] == "9.66" and a["track_status"] == "taken"
    assert a["actual_pnl_usd"] == "8.5" and a["placed_tehran"] == "13:45"
    assert client.get("/api/export.csv?from=2026-12-09&to=2026-12-10").content.decode("utf-8-sig").strip() == \
        ",".join(store.EXPORT_COLUMNS)


# --------------------------------------------------------------------------------------------- safety

def test_post_from_a_foreign_origin_is_refused(env) -> None:
    client = env["client"]
    r = client.post("/api/session/stop", headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    assert client.post("/api/session/stop", headers={"Origin": "http://127.0.0.1:8765"}).status_code == 200
    assert client.post("/api/session/stop", headers={"Origin": "http://localhost:8765"}).status_code == 200
    assert client.get("/api/status").status_code == 200
    # P7: a request with a foreign Origin is never the local admin (DNS rebinding), not even a GET
    assert client.get("/api/status", headers={"Origin": "http://evil.example"}).status_code == 401


def test_cli_binds_to_localhost_only(env, monkeypatch) -> None:
    seen: dict[str, Any] = {}
    opened: list[str] = []

    def fake_serve(app, host, port) -> None:
        seen.update(app=app, host=host, port=port)

    assert signals_cli.HOST == "127.0.0.1" and signals_cli.DEFAULT_PORT == 8765
    assert signals_cli.run(["--no-browser", "--no-toast"], settings=env["settings"], serve=fake_serve,
                           open_browser=opened.append) == 0
    assert seen["host"] == "127.0.0.1" and seen["port"] == 8765 and opened == []
    assert signals_cli.run(["--port", "8799", "--no-browser", "--no-toast"], settings=env["settings"],
                           serve=fake_serve) == 0
    assert seen["port"] == 8799 and seen["host"] == "127.0.0.1"
    assert signals_cli.build_parser().parse_args([]).host is None  # default: SIGNALS_UI_HOST or 127.0.0.1 (P7)
    assert signals_cli.run(["--port", "80", "--no-browser"], settings=env["settings"], serve=fake_serve) == 2


def test_tehran_time_is_utc_plus_0330() -> None:
    assert store.tehran("2026-12-08T10:30:00Z") == "14:00"
    assert store.tehran("2026-12-08T22:00:00Z") == "01:30"
    assert store.tehran(None) == ""


def test_new_files_are_scanned_and_contain_no_order_calls() -> None:
    from test_no_order_calls import EXCLUDED_FILES, iter_python_files

    scanned = set(iter_python_files(ENGINE_DIR, exclude_files=EXCLUDED_FILES))
    new = [PKG / "__init__.py", PKG / "app.py", PKG / "worker.py", PKG / "store.py",
           ENGINE_DIR / "alpha_engine" / "tools" / "signals_ui.py", Path(__file__).resolve()]
    for path in new:
        assert path in scanned, path
        assert find_violations(path) == [], path
    html = (PKG / "static" / "index.html").read_text(encoding="utf-8")
    assert not [n for n in BANNED_NAMES if re.search(rf"\b{re.escape(n)}\b", html)]
    bat = (ENGINE_DIR.parent / "scripts" / "alpha_signals.bat").read_text(encoding="utf-8")
    assert "alpha_engine.tools.signals_ui" in bat and "if not defined DEV_MODE set DEV_MODE=false" in bat


# ------------------------------------------------------------------ run_live hooks used by the UI worker

def test_run_live_should_stop_and_observable_state(tmp_path) -> None:
    from test_systems_live import FakeClock, FakeMt5Feed, make_runner

    from alpha_engine.systems.live import LiveLoopState, run_live

    frames = day_frames()
    clock = FakeClock(pd.Timestamp(f"{DAY} 02:07:30", tz="UTC"))
    feed = FakeMt5Feed(frames, clock, down=(pd.Timestamp(f"{DAY} 03:00", tz="UTC"),
                                            pd.Timestamp(f"{DAY} 03:20", tz="UTC")))
    runner = make_runner(tmp_path, start="02:07", replay=False, notifier=Recorder())
    runner.started_at = clock()
    state = LiveLoopState()
    stop_at = pd.Timestamp(f"{DAY} 05:00", tz="UTC")
    run_live(runner, feed, clock=clock, sleep=clock.sleep, out=io.StringIO(), state=state,  # type: ignore[arg-type]
             should_stop=lambda: clock() >= stop_at)
    assert state.stopped and not runner.finished and runner.warmed_up
    assert stop_at <= clock() < stop_at + pd.Timedelta(minutes=1)
    assert state.last_poll_at is not None and state.next_poll_at is not None and state.polls > 0
    assert state.errors >= 1 and state.last_error is None  # the outage was seen, then cleared on reconnect
    assert runner.until is not None and runner.until <= stop_at
    # stop before anything: no poll at all
    # while MT5 is down the error is visible to the UI
    clock3 = FakeClock(pd.Timestamp(f"{DAY} 02:07:30", tz="UTC"))
    feed3 = FakeMt5Feed(frames, clock3, down=(pd.Timestamp(f"{DAY} 02:00", tz="UTC"),
                                              pd.Timestamp(f"{DAY} 23:00", tz="UTC")))
    runner3 = make_runner(tmp_path / "c", start="02:07", replay=False, notifier=Recorder())
    state3 = LiveLoopState()
    run_live(runner3, feed3, clock=clock3, sleep=clock3.sleep, out=io.StringIO(), state=state3,  # type: ignore[arg-type]
             should_stop=lambda: clock3() >= stop_at)
    assert state3.stopped and state3.last_error == "MT5 is not connected" and state3.down_since is not None
    runner2 = make_runner(tmp_path / "b", start="02:07", replay=False, notifier=Recorder())
    state2 = LiveLoopState()
    assert run_live(runner2, feed, clock=clock, sleep=clock.sleep, out=io.StringIO(), state=state2,  # type: ignore[arg-type]
                    should_stop=lambda: True) == []
    assert state2.stopped and state2.polls == 0 and not runner2.warmed_up


# ------------------------------------------------------------------------------------- live v2 (2026-12-09)

def test_settings_api_roundtrip_and_refusals(env) -> None:
    client = env["client"]
    assert client.get("/api/settings").json()["max_open_risk_pct"] == 10.0
    r = client.post("/api/settings", json={"initial_balance": 400, "max_open_risk_pct": 2.5,
                                           "preset": "XAU-Blocks-Live2"})
    assert r.status_code == 200 and r.json()["initial_balance"] == 400.0
    assert client.get("/api/settings").json()["preset"] == "XAU-Blocks-Live2"
    assert client.post("/api/settings", json={"preset": "V2-E"}).status_code == 400
    assert client.post("/api/settings", json={"max_open_risk_pct": 500}).status_code == 422


def test_replay_uses_saved_account_settings_and_reports_market(env) -> None:
    client, mgr = env["client"], env["mgr"]
    upload(client, grid_blocks())
    client.post("/api/settings", json={"initial_balance": 250, "max_open_risk_pct": 4})
    r = client.post("/api/session/start", json={"preset": "XAU-Blocks-Live2", "blocks_file": "blocks.csv",
                                                "mode": "replay", "replay_date": DAY})
    assert r.status_code == 200, r.text
    assert mgr.wait(30)
    st = client.get("/api/status").json()
    assert st["overrides"] == {"initial_balance": 250.0, "max_open_risk_pct": 4.0, "risk_pct": 2.0, "daily_loss_limit": True,
                               "max_consecutive_losses": 2, "max_daily_losses": 3, "daily_loss_stop_pct": 0.0,
                               "daily_profit_stop_pct": 0.0, "daily_stop_open_risk": False, "no_hedge": False}  # default stop rules
    assert st["day_guard"] == {"enabled": False}  # shared daily limit off by default
    assert st["market"] is not None and st["market"]["initial_balance"] == 250.0
    assert client.post("/api/session/refresh").status_code == 200  # no live session: just the status


def test_track_closed_status_is_accepted(env) -> None:
    client, mgr = env["client"], env["mgr"]
    upload(client, grid_blocks())
    start_replay(client)
    assert mgr.wait(30)
    rows = client.get(f"/api/suggestions?date={DAY}&mode=replay").json()["suggestions"]
    assert rows
    s = rows[0]
    r = client.post("/api/track", json={"date": DAY, "session_id": s["session_id"], "order_id": s["order_id"],
                                        "status": "closed", "actual_entry": 3800.0, "actual_exit": 3801.0})
    assert r.status_code == 200, r.text
    sign = 1 if s["side"] == "buy" else -1
    assert r.json()["row"]["actual_pnl_usd"] == pytest.approx(sign * 1.0)


# ------------------------------------------------------------------------------------- ui v3 (2026-12-10)

def test_display_time_zone_setting_roundtrip_and_refusal(env) -> None:
    client = env["client"]
    assert client.get("/api/settings").json()["display_tz"] == "Asia/Tehran"
    r = client.post("/api/settings", json={"display_tz": "Europe/London"})
    assert r.status_code == 200 and r.json()["display_tz"] == "Europe/London"
    assert client.get("/api/settings").json()["display_tz"] == "Europe/London"
    bad = client.post("/api/settings", json={"display_tz": "Mars/Olympus"})
    assert bad.status_code == 400 and client.get("/api/settings").json()["display_tz"] == "Europe/London"
    # other settings are kept when only the zone changes
    client.post("/api/settings", json={"initial_balance": 300})
    assert client.get("/api/settings").json()["display_tz"] == "Europe/London"


def test_suggestion_detail_has_block_bounds_rules_and_own_events(env) -> None:
    client, mgr = env["client"], env["mgr"]
    upload(client, grid_blocks())
    start_replay(client)
    assert mgr.wait(30)
    rows = client.get(f"/api/suggestions?date={DAY}&mode=replay").json()["suggestions"]
    assert rows
    s = rows[0]
    q = f"/api/suggestion?date={DAY}&session_id={s['session_id']}&order_id={s['order_id']}&mode=replay"
    r = client.get(q)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["suggestion"]["order_id"] == s["order_id"] and d["suggestion"]["reason_fa"]
    block = d["block"]
    assert block["found"] and block["id"] == s["block"] and block["lower"] < block["upper"]
    assert block["parts"] == s["block"].split("+")
    assert d["events"] and d["events"][0]["event"] == "order"
    assert all(e["event"] in ("order", "fill", "exit", "cancel", "expire") for e in d["events"])
    assert d["session"]["preset"] == PRESET and "rr" in d["session"]["params"]
    missing = client.get(f"/api/suggestion?date={DAY}&session_id=x&order_id=y&mode=replay")
    assert missing.status_code == 404
    assert client.get("/api/suggestion?date=bad&session_id=x&order_id=y").status_code == 400


def test_skipped_suggestion_leaves_the_active_list_and_keeps_virtual_result(env) -> None:
    client, mgr = env["client"], env["mgr"]
    upload(client, grid_blocks())
    start_replay(client)
    assert mgr.wait(30)
    s = client.get(f"/api/suggestions?date={DAY}&mode=replay").json()["suggestions"][0]
    r = client.post("/api/track", json={"date": DAY, "session_id": s["session_id"], "order_id": s["order_id"],
                                        "status": "skipped"})
    assert r.status_code == 200, r.text
    again = [x for x in client.get(f"/api/suggestions?date={DAY}&mode=replay").json()["suggestions"]
             if x["order_id"] == s["order_id"] and x["session_id"] == s["session_id"]][0]
    assert again["track_status"] == "skipped" and again["virtual_status"] == s["virtual_status"]


# ---------------------------------------------------------------------------------- session auto-stop rules

ALL_OFF = {"stop_consec_enabled": False, "stop_losses_enabled": False, "stop_loss_pct_enabled": False,
           "stop_profit_pct_enabled": False}


def test_session_stop_params_mapping_and_validation(env) -> None:
    client = env["client"]
    assert store.session_stop_params({}) == {"daily_loss_limit": True, "max_consecutive_losses": 2,
                                             "max_daily_losses": 3, "daily_loss_stop_pct": 0.0,
                                             "daily_profit_stop_pct": 0.0, "daily_stop_open_risk": False, "no_hedge": False}
    assert store.session_stop_params({"stop_losses_enabled": False, "stop_loss_pct_enabled": True,
                                      "stop_loss_pct": 3}) == {
        "daily_loss_limit": True, "max_consecutive_losses": 2, "max_daily_losses": 0, "daily_loss_stop_pct": 3.0,
        "daily_profit_stop_pct": 0.0, "daily_stop_open_risk": False, "no_hedge": False}
    assert store.session_stop_params(ALL_OFF)["daily_loss_limit"] is False
    r = client.post("/api/settings", json={"stop_consec_count": 4, "stop_profit_pct_enabled": True,
                                           "stop_profit_pct": 2.5})
    assert r.status_code == 200 and r.json()["stop_consec_count"] == 4 and r.json()["stop_profit_pct"] == 2.5
    got = client.get("/api/settings").json()
    assert got["stop_profit_pct_enabled"] is True and got["stop_losses_count"] == 3
    for bad in ({"stop_consec_count": 0}, {"stop_losses_count": 2.5}, {"stop_loss_pct": 0}, {"stop_loss_pct": 150}):
        assert client.post("/api/settings", json=bad).status_code == 400, bad


def _replay_events(env, settings: dict[str, Any], from_: str = "00:00") -> tuple[str, list[dict[str, str]]]:
    client, mgr = env["client"], env["mgr"]
    assert client.post("/api/settings", json={"initial_balance": 1000, **ALL_OFF, **settings}).status_code == 200
    r = start_replay(client, **{"from": from_})
    assert r.status_code == 200, r.text
    assert mgr.wait(30)
    sid = client.get("/api/status").json()["session_id"]
    jdir = Journal.dir_for(env["data"], SYSTEM.name, dt.date.fromisoformat(DAY), replay=True)
    return sid, [e for e in read_csv(jdir / "events.csv") if e["session_id"] == sid]


def test_stop_rules_follow_settings_and_belong_to_one_session(env) -> None:
    upload(env["client"], grid_blocks())
    _, free = _replay_events(env, {})  # every rule off: never stops
    assert not [e for e in free if e["event"] == "daily_stop"]
    losses = [e for e in free if e["event"] == "exit" and float(e["net_pnl"]) < 0]
    assert losses, "fixture day must have a losing trade"
    first_loss = pd.Timestamp(losses[0]["time_utc"])

    # one loss in a row stops the session at the first loss; nothing new is suggested after it
    _, ev = _replay_events(env, {"stop_consec_enabled": True, "stop_consec_count": 1})
    stops = [e for e in ev if e["event"] == "daily_stop"]
    assert len(stops) == 1 and stops[0]["reason"] == "daily_loss_limit"
    assert "در این جلسه" in stops[0]["message_fa"] and "1 ضرر پشت‌سرهم" in stops[0]["message_fa"]
    stop_at = pd.Timestamp(stops[0]["time_utc"])
    assert stop_at >= first_loss
    assert not [e for e in ev if e["event"] == "order" and pd.Timestamp(e["time_utc"]) > stop_at]

    # a NEW session later the same day starts counting from zero: it is not halted by the first session's stop
    later = (stop_at + pd.Timedelta(minutes=15)).floor("15min")
    if later.date() == stop_at.date():
        _, ev2 = _replay_events(env, {"stop_consec_enabled": True, "stop_consec_count": 1},
                                from_=later.strftime("%H:%M"))
        free_after = [e for e in free if e["event"] == "order" and pd.Timestamp(e["time_utc"]) >= later]
        stop2 = [pd.Timestamp(e["time_utc"]) for e in ev2 if e["event"] == "daily_stop"]
        orders2 = [e for e in ev2 if e["event"] == "order" and e["phase"] != "warmup"]
        assert not stop2 or stop2[0] > later
        if free_after:
            assert orders2, "the second session must suggest again"

    # % of the balance (1000) on the session's running net P&L: just past its worst dip -> "loss"; just below its
    # best peak -> "profit"; the stop comes at the exit that crosses the line
    nets = [float(e["net_pnl"]) for e in free if e["event"] == "exit"]
    running = pd.Series(nets).cumsum()
    checked = 0
    for rule, extreme, reason, label in (("stop_loss_pct", -running.min(), "loss", "حد ضرر جلسه"),
                                         ("stop_profit_pct", running.max(), "profit", "حد سود جلسه")):
        if extreme < 1.2:  # 0.1 % of 1000 = $1 is the smallest rule
            continue
        pct = round(extreme * 0.9 / 1000 * 100, 2)
        _, ev3 = _replay_events(env, {f"{rule}_enabled": True, rule: pct})
        stops3 = [e for e in ev3 if e["event"] == "daily_stop"]
        assert len(stops3) == 1 and stops3[0]["reason"] == reason, (rule, pct, stops3)
        assert f"{label} ({pct:g}٪ موجودی)" in stops3[0]["message_fa"]
        checked += 1
    assert checked, "fixture day must move the session P&L by at least $1.2"


# ------------------------------------------------------------- actual volume, SL moves, short history

def _write_trailed_example(data: Path) -> None:
    """One buy filled at 3800, trailed twice (0.5R -> entry, 1R -> +0.5R), still open."""
    j = Journal(Journal.dir_for(data, "price_blocks", dt.date(2026, 12, 7), replay=False), "101500")
    j.write_session({"session_id": "101500", "costs": {"contract_size": 100.0}})
    j.suggestion({"phase": "live", "order_id": "T", "placed_utc": "2026-12-07T10:00:00Z", "side": "buy",
                  "kind": "MARKET", "ref_price": 3800.0, "sl": 3796.0, "tp": "", "volume": 0.05})
    j.event({"phase": "live", "event": "fill", "order_id": "T", "time_utc": "2026-12-07T10:01:00Z", "price": 3800.0})
    j.event({"phase": "live", "event": "modify", "order_id": "T", "time_utc": "2026-12-07T10:20:00Z",
             "price": 3802.0, "sl": 3800.0, "tp": "", "reason": "0.5R"})
    j.event({"phase": "live", "event": "modify", "order_id": "T", "time_utc": "2026-12-07T10:40:00Z",
             "price": 3804.0, "sl": 3802.0, "tp": "", "reason": "1R"})


def test_actual_volume_roundtrip_and_closed_pnl_uses_it(env) -> None:
    client, data = env["client"], env["data"]
    _write_worked_example(data)
    base = {"date": "2026-12-07", "session_id": "101500", "order_id": "A"}
    r = client.post("/api/track", json={**base, "status": "closed", "actual_entry": 3800.0, "actual_exit": 3806.0,
                                        "actual_volume": 0.03})
    assert r.status_code == 200, r.text
    row = next(x for x in read_csv(store.tracking_path(data, "price_blocks")) if x["order_id"] == "A")
    assert row["actual_volume"] == "0.03" and row["actual_pnl_usd"] == "18.0"  # 6 * 100 * 0.03, not 0.01
    joined = {s["order_id"]: s for s in client.get("/api/suggestions?date=2026-12-07").json()["suggestions"]}
    assert joined["A"]["actual_volume"] == pytest.approx(0.03)
    assert client.post("/api/track", json={**base, "status": "taken", "actual_volume": 0}).status_code == 422
    assert client.post("/api/track", json={**base, "status": "taken", "actual_volume": -1}).status_code == 422


def test_old_tracking_file_without_actual_volume_still_reads(env) -> None:
    client, data = env["client"], env["data"]
    _write_worked_example(data)
    path = store.tracking_path(data, "price_blocks")
    old_cols = [c for c in store.TRACK_COLUMNS if c != "actual_volume"]
    rows = read_csv(path)
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=old_cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    joined = {s["order_id"]: s for s in client.get("/api/suggestions?date=2026-12-07").json()["suggestions"]}
    assert joined["A"]["track_status"] == "taken" and joined["A"]["actual_volume"] is None
    assert client.get("/api/summary?from=2026-12-07&to=2026-12-07").json()["total"]["actual_net"] == pytest.approx(1.5)
    # the next write upgrades the file to the new columns
    client.post("/api/track", json={"date": "2026-12-07", "session_id": "101500", "order_id": "A",
                                    "status": "taken", "actual_volume": 0.02})
    assert tuple(read_csv(path)[0]) == store.TRACK_COLUMNS


def test_sl_moves_give_current_levels_and_detail_has_them(env) -> None:
    client, data = env["client"], env["data"]
    _write_trailed_example(data)
    s = client.get("/api/suggestions?date=2026-12-07").json()["suggestions"][0]
    assert s["virtual_status"] == "open" and s["moves"] == 2
    assert s["cur_sl"] == pytest.approx(3802.0) and s["cur_tp"] is None
    assert s["last_move_r"] == "1R" and s["last_move_utc"] == "2026-12-07T10:40:00Z"
    d = client.get("/api/suggestion?date=2026-12-07&session_id=101500&order_id=T").json()
    assert [e["event"] for e in d["events"]].count("modify") == 2
    # the user confirms the move: the confirmed SL now equals the trail's level
    client.post("/api/track", json={"date": "2026-12-07", "session_id": "101500", "order_id": "T",
                                    "status": "taken", "actual_sl": 3802.0, "actual_volume": 0.05})
    s = client.get("/api/suggestions?date=2026-12-07").json()["suggestions"][0]
    assert s["actual_sl"] == pytest.approx(s["cur_sl"])


def test_trail_exit_maps_to_its_own_status(env) -> None:
    client, data = env["client"], env["data"]
    _write_trailed_example(data)
    j = Journal(Journal.dir_for(data, "price_blocks", dt.date(2026, 12, 7), replay=False), "101500")
    j.event({"phase": "live", "event": "exit", "order_id": "T", "time_utc": "2026-12-07T11:00:00Z",
             "price": 3802.0, "net_pnl": 9.3, "reason": "TRAIL"})
    s = client.get("/api/suggestions?date=2026-12-07").json()["suggestions"][0]
    assert s["virtual_status"] == "trail" and s["virtual_pnl"] == pytest.approx(9.3)


def test_page_has_the_action_marker_and_newest_first_history() -> None:
    html = (Path(store.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
    assert "fVol" in html and "actual_volume" in html
    assert 'data-act="ack"' in html and "moveNeeded" in html and "اقدام: SL" in html
    assert "<th>شناسه</th>" not in html and "<th>دلیل</th>" not in html
    assert "localeCompare(a.time_utc" in html  # history sorted newest first


# ---------------------------------------------------- restart on the same day: continue the last session

def test_continued_session_rows_replace_the_old_ones_and_keep_tracking(env) -> None:
    client, data = env["client"], env["data"]
    day = dt.date(2026, 12, 7)
    folder = Journal.dir_for(data, "price_blocks", day, replay=False)
    a = Journal(folder, "100000")
    a.write_session({"session_id": "100000", "costs": {"contract_size": 100.0}})
    for oid in ("X", "Y"):
        a.suggestion({"phase": "live", "order_id": oid, "placed_utc": "2026-12-07T10:15:00Z", "side": "buy",
                      "kind": "MARKET", "ref_price": 3800.0, "market_bid": 3800.0, "sl": 3796.0, "volume": 0.02})
    a.event({"phase": "live", "event": "fill", "order_id": "X", "time_utc": "2026-12-07T10:15:00Z", "price": 3800.1})
    b = Journal(folder, "120000")
    b.write_session({"session_id": "120000", "costs": {"contract_size": 100.0}, "continues": ["100000"]})
    b.suggestion({"phase": "warmup", "order_id": "X", "placed_utc": "2026-12-07T10:15:00Z", "side": "buy",
                  "kind": "MARKET", "ref_price": 3811.0, "market_bid": 3811.0, "sl": 3796.0, "volume": 0.02})
    b.event({"phase": "warmup", "event": "fill", "order_id": "X", "time_utc": "2026-12-07T10:15:00Z", "price": 3800.1})
    b.event({"phase": "live", "event": "exit", "order_id": "X", "time_utc": "2026-12-07T12:30:00Z", "price": 3804.0,
             "net_pnl": 7.8, "reason": "TRAIL"})
    b.suggestion({"phase": "live", "order_id": "Z", "placed_utc": "2026-12-07T12:15:00Z", "side": "sell",
                  "kind": "LIMIT", "entry_price": 3810.0, "sl": 3813.0, "volume": 0.03})
    store.upsert_tracking(data, "price_blocks", {"date": "2026-12-07", "session_id": "100000", "order_id": "X",
                                                 "status": "taken", "actual_volume": 0.02, "actual_entry": 3800.2})
    rows = {(s["session_id"], s["order_id"]): s
            for s in client.get("/api/suggestions?date=2026-12-07").json()["suggestions"]}
    assert set(rows) == {("120000", "X"), ("100000", "Y"), ("120000", "Z")}  # one row per order
    x = rows[("120000", "X")]
    assert x["continued_from"] == "100000" and x["ref_price"] == pytest.approx(3800.0)  # original placement
    assert x["track_status"] == "taken" and x["actual_volume"] == pytest.approx(0.02)  # report carried over
    assert x["virtual_status"] == "trail"  # the new session's outcome
    s = client.get("/api/summary?from=2026-12-07&to=2026-12-07").json()["total"]
    assert s["suggestions"] == 3
    # open orders + the candidate of a later restart
    assert store.open_orders(folder, "100000") == ["X"]
    assert store.open_orders(folder, "120000") == []


def _previous_session(env, overrides=None):
    from alpha_engine.signals_ui.worker import build_live_runner

    today = pd.Timestamp.now(tz="UTC").floor("D")
    data = env["data"]
    path = store.resolve_blocks_file(data, "price_blocks", "today.csv")
    prev, _ = build_live_runner(PriceBlocksSystem(), preset=PRESET, symbol="XAUUSD.x",
                                inputs=_load_inputs(path), settings=env["settings"], notifier=Recorder(),
                                now=today + pd.Timedelta(seconds=1), overrides=overrides)
    prev.journal.write_session(prev.session_info())
    prev.journal.event({"phase": "live", "event": "order", "order_id": "S1-T1-1", "time_utc": iso_today(today)})
    return prev


def _load_inputs(path):
    from alpha_engine.systems.runner import load_inputs

    return load_inputs(PriceBlocksSystem(), {"blocks": path})


def iso_today(today) -> str:
    return (today + pd.Timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_restart_asks_then_continues_or_refuses(env) -> None:
    from alpha_engine.signals_ui.worker import StartRefused

    class DownAdapter:
        def connect(self) -> Any:
            class S:
                state, server, login_masked, message = "error", "X", None, "terminal not running"

            return S()

        def shutdown(self) -> None:
            pass

    client, mgr = env["build"](adapter_factory=DownAdapter)
    try:
        today = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d")
        upload(client, blocks_csv([("T1", 3800.0, 3799.0, "blue")], day=today), "today.csv")
        prev = _previous_session(env)
        r = mgr.start(preset=PRESET, blocks_file="today.csv", resume="ask")
        c = r["choice_needed"]
        assert not r["running"] and c["continuable"] and c["continues"] == [prev.journal.session_id] and c["open"] == 1
        r = mgr.start(preset=PRESET, blocks_file="today.csv", resume="continue")
        assert r.get("choice_needed") is None and mgr._runner.start_mode == "continue"
        assert mgr._runner.run.start == prev.run.start and mgr._runner.continues == (prev.journal.session_id,)
        assert mgr.wait(15)
        # other settings: continuing is not allowed (and the API asks before starting)
        r = client.post("/api/session/start", json={"preset": PRESET, "blocks_file": "today.csv", "resume": "ask",
                                                    "initial_balance": 4321.0})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["running"] is False and body["choice_needed"]["continuable"] is False
        assert body["choice_needed"]["reasons_fa"]
        with pytest.raises(StartRefused):
            mgr.start(preset=PRESET, blocks_file="today.csv", resume="continue", overrides={"initial_balance": 4321.0})
        # a fresh start never asks
        mgr.wait(15)
        body = client.post("/api/session/start", json={"preset": PRESET, "blocks_file": "today.csv"}).json()
        assert body.get("choice_needed") is None and body["session_id"] and mgr._runner.start_mode == "now"
    finally:
        mgr.stop(timeout=10)
