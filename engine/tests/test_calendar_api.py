"""Economic calendar over HTTP (P9): ``/api/calendar`` in the page's zone, settings, refresh, role access, and the
warning path (event log -> Windows notifier -> Telegram admin + users). No MT5, no network (MockTransport)."""

from __future__ import annotations

import datetime as dt
import io
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from alpha_engine.econ_calendar import EconomicCalendar
from alpha_engine.econ_calendar.forexfactory import FF_JSON_URL
from alpha_engine.signals_ui import store
from alpha_engine.signals_ui.app import create_app
from alpha_engine.signals_ui.worker import SessionManager
from alpha_engine.telegram_bot import FLAG_KEYS, format_event
from alpha_engine.users.auth import CSRF_COOKIE, AuthService, required_role
from alpha_engine.users.db import UserStore
from alpha_engine.users.notify import UserFanout
from fixtures.users_journal import PASSWORD, make_user

JSON_BODY = (Path(__file__).resolve().parent / "fixtures" / "calendar" / "ff_thisweek.json").read_bytes()
UTC = dt.timezone.utc


class Clock:
    def __init__(self, now: dt.datetime) -> None:
        self.now = now

    def __call__(self) -> dt.datetime:
        return self.now


class Recorder:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def notify(self, title: str, body: str, *, kind: str, toast: tuple[str, str] | None = None) -> None:
        self.calls.append({"title": title, "body": body, "kind": kind, "toast": toast})


@pytest.fixture
def env(tmp_path, make_settings):
    data_dir = tmp_path / "data"
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    clock = Clock(dt.datetime(2026, 12, 4, 13, 15, 10, tzinfo=UTC))
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, content=JSON_BODY) if str(request.url) == FF_JSON_URL else httpx.Response(404)

    cal = EconomicCalendar(data_dir, transport=httpx.MockTransport(handler), clock=clock)
    rec = Recorder()
    mgr = SessionManager(settings, notifier_factory=lambda: rec, echo=io.StringIO())
    users = UserStore(data_dir / "users" / "users.sqlite")
    auth = AuthService(users, bind_host="127.0.0.1", secret=b"k" * 32, clock=clock)
    app = create_app(settings, mgr, auth=auth, discover_consoles=lambda: [], telegram_factory=lambda a: None,
                     calendar=cal)
    client = TestClient(app, follow_redirects=False)
    yield {"client": client, "cal": cal, "clock": clock, "rec": rec, "mgr": mgr, "data": data_dir, "calls": calls,
           "auth": auth, "users": users, "app": app}
    mgr.stop(timeout=10)


def test_calendar_api_times_in_the_page_zone(env) -> None:
    c = env["client"]
    assert c.post("/api/calendar/refresh").json()["source"] == "ff_json"
    r = c.get("/api/calendar?from=2026-11-30&to=2026-12-05&importance=high&currencies=USD")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["tz"] == "Asia/Tehran" and out["from"] == "2026-11-30"  # the settings page's default zone
    nfp = next(e for e in out["events"] if e["title"] == "Non-Farm Employment Change")
    assert (nfp["time_utc"], nfp["time_local"], nfp["minutes_to"]) == ("2026-12-04T13:30:00Z", "2026-12-04 17:00", 14)
    assert [e["importance"] for e in out["events"]] == ["high"] * 3 and {e["currency"] for e in out["events"]} == {"USD"}
    assert out["next_high"]["title"] == "Non-Farm Employment Change"
    assert out["settings"]["warn_minutes"] == 15 and out["status"]["mt5_calendar"] is False
    ny = c.get("/api/calendar?from=2026-12-04&to=2026-12-04&tz=America/New_York&importance=high").json()
    assert {e["time_local"] for e in ny["events"]} == {"2026-12-04 08:30"}
    # a local day is cut in the zone: 4 Dec in Tehran starts at 3 Dec 20:30 UTC
    teh = c.get("/api/calendar?from=2026-12-02&to=2026-12-02").json()
    assert all(e["day_local"] == "2026-12-02" for e in teh["events"]) and len(teh["events"]) == 2
    for bad in ("tz=Mars/Base", "importance=urgent", "from=2026-12-05&to=2026-12-01", "from=2026-01-01&to=2026-12-01"):
        assert c.get(f"/api/calendar?{bad}").status_code == 400, bad


def test_settings_endpoint_and_telegram_tick(env) -> None:
    c = env["client"]
    r = c.post("/api/calendar/settings", json={"warn_minutes": 30, "currencies": "usd,eur", "pause_enabled": True})
    assert r.status_code == 200 and r.json()["currencies"] == ["USD", "EUR"] and r.json()["warn_minutes"] == 30
    assert c.get("/api/calendar/settings").json()["pause_enabled"] is True
    bad = c.post("/api/calendar/settings", json={"warn_minutes": 999})
    assert bad.status_code == 400 and bad.json()["detail"]["messages_fa"]
    assert c.post("/api/calendar/settings", json={"bogus": 1}).status_code == 422
    assert store.read_ui_settings(env["data"], "price_blocks")["telegram_calendar_enabled"] is True
    assert c.post("/api/settings", json={"telegram_calendar_enabled": False}).json()["telegram_calendar_enabled"] is False
    page = c.get("/").text
    assert 'id="tgCalendar"' in page and "telegram_calendar_enabled" in page and "CAL_TEXT" in page


def test_roles_user_sees_the_calendar_but_not_its_settings(env) -> None:
    assert required_role("/api/calendar") == "admin" and required_role("/api/user/calendar") == "user"
    make_user(env["users"], "boss", "admin")
    make_user(env["users"], "ali")
    c = env["client"]
    assert c.get("/api/user/calendar").status_code == 401
    r = c.post("/api/auth/login", json={"username": "ali", "password": PASSWORD})
    assert r.status_code == 200
    headers = {"X-CSRF-Token": c.cookies[CSRF_COOKIE]}
    mine = c.get("/api/user/calendar?tz=UTC")
    assert mine.status_code == 200 and "status" not in mine.json() and "settings" not in mine.json()
    for method, path in (("GET", "/api/calendar"), ("GET", "/api/calendar/settings"),
                         ("POST", "/api/calendar/settings"), ("POST", "/api/calendar/refresh")):
        assert c.request(method, path, headers=headers, json={}).status_code == 403, path
    assert env["calls"] == []  # a user can never make the server ask the feed
    page = c.get("/app").text
    assert "/api/user/calendar" in page and "tab_calendar" in page


def test_warning_goes_to_the_page_log_and_the_windows_notifier(env) -> None:
    cal = env["cal"]
    cal.refresh(force=True)
    cal.tick()  # 13:15:10 -> NFP + unemployment at 13:30 are due
    events = env["client"].get("/api/events?after=0").json()["events"]
    warn = [e for e in events if e["kind"] == "calendar"]
    assert len(warn) == 1 and warn[0]["alert"] is True
    assert warn[0]["title"] == "خبر مهم تا 15 دقیقه دیگر: USD"
    assert warn[0]["body"].splitlines()[0].startswith("17:00 — USD Non-Farm Employment Change")
    assert warn[0]["data"]["time_utc"] == "2026-12-04T13:30:00Z" and len(warn[0]["data"]["events"]) == 2
    (call,) = env["rec"].calls
    assert call["kind"] == "calendar" and call["toast"][0] == "خبر مهم USD تا 15 دقیقه"
    cal.tick()
    assert len(env["rec"].calls) == 1  # once only


def test_windows_toast_follows_the_page_notification_tick(tmp_path: Path, make_settings) -> None:
    from alpha_engine.systems.live import ConsoleNotifier, ToastNotifier

    data_dir = tmp_path / "data"
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    shown: list[list[str]] = []

    def toast_factory() -> ToastNotifier:
        return ToastNotifier(console=ConsoleNotifier(out=io.StringIO(), beep=None),
                             runner=lambda cmd: shown.append(cmd) or 0, background=False)

    clock = Clock(dt.datetime(2026, 12, 4, 13, 20, tzinfo=UTC))
    cal = EconomicCalendar(data_dir, transport=httpx.MockTransport(lambda r: httpx.Response(200, content=JSON_BODY)),
                           clock=clock)
    mgr = SessionManager(settings, notifier_factory=toast_factory, echo=io.StringIO())
    client = TestClient(create_app(settings, mgr, discover_consoles=lambda: [], telegram_factory=lambda a: None,
                                   calendar=cal))
    cal.refresh(force=True)
    assert client.post("/api/settings", json={"notify_toast_enabled": False}).status_code == 200
    cal.tick()
    assert shown == [] and [e["kind"] for e in mgr.log.since(0)] == ["calendar"]  # page row, no toast
    clock.now = dt.datetime(2026, 12, 1, 14, 50, tzinfo=UTC)  # ISM 15:00
    client.post("/api/settings", json={"notify_toast_enabled": True})
    cal.tick()
    assert len(shown) == 1  # "calendar" is one of the toast kinds
    mgr.stop(timeout=10)


def test_telegram_format_tick_and_user_fanout(env) -> None:
    event = {"kind": "calendar", "alert": True, "title": "خبر مهم تا 15 دقیقه دیگر: USD",
             "body": "17:00 — USD Non-Farm Employment Change", "seq": 1}
    assert format_event(event) == ("calendar", "خبر مهم تا 15 دقیقه دیگر: USD\n17:00 — USD Non-Farm Employment Change")
    assert FLAG_KEYS["calendar"] == "telegram_calendar_enabled"
    users = env["users"]
    make_user(users, "boss", "admin", telegram_chat_id="9000")
    make_user(users, "ali", telegram_chat_id="5001")
    make_user(users, "reza")  # no chat linked
    make_user(users, "off", telegram_chat_id="5003", disabled=True)
    out = UserFanout(users, lambda day: [], lambda day, sid: 100.0)(event)
    assert out == [("5001", "خبر مهم تا 15 دقیقه دیگر: USD\n17:00 — USD Non-Farm Employment Change")]
    assert UserFanout(users, lambda day: [], lambda day, sid: 100.0)({**event, "alert": False}) == []


def test_bot_sends_calendar_warnings_with_the_tick_and_even_during_a_replay(env) -> None:
    from alpha_engine.telegram_bot import BotActions, TelegramBot, TelegramConfig

    prefs = {"telegram_calendar_enabled": True}
    actions = BotActions(status=lambda: {}, trade_view=lambda: {}, start=lambda *a: {}, stop=lambda: None,
                         panic=lambda: {}, save_blocks=lambda *a: {}, session_info=lambda: {"mode": "replay"},
                         prefs=lambda: prefs, default_preset=lambda: None)
    bot = TelegramBot(TelegramConfig(token="123456:" + "A" * 30, chat_id="4242"), actions,
                      transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True, "result": []})))
    event = {"kind": "calendar", "alert": True, "title": "خبر مهم", "body": "x"}
    bot.on_event(event)
    assert bot.view()["queued"] == 1
    bot.on_event({"kind": "order", "alert": True, "title": "t", "body": "b"})  # replay signals: never
    assert bot.view()["queued"] == 1
    prefs["telegram_calendar_enabled"] = False
    bot.on_event(event)
    assert bot.view()["queued"] == 1
