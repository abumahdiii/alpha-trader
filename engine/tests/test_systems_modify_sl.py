"""SL moves requested by a system (roadmap E2): ``ModifyPosition`` in the core and the price_blocks v14 SL steps after
the TP of a part (``exit_be_steps`` / ``split_be_after_quick``). Fixtures only, no MT5."""

from __future__ import annotations

import datetime as dt
from typing import Any, ClassVar

import pandas as pd
import pytest

from alpha_engine.data.schema import Timeframe
from alpha_engine.strategy.params import ParamSchema
from alpha_engine.systems.account import ACCOUNT_PARAM_SPECS
from alpha_engine.systems.base import BarContext, RunSpec, TradingSystem
from alpha_engine.systems.execution import SystemSession
from alpha_engine.systems.live import Journal, LiveSystemRunner, Snapshot, closed_frames
from alpha_engine.systems.orders import ExecutionCosts, Exited, Modified, ModifyPosition, PlaceOrder
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.price_blocks.system import SCHEMA
from alpha_engine.systems.runner import load_inputs, run_system_backtest
from fixtures.system_bars import DAY, flat, frames_from_m15, grid_blocks, random_walk_frames

SYSTEM = PriceBlocksSystem()
START = pd.Timestamp(f"{DAY} 01:00", tz="UTC")
END = pd.Timestamp(f"{DAY} 21:00", tz="UTC")


class _TwoParts(TradingSystem):
    """Two market parts at the first close (SL 3795 / 3805): "b" has TP 2R, "a" TP 1R; a's TP moves b's SL."""

    name: ClassVar[str] = "two_parts"
    version: ClassVar[int] = 1
    title_fa: ClassVar[str] = "آزمایشی"
    timeframes: ClassVar[tuple[Timeframe, ...]] = (Timeframe.M1, Timeframe.M15)
    decision_timeframe: ClassVar[Timeframe] = Timeframe.M15
    fill_timeframe: ClassVar[Timeframe] = Timeframe.M1
    param_schema: ClassVar[ParamSchema] = ParamSchema(list(ACCOUNT_PARAM_SPECS))

    def __init__(self, side: str = "buy", first: str = "a", moves: tuple[float, ...] = (3800.0,),
                 at_close: float | None = None) -> None:
        self.side, self.first, self.moves, self.at_close = side, first, moves, at_close

    def new_state(self, params, inputs, run) -> dict[str, Any]:
        return {"placed": False}

    def on_bar_close(self, state, ctx: BarContext):
        if state["placed"]:
            if self.at_close is not None:
                return [ModifyPosition(p.position_id, self.at_close) for p in ctx.positions]
            return []
        state["placed"] = True
        sl = 3795.0 if self.side == "buy" else 3805.0
        ids = ("a", "b") if self.first == "a" else ("b", "a")
        return [PlaceOrder(order_id=i, kind="MARKET", side=self.side, volume=0.01, sl=sl,
                           tp_r_multiple=1.0 if i == "a" else 2.0, tag="T", ref="r") for i in ids]

    def on_event(self, state, event):
        if isinstance(event, Exited) and event.order_id == "a" and event.reason == "TP":
            other = 2 if self.first == "a" else 1
            return [ModifyPosition(other, sl, reached_r=1.0, level=3805.0) for sl in self.moves]
        return []


def _session(system: _TwoParts, *segments) -> SystemSession:
    segs = [[flat(3800)], *segments]
    frames = frames_from_m15(segs)
    end = START + pd.Timedelta(minutes=15 * len(segs))
    params, _ = system.resolve_params()
    s = SystemSession(system, params, {}, RunSpec(symbol="XAUUSD.x", start=START, end=end, variant="Base",
                                                  costs=ExecutionCosts()))
    s.sync(frames, end)
    s.finish(frames, end)
    return s


def _trade(s: SystemSession, order_id: str):
    return next(t for t in s.trades if t.order_id == order_id)


ENTRY = (3800.0, 3800.5, 3799.8, 3800.2)


@pytest.mark.parametrize("first", ["a", "b"])
def test_move_acts_from_the_next_bar_whatever_the_position_order(first: str) -> None:
    # the bar that hits a's TP also dips below the new SL 3800: b is still judged with 3795 on that bar
    s = _session(_TwoParts(first=first), [ENTRY, (3800.2, 3805.1, 3799.0, 3804.0), (3804.0, 3804.2, 3799.5, 3799.8)])
    a, b = _trade(s, "a"), _trade(s, "b")
    assert (a.exit_reason, a.exit_price) == ("TP", 3805.0)
    assert (b.exit_reason, b.exit_price, b.initial_sl, b.sl, b.trail_steps) == ("TRAIL", 3800.0, 3795.0, 3800.0, 1)
    mods = [e for e in s.events if isinstance(e, Modified)]
    assert [(m.order_id, m.prev_sl, m.sl, m.reached_r, m.level) for m in mods] == [("b", 3795.0, 3800.0, 1.0, 3805.0)]
    assert mods[0].time == a.exit_time < b.exit_time


def test_next_bar_opening_through_the_new_sl_exits_at_its_open() -> None:
    s = _session(_TwoParts(), [ENTRY, (3800.2, 3805.1, 3799.0, 3799.2), (3799.1, 3799.9, 3798.5, 3799.0)])
    assert (_trade(s, "b").exit_reason, _trade(s, "b").exit_price) == ("TRAIL", 3799.1)


def test_sl_never_moves_back_and_the_tightest_request_wins() -> None:
    tail = [ENTRY, (3800.2, 3805.1, 3800.1, 3804.0), (3804.0, 3804.5, 3803.0, 3804.0)]
    looser = _session(_TwoParts(moves=(3794.0,)), tail)
    assert not [e for e in looser.events if isinstance(e, Modified)] and _trade(looser, "b").sl == 3795.0
    both = _session(_TwoParts(moves=(3802.0, 3800.0)), tail)
    assert [e.sl for e in both.events if isinstance(e, Modified)] == [3802.0]


def test_sell_side_is_mirrored() -> None:
    s = _session(_TwoParts(side="sell"),
                 [(3800.0, 3800.2, 3799.5, 3799.8), (3799.8, 3801.0, 3794.9, 3796.0), (3796.0, 3800.5, 3795.9, 3800.2)])
    assert (_trade(s, "b").exit_reason, _trade(s, "b").exit_price) == ("TRAIL", 3800.0)


def test_move_requested_at_a_decision_close_acts_on_the_next_fill_bar() -> None:
    s = _session(_TwoParts(at_close=3801.0), [ENTRY, (3800.2, 3803.0, 3800.1, 3802.5)], [(3802.5, 3802.6, 3800.9, 3801.5)])
    assert {(t.exit_reason, t.exit_price) for t in s.trades} == {("TRAIL", 3801.0)}
    assert len([e for e in s.events if isinstance(e, Modified)]) == 2


# ------------------------------------------------------------------------------------- price_blocks v14

def _run(variant: str = "XAU-Blocks-Live3-R", **params):
    return run_system_backtest(SYSTEM, "XAUUSD.x", START, END, inputs={"blocks": grid_blocks()}, variant=variant,
                               frames=random_walk_frames(), params={"initial_balance": 10000.0, **params})


def _groups(trades) -> list[list]:
    out: dict = {}
    for t in trades:
        out.setdefault((t.entry_time, t.side, t.entry_price, t.initial_sl), []).append(t)
    return list(out.values())


def test_options_are_off_by_default() -> None:
    d = SCHEMA.defaults()
    assert d["split_be_after_quick"] is False and d["exit_be_steps"] is False
    assert all(not v.get("exit_be_steps") and not v.get("split_be_after_quick") for v in SYSTEM.variants.values())


def test_exit_be_steps_moves_the_rest_to_the_previous_level() -> None:
    res = _run(exit_plan="1_2_3", exit_fixed_sl=True, exit_be_steps=True)
    stepped = 0
    for group in _groups(res.trades):
        tps = sorted((float(t.meta["split"][2:]), t.exit_time) for t in group
                     if t.exit_reason == "TP" and t.meta.get("split"))
        for t in group:
            if t.exit_reason != "TRAIL":
                assert t.sl == t.initial_sl or t.exit_reason != "SL"
                continue
            hit = [lv for lv, at in tps if at < t.exit_time]
            assert hit, t.order_id  # only a TP of the same entry moves the SL
            sign = 1 if t.side == "buy" else -1
            want = t.entry_price + sign * (max(hit) - 1.0) * abs(t.entry_price - t.initial_sl)
            assert t.sl == pytest.approx(want, abs=0.011)
            stepped += 1
    assert stepped > 0


def test_split_be_after_quick_moves_the_rest_to_the_entry() -> None:
    res = _run(split_enabled=True, split_quick_rr=1.0, trail=False, split_be_after_quick=True)
    be = [t for t in res.trades if t.exit_reason == "TRAIL"]
    assert be and all(t.meta["split"] == "trail" and t.sl == pytest.approx(t.entry_price, abs=0.006) for t in be)


def test_steps_change_nothing_with_the_default_trail() -> None:
    # with step/lag 0.5R the trail is already past the entry when the quick part's 1.5R TP is hit
    key = [(t.order_id, t.exit_time, t.exit_price, t.net_pnl) for t in _run("XAU-Blocks-Mix").trades]
    assert key == [(t.order_id, t.exit_time, t.exit_price, t.net_pnl)
                   for t in _run("XAU-Blocks-Mix", split_be_after_quick=True).trades]


def test_live_runner_reports_the_step_like_any_sl_move(tmp_path, monkeypatch) -> None:
    # the live overrides do not allow strategy params: the steps come from the preset
    preset = "XAU-Blocks-Live3-R"
    monkeypatch.setitem(SYSTEM.variants, preset, {**SYSTEM.variants[preset], "exit_plan": "1_2_3",
                                                  "exit_fixed_sl": True, "exit_be_steps": True})
    frames = random_walk_frames()
    day = dt.date.fromisoformat(DAY)
    seen: list[tuple[str, str]] = []

    class Collect:
        def notify(self, title, body, *, kind, en=None):  # noqa: ANN001
            seen.append((kind, en or ""))

    at = pd.Timestamp(f"{DAY} 00:00", tz="UTC")
    journal = Journal(Journal.dir_for(tmp_path, SYSTEM.name, day, replay=True), "t1", fresh=True)
    runner = LiveSystemRunner(SYSTEM, preset=preset, symbol="XAUUSD.x",
                              inputs=load_inputs(SYSTEM, {"blocks": grid_blocks()}), day=day, started_at=at,
                              journal=journal, notifier=Collect(), replay=True,
                              overrides={"initial_balance": 10000.0})
    runner.warm_up(Snapshot(frames=closed_frames(frames, at), until=at, source="replay"))
    for minutes in range(15, 21 * 60, 15):
        t = at + pd.Timedelta(minutes=minutes)
        runner.step(Snapshot(frames=closed_frames(frames, t), until=t, bid=3800.0, ask=3800.3, tick_utc=t,
                             source="replay", fill_until=t))
    mods = [e for e in runner.session.events if isinstance(e, Modified)]
    assert mods and all(m.reached_r in (1.0, 2.0) and m.tp == m.prev_tp for m in mods)
    assert len([1 for kind, _ in seen if kind == "modify"]) == len(mods)
