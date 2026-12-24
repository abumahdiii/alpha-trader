"""Real orders of a permitted live session (roadmap E5), parent side: signals in, requests to the executor out.

:class:`TradeBridge` receives what the live session just produced (new orders, fills, exits, moved levels) and tells
the executor process (:mod:`alpha_engine.trade_executor`) what to do. This module has no access to a terminal.

* a new order is sent AT ONCE (the virtual fill is only known one minute later);
* ``Modified`` moves the SL/TP of the real position (R-step trail, break-even, price/ATR trail: all automatic);
* ``PartialClosed`` (P12) closes the same SHARE of the real position: the executor is told the volume to KEEP
  (real opened volume x virtual remaining / virtual volume), so a request repeated after a lost answer closes nothing
  twice; ``Cancelled`` / ``Expired`` / ``Exited`` leave nothing of that
  order in the account (a limit is withdrawn, an open position closed). A real position that already closed at its own
  SL/TP is simply gone: later events of it are ignored;
* not sent: an order that is already over in the same batch (data outage), one that is too old, one whose price ran
  away since the decision, or one made after an account-discipline limit (P10, ``hold``: no NEW position for the rest
  of that period; the open ones keep their SL/TP and automatic management). Such a signal stays virtual and the page
  says why;
* a move or a close that fails is tried again at every poll (the broker holds the SL meanwhile); opening is never
  repeated;
* :meth:`finish` (session end, instant stop) withdraws all limits and closes all positions of the program. If this
  process dies, the executor does the same by itself.

Everything sent and answered is written to ``live/<day>/real-<session>.jsonl`` (no full login, no server name), together
with the result of every real position, read from the broker's deal history (roadmap E6, read back by
:mod:`alpha_engine.real_journal`). What the broker closed while this program was gone is added at the next start on the
same account.
"""

from __future__ import annotations

import hashlib
import json
import queue
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from .logging_setup import get_logger, is_dev_mode
from .real_journal import ACCOUNT_KEYS, REASONS_FA, UNCLEAR, read_real, real_path
from .systems.orders import Cancelled, Exited, Expired, Modified, PartialClosed, PlaceOrder, side_sign

logger = get_logger(__name__)

WORKER_FLAG = "--trade-worker"
REPLY_TIMEOUT_S = 25.0
MAX_AGE_MARKET_S, MAX_AGE_LIMIT_S = 75.0, 900.0  # the decision poll comes 5 s after the bar, retries at 20 and 60 s
MAX_RUNAWAY_R = 0.35  # price already moved this far (of the SL distance) in the trade's direction: entry is gone
MAX_RESTARTS = 3


class TradeError(RuntimeError):
    def __init__(self, message_fa: str) -> None:
        super().__init__(message_fa)
        self.message_fa = message_fa


def worker_argv(console: str) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, WORKER_FLAG, console]
    return [sys.executable, "-m", "alpha_engine", WORKER_FLAG, console]


class WorkerLink:
    """The executor process: one JSON line per request and answer."""

    def __init__(self, console: str) -> None:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        # own group and no console: closing the program's window ends our stdin, and the executor can still clean up
        self._proc = subprocess.Popen(worker_argv(console), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, cwd=str(Path(__file__).resolve().parents[1]),
                                      creationflags=flags, text=True, encoding="utf-8")
        self._replies: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._next = 0
        threading.Thread(target=self._read, name="trade-worker-reader", daemon=True).start()
        first = self._wait(0, REPLY_TIMEOUT_S)
        if not first.get("ok"):
            self.close(0.0)
            raise TradeError(str(first.get("error_fa") or "اجرای سفارش شروع نشد."))

    def _read(self) -> None:
        assert self._proc.stdout is not None
        try:
            for line in self._proc.stdout:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    self._replies.put(row)
        except (OSError, ValueError):
            pass
        self._replies.put(None)

    def _wait(self, wanted: int, timeout: float) -> dict[str, Any]:
        deadline = pd.Timestamp.now() + pd.Timedelta(seconds=timeout)
        while True:
            left = (deadline - pd.Timestamp.now()).total_seconds()
            try:
                row = self._replies.get(timeout=max(0.0, left))
            except queue.Empty:
                return {"ok": False, "error": "timeout", "error_fa": "اجرای سفارش پاسخ نداد.", "retry": True}
            if row is None:
                self._replies.put(None)
                return {"ok": False, "error": "dead", "error_fa": "پروسس اجرای سفارش بسته شده است.", "retry": True}
            if row.get("id") == wanted:  # an answer that came after its timeout is dropped here
                return row

    @property
    def alive(self) -> bool:
        return self._proc.poll() is None

    def request(self, payload: dict[str, Any], timeout: float = REPLY_TIMEOUT_S) -> dict[str, Any]:
        self._next += 1
        assert self._proc.stdin is not None
        try:
            self._proc.stdin.write(json.dumps({**payload, "id": self._next}) + "\n")
            self._proc.stdin.flush()
        except (OSError, ValueError):
            return {"ok": False, "error": "dead", "error_fa": "پروسس اجرای سفارش بسته شده است.", "retry": True}
        return self._wait(self._next, timeout)

    def close(self, timeout: float = 5.0, *, clean: bool = True) -> None:
        """``clean`` = nothing is open any more; else the executor keeps trying to close everything by itself."""
        assert self._proc.stdin is not None
        try:
            if clean:
                self._proc.stdin.write('{"op": "bye"}\n')
                self._proc.stdin.flush()
            self._proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            self._proc.wait(timeout)
        except subprocess.TimeoutExpired:
            pass


class TradeBridge:
    """Real side of one session. Thread-safe: the session thread trades, the page may stop it."""

    def __init__(self, permission: dict[str, Any], *, symbol: str, contract_size: float, max_risk_pct: float,
                 link: Callable[[str], Any] = WorkerLink, report: Callable[[str, str, bool], None] | None = None,
                 clock: Callable[[], pd.Timestamp] = lambda: pd.Timestamp.now(tz="UTC"),
                 hold: Callable[[], str | None] | None = None) -> None:
        self._permission = permission
        self._symbol = symbol.split(".")[0]  # the app's name (XAUUSD.x) without suffix; the executor finds the console's
        self._contract_size, self._max_risk_pct = float(contract_size), float(max_risk_pct)
        self._make_link = link
        self._report = report or (lambda title, body, alarm: None)
        self._clock = clock
        self._hold = hold  # account discipline (P10): a reason = open nothing new now
        self._lock = threading.RLock()
        self._link: Any = None
        self._restarts = 0
        self._session = ""
        self._journal: Path | None = None
        self._fresh_bid: Callable[[], float | None] = lambda: None
        self._base_deal = 0
        self._orders: dict[str, dict[str, Any]] = {}  # order id -> token, ticket, shift, side, state
        self._todo: dict[str, dict[str, Any]] = {}  # order id -> the move/close that still has to succeed
        self._partials: dict[str, float] = {}  # order id -> real volume to KEEP after a virtual partial close (P12)
        self._wanted: dict[str, tuple[str, int | None]] = {}  # sent: token -> (order id, ticket), until it is closed
        self._trades: dict[str, dict[str, Any]] = {}  # order id -> last written result row
        self._alarms: set[str] = set()
        self._status: dict[str, Any] = {}
        self._counts = {"sent": 0, "failed": 0, "skipped": 0}
        self._last_error: str | None = None
        self._closing = False
        self.finished = False
        self.left_open = False

    # ------------------------------------------------------------------------------------ lifecycle
    def _hello(self, adopt: bool) -> dict[str, Any]:
        self._link = self._make_link(self._permission["console"])
        return self._request({"op": "hello", "account_key": self._permission["account_key"],
                              "trade_mode": self._permission["account"]["trade_mode"], "symbol": self._symbol,
                              "max_risk_pct": self._max_risk_pct, "adopt": adopt, "base_deal": self._base_deal})

    def connect(self) -> float:
        """Start the executor for the allowed account; returns the account's real equity."""
        with self._lock:
            try:
                answer = self._hello(False)
            except TradeError:
                self.finished = True
                raise
            if answer.get("ok") and abs(float(answer["contract_size"]) - self._contract_size) > 1e-9:
                answer = {"ok": False, "error_fa": "اندازه قرارداد نماد در کنسول معامله با داده سیگنال فرق دارد."}
            if not answer.get("ok"):
                self.finished = True
                self._link.close(2.0)
                raise TradeError(str(answer.get("error_fa")))
            self._base_deal = int(answer.get("base_deal") or 0)
            if answer.get("leftovers_closed"):
                self._say("باقی‌مانده اجرای قبلی بسته شد", f"{answer['leftovers_closed']} سفارش یا پوزیشن", True)
            return float(answer["equity"])

    def attach(self, session_id: str, journal_dir: Path, fresh_bid: Callable[[], float | None] | None = None) -> None:
        if fresh_bid is not None:
            self._fresh_bid = fresh_bid
        journal = real_path(journal_dir, session_id)
        if journal == self._journal:
            return
        self._session, self._journal = session_id, journal
        with self._lock:
            self._write({"session": self._account()})
            try:
                self._recover(journal_dir)
            except Exception:  # only old journal rows are at stake: never a reason not to trade
                logger.exception("trade bridge: recovery of earlier results failed")

    def _account(self) -> dict[str, Any]:
        return {k: self._permission["account"].get(k) for k in ACCOUNT_KEYS}

    def _recover(self, journal_dir: Path) -> None:
        """Results of earlier sessions of this account that ended without us (crash, power cut): :meth:`connect` has
        closed the leftovers by now, so the broker's history is final."""
        files = [p for p in journal_dir.parent.glob("????-??-??/real-*.jsonl") if p != self._journal]
        for path in sorted(files, key=lambda p: (p.parent.name, p.name))[-10:]:
            old = read_real(path)
            if old is None or old["finished"] or old["account"] != self._account():
                continue
            wanted = {r["token"]: (oid, r["ticket"]) for oid, r in old["orders"].items()
                      if r["token"] and r["state"] in ("open", "pending", "unknown")}
            rows = self._results(wanted) if wanted else []
            if rows is None:
                continue
            with path.open("a", encoding="utf-8") as fh:
                fh.write("\n")  # the crash may have cut the last line
            for row in rows:
                self._write({"trade": row}, path)
            if all(row["closed"] for row in rows):
                self._write({"finished": True, "recovered": True}, path)

    def finish(self, reason_fa: str) -> bool:
        """Withdraw all limits, close all positions, end the executor. True = nothing is left open."""
        self._closing = True  # seen by a batch that is running in the other thread: it opens nothing more
        with self._lock:
            if self.finished:
                return not self.left_open
            answer: dict[str, Any] = {}
            for _ in range(3):
                answer = self._request({"op": "flatten"}, timeout=60.0)
                if answer.get("ok") and not answer.get("failed"):
                    break
            clean = bool(answer.get("ok")) and not answer.get("failed")
            self._refresh()
            for attempt in range(4):  # the closing deals may reach the history a moment later
                if attempt:
                    time.sleep(0.5)
                self._sync()
                if not clean or all(t["closed"] for t in self._trades.values()):
                    break
            # an open row left here is completed by the next start on this account
            self._write({"finished": clean and all(t["closed"] for t in self._trades.values())})
            self.finished, self.left_open = True, not clean
            self._todo.clear()
            self._link.close(5.0, clean=clean)
            if clean:
                self._say("معامله واقعی تمام شد", f"{reason_fa} {answer.get('closed', 0)} سفارش یا پوزیشن بسته شد.", False)
            else:
                self._say("پوزیشن‌ها بسته نشدند!", "همین حالا کنسول معامله را باز کنید و پوزیشن‌ها را دستی ببندید. "
                          + str(answer.get("error_fa") or ""), True)
            return clean

    # ------------------------------------------------------------------------------------- requests
    def _request(self, payload: dict[str, Any], timeout: float = REPLY_TIMEOUT_S) -> dict[str, Any]:
        if payload["op"] != "hello" and not self._link.alive and self._restarts < MAX_RESTARTS:
            self._restarts += 1  # the executor died: a new one adopts our positions by their tokens
            try:
                answer = self._hello(True)
            except TradeError as exc:
                answer = {"ok": False, "error": "dead", "error_fa": exc.message_fa, "retry": True}
            if not answer.get("ok"):
                return {**answer, "retry": True}
        answer = self._link.request(payload, timeout)
        public = {k: v for k, v in payload.items() if k != "account_key"}
        self._write({"request": public, "answer": answer} if payload["op"] not in ("status", "trades") else None)
        if is_dev_mode():
            logger.debug("trade bridge: %s -> %s", public, answer)
        return answer

    def _write(self, row: dict[str, Any] | None, path: Path | None = None) -> None:
        path = path or self._journal
        if row is None or path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), **row},
                                    ensure_ascii=False) + "\n")
        except OSError:
            logger.warning("trade bridge: journal not written")

    def _say(self, title: str, body: str, alarm: bool) -> None:
        if alarm:
            self._last_error = f"{title}: {body}"
        try:
            self._report(title, body, alarm)
        except Exception:
            logger.warning("trade bridge: report failed")

    # --------------------------------------------------------------------------------------- session
    def on_batch(self, items: Sequence[tuple[Any, ...]], *, levels: Callable[[PlaceOrder, float], tuple[Any, Any]],
                 ref_price: Callable[[pd.Timestamp], float | None],
                 quote: tuple[float | None, pd.Timestamp | None]) -> None:
        """New orders and events of one poll, in time order."""
        with self._lock:
            if self.finished:
                return
            over = {i[1].order_id for i in items if i[0] == "event" and isinstance(i[1], (Exited, Cancelled, Expired))}
            for item in items:
                if self._closing:
                    return
                try:
                    if item[0] == "placed":
                        self._open(item[1], item[2], over, levels, ref_price, quote)
                    else:
                        self._event(item[1])
                except Exception as exc:  # one bad signal must not lose the exits that follow it
                    logger.exception("trade bridge: item failed")
                    self._say("خطا در اجرای سیگنال", type(exc).__name__, True)
            self._retry()
            self._refresh()
            self._sync()

    def _skip(self, order: PlaceOrder, why_fa: str, *, alarm: bool = False, failed: bool = False) -> None:
        self._counts["failed" if failed else "skipped"] += 1
        self._write({"skipped": order.order_id, "why": why_fa})
        self._say(f"معامله نشد: {order.side.capitalize()} {order.order_id}", why_fa, alarm)

    def _open(self, order: PlaceOrder, placed_at: pd.Timestamp, over: set[str], levels: Any, ref_price: Any,
              quote: tuple[float | None, pd.Timestamp | None]) -> None:
        if order.order_id in over:
            return self._skip(order, "سیگنال پیش از رسیدن داده تمام شده بود.")
        held = self._held()
        if held:
            return self._skip(order, held)
        now = quote[1] if quote[1] is not None else self._clock()
        limit_s = MAX_AGE_MARKET_S if order.kind == "MARKET" else MAX_AGE_LIMIT_S
        age = (now - placed_at).total_seconds()
        if age > limit_s:
            return self._skip(order, f"سیگنال {age:.0f} ثانیه دیر رسید.", alarm=True, failed=True)
        try:
            bid = self._fresh_bid() or quote[0]
        except Exception:  # data terminal just went away: the snapshot's price is seconds old
            bid = quote[0]
        if bid is None:
            return self._skip(order, "قیمت لحظه‌ای داده در دسترس نبود.", alarm=True, failed=True)
        bid = float(bid)
        sl, tp = levels(order, bid)
        if order.kind == "MARKET" and sl is not None:
            ref = ref_price(placed_at)
            run = 0.0 if ref is None else (bid - ref) * side_sign(order.side)
            if ref is not None and run > MAX_RUNAWAY_R * abs(ref - sl):
                return self._skip(order, f"قیمت از لحظه سیگنال {run:.2f}$ جلو رفته است.", failed=True)
        token = "aw" + hashlib.sha256(f"{self._session}|{order.order_id}".encode()).hexdigest()[:10]
        rec = {"token": token, "ticket": None, "shift": 0.0, "side": order.side, "state": "unknown",
               "virtual": float(order.volume), "real": None}
        self._orders[order.order_id] = rec  # known before it is sent: a lost answer is cleaned up by its token
        answer = self._request({"op": "open", "token": token, "order_id": order.order_id, "kind": order.kind,
                                "side": order.side, "volume": order.volume, "price": order.price, "sl": sl, "tp": tp,
                                "data_bid": bid, "contract_size": self._contract_size})
        if not answer.get("ok"):
            if answer.get("error") in UNCLEAR:
                self._wanted[token] = (order.order_id, None)
                # it may or may not be in the account: the position of this signal is not managed blindly, remove it
                self._todo[order.order_id] = {"op": "flat"}
            else:
                self._orders.pop(order.order_id)
            return self._skip(order, str(answer.get("error_fa")), alarm=True, failed=True)
        self._wanted[token] = (order.order_id, answer["ticket"])
        rec.update(ticket=answer["ticket"], shift=answer["shift"], state=answer["state"],
                   real=float(answer.get("volume") or order.volume))
        self._counts["sent"] += 1
        what = "سفارش Limit گذاشته شد" if answer["state"] == "placed" else "پوزیشن باز شد"
        tp_text = f"، TP {answer['tp']:g}" if answer.get("tp") else ""
        self._say(f"{what}: {order.side.capitalize()} {answer['volume']:g} لات",
                  f"قیمت {answer['price']:g}، SL {answer['sl']:g}{tp_text}", False)

    def _held(self) -> str | None:
        """Account discipline: a reason when no new position may be opened; a failing check holds too (safe side)."""
        if self._hold is None:
            return None
        try:
            return self._hold()
        except Exception:
            logger.exception("trade bridge: discipline check failed")
            return "بررسی حدهای انضباط حساب ممکن نشد؛ پوزیشن تازه باز نشد."

    def _event(self, event: Any) -> None:
        if event.order_id not in self._orders:
            return
        if isinstance(event, (Exited, Cancelled, Expired)):
            self._todo[event.order_id] = {"op": "flat"}
            self._partials.pop(event.order_id, None)
        elif isinstance(event, PartialClosed):
            if self._todo.get(event.order_id, {}).get("op") == "flat":
                return
            rec = self._orders[event.order_id]
            real = float(rec.get("real") or rec.get("virtual") or 0.0)
            virtual = float(rec.get("virtual") or 0.0)
            if real > 0 and virtual > 0:
                self._partials[event.order_id] = round(real * float(event.remaining) / virtual, 8)
        elif isinstance(event, Modified) and self._todo.get(event.order_id, {}).get("op") != "flat":
            self._todo[event.order_id] = {"op": "modify", "sl": event.sl, "tp": event.tp}

    def _retry(self) -> None:
        """Carry out every partial close, move and close that is due; what fails stays for the next poll."""
        for order_id, keep in list(self._partials.items()):
            rec = self._orders.get(order_id)
            if rec is None or self._todo.get(order_id, {}).get("op") == "flat":
                self._partials.pop(order_id, None)
                continue
            answer = self._request({"op": "partial", "order_id": order_id, "token": rec["token"],
                                    "ticket": rec["ticket"], "keep": keep})
            if not answer.get("ok"):
                if not answer.get("retry", True):
                    self._partials.pop(order_id, None)  # refused for good (e.g. the rest would be below the minimum)
                if f"{order_id}partial" not in self._alarms:
                    self._alarms.add(f"{order_id}partial")
                    self._say("بستن بخشی انجام نشد", f"{order_id}: {answer.get('error_fa')}", True)
                continue
            del self._partials[order_id]
            if answer.get("state") == "partial":
                rec["real"] = float(answer.get("volume") or keep)
                self._say(f"بخشی از پوزیشن بسته شد: {rec['side'].capitalize()} {answer.get('closed_volume', 0):g} لات",
                          f"قیمت {answer.get('price', 0):g}؛ {answer.get('volume', keep):g} لات باز ماند", False)
        for order_id, job in list(self._todo.items()):
            rec = self._orders[order_id]
            answer = self._request({**job, "order_id": order_id, "token": rec["token"], "ticket": rec["ticket"],
                                    "shift": rec["shift"]})
            if not answer.get("ok"):
                if f"{order_id}{job['op']}" not in self._alarms:  # said once, tried at every poll
                    self._alarms.add(f"{order_id}{job['op']}")
                    self._say("بستن پوزیشن انجام نشد" if job["op"] == "flat" else "جابه‌جایی حد ضرر انجام نشد",
                              f"{order_id}: {answer.get('error_fa')}", True)
                continue
            del self._todo[order_id]
            state = answer.get("state")
            if state == "moved":
                tp_text = f"، TP {answer['tp']:g}" if answer.get("tp") else ""
                self._say(f"حد ضرر جابه‌جا شد: {rec['side'].capitalize()}", f"SL {answer['sl']:g}{tp_text}", False)
            elif job["op"] == "flat" or state in ("gone", "closed", "missed"):
                self._orders.pop(order_id)
                if state == "missed":
                    self._say("Limit حذف شد", "قیمت بدون پر شدن سفارش واقعی حرکت کرد.", False)
                elif answer.get("closed") or state == "closed":
                    self._say(f"پوزیشن بسته شد: {rec['side'].capitalize()}", f"قیمت {answer['price']:g}", False)
                elif answer.get("removed"):
                    self._say("سفارش Limit حذف شد", order_id, False)

    def _refresh(self) -> None:
        answer = self._request({"op": "status"})
        if answer.get("ok"):
            self._status = {k: v for k, v in answer.items() if k not in ("id", "ok")}
            self._status["utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self._status["error_fa"] = None
            self._alarms.discard("status")
            return
        self._status["error_fa"] = answer.get("error_fa")
        if "status" not in self._alarms:
            self._alarms.add("status")
            self._say("وضعیت حساب معامله خوانده نشد", str(answer.get("error_fa")), True)

    def _results(self, wanted: dict[str, tuple[str, int | None]]) -> list[dict[str, Any]] | None:
        answer = self._request({"op": "trades", "wanted": {token: ticket for token, (_, ticket) in wanted.items()}})
        if not answer.get("ok"):
            return None  # asked again at the next poll
        return [{"order_id": wanted[t["token"]][0], **t} for t in answer["trades"]]

    def _sync(self) -> None:
        """Journal the results; a failure here must never stop the trading or the closing around it."""
        try:
            self._write_results()
        except Exception:
            logger.exception("trade bridge: reading the real results failed")

    def _write_results(self) -> None:
        """Write what the broker's history says about our positions, whenever it changed."""
        if not self._wanted:
            return
        for row in self._results(self._wanted) or ():
            if self._trades.get(row["order_id"]) == row:
                continue
            self._trades[row["order_id"]] = row
            self._write({"trade": row})
            if row["closed"]:
                self._wanted.pop(row["token"])
                self._say(f"نتیجه واقعی: {row['side'].capitalize()} {row['pnl']:+.2f} $",
                          f"{REASONS_FA.get(row['reason'] or '', 'بسته شد')}، ورود {row['entry']:g}، خروج {row['exit']:g}", False)

    def view(self) -> dict[str, Any]:
        """For the page (last known state; never waits for the executor)."""
        status = dict(self._status)
        return {**{k: status.get(k) for k in ("equity", "balance", "currency", "floating", "open_risk", "lots_total",
                                              "lots_session", "closed_pnl_session", "utc", "error_fa")},
                "positions": [{k: v for k, v in p.items() if k != "token"} for p in status.get("positions", [])],
                "pending": [{k: v for k, v in p.items() if k != "token"} for p in status.get("pending", [])],
                **self._counts, "waiting": len(self._todo), "last_error": self._last_error, "finished": self.finished,
                "left_open": self.left_open}


__all__ = ["TradeBridge", "TradeError", "WorkerLink"]
