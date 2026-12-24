"""Login, signed session cookie, lockout, CSRF and the role policy of every route (P7).

**Default deny.** :func:`required_role` classifies every path: a short public list (the login page and API), a
short user list (``/app``, ``/api/user/*``, logout / own password) and EVERYTHING ELSE = admin. The check runs in
one HTTP middleware (:func:`install_access`) in front of all routes, so a route added later (P2, P12, ...) is
admin-only unless it is put on a list here. ``tests/test_users_access.py`` walks all registered routes.

**Local single-user mode** (today's behaviour): when the page is bound to a loopback address, no ``admin`` account
exists yet and the request carries no proxy header (``X-Forwarded-For`` / ``Forwarded`` / ``X-Real-IP``: a
reverse proxy on the same machine would otherwise turn every internet visitor into the local admin), every request
is the local admin, without login or CSRF token (the Origin check of the page still applies, and a request whose
``Origin`` is not a loopback name is never local: a DNS-rebinding page cannot use it). The first ``admin``
account (``python -m alpha_engine.tools.users create-admin``) ends this mode for good.

**Cookie.** ``at_session = v1.<user id>.<session id>.<HMAC-SHA256(key, "v1.<user id>.<session id>")>``, HttpOnly,
SameSite=Strict, Path=/, Secure when the page is served over HTTPS (or behind a proxy that says so), 12 hours.
The database keeps only SHA-256(session id), so a copy of the database cannot be turned into a login; logout,
a password reset and disabling the user delete the session rows. The key: ``ALPHA_SESSION_SECRET`` or a random
32-byte key created once in ``<users db folder>/session.key``.

**CSRF.** At login a random token goes to the session row and to a readable cookie ``at_csrf``; every request
that is not GET/HEAD/OPTIONS must send it back in ``X-CSRF-Token`` (double submit, compared in constant time).
Together with SameSite=Strict and the Origin check this stops cross-site requests.

**Lockout.** 5 wrong passwords in a row lock the account for 15 minutes; while locked every attempt gets the same
"locked" answer, right password or not (so the lock cannot be used to test passwords). Per client address, more than 20 failed logins in 15 minutes are refused
(HTTP 429) before any password check. An unknown user name costs the same scrypt time as a known one.

Never logged: passwords, hashes, cookie values, CSRF tokens, the key. DEV_MODE logs user ids and outcomes only.
"""

from __future__ import annotations

import datetime as dt
import hmac
import ipaddress
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from ..logging_setup import get_logger, is_dev_mode
from .db import User, UserError, UserStore, iso, now_utc, parse_iso, sha256
from .passwords import hash_password, needs_rehash, verify_password
from .texts import T

logger = get_logger(__name__)

COOKIE = "at_session"
CSRF_COOKIE = "at_csrf"
CSRF_HEADER = "x-csrf-token"
SESSION_HOURS = 12
LOCK_AFTER = 5
LOCK_MINUTES = 15
IP_WINDOW_S = 15 * 60
IP_MAX_FAILS = 20
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
PROXY_HEADERS = ("x-forwarded-for", "forwarded", "x-real-ip")
LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})

PUBLIC_PATHS = frozenset({"/login", "/api/auth/login", "/api/auth/me"})
USER_PATHS = frozenset({"/app", "/api/auth/logout", "/api/auth/password"})
USER_PREFIXES = ("/api/user/",)


def required_role(path: str) -> str:
    """``public`` / ``user`` (any logged-in account) / ``admin`` (default: everything not listed)."""
    if path in PUBLIC_PATHS:
        return "public"
    if path in USER_PATHS or path.startswith(USER_PREFIXES):
        return "user"
    return "admin"


def is_loopback(host: str) -> bool:
    host = (host or "").strip()
    if host in LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class Principal:
    role: str  # "admin" / "user"
    user: User | None  # None = the local admin (no account)
    local: bool = False
    csrf: str | None = None
    session_hash: str | None = None

    @property
    def actor(self) -> str:
        return f"user:{self.user.id}" if self.user is not None else "local"


def load_secret(explicit: str | None, key_file: Path) -> bytes:
    """``ALPHA_SESSION_SECRET`` (any text, >= 16 chars) or the random key of ``key_file`` (created once)."""
    if explicit:
        if len(explicit) < 16:
            raise ValueError("ALPHA_SESSION_SECRET must be at least 16 characters")
        return explicit.encode("utf-8")
    if key_file.is_file():
        data = key_file.read_text(encoding="ascii").strip()
        if len(data) >= 32:
            return data.encode("ascii")
    key_file.parent.mkdir(parents=True, exist_ok=True)
    data = secrets.token_hex(32)
    key_file.write_text(data, encoding="ascii")
    return data.encode("ascii")


class AuthService:
    def __init__(self, store: UserStore, *, bind_host: str = "127.0.0.1", secret: bytes | None = None,
                 secret_text: str | None = None, https: bool = False,
                 clock: Callable[[], dt.datetime] = now_utc) -> None:
        self.store = store
        self.bind_host = bind_host
        self.https = https
        self._secret = secret
        self._secret_text = secret_text
        self._clock = clock
        self._ip_fails: dict[str, deque[float]] = {}
        self._ip_lock = threading.Lock()

    # ------------------------------------------------------------------------------------- key / cookie
    @property
    def secret(self) -> bytes:
        if self._secret is None:
            self._secret = load_secret(self._secret_text, self.store.path.parent / "session.key")
        return self._secret

    def _mac(self, payload: str) -> str:
        return hmac.new(self.secret, payload.encode("ascii"), "sha256").hexdigest()

    def sign(self, user_id: int, sid: str) -> str:
        payload = f"v1.{int(user_id)}.{sid}"
        return f"{payload}.{self._mac(payload)}"

    def unsign(self, token: str | None) -> tuple[int, str] | None:
        if not token or len(token) > 300:
            return None
        parts = token.split(".")
        if len(parts) != 4 or parts[0] != "v1" or not parts[1].isdigit():
            return None
        payload = ".".join(parts[:3])
        if not hmac.compare_digest(self._mac(payload), parts[3]):
            return None
        return int(parts[1]), parts[2]

    # --------------------------------------------------------------------------------------- principal
    def local_mode(self, request: Request | None = None) -> bool:
        if not is_loopback(self.bind_host) or self.store.has_admin():
            return False
        if request is not None:
            if any(h in request.headers for h in PROXY_HEADERS):
                return False
            origin = request.headers.get("origin")
            if origin is not None and not is_loopback(urlsplit(origin).hostname or ""):
                return False  # e.g. a DNS-rebinding page: its POST carries its own (non-loopback) origin
        return True

    def principal(self, request: Request) -> Principal | None:
        parsed = self.unsign(request.cookies.get(COOKIE))
        if parsed is not None:
            uid, sid = parsed
            id_hash = sha256(sid)
            row = self.store.session(id_hash)
            now = self._clock()
            if row is not None and int(row["user_id"]) == uid and (parse_iso(row["expires_utc"]) or now) > now:
                user = self.store.get(uid)
                if user is not None and not user.disabled:
                    return Principal(role=user.role, user=user, csrf=row["csrf"], session_hash=id_hash)
            if is_dev_mode():
                logger.debug("auth: stale or unknown session cookie ignored")
        if self.local_mode(request):
            return Principal(role="admin", user=None, local=True)
        return None

    def secure_request(self, request: Request) -> bool:
        return self.https or request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"

    # ------------------------------------------------------------------------------------------- login
    def _ip_blocked(self, ip: str) -> bool:
        now = time.monotonic()
        with self._ip_lock:
            q = self._ip_fails.setdefault(ip, deque())
            while q and now - q[0] > IP_WINDOW_S:
                q.popleft()
            return len(q) >= IP_MAX_FAILS

    def _ip_fail(self, ip: str) -> None:
        with self._ip_lock:
            self._ip_fails.setdefault(ip, deque()).append(time.monotonic())

    def login(self, username: str, password: str, client_ip: str) -> tuple[User, str, str]:
        """``(user, cookie token, csrf token)``; raises :class:`UserError` (401 / 423 / 429)."""
        if self._ip_blocked(client_ip):
            raise UserError(T["login_throttled"], 429)
        user = self.store.by_username(username)
        stored = self.store.password_hash(user.id) if user is not None else None
        ok = verify_password(password, stored)  # same cost for an unknown name
        now = self._clock()
        locked = parse_iso(user.locked_until_utc) if user is not None else None
        if locked is not None and locked > now:  # the same answer for a right and a wrong password
            self._ip_fail(client_ip)
            raise UserError(T["login_locked"], 423)
        if user is None or not ok:
            self._ip_fail(client_ip)
            if user is not None:
                fails = user.failed_count + 1
                fields: dict[str, Any] = {"failed_count": fails}
                if fails >= LOCK_AFTER:
                    fields.update(failed_count=0, locked_until_utc=iso(now + dt.timedelta(minutes=LOCK_MINUTES)))
                    self.store.audit("system", "lock", user.id, f"after {LOCK_AFTER} failed logins")
                self.store.update(user.id, **fields)
            if is_dev_mode():
                logger.debug("auth: login failed (%s)", "known user" if user is not None else "unknown name")
            raise UserError(T["login_failed"], 401)
        if user.disabled:
            raise UserError(T["login_failed"], 401)
        if needs_rehash(stored or ""):
            self.store.set_password(user.id, hash_password(password))
        self.store.update(user.id, failed_count=0, locked_until_utc=None)
        sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        self.store.add_session(sha256(sid), user.id, csrf, now + dt.timedelta(hours=SESSION_HOURS), now)
        if is_dev_mode():
            logger.debug("auth: login ok user_id=%d role=%s", user.id, user.role)
        return user, self.sign(user.id, sid), csrf

    def logout(self, principal: Principal | None) -> None:
        if principal is not None and principal.session_hash:
            self.store.drop_session(principal.session_hash)

    def set_cookies(self, response: Response, request: Request, token: str, csrf: str) -> None:
        secure = self.secure_request(request)
        age = SESSION_HOURS * 3600
        response.set_cookie(COOKIE, token, max_age=age, httponly=True, samesite="strict", secure=secure, path="/")
        response.set_cookie(CSRF_COOKIE, csrf, max_age=age, httponly=False, samesite="strict", secure=secure,
                            path="/")

    def clear_cookies(self, response: Response, request: Request) -> None:
        secure = self.secure_request(request)
        for name in (COOKIE, CSRF_COOKIE):
            response.delete_cookie(name, path="/", samesite="strict", secure=secure, httponly=name == COOKIE)


def _deny(path: str, status: int, message: str, redirect: str) -> Response:
    if path.startswith("/api/"):
        return JSONResponse({"detail": {"messages_fa": [message]}}, status_code=status)
    return RedirectResponse(redirect, status_code=303)


def install_access(app: FastAPI, auth: AuthService) -> None:
    """The one gate in front of every route (see the module docstring). Sets ``request.state.principal``."""

    @app.middleware("http")
    async def access(request: Request, call_next: Any) -> Response:
        path = request.url.path
        need = required_role(path)
        try:
            principal = auth.principal(request)
        except Exception:  # an unreadable database must never open the page
            logger.warning("auth: account database unreadable; request refused")
            if is_dev_mode():
                logger.debug("auth failure", exc_info=True)
            return JSONResponse({"detail": {"messages_fa": [T["db_error"]]}}, status_code=503)
        request.state.principal = principal
        if need != "public":
            if principal is None:
                return _deny(path, 401, T["need_login"], "/login?next=" + quote(path, safe="/"))
            if need == "admin" and principal.role != "admin":
                return _deny(path, 403, T["need_admin"], "/app")
        if (request.method not in SAFE_METHODS and principal is not None and not principal.local
                and need != "public"):
            sent = request.headers.get(CSRF_HEADER) or ""
            if not principal.csrf or not hmac.compare_digest(sent.encode(), principal.csrf.encode()):
                if is_dev_mode():
                    logger.debug("auth: CSRF token missing or wrong on %s %s", request.method, path)
                return JSONResponse({"detail": {"messages_fa": [T["csrf"]]}}, status_code=403)
        return await call_next(request)


__all__ = ["COOKIE", "CSRF_COOKIE", "CSRF_HEADER", "AuthService", "Principal", "install_access", "is_loopback",
           "load_secret", "required_role"]
