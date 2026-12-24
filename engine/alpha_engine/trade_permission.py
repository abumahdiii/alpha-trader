"""Work mode of the signals UI: "signal only" (default) or "may trade", and the per-session permission (roadmap E4).

This module only DECIDES and REMEMBERS; nothing here places an order. The executor (``trade_executor.py``, E5) runs only
with the session permission decided here and checks the account again (:func:`scope_error`) before every order.

Rules (``.claude/rules/03_trading_safety.md`` section 1.3, user decision 2026-12-23):

* The mode is bound to ONE console path and ONE account (login + server, kept as a hash next to the masked login).
  Another console or another account switches it back to "signal only"; the user confirms again.
* Any broker and any account type the terminal reports (demo, real, contest) may be allowed; choosing it is the
  user's responsibility. :func:`scope_error` refuses only an account whose type is unknown.
* Switching it on needs a fresh probe of a console that is logged in and connected, and the user's confirmation of the
  account type and masked login they SAW (they must equal the probe).
* One initial permission is enough (user 2026-12-23, "fully automatic"): switching "may trade" on SAVES it for the
  later sessions by default (``enable(save=True)``). A live session asks ("may this session trade?") only when the
  user unticked "save", revoked the saved answer ("forget"), or the console / account changed (then the mode is off and
  must be switched on again). Every automatic action of a permitted session (entry, SL moves, partial closes, exits)
  rides on that one permission; the instant stop revokes everything.
* The mode and the saved answer live in ``live/trade_permission.json`` and survive a restart of the program. They are
  switched off ONLY by the user (instant stop / "forget") or when the console or the logged-in account really changed.
  A console that cannot be read right now (closed, still starting, not yet connected to its server, the file briefly
  locked) never switches anything off: that session starts without trading and the next one may trade again.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import consoles
from .logging_setup import get_logger, is_dev_mode

logger = get_logger(__name__)

SIGNAL_ONLY, MAY_TRADE = "signal_only", "may_trade"
READ_ATTEMPTS, READ_RETRY_S = 5, 0.05
ACCOUNT_FIELDS = ("company", "server", "login_masked", "trade_mode", "margin_mode", "algo_trading")
TYPE_FA = {"demo": "دمو", "real": "واقعی", "contest": "مسابقه"}


class PermissionRefused(ValueError):
    def __init__(self, message_fa: str) -> None:
        super().__init__(message_fa)
        self.message_fa = message_fa


def scope_error(account: dict[str, Any]) -> str | None:
    """Persian reason why this account may not be traded; None = allowed. Section 1.3: no broker limit, only an
    account whose type the terminal does not report is refused."""
    if account.get("trade_mode") not in TYPE_FA:
        return "نوع این حساب معلوم نیست؛ معامله روی آن مجاز نیست."
    return None


def settled(account: dict[str, Any]) -> bool:
    """A probe that can be trusted to tell WHICH account is logged in: read, logged in and connected to its server.
    A terminal that is still starting reports an empty or default account; that is never "another account"."""
    return bool(account.get("ok") and account.get("account_key") and account.get("login_masked")
                and account.get("connected"))


def public_account(account: dict[str, Any]) -> dict[str, Any]:
    return {k: account.get(k) for k in ACCOUNT_FIELDS}


class TradePermission:
    """The stored mode of one system (``live/trade_permission.json``). Thread-safe."""

    def __init__(self, path: Path, *, discover: Callable[[], list[consoles.Console]] = consoles.discover,
                 probe: Callable[[consoles.Console], dict[str, Any]] = consoles.probe) -> None:
        self._path = path
        self._discover = discover
        self._probe = probe
        self._lock = threading.RLock()

    # ------------------------------------------------------------------------------------- storage
    def _read(self) -> dict[str, Any] | None:
        """The stored "may trade" record, or None (= signal only, also for anything incomplete).

        Windows briefly locks a file that is being replaced or scanned: such a read is tried again, so a lock is never
        taken for "signal only" (which a later write would then make permanent)."""
        text = None
        for attempt in range(READ_ATTEMPTS):
            try:
                text = self._path.read_text(encoding="utf-8")
                break
            except FileNotFoundError:
                return None
            except OSError:
                if is_dev_mode():
                    logger.debug("trade permission: %s locked (attempt %d)", self._path.name, attempt + 1)
                time.sleep(READ_RETRY_S)
        try:
            data = json.loads(text) if text is not None else None
        except ValueError:
            data = None
        if data is None and is_dev_mode():
            logger.debug("trade permission: unreadable %s -> signal only", self._path)
        if not isinstance(data, dict) or data.get("mode") != MAY_TRADE:
            return None
        if not all(isinstance(data.get(k), str) and data[k] for k in ("console", "account_key")):
            return None
        return data if isinstance(data.get("account"), dict) else None

    def _write(self, data: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        for attempt in range(READ_ATTEMPTS):  # a reader may hold the target for a moment (Windows)
            try:
                os.replace(tmp, self._path)
                return
            except PermissionError:
                if attempt == READ_ATTEMPTS - 1:
                    raise
                time.sleep(READ_RETRY_S)

    def view(self) -> dict[str, Any]:
        """For the page: no account hash."""
        with self._lock:
            rec = self._read()
        if rec is None:
            return {"mode": SIGNAL_ONLY, "console": None, "account": None, "saved": False, "confirmed_at_utc": None}
        return {"mode": MAY_TRADE, "console": rec["console"], "account": public_account(rec["account"]),
                "saved": rec.get("saved") is True, "confirmed_at_utc": rec.get("confirmed_at_utc")}

    # --------------------------------------------------------------------------------- user actions
    def _account(self, path: str) -> dict[str, Any]:
        console = consoles.find(path, self._discover())
        if console is None:
            raise PermissionRefused("کنسول روی سیستم پیدا نشد.")
        if not console.running:
            raise PermissionRefused("کنسول باز نیست؛ آن را باز و لاگین کنید.")
        account = self._probe(console)
        if not account.get("ok") or not account.get("account_key"):
            raise PermissionRefused(str(account.get("error_fa") or "حساب کنسول خوانده نشد."))
        if not settled(account):
            raise PermissionRefused("کنسول هنوز به سرور بروکر وصل نیست؛ چند لحظه بعد دوباره امتحان کنید.")
        return account

    def enable(self, console: str, *, confirmed_type: str, login_masked: str, save: bool = True) -> dict[str, Any]:
        """Switch "may trade" on for the account now logged in to ``console`` (any broker, section 1.3). ``save``
        (default on): the later sessions of this account trade without asking again."""
        if not console:
            raise PermissionRefused("اول کنسول را انتخاب کنید.")
        account = self._account(console)
        reason = scope_error(account)
        if reason is not None:
            raise PermissionRefused(reason)
        if confirmed_type != account["trade_mode"] or login_masked != account["login_masked"]:
            raise PermissionRefused("حساب کنسول با حسابی که تایید کردید فرق دارد؛ دوباره بررسی و تایید کنید.")
        with self._lock:
            self._write({"mode": MAY_TRADE, "console": console, "account_key": account["account_key"],
                         "account": public_account(account), "saved": bool(save),
                         "confirmed_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        logger.info("trade permission: mode may_trade for %s (%s, saved=%s)", account["login_masked"],
                    account["trade_mode"], bool(save))
        return self.view()

    def disable(self) -> dict[str, Any]:
        """Back to "signal only"; a saved session permission is gone too."""
        with self._lock:
            if self._read() is not None or self._path.exists():
                self._write({"mode": SIGNAL_ONLY})
                logger.info("trade permission: mode signal_only")
        return self.view()

    def set_saved(self, saved: bool) -> dict[str, Any]:
        with self._lock:
            rec = self._read()
            if rec is not None:
                self._write({**rec, "saved": bool(saved)})
        return self.view()

    def account_hint(self, console: str | None) -> tuple[str | None, str | None] | None:
        """``(account key, masked login)`` of the stored "may trade" account when it belongs to ``console`` (account
        discipline, P10: a signal-only session on that console counts for the same account); else None."""
        with self._lock:
            rec = self._read()
        if rec is None or not console or consoles.path_key(console) != consoles.path_key(rec["console"]):
            return None
        return rec["account_key"], rec["account"].get("login_masked")

    def console_changed(self, console: str) -> bool:
        """The console setting is now ``console``: True when that switched the mode off (another console or none)."""
        with self._lock:
            rec = self._read()
            if rec is None or (console and consoles.path_key(console) == consoles.path_key(rec["console"])):
                return False
            self.disable()
            if is_dev_mode():
                logger.debug("trade permission: console changed -> signal only")
            return True

    # ------------------------------------------------------------------------------- session start
    def session_gate(self, answer: str, *, remember: bool = False) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """``(permission, question)`` for a live session that is about to start.

        ``answer``: "no" = signal only; "ask" = use the saved permission, else return a question; "yes" = the user
        allowed this session. The account is probed again for "ask" and "yes". A console that cannot be read now
        (closed, starting, not connected) gives a question with ``available`` False and KEEPS the mode; only a settled
        read of ANOTHER account switches it off. The session never silently runs without (or with) trading."""
        if answer == "no":
            return None, None
        with self._lock:
            rec = self._read()
        if rec is None:
            if answer == "yes":  # switched off meanwhile: never start with a permission that is gone
                return None, {"available": False, "account": None, "reason_fa": "«اجازه معامله» خاموش است."}
            return None, None
        shown = public_account(rec["account"])
        try:
            account = self._account(rec["console"])
        except PermissionRefused as exc:
            if is_dev_mode():
                logger.debug("trade permission: console not readable now, mode kept (%s)", exc.message_fa)
            return None, {"available": False, "account": shown, "reason_fa": exc.message_fa}
        if account["account_key"] != rec["account_key"] or account.get("trade_mode") != rec["account"].get("trade_mode"):
            self._disable_if(rec)
            return None, {"available": False, "account": public_account(account),
                          "reason_fa": "کنسول به حساب دیگری لاگین است. «اجازه معامله» خاموش شد؛ برای این حساب "
                                       "دوباره در تنظیمات تایید کنید."}
        reason = scope_error(account)
        if reason is not None:
            return None, {"available": False, "account": public_account(account), "reason_fa": reason}
        with self._lock:  # the instant stop may have been pressed while the console was read
            now = self._read()
            if now is None or now["account_key"] != rec["account_key"]:
                return None, {"available": False, "account": shown, "reason_fa": "«اجازه معامله» خاموش شد."}
            if answer == "ask" and now.get("saved") is not True:
                return None, {"available": True, "account": public_account(account), "reason_fa": None}
            if answer == "yes" and remember:
                self._write({**now, "saved": True})
        if is_dev_mode():
            logger.debug("trade permission: session may trade (%s, saved=%s)", account["login_masked"],
                         now.get("saved") is True or remember)
        return {"console": rec["console"], "account_key": rec["account_key"], "account": public_account(account)}, None

    def _disable_if(self, rec: dict[str, Any]) -> None:
        with self._lock:
            now = self._read()
            if now is not None and now["account_key"] == rec["account_key"]:
                self.disable()


__all__ = ["MAY_TRADE", "SIGNAL_ONLY", "PermissionRefused", "TradePermission", "public_account", "scope_error",
           "settled"]
