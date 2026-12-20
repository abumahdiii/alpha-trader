"""Read-back of the real orders of permitted live sessions (roadmap E6): ``live/<day>/real-<session>.jsonl``.

The file is written by :class:`~alpha_engine.trade_bridge.TradeBridge`, one JSON object per line: ``session`` (the
account type, masked login), ``request`` + ``answer`` (what was sent), ``skipped`` (a signal that was not sent, and why),
``trade`` (entry, exit and net P&L of one position, read from the broker's own deal history; the last row wins) and
``finished``. Nothing here talks to a terminal.

Slippage is in USD of price, positive = worse for us: entry = fill against the quote the order was sent on (market
orders only); exit = the stop-loss level against the real exit, only when the broker closed at the stop-loss.
Example, a buy: quote 4000.20, filled 4000.28, SL 3995.00, closed at 3994.90 -> entry 0.08, exit 0.10.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

EPS = 1e-9
ACCOUNT_KEYS = ("company", "login_masked", "trade_mode")
REASONS_FA = {"sl": "حد ضرر", "tp": "حد سود", "robot": "ربات بست", "manual": "دستی بسته شد", "stop_out": "کمبود مارجین"}
# an order whose request ended like this may still be in the account
UNCLEAR = frozenset({"timeout", "dead", "unknown", "internal"})


def real_path(folder: Path, session_id: str) -> Path:
    return folder / f"real-{session_id}.jsonl"


def _rows(path: Path) -> Iterable[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:  # a half-written last line
            continue
        if isinstance(row, dict):
            yield row


def _blank(order_id: str) -> dict[str, Any]:
    return {"order_id": order_id, "token": None, "ticket": None, "state": "unknown", "side": None, "volume": None,
            "asked": None, "entry": None, "sl": None, "tp": None, "exit": None, "pnl": None, "reason": None,
            "opened_utc": None, "closed_utc": None, "why_fa": None, "entry_slip": None, "exit_slip": None}


def read_real(path: Path) -> dict[str, Any] | None:
    """One session: ``{account, orders: {order id: ...}, events, finished}``; ``None`` without a file.

    ``state``: ``pending`` (limit waiting), ``open``, ``closed``, ``unfilled`` (limit withdrawn), ``not_sent``,
    ``unknown`` (the answer was lost)."""
    if not path.is_file():
        return None
    account: dict[str, Any] = {}
    orders: dict[str, dict[str, Any]] = {}
    events: list[dict[str, Any]] = []
    finished = False

    def say(row: Mapping[str, Any], order_id: str, text: str) -> None:
        events.append({"event": "trade", "time_utc": row.get("utc"), "order_id": order_id, "message_fa": text})

    for row in _rows(path):
        if "session" in row:
            account = {k: row["session"].get(k) for k in ACCOUNT_KEYS}
        elif "finished" in row:
            finished = bool(row["finished"])
        elif "skipped" in row:
            rec = orders.setdefault(row["skipped"], _blank(row["skipped"]))
            rec["why_fa"] = row.get("why")
            if rec["token"] is None:
                rec["state"] = "not_sent"
            say(row, rec["order_id"], f"معامله نشد: {rec['why_fa']}")
        elif "trade" in row:
            t = row["trade"]
            rec = orders.setdefault(t["order_id"], _blank(t["order_id"]))
            was = rec["state"]
            rec.update({k: t.get(k) for k in ("token", "ticket", "side", "volume", "entry", "exit", "pnl", "reason",
                                              "opened_utc", "closed_utc")})
            rec["state"] = "closed" if t.get("closed") else "open"
            if rec["state"] == "closed" and was != "closed":
                say(row, rec["order_id"], f"پوزیشن واقعی بسته شد: {_signed(rec['pnl'])} $"
                    f" ({REASONS_FA.get(rec['reason'] or '', 'نامعلوم')})\nورود {rec['entry']:g}، خروج {rec['exit']:g}،"
                    f" حجم {rec['volume']:g}")
        elif "request" in row:
            req, answer = row["request"], row.get("answer") or {}
            order_id = req.get("order_id")
            if order_id is None:
                continue
            rec = orders.setdefault(order_id, _blank(order_id))
            if req["op"] == "open":
                rec["side"] = req.get("side")
                if answer.get("ok"):
                    filled = answer.get("state") == "filled"
                    rec.update(token=req["token"], ticket=answer["ticket"], state="open" if filled else "pending",
                               volume=answer["volume"], entry=answer["price"], sl=answer.get("sl"), tp=answer.get("tp"),
                               asked=answer.get("asked") if filled else None)
                    say(row, order_id, f"{'پوزیشن واقعی باز شد' if filled else 'سفارش Limit واقعی گذاشته شد'}:"
                        f" {str(rec['side']).capitalize()} {rec['volume']:g} لات\nقیمت {rec['entry']:g}، SL {rec['sl']:g}")
                elif answer.get("error") in UNCLEAR:
                    rec.update(token=req["token"], volume=req.get("volume"))
            elif answer.get("ok"):
                if answer.get("state") == "moved":
                    rec.update(sl=answer.get("sl"), tp=answer.get("tp"))
                    say(row, order_id, f"حد ضرر واقعی جابه‌جا شد: SL {rec['sl']:g}")
                elif answer.get("removed") and not answer.get("closed") and rec["state"] == "pending":
                    rec["state"] = "unfilled"
                    say(row, order_id, "سفارش Limit واقعی بدون پر شدن حذف شد")
    for rec in orders.values():
        if finished and rec["state"] == "pending":  # withdrawn at the end, or dropped by the broker
            rec["state"] = "unfilled"
        elif finished and rec["state"] == "unknown":  # the history does not know it: it never arrived
            rec["state"] = "not_sent"
        sign = 1 if rec["side"] == "buy" else -1
        if rec["asked"] is not None and rec["entry"] is not None:
            rec["entry_slip"] = round((rec["entry"] - rec["asked"]) * sign, 3)
        if rec["state"] == "closed" and rec["reason"] == "sl" and rec["sl"] and rec["exit"] is not None:
            rec["exit_slip"] = round((rec["sl"] - rec["exit"]) * sign, 3)
    return {"account": account, "orders": orders, "events": events, "finished": finished}


def _signed(value: float | None) -> str:
    return "-" if value is None else f"{value:+.2f}"


def totals(orders: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Real positions in numbers. ``lots`` = opened volume; P&L = closed positions, all broker costs included."""
    rows = list(orders)
    closed = [r for r in rows if r["state"] == "closed"]
    pnl = [float(r["pnl"] or 0.0) for r in closed]

    def mean(key: str) -> float | None:
        values = [r[key] for r in rows if r[key] is not None]
        return round(sum(values) / len(values), 3) if values else None

    return {"trades": len(closed), "open": sum(r["state"] == "open" for r in rows),
            "wins": sum(x > 0 for x in pnl), "losses": sum(x <= 0 for x in pnl),
            "lots": round(sum(float(r["volume"] or 0.0) for r in rows if r["state"] in ("open", "closed")), 2),
            "pnl": round(sum(pnl), 2), "not_sent": sum(r["state"] == "not_sent" for r in rows),
            "unclear": sum(r["state"] == "unknown" for r in rows),
            "entry_slip": mean("entry_slip"), "exit_slip": mean("exit_slip")}


__all__ = ["ACCOUNT_KEYS", "REASONS_FA", "UNCLEAR", "read_real", "real_path", "totals"]
