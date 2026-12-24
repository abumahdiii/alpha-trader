"""Account discipline (P10) + one initial permission: periods in the page zone (DST), % vs $, real > reported >
virtual, warnings once per level, the latch, «بعد از حد» labels, the automatic-trading hold with a fake executor, and
the permission defaults across restarts. Fixtures and fakes only: no MT5, no order."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from alpha_engine.signals_ui import discipline, discipline_rules, store
from alpha_engine.signals_ui.discipline import Monitor, account_key, evaluate, period, results
from alpha_engine.signals_ui.worker import EventLog, UiNotifier
from alpha_engine.systems.live import Journal
from alpha_engine.telegram_bot import format_event
from test_trade_permission import X, Y, FakeBridge  # noqa: F401  (fixtures below reuse the fake PC)
from test_trade_permission import ui as ui  # noqa: F401  - the signals UI over a fake PC and a fake executor
from test_trade_permission import world as world  # noqa: F401

SYS = "price_blocks"
UTC = dt.timezone.utc
A, B = "a:aaaaaaaaaaaaaaaa", "a:bbbbbbbbbbbbbbbb"


def _t(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


def _session(data: Path, sid: str, account: str, balance: float, utc: str) -> None:
    discipline_rules.book(store.discipline_path(data, SYS)).append(
        {"t": "session", "sid": sid, "account": account, "account_fa": "****5678", "balance": balance, "utc": utc})


def _order(data: Path, sid: str, oid: str, placed: str, exit_utc: str | None = None, pnl: float | None = None,
           *, day: str | None = None) -> None:
    """One suggestion of ``sid`` in the journal folder of ``day`` (default: the UTC day it was placed), with its
    virtual exit."""
    folder = Journal.dir_for(data, SYS, dt.date.fromisoformat(day or placed[:10]), replay=False)
    j = Journal(folder, sid)
    j.suggestion({"phase": "live", "order_id": oid, "placed_utc": placed, "side": "buy", "kind": "LIMIT",
                  "entry_price": 4000.0, "sl": 3995.0, "volume": 0.1})
    if exit_utc is not None:
        j.event({"phase": "live", "event": "exit", "order_id": oid, "time_utc": exit_utc, "price": 3995.0,
                 "net_pnl": pnl, "reason": "SL"})


def _report(data: Path, day: str, sid: str, oid: str, pnl: float) -> None:
    store.upsert_tracking(data, SYS, {"date": day, "session_id": sid, "order_id": oid, "status": "taken",
                                      "actual_pnl_usd": pnl})


def _robot(data: Path, day: str, sid: str, oid: str, pnl: float, closed: str) -> None:
    folder = Journal.dir_for(data, SYS, dt.date.fromisoformat(day), replay=False)
    rows = [{"session": {"company": "x", "login_masked": "****5678", "trade_mode": "demo"}},
            {"trade": {"order_id": oid, "token": "t1", "ticket": 7, "side": "buy", "volume": 0.1, "entry": 4000.0,
                       "exit": 3995.8, "pnl": pnl, "reason": "sl", "opened_utc": closed, "closed_utc": closed,
                       "closed": True}}]
    (folder / f"real-{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _ui(**limits: Any) -> dict[str, Any]:
    out = {**store.UI_SETTINGS_DEFAULTS, "display_tz": "Asia/Tehran"}
    out.update(limits)
    return out


# -------------------------------------------------------------------------------------------------- periods

def test_periods_in_tehran_start_at_local_midnight() -> None:
    now = _t("2026-12-24T21:00:00Z")  # 00:30 on Friday 12-25 in Tehran
    z = ZoneInfo("Asia/Tehran")
    assert period("day", now, z) == ("2026-12-25", _t("2026-12-24T20:30:00Z"), _t("2026-12-25T20:30:00Z"))
    assert period("week", now, z) == ("2026-W52", _t("2026-12-20T20:30:00Z"), _t("2026-12-27T20:30:00Z"))
    assert period("month", now, z) == ("2026-12", _t("2026-11-30T20:30:00Z"), _t("2026-12-31T20:30:00Z"))
    # ISO week of the new year: 2027-01-01 is a Friday of week 2026-W53
    assert period("week", _t("2027-01-01T12:00:00Z"), z)[0] == "2026-W53"


def test_periods_follow_daylight_saving_in_london_and_new_york() -> None:
    lon, ny = ZoneInfo("Europe/London"), ZoneInfo("America/New_York")
    key, start, end = period("week", _t("2026-10-21T12:00:00Z"), lon)  # DST ends Sunday 2026-10-25
    assert (key, start, end) == ("2026-W43", _t("2026-10-18T23:00:00Z"), _t("2026-10-26T00:00:00Z"))
    assert (end - start) == dt.timedelta(hours=169)
    _, start, end = period("day", _t("2026-03-29T12:00:00Z"), lon)  # 23-hour day (spring forward)
    assert (start, end) == (_t("2026-03-29T00:00:00Z"), _t("2026-03-29T23:00:00Z"))
    key, start, end = period("month", _t("2026-11-15T12:00:00Z"), ny)  # DST ends 2026-11-01 in New York
    assert (key, start, end) == ("2026-11", _t("2026-11-01T04:00:00Z"), _t("2026-12-01T05:00:00Z"))
    assert period("day", _t("2026-12-24T03:00:00Z"), None)[0]  # "local" = this PC's clock


def test_account_keys_are_short_hashes() -> None:
    assert account_key("k1", X) == account_key("k1", None) != account_key("k2", None)
    assert account_key("k1", X).startswith("a:") and len(account_key("k1", X)) == 18 and "k1" not in account_key("k1", X)
    assert account_key(None, X) == account_key(None, X.upper()) != account_key(None, Y)
    assert account_key(None, None) == "c:default"


# ------------------------------------------------------------------------------------------------------ P&L

def _week(data: Path) -> None:
    """Worked example of the week 2026-W52 (Tehran) of account A; see the asserts."""
    _session(data, "sA", A, 9999.0, "2026-12-20T19:00:00Z")  # Sunday 22:30 Tehran: last week
    _order(data, "sA", "P0", "2026-12-20T19:30:00Z", "2026-12-20T20:00:00Z", -30.0)  # Sun 23:30: last week
    _order(data, "sA", "P1", "2026-12-20T20:40:00Z", "2026-12-20T21:00:00Z", -10.0)  # Mon 00:30: this week
    _session(data, "s1", A, 2000.0, "2026-12-21T06:00:00Z")  # first session INSIDE the week: the base
    _order(data, "s1", "R1", "2026-12-21T07:00:00Z", "2026-12-21T07:30:00Z", -40.0)
    _robot(data, "2026-12-21", "s1", "R1", -42.0, "2026-12-21T08:00:00Z")  # the real result wins
    _session(data, "s2", A, 2500.0, "2026-12-22T06:00:00Z")
    _order(data, "s2", "V1", "2026-12-22T06:30:00Z", "2026-12-22T07:00:00Z", -38.5)
    _order(data, "s2", "X1", "2026-12-22T07:30:00Z", "2026-12-22T08:00:00Z", -100.0)  # after a limit: not counted
    _order(data, "s2", "X2", "2026-12-22T07:40:00Z", "2026-12-22T08:10:00Z", -6.0)  # after a limit, but taken
    _report(data, "2026-12-22", "s2", "X2", -5.0)
    _order(data, "s2", "K1", "2026-12-22T09:00:00Z", "2026-12-22T09:30:00Z", -9.0)
    store.upsert_tracking(data, SYS, {"date": "2026-12-22", "session_id": "s2", "order_id": "K1", "status": "skipped"})
    _session(data, "s3", A, 2400.0, "2026-12-23T06:00:00Z")
    _order(data, "s3", "U1", "2026-12-23T08:00:00Z")  # no virtual result yet, the user reported -7.00
    _report(data, "2026-12-23", "s3", "U1", -7.0)
    _session(data, "s9", B, 1000.0, "2026-12-23T06:00:00Z")  # another account
    _order(data, "s9", "V9", "2026-12-23T07:00:00Z", "2026-12-23T07:30:00Z", -500.0)
    _order(data, "old", "L1", "2026-12-23T07:00:00Z", "2026-12-23T07:30:00Z", -400.0)  # before P10: no account row
    book = discipline_rules.book(store.discipline_path(data, SYS))
    for oid in ("X1", "X2"):
        book.append({"t": "after", "sid": "s2", "order_id": oid, "labels": ["حد ضرر روزانه"], "utc": "x"})


def test_results_real_then_reported_then_virtual_in_the_page_zone(tmp_path) -> None:
    data = tmp_path / "data"
    _week(data)
    _, start, end = period("week", _t("2026-12-24T10:00:00Z"), ZoneInfo("Asia/Tehran"))
    found = results(data, SYS, A, start, end, today=dt.date(2026, 12, 24))
    by = {r["order_id"]: (r["pnl"], r["source"]) for r in found}
    assert by == {"P1": (-10.0, "virtual"), "R1": (-42.0, "actual"), "V1": (-38.5, "virtual"),
                  "X2": (-5.0, "actual"), "U1": (-7.0, "actual")}
    assert [r["t"] for r in found if r["order_id"] == "R1"] == [_t("2026-12-21T08:00:00Z")]  # the real close
    assert sum(by[k][0] for k in by) == pytest.approx(-102.5)
    rows = store.day_suggestions(data, SYS, dt.date(2026, 12, 22))
    assert {r["order_id"]: r["after_limit"] for r in rows} == {"X1": ["حد ضرر روزانه"], "X2": ["حد ضرر روزانه"],
                                                               "V1": None, "K1": None}


def test_percent_of_the_period_start_balance_or_dollars(tmp_path) -> None:
    data = tmp_path / "data"
    _week(data)
    now = _t("2026-12-24T10:00:00Z")
    pct = evaluate(data, SYS, A, _ui(disc_week_loss_enabled=True, disc_week_loss=5.0), balance=1234.0, now=now)
    (row,) = pct["rows"]
    # 5 % of 2000 (the first session of the week, not last week's 9999 nor this session's 1234) = 100.00
    assert (row["base"], row["limit_usd"], row["pnl"], row["used"]) == (2000.0, 100.0, -102.5, 102.5)
    assert row["state"] == "reached" and pct["held"] and "حد ضرر هفتگی" in pct["reasons_fa"][0]
    usd = evaluate(data, SYS, A, _ui(disc_week_loss_enabled=True, disc_week_loss=150.0, disc_week_loss_unit="usd",
                                     disc_warn_pct=60.0), balance=1234.0, now=now)
    (row,) = usd["rows"]
    assert (row["limit_usd"], row["progress"], row["state"]) == (150.0, pytest.approx(0.6833, abs=1e-4), "warn")
    assert not usd["held"]
    many = evaluate(data, SYS, A, _ui(disc_day_loss_enabled=True, disc_month_profit_enabled=True,
                                      disc_month_profit=300.0, disc_month_profit_unit="usd"), balance=1000.0, now=now)
    day, month = many["rows"]
    assert (day["key"], day["pnl"], day["state"]) == ("2026-12-24", 0.0, "ok")
    assert (month["key"], month["pnl"], month["used"], month["state"]) == ("2026-12", -132.5, 0.0, "ok")  # P0 too
    assert month["base"] == 9999.0  # December's first session of A
    assert evaluate(data, SYS, A, _ui(), balance=1.0, now=now) == {
        "enabled": False, "account": A, "zone": "Asia/Tehran", "warn_pct": 80.0, "rows": [], "held": False,
        "reasons_fa": []}


def test_profit_target_is_a_limit_too(tmp_path) -> None:
    data = tmp_path / "data"
    _session(data, "s1", A, 1000.0, "2026-12-24T06:00:00Z")
    _order(data, "s1", "W1", "2026-12-24T07:00:00Z", "2026-12-24T07:30:00Z", 52.0)
    view = evaluate(data, SYS, A, _ui(disc_day_profit_enabled=True, disc_day_profit=5.0, disc_day_loss_enabled=True),
                    balance=1000.0, now=_t("2026-12-24T10:00:00Z"))
    loss, profit = view["rows"]
    assert (loss["state"], profit["state"], profit["used"], profit["limit_usd"]) == ("ok", "reached", 52.0, 50.0)
    assert view["held"] and "هدف سود روزانه" in view["reasons_fa"][0]


# ---------------------------------------------------------------------------------------------- settings

def test_settings_defaults_validation_and_roundtrip(tmp_path) -> None:
    data = tmp_path / "data"
    got = store.read_ui_settings(data, SYS)
    assert got["disc_warn_pct"] == 80.0 and got["telegram_discipline_enabled"] is True
    assert got["trade_save_default"] is True
    for p in discipline_rules.PERIODS:
        for r in discipline_rules.RULES:
            on, value, unit = discipline_rules.keys(p, r)
            assert got[on] is False and got[value] > 0 and got[unit] == "pct"
    saved = store.write_ui_settings(data, SYS, {"disc_week_loss_enabled": True, "disc_week_loss": 250,
                                                "disc_week_loss_unit": "usd", "disc_warn_pct": 70})
    assert (saved["disc_week_loss_enabled"], saved["disc_week_loss"], saved["disc_week_loss_unit"]) == (True, 250.0,
                                                                                                         "usd")
    assert store.read_ui_settings(data, SYS)["disc_warn_pct"] == 70.0
    for bad in ({"disc_week_loss_unit": "pct"},  # 250 % of the balance is not a loss cap
                {"disc_day_loss": 0}, {"disc_day_loss": "x"}, {"disc_day_profit_unit": "eur"}, {"disc_warn_pct": 100}):
        with pytest.raises(store.StoreError):
            store.write_ui_settings(data, SYS, bad)
    assert store.read_ui_settings(data, SYS)["disc_week_loss_unit"] == "usd"  # nothing half-saved


# ----------------------------------------------------------------------------------------------- monitor

class Clock:
    def __init__(self, text: str) -> None:
        self.now = _t(text)

    def __call__(self) -> dt.datetime:
        return self.now


def _monitor(data: Path, prefs: dict[str, Any], clock: Clock, said: list[tuple[str, str]], sid: str = "s1"
             ) -> Monitor:
    return Monitor(data, SYS, account=A, account_fa="****5678", session_id=sid, balance=1000.0,
                   prefs=lambda: prefs, notify=lambda title, body, short, data_: said.append((title, data_["level"])),
                   clock=clock)


def test_warnings_once_per_level_latch_restart_and_next_period(tmp_path) -> None:
    data = tmp_path / "data"
    prefs = _ui(display_tz="UTC", disc_day_loss_enabled=True, disc_day_loss=10.0)  # 10 % of 1000 = 100.00
    clock, said = Clock("2026-12-24T10:00:00Z"), []
    mon = _monitor(data, prefs, clock, said)
    mon.register()
    _order(data, "s1", "o1", "2026-12-24T08:00:00Z", "2026-12-24T09:00:00Z", -85.0)
    assert mon.evaluate()["rows"][0]["state"] == "warn" and said == [("نزدیک حد ضرر روزانه", "warn")]
    mon.evaluate()
    mon.evaluate()
    assert len(said) == 1 and mon.hold_reason() is None  # each level once
    _order(data, "s1", "o2", "2026-12-24T09:10:00Z", "2026-12-24T09:30:00Z", -20.0)
    view = mon.evaluate()
    assert view["held"] and said[-1] == ("حد ضرر روزانه رسید", "reached") and len(said) == 2
    assert "بعد از حد" in mon.hold_reason()
    _order(data, "s1", "o3", "2026-12-24T09:40:00Z", "2026-12-24T09:50:00Z", 50.0)  # back to -55.00
    view = mon.evaluate()
    assert view["rows"][0]["pnl"] == -55.0 and view["rows"][0]["latched"] and view["held"]  # holds the whole day
    again = _monitor(data, prefs, clock, said, sid="s2")  # the program was restarted
    assert again.evaluate()["held"] and len(said) == 2  # no warning repeated
    prefs["disc_day_loss_enabled"] = False  # the user switched the tick off: released
    assert not again.evaluate()["held"]
    prefs["disc_day_loss_enabled"] = True
    clock.now = _t("2026-12-25T00:00:01Z")  # a new day
    view = again.evaluate()
    assert view["rows"][0]["key"] == "2026-12-25" and not view["held"] and len(said) == 2


def test_reaching_at_once_gives_one_notice_and_stores_both_levels(tmp_path) -> None:
    data = tmp_path / "data"
    prefs = _ui(display_tz="UTC", disc_week_loss_enabled=True, disc_week_loss=100.0, disc_week_loss_unit="usd")
    clock, said = Clock("2026-12-24T10:00:00Z"), []
    mon = _monitor(data, prefs, clock, said)
    mon.register()
    _order(data, "s1", "o1", "2026-12-24T08:00:00Z", "2026-12-24T09:00:00Z", -150.0)
    assert mon.evaluate()["held"] and said == [("حد ضرر هفتگی رسید", "reached")]
    levels = [r["level"] for r in discipline_rules.book(store.discipline_path(data, SYS)).notices(A)]
    assert levels == ["warn", "reached"]
    mon.evaluate()
    assert len(said) == 1


def test_after_limit_label_on_the_page_toast_and_telegram(tmp_path) -> None:
    data = tmp_path / "data"
    prefs = _ui(display_tz="UTC", disc_day_loss_enabled=True, disc_day_loss=10.0, disc_day_loss_unit="usd")
    clock, said = Clock("2026-12-24T10:00:00Z"), []
    mon = _monitor(data, prefs, clock, said)
    mon.register()
    log = EventLog()
    notifier = UiNotifier(log, None, session_id="s1", discipline=mon)
    notifier.notify("پیشنهاد ورود Buy XAUUSD.x", "ورود ...", kind="order", toast=("Buy Limit XAUUSD.x", "نقطه ورود"),
                    data={"order_id": "o1", "sl": 3995.0, "tp": 4010.0, "volume": 0.1})
    first = log.since(0)[-1]
    assert not first["title"].startswith("«") and "after_limit" not in first  # within the limits
    _order(data, "s1", "o1", "2026-12-24T08:00:00Z", "2026-12-24T09:00:00Z", -12.0)
    notifier.notify("خروج", "x", kind="exit", toast=("خروج", "-12$"), data={"order_id": "o1"})  # checked at once
    assert said == [("حد ضرر روزانه رسید", "reached")]
    notifier.notify("پیشنهاد ورود Buy XAUUSD.x", "ورود ...", kind="order", toast=("Buy Limit XAUUSD.x", "نقطه ورود"),
                    data={"order_id": "o2", "sl": 3995.0, "tp": 4010.0, "volume": 0.1})
    ev = log.since(0)[-1]
    assert ev["title"].startswith("«بعد از حد» ") and ev["short"][0] == "«بعد از حد» Buy Limit XAUUSD.x"
    assert ev["data"]["after_limit"] == ["حد ضرر روزانه"] and "معامله خودکار انجام نمی‌شود" in ev["body"]
    assert format_event(ev, {})[1].startswith("سیگنال: «بعد از حد» Buy Limit")
    _order(data, "s1", "o2", "2026-12-24T10:00:00Z")
    row = next(r for r in store.day_suggestions(data, SYS, dt.date(2026, 12, 24)) if r["order_id"] == "o2")
    assert row["after_limit"] == ["حد ضرر روزانه"] and mon.labelled == 1


def test_a_failing_evaluation_keeps_the_last_view(tmp_path, monkeypatch) -> None:
    data = tmp_path / "data"
    mon = _monitor(data, _ui(disc_day_loss_enabled=True), Clock("2026-12-24T10:00:00Z"), [])
    before = mon.evaluate()
    monkeypatch.setattr(discipline, "evaluate", lambda *a, **k: (_ for _ in ()).throw(OSError("locked")))
    assert mon.evaluate() is before


# ------------------------------------------------------------------------- live session + fake executor

def _turn_on(ui, **extra: Any) -> dict[str, Any]:
    assert ui.client.post("/api/settings", json={"console": X}).status_code == 200
    r = ui.client.post("/api/trade/enable", json={"confirmed": True, "trade_mode": "demo", "login_masked": "****5678",
                                                  **extra})
    assert r.status_code == 200, r.text
    return r.json()


def test_a_live_session_after_the_limit_labels_and_holds_automatic_trading(ui) -> None:
    now = pd.Timestamp.now(tz="UTC")
    acct = account_key("k1", None)  # the allowed account of the fake console
    assert ui.client.post("/api/settings", json={"display_tz": "UTC", "disc_month_loss_enabled": True,
                                                 "disc_month_loss": 50, "disc_month_loss_unit": "usd"}).status_code == 200
    _session(ui.data, "earlier", acct, 1000.0, (now - pd.Timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    t = (now - pd.Timedelta(seconds=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _order(ui.data, "earlier", "e1", t, t, -60.0)  # this month: -60.00 of a 50.00 cap
    _turn_on(ui)
    st = ui.start(trade="ask")  # saved by default: no question
    assert st["trade_choice"] is None and st["trade_session"] is not None
    disc = st["discipline"]
    assert disc["held"] and disc["account"] == acct and disc["rows"][0]["state"] == "reached"
    bridge = FakeBridge.made[-1]
    reason = bridge.kw["hold"]()
    assert reason and "بعد از حد" in reason and "حد ضرر ماهانه" in reason  # the executor gets no new order
    events = ui.client.get("/api/events").json()["events"]
    kinds = [e["kind"] for e in events]
    assert "discipline" in kinds
    assert any(e["kind"] == "discipline" and e.get("alert") and "رسید" in e["title"] for e in events)
    rows = discipline_rules.book(store.discipline_path(ui.data, SYS)).sessions()
    assert rows[st["session_id"]]["account"] == acct and rows[st["session_id"]]["account_fa"] == "****5678"
    ui.stop()
    st = ui.start(trade="no")  # signal only on the same console: the same account (the saved permission's)
    assert st["discipline"]["account"] == acct and st["discipline"]["held"]
    ui.stop()
    assert ui.client.get("/api/discipline").json()["held"] is True  # no session: read only
    n = sum(1 for e in ui.client.get("/api/events").json()["events"] if e["kind"] == "discipline" and e.get("alert"))
    assert n == 1  # the warning of the reached limit was given once, not at every start


def test_a_live_session_within_the_limits_has_no_hold(ui) -> None:
    ui.client.post("/api/settings", json={"disc_day_loss_enabled": True})
    _turn_on(ui)
    st = ui.start(trade="ask")
    assert st["discipline"]["enabled"] and not st["discipline"]["held"]
    assert FakeBridge.made[-1].kw["hold"]() is None
    st = ui.client.get("/api/status").json()
    assert st["discipline"]["rows"][0]["state"] == "ok"


def test_discipline_settings_api(ui) -> None:
    r = ui.client.post("/api/settings", json={"disc_day_profit_enabled": True, "disc_day_profit": 40,
                                              "disc_day_profit_unit": "usd", "telegram_discipline_enabled": False})
    assert r.status_code == 200 and r.json()["disc_day_profit"] == 40.0
    assert ui.client.post("/api/settings", json={"disc_day_profit_unit": "eur"}).status_code == 422
    r = ui.client.post("/api/settings", json={"disc_day_loss": 150})  # 150 % of the balance
    assert r.status_code == 400 and "حد ضرر روزانه" in r.text
    view = ui.client.get("/api/discipline").json()
    assert view["enabled"] and view["rows"][0]["label_fa"] == "هدف سود روزانه" and view["rows"][0]["limit_usd"] == 40.0


# ------------------------------------------------------------------------------- one initial permission

def test_one_initial_permission_is_saved_and_survives_a_restart(ui) -> None:
    view = _turn_on(ui)  # the "save" tick defaults on
    assert view["saved"] is True and ui.client.get("/api/settings").json()["trade_save_default"] is True
    st = ui.start(trade="ask")
    assert st["trade_choice"] is None and st["trade_session"]["login_masked"] == "****5678"
    ui.stop()
    ui.restart()
    st = ui.start(trade="ask")  # never asks again after a restart
    assert st["trade_choice"] is None and st["trade_session"] is not None
    ui.stop()
    # the user revoked the saved answer: the next session asks; its dialog tick defaults on again
    assert ui.client.post("/api/trade/forget").json()["saved"] is False
    assert ui.start(trade="ask")["trade_choice"]["available"] is True
    assert ui.start(trade="yes")["trade_session"] is not None
    ui.stop()
    assert ui.client.get("/api/trade").json()["saved"] is True
    # the user unticks "save" once: remembered for the tick of the next time
    ui.client.post("/api/trade/forget")
    assert ui.start(trade="yes", trade_remember=False)["trade_session"] is not None
    ui.stop()
    assert ui.client.get("/api/trade").json()["saved"] is False
    assert ui.client.get("/api/settings").json()["trade_save_default"] is False
    ui.client.post("/api/trade/off")
    assert _turn_on(ui)["saved"] is False  # the remembered tick
    assert _turn_on(ui, save=True)["saved"] is True
    # the console changed: everything is off and the question comes back only after switching it on again
    assert ui.client.post("/api/settings", json={"console": Y}).status_code == 200
    assert ui.client.get("/api/trade").json()["mode"] == "signal_only"
    assert ui.start(trade="ask")["trade_session"] is None
    ui.stop()


def test_the_instant_stop_still_revokes_everything(ui) -> None:
    _turn_on(ui)
    assert ui.start(trade="ask")["trade_session"] is not None
    assert ui.client.post("/api/trade/off").status_code == 200
    st = ui.client.get("/api/status").json()
    assert st["running"] and st["trade_session"] is None and FakeBridge.made[-1].finished
    assert ui.client.get("/api/trade").json() == {"mode": "signal_only", "console": None, "account": None,
                                                  "saved": False, "confirmed_at_utc": None}
    ui.stop()
    assert ui.start(trade="ask")["trade_session"] is None  # signal only until switched on again
