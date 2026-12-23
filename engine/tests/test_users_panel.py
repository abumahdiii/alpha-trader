"""User panel (P7): only shown signals and only sanitized fields, the volume worked example, own journal with the
virtual result at the user's volume, admin plan/duration, Telegram /link + per-user fan-out through a fake Bot API,
the accounts CLI and the server start refusals. No MT5, no network, no order."""

from __future__ import annotations

import io
import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from alpha_engine.signals_ui.app import create_app
from alpha_engine.signals_ui.worker import SessionManager
from alpha_engine.telegram_bot import LINK_TRIES
from alpha_engine.tools import signals_ui as signals_cli
from alpha_engine.tools import users as users_cli
from alpha_engine.users.auth import AuthService
from alpha_engine.users.db import UserStore
from alpha_engine.users.views import PUBLIC_FIELDS, signal_volumes
from fixtures.users_journal import DAY, PASSWORD, make_user, signal_rows, write_day
from test_telegram_bot import CHAT, FakeTelegram, drain, make_bot, msg
from test_users_access import Clock, accounts, login  # noqa: F401 - accounts is a fixture

ENGINE_DIR = Path(__file__).resolve().parents[1]
D = DAY.isoformat()
EXIT_B10 = {"event": "exit", "order_id": "S1-B10-10", "time_utc": f"{D}T11:30:00Z", "price": 3807.75,
            "net_pnl": 12.40, "reason": "TP"}
FILL_B10 = {"event": "fill", "order_id": "S1-B10-10", "time_utc": f"{D}T10:05:00Z", "price": 3801.6}


def seed(client: TestClient, auth: AuthService, plan: str = "pro") -> dict[str, str]:
    data = Path(client.app.state.manager.settings.data_dir)
    write_day(data, signal_rows(), [FILL_B10, EXIT_B10])
    make_user(auth.store, "boss", "admin")
    make_user(auth.store, "ali", plan=plan, joined=f"{D}T08:30:00Z", balance=1000.0)
    return login(client, "ali")


def test_user_sees_only_shown_signals_without_admin_fields(accounts) -> None:
    client, auth = accounts()
    seed(client, auth)
    r = client.get(f"/api/user/signals?date={D}")
    assert r.status_code == 200
    body = r.json()
    assert body["shown"] == 3 and body["hidden"] == 1  # 08:00 before joining, 09-11 shown, 12:00 over the cap
    times = sorted({s["placed_utc"][11:16] for s in body["signals"]})
    assert times == ["09:00", "10:00", "11:00"] and len(body["signals"]) == 4  # 09:00 has two legs
    allowed = set(PUBLIC_FIELDS) | {"signal_key", "my_size", "my_virtual_pnl", "my_track"}
    for s in body["signals"]:
        assert set(s) <= allowed
        for secret in ("volume", "real", "params_hash", "preset", "track_status", "actual_pnl_usd"):
            assert secret not in s
    me = client.get("/api/user/me").json()
    assert me["plan_now"] == "pro" and me["cap"] == 3 and me["telegram"] == {"linked": False, "available": False}
    assert "console" not in json.dumps(me) and "login_masked" not in json.dumps(me)


def test_volume_worked_example_and_virtual_result_at_my_volume(accounts) -> None:
    client, auth = accounts()
    h = seed(client, auth)
    r = client.post("/api/user/size", json={"date": D, "session_id": "080000", "order_id": "S1-B10-10"}, headers=h)
    assert r.json()["volume"] == 0.02 and r.json()["risk_usd"] == 8.20 and r.json()["margin_usd"] == 76.03
    assert client.post("/api/user/settings", json={"risk_mode": "usd", "risk_value": 25}, headers=h).status_code == 200
    r = client.post("/api/user/size", json={"entry": 3801.6, "sl": 3797.5}, headers=h).json()
    assert r["volume"] == 0.06 and r["risk_usd"] == 24.60
    row = next(s for s in client.get(f"/api/user/signals?date={D}").json()["signals"] if s["order_id"] == "S1-B10-10")
    assert row["virtual_status"] == "tp" and row["my_size"]["volume"] == 0.06 and row["my_virtual_pnl"] == 37.20
    for bad in ({"risk_mode": "pct", "risk_value": 11}, {"risk_mode": "usd", "risk_value": 1000},
                {"balance": -1}):
        assert client.post("/api/user/settings", json=bad, headers=h).status_code in (400, 422), bad
    hidden = client.post("/api/user/size", json={"date": D, "session_id": "080000", "order_id": "S1-B12-12"},
                         headers=h)
    assert hidden.status_code == 404  # over the cap: not even its volume


def test_two_leg_signal_splits_the_users_risk() -> None:
    from alpha_engine.users.db import User

    user = User(id=1, username="u", role="user", disabled=False, created_utc="", plan="pro", plan_expires_utc=None,
                failed_count=0, locked_until_utc=None, balance=1000.0, risk_mode="pct", risk_value=1.0,
                leverage=100.0, telegram_chat_id=None, note="", password_changed_utc="")
    legs = [{"entry_price": 3803.2, "sl": 3797.5, "volume": 0.01}, {"entry_price": 3801.0, "sl": 3797.5, "volume": 0.02}]
    a, b = signal_volumes(user, legs, 100.0)  # admin risks 5.70 $ and 7.00 $ -> shares 0.449 / 0.551
    assert (a["share"], b["share"]) == (0.4488, 0.5512)
    assert a["accepted"] is False and a["risk_budget_usd"] == 4.49  # 4.49 / 570 = 0.0079 lot < 0.01
    assert b["volume"] == 0.01 and b["risk_budget_usd"] == 5.51


def test_own_journal_and_tracking_only_for_shown_signals(accounts) -> None:
    client, auth = accounts()
    h = seed(client, auth)
    ok = client.post("/api/user/track", json={"date": D, "session_id": "080000", "order_id": "S1-B10-10",
                                               "status": "closed", "actual_entry": 3801.0, "actual_exit": 3806.0,
                                               "actual_volume": 0.03, "note": "=cmd"}, headers=h)
    assert ok.status_code == 200 and ok.json()["row"]["actual_pnl_usd"] == 15.0  # (3806 - 3801) x 100 x 0.03
    assert ok.json()["row"]["note"] == "'=cmd"
    for oid in ("S1-B12-12", "S1-B8-8", "nope"):  # hidden by the cap, before joining, unknown
        r = client.post("/api/user/track", json={"date": D, "session_id": "080000", "order_id": oid,
                                                  "status": "taken"}, headers=h)
        assert r.status_code == 404, oid
    j = client.get(f"/api/user/journal?from={D}&to={D}").json()
    assert j["total"] == {"signals": 3, "virtual_closed": 1, "virtual_wins": 1, "virtual_pnl": 12.4, "taken": 1,
                          "actual_closed": 1, "actual_pnl": 15.0}
    assert j["days"][0]["hidden"] == 1
    # the admin's own tracking file is untouched
    admin_csv = Path(client.app.state.manager.settings.data_dir) / "systems" / "price_blocks" / "live" / "tracking.csv"
    assert not admin_csv.exists()
    other = TestClient(client.app, follow_redirects=False)
    make_user(auth.store, "sara", plan="ultra", joined=f"{D}T00:00:00Z", balance=500.0)
    login(other, "sara")
    rows = other.get(f"/api/user/signals?date={D}").json()["signals"]
    assert len({r["signal_key"] for r in rows}) == 5 and all(r["my_track"] is None for r in rows)  # not ali's
    assert client.get("/api/user/journal?from=2026-01-01&to=2026-12-31").status_code == 400  # > 93 days


def test_admin_gives_a_plan_with_a_duration_and_edits_caps(accounts) -> None:
    client, auth = accounts()
    make_user(auth.store, "boss", "admin")
    ali = make_user(auth.store, "ali")
    h = login(client, "boss")
    r = client.post(f"/api/admin/users/{ali.id}", json={"plan": "ultra", "duration": "3m"}, headers=h).json()
    row = next(u for u in r["users"] if u["id"] == ali.id)
    assert row["plan"] == row["plan_now"] == "ultra" and row["plan_expires_utc"] is not None
    assert client.post("/api/admin/plans", json={"caps": {"free": 2, "ultra": None}}, headers=h).json()["caps"] == \
        {"free": 2, "pro": 3, "ultra": None}
    assert client.post("/api/admin/plans", json={"caps": {"gold": 1}}, headers=h).status_code == 400
    r = client.post(f"/api/admin/users/{ali.id}", json={"duration": "permanent"}, headers=h).json()
    assert next(u for u in r["users"] if u["id"] == ali.id)["plan_expires_utc"] is None


# ---------------------------------------------------------------------------------------------- Telegram

def _tg_app(tmp_path, make_settings) -> tuple[TestClient, AuthService, FakeTelegram, Any]:
    fake = FakeTelegram()
    store = UserStore(tmp_path / "data" / "users" / "users.sqlite")
    auth = AuthService(store, secret=b"k" * 32, clock=Clock())
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(tmp_path / "data")})
    mgr = SessionManager(settings, notifier_factory=lambda: None, echo=io.StringIO())
    holder: dict[str, Any] = {}

    def factory(actions):
        holder["bot"] = make_bot(fake, actions)
        return holder["bot"]

    app = create_app(settings, mgr, auth=auth, discover_consoles=lambda: [], telegram_factory=factory)
    return TestClient(app, follow_redirects=False), auth, fake, holder["bot"]


def sent_to(fake: FakeTelegram, chat: str) -> list[str]:
    return [p["text"] for m, p in fake.calls if m == "sendMessage" and str(p["chat_id"]) == chat]


def test_link_code_then_signals_and_follow_ups_go_to_the_users_chat(tmp_path, make_settings) -> None:
    client, auth, fake, bot = _tg_app(tmp_path, make_settings)
    data = Path(client.app.state.manager.settings.data_dir)
    make_user(auth.store, "boss", "admin")
    make_user(auth.store, "ali", plan="free", joined=f"{D}T00:00:00Z", balance=1000.0)
    h = login(client, "ali")
    code = client.post("/api/user/telegram/code", headers=h).json()["code"]
    assert len(code) == 8
    bot.handle_update(msg(f"/link {code}", chat="555"))
    bot.handle_update(msg(f"/link {code}", chat="556"))  # one use only
    bot.handle_update(msg("/stop", chat="555"))  # a user chat never commands the session
    bot.handle_update(msg("/link ABCDEFGH"))  # the admin chat is never linked
    drain(bot)
    assert sent_to(fake, "555") == ["اتصال انجام شد. از این پس سیگنال‌های شما (طبق پلن) به همین چت می‌آید."]
    assert "نامعتبر" in sent_to(fake, "556")[0] and "ادمین" in sent_to(fake, CHAT)[0]
    assert auth.store.by_username("ali").telegram_chat_id == "555"
    assert client.get("/api/user/me").json()["telegram"] == {"linked": True, "available": True}
    # two signals arrive: free = 1 per day, so only the first reaches the user's chat
    rows = signal_rows()
    write_day(data, rows[:1])
    order = {"kind": "order", "alert": True, "session_id": "080000", "title": "t", "body": "b",
             "short": ["Buy Limit XAUUSD.x", "نقطه ورود: 3801.6"],
             "data": {"event": "order", "order_id": "S1-B8-8", "time_utc": f"{D}T08:00:00Z", "side": "buy",
                      "price": 3801.6, "sl": 3797.5, "tp": 3807.75, "volume": 0.02}}
    bot.on_event(order)
    write_day(data, rows[1:2])
    bot.on_event({**order, "data": {**order["data"], "order_id": "S1-B9-9", "time_utc": f"{D}T09:00:00Z"}})
    bot.on_event({"kind": "modify", "alert": True, "session_id": "080000", "title": "t", "body": "b",
                  "short": ["Buy XAUUSD.x ورود 3801.60: 0.5R", "SL → 3801.60"],
                  "data": {"order_id": "S1-B8-8", "time_utc": f"{D}T08:40:00Z"}})
    bot.on_event({"kind": "exit", "alert": True, "session_id": "080000", "title": "t", "body": "b",
                  "short": ["خروج Buy XAUUSD.x — حد سود", "+12.40$"],
                  "data": {"order_id": "S1-B9-9", "time_utc": f"{D}T10:00:00Z", "net_pnl": 12.4}})  # hidden one
    drain(bot)
    user_msgs = sent_to(fake, "555")[1:]
    assert len(user_msgs) == 2
    assert user_msgs[0].startswith("سیگنال: Buy Limit XAUUSD.x") and "حجم پیشنهادی شما: 0.02 لات (ریسک 8.20$)" in \
        user_msgs[0] and "SL 3797.5 | TP 3807.75" in user_msgs[0]
    assert user_msgs[1].startswith("اقدام: SL")
    assert not any("$" in m and "نتیجه" in m for m in user_msgs)
    assert len([t for t in sent_to(fake, CHAT) if t.startswith("سیگنال:")]) == 2  # the admin gets both


def test_link_attempts_are_limited_per_chat(tmp_path, make_settings) -> None:
    _, auth, fake, bot = _tg_app(tmp_path, make_settings)
    make_user(auth.store, "boss", "admin")
    for i in range(LINK_TRIES + 2):
        bot.handle_update(msg("/link WRONG123", chat="600", update_id=i + 1))
    bot.handle_update(msg("hello", chat="601"))  # not a command: no answer
    bot.handle_update(msg("/start", chat="602"))  # the Start button: how to link
    drain(bot)
    answers = sent_to(fake, "600")
    assert len(answers) == LINK_TRIES + 2 and "زیاد" in answers[-1] and "زیاد" not in answers[0]
    assert sent_to(fake, "601") == [] and "/link" in sent_to(fake, "602")[0]


# --------------------------------------------------------------------------------------------------- CLI

def test_users_cli_create_admin_reads_the_password_safely(make_settings, tmp_path) -> None:
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(tmp_path / "data")})
    out = io.StringIO()
    assert users_cli.run(["create-user", "--username", "ali", "--password-stdin"], settings=settings,
                         stdin=io.StringIO(PASSWORD + "\n"), out=out) == 2  # no admin yet
    asked = iter([PASSWORD, "different!"])
    assert users_cli.run(["create-admin", "--username", "boss"], settings=settings, out=out,
                         ask=lambda _p: next(asked)) == 2  # the two entries differ
    assert users_cli.run(["create-admin", "--username", "boss", "--password-stdin"], settings=settings,
                         stdin=io.StringIO(PASSWORD + "\r\n"), out=out) == 0
    assert users_cli.run(["create-user", "--username", "ali", "--plan", "pro", "--duration", "1m"],
                         settings=settings, out=out, ask=lambda _p: PASSWORD) == 0
    assert users_cli.run(["disable", "--username", "boss"], settings=settings, out=out) == 2  # last admin
    assert users_cli.run(["set-plan", "--username", "ali", "--plan", "ultra"], settings=settings, out=out) == 0
    out = io.StringIO()
    assert users_cli.run(["list"], settings=settings, out=out) == 0
    text = out.getvalue()
    assert "boss" in text and "plan=ultra" in text and PASSWORD not in text and "scrypt" not in text
    assert "--password " not in users_cli.build_parser().format_help()
    store = UserStore(settings.users_db_path)
    assert store.path == tmp_path / "data" / "users" / "users.sqlite"
    assert store.by_username("ali").plan == "ultra"


def test_server_refuses_a_public_bind_without_admin_or_https(make_settings, tmp_path) -> None:
    served: list[dict[str, Any]] = []
    opened: list[str] = []

    def fake_serve(app, host, port, **tls) -> None:
        served.append({"host": host, "port": port, **tls})

    env = {"ALPHA_TRADER_DATA_DIR": str(tmp_path / "data")}
    settings = make_settings("", environ=env)
    assert signals_cli.run(["--host", "0.0.0.0", "--no-browser"], settings=settings, serve=fake_serve) == 2
    users_cli.run(["create-admin", "--username", "boss", "--password-stdin"], settings=settings,
                  stdin=io.StringIO(PASSWORD + "\n"), out=io.StringIO())
    assert signals_cli.run(["--host", "0.0.0.0"], settings=settings, serve=fake_serve) == 2  # no HTTPS
    assert served == []
    assert signals_cli.run(["--host", "0.0.0.0", "--insecure-http"], settings=settings, serve=fake_serve,
                           open_browser=opened.append) == 0
    assert served[-1] == {"host": "0.0.0.0", "port": 8765} and opened == []  # no browser on a server
    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    cert.write_text("x")
    one = make_settings("", environ={**env, "SIGNALS_UI_SSL_CERTFILE": str(cert)})
    assert signals_cli.run(["--host", "0.0.0.0"], settings=one, serve=fake_serve) == 2  # cert without key
    key.write_text("y")
    both = make_settings("", environ={**env, "SIGNALS_UI_SSL_CERTFILE": str(cert), "SIGNALS_UI_SSL_KEYFILE": str(key),
                                      "SIGNALS_UI_HOST": "0.0.0.0"})
    assert signals_cli.run(["--no-browser"], settings=both, serve=fake_serve) == 0
    assert served[-1] == {"host": "0.0.0.0", "port": 8765, "ssl_certfile": str(cert), "ssl_keyfile": str(key)}


def test_task_scheduler_script_is_parameterized_and_never_run_by_tests() -> None:
    text = (ENGINE_DIR.parent / "scripts" / "register_server_task.ps1").read_text(encoding="utf-8")
    assert "alpha_engine.tools.signals_ui" in text and "--no-browser" in text and "$PSScriptRoot" in text
    assert "SupportsShouldProcess" in text and "-AtStartup" in text and "DEV_MODE=false" in text
    assert not re.search(r"\b[A-Za-z]:\\", text)  # no fixed drive path


@pytest.mark.parametrize("name", ["login.html", "user.html", "admin_users.html"])
def test_pages_are_offline_rtl_and_keep_texts_in_one_catalog(name) -> None:
    html = (ENGINE_DIR / "alpha_engine" / "users" / "static" / name).read_text(encoding="utf-8")
    assert 'dir="rtl"' in html and "const I18N = { fa:" in html and "http://" not in html and "https://" not in html
    if name != "login.html":
        assert "X-CSRF-Token" in html
