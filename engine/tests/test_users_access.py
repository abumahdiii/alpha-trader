"""Accounts (P7): the role of EVERY route (default deny), local single-user mode, login cookie, CSRF, lockout,
logout / reset / disable ending logins, admin self-protection, and no secret in the logs. No MT5, no network."""

from __future__ import annotations

import datetime as dt
import io
import re
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.routing import Route

from alpha_engine.logging_setup import configure_logging
from alpha_engine.signals_ui.app import create_app
from alpha_engine.signals_ui.worker import SessionManager
from alpha_engine.users.auth import COOKIE, CSRF_COOKIE, AuthService, required_role
from alpha_engine.users.db import UserStore
from alpha_engine.users.web import _safe_next
from fixtures.users_journal import PASSWORD, make_user


class Clock:
    def __init__(self) -> None:
        self.now = dt.datetime(2026, 12, 23, 10, 0, tzinfo=dt.timezone.utc)

    def __call__(self) -> dt.datetime:
        return self.now


@pytest.fixture
def accounts(tmp_path, make_settings):
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(tmp_path / "data")})
    made: list[SessionManager] = []

    def build(bind: str = "127.0.0.1", *, https: bool = False, clock: Any = None,
              base_url: str = "http://testserver") -> tuple[TestClient, AuthService]:
        store = UserStore(tmp_path / "data" / "users" / "users.sqlite")
        auth = AuthService(store, bind_host=bind, secret=b"k" * 32, https=https, clock=clock or Clock())
        mgr = SessionManager(settings, notifier_factory=lambda: None, echo=io.StringIO())
        made.append(mgr)
        app = create_app(settings, mgr, auth=auth, discover_consoles=lambda: [], telegram_factory=lambda a: None)
        return TestClient(app, follow_redirects=False, base_url=base_url), auth

    yield build
    for mgr in made:
        mgr.stop(timeout=10)


def login(client: TestClient, name: str, password: str = PASSWORD) -> dict[str, str]:
    r = client.post("/api/auth/login", json={"username": name, "password": password})
    assert r.status_code == 200, r.text
    return {"X-CSRF-Token": client.cookies[CSRF_COOKIE]}


def all_routes(routes: list[Any]) -> list[Any]:
    """Every route, also inside routers added with ``include_router`` (FastAPI >= 0.14x keeps them in an
    ``_IncludedRouter`` entry instead of copying them into ``app.routes``)."""
    out: list[Any] = []
    for r in routes:
        inner = getattr(r, "original_router", None)
        out.extend(all_routes(list(inner.routes)) if inner is not None else [r])
    return out


def concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "1", path)


# ---------------------------------------------------------------------------------------- route walk

def test_every_registered_route_is_denied_without_the_right_role(accounts) -> None:
    client, auth = accounts()
    make_user(auth.store, "boss", "admin")
    make_user(auth.store, "ali")
    routes = [(r.path, sorted(r.methods - {"HEAD"})) for r in all_routes(client.app.routes)
              if isinstance(r, (APIRoute, Route)) and r.methods]
    assert len(routes) > 60  # the whole app, P7 routes included
    public, user_ok, admin_only = [], [], []
    for path, methods in routes:
        need = required_role(concrete(path))
        (public if need == "public" else user_ok if need == "user" else admin_only).append((path, methods))
    assert {p for p, _ in public} == {"/login", "/api/auth/login", "/api/auth/me"}
    assert all(p in ("/app", "/api/auth/logout", "/api/auth/password") or p.startswith("/api/user/")
               for p, _ in user_ok)
    anon = TestClient(client.app, follow_redirects=False)
    for path, methods in user_ok + admin_only:
        for method in methods:
            r = anon.request(method, concrete(path))
            expect = 401 if path.startswith("/api/") else 303
            assert r.status_code == expect, (method, path, r.status_code)
    login(client, "ali")  # a logged-in user (with a valid CSRF token) still gets no admin route
    headers = {"X-CSRF-Token": client.cookies[CSRF_COOKIE]}
    for path, methods in admin_only:
        for method in methods:
            r = client.request(method, concrete(path), headers=headers)
            if path.startswith("/api/"):
                assert r.status_code == 403, (method, path, r.status_code)
            else:
                assert r.status_code == 303 and r.headers["location"] == "/app", (method, path)
    admin_paths = {p for p, _ in admin_only}
    assert {"/", "/admin", "/admin/users", "/api/status", "/api/settings", "/api/events", "/api/consoles",
            "/api/trade/enable", "/api/session/start", "/api/telegram", "/api/backtests", "/api/admin/users",
            "/api/admin/plans", "/api/openapi.json", "/api/report", "/api/report.csv", "/api/calendar",
            "/api/calendar/settings", "/api/calendar/refresh", "/api/ai", "/api/ai/settings", "/api/ai/key",
            "/api/ai/key/clear", "/api/ai/test", "/api/ai/run", "/api/ai/analyses", "/api/ai/compare"} <= admin_paths
    assert not any(p.startswith("/api/user/ai") for p, _ in user_ok)  # the AI news layer is admin-only (P13)
    assert "/api/user/calendar" in {p for p, _ in user_ok}  # the calendar itself is public facts (P9)


def test_unlisted_paths_default_to_admin() -> None:
    for path in ("/", "/api/status", "/api/new-p2-report", "/api/admin/users", "/admin", "/api/users", "/apps",
                 "/api/user", "/api/auth/login/x", "/api/openapi.json", "/nothing"):
        assert required_role(path) == "admin", path
    assert required_role("/api/user/signals") == "user" and required_role("/login") == "public"


# ------------------------------------------------------------------------------------------ local mode

def test_local_mode_without_admin_keeps_the_single_user_page(accounts) -> None:
    client, auth = accounts()
    assert not auth.store.exists()
    assert client.get("/api/status").status_code == 200
    assert client.post("/api/session/stop").status_code == 200  # no login, no CSRF token (today's page)
    assert client.get("/").status_code == 200 and client.get("/admin/users").status_code == 200
    assert not auth.store.exists()  # reading never creates the accounts database
    assert client.get("/api/status", headers={"X-Forwarded-For": "8.8.8.8"}).status_code == 401  # a proxy
    assert client.get("/api/status", headers={"Forwarded": "for=8.8.8.8"}).status_code == 401
    # DNS rebinding: evil.example resolved to 127.0.0.1; Origin == Host passes the page's check, never local mode
    rebind = {"Origin": "http://evil.example:8765", "Host": "evil.example:8765"}
    assert client.post("/api/session/stop", headers=rebind).status_code == 401
    assert client.post("/api/session/stop", headers={"Origin": "http://127.0.0.1:8765"}).status_code == 200
    me = client.get("/api/auth/me").json()
    assert me == {"authenticated": True, "role": "admin", "local_mode": True, "username": None}
    assert client.get("/api/user/me").status_code == 403  # the local admin has no user account


def test_no_local_mode_on_a_public_bind(accounts) -> None:
    client, _ = accounts("0.0.0.0")
    assert client.get("/api/status").status_code == 401
    assert client.get("/").status_code == 303 and client.get("/").headers["location"].startswith("/login")


def test_first_admin_from_the_page_ends_local_mode(accounts) -> None:
    client, auth = accounts()
    r = client.post("/api/admin/users", json={"username": "ali", "password": PASSWORD, "role": "user"})
    assert r.status_code == 400  # a user before any admin would lock the local admin out
    r = client.post("/api/admin/users", json={"username": "Boss", "password": PASSWORD, "role": "admin"})
    assert r.status_code == 200 and r.json()["created"]["username"] == "boss"
    assert "password_hash" not in str(r.json())
    assert client.get("/api/status").status_code == 401
    login(client, "boss")
    assert client.get("/api/status").status_code == 200


# --------------------------------------------------------------------------------- login / cookie / csrf

def test_login_cookie_flags_csrf_and_logout(accounts) -> None:
    client, auth = accounts(https=True, base_url="https://testserver")
    make_user(auth.store, "boss", "admin")
    r = client.post("/api/auth/login", json={"username": "BOSS ", "password": PASSWORD})
    assert r.status_code == 200 and r.json()["redirect"] == "/"
    cookies = r.headers.get_list("set-cookie")
    session = next(c for c in cookies if c.startswith(COOKIE + "="))
    csrf = next(c for c in cookies if c.startswith(CSRF_COOKIE + "="))
    for flag in ("HttpOnly", "SameSite=strict", "Secure", "Path=/", "Max-Age=43200"):
        assert flag.lower() in session.lower(), flag
    assert "httponly" not in csrf.lower() and "secure" in csrf.lower()
    token = client.cookies[COOKIE]
    assert token.startswith("v1.") and len(token.split(".")) == 4
    assert auth.store.session(token.split(".")[2]) is None  # the database keeps only the hash of the id
    headers = {"X-CSRF-Token": client.cookies[CSRF_COOKIE]}
    assert client.post("/api/session/stop").status_code == 403  # no token
    assert client.post("/api/session/stop", headers={"X-CSRF-Token": "wrong"}).status_code == 403
    assert client.post("/api/session/stop", headers=headers).status_code == 200
    assert client.post("/api/auth/logout", headers=headers).status_code == 200
    replay = TestClient(client.app, follow_redirects=False, base_url="https://testserver", cookies={COOKIE: token})
    assert replay.get("/api/status").status_code == 401  # the old cookie is dead


def test_http_cookie_is_not_secure_and_tampered_or_expired_cookies_fail(accounts) -> None:
    clock = Clock()
    client, auth = accounts(clock=clock)
    boss = make_user(auth.store, "boss", "admin")
    r = client.post("/api/auth/login", json={"username": "boss", "password": PASSWORD})
    assert "secure" not in next(c for c in r.headers.get_list("set-cookie") if c.startswith(COOKIE)).lower()
    token = client.cookies[COOKIE]
    v, uid, sid, mac = token.split(".")
    other = make_user(auth.store, "ali")
    for bad in (f"{v}.{other.id}.{sid}.{mac}", f"{v}.{uid}.{sid}.{'0' * 64}", "v1.x.y.z", "garbage"):
        c = TestClient(client.app, follow_redirects=False, cookies={COOKIE: bad})
        assert c.get("/api/status").status_code == 401, bad
    assert auth.unsign(token) == (boss.id, sid)
    clock.now += dt.timedelta(hours=13)  # past the 12 h session
    assert client.get("/api/status").status_code == 401


def test_wrong_password_unknown_user_lockout_and_ip_throttle(accounts) -> None:
    clock = Clock()
    client, auth = accounts(clock=clock)
    make_user(auth.store, "boss", "admin")
    bad = client.post("/api/auth/login", json={"username": "boss", "password": "wrong password"})
    unknown = client.post("/api/auth/login", json={"username": "nobody", "password": "wrong password"})
    assert bad.status_code == unknown.status_code == 401 and bad.json() == unknown.json()
    for _ in range(4):
        client.post("/api/auth/login", json={"username": "boss", "password": "wrong password"})
    locked = client.post("/api/auth/login", json={"username": "boss", "password": PASSWORD})
    assert locked.status_code == 423  # the right password is refused while locked (same answer as a wrong one)
    assert client.post("/api/auth/login", json={"username": "boss", "password": "x" * 9}).status_code == 423
    clock.now += dt.timedelta(minutes=16)
    login(client, "boss")
    assert auth.store.by_username("boss").failed_count == 0
    for _ in range(20):
        client.post("/api/auth/login", json={"username": "nobody", "password": "wrong password"})
    assert client.post("/api/auth/login", json={"username": "boss", "password": PASSWORD}).status_code == 429


def test_admin_actions_end_logins_and_protect_the_last_admin(accounts) -> None:
    client, auth = accounts()
    boss = make_user(auth.store, "boss", "admin")
    ali = make_user(auth.store, "ali")
    h = login(client, "boss")
    user_client = TestClient(client.app, follow_redirects=False)
    login(user_client, "ali")
    assert user_client.get("/api/user/me").status_code == 200
    assert client.post(f"/api/admin/users/{boss.id}", json={"disabled": True}, headers=h).status_code == 400
    assert client.post(f"/api/admin/users/{boss.id}", json={"role": "user"}, headers=h).status_code == 400
    r = client.post(f"/api/admin/users/{ali.id}/password", json={"password": "new password 1"}, headers=h)
    assert r.status_code == 200
    assert user_client.get("/api/user/me").status_code == 401  # reset ends the user's logins
    login(user_client, "ali", "new password 1")
    assert client.post(f"/api/admin/users/{ali.id}", json={"disabled": True}, headers=h).status_code == 200
    assert user_client.get("/api/user/me").status_code == 401
    assert user_client.post("/api/auth/login", json={"username": "ali", "password": "new password 1"}
                            ).status_code == 401
    r = client.post("/api/admin/users", json={"username": "ali", "password": PASSWORD}, headers=h)
    assert r.status_code == 409
    assert client.post("/api/admin/users", json={"username": "x", "password": PASSWORD}, headers=h).status_code == 400
    assert client.post("/api/admin/users", json={"username": "short", "password": "1234567"},
                       headers=h).status_code == 400
    actions = [row["action"] for row in client.get("/api/admin/audit").json()["rows"]]
    assert "password_reset" in actions and "update" in actions


def test_own_password_change_needs_the_old_one(accounts) -> None:
    client, auth = accounts()
    make_user(auth.store, "boss", "admin")
    make_user(auth.store, "ali")
    h = login(client, "ali")
    assert client.post("/api/auth/password", json={"old_password": "nope nope", "new_password": "brand new pw"},
                       headers=h).status_code == 400
    assert client.post("/api/auth/password", json={"old_password": PASSWORD, "new_password": "brand new pw"},
                       headers=h).status_code == 200
    assert client.get("/api/user/me").status_code == 401
    login(client, "ali", "brand new pw")


def test_pages_redirect_by_role(accounts) -> None:
    client, auth = accounts()
    make_user(auth.store, "boss", "admin")
    make_user(auth.store, "ali")
    assert client.get("/app").headers["location"] == "/login?next=/app"
    assert client.get("/login").status_code == 200
    login(client, "ali")
    assert client.get("/").headers["location"] == "/app"
    assert client.get("/admin/users").headers["location"] == "/app"
    assert client.get("/app").status_code == 200
    assert client.get("/login").headers["location"] == "/app"


def test_safe_next_only_allows_own_relative_paths() -> None:
    assert _safe_next("/admin/users", "admin") == "/admin/users"
    assert _safe_next("//evil.example", "admin") == "/" and _safe_next("https://evil.example", "user") == "/app"
    assert _safe_next("/admin", "user") == "/app" and _safe_next(None, "user") == "/app"


def test_same_host_origin_is_accepted_foreign_is_not(accounts) -> None:
    client, auth = accounts()
    make_user(auth.store, "boss", "admin")
    h = login(client, "boss")
    assert client.post("/api/session/stop", headers={**h, "Origin": "http://testserver"}).status_code == 200
    assert client.post("/api/session/stop", headers={**h, "Origin": "http://evil.example"}).status_code == 403
    assert client.post("/api/auth/login", headers={"Origin": "http://evil.example"},
                       json={"username": "boss", "password": PASSWORD}).status_code == 403


def test_secrets_never_reach_the_logs(accounts, make_settings) -> None:
    stream = io.StringIO()
    configure_logging(make_settings("DEV_MODE=true\n"), stream=stream, force=True)
    client, auth = accounts()
    make_user(auth.store, "boss", "admin")
    client.post("/api/auth/login", json={"username": "boss", "password": "wrong password"})
    h = login(client, "boss")
    client.post("/api/session/stop")
    client.post("/api/session/stop", headers=h)
    text = stream.getvalue()
    assert "auth: login ok" in text and "CSRF token missing" in text
    for secret in (PASSWORD, "wrong password", client.cookies[COOKIE], client.cookies[CSRF_COOKIE],
                   auth.store.password_hash(auth.store.by_username("boss").id)):
        assert secret not in text


def test_build_auth_paths_and_key_come_from_the_settings(make_settings, tmp_path) -> None:
    from alpha_engine.users import build_auth

    settings = make_settings("", environ={"ALPHA_USERS_DB": str(tmp_path / "x" / "u.sqlite"),
                                          "ALPHA_SESSION_SECRET": "s" * 20, "SIGNALS_UI_HOST": "0.0.0.0"})
    auth = build_auth(settings)
    assert auth.store.path == tmp_path / "x" / "u.sqlite" and auth.bind_host == "0.0.0.0" and not auth.https
    assert auth.secret == b"s" * 20 and "s" * 20 not in repr(settings)
    with pytest.raises(ValueError):
        build_auth(make_settings("", environ={"ALPHA_SESSION_SECRET": "short"}))
    generated = build_auth(make_settings("", environ={"ALPHA_USERS_DB": str(tmp_path / "y" / "u.sqlite")}))
    key = generated.secret
    assert len(key) == 64 and (tmp_path / "y" / "session.key").read_bytes() == key  # created once, then reused
    assert build_auth(make_settings("", environ={"ALPHA_USERS_DB": str(tmp_path / "y" / "u.sqlite")})).secret == key
