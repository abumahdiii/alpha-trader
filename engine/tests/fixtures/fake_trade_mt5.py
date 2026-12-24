"""A fake ``MetaTrader5`` module with a tiny hedging broker, for the order-executor tests. Nothing here is real."""

from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

CONSOLE = r"C:\Fake xChief\terminal64.exe"


class FakeTradeMt5:
    TRADE_ACTION_DEAL, TRADE_ACTION_PENDING, TRADE_ACTION_SLTP, TRADE_ACTION_REMOVE = 1, 5, 6, 8
    ORDER_TYPE_BUY, ORDER_TYPE_SELL, ORDER_TYPE_BUY_LIMIT, ORDER_TYPE_SELL_LIMIT = 0, 1, 2, 3
    ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
    ORDER_TIME_GTC, ORDER_TIME_DAY = 0, 1

    def __init__(self, bid: float = 4000.0, spread: float = 0.2) -> None:
        self.bid, self.spread = bid, spread
        self.account = NS(login=12345678, server="xChief-MT5", company="xChief Ltd", trade_mode=0, margin_mode=2,
                          trade_allowed=True, trade_expert=True, equity=100.0, balance=0.0, currency="USD")
        self.terminal = NS(path=r"C:\Fake xChief", connected=True, trade_allowed=True)
        self.symbol = NS(name="XAUUSD", digits=2, point=0.01, trade_contract_size=100.0, volume_min=0.01, volume_max=50.0,
                         volume_step=0.01, filling_mode=2, trade_mode=4, trade_stops_level=0, expiration_mode=15)
        self.positions: dict[int, Any] = {}
        self.orders: dict[int, Any] = {}
        self.deals: list[Any] = []
        self.requests: list[dict[str, Any]] = []
        # scripted results of the next requests: int = refuse with that code, "lost" = done but no answer,
        # "none" = not done and no answer, "ok" = normal
        self.answers: list[Any] = []
        self.fail_reads = False
        self._ticket = 1000
        self.now = 1_800_000_000.0  # UTC; the server clock is 2 hours ahead

    # ------------------------------------------------------------------------------------- reading
    def account_info(self) -> Any:
        return self.account

    def terminal_info(self) -> Any:
        return self.terminal

    def symbol_info(self, name: str) -> Any:
        return self.symbol if name == self.symbol.name else None

    def symbol_select(self, name: str, _on: bool) -> bool:
        return name == self.symbol.name

    def symbols_get(self, pattern: str) -> tuple[Any, ...]:
        return (self.symbol,) if self.symbol.name.startswith(pattern.rstrip("*")) else ()

    def symbol_info_tick(self, _name: str) -> Any:
        return NS(bid=self.bid, ask=round(self.bid + self.spread, 2), time=int(self.now) + 7200)

    def positions_get(self) -> Any:
        return None if self.fail_reads else tuple(self.positions.values())

    def orders_get(self) -> Any:
        return None if self.fail_reads else tuple(self.orders.values())

    def history_deals_get(self, _a: Any, _b: Any) -> Any:
        return tuple(self.deals)

    # ------------------------------------------------------------------------------------- trading
    def order_check(self, request: dict[str, Any]) -> Any:
        wrong = self.symbol.filling_mode == 1 and request["type_filling"] != self.ORDER_FILLING_FOK
        return NS(retcode=10030 if wrong else 0, comment="")

    def _deal(self, ticket: int, entry: int, volume: float, profit: float, magic: int, *, side: int = 0,
              price: float = 0.0, comment: str = "", reason: int = 3) -> None:
        self._ticket += 1
        self.deals.append(NS(ticket=self._ticket, position_id=ticket, entry=entry, volume=volume, profit=profit, swap=0.0,
                             commission=0.0, fee=0.0, magic=magic, type=side, price=price, comment=comment,
                             reason=reason, time=int(self.now) + 7200))

    def add_position(self, *, side: int = 0, volume: float = 0.01, price: float = 4000.0, sl: float = 3990.0,
                     tp: float = 0.0, magic: int = 180002, comment: str = "old", ticket: int | None = None) -> Any:
        if ticket is None:
            self._ticket += 1
            ticket = self._ticket
        pos = NS(ticket=ticket, type=side, volume=volume, price_open=price, price_current=price, sl=sl, tp=tp,
                 magic=magic, comment=comment, symbol=self.symbol.name, profit=0.0, swap=0.0)
        self.positions[ticket] = pos
        self._deal(ticket, 0, volume, 0.0, magic, side=side, price=price, comment=comment)
        return pos

    def server_close(self, ticket: int, price: float, reason: int = 4) -> None:
        """The broker closes a position at its SL/TP; the closing deal has no magic number."""
        pos = self.positions.pop(ticket)
        sign = 1 if pos.type == 0 else -1
        self._deal(ticket, 1, pos.volume, (price - pos.price_open) * sign * 100 * pos.volume, 0,
                   side=1 - pos.type, price=price, comment="[sl]", reason=reason)

    def partial_close(self, ticket: int, volume: float, price: float) -> None:
        pos = self.positions[ticket]
        sign = 1 if pos.type == 0 else -1
        pos.volume = round(pos.volume - volume, 8)
        self._deal(ticket, 1, volume, (price - pos.price_open) * sign * 100 * volume, pos.magic, side=1 - pos.type,
                   price=price, comment=pos.comment, reason=3)

    def fill_limit(self, ticket: int) -> None:
        o = self.orders.pop(ticket)  # hedging: the position keeps the ticket of its order
        self.add_position(side=o.type % 2, volume=o.volume_current, price=o.price_open, sl=o.sl, tp=o.tp, magic=o.magic,
                          comment=o.comment, ticket=ticket)

    def order_send(self, request: dict[str, Any]) -> Any:
        self.requests.append(dict(request))
        script = self.answers.pop(0) if self.answers else "ok"
        if isinstance(script, int):
            return NS(retcode=script, comment="scripted", order=0, price=0.0, volume=0.0)
        if script == "none":
            return None
        result = self._execute(request)
        return None if script == "lost" else result

    def _execute(self, r: dict[str, Any]) -> Any:
        ok = NS(retcode=10009, comment="done", order=0, price=r.get("price", 0.0), volume=r.get("volume", 0.0))
        if r["action"] == self.TRADE_ACTION_REMOVE:
            if self.orders.pop(r["order"], None) is None:
                ok.retcode = 10013
        elif r["action"] == self.TRADE_ACTION_SLTP:
            self.positions[r["position"]].sl, self.positions[r["position"]].tp = r["sl"], r["tp"]
        elif r["action"] == self.TRADE_ACTION_PENDING:
            self._ticket += 1
            ok.order = self._ticket
            self.orders[ok.order] = NS(ticket=ok.order, type=r["type"], volume_current=r["volume"], price_open=r["price"],
                                       sl=r["sl"], tp=r["tp"], magic=r["magic"], comment=r["comment"], symbol=r["symbol"])
        elif r.get("position"):
            pos = self.positions[r["position"]]
            if float(r["volume"]) < float(pos.volume) - 1e-9:  # hedging: part of the position, same ticket
                self.partial_close(r["position"], float(r["volume"]), r["price"])
            else:
                self.server_close(r["position"], r["price"], 3)
        else:
            ok.order = self.add_position(side=r["type"], volume=r["volume"], price=r["price"], sl=r["sl"], tp=r["tp"],
                                         magic=r["magic"], comment=r["comment"]).ticket
        return ok
