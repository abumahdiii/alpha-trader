"""Generic portfolio execution core for order-based trading systems (backtest now, live later).

One :class:`SystemSession` runs one system x params x symbol. It is incremental: :meth:`SystemSession.sync`
processes every decision bar that has CLOSED by ``until`` and was not processed yet, so a batch backtest
(one ``sync`` with the full history) and a live poller (``sync`` after every bar close, with the frames
known at that moment) go through exactly the same code and give the same trades.

Order of work
-------------
For every decision bar ``D`` (open ``T``, close ``T + decision_tf``):

1. every ``fill_timeframe`` bar with open time in ``[cursor, T + decision_tf)`` is processed in time order
   (if the decision bar has no fill bar inside it at all, the decision bar itself is used as the fill bar
   and counted in ``fallback_fill_bars``);
2. then the system's ``on_bar_close`` runs with a :class:`~alpha_engine.systems.base.BarContext` holding only
   closed bars; its new orders are live from the next fill bar.

Inside one fill bar (open ``o``, high ``h``, low ``l``):

0. orders whose ``expires_at <= bar open`` expire;
1. EXITS of positions opened on earlier bars:
   * gap: the bar opens at/through the SL (or TP) -> exit at the OPEN;
   * SL and TP both touched inside the bar -> SL first (``ambiguous=True``, conservative);
   * otherwise the touched level;
2. FILLS of working orders (insertion order):
   * ``activate_within``: the order is only live once the path came strictly closer than that distance to the
     order price (a bar that activates and touches fills);
   * buy limit: ``o <= price`` -> fill at ``o`` (gap rule), else ``l <= price`` -> fill at ``price``;
     sell limit mirrored; stop orders the other way round; market orders fill at ``o``;
   * SL/TP from the ACTUAL fill price (``sl_distance``/``tp_distance``) unless given absolute;
   * entry bar: only the SL is checked (the TP from the next bar on); an entry-bar SL is flagged ambiguous.
3. Events (fills/exits/cancels/expiries) go to ``system.on_event`` immediately; actions it returns take
   effect from the next fill bar.

Account (:mod:`alpha_engine.systems.account`): the closed balance (initial + closed net PnL) is updated on
every exit and shown to the system as ``ctx.balance``. If the params enable the daily account guard, an exit
that reaches the daily loss/profit stop cancels every working order (reason ``account_guard``) and every
order placed later on that UTC day is refused (a ``Cancelled`` event with the same reason is emitted).
Open positions keep running to their own exits. A position whose fill is already at/beyond its stop-loss
(possible with an absolute structural SL and a gap) is closed on the entry bar at the FILL price (reason SL).

Open-risk budget (``max_open_risk_pct`` > 0, :mod:`alpha_engine.systems.account`): a new order whose estimated
risk would take open positions + working orders past the budget is refused (``Cancelled``, reason ``risk_budget``).

Shared daily account loss limit (live only, ``day_carry_pnl`` / ``day_limit_usd`` keyword args, off by default):
the loss of the day's earlier sessions is carried into the guard; reaching ``-day_limit_usd`` stops like the
daily guard (reason ``day_loss``) and, with ``daily_stop_open_risk``, the worst-case refusal (``day_risk``) uses the
tighter of the session stop and this limit. See :mod:`alpha_engine.systems.account` for the worked example.

R-step trail (``PlaceOrder.trail``, :class:`~alpha_engine.systems.orders.RTrail`): after a fill bar's exits were
checked with the CURRENT levels, a surviving position's favourable excursion (bar high for a buy, low for a sell)
may move its SL/TP; the new levels act from the next bar and a :class:`~alpha_engine.systems.orders.Modified` event
is emitted. Never on the entry bar (the path before the fill is unknown). A stop hit after the trail moved it exits
with reason ``TRAIL``. The open-risk budget counts the CURRENT risk of a position (0 once the SL is at/beyond entry).

Market close (:class:`~alpha_engine.systems.orders.ClosePosition`): the position is closed at the OPEN of the
next fill bar (before that bar's SL/TP checks), with the action's reason; ignored if it already exited.

Stop-loss move (:class:`~alpha_engine.systems.orders.ModifyPosition`): tightens the SL of an open position, never
loosens it. Requested during a fill bar it is applied at the END of that bar (acts from the next one).

Automatic management (P12, ``PlaceOrder.manage``, :class:`~alpha_engine.systems.orders.Management`): break-even with a
locked profit, partial close and price/ATR trailing, checked after a fill bar's exits with the current levels (never on
the entry bar). SL moves go through the :class:`~alpha_engine.systems.orders.ModifyPosition` path at the end of the bar
(act from the next bar, never backwards); a partial close is done at the bar's close and reported as a
:class:`~alpha_engine.systems.orders.PartialClosed` event plus a ``PARTIAL`` trade record. A
:class:`~alpha_engine.systems.orders.ClosePartial` action closes part of a position at the open of the next fill bar.
The open volume of a position (``PositionView.volume``) is its CURRENT volume.

End of new entries (``entries_until`` keyword, off by default, user 2026-12-25): from that time on every working order
is withdrawn and every new order is refused (``Cancelled``, reason ``entry_end``), follow-ups of open signals included;
open positions are untouched and keep running to their own SL / TP / trail until the end of the run.

News pause (P9, ``entry_filter`` keyword, off by default): an order placed by ``on_bar_close`` whose decision close
lies in a pause window of the filter (:mod:`alpha_engine.systems.news_pause`) is refused (``Cancelled``, reason
``news_pause``); orders placed from ``on_event`` (follow-ups of an existing signal) are not affected.

AI news layer (P13, optional ``review`` hook of the same filter, :class:`~alpha_engine.systems.news_pause.Verdict`):
every new order is shown to the hook, which may refuse it (``ai_pause`` / ``ai_direction`` / ``ai_min_volume``) or
give a SMALLER volume; a volume that is not strictly smaller (or not > 0) is ignored here, so the hook can never add
risk. Working orders and open positions are never shown to it.

Live minute updates (:meth:`SystemSession.advance`): the fill bars of the decision bar that is still forming may
be processed as soon as they close (exits, fills, expiries) -- they come before that decision bar's decision in
the batch order too, so the trades are the same as one batch ``sync``.

End of data (:meth:`SystemSession.finish`): remaining fill bars up to ``end`` are processed, open positions
are closed at the LAST processed bar close with ``END_OF_DATA`` and working orders are cancelled.

Prices are bid; costs (one spread per trade + round-trip commission) are in
:class:`~alpha_engine.systems.orders.ExecutionCosts`.

Worked example (sell limit 3800.00, SL/TP distance 7.00): bar ``o=3799.50 h=3800.40 l=3799.40`` fills at
3800.00 -> SL 3807.00, TP 3793.00; that bar only checks h >= 3807 (no). Next bar ``o=3795 h=3808 l=3792``
touches both -> SL at 3807.00, ambiguous. If instead the next bar opens at 3790.00 (below the TP) the trade
exits at the open 3790.00 (gap) with reason TP.
"""

from __future__ import annotations

from collections.abc import Mapping
import math
import dataclasses
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from ..data.schema import Timeframe
from ..logging_setup import get_logger, is_dev_mode
from .account import (CANCEL_ACCOUNT_GUARD, CANCEL_DAY_RISK, CANCEL_NO_HEDGE, CANCEL_RISK_BUDGET, AccountConfig,
                      DailyAccountGuard)
from .base import BarContext, LoadedInput, RunSpec, TradingSystem
from .news_pause import CANCEL_NEWS_PAUSE, EntryFilter, Verdict
from .orders import (
    CANCEL_END_OF_DATA,
    CANCEL_ENTRY_END,
    EXIT_END_OF_DATA,
    EXIT_PARTIAL,
    EXIT_SL,
    EXIT_TRAIL,
    Action,
    CancelOrder,
    Cancelled,
    ClosePartial,
    ClosePosition,
    Event,
    Exited,
    Expired,
    Filled,
    Modified,
    ModifyPosition,
    OrderView,
    PartialClosed,
    PlaceOrder,
    PositionView,
    TradeRecord,
    side_sign,
)

logger = get_logger(__name__)

EPS = 1e-9


def _ts(ns: int) -> pd.Timestamp:
    return pd.Timestamp(ns, unit="ns", tz="UTC")


def time_ns(frame: pd.DataFrame) -> np.ndarray:
    """Bar open times as int64 UTC nanoseconds."""
    if frame.empty:
        return np.zeros(0, dtype=np.int64)
    return pd.DatetimeIndex(frame["time"]).as_unit("ns").asi8.astype(np.int64)


@dataclass(frozen=True)
class _Bars:
    t: np.ndarray
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray  # noqa: E741
    c: np.ndarray
    spread: np.ndarray

    @classmethod
    def of(cls, frame: pd.DataFrame) -> _Bars:
        spread = frame["spread"].to_numpy(dtype=np.int64) if "spread" in frame.columns else np.zeros(len(frame), np.int64)
        return cls(t=time_ns(frame), o=frame["open"].to_numpy(dtype=float), h=frame["high"].to_numpy(dtype=float),
                   l=frame["low"].to_numpy(dtype=float), c=frame["close"].to_numpy(dtype=float), spread=spread)


@dataclass
class _WorkingOrder:
    order: PlaceOrder
    placed_ns: int
    live_from_ns: int
    activated_ns: int | None
    est_risk_usd: float | None = None


@dataclass
class _OpenPosition:
    position_id: int
    order: PlaceOrder
    placed_ns: int
    activated_ns: int | None
    entry_ns: int
    entry_price: float
    sl: float | None
    tp: float | None
    spread_price: float
    spread_source: str
    gap_fill: bool
    entry_seq: int
    initial_risk_usd: float | None
    initial_sl: float | None = None
    initial_tp: float | None = None
    best_r: float = 0.0  # best favourable excursion after the entry bar, in R (trail only)
    reached_r: float = 0.0  # last trail step applied
    trail_steps: int = 0
    volume: float = 0.0  # CURRENT open volume (the order's volume until a partial close)
    best_px: float | None = None  # P12: best favourable price after the entry bar (management rules only)
    be_done: bool = False
    partial_done: bool = False

    def current_risk_usd(self, contract_size: float) -> float | None:
        """Gross USD still at risk at the current SL (0 when it is at/beyond the entry)."""
        if self.sl is None:
            return None
        sign = side_sign(self.order.side)
        return max(0.0, (self.entry_price - self.sl) * sign) * contract_size * self.volume


def _day(ns: int):  # noqa: ANN202 - datetime.date
    return _ts(ns).date()


class SystemSession:
    """Incremental execution of one trading system (see module docstring)."""

    def __init__(self, system: TradingSystem, params: Mapping[str, Any], inputs: Mapping[str, LoadedInput],
                 run: RunSpec, *, day_carry_pnl: float = 0.0, day_limit_usd: float = 0.0,
                 entry_filter: EntryFilter | None = None, entries_until: pd.Timestamp | None = None) -> None:
        self.system = system
        self.params = dict(params)
        self.run = run
        self.costs = run.costs
        self.decision_tf: Timeframe = system.decision_timeframe
        self.fill_tf: Timeframe = system.fill_timeframe
        self.state = system.new_state(self.params, inputs, run)
        self._start_ns = int(run.start.value)
        self._end_ns = int(run.end.value)
        self._entries_until_ns = None if entries_until is None else int(pd.Timestamp(entries_until).value)
        self.entry_end_refused = 0  # orders refused / withdrawn because the end time of new entries was reached
        self._orders: dict[str, _WorkingOrder] = {}
        self._used_ids: set[str] = set()
        self._positions: dict[int, _OpenPosition] = {}
        self._next_position_id = 1
        self._seq = 0
        self._cursor_ns = self._start_ns  # fill bars with open < cursor are done
        self._decision_cursor_ns = self._start_ns  # decision bars with open < this are done
        self._last_decision_close_ns: int | None = None
        self._pending_closes: dict[int, tuple[str, int]] = {}  # position id -> (reason, first fill bar open ns)
        self._pending_partials: list[tuple[ClosePartial, int]] = []  # (action, first fill bar open ns)
        self._in_bar = False  # a fill bar is being processed
        self._pending_sl: list[ModifyPosition] = []  # SL moves requested during the current fill bar
        self._be_pending: set[int] = set()  # P12: positions whose break-even move is queued in ``_pending_sl``
        # trail groups: group -> (member position ids, best favourable price since the members last changed)
        self._group_best: dict[str, tuple[tuple[int, ...], float]] = {}
        self._last_bar: tuple[int, float] | None = None  # (open ns, close) of the last processed fill bar
        self.trades: list[TradeRecord] = []
        self.events: list[Event] = []
        # Every order that became WORKING, in order, with its placement time (refused/instantly expired orders are
        # not here; they produce a Cancelled/Expired event). The live runner reads it to report each suggestion
        # exactly once, even when one catch-up sync places and fills an order. Pure record: no effect on trading.
        self.placed_log: list[tuple[PlaceOrder, pd.Timestamp]] = []
        self.orders_placed = 0
        self.account = AccountConfig.from_params(self.params)
        self.balance = self.account.initial_balance
        # shared daily account loss limit (live runner only; 0 = off, so backtests are unchanged): applies to the
        # UTC day of the run start, with the loss of that day's earlier sessions carried in
        self.guard = DailyAccountGuard(self.account, carry_pnl=float(day_carry_pnl),
                                       day_limit_usd=max(0.0, float(day_limit_usd)), limit_day=_day(self._start_ns))
        self.guard_refused = 0
        self.risk_refused = 0
        self.day_risk_refused = 0
        self.hedge_refused = 0  # orders refused / cancelled by the "no hedging" account rule
        self.entry_filter = entry_filter  # news pause (P9); None = off
        self.pause_refused = 0  # new signals refused by the news pause
        self.ai_refused = 0  # orders refused by the AI news layer (P13; ``review`` hook of the entry filter)
        self.ai_reduced = 0  # orders whose volume the AI news layer made smaller
        self.max_concurrent = 0
        self.decision_bars = 0
        self.fill_bars = 0
        self.fallback_fill_bars = 0
        self.finished = False
        self._dev = is_dev_mode()

    # ------------------------------------------------------------------------------------ public API
    @property
    def ambiguous_count(self) -> int:
        return sum(1 for t in self.trades if t.ambiguous)

    def pending_views(self) -> tuple[OrderView, ...]:
        return tuple(
            OrderView(order_id=w.order.order_id, kind=w.order.kind, side=w.order.side, price=w.order.price,
                      tag=w.order.tag, ref=w.order.ref, placed_at=_ts(w.placed_ns),
                      expires_at=w.order.expires_at, activated=w.activated_ns is not None)
            for w in self._orders.values())

    def position_views(self) -> tuple[PositionView, ...]:
        return tuple(
            PositionView(position_id=p.position_id, order_id=p.order.order_id, side=p.order.side,
                         volume=p.volume, entry_time=_ts(p.entry_ns), entry_price=p.entry_price,
                         sl=p.sl, tp=p.tp, tag=p.order.tag, ref=p.order.ref)
            for p in self._positions.values())

    def open_risk_usd(self) -> float:
        """Initial risk of the open positions + estimated risk of the working orders (USD, gross)."""
        total = 0.0
        for p in self._positions.values():
            risk = p.current_risk_usd(self.costs.contract_size)
            if risk is not None:
                total += risk
        for w in self._orders.values():
            if w.est_risk_usd is not None:
                total += w.est_risk_usd
        return total

    def risk_budget_usd(self) -> float | None:
        return self.account.risk_budget(self.balance)

    @property
    def last_price(self) -> float | None:
        """Close of the last processed fill bar."""
        return None if self._last_bar is None else self._last_bar[1]

    def advance(self, frames: Mapping[Timeframe, pd.DataFrame], until: pd.Timestamp) -> int:
        """Live: process the fill bars that closed by ``until`` and belong to the decision bar still forming.

        Never goes past the close of the next unprocessed decision bar (that decision must come first), so the
        result equals the batch ``sync``. Returns the number of fill bars processed."""
        if self.finished:
            raise RuntimeError("session already finished")
        dec_delta = self.decision_tf.seconds * 10**9
        fill_delta = self.fill_tf.seconds * 10**9
        base = self._last_decision_close_ns if self._last_decision_close_ns is not None else self._start_ns
        limit_ns = min(base + dec_delta, self._end_ns)  # fill bars with open < limit precede the next decision
        until_ns = min(int(pd.Timestamp(until).value), self._end_ns)
        fill = _Bars.of(frames[self.fill_tf])
        j0 = int(np.searchsorted(fill.t, max(self._cursor_ns, self._start_ns), side="left"))
        done = 0
        j = j0
        while j < len(fill.t) and fill.t[j] < limit_ns and fill.t[j] + fill_delta <= until_ns:
            self._fill_bar(int(fill.t[j]), fill.o[j], fill.h[j], fill.l[j], fill.c[j], int(fill.spread[j]))
            self._cursor_ns = int(fill.t[j]) + fill_delta
            done += 1
            j += 1
        if self._dev and done:
            logger.debug("advance: %d %s bar(s) to %s (limit %s)", done, self.fill_tf.value, _ts(self._cursor_ns),
                         _ts(limit_ns))
        return done

    def sync(self, frames: Mapping[Timeframe, pd.DataFrame], until: pd.Timestamp) -> int:
        """Process every not-yet-processed decision bar that closed at or before ``until`` (and ``run.end``)."""
        if self.finished:
            raise RuntimeError("session already finished")
        until_ns = min(int(pd.Timestamp(until).value), self._end_ns)
        dec_frame = frames[self.decision_tf]
        fill_frame = frames[self.fill_tf]
        dec = _Bars.of(dec_frame)
        fill = _Bars.of(fill_frame)
        dec_delta = self.decision_tf.seconds * 10**9
        fill_delta = self.fill_tf.seconds * 10**9
        close_ns = {tf: time_ns(f) + tf.seconds * 10**9 for tf, f in frames.items()}

        processed = 0
        i = int(np.searchsorted(dec.t, max(self._decision_cursor_ns, self._start_ns), side="left"))
        while i < len(dec.t) and dec.t[i] + dec_delta <= until_ns:
            d_open = int(dec.t[i])
            d_close = d_open + dec_delta
            # 1) fill bars up to the decision close
            j0 = int(np.searchsorted(fill.t, max(self._cursor_ns, self._start_ns), side="left"))
            j1 = int(np.searchsorted(fill.t, d_close - fill_delta, side="right"))
            for j in range(j0, j1):
                self._fill_bar(int(fill.t[j]), fill.o[j], fill.h[j], fill.l[j], fill.c[j], int(fill.spread[j]))
            # fill bars inside this decision bar, processed now or earlier by ``advance``
            inside = j1 - int(np.searchsorted(fill.t, d_open, side="left"))
            if inside <= 0:
                # No fill-timeframe data inside this decision bar: use the decision bar itself (conservative
                # ambiguous-candle rule applies to it).
                self.fallback_fill_bars += 1
                if self._dev:
                    logger.debug("no %s bars inside %s bar %s: decision bar used as fill bar", self.fill_tf.value,
                                 self.decision_tf.value, _ts(d_open))
                self._fill_bar(d_open, dec.o[i], dec.h[i], dec.l[i], dec.c[i], int(dec.spread[i]))
            self._cursor_ns = max(self._cursor_ns, d_close)
            # 2) decision at the close
            self._decide(i, d_open, d_close, dec, dec_frame, frames, close_ns)
            self._decision_cursor_ns = d_open + 1
            self._last_decision_close_ns = d_close
            processed += 1
            i += 1
        return processed

    def finish(self, frames: Mapping[Timeframe, pd.DataFrame], end: pd.Timestamp | None = None, *,
               exit_reason: str = EXIT_END_OF_DATA, cancel_reason: str = CANCEL_END_OF_DATA) -> None:
        """Process the remaining fill bars up to ``end`` and close everything (``END_OF_DATA``; a backtest window that
        ends before the day passes ``WINDOW_END`` / ``window_end``). Bars at or after ``end`` are never read."""
        if self.finished:
            return
        end_ns = min(int(pd.Timestamp(end).value) if end is not None else self._end_ns, self._end_ns)
        fill = _Bars.of(frames[self.fill_tf])
        fill_delta = self.fill_tf.seconds * 10**9
        j0 = int(np.searchsorted(fill.t, max(self._cursor_ns, self._start_ns), side="left"))
        j1 = int(np.searchsorted(fill.t, end_ns - fill_delta, side="right"))
        for j in range(j0, j1):
            self._fill_bar(int(fill.t[j]), fill.o[j], fill.h[j], fill.l[j], fill.c[j], int(fill.spread[j]))
        if j1 > j0:
            self._cursor_ns = int(fill.t[j1 - 1]) + fill_delta
        if self._last_bar is not None:
            last_ns, last_close = self._last_bar
            for pid in list(self._positions):
                self._close(self._positions[pid], last_ns, last_close, exit_reason, ambiguous=False)
        else:
            last_ns = self._start_ns
        for oid in list(self._orders):
            self._cancel(oid, last_ns, cancel_reason)
        self.finished = True

    # ----------------------------------------------------------------------------------- internals
    def _decide(self, i: int, d_open: int, d_close: int, dec: _Bars, dec_frame: pd.DataFrame,
                frames: Mapping[Timeframe, pd.DataFrame], close_ns: Mapping[Timeframe, np.ndarray]) -> None:
        self._withdraw_after_entry_end(d_close)
        now = _ts(d_close)
        bar = {"time": _ts(d_open), "open": float(dec.o[i]), "high": float(dec.h[i]), "low": float(dec.l[i]),
               "close": float(dec.c[i]), "spread": int(dec.spread[i])}
        ctx = BarContext(now=now, symbol=self.run.symbol, decision_timeframe=self.decision_tf, index=i, bar=bar,
                         pending=self.pending_views(), positions=self.position_views(), frames=frames,
                         close_ns=close_ns, balance=self.balance, entries_blocked=self.guard.blocked(_day(d_open)))
        actions = self.system.on_bar_close(self.state, ctx) or []
        self.decision_bars += 1
        if self._dev:
            logger.debug("decision %s close=%.5f pending=%d open=%d -> %d action(s)", now, bar["close"],
                         len(ctx.pending), len(ctx.positions), len(actions))
        self._apply(actions, d_close, live_from_ns=d_close, day_ns=d_open, decision=True)

    def _apply(self, actions: list[Action], at_ns: int, live_from_ns: int, day_ns: int | None = None,
               decision: bool = False) -> None:
        # news pause: only the orders of a decision (new signals) are checked; one lookup per decision
        pause = (self.entry_filter.blocked(_ts(at_ns)) if decision and self.entry_filter is not None
                 and any(isinstance(a, PlaceOrder) for a in actions) else None)
        review = getattr(self.entry_filter, "review", None) if self.entry_filter is not None else None
        for action in actions:
            if isinstance(action, PlaceOrder):
                if action.order_id in self._used_ids:
                    raise ValueError(f"duplicate order_id {action.order_id!r}")
                self._used_ids.add(action.order_id)
                self.orders_placed += 1
                if self._entries_over(at_ns):
                    self.entry_end_refused += 1
                    if self._dev:
                        logger.debug("order %s refused at %s: end of new entries", action.order_id, _ts(at_ns))
                    self._emit(Cancelled(order_id=action.order_id, time=_ts(at_ns), reason=CANCEL_ENTRY_END,
                                         tag=action.tag, ref=action.ref), at_ns)
                    continue
                if pause is not None:
                    self.pause_refused += 1
                    if self._dev:
                        logger.debug("order %s refused at %s: news pause %s .. %s (%s)", action.order_id,
                                     _ts(at_ns), pause.start, pause.end, pause.label_fa())
                    self._emit(Cancelled(order_id=action.order_id, time=_ts(at_ns), reason=CANCEL_NEWS_PAUSE,
                                         tag=action.tag, ref=action.ref), at_ns)
                    continue
                if review is not None:  # P13: may only refuse or shrink, never enlarge
                    verdict = review(action, _ts(at_ns), decision=decision,
                                     lot_step=float(self.params.get("lot_step") or 0.01),
                                     min_lot=float(self.params.get("min_lot") or 0.01))
                    if isinstance(verdict, Verdict) and verdict.refuse:
                        self.ai_refused += 1
                        if self._dev:
                            logger.debug("order %s refused at %s by the AI news layer: %s", action.order_id,
                                         _ts(at_ns), verdict.refuse)
                        self._emit(Cancelled(order_id=action.order_id, time=_ts(at_ns), reason=verdict.refuse,
                                             tag=action.tag, ref=action.ref), at_ns)
                        continue
                    if (isinstance(verdict, Verdict) and verdict.volume is not None
                            and 0 < float(verdict.volume) < action.volume - EPS):
                        if self._dev:
                            logger.debug("order %s volume %.2f -> %.2f by the AI news layer", action.order_id,
                                         action.volume, float(verdict.volume))
                        action = dataclasses.replace(action, volume=float(verdict.volume),
                                                     meta={**action.meta, "ai_volume_from": action.volume})
                        self.ai_reduced += 1
                if self.guard.blocked(_day(at_ns if day_ns is None else day_ns)):
                    self.guard_refused += 1
                    if self._dev:
                        logger.debug("order %s refused: daily account guard active", action.order_id)
                    self._emit(Cancelled(order_id=action.order_id, time=_ts(at_ns), reason=CANCEL_ACCOUNT_GUARD,
                                         tag=action.tag, ref=action.ref), at_ns)
                    continue
                if action.expires_at is not None and int(pd.Timestamp(action.expires_at).value) <= at_ns:
                    self._emit(Expired(order_id=action.order_id, time=_ts(at_ns), tag=action.tag, ref=action.ref),
                               at_ns)
                    continue
                if action.kind == "MARKET" and self._hedges(action.side):
                    self.hedge_refused += 1
                    if self._dev:
                        logger.debug("order %s refused: no hedging and a %s position is open", action.order_id,
                                     "sell" if action.side == "buy" else "buy")
                    self._emit(Cancelled(order_id=action.order_id, time=_ts(at_ns), reason=CANCEL_NO_HEDGE,
                                         tag=action.tag, ref=action.ref), at_ns)
                    continue
                est_risk = self._estimate_risk(action)
                budget = self.account.risk_budget(self.balance)
                if budget is not None:
                    used = self.open_risk_usd()
                    if est_risk is None or used + est_risk > budget + EPS:
                        self.risk_refused += 1
                        if self._dev:
                            logger.debug("order %s refused: open risk %.2f + %s > budget %.2f (%.2f%% of %.2f)",
                                         action.order_id, used, None if est_risk is None else round(est_risk, 2),
                                         budget, self.account.max_open_risk_pct, self.balance)
                        self._emit(Cancelled(order_id=action.order_id, time=_ts(at_ns), reason=CANCEL_RISK_BUDGET,
                                             tag=action.tag, ref=action.ref), at_ns)
                        continue
                day = _day(at_ns if day_ns is None else day_ns)
                floors = self.guard.loss_floors(day, self.balance) if self.account.daily_stop_open_risk else []
                if floors:  # session stop and/or shared daily limit: the tighter (higher) floor decides
                    _, day_pnl = self.guard.today(day, self.balance)
                    limit = max(floors)
                    worst = day_pnl - self.open_risk_usd() - (est_risk or 0.0) - self._order_costs(action)
                    if est_risk is None or worst <= limit + EPS:
                        self.day_risk_refused += 1
                        if self._dev:
                            logger.debug("order %s refused: day worst case %.2f (closed %.2f, open risk %.2f, new %s) "
                                         "<= daily stop %.2f", action.order_id, worst, day_pnl, self.open_risk_usd(),
                                         est_risk, limit)
                        self._emit(Cancelled(order_id=action.order_id, time=_ts(at_ns), reason=CANCEL_DAY_RISK,
                                             tag=action.tag, ref=action.ref), at_ns)
                        continue
                self._orders[action.order_id] = _WorkingOrder(order=action, placed_ns=at_ns,
                                                              live_from_ns=live_from_ns, activated_ns=None,
                                                              est_risk_usd=est_risk)
                self.placed_log.append((action, _ts(at_ns)))
                if self._dev:
                    logger.debug("order placed %s %s %s %s @ %s sl=%s/%s tp=%s/%s activate_within=%s expires=%s "
                                 "tag=%s ref=%s: %s", action.order_id, action.kind, action.side, action.volume,
                                 action.price, action.sl, action.sl_distance, action.tp, action.tp_distance,
                                 action.activate_within, action.expires_at, action.tag, action.ref, action.reason_fa)
            elif isinstance(action, CancelOrder):
                self._cancel(action.order_id, at_ns, action.reason)
            elif isinstance(action, ClosePosition):
                if action.position_id in self._positions and action.position_id not in self._pending_closes:
                    self._pending_closes[action.position_id] = (action.reason, live_from_ns)
                    if self._dev:
                        logger.debug("close requested for position %d at %s (%s)", action.position_id, _ts(at_ns),
                                     action.reason)
                elif self._dev:
                    logger.debug("close ignored: position %d is not open", action.position_id)
            elif isinstance(action, ClosePartial):
                if action.position_id in self._positions:
                    self._pending_partials.append((action, live_from_ns))
                    if self._dev:
                        logger.debug("partial close requested for position %d: %s lot at %s (%s)", action.position_id,
                                     action.volume, _ts(at_ns), action.reason)
                elif self._dev:
                    logger.debug("partial close ignored: position %d is not open", action.position_id)
            elif isinstance(action, ModifyPosition):
                if self._in_bar:
                    self._pending_sl.append(action)
                else:
                    self._move_sl(action, at_ns)
            else:
                raise TypeError(f"unknown action {action!r}")

    def _move_sl(self, action: ModifyPosition, at_ns: int) -> None:
        pos = self._positions.get(action.position_id)
        sl = round(float(action.sl), self.costs.digits)
        if pos is None or (pos.sl is not None and (sl - pos.sl) * side_sign(pos.order.side) <= EPS):
            if self._dev:
                logger.debug("sl move ignored: position %d -> %.5f (%s)", action.position_id, sl,
                             "not open" if pos is None else f"current sl {pos.sl}")
            return
        prev = pos.sl
        pos.sl = sl
        pos.trail_steps += 1
        if self._dev:
            logger.debug("sl moved %s pos %d at %s: %s -> %.5f (reached %.2fR)", pos.order.order_id, pos.position_id,
                         _ts(at_ns), prev, sl, action.reached_r)
        self._emit(Modified(order_id=pos.order.order_id, position_id=pos.position_id, time=_ts(at_ns),
                            side=pos.order.side, reached_r=float(action.reached_r),
                            level=sl if action.level is None else float(action.level), sl=sl, tp=pos.tp, prev_sl=prev,
                            prev_tp=pos.tp, tag=pos.order.tag, ref=pos.order.ref), at_ns)

    def _hedges(self, side: str) -> bool:
        """True when the "no hedging" rule is on and a position of the opposite side is open."""
        return self.account.no_hedge and any(p.order.side != side for p in self._positions.values())

    def _estimate_risk(self, order: PlaceOrder) -> float | None:
        """Gross USD risk of an order at placement (``None`` = unknown: no stop-loss or no reference price)."""
        size = self.costs.contract_size * order.volume
        if order.sl_distance is not None and order.sl is None:
            return order.sl_distance * size
        if order.sl is None:
            return None
        ref = order.price if order.kind != "MARKET" else self.last_price
        if ref is None:
            return None
        return abs(ref - order.sl) * size

    def _order_costs(self, order: PlaceOrder) -> float:
        """Estimated round-trip costs of an order (fallback spread + commission), USD."""
        _, spread, commission, _ = self.costs.pnl(order.side, 0.0, 0.0, order.volume, self.costs.fallback_spread)
        return spread + commission

    def _cancel(self, order_id: str, at_ns: int, reason: str) -> None:
        working = self._orders.pop(order_id, None)
        if working is None:
            if self._dev:
                logger.debug("cancel ignored: order %s is not working", order_id)
            return
        if self._dev:
            logger.debug("order cancelled %s at %s (%s)", order_id, _ts(at_ns), reason)
        self._emit(Cancelled(order_id=order_id, time=_ts(at_ns), reason=reason, tag=working.order.tag,
                             ref=working.order.ref), at_ns)

    def _entries_over(self, ns: int) -> bool:
        return self._entries_until_ns is not None and ns >= self._entries_until_ns

    def _withdraw_after_entry_end(self, at_ns: int) -> None:
        """From the end time of new entries on nothing may fill any more: withdraw every working order."""
        if self._orders and self._entries_over(at_ns):
            for oid in list(self._orders):
                if oid in self._orders:
                    self.entry_end_refused += 1
                    self._cancel(oid, at_ns, CANCEL_ENTRY_END)

    def _emit(self, event: Event, at_ns: int) -> None:
        self.events.append(event)
        actions = self.system.on_event(self.state, event) or []
        if actions:
            self._apply(actions, at_ns, live_from_ns=at_ns + 1, day_ns=at_ns)

    def _fill_bar(self, t: int, o: float, h: float, l: float, c: float, spread_points: int) -> None:  # noqa: E741
        self.fill_bars += 1
        self._withdraw_after_entry_end(t)  # before the bar: an order must not fill at or after the end time
        self._in_bar = True
        # 0) expiries
        for oid in list(self._orders):
            working = self._orders.get(oid)
            if working is None or working.order.expires_at is None:
                continue
            if int(pd.Timestamp(working.order.expires_at).value) <= t:
                del self._orders[oid]
                if self._dev:
                    logger.debug("order expired %s at %s", oid, _ts(t))
                self._emit(Expired(order_id=oid, time=_ts(t), tag=working.order.tag, ref=working.order.ref), t)
        # 1) exits of positions opened earlier (requested market closes first, at the open)
        for pid in list(self._positions):
            pos = self._positions.get(pid)
            if pos is None:
                continue
            close_req = self._pending_closes.get(pid)
            if close_req is not None and close_req[1] <= t:
                del self._pending_closes[pid]
                self._close(pos, t, float(o), close_req[0], False)
                continue
            if self._pending_partials:
                self._requested_partials(pos, t, float(o))
            hit = self._exit_check(pos, o, h, l)
            if hit is not None:
                price, reason, ambiguous = hit
                self._close(pos, t, price, reason, ambiguous)
            else:
                if pos.order.trail is not None:
                    self._trail(pos, t, h, l)
                if pos.order.manage is not None and pos.order.manage.active and pid in self._positions:
                    self._manage(pos, t, h, l, c)
        # 2) fills
        for oid in list(self._orders):
            working = self._orders.get(oid)
            if working is None or working.live_from_ns > t:
                continue
            filled = self._fill_check(working, t, o, h, l)
            if filled is None:
                continue
            price, gap = float(filled[0]), bool(filled[1])
            if self._hedges(working.order.side):  # the order would open against an open position: withdrawn
                self.hedge_refused += 1
                if self._dev:
                    logger.debug("order %s cancelled at %s: its fill would hedge an open position", oid, _ts(t))
                self._cancel(oid, t, CANCEL_NO_HEDGE)
                continue
            del self._orders[oid]
            pos = self._open(working, t, price, gap, spread_points)
            # entry bar: only the stop-loss is checked (conservative, flagged ambiguous)
            if pos.sl is not None and pos.position_id in self._positions:
                sl_hit = l <= pos.sl + EPS if pos.order.side == "buy" else h >= pos.sl - EPS
                if sl_hit:
                    beyond = pos.sl >= pos.entry_price if pos.order.side == "buy" else pos.sl <= pos.entry_price
                    # filled at/through an absolute stop: out at the fill price (never a phantom gain)
                    self._close(pos, t, pos.entry_price if beyond else pos.sl, EXIT_SL, ambiguous=not beyond)
        # 3) SL moves requested during this bar act from the next one (several for one position: the tightest wins)
        self._in_bar = False
        moves, self._pending_sl = self._pending_sl, []
        best: dict[int, ModifyPosition] = {}
        for m in moves:
            pos_m = self._positions.get(m.position_id)
            if pos_m is None:
                continue
            old = best.get(m.position_id)
            if old is None or (m.sl - old.sl) * side_sign(pos_m.order.side) > 0:
                best[m.position_id] = m
        for pid_be in self._be_pending:
            pos_be = self._positions.get(pid_be)
            if pos_be is not None:
                pos_be.be_done = True  # its break-even move (or a tighter one) is applied below; once per position
        self._be_pending = set()
        for m in best.values():
            self._move_sl(m, t)
        self._last_bar = (t, float(c))

    def _activation_distance(self, order: PlaceOrder, h: float, l: float) -> float:  # noqa: E741
        """How far the bar path stayed from the order price on the side price comes from (<= 0 = touched)."""
        assert order.price is not None
        approach_from_above = (order.kind == "LIMIT") == (order.side == "buy")
        return l - order.price if approach_from_above else order.price - h

    def _fill_check(self, working: _WorkingOrder, t: int, o: float, h: float, l: float  # noqa: E741
                    ) -> tuple[float, bool] | None:
        order = working.order
        if order.kind == "MARKET":
            return float(o), False
        assert order.price is not None
        p = order.price
        if working.activated_ns is None:
            if order.activate_within is None or self._activation_distance(order, h, l) < order.activate_within - EPS:
                working.activated_ns = t
                if self._dev and order.activate_within is not None:
                    logger.debug("order activated %s at %s (within %.2f of %.5f)", order.order_id, _ts(t),
                                 order.activate_within, p)
            else:
                return None
        buy = order.side == "buy"
        if order.kind == "LIMIT":
            if (o <= p + EPS) if buy else (o >= p - EPS):
                return float(o), (o < p - EPS) if buy else (o > p + EPS)
            if (l <= p + EPS) if buy else (h >= p - EPS):
                return float(p), False
            return None
        # STOP
        if (o >= p - EPS) if buy else (o <= p + EPS):
            return float(o), (o > p + EPS) if buy else (o < p - EPS)
        if (h >= p - EPS) if buy else (l <= p + EPS):
            return float(p), False
        return None

    def _open(self, working: _WorkingOrder, t: int, price: float, gap: bool, spread_points: int) -> _OpenPosition:
        order = working.order
        sign = side_sign(order.side)
        digits = self.costs.digits
        sl = order.sl if order.sl is not None else (
            round(price - sign * order.sl_distance, digits) if order.sl_distance is not None else None)
        if order.tp is not None:
            tp = order.tp
        elif order.tp_distance is not None:
            tp = round(price + sign * order.tp_distance, digits)
        elif order.tp_r_multiple is not None and sl is not None and abs(price - sl) > EPS:
            tp = round(price + sign * order.tp_r_multiple * abs(price - sl), digits)
        else:
            tp = None
        risk = abs(price - sl) * self.costs.contract_size * order.volume if sl is not None else None
        if order.trail is not None and (sl is None or abs(price - sl) <= EPS):
            if self._dev:
                logger.debug("trail of %s disabled: no positive initial risk (fill %.5f sl %s)", order.order_id,
                             price, sl)
        spread_price, source = self.costs.spread_price(spread_points)
        self._seq += 1
        pos = _OpenPosition(position_id=self._next_position_id, order=order, placed_ns=working.placed_ns,
                            activated_ns=working.activated_ns, entry_ns=t, entry_price=float(price), sl=sl, tp=tp,
                            spread_price=spread_price, spread_source=source, gap_fill=gap, entry_seq=self._seq,
                            initial_risk_usd=risk, initial_sl=sl, initial_tp=tp, volume=float(order.volume))
        self._next_position_id += 1
        self._positions[pos.position_id] = pos
        self.max_concurrent = max(self.max_concurrent, len(self._positions))
        if self._dev:
            logger.debug("filled %s %s %s @ %.5f%s sl=%s tp=%s spread=%.5f(%s) tag=%s ref=%s open=%d", order.order_id,
                         order.side, order.volume, price, " (gap at open)" if gap else "", sl, tp, spread_price, source,
                         order.tag, order.ref, len(self._positions))
        self._emit(Filled(order_id=order.order_id, position_id=pos.position_id, time=_ts(t), price=float(price),
                          side=order.side, sl=sl, tp=tp, tag=order.tag, ref=order.ref, gap_fill=gap), t)
        return pos

    def _exit_check(self, pos: _OpenPosition, o: float, h: float, l: float  # noqa: E741
                    ) -> tuple[float, str, bool] | None:
        buy = pos.order.side == "buy"
        sl, tp = pos.sl, pos.tp
        tp_reason = pos.order.tp_reason
        sl_reason = EXIT_TRAIL if pos.trail_steps > 0 and sl != pos.initial_sl else EXIT_SL
        if sl is not None and ((o <= sl + EPS) if buy else (o >= sl - EPS)):
            return float(o), sl_reason, False  # opened at/through the stop: exit at the open
        if tp is not None and ((o >= tp - EPS) if buy else (o <= tp + EPS)):
            return float(o), tp_reason, False  # opened at/through the target: exit at the open
        sl_hit = sl is not None and ((l <= sl + EPS) if buy else (h >= sl - EPS))
        tp_hit = tp is not None and ((h >= tp - EPS) if buy else (l <= tp + EPS))
        if sl_hit:
            assert sl is not None
            return float(sl), sl_reason, tp_hit  # both touched -> stop first, ambiguous
        if tp_hit:
            assert tp is not None
            return float(tp), tp_reason, False
        return None

    def _trail(self, pos: _OpenPosition, t: int, h: float, l: float) -> None:  # noqa: E741
        """R-step trail after the exits of bar ``t`` (see :class:`~alpha_engine.systems.orders.RTrail`)."""
        trail = pos.order.trail
        assert trail is not None
        if pos.initial_sl is None:
            return
        buy = pos.order.side == "buy"
        sign = 1 if buy else -1
        group = pos.order.trail_group
        if group is None:
            entry = pos.entry_price
            r_dist = abs(pos.entry_price - pos.initial_sl)
            best_price = h if buy else l
        else:
            # one signal's open legs: weighted entry / initial SL; the excursion counts only bars since the members
            # last changed (a new leg moves the average: older highs/lows are not measured from it)
            members = [p for p in self._positions.values() if p.order.trail_group == group and p.initial_sl is not None]
            vol = sum(p.volume for p in members)
            if vol <= EPS:
                return
            entry = sum(p.entry_price * p.volume for p in members) / vol
            r_dist = abs(entry - sum(p.initial_sl * p.volume for p in members) / vol)  # type: ignore[operator]
            ids = tuple(sorted(p.position_id for p in members))
            seen = self._group_best.get(group)
            best_price = h if buy else l
            if seen is not None and seen[0] == ids:
                best_price = max(seen[1], h) if buy else min(seen[1], l)
            self._group_best[group] = (ids, float(best_price))
        if r_dist <= EPS:
            return
        excursion = ((best_price - entry) if buy else (entry - best_price)) / r_dist
        if excursion > pos.best_r:
            pos.best_r = float(excursion)
        reached = np.floor(excursion / trail.step_r + 1e-9) * trail.step_r
        if reached < trail.step_r - EPS or reached <= pos.reached_r + EPS:
            return
        digits = self.costs.digits
        prev_sl, prev_tp = pos.sl, pos.tp
        new_sl = round(entry + sign * (reached - trail.lock_lag_r) * r_dist, digits)
        if pos.sl is None or (new_sl > pos.sl + EPS if buy else new_sl < pos.sl - EPS):
            pos.sl = new_sl
        if trail.tp_extend and reached >= trail.tp_extend_from_r - EPS:
            new_tp = round(entry + sign * (reached + trail.tp_ahead_r) * r_dist, digits)
            if pos.tp is None or (new_tp > pos.tp + EPS if buy else new_tp < pos.tp - EPS):
                pos.tp = new_tp
        pos.reached_r = float(reached)
        if pos.sl == prev_sl and pos.tp == prev_tp:
            return
        pos.trail_steps += 1
        level = round(entry + sign * reached * r_dist, digits)
        if self._dev:
            logger.debug("trail %s pos %d at %s: reached %.2fR (%.5f, best %.2fR) sl %s->%s tp %s->%s",
                         pos.order.order_id, pos.position_id, _ts(t), reached, level, pos.best_r, prev_sl, pos.sl,
                         prev_tp, pos.tp)
        self._emit(Modified(order_id=pos.order.order_id, position_id=pos.position_id, time=_ts(t),
                            side=pos.order.side, reached_r=float(reached), level=level, sl=pos.sl, tp=pos.tp,
                            prev_sl=prev_sl, prev_tp=prev_tp, tag=pos.order.tag, ref=pos.order.ref), t)

    def _close(self, pos: _OpenPosition, t: int, price: float, reason: str, ambiguous: bool) -> None:
        self._positions.pop(pos.position_id, None)
        self._pending_closes.pop(pos.position_id, None)
        ambiguous = bool(ambiguous)  # numpy comparisons yield numpy.bool_
        price = float(price)
        order = pos.order
        partly = abs(pos.volume - order.volume) > EPS  # a partial close took some volume earlier
        gross, spread_cost, comm, net = self.costs.pnl(order.side, pos.entry_price, price, pos.volume,
                                                       pos.spread_price)
        risk = pos.initial_risk_usd
        if partly and risk is not None:
            risk = risk * pos.volume / order.volume
        self._seq += 1
        trade = TradeRecord(
            trade_id=len(self.trades) + 1, order_id=order.order_id, tag=order.tag, ref=order.ref, side=order.side,
            volume=pos.volume, placed_at=_ts(pos.placed_ns),
            activated_at=None if pos.activated_ns is None else _ts(pos.activated_ns),
            entry_time=_ts(pos.entry_ns), entry_price=pos.entry_price, sl=pos.sl, tp=pos.tp, exit_time=_ts(t),
            exit_price=float(price), exit_reason=reason, gross_pnl=gross, spread_cost=spread_cost, commission=comm,
            net_pnl=net, ambiguous=ambiguous, gap_fill=pos.gap_fill, entry_spread_price=pos.spread_price,
            spread_source=pos.spread_source,  # type: ignore[arg-type]
            entry_seq=pos.entry_seq, exit_seq=self._seq,
            meta={**dict(order.meta), "rest_after_partial": True} if partly else dict(order.meta),
            initial_risk_usd=risk, initial_sl=pos.initial_sl, initial_tp=pos.initial_tp,
            max_favorable_r=round(pos.best_r, 4) if order.trail is not None else None, trail_steps=pos.trail_steps)
        self.trades.append(trade)
        balance_before = self.balance
        self.balance += net
        stop = self.guard.on_exit(_day(t), net, balance_before)
        if stop is not None:
            if self._dev:
                logger.debug("daily account guard: %s stop on %s (day pnl %.2f vs day-start balance %.2f): "
                             "%d working order(s) cancelled", stop, _day(t), self.guard.day_pnl,
                             self.guard.day_start_balance, len(self._orders))
            for oid in list(self._orders):
                self._cancel(oid, t, CANCEL_ACCOUNT_GUARD)
        if self._dev:
            logger.debug("exit %s %s @ %.5f reason=%s ambiguous=%s gross=%.2f net=%.2f tag=%s ref=%s",
                         order.order_id, order.side, price, reason, ambiguous, gross, net, order.tag, order.ref)
        if self._pending_partials:
            self._pending_partials = [x for x in self._pending_partials if x[0].position_id != pos.position_id]
        if order.manage_group is not None and reason == order.tp_reason:
            self._be_after_tp(pos)
        self._emit(Exited(order_id=order.order_id, position_id=pos.position_id, time=_ts(t), price=float(price),
                          reason=reason, side=order.side, tag=order.tag, ref=order.ref, net_pnl=net,
                          ambiguous=ambiguous), t)

    # ------------------------------------------------------------------------- P12 automatic management
    def _requested_partials(self, pos: _OpenPosition, t: int, o: float) -> None:
        """``ClosePartial`` actions that are due for ``pos``: closed at the bar OPEN (before its SL/TP checks)."""
        due = [(a, ns) for a, ns in self._pending_partials if a.position_id == pos.position_id and ns <= t]
        if not due:
            return
        self._pending_partials = [x for x in self._pending_partials if x not in due]
        for action, _ in due:
            if pos.position_id not in self._positions:
                return
            self._close_part(pos, t, o, float(action.volume), action.reason, float(action.min_lot))

    def _close_part(self, pos: _OpenPosition, t: int, price: float, volume: float, reason: str, min_lot: float,
                    step: float = 0.01) -> bool:
        """Close ``volume`` lots of ``pos`` at ``price``; False (nothing done) when it would leave < ``min_lot``."""
        volume = round(math.floor(volume / step + 1e-9) * step, 8)
        rest = round(pos.volume - volume, 8)
        if volume < min_lot - EPS or rest < min_lot - EPS:
            if self._dev:
                logger.debug("partial close of %s pos %d skipped: %.2f of %.2f lot leaves too little (min %.2f)",
                             pos.order.order_id, pos.position_id, volume, pos.volume, min_lot)
            return False
        order = pos.order
        gross, spread_cost, comm, net = self.costs.pnl(order.side, pos.entry_price, float(price), volume,
                                                       pos.spread_price)
        self._seq += 1
        risk = None if pos.initial_risk_usd is None else pos.initial_risk_usd * volume / order.volume
        self.trades.append(TradeRecord(
            trade_id=len(self.trades) + 1, order_id=order.order_id, tag=order.tag, ref=order.ref, side=order.side,
            volume=volume, placed_at=_ts(pos.placed_ns),
            activated_at=None if pos.activated_ns is None else _ts(pos.activated_ns),
            entry_time=_ts(pos.entry_ns), entry_price=pos.entry_price, sl=pos.sl, tp=pos.tp, exit_time=_ts(t),
            exit_price=float(price), exit_reason=reason, gross_pnl=gross, spread_cost=spread_cost, commission=comm,
            net_pnl=net, ambiguous=False, gap_fill=pos.gap_fill, entry_spread_price=pos.spread_price,
            spread_source=pos.spread_source,  # type: ignore[arg-type]
            entry_seq=pos.entry_seq, exit_seq=self._seq, meta={**dict(order.meta), "partial": True},
            initial_risk_usd=risk, initial_sl=pos.initial_sl, initial_tp=pos.initial_tp,
            max_favorable_r=round(pos.best_r, 4) if order.trail is not None else None, trail_steps=pos.trail_steps))
        pos.volume = rest
        balance_before = self.balance
        self.balance += net
        stop = self.guard.on_exit(_day(t), net, balance_before)
        if stop is not None:
            for oid in list(self._orders):
                self._cancel(oid, t, CANCEL_ACCOUNT_GUARD)
        if self._dev:
            logger.debug("partial close %s pos %d at %s: %.2f lot @ %.5f (%s) net %.2f, %.2f lot left", order.order_id,
                         pos.position_id, _ts(t), volume, price, reason, net, rest)
        self._emit(PartialClosed(order_id=order.order_id, position_id=pos.position_id, time=_ts(t), price=float(price),
                                 volume=volume, remaining=rest, reason=reason, side=order.side, tag=order.tag,
                                 ref=order.ref, net_pnl=net), t)
        return True

    def _group_members(self, group: str | None, pos: _OpenPosition) -> list[_OpenPosition]:
        if group is None:
            return [pos]
        return [p for p in self._positions.values() if p.order.manage_group == group and p.initial_sl is not None
                and p.order.manage is not None]

    def _be_level(self, pos: _OpenPosition, members: list[_OpenPosition]) -> tuple[float, float, float]:
        """``(entry, R, SL)`` of the break-even move: own entry, or the members' volume-weighted entry (group)."""
        m = pos.order.manage
        assert m is not None and pos.initial_sl is not None
        vol = sum(p.volume for p in members)
        entry = sum(p.entry_price * p.volume for p in members) / vol
        r_dist = abs(entry - sum(p.initial_sl * p.volume for p in members) / vol)  # type: ignore[operator]
        lock = m.be_lock * r_dist if m.be_lock_in_r else m.be_lock
        sign = side_sign(pos.order.side)
        return entry, r_dist, round(entry + sign * lock, self.costs.digits)

    def _queue_be(self, members: list[_OpenPosition], sl: float, reached_r: float, level: float, close: float | None,
                  t: int) -> bool:
        """Queue the break-even SL for ``members`` (end of bar). False when it is not behind the market (``close``)."""
        sign = side_sign(members[0].order.side)
        if close is not None and (close - sl) * sign <= EPS:
            if self._dev:
                logger.debug("break-even %.5f not set at %s: the close %.5f is not beyond it (retried next bar)", sl,
                             _ts(t), close)
            return False
        for p in members:
            if p.be_done:
                continue
            action = ModifyPosition(p.position_id, sl, reached_r=reached_r, level=level)
            if self._in_bar:
                self._pending_sl.append(action)
                self._be_pending.add(p.position_id)
            else:
                p.be_done = True
                self._move_sl(action, t)
        return True

    def _be_after_tp(self, closed: _OpenPosition) -> None:
        """A position closed at its take-profit: the other open members of its group get the break-even SL."""
        group = closed.order.manage_group
        if group is None:
            return
        others = [p for p in self._group_members(group, closed)
                  if p.order.manage is not None and p.order.manage.be_after_tp and not p.be_done]
        if not others:
            return
        t = int(self._last_bar[0]) if self._last_bar is not None else self._start_ns
        if others[0].order.manage.be_group:  # type: ignore[union-attr]
            _, _, sl = self._be_level(others[0], others)
            self._queue_be(others, sl, 0.0, float(closed.tp or sl), None, t)
        else:
            for p in others:
                _, _, sl = self._be_level(p, [p])
                self._queue_be([p], sl, 0.0, float(closed.tp or sl), None, t)
        if self._dev:
            logger.debug("break-even after the TP of %s: %d member(s) of %s", closed.order.order_id, len(others), group)

    def _manage(self, pos: _OpenPosition, t: int, h: float, l: float, c: float) -> None:  # noqa: E741
        """P12 rules of one surviving position after the exits of bar ``t`` (see :class:`Management`)."""
        m = pos.order.manage
        assert m is not None
        if t <= pos.entry_ns or pos.initial_sl is None:
            return  # never on the entry bar
        buy = pos.order.side == "buy"
        sign = 1 if buy else -1
        bar_best = h if buy else l
        pos.best_px = bar_best if pos.best_px is None else (max(pos.best_px, h) if buy else min(pos.best_px, l))
        best = pos.best_px
        r_own = abs(pos.entry_price - pos.initial_sl)
        digits = self.costs.digits
        # 1) partial close at the bar close, once the trigger was reached
        if m.partial and not pos.partial_done:
            trigger = (pos.entry_price + sign * m.partial_at_r * r_own if m.partial_at_r is not None
                       else pos.entry_price + sign * float(m.partial_at_price or 0.0))
            if (best - trigger) * sign >= -EPS and (m.partial_at_r is None or r_own > EPS):
                pos.partial_done = True
                self._close_part(pos, t, float(c), pos.volume * m.partial_share, EXIT_PARTIAL, m.min_lot, m.lot_step)
        if pos.position_id not in self._positions:
            return
        # 2) break-even with a locked profit, once the trigger (R) was reached
        if m.be_trigger_r is not None and not pos.be_done and pos.position_id not in self._be_pending:
            members = self._group_members(pos.order.manage_group, pos) if m.be_group else [pos]
            members = [p for p in members if p.position_id not in self._be_pending]
            if members:
                entry, r_dist, sl = self._be_level(pos, members)
                group_best = best if not m.be_group else (max if buy else min)(
                    [p.best_px if p.best_px is not None else p.entry_price for p in members] + [bar_best])
                if r_dist > EPS and (group_best - entry) * sign >= m.be_trigger_r * r_dist - EPS:
                    self._queue_be(members, sl, float(m.be_trigger_r),
                                   round(entry + sign * m.be_trigger_r * r_dist, digits), float(c), t)
        # 3) price-distance trailing (fixed $ or ATR-based distances)
        if m.trailing and (best - pos.entry_price) * sign >= float(m.trail_start or 0.0) - EPS:
            new_sl = round(best - sign * float(m.trail_distance or 0.0), digits)
            improve = math.inf if pos.sl is None else (new_sl - pos.sl) * sign
            if improve > EPS and improve >= m.trail_min_move - EPS and (c - new_sl) * sign > EPS:
                reached = (best - pos.entry_price) * sign / r_own if r_own > EPS else 0.0
                self._pending_sl.append(ModifyPosition(pos.position_id, new_sl, reached_r=round(reached, 4),
                                                       level=round(best, digits)))


__all__ = ["EPS", "SystemSession", "time_ns"]
