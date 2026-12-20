"""Work mode of the signals UI: "signal only" (default) or "may trade", and the per-session permission (roadmap E4).

This module only DECIDES and REMEMBERS; nothing here places an order. The executor (``trade_executor.py``, E5) runs only
with the session permission decided here and checks the account again (:func:`scope_error`) before every order.

Rules:

* The mode is bound to ONE console path and ONE account (login + server, kept as a hash next to the masked login).
  Another console or another account switches it back to "signal only"; the user confirms again.
* Switching it on needs a fresh probe of the console, the user's confirmation of the account type they SAW (it must
  equal the probe), and for a real account its last 4 digits.
* Scope (``.claude/rules/03_trading_safety.md`` section 1.2, user decision 2026-12-19): only accounts of the broker
  xChief -- demo, real or contest. :func:`scope_error` is the one place to change after the user revises that rule.
* Every live session asks once ("may this session trade?") unless the answer was saved for this account. No answer, a
  failed probe or an unreadable file always means "signal only".
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import consoles
from .logging_setup import get_logger, is_dev_mode

logger = get_logger(__name__)

SIGNAL_ONLY, MAY_TRADE = "signal_only", "may_trade"
ACCOUNT_FIELDS = ("company", "server", "login_masked", "trade_mode", "margin_mode", "algo_trading")
TYPE_FA = {"demo": "دمو", "real": "واقعی", "contest": "مسابقه"}


class PermissionRefused(ValueError):
    def __init__(self, message_fa: str) -> None:
        super().__init__(message_fa)
        self.message_fa = message_fa


def scope_error(account: dict[str, Any]) -> str | None:
    """Persian reason why this account may not be traded under the current safety rule; None = allowed."""
    if account.get("trade_mode") not in TYPE_FA:
        return "نوع این حساب معلوم نیست؛ معامله روی آن مجاز نیست."
    server = str(account.get("server") or "").lower().replace(" ", "")
    if "sarmaye" in f"{account.get('company', '')} {server}".lower() or not server.startswith("xchief"):
        return "قانون ایمنی پروژه فقط حساب‌های بروکر xChief را برای معامله مجاز می‌کند."
    return None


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
        """The stored "may trade" record, or None (= signal only, also for anything incomplete)."""
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            if is_dev_mode():
                logger.debug("trade permission: unreadable %s -> signal only", self._path, exc_info=True)
            return None
        if not isinstance(data, dict) or data.get("mode") != MAY_TRADE:
            return None
        if not all(isinstance(data.get(k), str) and data[k] for k in ("console", "account_key")):
            return None
        return data if isinstance(data.get("account"), dict) else None

    def _write(self, data: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._path)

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
            raise PermissionRefused("کنسول معامله روی سیستم پیدا نشد.")
        if not console.running:
            raise PermissionRefused("کنسول معامله باز نیست؛ آن را باز و لاگین کنید.")
        account = self._probe(console)
        if not account.get("ok") or not account.get("account_key"):
            raise PermissionRefused(str(account.get("error_fa") or "حساب کنسول معامله خوانده نشد."))
        return account

    def enable(self, console: str, *, confirmed_type: str, login_masked: str, last4: str = "") -> dict[str, Any]:
        """Switch "may trade" on for the account now logged in to ``console``."""
        if not console:
            raise PermissionRefused("اول کنسول معامله را انتخاب کنید.")
        account = self._account(console)
        reason = scope_error(account)
        if reason is not None:
            raise PermissionRefused(reason)
        if confirmed_type != account["trade_mode"] or login_masked != account["login_masked"]:
            raise PermissionRefused("حساب کنسول با حسابی که تایید کردید فرق دارد؛ دوباره بررسی و تایید کنید.")
        if account["trade_mode"] != "demo" and (len(last4.strip()) != 4
                                                or not str(account["login_masked"]).endswith(last4.strip())):
            raise PermissionRefused("۴ رقم آخر شماره حساب درست نیست.")
        with self._lock:
            self._write({"mode": MAY_TRADE, "console": console, "account_key": account["account_key"],
                         "account": public_account(account), "saved": False,
                         "confirmed_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        logger.info("trade permission: mode may_trade for %s (%s)", account["login_masked"], account["trade_mode"])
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

    def console_changed(self, console: str) -> bool:
        """The trade console setting is now ``console``: True when that switched the mode off."""
        with self._lock:
            rec = self._read()
            if rec is None or (console and consoles.path_key(console) == consoles.path_key(rec["console"])):
                return False
            self.disable()
            return True

    # ------------------------------------------------------------------------------- session start
    def session_gate(self, answer: str, *, remember: bool = False) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """``(permission, question)`` for a live session that is about to start.

        ``answer``: "no" = signal only; "ask" = use the saved permission, else return a question; "yes" = the user
        allowed this session. The account is probed again for "ask" and "yes"; if it cannot be read or is another one,
        a question with ``available`` False comes back, so the session never silently runs without (or with) trading."""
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
            return None, {"available": False, "account": shown, "reason_fa": exc.message_fa}
        if account["account_key"] != rec["account_key"] or account.get("trade_mode") != rec["account"].get("trade_mode"):
            self._disable_if(rec)
            return None, {"available": False, "account": public_account(account),
                          "reason_fa": "کنسول معامله به حساب دیگری لاگین است. «اجازه معامله» خاموش شد؛ برای این حساب "
                                       "دوباره در تنظیمات تایید کنید."}
        reason = scope_error(account)
        if reason is not None:
            self._disable_if(rec)
            return None, {"available": False, "account": public_account(account), "reason_fa": reason}
        with self._lock:  # the instant stop may have been pressed while the console was read
            now = self._read()
            if now is None or now["account_key"] != rec["account_key"]:
                return None, {"available": False, "account": shown, "reason_fa": "«اجازه معامله» خاموش شد."}
            if answer == "ask" and now.get("saved") is not True:
                return None, {"available": True, "account": public_account(account), "reason_fa": None}
            if answer == "yes" and remember:
                self._write({**now, "saved": True})
        return {"console": rec["console"], "account_key": rec["account_key"], "account": public_account(account)}, None

    def _disable_if(self, rec: dict[str, Any]) -> None:
        with self._lock:
            now = self._read()
            if now is not None and now["account_key"] == rec["account_key"]:
                self.disable()


__all__ = ["MAY_TRADE", "SIGNAL_ONLY", "PermissionRefused", "TradePermission", "public_account", "scope_error"]
