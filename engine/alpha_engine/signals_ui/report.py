"""Account report with date + hour-of-day filters (P2, ``engine_autotrade_plan.md`` section 11; "addendum 3").

Two columns side by side, each with the same metrics:

* **virtual** -- the simulated outcome of every live suggestion (journal ``events.csv``; see :mod:`.store`);
* **real** -- the money that really moved: the program's own positions (robot: ``real-<session>.jsonl`` of
  :mod:`alpha_engine.real_journal`, and -- when the console's deal history is readable -- the broker's own deals, which
  split commission / swap / fee) plus the user's manual trades (deal history: every position WITHOUT the executor's
  magic number; without the history: the actual P&L the user reported in ``tracking.csv``).

**Unit = one signal.** A signal split into several orders (multi-part exits ``exit_plan``, ladders, two Limits) is ONE
trade: its legs are joined by ``(day, session, block, side, placement time)``. A real position closed in several
deals (partial closes) or filled in several deals (partial fills) is one leg. A trade counts as closed only when all
its filled legs are closed; otherwise it is listed under ``open`` (with the P&L realized so far) and stays out of
every closed statistic. Legs that were never filled do not count.

**Time.** Everything is stored and computed in UTC; the filter works in the page's zone (IANA name, DST-correct
via ``zoneinfo``; ``local`` = this PC's clock). A trade is placed by its anchor time (``by``: ``entry`` = first fill
/ open, default; ``exit`` = last close). Hour range ``[time_from, time_to)``; equal = the whole day. A range that
crosses midnight (``22:00``-``02:00``) is one session that belongs to the day it STARTED: 01:00 on 12-02 belongs to
the 12-01 session. Days, ISO weeks and months use that session day.

Worked example (Tehran, hours 22:00-02:00, days 2026-12-01..2026-12-02): virtual trades opened at (UTC)
2026-12-01T19:00Z (= 12-01 22:30 Tehran -> day 12-01), 2026-12-01T21:00Z (= 12-02 00:30 -> session of 12-01),
2026-12-02T20:00Z (= 12-02 23:30 -> 12-02) and 2026-12-03T21:00Z (= 12-04 00:30 -> session of 12-03: out). Nets
+10, -4, +6 -> count 3, wins 2, losses 1, win rate 66.67 %, net +12, gross profit +16, gross loss -4, average win 8,
average loss -4, average R:R 8 / 4 = 2.0, profit factor 16 / 4 = 4.0, expectancy +4; equity from a 1000 balance:
1010, 1006, 1012 -> max drawdown 4.00 $ = 4 / 1010 = 0.40 %; days 12-01 +6 (2 trades), 12-02 +6; best day 12-01
(ties: the earlier).

**Metrics** (per column and per day / ISO week / month): ``trades``, ``wins`` (net > 0), ``losses`` (net <= 0, as in
the summary page), ``win_rate``, ``net``, ``gross_profit`` / ``gross_loss`` (sums of the winning / losing nets),
``avg_win`` / ``avg_loss``, ``avg_rr`` = avg win / |avg loss|, ``avg_r`` (net / initial risk, where the risk is known),
``profit_factor`` = gross profit / |gross loss| (``None`` without a loss), ``expectancy`` = net / trades,
``max_dd_usd`` / ``max_dd_pct`` (closed-trade equity from ``base_balance``; % of the peak), ``commission``,
``swap``, ``fee`` (``None`` = unknown: virtual results and robot results read from the journal only have the net),
``best_day`` / ``worst_day``.

**Balance vs equity (real).** The deal history gives the BALANCE exactly: the balance now (``account_info``) minus
the cash of every later deal, so the curve includes deposits / withdrawals. MT5 keeps no EQUITY history (equity =
balance + floating P&L of positions open at that moment), so the report shows the current equity and floating
P&L only, next to the closed-trade curve.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..account_history import ROBOT_MAGIC
from ..logging_setup import get_logger, is_dev_mode
from ..real_journal import read_real
from . import store

logger = get_logger(__name__)

UTC = dt.timezone.utc
Source = Literal["virtual", "real", "both"]
By = Literal["entry", "exit"]
DEPOSIT_TYPES = frozenset({2, 3, 6})  # DEAL_TYPE_BALANCE / CREDIT / BONUS: money in or out, not trading
TRADE_TYPES = frozenset({0, 1})  # DEAL_TYPE_BUY / SELL
OUT_ENTRIES = frozenset({1, 2, 3})  # DEAL_ENTRY_OUT / INOUT (netting reversal: counted as a close) / OUT_BY
COST_KEYS = ("commission", "swap", "fee")
CSV_COLUMNS = ("column", "source", "state", "day", "side", "parts", "volume", "open_utc", "open_local", "close_utc",
               "close_local", "net", "profit", "commission", "swap", "fee", "risk", "preset", "account", "key")
EPS = 1e-6


class ReportError(ValueError):
    def __init__(self, messages_fa: Sequence[str]) -> None:
        self.messages_fa = list(messages_fa)
        super().__init__("\n".join(self.messages_fa))


# ------------------------------------------------------------------------------------------------- time window

def _parse_hm(text: str | None, default: int) -> int:
    if text in (None, ""):
        return default
    parts = str(text).strip().split(":")
    try:
        h, m = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    except ValueError:
        raise ReportError([f"ساعت نامعتبر: {text} (قالب HH:MM)"]) from None
    if not (0 <= h <= 24 and 0 <= m < 60) or (h == 24 and m):
        raise ReportError([f"ساعت نامعتبر: {text} (قالب HH:MM)"])
    return h * 60 + m


def _utc(text: Any) -> dt.datetime | None:
    if text in (None, ""):
        return None
    if isinstance(text, dt.datetime):
        t = text
    else:
        try:
            t = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        except ValueError:
            return None
    return t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)


def _iso(t: dt.datetime | None) -> str | None:
    return None if t is None else t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Window:
    """Local days ``[start, end]`` x local hours ``[t_from, t_to)`` (minutes) in ``zone`` (None = this PC's clock)."""

    start: dt.date
    end: dt.date
    zone: ZoneInfo | None
    zone_name: str
    t_from: int = 0
    t_to: int = 0

    @classmethod
    def build(cls, start: dt.date, end: dt.date, tz: str | None, time_from: str | None = None,
              time_to: str | None = None) -> Window:
        if end < start:
            raise ReportError(["تاریخ پایان پیش از تاریخ شروع است."])
        name = tz or "Asia/Tehran"
        zone: ZoneInfo | None = None
        if name != "local":
            try:
                zone = ZoneInfo(name)
            except (ZoneInfoNotFoundError, ValueError):
                raise ReportError([f"منطقه زمانی نامعتبر: {name}"]) from None
        t_from, t_to = _parse_hm(time_from, 0), _parse_hm(time_to, 0)
        if t_from == 1440:
            t_from = 0
        if t_to == 1440 and t_from == 0:
            t_to = 0
        return cls(start, end, zone, name, t_from, t_to)

    @property
    def all_day(self) -> bool:
        return self.t_from == self.t_to

    @property
    def crosses_midnight(self) -> bool:
        return self.t_from > self.t_to

    def local(self, t: dt.datetime) -> dt.datetime:
        """Wall clock of ``t`` (naive) in the zone, with the DST rule in force at that instant."""
        if self.zone is None:
            return dt.datetime.fromtimestamp(t.timestamp())
        return t.astimezone(self.zone).replace(tzinfo=None)

    def to_utc(self, wall: dt.datetime) -> dt.datetime:
        if self.zone is None:
            return dt.datetime.fromtimestamp(wall.timestamp(), UTC)
        return wall.replace(tzinfo=self.zone).astimezone(UTC)

    def place(self, t: dt.datetime | None) -> dt.date | None:
        """Session day of ``t`` when it is inside the window, else None."""
        if t is None:
            return None
        wall = self.local(t)
        minute = wall.hour * 60 + wall.minute
        day = wall.date()
        if not self.all_day:
            if self.t_from < self.t_to:
                if not self.t_from <= minute < self.t_to:
                    return None
            elif minute < self.t_to:
                day -= dt.timedelta(days=1)  # the session started the evening before
            elif minute < self.t_from:
                return None
        return day if self.start <= day <= self.end else None

    def utc_bounds(self) -> tuple[dt.datetime, dt.datetime]:
        """First and last instant (UTC) a trade of the window can have."""
        first = self.to_utc(dt.datetime.combine(self.start, dt.time()))
        last = self.to_utc(dt.datetime.combine(self.end + dt.timedelta(days=1), dt.time()))
        if self.crosses_midnight:
            last += dt.timedelta(minutes=self.t_to)
        return first, last


# --------------------------------------------------------------------------------------------------- legs

_num = store._num


def _leg(**kw: Any) -> dict[str, Any]:
    out = {"key": None, "source": None, "preset": None, "account": None, "side": None, "volume": 0.0,
           "open_utc": None, "close_utc": None, "closed": False, "net": 0.0, "profit": None, "commission": None,
           "swap": None, "fee": None, "risk": None}
    out.update(kw)
    return out


def signal_key(row: Mapping[str, Any]) -> tuple[str, ...]:
    """The legs of one signal share day, session, block, side and placement time."""
    return (str(row.get("date") or ""), str(row.get("session_id") or ""), str(row.get("block") or ""),
            str(row.get("side") or ""), str(row.get("placed_utc") or ""))


def _row_risk(row: Mapping[str, Any]) -> float | None:
    risk, vol = _num(row.get("risk_usd_001")), _num(row.get("volume"))
    return None if risk is None or vol is None else risk * vol / 0.01


def virtual_legs(rows: Iterable[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Filled suggestions as legs, and how many suggestions never filled."""
    legs, unfilled = [], 0
    for r in rows:
        opened = _utc(r.get("fill_utc"))
        if opened is None:
            unfilled += 1
            continue
        closed = _utc(r.get("exit_utc"))
        legs.append(_leg(key=("v", *signal_key(r)), source="virtual", preset=r.get("preset") or None,
                         side=r.get("side"), volume=_num(r.get("volume")) or 0.0, open_utc=opened, close_utc=closed,
                         closed=closed is not None,
                         # closed: the exit's net (P12 partial closes included); open: what partial closes locked
                         net=(_num(r.get("virtual_pnl")) or 0.0) if closed else (_num(r.get("partial_pnl")) or 0.0),
                         risk=_row_risk(r)))
    return legs, unfilled


def tracking_legs(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The user's own reported results (``tracking.csv``): the manual part of the real column when the console's deal
    history cannot be read. Only closed reports with a P&L; times = the virtual fill / exit (the report has none)."""
    out = []
    for r in rows:
        if r.get("track_source") != "user" or r.get("track_status") not in ("taken", "closed"):
            continue
        pnl = _num(r.get("actual_pnl_usd"))
        if pnl is None:
            continue
        opened = _utc(r.get("fill_utc")) or _utc(r.get("placed_utc"))
        out.append(_leg(key=("t", *signal_key(r)), source="manual", preset=r.get("preset") or None,
                        side=r.get("side"), volume=_num(r.get("actual_volume")) or _num(r.get("volume")) or 0.0,
                        open_utc=opened, close_utc=_utc(r.get("exit_utc")) or opened, closed=True, net=pnl))
    return out


def journal_robot_legs(data_dir: Path, system: str, days: Sequence[dt.date], rows: Iterable[Mapping[str, Any]]
                       ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """The program's real positions from ``real-<session>.jsonl`` (net P&L only; costs unknown), and the accounts of
    those sessions by masked login."""
    index: dict[tuple[str, str], Mapping[str, Any]] = {}
    for r in rows:
        for sid in (r.get("session_id"), r.get("continued_from")):
            if sid:
                index.setdefault((str(sid), str(r.get("order_id") or "")), r)
    out: list[dict[str, Any]] = []
    accounts: dict[str, dict[str, Any]] = {}
    for day in days:
        folder = store.live_dir(data_dir, system) / day.isoformat()
        for path in sorted(folder.glob("real-*.jsonl")):
            real = read_real(path)
            if real is None:
                continue
            sid = path.stem[len("real-"):]
            account = (real.get("account") or {}).get("login_masked")
            if account:
                accounts.setdefault(account, dict(real["account"]))
            for oid, rec in real["orders"].items():
                if rec["state"] not in ("open", "closed"):
                    continue
                row = index.get((sid, str(oid)))
                closed = rec["state"] == "closed"
                out.append(_leg(key=("v", *signal_key(row)) if row else ("r", sid, str(oid)), source="robot",
                                preset=(row or {}).get("preset") or None, account=account, side=rec.get("side"),
                                volume=_num(rec.get("volume")) or 0.0, open_utc=_utc(rec.get("opened_utc")),
                                close_utc=_utc(rec.get("closed_utc")) if closed else None, closed=closed,
                                net=_num(rec.get("pnl")) or 0.0, ticket=rec.get("ticket"),
                                risk=_row_risk(row) if row else None))
    return out, accounts


def deal_positions(deals: Sequence[Mapping[str, Any]], to_utc: Callable[[Sequence[int]], Sequence[int]]
                   ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Broker deals -> ``(positions as legs, the cash of every deal, positions without their entry)``.

    One position = all deals with its ``position_id``: volume = the entry deals (partial fills summed), closed when the
    closing deals add up to that volume (partial closes), profit / commission / swap / fee summed over all its deals.
    Robot = any of its deals carries the executor's magic number (closing deals of the server may lack it)."""
    stamps = [int(d.get("time_msc") or 0) // 1000 or int(d.get("time") or 0) for d in deals]
    utc = [dt.datetime.fromtimestamp(int(s), UTC) for s in to_utc(stamps)] if stamps else []
    by_pos: dict[int, list[tuple[dt.datetime, Mapping[str, Any]]]] = {}
    cash: list[dict[str, Any]] = []
    for t, d in zip(utc, deals):
        kind = int(d.get("type") or 0)
        if kind in TRADE_TYPES and int(d.get("position_id") or 0):
            by_pos.setdefault(int(d["position_id"]), []).append((t, d))
        cash.append({"utc": t, "amount": sum(float(d.get(k) or 0.0) for k in ("profit", *COST_KEYS)),
                     "kind": "trade" if kind in TRADE_TYPES else "deposit" if kind in DEPOSIT_TYPES else "charge"})
    legs, incomplete = [], 0
    for pid, items in by_pos.items():
        items.sort(key=lambda x: (x[0], int(x[1].get("ticket") or 0)))
        ins = [x for x in items if int(x[1].get("entry") or 0) == 0]
        outs = [x for x in items if int(x[1].get("entry") or 0) in OUT_ENTRIES]
        if not ins:
            incomplete += 1  # opened before the history window: its entry and costs are unknown
            continue
        vol_in = sum(float(d.get("volume") or 0.0) for _, d in ins)
        vol_out = sum(float(d.get("volume") or 0.0) for _, d in outs)
        closed = bool(outs) and vol_out >= vol_in - EPS
        sums = {k: round(sum(float(d.get(k) or 0.0) for _, d in items), 2) for k in ("profit", *COST_KEYS)}
        robot = any(int(d.get("magic") or 0) == ROBOT_MAGIC for _, d in items)
        legs.append(_leg(key=("p", pid), source="robot" if robot else "manual",
                         side="buy" if int(ins[0][1].get("type") or 0) == 0 else "sell", volume=round(vol_in, 8),
                         open_utc=ins[0][0], close_utc=outs[-1][0] if closed else None, closed=closed,
                         net=round(sum(sums.values()), 2), ticket=pid, **sums))
    return legs, cash, incomplete


def combine(legs: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Legs with the same key -> one trade."""
    groups: dict[tuple[Any, ...], list[Mapping[str, Any]]] = {}
    for leg in legs:
        groups.setdefault(tuple(leg["key"]), []).append(leg)
    out = []
    for key, items in groups.items():
        closed = all(x["closed"] for x in items)
        opens = [x["open_utc"] for x in items if x["open_utc"] is not None]
        closes = [x["close_utc"] for x in items if x["close_utc"] is not None]

        def total(name: str, legs: Sequence[Mapping[str, Any]] = items) -> float | None:
            vals = [x[name] for x in legs]
            return None if any(v is None for v in vals) else round(sum(vals), 2)

        first = items[0]
        out.append({"key": "|".join(str(k) for k in key), "source": first["source"],
                    "preset": next((x["preset"] for x in items if x["preset"]), None),
                    "account": next((x["account"] for x in items if x["account"]), None), "side": first["side"],
                    "parts": len(items), "volume": round(sum(x["volume"] for x in items), 2),
                    "open_utc": min(opens) if opens else None,
                    "close_utc": max(closes) if closed and closes else None,
                    "state": "closed" if closed else "open", "net": round(sum(x["net"] for x in items), 2),
                    "profit": total("profit"), "commission": total("commission"), "swap": total("swap"),
                    "fee": total("fee"), "risk": total("risk")})
    return out


# ------------------------------------------------------------------------------------------------- metrics

def _ratio(a: float, b: float) -> float | None:
    return round(a / b, 4) if b else None


def metrics(trades: Sequence[Mapping[str, Any]], base_balance: float, *, days: Sequence[Mapping[str, Any]] = ()
            ) -> dict[str, Any]:
    """Statistics of CLOSED trades (in closing order). See the module docstring for every definition."""
    rows = sorted(trades, key=lambda t: (t["close_utc"] or t["open_utc"] or dt.datetime.min.replace(tzinfo=UTC)))
    nets = [float(t["net"]) for t in rows]
    wins, losses = [x for x in nets if x > 0], [x for x in nets if x <= 0]
    gp, gl = round(sum(wins), 2), round(sum(losses), 2)
    avg_win = round(gp / len(wins), 2) if wins else None
    avg_loss = round(gl / len(losses), 2) if losses else None
    rs = [float(t["net"]) / float(t["risk"]) for t in rows if t.get("risk")]
    equity, peak, dd_usd, dd_pct = base_balance, base_balance, 0.0, 0.0
    for x in nets:
        equity += x
        peak = max(peak, equity)
        dd_usd = max(dd_usd, peak - equity)
        if peak > 0:
            dd_pct = max(dd_pct, (peak - equity) / peak * 100.0)

    def cost(name: str) -> float | None:
        vals = [t.get(name) for t in rows]
        return None if not rows or any(v is None for v in vals) else round(sum(vals), 2)

    ranked = sorted(days, key=lambda d: (-d["net"], d["key"]))
    worst = sorted(days, key=lambda d: (d["net"], d["key"]))
    return {"trades": len(rows), "wins": len(wins), "losses": len(losses), "win_rate": _ratio(len(wins), len(rows)),
            "net": round(sum(nets), 2), "gross_profit": gp, "gross_loss": gl, "avg_win": avg_win, "avg_loss": avg_loss,
            "avg_rr": round(avg_win / abs(avg_loss), 2) if avg_win is not None and avg_loss else None,
            "avg_r": round(sum(rs) / len(rs), 2) if rs else None,
            "profit_factor": round(gp / abs(gl), 2) if gl < 0 else None,
            "expectancy": round(sum(nets) / len(nets), 2) if nets else None,
            "max_dd_usd": round(dd_usd, 2), "max_dd_pct": round(dd_pct, 2),
            "commission": cost("commission"), "swap": cost("swap"), "fee": cost("fee"),
            "best_day": {"key": ranked[0]["key"], "net": ranked[0]["net"]} if ranked else None,
            "worst_day": {"key": worst[0]["key"], "net": worst[0]["net"]} if worst else None}


def _period_keys(day: dt.date) -> dict[str, str]:
    iso = day.isocalendar()
    return {"days": day.isoformat(), "weeks": f"{iso.year}-W{iso.week:02d}", "months": day.strftime("%Y-%m")}


def _periods(trades: Sequence[Mapping[str, Any]], base: float) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for name in ("days", "weeks", "months"):
        groups: dict[str, list[Mapping[str, Any]]] = {}
        for t in trades:
            groups.setdefault(_period_keys(t["day_date"])[name], []).append(t)
        rows = []
        for key in sorted(groups):
            m = metrics(groups[key], base)
            rows.append({"key": key, **{k: m[k] for k in ("trades", "wins", "losses", "win_rate", "net", "gross_profit",
                                                           "gross_loss", "profit_factor", "max_dd_usd", "commission",
                                                           "swap", "fee")}})
        out[name] = rows
    return out


def _public(t: Mapping[str, Any], window: Window) -> dict[str, Any]:
    out = {k: v for k, v in t.items() if k not in ("day_date", "anchor")}
    for name in ("open_utc", "close_utc"):
        when = t.get(name)
        out[name] = _iso(when)
        out[name.replace("_utc", "_local")] = window.local(when).strftime("%Y-%m-%d %H:%M") if when else None
    return out


def column(trades: Sequence[dict[str, Any]], window: Window, by: By, base: float, *,
           preset: str | None = None, account: str | None = None, sources: Sequence[str] = ()) -> dict[str, Any]:
    """Filter + place the trades of one column, then every statistic of it."""
    kept, opened, excluded = [], [], {"preset": 0, "account": 0, "untimed": 0}
    for t in trades:
        if preset and t.get("preset") != preset:
            excluded["preset"] += 1
            continue
        if account and t.get("account") != account:
            excluded["account"] += 1
            continue
        anchor = t["close_utc"] if by == "exit" and t["state"] == "closed" else t["open_utc"]
        if anchor is None:
            excluded["untimed"] += 1
            continue
        day = window.place(anchor)
        if day is None:
            continue
        item = {**t, "day": day.isoformat(), "day_date": day, "anchor": anchor}
        (kept if t["state"] == "closed" else opened).append(item)
    kept.sort(key=lambda t: (t["close_utc"], t["open_utc"]))
    periods = _periods(kept, base)
    stats = metrics(kept, base, days=periods["days"])
    curve, run = [], 0.0
    for t in kept:
        run += float(t["net"])
        curve.append({"t": _iso(t["close_utc"]), "pnl": round(run, 2), "equity": round(base + run, 2)})
    by_source = {name: metrics([t for t in kept if t["source"] == name], base) for name in sources}
    return {"metrics": stats, **periods, "equity": curve, "base_balance": round(base, 2), "by_source": by_source,
            "trades": [_public(t, window) for t in kept],
            "open": [_public(t, window) for t in sorted(opened, key=lambda t: t["open_utc"])],
            "excluded": excluded}


def balance_curve(cash: Sequence[Mapping[str, Any]], now_balance: float, first: dt.datetime,
                  last: dt.datetime) -> dict[str, Any]:
    """Exact balance over ``[first, last)``: the balance now minus the cash of every later deal (trades, money in /
    out, other charges). Every deal since ``first`` must be in ``cash`` (the history is read up to now)."""
    rows = sorted(cash, key=lambda c: c["utc"])
    start = now_balance - sum(float(c["amount"]) for c in rows if c["utc"] >= first)
    run, points = start, [{"t": _iso(first), "balance": round(start, 2)}]
    deposits = charges = 0.0
    for c in rows:
        if not first <= c["utc"] < last:
            continue
        run += float(c["amount"])
        points.append({"t": _iso(c["utc"]), "balance": round(run, 2)})
        if c["kind"] == "deposit":
            deposits += float(c["amount"])
        elif c["kind"] == "charge":
            charges += float(c["amount"])
    return {"start": round(start, 2), "end": round(run, 2), "points": points, "deposits": round(deposits, 2),
            "other_charges": round(charges, 2)}


# ---------------------------------------------------------------------------------------------- the report

def build_report(data_dir: Path, system: str, window: Window, *, source: Source = "both", by: By = "entry",
                 preset: str | None = None, account: str | None = None, history: dict[str, Any] | None = None,
                 legacy_offset: float | None = None, base_balance: float = 1000.0) -> dict[str, Any]:
    """The whole report (see the module docstring). ``history`` = the console's deal history
    (:func:`alpha_engine.account_history.fetch_deals` result) or None when it was not asked for."""
    from ..account_history import server_model

    notes: list[str] = []
    first, last = window.utc_bounds()
    days = store.live_days(data_dir, system, first.date() - dt.timedelta(days=1), last.date() + dt.timedelta(days=1))
    tracking = store.read_tracking(data_dir, system)
    rows: list[dict[str, Any]] = []
    for d in days:
        rows.extend(reversed(store.day_suggestions(data_dir, system, d, tracking=tracking)))
    presets = sorted({str(r["preset"]) for r in rows if r.get("preset")})
    out: dict[str, Any] = {"from": window.start.isoformat(), "to": window.end.isoformat(), "tz": window.zone_name,
                           "time_from": f"{window.t_from // 60:02d}:{window.t_from % 60:02d}",
                           "time_to": f"{window.t_to // 60:02d}:{window.t_to % 60:02d}",
                           "all_day": window.all_day, "crosses_midnight": window.crosses_midnight, "by": by,
                           "source": source, "preset": preset, "account": account, "presets": presets,
                           "virtual": None, "real": None}

    if source in ("virtual", "both"):
        legs, unfilled = virtual_legs(rows)
        col = column(combine(legs), window, by, base_balance, preset=preset)
        col.update(unfilled_orders=unfilled, costs_split=False)
        out["virtual"] = col

    robot, accounts = journal_robot_legs(data_dir, system, days, rows)
    deals_ok = bool(history and history.get("ok"))
    hist_acc = (history or {}).get("account") or {}
    if deals_ok and hist_acc.get("login_masked"):
        accounts[hist_acc["login_masked"]] = {k: hist_acc.get(k) for k in ("company", "login_masked", "trade_mode")}
    out["accounts"] = sorted(accounts.values(), key=lambda a: str(a.get("login_masked")))
    out["history"] = {"asked": history is not None, "ok": deals_ok,
                      "error_fa": None if deals_ok or history is None else history.get("error_fa"),
                      "offset_source": None, "account": {k: hist_acc.get(k) for k in
                                                         ("company", "server", "login_masked", "trade_mode", "currency")}
                      if deals_ok else None}

    if source in ("real", "both"):
        real_legs: list[dict[str, Any]] = []
        manual_source, incomplete = "none", 0
        cash: list[dict[str, Any]] = []
        positions: list[dict[str, Any]] = []
        if deals_ok:
            model, how = server_model(data_dir, hist_acc.get("server"), legacy_offset,
                                      history.get("live_offset_hours"), bool(history.get("live_offset_trusted")))
            out["history"]["offset_source"] = how
            if model is None:
                deals_ok = False
                notes.append("ساعت سرور بروکر معلوم نیست؛ تاریخچه کنسول استفاده نشد (وقتی بازار باز است دوباره بخوانید).")
            else:
                if how == "live":
                    notes.append("اختلاف ساعت سرور از قیمت لحظه‌ای خوانده شد؛ اگر بازه از تغییر ساعت تابستانی بروکر "
                                 "رد شود، زمان بخشی از معاملات تا یک ساعت جابه‌جاست.")
                positions, cash, incomplete = deal_positions(history.get("deals") or [],
                                                             lambda s: model.server_to_utc(s).tolist())
        if deals_ok:
            login = hist_acc.get("login_masked")
            by_ticket = {p["ticket"]: p for p in positions if p["source"] == "robot"}
            used: set[int] = set()
            for leg in robot:
                pos = by_ticket.get(leg.get("ticket")) if leg.get("account") == login else None
                if pos is not None:
                    used.add(pos["ticket"])
                    real_legs.append({**pos, "key": leg["key"], "preset": leg["preset"], "account": login,
                                 "risk": leg["risk"]})
                else:
                    real_legs.append(leg)
            for p in positions:
                if p["source"] == "robot" and p["ticket"] not in used:
                    real_legs.append({**p, "account": login})
                elif p["source"] == "manual":
                    real_legs.append({**p, "account": login})
            manual_source = "mt5"
            if incomplete:
                notes.append(f"{incomplete} پوزیشن پیش از شروع تاریخچه باز شده بود و حساب نشد.")
        else:
            real_legs.extend(robot)
            real_legs.extend(tracking_legs(rows))
            manual_source = "tracking"
            if history is not None and history.get("error_fa"):
                notes.append(f"تاریخچه کنسول خوانده نشد ({history['error_fa']})؛ معاملات دستی از ثبت‌های خودتان آمد.")
        trades = combine(real_legs)
        base = base_balance
        bal = None
        if deals_ok and (not account or account == hist_acc.get("login_masked")):
            bal = balance_curve(cash, float(hist_acc.get("balance") or 0.0), first, last)
            base = bal["start"]
            bal.update(equity_now=_num(hist_acc.get("equity")),
                       floating_now=round(float(hist_acc.get("equity") or 0.0) - float(hist_acc.get("balance") or 0.0),
                                          2), read_utc=history.get("read_utc"))
        col = column(trades, window, by, base, preset=preset, account=account, sources=("robot", "manual"))
        col.update(manual_source=manual_source, balance=bal, costs_split=deals_ok)
        if preset and col["excluded"]["preset"]:
            notes.append("با فیلتر پریست، معاملات دستی (که پریست ندارند) کنار گذاشته شدند.")
        out["real"] = col
    if out["virtual"] is not None:
        notes.append("نتیجه مجازی فقط سود و زیان خالص دارد (اسپرد و کمیسیون در آن حساب شده، ولی جدا نیست).")
    out["notes_fa"] = notes
    if is_dev_mode():
        logger.debug("report %s..%s %s %s-%s by=%s source=%s preset=%s account=%s: virtual=%s real=%s history=%s",
                     window.start, window.end, window.zone_name, out["time_from"], out["time_to"], by, source, preset,
                     account, (out["virtual"] or {}).get("metrics", {}).get("trades"),
                     (out["real"] or {}).get("metrics", {}).get("trades"), out["history"]["ok"])
    return out


def export_csv(report: Mapping[str, Any]) -> bytes:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(CSV_COLUMNS), extrasaction="ignore", lineterminator="\r\n")
    writer.writeheader()
    for name in ("virtual", "real"):
        col = report.get(name)
        if not col:
            continue
        for t in [*col["trades"], *col["open"]]:
            writer.writerow({c: ("" if t.get(c) is None else t.get(c)) for c in CSV_COLUMNS} | {"column": name})
    return ("﻿" + buf.getvalue()).encode("utf-8")


__all__ = ["CSV_COLUMNS", "ReportError", "Window", "balance_curve", "build_report", "column", "combine", "deal_positions",
           "export_csv", "journal_robot_legs", "metrics", "signal_key", "tracking_legs", "virtual_legs"]
