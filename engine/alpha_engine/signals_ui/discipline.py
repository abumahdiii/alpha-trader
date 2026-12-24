"""Account discipline (P10, user 2026-12-23): loss caps and profit targets per DAY, WEEK and MONTH for one account.

Built on the shared daily account loss limit (user 2026-12-15, :func:`.store.day_carry`): the same P&L of a suggestion
(:func:`.store._suggestion_pnl`: the real result when there is one -- the program's own position from the broker's
history, or what the user reported -- else the closed virtual result, ``skipped`` = 0) and the same idea of "all
sessions of one account together". What is new:

* **Periods in the page's zone** (settings ``display_tz``, DST-correct with ``zoneinfo``, ``local`` = this PC): the
  day from 00:00, the ISO week from Monday 00:00, the month from the 1st. A result belongs to the period in which it
  was realized (real close, else virtual exit, else the suggestion's time).
* **Account** = a key that survives days: the allowed trading account (hash of server + login, as in the trade
  permission) when the session trades, or when the saved permission belongs to the same console; otherwise the console
  of the session. Each live session writes its account to the book at start (:mod:`.discipline_rules`).
* **Units:** ``pct`` = % of the period's starting balance (= the balance of the account's FIRST session in that
  period, like the day-start balance of the daily limit; none yet = this session's balance), or ``usd``.
* **Warnings** at ``disc_warn_pct`` % of a limit (default 80) and on reaching it: page row + Windows toast (the
  notification ticks of the page apply) + Telegram (tick ``telegram_discipline_enabled``). Each level once per
  account, period and rule (written to the book, so a restart does not repeat it).
* **After a limit:** new suggestions still come but carry «بعد از حد»; automatic trading opens NOTHING new until that
  period ends; open positions keep their SL/TP and their automatic management. Once reached, a limit holds for the rest
  of its period (latch), even if the P&L comes back; switching its tick off releases it. A suggestion made after a
  limit does not count with its virtual result (it was not to be taken), only with a real or reported one.

Worked example (Tehran, week loss cap 5 % and month profit target 300 $, warning 80 %): the account's first session
this ISO week started with 2000 -> week cap 100.00 $. Results this week: real -42.00 (robot, Monday), virtual -38.50
(Tuesday), reported -7.00 (Wednesday) -> week P&L -87.50, used 87.50 / 100.00 = 87.5 % >= 80 % -> one warning "حد ضرر
هفتگی: ۸۷٫۵٪". Thursday a virtual -15.00 -> -102.50 <= -100.00 -> reached: from now on the suggestions say «بعد از
حد», the program opens no new position until Monday 00:00 Tehran (= Sunday 20:30 UTC). The month (P&L -102.50)
is far from its +300 $ target.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .. import consoles
from ..logging_setup import get_logger, is_dev_mode
from . import store
from .discipline_rules import AFTER_LIMIT_FA, PERIODS, RULES, WARN_DEFAULT, Book, book, keys, label_fa

logger = get_logger(__name__)

UTC = dt.timezone.utc
EPS = 1e-9
VIEW_TTL_S = 15.0  # the page polls the status every few seconds: the files are read at most this often


# ---------------------------------------------------------------------------------------------- the account

def account_key(permission_key: str | None, console: str | None) -> str:
    """The account a session counts for: ``a:<hash>`` of the allowed trading account, else ``c:<hash>`` of the console
    (``c:default`` = ``MT5_TERMINAL_PATH``). Short hashes only: no login or path is written to the book."""
    if permission_key:
        return "a:" + hashlib.sha256(str(permission_key).encode()).hexdigest()[:16]
    if console:
        return "c:" + hashlib.sha256(consoles.path_key(console).encode()).hexdigest()[:16]
    return "c:default"


# ---------------------------------------------------------------------------------------------- the periods

def zone_of(name: str | None) -> ZoneInfo | None:
    """IANA zone of the page (None = this PC's clock, ``local``); an unknown name falls back to Tehran."""
    if name == "local":
        return None
    try:
        return ZoneInfo(name or "Asia/Tehran")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("Asia/Tehran")


def _wall(t: dt.datetime, zone: ZoneInfo | None) -> dt.datetime:
    if zone is None:
        return dt.datetime.fromtimestamp(t.timestamp())
    return t.astimezone(zone).replace(tzinfo=None)


def _to_utc(wall: dt.datetime, zone: ZoneInfo | None) -> dt.datetime:
    if zone is None:
        return dt.datetime.fromtimestamp(wall.timestamp(), UTC)
    return wall.replace(tzinfo=zone).astimezone(UTC)


def period(kind: str, now: dt.datetime, zone: ZoneInfo | None) -> tuple[str, dt.datetime, dt.datetime]:
    """``(key, start UTC, end UTC)`` of the day / ISO week / month that contains ``now`` in ``zone``.

    Example (Europe/London, DST ends Sunday 2026-10-25): the week of 2026-10-21 is ``2026-W43``, from Monday
    2026-10-19 00:00 BST = 2026-10-18T23:00Z to Monday 2026-10-26 00:00 GMT = 2026-10-26T00:00Z (169 hours)."""
    day = _wall(now, zone).date()
    if kind == "day":
        first, nxt, key = day, day + dt.timedelta(days=1), day.isoformat()
    elif kind == "week":
        first = day - dt.timedelta(days=day.weekday())
        nxt = first + dt.timedelta(days=7)
        iso = day.isocalendar()
        key = f"{iso.year}-W{iso.week:02d}"
    elif kind == "month":
        first = day.replace(day=1)
        nxt = (first + dt.timedelta(days=32)).replace(day=1)
        key = first.strftime("%Y-%m")
    else:
        raise ValueError(kind)
    start = _to_utc(dt.datetime.combine(first, dt.time()), zone)
    end = _to_utc(dt.datetime.combine(nxt, dt.time()), zone)
    return key, start, end


def _utc(text: Any) -> dt.datetime | None:
    if text in (None, ""):
        return None
    try:
        t = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)


# ---------------------------------------------------------------------------------------------- the P&L

def realized_at(row: Mapping[str, Any]) -> dt.datetime | None:
    """When the result of a suggestion was realized: the real close, else the virtual exit, else the suggestion."""
    real = row.get("real") or {}
    return _utc(real.get("closed_utc")) or _utc(row.get("exit_utc")) or _utc(row.get("placed_utc"))


def results(data_dir: Path, system: str, account: str, start: dt.datetime, end: dt.datetime, *,
            disc: Book | None = None, today: dt.date | None = None) -> list[dict[str, Any]]:
    """Every counted result of ``account`` realized in ``[start, end)``: ``{t, pnl, source, sid, order_id}``.

    Only live sessions that wrote their account to the book count (replays, backtests and sessions from before P10
    do not). A suggestion made after a limit counts only with a real or reported result."""
    disc = disc or book(store.discipline_path(data_dir, system))
    sids = {sid for sid, r in disc.sessions().items() if r.get("account") == account}
    if not sids:
        return []
    after = disc.after_limit()
    tracking = store.read_tracking(data_dir, system)
    last = min((end - dt.timedelta(microseconds=1)).date(), today or dt.datetime.now(UTC).date())
    day = (start - dt.timedelta(days=1)).date()  # a result realized now may sit in the folder of the day before
    out: list[dict[str, Any]] = []
    while day <= last:
        for row in store.day_suggestions(data_dir, system, day, tracking=tracking):
            sid, oid = str(row.get("session_id") or ""), str(row.get("order_id") or "")
            if sid not in sids:
                continue
            pnl, source = store._suggestion_pnl(row)
            if source in ("none", "skipped"):
                continue
            if source == "virtual" and (row.get("after_limit") or (sid, oid) in after):
                continue
            t = realized_at(row)
            if t is not None and start <= t < end:
                out.append({"t": t, "pnl": float(pnl), "source": source, "sid": sid, "order_id": oid})
        day += dt.timedelta(days=1)
    return out


def start_balance(disc: Book, account: str, start: dt.datetime, end: dt.datetime, fallback: float) -> float:
    """Balance of the account's first session in the period (else ``fallback``, this session's balance)."""
    rows = [r for r in disc.sessions().values() if r.get("account") == account]
    inside = sorted((r for r in rows if (t := _utc(r.get("utc"))) is not None and start <= t < end),
                    key=lambda r: str(r.get("utc")))
    for r in inside:
        try:
            value = float(r.get("balance"))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return float(fallback)


# ---------------------------------------------------------------------------------------------- evaluation

def enabled_limits(ui: Mapping[str, Any]) -> list[tuple[str, str, float, str]]:
    """``(period, rule, number, unit)`` of every limit whose tick is on."""
    out = []
    for p in PERIODS:
        for r in RULES:
            on, value, unit = keys(p, r)
            if ui.get(on):
                try:
                    num = float(ui.get(value))
                except (TypeError, ValueError):
                    continue
                if num > 0:
                    out.append((p, r, num, str(ui.get(unit) or "pct")))
    return out


def evaluate(data_dir: Path, system: str, account: str, ui: Mapping[str, Any], *, balance: float,
             now: dt.datetime | None = None, disc: Book | None = None) -> dict[str, Any]:
    """The account's limits right now (pure read; :class:`Monitor` writes the warnings and the latch).

    ``rows``: ``{period, rule, label_fa, key, start_utc, end_utc, unit, value, base, limit_usd, pnl, used, progress,
    state: ok | warn | reached, latched}`` -- ``used`` = loss so far (loss cap) or profit so far (target), ``progress``
    = used / limit (0..); ``held`` = some limit is reached (no new automatic orders)."""
    now = now or dt.datetime.now(UTC)
    disc = disc or book(store.discipline_path(data_dir, system))
    limits = enabled_limits(ui)
    view: dict[str, Any] = {"enabled": bool(limits), "account": account, "zone": ui.get("display_tz"),
                            "warn_pct": float(ui.get("disc_warn_pct") or WARN_DEFAULT), "rows": [], "held": False,
                            "reasons_fa": []}
    if not limits:
        return view
    zone = zone_of(ui.get("display_tz"))
    spans = {p: period(p, now, zone) for p in {lim[0] for lim in limits}}
    first = min(s[1] for s in spans.values())
    last = max(s[2] for s in spans.values())
    found = results(data_dir, system, account, first, last, disc=disc, today=now.date())
    latched = {(n.get("period"), n.get("key"), n.get("rule")) for n in disc.notices(account)
               if n.get("level") == "reached"}
    warn = view["warn_pct"] / 100.0
    for p, r, num, unit in limits:
        key, start, end = spans[p]
        pnl = round(sum(x["pnl"] for x in found if start <= x["t"] < end), 2)
        base = start_balance(disc, account, start, end, balance)
        limit_usd = round(num if unit == "usd" else base * num / 100.0, 2)
        used = max(0.0, -pnl) if r == "loss" else max(0.0, pnl)
        progress = used / limit_usd if limit_usd > 0 else 0.0
        is_latched = (p, key, r) in latched
        state = ("reached" if is_latched or progress >= 1.0 - EPS else "warn" if progress >= warn - EPS else "ok")
        row = {"period": p, "rule": r, "label_fa": label_fa(p, r), "key": key, "start_utc": _iso(start),
               "end_utc": _iso(end), "unit": unit, "value": num, "base": round(base, 2), "limit_usd": limit_usd,
               "pnl": pnl, "used": round(used, 2), "progress": round(progress, 4), "state": state,
               "latched": is_latched}
        view["rows"].append(row)
        if state == "reached":
            view["held"] = True
            view["reasons_fa"].append(f"{row['label_fa']} رسید ({_money(pnl)} از {_money(limit_usd)})")
    if is_dev_mode():
        logger.debug("discipline %s: %s", account, [(x["label_fa"], x["pnl"], x["limit_usd"], x["state"])
                                                    for x in view["rows"]])
    return view


def _iso(t: dt.datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _money(x: float) -> str:
    return f"{x:+.2f}$" if x else "0.00$"


def _pct(x: float) -> str:
    return f"{x * 100:.1f}٪"


# ------------------------------------------------------------------------------------------------- monitor

Notify = Callable[[str, str, tuple[str, str], Mapping[str, Any]], None]


class Monitor:
    """Discipline of ONE live session: evaluates, warns once per level, holds new automatic orders, labels the
    suggestions made after a limit. Thread-safe (session thread, page requests, trade bridge)."""

    def __init__(self, data_dir: Path, system: str, *, account: str, account_fa: str, session_id: str,
                 balance: float, prefs: Callable[[], Mapping[str, Any]], notify: Notify,
                 clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(UTC)) -> None:
        self.data_dir, self.system = Path(data_dir), system
        self.account, self.account_fa, self.session_id = account, account_fa, session_id
        self.balance = float(balance)
        self._prefs, self._notify, self._clock = prefs, notify, clock
        self._book = book(store.discipline_path(self.data_dir, system))
        self._lock = threading.RLock()
        self._view: dict[str, Any] = {"enabled": False, "held": False, "rows": [], "reasons_fa": []}
        self._at = 0.0
        self.labelled = 0

    def register(self) -> None:
        """The session counts for its account from now on (one book row)."""
        self._book.append({"t": "session", "sid": self.session_id, "account": self.account,
                           "account_fa": self.account_fa, "balance": round(self.balance, 2), "utc": _iso(self._clock())})

    def evaluate(self, *, force: bool = True) -> dict[str, Any]:
        """Fresh view (or the last one, younger than :data:`VIEW_TTL_S`, when not ``force``); new warnings go out."""
        with self._lock:
            if not force and time.monotonic() - self._at < VIEW_TTL_S:
                return self._view
            try:
                ui = self._prefs()
                view = evaluate(self.data_dir, self.system, self.account, ui, balance=self.balance,
                                now=self._clock(), disc=self._book)
            except Exception:  # never break a session or a page request; the last view stays
                logger.warning("discipline: evaluation failed")
                if is_dev_mode():
                    logger.debug("discipline failure", exc_info=True)
                return self._view
            self._warn(view)
            view["account_fa"] = self.account_fa
            self._view, self._at = view, time.monotonic()
            return view

    def view(self) -> dict[str, Any]:
        return self.evaluate(force=False)

    def hold_reason(self) -> str | None:
        """Why no new automatic order may be opened now (None = it may). Asked by the trade bridge per new order."""
        view = self.evaluate(force=True)
        if not view.get("held"):
            return None
        return (f"«{AFTER_LIMIT_FA}»: " + "، ".join(view["reasons_fa"])
                + "؛ تا پایان دوره پوزیشن تازه‌ای باز نمی‌شود.")

    def label(self, order_id: str) -> list[str]:
        """Labels of a suggestion that was just made (empty = within the limits); written to the book."""
        with self._lock:
            view = self._view if time.monotonic() - self._at < 2.0 else self.evaluate(force=True)
            labels = [r["label_fa"] for r in view.get("rows", []) if r["state"] == "reached"]
            if labels:
                self.labelled += 1
                self._book.append({"t": "after", "sid": self.session_id, "order_id": str(order_id), "labels": labels,
                                   "utc": _iso(self._clock())})
            return labels

    def _warn(self, view: Mapping[str, Any]) -> None:
        given = {(n.get("period"), n.get("key"), n.get("rule"), n.get("level")) for n in self._book.notices(self.account)}
        for row in view.get("rows", []):
            if row["state"] == "ok":
                continue
            levels = ["warn", "reached"] if row["state"] == "reached" else ["warn"]
            new = [lv for lv in levels if (row["period"], row["key"], row["rule"], lv) not in given]
            if not new:
                continue
            for lv in new:  # reaching at once also stores the warning: it is never given afterwards
                self._book.append({"t": "notice", "account": self.account, "period": row["period"], "key": row["key"],
                                   "rule": row["rule"], "level": lv, "pnl": row["pnl"], "limit_usd": row["limit_usd"],
                                   "sid": self.session_id, "utc": _iso(self._clock())})
            self._say(row, "reached" if "reached" in new else "warn")

    def _say(self, row: Mapping[str, Any], level: str) -> None:
        name = row["label_fa"]
        nums = f"{_money(row['pnl'])} از {_money(row['limit_usd'])} ({_pct(row['progress'])})"
        if level == "reached":
            title = f"{name} رسید"
            body = (f"{nums}. تا پایان این دوره سیگنال‌ها با برچسب «{AFTER_LIMIT_FA}» می‌آیند و معامله خودکار "
                    "پوزیشن تازه‌ای باز نمی‌کند؛ پوزیشن‌های باز با همان SL/TP و مدیریت خودکار ادامه دارند.")
            short = (title, f"{nums}؛ معامله خودکار متوقف شد")
        else:
            title = f"نزدیک {name}"
            body = f"{nums}. با رسیدن به حد، معامله خودکار تا پایان دوره متوقف می‌شود."
            short = (title, nums)
        logger.info("discipline: %s %s %s for %s (%s)", level, row["period"], row["rule"], self.account, row["key"])
        try:
            self._notify(title, body, short, {"period": row["period"], "rule": row["rule"], "level": level,
                                              "key": row["key"], "pnl": row["pnl"], "limit_usd": row["limit_usd"]})
        except Exception:
            logger.warning("discipline: notification failed")


def preview(data_dir: Path, system: str, account: str, ui: Mapping[str, Any], balance: float) -> dict[str, Any]:
    """The view for an account without a running session (no warnings are given or written)."""
    return {**evaluate(data_dir, system, account, ui, balance=balance), "account_fa": None}


__all__ = ["Monitor", "account_key", "enabled_limits", "evaluate", "period", "preview", "realized_at", "results",
           "start_balance", "zone_of"]
