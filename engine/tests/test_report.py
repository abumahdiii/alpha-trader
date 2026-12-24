"""Account report (P2): date + hour filters in the page's zone (midnight-crossing, DST), virtual vs real columns,
multi-part signals, partial fills / closes, swap and commission apart, open positions, the balance curve, filters,
CSV, and the read-only deal-history child. No MT5: fixture journals and a fake deals source."""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from alpha_engine import account_history
from alpha_engine.account_history import ROBOT_MAGIC, CachedDeals, fetch_deals, read_history, server_model
from alpha_engine.consoles import Console
from alpha_engine.data.timezone import OffsetFit, OffsetModel
from alpha_engine.signals_ui import store
from alpha_engine.signals_ui.app import create_app
from alpha_engine.signals_ui.report import Window, combine, deal_positions, metrics, virtual_legs
from alpha_engine.signals_ui.worker import SessionManager
from alpha_engine.systems.live import Journal

SYSTEM = "price_blocks"
UTC = dt.timezone.utc


# ------------------------------------------------------------------------------------------------ fixtures

def vtrade(data: Path, sid: str, oid: str, fill: str, exit_: str | None, net: float | None, *, block: str = "B1",
           side: str = "buy", preset: str = "P1", placed: str | None = None, volume: float = 0.01,
           folder_day: str | None = None) -> None:
    """One live suggestion (MARKET, ref 3800, SL 5 $ away -> risk 5 $ per 0.01) with its virtual fill / exit."""
    day = dt.date.fromisoformat(folder_day or (placed or fill)[:10])
    j = Journal(Journal.dir_for(data, SYSTEM, day, replay=False), sid)
    j.suggestion({"phase": "live", "order_id": oid, "placed_utc": placed or fill, "strategy": "S1", "block": block,
                  "side": side, "kind": "MARKET", "ref_price": 3800.0, "sl": 3795.0 if side == "buy" else 3805.0,
                  "tp": None, "volume": volume, "preset": preset})
    j.event({"phase": "live", "event": "fill", "order_id": oid, "time_utc": fill, "price": 3800.0})
    if exit_ is not None:
        j.event({"phase": "live", "event": "exit", "order_id": oid, "time_utc": exit_, "price": 3801.0,
                 "net_pnl": net, "reason": "TP" if (net or 0) > 0 else "SL"})


def write_worked_example(data: Path) -> None:
    """The report.py docstring example (Tehran, 22:00-02:00, 12-01..12-02)."""
    vtrade(data, "s1", "T1", "2026-12-01T19:00:00Z", "2026-12-01T20:00:00Z", 10.0)
    vtrade(data, "s2", "T2", "2026-12-01T21:00:00Z", "2026-12-01T21:30:00Z", -4.0)
    vtrade(data, "s3", "T3", "2026-12-02T20:00:00Z", "2026-12-02T20:30:00Z", 6.0)
    vtrade(data, "s4", "T4", "2026-12-03T21:00:00Z", "2026-12-03T21:30:00Z", 100.0)  # session of 12-03: out
    vtrade(data, "s2", "T5", "2026-12-01T10:00:00Z", "2026-12-01T11:00:00Z", 50.0)  # 13:30 Tehran: out of hours


class FakeDeals:
    def __init__(self, result: dict[str, Any] | None = None) -> None:
        self.result = result or {"ok": False, "error_fa": "کنسول باز نیست."}
        self.calls: list[dt.datetime] = []

    def __call__(self, start_utc: dt.datetime) -> dict[str, Any]:
        self.calls.append(start_utc)
        return self.result


@pytest.fixture
def app_env(tmp_path, make_settings):
    data_dir = tmp_path / "data"
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    deals = FakeDeals()
    mgr = SessionManager(settings, notifier_factory=lambda: SimpleNamespace(notify=lambda *a, **k: None),
                         echo=io.StringIO())
    client = TestClient(create_app(settings, mgr, discover_consoles=lambda: [], deals_source=deals))
    yield {"client": client, "data": data_dir, "deals": deals}
    mgr.stop(timeout=10)


def get(client: TestClient, **params: Any) -> dict[str, Any]:
    r = client.get("/api/report", params={"history": "false", **params})
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------------------------- the window

def test_midnight_crossing_hours_belong_to_the_day_the_session_started() -> None:
    w = Window.build(dt.date(2026, 12, 1), dt.date(2026, 12, 2), "Asia/Tehran", "22:00", "02:00")
    assert w.crosses_midnight and not w.all_day

    def at(text: str) -> dt.date | None:
        return w.place(dt.datetime.fromisoformat(text.replace("Z", "+00:00")))

    assert at("2026-12-01T19:00:00Z") == dt.date(2026, 12, 1)  # 12-01 22:30 Tehran
    assert at("2026-12-01T21:00:00Z") == dt.date(2026, 12, 1)  # 12-02 00:30 -> session of 12-01
    assert at("2026-12-02T20:00:00Z") == dt.date(2026, 12, 2)  # 12-02 23:30
    assert at("2026-12-03T21:00:00Z") is None  # 12-04 00:30 -> session of 12-03
    assert at("2026-11-30T21:00:00Z") is None  # 12-01 00:30 -> session of 11-30
    assert at("2026-12-01T10:00:00Z") is None  # 13:30: between the hours
    assert at("2026-12-01T22:30:00Z") is None  # 12-02 02:00 -> the end is exclusive
    first, last = w.utc_bounds()
    assert (first, last) == (dt.datetime(2026, 11, 30, 20, 30, tzinfo=UTC), dt.datetime(2026, 12, 2, 22, 30, tzinfo=UTC))


def test_hours_follow_the_dst_rule_of_the_zone() -> None:
    """London 10:00-11:00 is 10:00Z before 2026-03-29 and 09:00Z after it (BST)."""
    w = Window.build(dt.date(2026, 3, 1), dt.date(2026, 4, 30), "Europe/London", "10:00", "11:00")
    assert w.place(dt.datetime(2026, 3, 27, 10, 30, tzinfo=UTC)) == dt.date(2026, 3, 27)
    assert w.place(dt.datetime(2026, 3, 30, 10, 30, tzinfo=UTC)) is None  # 11:30 BST
    assert w.place(dt.datetime(2026, 3, 30, 9, 30, tzinfo=UTC)) == dt.date(2026, 3, 30)
    ny = Window.build(dt.date(2026, 3, 1), dt.date(2026, 3, 31), "America/New_York", "22:00", "02:00")
    # 2026-03-08 is the US switch: 03-09 01:30 EDT = 05:30Z belongs to the session of 03-08
    assert ny.place(dt.datetime(2026, 3, 9, 5, 30, tzinfo=UTC)) == dt.date(2026, 3, 8)
    assert ny.place(dt.datetime(2026, 3, 9, 6, 30, tzinfo=UTC)) is None  # 02:30 EDT


@pytest.mark.parametrize("args, fragment", [
    (("Mars/Base", None, None), "منطقه زمانی"), (("UTC", "25:00", None), "ساعت"), (("UTC", "10:70", None), "ساعت"),
])
def test_bad_zone_or_hour_is_refused(args, fragment) -> None:
    with pytest.raises(ValueError, match=fragment):
        Window.build(dt.date(2026, 1, 1), dt.date(2026, 1, 2), *args)


# ------------------------------------------------------------------------------------------------- metrics

def test_worked_example_metrics_through_the_api(app_env) -> None:
    write_worked_example(app_env["data"])
    body = get(app_env["client"], **{"from": "2026-12-01", "to": "2026-12-02", "tz": "Asia/Tehran",
                                     "time_from": "22:00", "time_to": "02:00", "source": "virtual"})
    assert body["from"] == "2026-12-01" and body["crosses_midnight"] is True and body["real"] is None
    v = body["virtual"]
    m = v["metrics"]
    assert (m["trades"], m["wins"], m["losses"]) == (3, 2, 1)
    assert m["win_rate"] == pytest.approx(0.6667) and m["net"] == 12.0
    assert (m["gross_profit"], m["gross_loss"], m["avg_win"], m["avg_loss"]) == (16.0, -4.0, 8.0, -4.0)
    assert (m["avg_rr"], m["profit_factor"], m["expectancy"]) == (2.0, 4.0, 4.0)
    assert m["avg_r"] == pytest.approx((2.0 - 0.8 + 1.2) / 3, abs=0.01)  # risk 5 $ each
    assert (m["max_dd_usd"], m["max_dd_pct"]) == (4.0, 0.4)
    assert m["commission"] is None and m["swap"] is None  # virtual: net only
    assert [(d["key"], d["trades"], d["net"]) for d in v["days"]] == [("2026-12-01", 2, 6.0), ("2026-12-02", 1, 6.0)]
    assert m["best_day"] == {"key": "2026-12-01", "net": 6.0}
    assert [w["key"] for w in v["weeks"]] == ["2026-W49"] and [x["key"] for x in v["months"]] == ["2026-12"]
    assert [p["equity"] for p in v["equity"]] == [1010.0, 1006.0, 1012.0]
    assert v["trades"][0]["open_local"] == "2026-12-01 22:30" and v["trades"][0]["day"] == "2026-12-01"


def test_by_exit_places_trades_by_their_closing_time(app_env) -> None:
    vtrade(app_env["data"], "s1", "A", "2026-12-01T09:00:00Z", "2026-12-02T09:00:00Z", 5.0)
    by_entry = get(app_env["client"], **{"from": "2026-12-02", "to": "2026-12-02", "tz": "UTC"})
    by_exit = get(app_env["client"], **{"from": "2026-12-02", "to": "2026-12-02", "tz": "UTC", "by": "exit"})
    assert by_entry["virtual"]["metrics"]["trades"] == 0 and by_exit["virtual"]["metrics"]["trades"] == 1


def test_empty_range_gives_zero_counts_and_no_ratios(app_env) -> None:
    body = get(app_env["client"], **{"from": "2026-01-01", "to": "2026-01-03"})
    for name in ("virtual", "real"):
        m = body[name]["metrics"]
        assert (m["trades"], m["net"], m["max_dd_usd"]) == (0, 0.0, 0.0)
        assert m["win_rate"] is None and m["profit_factor"] is None and m["avg_rr"] is None and m["best_day"] is None
        assert body[name]["days"] == [] and body[name]["equity"] == [] and body[name]["open"] == []
    assert app_env["client"].get("/api/report", params={"from": "2026-01-05", "to": "2026-01-01"}).status_code == 400


def test_no_loss_means_no_profit_factor_and_breakeven_counts_as_a_loss() -> None:
    t = [{"net": 5.0, "close_utc": None, "open_utc": dt.datetime(2026, 1, 1, tzinfo=UTC)}]
    m = metrics(t, 100.0)
    assert m["profit_factor"] is None and m["avg_rr"] is None and m["win_rate"] == 1.0
    m0 = metrics([{**t[0], "net": 0.0}], 100.0)
    assert (m0["wins"], m0["losses"]) == (0, 1)


def test_a_multi_part_signal_is_one_trade_and_stays_open_until_all_parts_close(app_env) -> None:
    data = app_env["data"]
    placed = "2026-12-02T08:00:00Z"
    vtrade(data, "s1", "M1", "2026-12-02T08:01:00Z", "2026-12-02T09:00:00Z", 3.0, placed=placed)
    vtrade(data, "s1", "M2", "2026-12-02T08:01:00Z", "2026-12-02T10:00:00Z", 5.0, placed=placed)
    vtrade(data, "s1", "N1", "2026-12-02T11:01:00Z", "2026-12-02T11:30:00Z", 2.0, placed="2026-12-02T11:00:00Z",
           block="B2")
    vtrade(data, "s1", "N2", "2026-12-02T11:01:00Z", None, None, placed="2026-12-02T11:00:00Z", block="B2")
    v = get(app_env["client"], **{"from": "2026-12-02", "to": "2026-12-02", "tz": "UTC"})["virtual"]
    assert v["metrics"]["trades"] == 1 and v["metrics"]["net"] == 8.0
    assert (v["trades"][0]["parts"], v["trades"][0]["volume"]) == (2, 0.02)
    assert v["trades"][0]["close_utc"] == "2026-12-02T10:00:00Z"
    (op,) = v["open"]
    assert op["state"] == "open" and op["parts"] == 2 and op["net"] == 2.0 and op["close_utc"] is None


def test_an_automatic_partial_close_counts_once_and_shows_on_an_open_trade(app_env) -> None:
    """P12 ``partial`` events: in the exit's net when closed, the realized part of an open trade otherwise."""
    data = app_env["data"]
    vtrade(data, "s1", "P1", "2026-12-02T08:00:00Z", None, None)
    vtrade(data, "s1", "P2", "2026-12-02T10:00:00Z", None, None, block="B2")
    j = Journal(Journal.dir_for(data, SYSTEM, dt.date(2026, 12, 2), replay=False), "s1")
    for oid, when in (("P1", "08:30"), ("P2", "10:30")):
        j.event({"phase": "live", "event": "partial", "order_id": oid, "time_utc": f"2026-12-02T{when}:00Z",
                 "net_pnl": 3.0})
    j.event({"phase": "live", "event": "exit", "order_id": "P1", "time_utc": "2026-12-02T09:00:00Z", "price": 3801.0,
             "net_pnl": 2.0, "reason": "TP"})  # the rest of P1: 2 + the locked 3
    v = get(app_env["client"], **{"from": "2026-12-02", "to": "2026-12-02", "tz": "UTC"})["virtual"]
    assert v["metrics"]["net"] == 5.0 and v["metrics"]["trades"] == 1
    assert [o["net"] for o in v["open"]] == [3.0]


def test_an_unfilled_leg_does_not_count() -> None:
    rows = [{"date": "d", "session_id": "s", "block": "b", "side": "buy", "placed_utc": "p", "order_id": "1",
             "fill_utc": "2026-12-01T10:00:00Z", "exit_utc": "2026-12-01T11:00:00Z", "virtual_pnl": 4.0},
            {"date": "d", "session_id": "s", "block": "b", "side": "buy", "placed_utc": "p", "order_id": "2",
             "fill_utc": None, "exit_utc": None, "virtual_pnl": None}]
    legs, unfilled = virtual_legs(rows)
    (t,) = combine(legs)
    assert unfilled == 1 and t["state"] == "closed" and t["parts"] == 1 and t["net"] == 4.0


# ------------------------------------------------------------------------------------------------ real side

SERVER = "Test-Demo"
LOGIN = "****1234"


def server_epoch(text: str, hours: float = 2.0) -> int:
    return int(dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() + hours * 3600)


def deal(ticket: int, pos: int, when: str, *, kind: int = 0, entry: int = 0, magic: int = 0, volume: float = 0.0,
         price: float = 4000.0, profit: float = 0.0, swap: float = 0.0, commission: float = 0.0, fee: float = 0.0,
         hours: float = 2.0) -> dict[str, Any]:
    t = server_epoch(when, hours)
    return {"ticket": ticket, "order": ticket, "position_id": pos, "time": t, "time_msc": t * 1000, "type": kind,
            "entry": entry, "magic": magic, "reason": 0, "volume": volume, "price": price, "profit": profit,
            "swap": swap, "commission": commission, "fee": fee, "symbol": "XAUUSD"}


DEALS = [
    deal(1, 0, "2026-12-01T06:00:00Z", kind=2, profit=500.0),  # deposit
    # manual buy, two partial fills, closed in two parts, swap on the last close
    deal(2, 501, "2026-12-01T08:00:00Z", volume=0.30, commission=-1.5),
    deal(3, 501, "2026-12-01T08:01:00Z", volume=0.20, price=4001.0, commission=-1.0),
    deal(4, 501, "2026-12-01T09:00:00Z", kind=1, entry=1, volume=0.25, profit=50.0, commission=-1.25),
    deal(5, 501, "2026-12-01T10:00:00Z", kind=1, entry=1, volume=0.25, profit=30.0, swap=-2.0, commission=-1.25),
    # robot sell closed by the server's stop-loss (the closing deal has no magic)
    deal(6, 777, "2026-12-01T12:00:00Z", kind=1, magic=ROBOT_MAGIC, volume=0.02, commission=-0.14),
    deal(7, 777, "2026-12-01T12:30:00Z", kind=0, entry=1, volume=0.02, profit=-10.6),
    # manual buy still open after a partial close
    deal(8, 888, "2026-12-02T08:00:00Z", volume=0.10, commission=-0.5),
    deal(9, 888, "2026-12-02T09:00:00Z", kind=1, entry=1, volume=0.05, profit=20.0),
    # its entry is before the history window
    deal(10, 999, "2026-12-02T10:00:00Z", kind=1, entry=1, volume=0.10, profit=7.0),
    deal(11, 0, "2026-12-02T23:00:00Z", kind=4, profit=-3.0),  # a charge (outside the range in Tehran)
]
HISTORY = {"ok": True, "account": {"company": "Test Broker", "server": SERVER, "login_masked": LOGIN,
                                   "trade_mode": "demo", "currency": "USD", "balance": 2000.0, "equity": 2015.0},
           "read_utc": "2026-12-03T12:00:00+00:00", "live_offset_hours": None, "live_offset_trusted": False,
           "deals": DEALS}


def write_server(data: Path, server: str = SERVER, hours: float | None = 2.0) -> None:
    from alpha_engine.data.servers import cache_root

    root = cache_root(data, server)
    root.mkdir(parents=True, exist_ok=True)
    (root / "server.json").write_text(json.dumps({"server": server, "offset_hours": hours, "symbols": {}}),
                                      encoding="utf-8")


def write_robot(data: Path) -> None:
    """Suggestion R1 (preset P2) that the program traded: real position 777, net -10.74 in its own journal."""
    vtrade(data, "s9", "R1", "2026-12-01T12:00:00Z", "2026-12-01T12:30:00Z", -10.0, preset="P2", side="sell")
    folder = store.live_dir(data, SYSTEM) / "2026-12-01"
    rows = [{"session": {"company": "Test Broker", "login_masked": LOGIN, "trade_mode": "demo"}},
            {"trade": {"order_id": "R1", "token": "awR1", "ticket": 777, "side": "sell", "volume": 0.02,
                       "entry": 4000.0, "exit": 4005.3, "pnl": -10.74, "reason": "sl", "closed": True,
                       "opened_utc": "2026-12-01T12:00:00+00:00", "closed_utc": "2026-12-01T12:30:00+00:00"}}]
    (folder / "real-s9.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_real_column_from_the_deal_history(app_env) -> None:
    data = app_env["data"]
    write_server(data)
    write_robot(data)
    app_env["deals"].result = HISTORY
    body = get(app_env["client"], **{"from": "2026-12-01", "to": "2026-12-02", "tz": "Asia/Tehran", "history": "true"})
    assert app_env["deals"].calls == [dt.datetime(2026, 11, 30, 20, 30, tzinfo=UTC)]
    assert body["history"]["ok"] and body["history"]["offset_source"] == "override"
    real = body["real"]
    assert real["manual_source"] == "mt5" and real["costs_split"] is True
    trades = {t["source"]: t for t in real["trades"]}
    man, rob = trades["manual"], trades["robot"]
    # partial fills summed, closed in two parts: 80 profit, -5 commission, -2 swap
    assert (man["volume"], man["profit"], man["commission"], man["swap"], man["net"]) == (0.5, 80.0, -5.0, -2.0, 73.0)
    assert man["open_utc"] == "2026-12-01T08:00:00Z" and man["close_utc"] == "2026-12-01T10:00:00Z"
    assert man["open_local"] == "2026-12-01 11:30"
    # robot: linked to its suggestion (preset), costs from the broker, closing deal without magic still robot
    assert (rob["preset"], rob["net"], rob["commission"], rob["account"]) == ("P2", -10.74, -0.14, LOGIN)
    m = real["metrics"]
    assert (m["trades"], m["wins"], m["losses"], m["net"]) == (2, 1, 1, 62.26)
    assert (m["commission"], m["swap"], m["fee"]) == (-5.14, -2.0, 0.0)
    assert real["by_source"]["manual"]["net"] == 73.0 and real["by_source"]["robot"]["net"] == -10.74
    (op,) = real["open"]
    assert op["state"] == "open" and op["net"] == 19.5  # realized so far: +20 partial close, -0.5 commission
    assert any("پیش از شروع تاریخچه" in n for n in body["notes_fa"])  # position 999
    bal = real["balance"]
    # balance at the start = now 2000 - every later deal's cash (deposit 500 + 73 - 10.74 + 19.5 + 7 - 3 = 585.76)
    assert bal["start"] == pytest.approx(1414.24) and bal["deposits"] == 500.0 and bal["other_charges"] == 0.0
    assert bal["end"] == pytest.approx(1414.24 + 500 + 73 - 10.74 + 19.5 + 7)  # the -3 charge is after the range
    assert (bal["equity_now"], bal["floating_now"]) == (2015.0, 15.0)
    assert real["base_balance"] == pytest.approx(1414.24)
    assert body["accounts"] == [{"company": "Test Broker", "login_masked": LOGIN, "trade_mode": "demo"}]


def test_real_column_without_the_history_uses_the_journal_and_the_users_reports(app_env) -> None:
    data = app_env["data"]
    write_robot(data)
    vtrade(data, "s1", "U1", "2026-12-01T08:00:00Z", "2026-12-01T09:00:00Z", 4.0)
    store.upsert_tracking(data, SYSTEM, {"date": "2026-12-01", "session_id": "s1", "order_id": "U1",
                                         "status": "closed", "actual_pnl_usd": 3.5})
    body = get(app_env["client"], **{"from": "2026-12-01", "to": "2026-12-01", "tz": "UTC"})
    assert app_env["deals"].calls == []  # history=false: the console is not read
    real = body["real"]
    assert real["manual_source"] == "tracking" and real["costs_split"] is False and real["balance"] is None
    trades = {t["source"]: t for t in real["trades"]}
    assert trades["robot"]["net"] == -10.74 and trades["robot"]["commission"] is None
    assert trades["manual"]["net"] == 3.5
    assert real["metrics"]["commission"] is None


def test_a_history_error_falls_back_and_says_why(app_env) -> None:
    body = get(app_env["client"], **{"from": "2026-12-01", "to": "2026-12-01", "history": "true"})
    assert body["history"] == {**body["history"], "asked": True, "ok": False, "error_fa": "کنسول باز نیست."}
    assert body["real"]["manual_source"] == "tracking"
    assert any("کنسول باز نیست" in n for n in body["notes_fa"])


def test_unknown_server_clock_does_not_place_deals(app_env) -> None:
    app_env["deals"].result = {**HISTORY, "account": {**HISTORY["account"], "server": "Nowhere-Demo"}}
    body = get(app_env["client"], **{"from": "2026-12-01", "to": "2026-12-02", "history": "true"})
    assert body["history"]["offset_source"] == "none" and body["real"]["manual_source"] == "tracking"
    assert body["real"]["metrics"]["trades"] == 0


def test_filters_preset_account_and_source(app_env) -> None:
    data = app_env["data"]
    write_server(data)
    write_robot(data)
    app_env["deals"].result = HISTORY
    base = {"from": "2026-12-01", "to": "2026-12-02", "tz": "Asia/Tehran", "history": "true"}
    p2 = get(app_env["client"], **base, preset="P2")
    assert [t["source"] for t in p2["real"]["trades"]] == ["robot"]  # manual trades have no preset
    assert p2["real"]["excluded"]["preset"] >= 1 and any("پریست" in n for n in p2["notes_fa"])
    assert [t["preset"] for t in p2["virtual"]["trades"]] == ["P2"]
    other = get(app_env["client"], **base, account="****9999")
    assert other["real"]["metrics"]["trades"] == 0 and other["real"]["balance"] is None
    assert other["virtual"]["metrics"]["trades"] == 1  # the account filter is for the real column
    only_real = get(app_env["client"], **base, source="real")
    assert only_real["virtual"] is None and only_real["real"]["metrics"]["trades"] == 2
    assert "P2" in only_real["presets"]


def test_csv_export_has_one_row_per_trade_of_both_columns(app_env) -> None:
    data = app_env["data"]
    write_server(data)
    write_robot(data)
    app_env["deals"].result = HISTORY
    r = app_env["client"].get("/api/report.csv", params={"from": "2026-12-01", "to": "2026-12-02", "tz": "Asia/Tehran"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert 'filename="report_2026-12-01_2026-12-02.csv"' in r.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert [(x["column"], x["source"], x["state"]) for x in rows] == [
        ("virtual", "virtual", "closed"), ("real", "manual", "closed"), ("real", "robot", "closed"),
        ("real", "manual", "open")]
    assert rows[1]["commission"] == "-5.0" and rows[1]["swap"] == "-2.0" and rows[1]["open_local"] == "2026-12-01 11:30"


# ------------------------------------------------------------------------------------------- server clock / DST

def test_fitted_dst_model_converts_summer_and_winter_deals(tmp_path) -> None:
    from alpha_engine.data.servers import cache_root

    data = tmp_path / "data"
    write_server(data, "Fit-Demo", None)
    model = OffsetModel.us_dst(2)
    fit = OffsetFit(inferred=model, inferred_label=model.label, effective=model, effective_label=model.label,
                    source="fit", match_ratio=1.0, matched=10, checks=10, weeks=10)
    (cache_root(data, "Fit-Demo") / "offset_fit.json").write_text(fit.model_dump_json(), encoding="utf-8")
    got, how = server_model(data, "Fit-Demo", None, 5.0, True)
    assert how == "fit" and got == model
    deals = [deal(1, 1, "2026-07-01T09:00:00Z", volume=1.0, hours=3), deal(2, 1, "2026-07-01T11:00:00Z", kind=1,
                                                                            entry=1, volume=1.0, profit=1.0, hours=3),
             deal(3, 2, "2026-01-05T09:00:00Z", volume=1.0, hours=2)]
    legs, _, _ = deal_positions(deals, lambda s: got.server_to_utc(s).tolist())
    by = {leg["ticket"]: leg for leg in legs}
    assert by[1]["open_utc"] == dt.datetime(2026, 7, 1, 9, tzinfo=UTC)  # server +3 in US summer time
    assert by[1]["close_utc"] == dt.datetime(2026, 7, 1, 11, tzinfo=UTC)
    assert by[2]["open_utc"] == dt.datetime(2026, 1, 5, 9, tzinfo=UTC) and by[2]["closed"] is False  # +2 in winter
    # no override, no fit: the trusted live offset (fixed), else nothing
    assert server_model(data, "Other-Demo", None, 2.0, True) == (OffsetModel.fixed(2.0), "live")
    assert server_model(data, "Other-Demo", None, 2.0, False) == (None, "none")
    assert server_model(data, "SarmayeGozareBartar-Real", 0.0, None, False) == (OffsetModel.fixed(0.0), "override")


# ------------------------------------------------------------------------------------- the history child

class FakeAdapter:
    def __init__(self, *, folder: str = "C:\\MT5", deals: list[Any] | None = None, state: str = "connected") -> None:
        self.folder, self.state, self.shut = folder, state, False
        self.history_args: tuple[Any, ...] | None = None
        self.rows = deals if deals is not None else [SimpleNamespace(**{**deal(5, 501, "2026-12-01T10:00:00Z", kind=1,
                                                                                  entry=1, volume=0.25, profit=30.0),
                                                                        "comment": "secret note"})]

    def read(self, adapter: Any, a: dt.datetime, b: dt.datetime) -> list[Any]:  # stands in for the history read
        assert adapter is self
        self.history_args = (a, b)
        return self.rows

    def connect(self) -> Any:
        return SimpleNamespace(state=self.state)

    def _call(self, name: str, *args: Any) -> Any:
        if name == "account_info":
            return SimpleNamespace(login=12345678, server=SERVER, company="Test Broker", trade_mode=0, currency="USD",
                                   balance=1000.0, equity=990.0, name="Holder Name")
        if name == "terminal_info":
            return SimpleNamespace(path=self.folder)
        if name == "symbol_info_tick":
            return SimpleNamespace(time=int(dt.datetime(2026, 12, 2, 12, tzinfo=UTC).timestamp()) + 7200)
        raise AssertionError(name)

    def shutdown(self) -> None:
        self.shut = True


def test_read_history_reads_only_numbers_and_disconnects() -> None:
    now = dt.datetime(2026, 12, 2, 12, tzinfo=UTC)  # a Wednesday: the quote is fresh
    ad = FakeAdapter()
    out = read_history("C:\\MT5\\terminal64.exe", ad, dt.datetime(2026, 12, 1, tzinfo=UTC), now=lambda: now,
                       read=ad.read)
    assert out["ok"] and ad.shut
    assert out["account"]["login_masked"] == "****5678" and out["account"]["trade_mode"] == "demo"
    assert "name" not in out["account"] and "secret" not in json.dumps(out)
    assert out["live_offset_hours"] == 2.0 and out["live_offset_trusted"] is True
    assert ad.history_args == (dt.datetime(2026, 11, 29, tzinfo=UTC), now + dt.timedelta(days=2))
    assert set(out["deals"][0]) == {*account_history.DEAL_FIELDS, "symbol"}
    other = FakeAdapter(folder="C:\\Other")
    assert read_history("C:\\MT5\\terminal64.exe", other, now, now=lambda: now, read=other.read)["ok"] is False
    assert other.shut and other.history_args is None
    down = FakeAdapter(state="error")
    assert read_history("C:\\MT5\\terminal64.exe", down, now, read=down.read)["ok"] is False and down.shut


def test_the_real_reader_calls_only_the_deal_history_of_the_module() -> None:
    from alpha_engine.plugins.validator import BANNED_NAMES

    (name,) = [n for n in BANNED_NAMES if n.startswith("history_deals_g")]  # not spelled in this file (scan)
    seen: list[tuple[Any, ...]] = []
    module = SimpleNamespace(**{name: lambda a, b: seen.append((a, b)) or ["row"]})
    a, b = dt.datetime(2026, 12, 1, tzinfo=UTC), dt.datetime(2026, 12, 2, tzinfo=UTC)
    assert account_history._read_deals(SimpleNamespace(_module=lambda: module), a, b) == ["row"] and seen == [(a, b)]


def test_fetch_deals_runs_a_child_and_never_a_closed_console() -> None:
    calls: list[list[str]] = []

    def run(argv, **kw):
        calls.append(argv)
        return SimpleNamespace(stdout=(json.dumps({"ok": True, "deals": []}) + "\n").encode())

    start = dt.datetime(2026, 12, 1, tzinfo=UTC)
    assert fetch_deals(Console("C:\\MT5\\terminal64.exe", "MT5", False), start, run=run)["ok"] is False
    assert calls == []
    assert fetch_deals(Console("C:\\MT5\\terminal64.exe", "MT5", True), start, run=run)["ok"] is True
    assert calls[0][-3:] == [account_history.DEALS_FLAG, "C:\\MT5\\terminal64.exe", str(int(start.timestamp()))]

    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1)

    assert "زمان" in fetch_deals(Console("C:\\x\\terminal64.exe", "x", True), start, run=slow)["error_fa"]
    garbage = lambda argv, **kw: SimpleNamespace(stdout=b"not json")  # noqa: E731
    assert fetch_deals(Console("C:\\x\\terminal64.exe", "x", True), start, run=garbage)["ok"] is False


def test_the_child_refuses_a_console_that_is_not_running(monkeypatch, capsys) -> None:
    from alpha_engine import consoles
    from alpha_engine.__main__ import DEALS_READ_FLAG, main

    monkeypatch.setattr(consoles, "running_terminal_paths", lambda: [])
    assert main([DEALS_READ_FLAG, "C:\\MT5\\terminal64.exe", "1764547200"]) == 1
    assert json.loads(capsys.readouterr().out.strip())["ok"] is False
    assert main([DEALS_READ_FLAG, "C:\\MT5\\terminal64.exe"]) == 2


def test_cached_deals_reuse_a_recent_read_that_covers_the_range() -> None:
    clock = [0.0]
    src = FakeDeals({"ok": True, "deals": []})
    cached = CachedDeals(src, ttl_s=30.0, monotonic=lambda: clock[0])
    a, b = dt.datetime(2026, 12, 1, tzinfo=UTC), dt.datetime(2026, 12, 5, tzinfo=UTC)
    cached(a)
    cached(b)  # later start: covered by the first read
    assert len(src.calls) == 1
    cached(a, fresh=True)
    clock[0] = 31.0
    cached(b)
    assert len(src.calls) == 3


def test_the_robot_magic_is_the_executors() -> None:
    from alpha_engine.trade_executor import MAGIC

    assert ROBOT_MAGIC == MAGIC
