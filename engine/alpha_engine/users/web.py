"""Routes of the accounts (P7): login pages, the admin's user management and the user panel's API.

Every route here sits behind :func:`.auth.install_access` (the role of each path is decided there, default admin).
The handlers read the caller from ``request.state.principal``.

==================================  =======  ===============================================================
Route                               Role     What
==================================  =======  ===============================================================
GET  /login                         public   login page
POST /api/auth/login                public   ``{username, password}`` -> cookies; 401 / 423 locked / 429
GET  /api/auth/me                   public   who am I (``authenticated``, ``role``, ``local_mode``)
POST /api/auth/logout               user     end this login
POST /api/auth/password             user     ``{old_password, new_password}`` (ends the other logins)
GET  /app                           user     user panel page
GET  /api/user/me                   user     plan (in force now), cap, today's shown / hidden, own settings
POST /api/user/settings             user     ``{balance, risk_mode: pct|usd, risk_value, leverage}``
GET  /api/user/signals?date=        user     the day's signals shown to me + my volume; ``hidden`` count
POST /api/user/size                 user     ``{entry, sl, contract?}`` or ``{date, session_id, order_id}``
POST /api/user/track                user     my record of a shown signal (taken / skipped / closed / pending)
GET  /api/user/journal?from=&to=    user     my days: virtual result at my volume + my own records
POST /api/user/telegram/code        user     one-time ``/link`` code (10 minutes)
POST /api/user/telegram/unlink      user     remove my chat
GET  /admin, /admin/users           admin    the signals page / the user management page
GET  /api/admin/users               admin    accounts (no hashes), plan caps, durations
POST /api/admin/users               admin    create ``{username, password, role, plan, duration, note}``
POST /api/admin/users/{id}          admin    ``{disabled, role, plan, duration, note, unlock}``
POST /api/admin/users/{id}/password admin    reset the password (ends that user's logins)
POST /api/admin/users/{id}/telegram/unlink   admin
GET/POST /api/admin/plans           admin    daily signal caps ``{caps: {free, pro, ultra}}`` (null = unlimited)
GET  /api/admin/audit               admin    the last admin actions
==================================  =======  ===============================================================
"""

from __future__ import annotations

import datetime as dt
import secrets
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from ..logging_setup import get_logger, is_dev_mode
from . import plans, views
from .auth import AuthService, Principal
from .db import PLANS, RISK_MODES, TRACK_NUMBERS, User, UserError, UserStore, iso, now_utc, parse_iso, sha256
from .passwords import PasswordError, hash_password, verify_password
from .texts import T

logger = get_logger(__name__)

STATIC = Path(__file__).resolve().parent / "static"
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_MINUTES = 10
MAX_JOURNAL_DAYS = 93


class LoginRequest(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)


class PasswordChange(BaseModel):
    old_password: str = Field(max_length=256)
    new_password: str = Field(max_length=256)


class UserCreate(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)
    role: Literal["admin", "user"] = "user"
    plan: Literal["free", "pro", "ultra"] = "free"
    duration: Literal["1m", "3m", "1y", "permanent"] = "permanent"
    note: str = Field(default="", max_length=200)


class UserUpdate(BaseModel):
    disabled: bool | None = None
    role: Literal["admin", "user"] | None = None
    plan: Literal["free", "pro", "ultra"] | None = None
    duration: Literal["1m", "3m", "1y", "permanent"] | None = None
    note: str | None = Field(default=None, max_length=200)
    unlock: bool = False


class PasswordReset(BaseModel):
    password: str = Field(max_length=256)


class PlanCaps(BaseModel):
    caps: dict[str, int | None]


class UserSettings(BaseModel):
    balance: float | None = Field(default=None, gt=0.0, le=1e9)
    risk_mode: Literal["pct", "usd"] | None = None
    risk_value: float | None = Field(default=None, gt=0.0, le=1e9)
    leverage: float | None = Field(default=None, ge=1.0, le=5000.0)


class SizeRequest(BaseModel):
    entry: float | None = Field(default=None, gt=0.0)
    sl: float | None = Field(default=None, gt=0.0)
    contract: float | None = Field(default=None, gt=0.0, le=1e7)
    date: str | None = None
    session_id: str | None = Field(default=None, max_length=80)
    order_id: str | None = Field(default=None, max_length=120)


class UserTrack(BaseModel):
    date: str = Field(max_length=10)
    session_id: str = Field(max_length=80)
    order_id: str = Field(max_length=120)
    status: Literal["taken", "skipped", "closed", "pending"]
    actual_entry: float | None = None
    actual_sl: float | None = None
    actual_tp: float | None = None
    actual_exit: float | None = None
    actual_pnl_usd: float | None = None
    actual_volume: float | None = Field(default=None, gt=0.0, le=1000.0)
    note: str | None = Field(default=None, max_length=500)


def _bad(messages: list[str] | str, code: int = 400) -> HTTPException:
    return HTTPException(status_code=code, detail={"messages_fa": [messages] if isinstance(messages, str)
                                                   else messages})


def _who(request: Request) -> Principal:
    principal = getattr(request.state, "principal", None)
    if principal is None:  # never: the access middleware runs first
        raise _bad(T["need_login"], 401)
    return principal


def _account(request: Request) -> User:
    principal = _who(request)
    if principal.user is None:
        raise _bad(T["no_account"], 403)
    user = principal.user
    return user


def _safe_next(text: str | None, role: str) -> str:
    default = "/" if role == "admin" else "/app"
    if not text or not text.startswith("/") or text.startswith("//") or "\\" in text:
        return default
    if role != "admin" and not (text == "/app" or text.startswith("/app?")):
        return default
    return text


def _parse_day(text: str | None, default: dt.date) -> dt.date:
    if not text:
        return default
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        raise _bad(f"تاریخ نامعتبر است: {text} (YYYY-MM-DD)") from None


def install_routes(app: FastAPI, *, auth: AuthService, day_rows: Callable[[dt.date], list[dict[str, Any]]],
                   contract: Callable[[dt.date, str], float], live_days: Callable[[dt.date, dt.date], list[dt.date]],
                   admin_page: Path, telegram_on: Callable[[], bool],
                   today: Callable[[], dt.date]) -> None:
    store: UserStore = auth.store

    def page(name: str) -> FileResponse:
        return FileResponse(STATIC / name, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})

    # ----------------------------------------------------------------------------------------- pages
    @app.get("/login", include_in_schema=False)
    def login_page(request: Request) -> Any:
        principal = getattr(request.state, "principal", None)
        if principal is not None and not principal.local:
            return RedirectResponse("/" if principal.role == "admin" else "/app", status_code=303)
        return page("login.html")

    @app.get("/app", include_in_schema=False)
    def user_page() -> FileResponse:
        return page("user.html")

    @app.get("/admin", include_in_schema=False)
    def admin_index() -> FileResponse:
        return FileResponse(admin_page, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})

    @app.get("/admin/users", include_in_schema=False)
    def admin_users_page() -> FileResponse:
        return page("admin_users.html")

    # ------------------------------------------------------------------------------------------ auth
    @app.post("/api/auth/login")
    def login(req: LoginRequest, request: Request, next: str | None = None) -> JSONResponse:  # noqa: A002
        ip = request.client.host if request.client else "?"
        try:
            user, token, csrf = auth.login(req.username, req.password, ip)
        except UserError as exc:
            raise _bad(exc.messages_fa, exc.status_code) from None
        response = JSONResponse({"ok": True, "role": user.role, "username": user.username,
                                 "redirect": _safe_next(next, user.role)})
        auth.set_cookies(response, request, token, csrf)
        return response

    @app.post("/api/auth/logout")
    def logout(request: Request) -> JSONResponse:
        auth.logout(_who(request))
        response = JSONResponse({"ok": True})
        auth.clear_cookies(response, request)
        return response

    @app.get("/api/auth/me")
    def me(request: Request) -> dict[str, Any]:
        principal = getattr(request.state, "principal", None)
        if principal is None:
            return {"authenticated": False, "local_mode": False}
        return {"authenticated": True, "role": principal.role, "local_mode": principal.local,
                "username": principal.user.username if principal.user else None}

    @app.post("/api/auth/password")
    def change_password(req: PasswordChange, request: Request) -> JSONResponse:
        user = _account(request)
        if not verify_password(req.old_password, store.password_hash(user.id)):
            raise _bad(T["old_password"], 400)
        try:
            store.set_password(user.id, hash_password(req.new_password))
        except PasswordError as exc:
            raise _bad(exc.message_fa) from None
        store.audit(f"user:{user.id}", "password_change", user.id)
        response = JSONResponse({"ok": True, "relogin": True})
        auth.clear_cookies(response, request)
        return response

    # ----------------------------------------------------------------------------------------- admin
    def _admin_view() -> dict[str, Any]:
        caps = store.plan_caps()
        now = now_utc()
        return {"users": [{**u.public(), "plan_now": plans.effective_plan(u, now)} for u in store.users()],
                "caps": caps, "plans": list(PLANS), "plan_names_fa": plans.PLAN_NAMES_FA,
                "durations": list(plans.DURATIONS), "has_admin": store.has_admin()}

    def _active_admins(exclude: int | None = None) -> int:
        return sum(1 for u in store.users("admin") if not u.disabled and u.id != exclude)

    @app.get("/api/admin/users")
    def admin_users() -> dict[str, Any]:
        return _admin_view()

    @app.post("/api/admin/users")
    def admin_create(req: UserCreate, request: Request) -> dict[str, Any]:
        actor = _who(request).actor
        if req.role == "user" and not store.has_admin():
            raise _bad(T["first_admin"])
        try:
            pw = hash_password(req.password)
            user = store.create(req.username, pw, req.role, plan=req.plan,
                                plan_expires_utc=plans.plan_expiry(req.duration, now_utc()), note=req.note)
        except PasswordError as exc:
            raise _bad(exc.message_fa) from None
        except UserError as exc:
            raise _bad(exc.messages_fa, exc.status_code) from None
        store.audit(actor, "create", user.id, f"role={user.role} plan={user.plan} duration={req.duration}")
        return {**_admin_view(), "created": user.public()}

    @app.post("/api/admin/users/{user_id}")
    def admin_update(user_id: int, req: UserUpdate, request: Request) -> dict[str, Any]:
        principal = _who(request)
        user = store.get(user_id)
        if user is None:
            raise _bad("کاربر پیدا نشد.", 404)
        self_edit = principal.user is not None and principal.user.id == user.id
        losing_admin = user.role == "admin" and (req.disabled is True or req.role == "user")
        if losing_admin and self_edit:
            raise _bad(T["self_disable"])
        if losing_admin and not user.disabled and _active_admins(exclude=user.id) == 0:
            raise _bad(T["last_admin"])
        fields: dict[str, Any] = {}
        if req.disabled is not None:
            fields["disabled"] = req.disabled
        if req.role is not None:
            fields["role"] = req.role
        if req.note is not None:
            fields["note"] = req.note
        if req.plan is not None:
            fields["plan"] = req.plan
        if req.duration is not None:
            fields["plan_expires_utc"] = plans.plan_expiry(req.duration, now_utc())
        if req.unlock:
            fields.update(failed_count=0, locked_until_utc=None)
        try:
            updated = store.update(user.id, **fields)
        except UserError as exc:
            raise _bad(exc.messages_fa, exc.status_code) from None
        if req.disabled or (req.role is not None and req.role != user.role):
            store.drop_sessions(user.id)  # a disabled account / a changed role logs in again
        store.audit(principal.actor, "update", user.id,
                    ", ".join(f"{k}={v}" for k, v in fields.items() if k != "note"))
        return {**_admin_view(), "updated": updated.public()}

    @app.post("/api/admin/users/{user_id}/password")
    def admin_reset_password(user_id: int, req: PasswordReset, request: Request) -> dict[str, Any]:
        if store.get(user_id) is None:
            raise _bad("کاربر پیدا نشد.", 404)
        try:
            store.set_password(user_id, hash_password(req.password))
        except PasswordError as exc:
            raise _bad(exc.message_fa) from None
        store.audit(_who(request).actor, "password_reset", user_id)
        return {"ok": True}

    @app.post("/api/admin/users/{user_id}/telegram/unlink")
    def admin_unlink(user_id: int, request: Request) -> dict[str, Any]:
        try:
            store.update(user_id, telegram_chat_id=None)
        except UserError as exc:
            raise _bad(exc.messages_fa, exc.status_code) from None
        store.audit(_who(request).actor, "telegram_unlink", user_id)
        return _admin_view()

    @app.get("/api/admin/plans")
    def admin_plans() -> dict[str, Any]:
        return {"caps": store.plan_caps(), "plan_names_fa": plans.PLAN_NAMES_FA}

    @app.post("/api/admin/plans")
    def admin_set_plans(req: PlanCaps, request: Request) -> dict[str, Any]:
        try:
            caps = store.set_plan_caps(req.caps)
        except UserError as exc:
            raise _bad(exc.messages_fa, exc.status_code) from None
        store.audit(_who(request).actor, "plan_caps", None, str(caps))
        return {"caps": caps, "plan_names_fa": plans.PLAN_NAMES_FA}

    @app.get("/api/admin/audit")
    def admin_audit() -> dict[str, Any]:
        return {"rows": store.audit_rows()}

    # ------------------------------------------------------------------------------------------ user
    def _fresh(user: User) -> User:
        return store.get(user.id) or user

    def _day_signals(user: User, day: dt.date) -> tuple[list[plans.Signal], list[plans.Signal], int]:
        """``(all signals of the day, the ones shown to the user, hidden count)``; decides what is missing.
        An admin account sees every signal (preview)."""
        rows = day_rows(day)
        signals = plans.group_signals(day.isoformat(), rows)
        if user.role == "admin":
            return signals, signals, 0
        plans.decide(store, day.isoformat(), signals, [user])
        decided = store.decisions(user.id, day.isoformat())
        shown = [s for s in signals if decided.get(s.key)]
        hidden = sum(1 for s in signals if decided.get(s.key) is False)
        return signals, shown, hidden

    def _signal_items(user: User, day: dt.date, shown: list[plans.Signal],
                      tracking: dict[tuple[str, str, str], dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for sig in shown:
            sizes = views.signal_volumes(user, sig.rows, contract(day, sig.rows[0].get("session_id") or ""))
            for row, size in zip(sig.rows, sizes):
                track = tracking.get((day.isoformat(), str(row.get("session_id")), str(row.get("order_id")))) or {}
                out.append({**views.public_row(row), "signal_key": sig.key, "my_size": size,
                            "my_virtual_pnl": views.user_virtual_pnl(row, size.get("volume")),
                            "my_track": {k: track.get(k) for k in ("status", *TRACK_NUMBERS, "note", "updated_utc")}
                            if track else None})
        out.sort(key=lambda r: (str(r.get("placed_utc") or ""), str(r.get("order_id") or "")), reverse=True)
        return out

    @app.get("/api/user/me")
    def user_me(request: Request) -> dict[str, Any]:
        user = _fresh(_account(request))
        now = now_utc()
        plan = plans.effective_plan(user, now) if user.role == "user" else "ultra"
        cap = store.plan_caps().get(plan)
        _, shown, hidden = _day_signals(user, today())
        return {"username": user.username, "role": user.role, "plan": user.plan, "plan_now": plan,
                "plan_name_fa": plans.PLAN_NAMES_FA.get(plan, plan), "plan_expires_utc": user.plan_expires_utc,
                "cap": cap, "shown_today": len(shown), "hidden_today": hidden, "joined_utc": user.created_utc,
                "settings": {"balance": user.balance, "risk_mode": user.risk_mode, "risk_value": user.risk_value,
                             "leverage": user.leverage},
                "telegram": {"linked": bool(user.telegram_chat_id), "available": telegram_on()}}

    @app.post("/api/user/settings")
    def user_settings(req: UserSettings, request: Request) -> dict[str, Any]:
        user = _fresh(_account(request))
        fields = {k: v for k, v in req.model_dump().items() if v is not None}
        mode = fields.get("risk_mode", user.risk_mode)
        value = fields.get("risk_value", user.risk_value)
        balance = fields.get("balance", user.balance)
        if mode not in RISK_MODES:
            raise _bad(T["bad_number"])
        if mode == "pct" and not 0 < value <= 10:
            raise _bad(T["risk_pct_range"])
        if mode == "usd" and balance is not None and not 0 < value < balance:
            raise _bad(T["risk_usd_range"])
        store.update(user.id, **fields)
        return user_me(request)

    @app.get("/api/user/signals")
    def user_signals(request: Request, date: str | None = None) -> dict[str, Any]:
        user = _fresh(_account(request))
        day = _parse_day(date, today())
        _, shown, hidden = _day_signals(user, day)
        tracking = store.tracking(user.id, day.isoformat(), day.isoformat())
        return {"date": day.isoformat(), "signals": _signal_items(user, day, shown, tracking),
                "shown": len(shown), "hidden": hidden}

    def _find_shown(user: User, day: dt.date, session_id: str, order_id: str) -> tuple[plans.Signal, dict[str, Any]]:
        _, shown, _ = _day_signals(user, day)
        sig = plans.signal_of(shown, session_id, order_id)
        if sig is None:
            raise _bad(T["not_shown"], 404)
        row = next(r for r in sig.rows if r.get("session_id") == session_id and r.get("order_id") == order_id)
        return sig, row

    @app.post("/api/user/size")
    def user_size(req: SizeRequest, request: Request) -> dict[str, Any]:
        user = _fresh(_account(request))
        if req.order_id:
            day = _parse_day(req.date, today())
            sig, row = _find_shown(user, day, req.session_id or "", req.order_id)
            sizes = views.signal_volumes(user, sig.rows, contract(day, req.session_id or ""))
            return {**sizes[sig.rows.index(row)], "signal_key": sig.key}
        if req.entry is None or req.sl is None:
            raise _bad("ورود و حد ضرر را وارد کنید.")
        return views.size_leg(user, req.entry, req.sl, req.contract or 100.0)

    @app.post("/api/user/track")
    def user_track(req: UserTrack, request: Request) -> dict[str, Any]:
        user = _fresh(_account(request))
        day = _parse_day(req.date, today())
        sig, row = _find_shown(user, day, req.session_id, req.order_id)
        values = req.model_dump()
        values["date"] = day.isoformat()
        if req.status == "closed" and req.actual_pnl_usd is None and req.actual_exit is not None:
            entry = req.actual_entry if req.actual_entry is not None else views.entry_of(row)
            volume = req.actual_volume
            if volume is None:
                volume = views.signal_volumes(user, sig.rows, contract(day, req.session_id))[sig.rows.index(row)
                                                                                           ].get("volume")
            if entry is not None and volume:
                sign = 1.0 if str(row.get("side") or "").lower() == "buy" else -1.0
                values["actual_pnl_usd"] = round((req.actual_exit - entry) * sign * contract(day, req.session_id)
                                                 * volume, 2)
        note = str(values.get("note") or "").replace("\r", " ").replace("\n", " ").strip()
        values["note"] = ("'" + note) if note[:1] in ("=", "+", "-", "@") else note
        replaced = store.upsert_tracking(user.id, values)
        if is_dev_mode():
            logger.debug("users: tracking of user %d %s/%s -> %s", user.id, req.session_id, req.order_id, req.status)
        return {"ok": True, "replaced": replaced, "row": {k: values.get(k) for k in
                                                          ("date", "session_id", "order_id", "status", *TRACK_NUMBERS,
                                                           "note")}}

    @app.get("/api/user/journal")
    def user_journal(request: Request, from_: str | None = Query(default=None, alias="from"),
                     to: str | None = None) -> dict[str, Any]:
        user = _fresh(_account(request))
        end = _parse_day(to, today())
        start = _parse_day(from_, end - dt.timedelta(days=30))
        if start > end or (end - start).days > MAX_JOURNAL_DAYS:
            raise _bad(f"بازه باید حداکثر {MAX_JOURNAL_DAYS} روز و شروع پیش از پایان باشد.")
        joined = parse_iso(user.created_utc)
        tracking = store.tracking(user.id, start.isoformat(), end.isoformat())
        days: list[dict[str, Any]] = []
        total = {"signals": 0, "virtual_closed": 0, "virtual_wins": 0, "virtual_pnl": 0.0, "taken": 0,
                 "actual_closed": 0, "actual_pnl": 0.0}
        for day in live_days(start, end):
            if user.role == "user" and joined is not None and day < joined.date():
                continue
            _, shown, hidden = _day_signals(user, day)
            items = _signal_items(user, day, shown, tracking)
            v_pnl = [i["my_virtual_pnl"] for i in items if i.get("my_virtual_pnl") is not None]
            taken = [i for i in items if i.get("my_track") and i["my_track"]["status"] in ("taken", "closed")]
            a_pnl = [float(i["my_track"]["actual_pnl_usd"]) for i in taken
                     if i["my_track"].get("actual_pnl_usd") is not None]
            day_sum = {"signals": len(shown), "virtual_closed": len(v_pnl),
                       "virtual_wins": sum(1 for p in v_pnl if p > 0), "virtual_pnl": round(sum(v_pnl), 2),
                       "taken": len(taken), "actual_closed": len(a_pnl), "actual_pnl": round(sum(a_pnl), 2)}
            for k, v in day_sum.items():
                total[k] = round(total[k] + v, 2) if isinstance(v, float) else total[k] + v
            days.append({"date": day.isoformat(), "hidden": hidden, **day_sum, "items": items})
        days.sort(key=lambda d: d["date"], reverse=True)
        return {"from": start.isoformat(), "to": end.isoformat(), "days": days, "total": total}

    @app.post("/api/user/telegram/code")
    def user_telegram_code(request: Request) -> dict[str, Any]:
        user = _account(request)
        if not telegram_on():
            raise _bad(T["telegram_off"])
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
        expires = now_utc() + dt.timedelta(minutes=CODE_MINUTES)
        store.add_link_code(user.id, sha256(code), expires)
        return {"code": code, "expires_utc": iso(expires), "command": f"/link {code}"}

    @app.post("/api/user/telegram/unlink")
    def user_telegram_unlink(request: Request) -> dict[str, Any]:
        user = _account(request)
        store.update(user.id, telegram_chat_id=None)
        return {"ok": True}


def link_telegram(store: UserStore, chat_id: str, code: str) -> str:
    """``/link <code>`` from a chat (the bot's ``BotActions.link``): the reply text."""
    cleaned = "".join(ch for ch in (code or "").upper() if ch.isalnum())
    if len(cleaned) != 8:
        return T["tg_bad_code"]
    user = store.use_link_code(sha256(cleaned), chat_id)
    if user is None:
        return T["tg_bad_code"]
    store.audit(f"user:{user.id}", "telegram_link", user.id)
    return T["tg_linked"]


__all__ = ["install_routes", "link_telegram"]
