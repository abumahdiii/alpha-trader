"""The order executor (roadmap E5): the ONE module of the engine that talks to the trading functions of MetaTrader 5.

It runs as a child process (``python -m alpha_engine --trade-worker PATH``) attached to the session's console (the ONE
console of prices, signals and orders, section 1.3), because the ``MetaTrader5`` package is one global connection per
process and the session process holds its own connection for the prices. The parent (:mod:`alpha_engine.trade_bridge`)
sends one JSON request per line on stdin; one JSON answer per request goes to stdout.

Safety (``.claude/rules/03_trading_safety.md`` section 1.3: any broker and account the user allowed), all checked HERE
before every order, whatever the parent asked for:

* the console runs already (this process never starts it), and its account is the one the user allowed (hash of
  server + login, same type, a known type), a hedging account, with algo trading on;
* a stop-loss on the right side of the price, the contract size the signal was sized for, a volume inside the symbol's
  limits, the total open risk inside the cap, at most ``MAX_OPEN`` orders + positions and ``MAX_PER_MINUTE`` new ones;
* nothing is sent twice: each order carries a token (its ``comment``); an answer that got lost is looked up by token,
  never repeated;
* only orders and positions with our ``MAGIC`` number are ever touched;
* when stdin closes (the program crashed or was closed), our limits are withdrawn and our positions are closed.

Prices. The system works on BID prices of the session's feed. ``basis`` = this console's bid - the feed's bid at the order
(about 0 with one console; kept as a guard against a stale quote);
a sell leaves at the ask, so its levels get ``basis + spread`` (as does the price of a buy limit). ``shift`` (what was
added to SL and TP) is returned to the parent, which sends it back with every later move of that position.

Claude never runs this module against a terminal; the tests use ``tests/fixtures/fake_trade_mt5.py``.
"""

from __future__ import annotations

import json
import math
import sys
import time
from collections import deque
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from typing import Any, TextIO

from . import consoles
from .logging_setup import get_logger, is_dev_mode
from .trade_permission import scope_error

logger = get_logger(__name__)

MAGIC = 180002
DEVIATION_POINTS = 30
MAX_BASIS = 5.0  # USD between the two brokers' gold prices; more = one of the quotes is wrong or stale
MAX_SPREAD_OF_RISK = 0.35  # spread / distance to the stop-loss
MIN_ROOM_OF_RISK = 0.35  # distance from the real entry to the SL / planned distance: less = price is almost at the SL
MAX_OPEN = 20
MAX_PER_MINUTE = 10
RISK_CAP_TOLERANCE = 1.25  # the virtual budget counts bid prices; real entries pay the spread on top
EPS = 1e-9

# trade server return codes (constants of the MQL5 reference; not all are exported by the package)
DONE, PLACED, DONE_PARTIAL, NO_CHANGES, INVALID_FILL = 10009, 10008, 10010, 10025, 10030
NOT_EXECUTED = frozenset({10004, 10020, 10021})  # requote, price changed, no quotes: nothing happened, may be retried

# why the broker says a position was closed (DEAL_REASON_*): client / mobile / web, expert, SL, TP, stop out
DEAL_REASONS = {0: "manual", 1: "manual", 2: "manual", 3: "robot", 4: "sl", 5: "tp", 6: "stop_out"}


class Refused(Exception):
    """The request was not carried out. ``retry``: the same request may succeed a little later."""

    def __init__(self, code: str, message_fa: str, *, retry: bool = False) -> None:
        super().__init__(message_fa)
        self.code, self.message_fa, self.retry = code, message_fa, retry


class Executor:
    """The requests of the parent on one already connected ``mt5`` module."""

    def __init__(self, mt5: Any, path: str, *, sleep: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic,
                 reconnect: Callable[[], bool] = lambda: False, now: Callable[[], float] = time.time) -> None:
        self.mt5 = mt5
        self.path = path
        self._sleep = sleep
        self._monotonic = monotonic
        self._reconnect = reconnect
        self._now = now
        self._offset: int | None = None
        self._sent: deque[float] = deque()
        self.account_key = ""
        self.trade_mode = ""
        self.symbol = ""
        self.contract_size = 0.0
        self.max_risk_pct = 0.0
        self.base_deal = 0
        self.ready = False

    # ------------------------------------------------------------------------------------- reading
    def _account(self) -> Any:
        """The raw account after checking that it still is the one the user allowed."""
        acc, term = self.mt5.account_info(), self.mt5.terminal_info()
        if (acc is None or term is None) and self._reconnect():  # the console was closed and opened again
            acc, term = self.mt5.account_info(), self.mt5.terminal_info()
        info = consoles.describe_account(self.path, acc, term)
        if not info["ok"]:
            raise Refused("account", info["error_fa"], retry=True)
        if info["account_key"] != self.account_key or info["trade_mode"] != self.trade_mode:
            raise Refused("other_account", "کنسول معامله به حساب دیگری لاگین است؛ سفارشی فرستاده نشد.")
        reason = scope_error(info)
        if reason is not None:
            raise Refused("scope", reason)
        if info["margin_mode"] != "hedge":
            raise Refused("netting", "حساب معامله از نوع Hedge نیست؛ این برنامه فقط با حساب Hedge معامله می‌کند.")
        if not info["connected"]:
            raise Refused("offline", "کنسول معامله به سرور بروکر وصل نیست.", retry=True)
        if not info["algo_trading"]:
            raise Refused("algo_off", "دکمه Algo Trading در کنسول معامله خاموش است.", retry=True)
        if not info["account_trade_allowed"]:
            raise Refused("not_allowed", "بروکر معامله با ربات را برای این حساب بسته است.", retry=True)
        return acc

    def _rows(self, what: str) -> list[Any]:
        """Our own positions / pending orders. ``None`` from the package is an error, never "nothing open"."""
        rows = self.mt5.positions_get() if what == "positions" else self.mt5.orders_get()
        if rows is None:
            raise Refused("read", "پوزیشن‌ها یا سفارش‌های کنسول خوانده نشد.", retry=True)
        return [r for r in rows if int(getattr(r, "magic", 0)) == MAGIC]

    def _find(self, what: str, token: str, ticket: int | None) -> list[Any]:
        return [r for r in self._rows(what)
                if (ticket and int(r.ticket) == int(ticket)) or str(getattr(r, "comment", "")) == token]

    def _quote(self, symbol: str) -> tuple[Any, float, float]:
        info, tick = self.mt5.symbol_info(symbol), self.mt5.symbol_info_tick(symbol)
        if info is None or tick is None or not (tick.bid > 0 and tick.ask >= tick.bid):
            raise Refused("quote", f"قیمت {symbol} در کنسول معامله خوانده نشد.", retry=True)
        return info, float(tick.bid), float(tick.ask)

    def _resolve_symbol(self, name: str) -> str:
        """``name`` itself, else the only tradable symbol that starts with it (brokers add suffixes)."""
        if self.mt5.symbol_info(name) is not None and self.mt5.symbol_select(name, True):
            return name
        rows = [s.name for s in (self.mt5.symbols_get(f"{name}*") or ()) if int(getattr(s, "trade_mode", 0)) == 4]
        if len(rows) == 1 and self.mt5.symbol_select(rows[0], True):
            return str(rows[0])
        raise Refused("symbol", f"نماد {name} در کنسول معامله پیدا نشد"
                                + (f"؛ چند نماد مشابه هست: {', '.join(rows[:6])}" if rows else "") + ".")

    @staticmethod
    def _risk(row: Any, entry: float, contract: float) -> float:
        """USD lost at the SL of one of our rows (0 once the SL locks a profit)."""
        sl, buy = float(row.sl), int(row.type) % 2 == 0  # buy / buy limit / buy stop are the even types
        volume = float(getattr(row, "volume", 0.0) or getattr(row, "volume_current", 0.0))
        if sl <= 0:
            return math.inf  # ours always have one; without it no further order is allowed
        return max(0.0, (entry - sl) if buy else (sl - entry)) * contract * volume

    def open_risk(self, positions: Iterable[Any], orders: Iterable[Any]) -> float:
        return sum(self._risk(r, float(r.price_open), self.contract_size) for r in (*positions, *orders))

    def summary(self) -> dict[str, Any]:
        """Real state for the page: no login, no server."""
        acc = self._account()
        positions, orders = self._rows("positions"), self._rows("orders")
        risk = self.open_risk(positions, orders)
        now = datetime.now(timezone.utc)
        deals = self.mt5.history_deals_get(now - timedelta(days=60), now + timedelta(days=3))
        out: dict[str, Any] = {
            "equity": round(float(acc.equity), 2), "balance": round(float(acc.balance), 2),
            "currency": str(getattr(acc, "currency", "") or ""),
            "floating": round(sum(float(p.profit) + float(getattr(p, "swap", 0.0)) for p in positions), 2),
            "open_risk": round(risk, 2) if math.isfinite(risk) else None,
            "positions": [{"ticket": int(p.ticket), "token": str(p.comment), "side": "buy" if int(p.type) == 0 else "sell",
                           "volume": float(p.volume), "price": float(p.price_open), "sl": float(p.sl) or None,
                           "tp": float(p.tp) or None, "profit": round(float(p.profit), 2)} for p in positions],
            "pending": [{"ticket": int(o.ticket), "token": str(o.comment), "side": "buy" if int(o.type) % 2 == 0 else "sell",
                         "volume": float(o.volume_current), "price": float(o.price_open)} for o in orders]}
        if deals is not None:  # closing deals made by the server may lack our magic: match them by position
            entries = {int(d.position_id): d for d in deals if int(d.magic) == MAGIC and int(d.entry) == 0}
            ours = [d for d in deals if int(d.position_id) in entries]
            session = [d for d in ours if int(d.ticket) > self.base_deal]
            out["lots_total"] = round(sum(float(d.volume) for d in ours if int(d.entry) == 0), 2)
            out["lots_session"] = round(sum(float(d.volume) for d in session if int(d.entry) == 0), 2)
            out["closed_pnl_session"] = round(sum(float(d.profit) + float(d.swap) + float(d.commission)
                                                  + float(getattr(d, "fee", 0.0)) for d in session), 2)
        return out

    # ------------------------------------------------------------------------------------- sending
    def _send(self, request: dict[str, Any]) -> Any:
        """``order_send`` once. None = unknown outcome (no answer): the caller must look, never repeat."""
        result = self.mt5.order_send(request)
        code = None if result is None else int(result.retcode)
        if is_dev_mode():
            logger.debug("trade executor: sent action=%s volume=%s -> %s", request.get("action"), request.get("volume"), code)
        return result

    def _fillings(self, info: Any) -> list[int]:
        m, mode = self.mt5, int(getattr(info, "filling_mode", 0))
        first = m.ORDER_FILLING_IOC if mode & 2 else m.ORDER_FILLING_FOK if mode & 1 else m.ORDER_FILLING_RETURN
        return list(dict.fromkeys([first, m.ORDER_FILLING_RETURN, m.ORDER_FILLING_IOC, m.ORDER_FILLING_FOK]))

    def _checked(self, request: dict[str, Any], info: Any) -> dict[str, Any]:
        """``order_check`` with the first filling mode the symbol accepts."""
        check = None
        for filling in self._fillings(info):
            check = self.mt5.order_check({**request, "type_filling": filling})
            if check is not None and int(check.retcode) != INVALID_FILL:
                if int(check.retcode) == 0:
                    return {**request, "type_filling": filling}
                break
        raise Refused("check", "بروکر سفارش را نپذیرفت: "
                               + (f"{int(check.retcode)} {check.comment}" if check is not None else "بدون پاسخ"))

    def _lookup(self, token: str) -> tuple[str, Any] | None:
        """After a lost answer: did the order arrive? Asked for a few seconds."""
        for attempt in range(6):
            if attempt:
                self._sleep(0.5)
            try:
                for what in ("positions", "orders"):
                    rows = self._find(what, token, None)
                    if rows:
                        return what, rows[0]
            except Refused:
                continue
        return None

    # ------------------------------------------------------------------------------------ requests
    def hello(self, m: dict[str, Any]) -> dict[str, Any]:
        """Bind to the allowed account and the symbol. ``adopt`` False closes what an earlier run left behind."""
        self.ready = False
        self.account_key, self.trade_mode = str(m["account_key"]), str(m["trade_mode"])
        self.max_risk_pct = float(m["max_risk_pct"])
        if not self.max_risk_pct > 0:
            raise Refused("no_cap", "سقف ریسک باز صفر است؛ برای معامله باید در تنظیمات عددی بیشتر از صفر باشد.")
        acc = self._account()
        self.symbol = self._resolve_symbol(str(m["symbol"]))
        info, bid, ask = self._quote(self.symbol)
        self.contract_size = float(info.trade_contract_size)
        left = {"closed": 0, "failed": 0}
        if m.get("adopt"):
            self.base_deal = int(m.get("base_deal") or 0)
        else:
            left = self.flatten({})
            if left["failed"]:
                raise Refused("leftovers", "پوزیشن یا سفارش باقی‌مانده از اجرای قبلی بسته نشد؛ دستی در کنسول ببندید.")
            now = datetime.now(timezone.utc)
            deals = self.mt5.history_deals_get(now - timedelta(days=60), now + timedelta(days=3)) or ()
            self.base_deal = max((int(d.ticket) for d in deals), default=0)
        self.ready = True
        return {"equity": float(acc.equity), "symbol": self.symbol, "contract_size": self.contract_size,
                "bid": bid, "ask": ask, "base_deal": self.base_deal, "leftovers_closed": left["closed"]}

    def open(self, m: dict[str, Any]) -> dict[str, Any]:
        """A market entry or a limit order; SL, TP and limit price come in data-broker bid prices."""
        mt5, token = self.mt5, str(m["token"])
        if not self.ready:
            raise Refused("not_ready", "اجرای سفارش هنوز آماده نیست.")
        acc = self._account()
        for what in ("positions", "orders"):  # the same request again never opens a second position
            rows = self._find(what, token, None)
            if rows:
                return self._opened(rows[0], "filled" if what == "positions" else "placed", m, 0.0)
        info, bid, ask = self._quote(self.symbol)
        if int(getattr(info, "trade_mode", 4)) != 4:
            raise Refused("closed", "معامله این نماد الان باز نیست.")
        if abs(float(info.trade_contract_size) - float(m["contract_size"])) > EPS:
            raise Refused("contract", "اندازه قرارداد نماد در کنسول معامله با سیگنال فرق دارد.")
        if m.get("sl") is None:
            raise Refused("no_sl", "سیگنال حد ضرر ندارد؛ بدون حد ضرر سفارش فرستاده نمی‌شود.")
        buy, sign = m["side"] == "buy", 1 if m["side"] == "buy" else -1
        spread, basis = ask - bid, bid - float(m["data_bid"])
        if abs(basis) > MAX_BASIS:
            raise Refused("basis", f"اختلاف قیمت دو بروکر زیاد است ({basis:+.2f}$)؛ سفارش فرستاده نشد.")
        digits, shift = int(info.digits), basis if buy else basis + spread
        sl = round(float(m["sl"]) + shift, digits)
        tp = round(float(m["tp"]) + shift, digits) if m.get("tp") is not None else 0.0
        entry = ask if buy else bid
        pending = False
        planned = abs(float(m["data_bid"]) - float(m["sl"]))
        if m["kind"] == "LIMIT":
            limit = round(float(m["price"]) + basis + (spread if buy else 0.0), digits)
            planned = abs(float(m["price"]) - float(m["sl"]))
            pending = (ask - limit) * sign > EPS if buy else (bid - limit) * sign > EPS
            if pending:
                entry = limit
        elif m["kind"] != "MARKET":
            raise Refused("kind", f"نوع سفارش {m['kind']} پشتیبانی نمی‌شود.")
        room = (entry - sl) * sign
        if room <= 0 or room < MIN_ROOM_OF_RISK * planned:
            raise Refused("at_sl", "قیمت به حد ضرر رسیده یا خیلی نزدیک آن است؛ سفارش فرستاده نشد.")
        if tp and (tp - entry) * sign <= 0:
            raise Refused("at_tp", "قیمت از حد سود گذشته است؛ سفارش فرستاده نشد.")
        if spread > MAX_SPREAD_OF_RISK * room:
            raise Refused("spread", f"اسپرد زیاد است ({spread:.2f}$ در برابر فاصله حد ضرر {room:.2f}$).")
        step = float(info.volume_step) or 0.01
        volume = round(math.floor(float(m["volume"]) / step + 1e-6) * step, 8)
        if volume < float(info.volume_min) - EPS or volume > float(info.volume_max) + EPS:
            raise Refused("volume", f"حجم {volume:g} لات برای این حساب مجاز نیست.")
        positions, orders = self._rows("positions"), self._rows("orders")
        if len(positions) + len(orders) >= MAX_OPEN:
            raise Refused("too_many", f"{MAX_OPEN} سفارش و پوزیشن باز است؛ سفارش جدید فرستاده نشد.")
        cap = float(acc.equity) * self.max_risk_pct / 100.0 * RISK_CAP_TOLERANCE
        risk = self.open_risk(positions, orders) + room * self.contract_size * volume
        if risk > cap + EPS:
            raise Refused("risk_cap", f"ریسک باز {risk:.2f}$ از سقف {cap:.2f}$ بیشتر می‌شود؛ سفارش فرستاده نشد.")
        while self._sent and self._monotonic() - self._sent[0] > 60:
            self._sent.popleft()
        if len(self._sent) >= MAX_PER_MINUTE:
            raise Refused("too_fast", "تعداد سفارش‌ها در یک دقیقه بیش از حد است؛ سفارش فرستاده نشد.")

        request: dict[str, Any] = {"symbol": self.symbol, "volume": volume, "sl": sl, "tp": tp, "magic": MAGIC,
                                   "comment": token}
        if pending:
            day = bool(int(getattr(info, "expiration_mode", 0)) & 2)  # should the PC die, the broker drops it tonight
            request.update(action=mt5.TRADE_ACTION_PENDING, price=entry,
                           type=mt5.ORDER_TYPE_BUY_LIMIT if buy else mt5.ORDER_TYPE_SELL_LIMIT,
                           type_time=mt5.ORDER_TIME_DAY if day else mt5.ORDER_TIME_GTC)
        else:
            request.update(action=mt5.TRADE_ACTION_DEAL, price=entry, deviation=DEVIATION_POINTS,
                           type=mt5.ORDER_TYPE_BUY if buy else mt5.ORDER_TYPE_SELL, type_time=mt5.ORDER_TIME_GTC)
        request = self._checked(request, info)
        started = self._monotonic()
        for attempt in range(2):
            self._sent.append(self._monotonic())
            result = self._send(request)
            code = None if result is None else int(result.retcode)
            if code in (DONE, DONE_PARTIAL, PLACED):
                break
            if code in NOT_EXECUTED and attempt == 0 and not pending:  # surely nothing happened: once more, new price
                _, bid, ask = self._quote(self.symbol)
                request["price"] = ask if buy else bid
                if (request["price"] - sl) * sign < MIN_ROOM_OF_RISK * planned:
                    raise Refused("at_sl", "قیمت به حد ضرر نزدیک شد؛ سفارش فرستاده نشد.")
                continue
            if code is None or code in (10011, 10012, 10031):  # error, timeout, no connection: outcome unknown
                found = self._lookup(token)
                if found is not None:
                    return self._opened(found[1], "filled" if found[0] == "positions" else "placed", m, shift)
                raise Refused("unknown", "پاسخ بروکر نرسید و سفارش در کنسول دیده نشد؛ دوباره فرستاده نمی‌شود.")
            raise Refused("rejected", f"بروکر سفارش را رد کرد: {code} {result.comment}")
        ms = round((self._monotonic() - started) * 1000)
        return {"state": "placed" if pending else "filled", "ticket": int(result.order), "shift": round(shift, digits),
                "price": float(result.price) or entry, "asked": entry, "sl": sl, "tp": tp or None,
                "volume": float(result.volume) or volume, "spread": round(spread, digits), "basis": round(basis, digits),
                "ms": ms}

    def _opened(self, row: Any, state: str, m: dict[str, Any], shift: float) -> dict[str, Any]:
        """Answer for an order that already exists (a repeated request or a lost answer)."""
        volume = float(getattr(row, "volume", 0.0) or getattr(row, "volume_current", 0.0))
        return {"state": state, "ticket": int(row.ticket), "price": float(row.price_open), "asked": None,
                "shift": shift or round(float(row.sl) - float(m["sl"]), 5), "sl": float(row.sl),
                "tp": float(row.tp) or None, "volume": volume, "spread": None, "basis": None, "ms": None}

    def modify(self, m: dict[str, Any]) -> dict[str, Any]:
        """Move the SL (only tighter) and the TP of one position. The price already past the new SL: close."""
        acc_token, ticket, shift = str(m["token"]), m.get("ticket"), float(m["shift"])
        self._account()
        rows = self._find("positions", acc_token, ticket)
        if not rows:
            # the virtual position is in profit while our limit never filled: the entry is gone
            waiting = self._find("orders", acc_token, ticket)
            if waiting:
                return {"state": "missed", **self.flat(m)}
            return {"state": "gone"}
        pos = rows[0]
        buy, sign = int(pos.type) == 0, 1 if int(pos.type) == 0 else -1
        info, bid, ask = self._quote(str(pos.symbol))
        digits, point = int(info.digits), float(info.point)
        old_sl, old_tp = float(pos.sl), float(pos.tp)
        sl, tp = old_sl, old_tp
        if m.get("sl") is not None:
            wanted = round(float(m["sl"]) + shift, digits)
            if old_sl <= 0 or (wanted - old_sl) * sign > EPS:
                sl = wanted
        if m.get("tp") is not None:
            tp = round(float(m["tp"]) + shift, digits)
        market = bid if buy else ask
        if sl > 0 and (market - sl) * sign <= 0:
            self._close(pos)
            return {"state": "closed", "price": market}
        if abs(sl - old_sl) < point / 2 and abs(tp - old_tp) < point / 2:
            return {"state": "unchanged", "sl": sl, "tp": tp or None}
        room = int(getattr(info, "trade_stops_level", 0)) * point
        if sl != old_sl and (market - sl) * sign < room:
            raise Refused("stops_level", "حد ضرر جدید به قیمت خیلی نزدیک است؛ چند لحظه دیگر دوباره تلاش می‌شود.", retry=True)
        result = self._send({"action": self.mt5.TRADE_ACTION_SLTP, "symbol": str(pos.symbol), "position": int(pos.ticket),
                             "sl": sl, "tp": tp, "magic": MAGIC})
        if result is None or int(result.retcode) not in (DONE, NO_CHANGES):
            raise Refused("modify", "جابه‌جایی حد ضرر انجام نشد"
                                    + (f": {int(result.retcode)} {result.comment}" if result is not None else "") + ".",
                          retry=True)
        return {"state": "moved", "sl": sl, "tp": tp or None, "prev_sl": old_sl, "prev_tp": old_tp or None}

    def partial(self, m: dict[str, Any]) -> dict[str, Any]:
        """Close part of one position so that ``keep`` lots stay open (P12 automatic partial close).

        Idempotent: the parent sends the volume to KEEP, so a request repeated after a lost answer finds the position
        already at that volume and closes nothing. The risk gate holds: only a position with a stop-loss is touched,
        and both the closed part and the rest must respect the symbol's minimum volume and volume step."""
        token, ticket = str(m["token"]), m.get("ticket")
        self._account()
        rows = self._find("positions", token, ticket)
        if not rows:
            return {"state": "gone"}
        pos = rows[0]
        if float(pos.sl) <= 0:
            raise Refused("no_sl", "پوزیشن حد ضرر ندارد؛ بستن بخشی انجام نشد.")
        info, _, _ = self._quote(str(pos.symbol))
        step = float(info.volume_step) or 0.01
        current = float(pos.volume)
        keep = round(round(float(m["keep"]) / step) * step, 8)
        close = round(current - keep, 8)
        if close < step / 2:
            return {"state": "unchanged", "volume": current}
        if keep < float(info.volume_min) - EPS or close < float(info.volume_min) - EPS:
            raise Refused("volume", f"بستن بخشی {close:g} از {current:g} لات کمتر از حداقل حجم نماد باقی می‌گذارد.")
        price = self._close(pos, volume=close, keep=keep)
        return {"state": "partial", "closed_volume": close, "volume": keep, "price": price}

    def _close(self, pos: Any, *, volume: float | None = None, keep: float | None = None) -> float:
        """Close one of our positions at market; raises (retry) when it is still open afterwards."""
        mt5, buy, code = self.mt5, int(pos.type) == 0, None
        for attempt in range(3):
            if attempt:
                self._sleep(0.5)
                still = [p for p in self._rows("positions") if int(p.ticket) == int(pos.ticket)]
                if not still:
                    return float(pos.price_current)  # closed meanwhile (its SL/TP, or the lost answer)
                if keep is not None and float(still[0].volume) <= keep + EPS:
                    return float(still[0].price_current)  # the part was closed: the lost answer

            info, bid, ask = self._quote(str(pos.symbol))
            for filling in self._fillings(info):
                result = self._send({"action": mt5.TRADE_ACTION_DEAL, "symbol": str(pos.symbol),
                                     "volume": float(pos.volume) if volume is None else float(volume),
                                     "type": mt5.ORDER_TYPE_SELL if buy else mt5.ORDER_TYPE_BUY,
                                     "position": int(pos.ticket), "price": bid if buy else ask,
                                     "deviation": DEVIATION_POINTS * 10, "magic": MAGIC, "comment": str(pos.comment),
                                     "type_time": mt5.ORDER_TIME_GTC, "type_filling": filling})
                code = None if result is None else int(result.retcode)
                if code != INVALID_FILL:
                    break
            if code in (DONE, PLACED):
                return float(result.price) or (bid if buy else ask)
        raise Refused("close", f"پوزیشن {int(pos.ticket)} بسته نشد ({code})؛ دوباره تلاش می‌شود.", retry=True)

    def _remove(self, order: Any) -> None:
        result = self._send({"action": self.mt5.TRADE_ACTION_REMOVE, "order": int(order.ticket)})
        if result is None or int(result.retcode) not in (DONE, PLACED):
            raise Refused("remove", f"سفارش {int(order.ticket)} حذف نشد؛ دوباره تلاش می‌شود.", retry=True)

    def flat(self, m: dict[str, Any]) -> dict[str, Any]:
        """Nothing of this signal stays in the account: withdraw its limit, close its position."""
        token, ticket = str(m["token"]), m.get("ticket")
        self._account()
        removed, prices, error = 0, [], None
        for _ in range(2):  # a limit may fill while it is being withdrawn: look once more
            error = None
            for order in self._find("orders", token, ticket):
                try:
                    self._remove(order)
                    removed += 1
                except Refused as exc:
                    error = exc
            for pos in self._find("positions", token, ticket):
                prices.append(self._close(pos))
            if error is None:
                break
        if error is not None:
            raise error
        return {"removed": removed, "closed": len(prices), "price": prices[0] if prices else None}

    def flatten(self, _m: dict[str, Any]) -> dict[str, Any]:
        """Withdraw all our limits, then close all our positions (also when one of them fails)."""
        self._account()
        done = 0
        for what, act in (("orders", self._remove), ("positions", self._close)):
            for row in self._rows(what):
                try:
                    act(row)
                    done += 1
                except Refused:
                    continue  # counted below: what is still there
        return {"closed": done, "failed": len(self._rows("positions")) + len(self._rows("orders"))}

    def status(self, _m: dict[str, Any]) -> dict[str, Any]:
        return self.summary()

    def _server_offset(self) -> int:
        """Server clock - UTC in seconds, from a fresh quote (kept for the process; a stale quote gives nothing)."""
        if self._offset is None:
            stamp = float(getattr(self.mt5.symbol_info_tick(self.symbol), "time", 0) or 0)
            diff = stamp - self._now()
            offset = round(diff / 1800) * 1800
            if abs(diff - offset) <= 120 and abs(offset) <= 14 * 3600:
                self._offset = offset
        if self._offset is None:
            raise Refused("clock", "ساعت سرور بروکر هنوز معلوم نیست.", retry=True)
        return self._offset

    def trades(self, m: dict[str, Any]) -> dict[str, Any]:
        """Read only: entry, exit and net P&L (all costs) of the wanted positions, from the broker's deal history.
        ``wanted``: token -> ticket of the order, or None when its answer got lost."""
        self._account()
        now = datetime.now(timezone.utc)
        deals = self.mt5.history_deals_get(now - timedelta(days=60), now + timedelta(days=3))
        if deals is None:
            raise Refused("read", "تاریخچه معاملات کنسول خوانده نشد.", retry=True)
        tickets = {int(t): token for token, t in m["wanted"].items() if t}
        tokens: dict[int, str] = {}
        for d in deals:
            if int(d.magic) == MAGIC and int(d.entry) == 0:
                token = str(d.comment) if str(d.comment) in m["wanted"] else tickets.get(int(d.position_id))
                if token:
                    tokens[int(d.position_id)] = token
        try:
            offset: int | None = self._server_offset()
        except Refused:
            offset = None

        def utc(d: Any) -> str | None:
            return None if offset is None else datetime.fromtimestamp(int(d.time) - offset, timezone.utc).isoformat()

        def price(rows: list[Any]) -> float | None:
            volume = sum(float(d.volume) for d in rows)
            return round(sum(float(d.price) * float(d.volume) for d in rows) / volume, 5) if volume else None

        out = []
        for position, token in tokens.items():
            mine = sorted((d for d in deals if int(d.position_id) == position), key=lambda d: int(d.ticket))
            ins, outs = [d for d in mine if int(d.entry) == 0], [d for d in mine if int(d.entry) != 0]
            volume = sum(float(d.volume) for d in ins)
            closed = sum(float(d.volume) for d in outs) >= volume - 1e-6
            out.append({"token": token, "ticket": position, "side": "buy" if int(ins[0].type) == 0 else "sell",
                        "volume": round(volume, 8), "entry": price(ins), "exit": price(outs), "closed": closed,
                        "pnl": round(sum(float(d.profit) + float(d.swap) + float(d.commission)
                                         + float(getattr(d, "fee", 0.0)) for d in mine), 2) if outs else None,
                        "reason": DEAL_REASONS.get(int(outs[-1].reason)) if outs else None,
                        "opened_utc": utc(ins[0]), "closed_utc": utc(outs[-1]) if closed else None})
        return {"trades": out}

    def handle(self, m: dict[str, Any]) -> dict[str, Any]:
        op = m.get("op")
        if op not in ("hello", "open", "modify", "partial", "flat", "flatten", "status", "trades"):
            return {"id": m.get("id"), "ok": False, "error": "op", "error_fa": "درخواست نامعتبر.", "retry": False}
        try:
            return {"id": m.get("id"), "ok": True, **getattr(self, op)(m)}
        except Refused as exc:
            return {"id": m.get("id"), "ok": False, "error": exc.code, "error_fa": exc.message_fa, "retry": exc.retry}
        except Exception as exc:  # the loop must survive; an open position still has its SL at the broker
            if is_dev_mode():
                logger.debug("trade executor: %s failed", op, exc_info=True)
            return {"id": m.get("id"), "ok": False, "error": "internal", "retry": op != "open",
                    "error_fa": f"خطای داخلی اجرای سفارش ({type(exc).__name__})."}


def serve(executor: Executor, lines: Iterable[str], out: TextIO, *, retries: int = 20,
          sleep: Callable[[float], None] = time.sleep) -> None:
    """Answer requests until ``bye`` or the end of the input. Without ``bye`` the parent is gone: everything of ours is
    withdrawn and closed (the SL of each position stays at the broker until that worked)."""
    clean = False
    try:
        for line in lines:
            if not line.strip():
                continue
            m = json.loads(line)
            if m.get("op") == "bye":
                clean = True
                break
            print(json.dumps(executor.handle(m)), file=out, flush=True)  # ASCII only
    finally:
        if not clean and executor.account_key:
            for attempt in range(retries):
                if attempt:
                    sleep(3.0)
                answer = executor.handle({"op": "flatten"})
                if answer["ok"] and not answer["failed"]:
                    break


def run_worker(path: str) -> int:
    """``--trade-worker PATH``: attach to the console that is already running and serve stdin."""
    def running() -> bool:  # ``initialize`` would START a closed console: always asked first
        return consoles.path_key(path) in {consoles.path_key(p) for p in consoles.running_terminal_paths()}

    if not running():
        print(json.dumps({"id": 0, "ok": False, "error": "not_running", "error_fa": "کنسول معامله باز نیست."}), flush=True)
        return 1
    import MetaTrader5 as mt5

    if not mt5.initialize(path=path):  # no login/password: the session of the open console
        print(json.dumps({"id": 0, "ok": False, "error": "connect", "error_fa": "اتصال به کنسول معامله برقرار نشد."}),
              flush=True)
        return 1
    try:
        if sys.platform == "win32":  # no automatic sleep while positions are managed; ends with this process
            import ctypes

            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)  # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
        print(json.dumps({"id": 0, "ok": True}), flush=True)
        serve(Executor(mt5, path, reconnect=lambda: running() and bool(mt5.initialize(path=path))), sys.stdin, sys.stdout)
    finally:
        mt5.shutdown()
    return 0


__all__ = ["MAGIC", "Executor", "Refused", "run_worker", "serve"]
