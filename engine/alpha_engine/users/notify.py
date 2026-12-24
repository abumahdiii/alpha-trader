"""Telegram messages to the users' own chats (P7), plugged into the P3 bot as ``BotActions.fanout``.

* A new signal (``order`` alert): the day's signals are grouped and decided (:func:`.plans.decide`); every user to
  whom the signal is NEWLY shown and who linked a chat gets "سیگنال: ..." with entry, SL, TP and the volume for the
  user's own balance and risk (:mod:`.views`). Users over their plan's cap get nothing.
* Follow-ups of a shown signal -- the SL action (``modify``) and the result (``exit`` / ``cancel``) -- go to every
  user to whom that signal was shown, to the end, whatever the plan is by then. The result line has no dollar amount
  (that is the admin's virtual volume).
* The economic-calendar warning (``calendar`` alert, P9): to every active user with a linked chat, whatever the
  plan (public facts, not a signal); independent of the admin's Telegram ticks, like the other user messages.
* Nothing else goes to users: no session start/stop, no account, no console, no real orders, no commands.

Called in the live loop's event listener: it must be quick and never raise (the bot wraps it), so it reads only the
day's ``suggestions.csv`` / ``events.csv`` and the accounts database.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Mapping
from typing import Any

from ..logging_setup import get_logger, is_dev_mode
from . import plans, views
from .db import UserStore

AFTER_LIMIT_TAG = "«بعد از حد» "  # = signals_ui.discipline_rules.AFTER_LIMIT_FA as the worker puts it before a title

logger = get_logger(__name__)

DayRows = Callable[[dt.date], list[dict[str, Any]]]
Contract = Callable[[dt.date, str], float]


def _num(value: Any) -> str:
    try:
        return f"{float(value):.5f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return "-"


def _day(event: Mapping[str, Any]) -> dt.date | None:
    data = event.get("data") if isinstance(event.get("data"), Mapping) else {}
    text = str(data.get("time_utc") or event.get("time_utc") or "")[:10]
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        return None


class UserFanout:
    def __init__(self, store: UserStore, day_rows: DayRows, contract: Contract) -> None:
        self.store = store
        self.day_rows = day_rows
        self.contract = contract

    def __call__(self, event: Mapping[str, Any]) -> list[tuple[str, str]]:
        kind = str(event.get("kind") or "")
        if kind == "calendar" and event.get("alert") and self.store.exists():
            text = f"{event.get('title') or ''}\n{event.get('body') or ''}".strip()
            return [(u.telegram_chat_id, text) for u in self.store.users()
                    if u.telegram_chat_id and not u.disabled and u.role == "user"]
        if not event.get("alert") or kind not in ("order", "modify", "exit", "cancel") or not self.store.exists():
            return []
        data = event.get("data") if isinstance(event.get("data"), Mapping) else {}
        sid, oid, day = str(event.get("session_id") or ""), str(data.get("order_id") or ""), _day(event)
        if not sid or not oid or day is None:
            return []
        rows = self.day_rows(day)
        signals = plans.group_signals(day.isoformat(), rows)
        sig = plans.signal_of(signals, sid, oid)
        if sig is None:
            return []
        short = event.get("short") or [event.get("title") or "", ""]
        s_title, s_body = str(short[0]), str(short[1]) if len(short) > 1 else ""
        s_title = s_title.removeprefix(AFTER_LIMIT_TAG)  # the admin account's discipline label is not the users'
        out: list[tuple[str, str]] = []
        if kind == "order":
            newly = plans.decide(self.store, day.isoformat(), signals)
            for user, shown in newly:
                if shown.key != sig.key or not user.telegram_chat_id:
                    continue
                row = next((r for r in sig.rows if r.get("order_id") == oid), sig.rows[0])
                sizes = views.signal_volumes(user, sig.rows, self.contract(day, sid))
                size = sizes[sig.rows.index(row)] if row in sig.rows else sizes[0]
                lines = [f"سیگنال: {s_title}"] + ([s_body] if s_body else [])
                tp = row.get("tp")
                lines.append(f"SL {_num(row.get('sl'))} | TP {_num(tp) if tp not in (None, '') else 'ندارد'}")
                lines.append(f"حجم پیشنهادی شما: {size['volume']:g} لات (ریسک {size['risk_usd']:.2f}$)"
                             if size.get("volume") else f"حجم: {size.get('reason_fa')}")
                out.append((user.telegram_chat_id, "\n".join(lines)))
        else:
            if kind == "modify":
                text = "\n".join(x for x in ("اقدام: SL", s_title, s_body) if x)
            else:
                text = "نتیجه: " + s_title
            for uid in self.store.users_shown(day.isoformat(), sig.key):
                user = self.store.get(uid)
                if user is not None and user.telegram_chat_id and not user.disabled:
                    out.append((user.telegram_chat_id, text))
        if is_dev_mode() and out:
            logger.debug("users fanout: %s %s -> %d user chat(s)", kind, sig.key, len(out))
        return out


__all__ = ["UserFanout"]
