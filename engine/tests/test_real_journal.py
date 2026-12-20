"""Journal of the program's real orders (roadmap E6): results from the broker's history, read-back, page data."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest
from fixtures.fake_trade_mt5 import FakeTradeMt5
from test_trade_executor import Desk, _exit, _executor, _moved, _order, _signal

from alpha_engine.real_journal import read_real, real_path, totals
from alpha_engine.signals_ui import store
from alpha_engine.systems.orders import Cancelled

DAY = "2026-12-21"


@pytest.fixture
def mt5() -> FakeTradeMt5:
    return FakeTradeMt5()


@pytest.fixture
def folder(tmp_path) -> Path:
    return store.live_dir(tmp_path, "price_blocks") / DAY


def _read(folder: Path, sid: str = "s1") -> dict[str, Any]:
    out = read_real(real_path(folder, sid))
    assert out is not None
    return out


def test_executor_reports_results_in_utc_with_all_costs(mt5) -> None:
    ex = _executor(mt5)
    a, b = ex.handle(_order()), ex.handle(_order(token="awlost"))
    mt5.now += 600
    mt5.server_close(a["ticket"], 3994.9)
    mt5.deals[-1].commission = -0.14
    ex._now = lambda: mt5.now
    n = len(mt5.requests)
    rows = {t["token"]: t for t in ex.handle({"op": "trades", "wanted": {"awtest": a["ticket"], "awlost": None}})["trades"]}
    t = rows["awtest"]
    assert (t["side"], t["volume"], t["entry"], t["exit"], t["closed"], t["reason"]) == ("buy", 0.02, 4000.2, 3994.9, True, "sl")
    assert t["pnl"] == pytest.approx(-10.74)  # (3994.9 - 4000.2) x 100 x 0.02 - 0.14
    minutes = dt.datetime.fromisoformat(t["closed_utc"]) - dt.datetime.fromisoformat(t["opened_utc"])
    assert minutes == dt.timedelta(minutes=10) and dt.datetime.fromisoformat(t["closed_utc"]).timestamp() == mt5.now
    assert rows["awlost"]["ticket"] == b["ticket"] and rows["awlost"]["closed"] is False and rows["awlost"]["pnl"] is None
    assert len(mt5.requests) == n  # nothing was sent


def test_a_stale_quote_gives_no_times(mt5) -> None:
    ex = _executor(mt5)
    ex.handle(_order())
    ex._now = lambda: mt5.now + 700
    (t,) = ex.handle({"op": "trades", "wanted": {"awtest": None}})["trades"]
    assert t["opened_utc"] is None and t["entry"] == 4000.2


def test_session_file_holds_every_outcome(mt5, folder) -> None:
    desk = Desk(mt5, folder).start()
    desk.batch(_signal("stop"), _signal("limit", kind="LIMIT", price=3998.0, volume=0.01), _signal("far", sl=4003.0))
    ticket = next(iter(mt5.positions))
    mt5.bid = 4003.0
    desk.batch(_moved(4000.0, "stop"))
    mt5.server_close(ticket, 3999.9)
    desk.batch(Cancelled("limit", desk.now, "x", "S1", "T1"))
    mt5.bid = 4000.0
    desk.batch(_signal("robot"))
    desk.batch(_exit("robot"))
    assert desk.bridge.finish("پایان.")
    real = _read(folder)
    states = {k: v["state"] for k, v in real["orders"].items()}
    assert states == {"stop": "closed", "limit": "unfilled", "far": "not_sent", "robot": "closed"} and real["finished"]
    stop = real["orders"]["stop"]
    assert (stop["sl"], stop["exit"], stop["reason"], stop["entry_slip"], stop["exit_slip"]) == (4000.0, 3999.9, "sl", 0.0, 0.1)
    assert real["orders"]["robot"]["reason"] == "robot" and real["orders"]["far"]["why_fa"]
    t = totals(real["orders"].values())
    assert (t["trades"], t["open"], t["lots"], t["not_sent"]) == (2, 0, 0.04, 1)
    assert t["pnl"] == pytest.approx(desk.bridge.view()["closed_pnl_session"])
    assert sum("نتیجه واقعی" in title for title, _, _ in desk.said) == 2
    assert "12345678" not in real_path(folder, "s1").read_text(encoding="utf-8")


def test_results_after_a_crash_are_added_at_the_next_start_on_the_same_account_only(mt5, folder) -> None:
    first = Desk(mt5, folder).start()
    first.batch(_signal())
    assert _read(folder)["orders"]["o1"]["state"] == "open"  # the program dies here
    other = FakeTradeMt5()
    other.account.trade_mode = 1
    desk = Desk(other, folder.parent / "2026-12-22")
    desk.bridge._permission["account"]["trade_mode"] = "contest"
    desk.bridge._hello = lambda adopt: None  # only the file part is of interest
    desk.bridge._link = desk._link(desk.bridge._permission["console"])
    desk.bridge.attach("s2", desk.dir)
    assert _read(folder)["orders"]["o1"]["state"] == "open"
    with real_path(folder, "s1").open("a", encoding="utf-8") as fh:
        fh.write('{"utc": "2026-')  # cut by the crash
    again = Desk(mt5, folder.parent / "2026-12-22")
    again.bridge.connect()  # closes the leftover
    again.bridge.attach("s3", again.dir)
    real = _read(folder)
    assert real["orders"]["o1"]["state"] == "closed" and real["orders"]["o1"]["pnl"] is not None and real["finished"]


def test_a_failing_result_read_never_stops_trading_or_closing(mt5, folder) -> None:
    desk = Desk(mt5, folder).start()
    desk.links[0].ex.trades = lambda m: {"trades": [{"token": "not ours"}]}
    desk.batch(_signal())
    desk.batch(_moved(3996.0))
    assert next(iter(mt5.positions.values())).sl == 3996.0
    assert desk.bridge.finish("پایان.") and not mt5.positions and desk.links[0].closed is True


def test_half_written_last_line_is_ignored(tmp_path) -> None:
    path = tmp_path / "real-x.jsonl"
    path.write_text('{"session": {"trade_mode": "demo"}}\n{"skipped": "a", "why": "دیر"}\n{"trade": {"ord', encoding="utf-8")
    real = read_real(path)
    assert real is not None and real["orders"]["a"]["state"] == "not_sent" and real["account"]["trade_mode"] == "demo"
    assert read_real(tmp_path / "none.jsonl") is None


# ------------------------------------------------------------------------------------------------ page data

def _journal(folder: Path, sid: str, orders: dict[str, float]) -> None:
    """Virtual side: every order filled at 4000 and closed with the given P&L."""
    from alpha_engine.systems.live import Journal

    j = Journal(folder, sid)
    j.write_session({"session_id": sid, "mode": "live", "params": {"initial_balance": 100.0}, "preset": "P"})
    for oid, pnl in orders.items():
        j.suggestion({"order_id": oid, "placed_utc": f"{DAY}T10:00:00Z", "side": "buy", "kind": "MARKET", "sl": 3995.0,
                      "ref_price": 4000.0, "volume": 0.02})
        j.event({"event": "fill", "time_utc": f"{DAY}T10:01:00Z", "order_id": oid, "price": 4000.0})
        j.event({"event": "exit", "time_utc": f"{DAY}T10:09:00Z", "order_id": oid, "price": 3995.0, "reason": "SL",
                 "net_pnl": pnl})


def test_the_page_shows_the_real_result_and_the_report_of_the_user_wins(mt5, tmp_path, folder) -> None:
    _journal(folder, "s1", {"o1": -9.0, "o2": -9.0, "far": -9.0})
    desk = Desk(mt5, folder).start()
    desk.batch(_signal("o1"), _signal("o2"), _signal("far", sl=4003.0))
    for ticket in list(mt5.positions):
        mt5.server_close(ticket, 3994.9)
    desk.batch()
    desk.bridge.finish("پایان.")
    day = dt.date.fromisoformat(DAY)
    store.upsert_tracking(tmp_path, "price_blocks", {"date": DAY, "session_id": "s1", "order_id": "o2", "status": "closed",
                                                     "actual_pnl_usd": -1.0})
    rows = {r["order_id"]: r for r in store.day_suggestions(tmp_path, "price_blocks", day)}
    assert (rows["o1"]["track_status"], rows["o1"]["track_source"]) == ("closed", "robot")
    assert rows["o1"]["actual_pnl_usd"] == pytest.approx(-10.6) and rows["o1"]["real"]["exit_slip"] == 0.1
    assert (rows["o2"]["actual_pnl_usd"], rows["o2"]["track_source"], rows["o2"]["real_state"]) == (-1.0, "user", "closed")
    assert (rows["far"]["track_status"], rows["far"]["actual_pnl_usd"]) == ("skipped", None)
    assert "token" not in json.dumps([r["real"] for r in rows.values()])
    # the shared daily limit counts real money: -10.60, the reported -1.00, and nothing for the signal not traded
    assert store.day_carry(tmp_path, "price_blocks", day)["carry_pnl"] == pytest.approx(-11.6)
    view = store.day_view(tmp_path, "price_blocks", day)
    (ses,) = view["sessions"]
    assert (ses["real"]["trades"], ses["real"]["not_sent"], ses["real"]["pnl"]) == (2, 1, pytest.approx(-21.2))
    assert sum(e["source"] == "direct" and "بسته شد" in e["message_fa"] for e in view["events"]) == 2
    summary = store.summary(tmp_path, "price_blocks", day, day)
    assert summary["real"][0]["account"]["trade_mode"] == "demo" and summary["real"][0]["lots"] == 0.04
    header = store.export_csv(tmp_path, "price_blocks", day, day).decode("utf-8-sig").splitlines()[0]
    assert header.split(",") == list(store.EXPORT_COLUMNS) and "real_exit_slip" in header


def test_signal_only_days_are_unchanged(tmp_path, folder) -> None:
    _journal(folder, "s1", {"o1": -9.0})
    day = dt.date.fromisoformat(DAY)
    (row,) = store.day_suggestions(tmp_path, "price_blocks", day)
    assert row["real"] is None and row["track_status"] is None and row["track_source"] is None
    assert store.day_carry(tmp_path, "price_blocks", day)["carry_pnl"] == -9.0
    assert store.day_view(tmp_path, "price_blocks", day)["sessions"][0]["real"] is None
    assert store.summary(tmp_path, "price_blocks", day, day)["real"] == []
