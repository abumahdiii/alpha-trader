"""Live 3 (2026-12-11): R-step trail in the core, risk-based volume, entry ladder and pyramid add-on of the
price-blocks system (fixtures only, no MT5)."""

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
from alpha_engine.systems.orders import Cancelled, ExecutionCosts, Filled, Modified, PlaceOrder, RTrail
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.runner import load_inputs, run_system_backtest
from fixtures.system_bars import DAY, blocks_csv, flat, frames_from_m15, grid_blocks, random_walk_frames

SYSTEM = PriceBlocksSystem()
BLOCK = blocks_csv([("X", 3800.0, 3799.0, "blue")])
START = pd.Timestamp(f"{DAY} 01:00", tz="UTC")


# ------------------------------------------------------------------------------------- core: RTrail

class _OneBuy(TradingSystem):
    """Test system: ONE market buy at the first decision close, SL 3795.00 absolute, TP 1.5R, R-step trail."""

    name: ClassVar[str] = "one_buy"
    version: ClassVar[int] = 1
    title_fa: ClassVar[str] = "آزمایشی"
    timeframes: ClassVar[tuple[Timeframe, ...]] = (Timeframe.M1, Timeframe.M15)
    decision_timeframe: ClassVar[Timeframe] = Timeframe.M15
    fill_timeframe: ClassVar[Timeframe] = Timeframe.M1
    param_schema: ClassVar[ParamSchema] = ParamSchema(list(ACCOUNT_PARAM_SPECS))
    trail: ClassVar[RTrail | None] = RTrail()

    def new_state(self, params, inputs, run) -> dict[str, Any]:
        return {"placed": False, "events": []}

    def on_bar_close(self, state, ctx: BarContext):
        if state["placed"]:
            return []
        state["placed"] = True
        return [PlaceOrder(order_id="o1", kind="MARKET", side="buy", volume=0.01, sl=3795.0, tp_r_multiple=1.5,
                           tag="T", ref="r", trail=self.trail)]

    def on_event(self, state, event):
        state["events"].append(event)
        return []


def core_session(segments, system: TradingSystem | None = None, step: bool = False) -> SystemSession:
    system = system or _OneBuy()
    frames = frames_from_m15(segments)
    end = START + pd.Timedelta(minutes=15 * len(segments))
    params, _ = system.resolve_params()
    run = RunSpec(symbol="XAUUSD.x", start=START, end=end, variant="Base", costs=ExecutionCosts())
    s = SystemSession(system, params, {}, run)
    if step:
        for k in range(1, len(segments) + 1):
            s.sync(frames, START + pd.Timedelta(minutes=15 * k))
    else:
        s.sync(frames, end)
    s.finish(frames, end)
    return s


# fill 3800.00 (R 5.00, TP 3807.50) -> 0.5R: SL 3800 -> 1R: SL 3802.50 TP 3810 -> 1.5R: SL 3805 TP 3812.50 -> stop
TRAIL_PATH = [
    [flat(3800)],
    [(3800.0, 3800.5, 3799.8, 3800.2),  # entry bar: no trail
     (3800.2, 3802.6, 3800.1, 3802.0),  # 0.52R
     (3802.0, 3805.1, 3801.0, 3804.0),  # 1.02R
     (3804.0, 3807.6, 3803.5, 3807.0),  # 1.52R (the original 1.5R TP 3807.50 would have been hit here)
     (3807.0, 3807.0, 3804.9, 3805.2)],  # trailed stop 3805.00
]


def test_trail_moves_sl_and_tp_by_r_steps() -> None:
    s = core_session(TRAIL_PATH)
    mods = [e for e in s.events if isinstance(e, Modified)]
    assert [(m.reached_r, m.sl, m.tp) for m in mods] == [(0.5, 3800.0, 3807.5), (1.0, 3802.5, 3810.0),
                                                         (1.5, 3805.0, 3812.5)]
    assert mods[0].prev_sl == 3795.0 and mods[1].level == 3805.0
    t = s.trades[0]
    assert (t.exit_reason, t.exit_price, t.initial_sl, t.initial_tp, t.sl, t.tp) == (
        "TRAIL", 3805.0, 3795.0, 3807.5, 3805.0, 3812.5)
    assert t.trail_steps == 3 and t.max_favorable_r == pytest.approx(1.52)
    assert t.net_pnl == pytest.approx(5.0 - 0.30 - 0.04)
    assert t.r_multiple == pytest.approx(4.66 / 5.0)
    assert len(s.state["events"]) == len(s.events)  # the system is told about every Modified too


def test_without_trail_the_fixed_tp_is_hit() -> None:
    class NoTrail(_OneBuy):
        trail = None
    t = core_session(TRAIL_PATH, NoTrail()).trades[0]
    assert (t.exit_reason, t.exit_price, t.trail_steps, t.max_favorable_r) == ("TP", 3807.5, 0, None)


def test_new_levels_act_from_the_next_bar_only() -> None:
    # bar 2 reaches 0.5R AND dips below the entry: still judged with the old SL 3795 -> survives
    s = core_session([
        [flat(3800)],
        [(3800.0, 3800.5, 3799.8, 3800.2),
         (3800.2, 3802.6, 3799.0, 3800.5),
         (3800.5, 3800.6, 3799.5, 3799.8)],  # now the stop at 3800.00 is hit
    ])
    t = s.trades[0]
    assert (t.exit_reason, t.exit_price) == ("TRAIL", 3800.0)
    assert t.net_pnl == pytest.approx(-0.34)  # "break-even" still pays spread + commission


def test_bar_touching_1r_and_the_original_stop_exits_at_the_original_stop() -> None:
    s = core_session([[flat(3800)], [(3800.0, 3800.5, 3799.8, 3800.2), (3800.2, 3805.2, 3794.5, 3795.0)]])
    t = s.trades[0]
    assert (t.exit_reason, t.exit_price, t.trail_steps) == ("SL", 3795.0, 0)
    assert not [e for e in s.events if isinstance(e, Modified)]


def test_gap_through_the_trailed_stop_exits_at_the_open() -> None:
    s = core_session([[flat(3800)], [(3800.0, 3800.5, 3799.8, 3800.2), (3800.2, 3805.1, 3800.1, 3804.0),
                                     (3801.0, 3801.5, 3800.5, 3801.0)]])
    t = s.trades[0]
    assert (t.exit_reason, t.exit_price) == ("TRAIL", 3801.0)  # SL 3802.50, bar opened at 3801.00


def test_sl_never_moves_back_and_steps_only_go_up() -> None:
    s = core_session([[flat(3800)], [(3800.0, 3800.5, 3799.8, 3800.2), (3800.2, 3805.1, 3800.2, 3803.0),
                                     (3803.0, 3803.5, 3802.6, 3803.0), (3803.0, 3803.2, 3802.6, 3802.8)]])
    mods = [e for e in s.events if isinstance(e, Modified)]
    assert [m.sl for m in mods] == [3802.5]
    assert s.trades[0].exit_reason == "END_OF_DATA"


def test_open_risk_counts_the_current_stop() -> None:
    frames = frames_from_m15(TRAIL_PATH[:1] + [TRAIL_PATH[1][:3]])
    end = START + pd.Timedelta(minutes=30)
    system = _OneBuy()
    params, _ = system.resolve_params()
    s = SystemSession(system, params, {}, RunSpec("XAUUSD.x", START, end, "Base", ExecutionCosts()))
    s.sync(frames, end)
    assert s.position_views()[0].sl == 3802.5
    assert s.open_risk_usd() == 0.0  # SL beyond the entry: nothing at risk any more


def test_bar_by_bar_equals_one_batch_with_trail() -> None:
    a = core_session(TRAIL_PATH)
    b = core_session(TRAIL_PATH, step=True)
    assert [(t.exit_reason, t.exit_price, t.sl, t.tp) for t in a.trades] == \
        [(t.exit_reason, t.exit_price, t.sl, t.tp) for t in b.trades]


def test_rtrail_validation() -> None:
    with pytest.raises(ValueError):
        RTrail(step_r=0)
    with pytest.raises(ValueError):
        PlaceOrder(order_id="x", kind="MARKET", side="buy", volume=0.01, trail=RTrail())


# --------------------------------------------------------------------------- price blocks: sizing/ladder

# side above -> confirmation bar touches 3800 and closes 3801 -> MARKET buy, SL 3796.50 (risk est. 4.50)
CONFIRM = [[flat(3805)], [(3805.0, 3805.0, 3799.9, 3801.0)]]


def run(segments, variant, params=None):
    frames = frames_from_m15(segments)
    end = START + pd.Timedelta(minutes=15 * len(segments))
    return run_system_backtest(SYSTEM, "XAUUSD.x", START, end, inputs={"blocks": BLOCK}, variant=variant,
                               params=params, frames=frames)


def session(segments, variant, params=None) -> SystemSession:
    frames = frames_from_m15(segments)
    end = START + pd.Timedelta(minutes=15 * len(segments))
    p, errors = SYSTEM.resolve_params(variant, params)
    assert not errors
    run_spec = RunSpec("XAUUSD.x", START, end, variant, SYSTEM.default_costs(p, None))
    s = SystemSession(SYSTEM, p, load_inputs(SYSTEM, {"blocks": BLOCK}), run_spec)
    s.sync(frames, end)
    s.finish(frames, end)
    return s


def placed(s: SystemSession) -> list[PlaceOrder]:
    return [o for o, _ in s.placed_log]


def test_risk_sizing_two_percent() -> None:
    s = session(CONFIRM + [[flat(3801.2)]], "Live2-R2")
    order = placed(s)[0]
    assert order.kind == "MARKET" and order.volume == 0.04  # 20.00 / (4.50 x 100) = 0.044 -> 0.04
    assert order.meta["risk_usd"] == pytest.approx(18.0) and order.meta["risk_warning"] is False
    assert order.trail is None
    assert placed(session(CONFIRM + [[flat(3801.2)]], "XAU-Blocks-Live2"))[0].volume == 0.01  # fixed lot


def test_below_min_lot_uses_min_lot_with_a_warning() -> None:
    s = session(CONFIRM + [[flat(3801.2)]], "Live2-R2", {"initial_balance": 100.0})
    order = placed(s)[0]
    assert order.volume == 0.01 and order.meta["risk_warning"] is True
    assert order.meta["risk_pct_actual"] == pytest.approx(4.5)
    assert s.state.skipped["min_lot_warning"] == 1


def test_edge2_ladder_places_limit_then_market_with_shared_sl() -> None:
    s = session(CONFIRM + [[flat(3801.2)]], "Live3-E2")
    legs = placed(s)
    assert [(o.kind, o.price, o.volume, o.sl, o.meta["leg"]) for o in legs] == [
        ("LIMIT", 3800.0, 0.02, 3796.5, 2), ("MARKET", None, 0.02, 3796.5, 1)]
    assert legs[0].meta["signal_id"] == legs[1].order_id and legs[0].trail == legs[1].trail == RTrail()


def test_edge_mid3_ladder_volumes() -> None:
    legs = placed(session(CONFIRM + [[flat(3801.2)]], "Live3-E3"))
    by_leg = {o.meta["leg"]: (o.kind, o.price, o.volume) for o in legs}
    # market 0.4 x 20 / 450 = 0.0177; edge 0.3 x 20 / 350 = 0.0171; middle 3799.50: 0.3 x 20 / 300 = 0.02
    assert by_leg == {1: ("MARKET", None, 0.01), 2: ("LIMIT", 3800.0, 0.01), 3: ("LIMIT", 3799.5, 0.02)}


def test_extra_legs_are_withdrawn_when_the_first_leg_exits() -> None:
    # market buy at 3801.00 (R 4.50, TP 3807.75), TP hit before the edge limit 3800 is touched
    s = session(CONFIRM + [[(3801.0, 3801.5, 3800.8, 3801.2), (3801.2, 3808.0, 3801.2, 3807.9)]], "Live3-E2",
                {"trail": False})
    assert [t.exit_reason for t in s.trades] == ["TP"]
    cancels = [e for e in s.events if isinstance(e, Cancelled)]
    assert [(e.order_id.startswith("S1L2"), e.reason) for e in cancels] == [(True, "first_leg_done")]
    assert not s.state.by_id["X"].busy


def test_daily_loss_counts_one_result_per_signal() -> None:
    # market 3801 filled, edge limit 3800 filled, both stopped at 3796.50 -> ONE losing signal
    s = session(CONFIRM + [[(3801.0, 3801.2, 3799.9, 3800.0), (3800.0, 3800.0, 3796.0, 3796.2)]], "Live3-E2")
    assert sorted(t.exit_reason for t in s.trades) == ["SL", "SL"] and len({t.meta["signal_id"]
                                                                            for t in s.trades}) == 1
    assert (s.state.day_losses, s.state.day_consecutive_losses, s.state.halted_days) == (1, 1, [])


def test_pyramid_adds_one_leg_at_1r_with_the_first_legs_stop() -> None:
    # market 3801.00, SL 3796.50 (R 4.50): 0.5R -> SL 3801; 1R (3805.50) -> SL 3803.25 -> add-on at next open
    s = session(CONFIRM + [[(3801.0, 3801.2, 3800.9, 3801.0), (3801.0, 3803.4, 3801.0, 3803.0),
                            (3803.0, 3805.6, 3803.0, 3805.4), (3805.4, 3805.6, 3805.2, 3805.5)]], "Live3-P")
    fills = [e for e in s.events if isinstance(e, Filled)]
    assert len(fills) == 2 and fills[1].order_id.startswith("S1P")
    assert (fills[1].price, fills[1].sl) == (3805.4, 3803.25)
    add_on = placed(s)[1]
    assert add_on.kind == "MARKET" and add_on.volume == 0.04  # 0.5 x 20 / (2.25 x 100) = 0.044
    assert add_on.meta["leg_at"] == "pyramid" and s.state.by_id["X"].pyramided


def test_old_variants_keep_fixed_single_entries() -> None:
    for variant in ("XAU-Blocks-Live1", "XAU-Blocks-Live2", "V2-Base"):
        orders = placed(session(CONFIRM + [[flat(3801.2)]], variant))
        assert [(o.volume, o.trail) for o in orders] == [(0.01, None)]


def test_live3_presets_r_without_tp_and_two_legs() -> None:
    r, _ = SYSTEM.resolve_params("XAU-Blocks-Live3-R")
    assert (r["sizing"], r["risk_pct"], r["entry_ladder"], r["trail"], r["use_tp"], r["max_open_risk_pct"]) == (
        "risk", 2.0, "single", True, False, 15.0)
    e2, _ = SYSTEM.resolve_params("XAU-Blocks-Live3-E2")
    assert (e2["entry_ladder"], e2["trail"], e2["use_tp"]) == ("edge2", True, False)
    # the comparison variant = the live preset + the old 2/3 daily guard (v9: live presets carry no stop rule)
    guard = ("daily_loss_limit", "max_consecutive_losses", "max_daily_losses")
    cmp_ = SYSTEM.resolve_params("Live3-E2-noTP")[0]
    assert {k: v for k, v in e2.items() if k not in guard} == {k: v for k, v in cmp_.items() if k not in guard}
    assert {"XAU-Blocks-Live3-R", "XAU-Blocks-Live3-E2"} <= set(SYSTEM.live_presets)


def test_no_tp_orders_have_no_take_profit_and_exit_on_the_trailed_stop() -> None:
    # market 3801 (R 4.50): 1.8R high would hit a 1.5R TP; without TP it trails and exits on the stop
    s = session(CONFIRM + [[(3801.0, 3801.2, 3800.9, 3801.0), (3801.0, 3809.2, 3801.0, 3809.0),
                            (3809.0, 3809.0, 3803.0, 3803.5)]], "XAU-Blocks-Live3-R")
    order = placed(s)[0]
    assert order.tp_r_multiple is None and order.tp is None and order.tp_distance is None
    t = s.trades[0]
    assert t.tp is None and t.exit_reason == "TRAIL" and t.exit_price == 3805.5  # 1.5R step -> SL +1R
    legs = placed(session(CONFIRM + [[flat(3801.2)]], "Live3-E2-noTP"))
    assert [o.tp_r_multiple for o in legs] == [None, None]


# ------------------------------------------------------------------------------------------- live alerts

def test_live3_runner_alerts_sl_moves(tmp_path) -> None:
    frames = random_walk_frames(seed=7, start=f"{DAY} 00:00", minutes=24 * 60, vol=0.9)
    journal = Journal(Journal.dir_for(tmp_path, SYSTEM.name, dt.date.fromisoformat(DAY), replay=True), "t1",
                      fresh=True)

    class Collect:
        def __init__(self) -> None:
            self.seen: list[tuple[str, str]] = []

        def notify(self, title, body, *, kind, en=None):  # noqa: ANN001
            self.seen.append((kind, en or ""))

    notifier = Collect()
    runner = LiveSystemRunner(SYSTEM, preset="XAU-Blocks-Live3-E2", symbol="XAUUSD.x",
                              inputs=load_inputs(SYSTEM, {"blocks": grid_blocks()}), day=dt.date.fromisoformat(DAY),
                              started_at=pd.Timestamp(f"{DAY} 00:00", tz="UTC"), journal=journal, notifier=notifier,
                              replay=True, overrides={"risk_pct": 1.0})
    assert runner.params["risk_pct"] == 1.0
    at = pd.Timestamp(f"{DAY} 00:00", tz="UTC")
    runner.warm_up(Snapshot(frames=closed_frames(frames, at), until=at, source="replay"))
    for minutes in range(15, 24 * 60, 15):
        t = at + pd.Timedelta(minutes=minutes)
        runner.step(Snapshot(frames=closed_frames(frames, t), until=t, bid=3800.0, ask=3800.3, tick_utc=t,
                             source="replay", fill_until=t))
    moves = [en for kind, en in notifier.seen if kind == "modify"]
    assert moves and all(en.startswith("MOVE") and all(ord(c) < 128 for c in en) for en in moves)
    assert any(isinstance(e, Modified) for e in runner.session.events)


# ------------------------------------------- v6: edge leg deeper when the market is near the edge

def test_near_edge_moves_the_edge_leg_deeper() -> None:
    # confirmation close 3801.00 is 1.00 above the edge 3800.00 (block 3800/3799, SL 3796.50)
    def leg2(variant: str) -> float:
        return next(o.price for o in placed(session(CONFIRM + [[flat(3801.2)]], variant)) if o.meta["leg"] == 2)

    assert leg2("Live3-E2") == 3800.0
    assert leg2("Live3-E2-g1m") == 3800.0  # gap 1.00 is not below 1.00: unchanged
    assert leg2("Live3-E2-g1.5m") == 3799.5  # middle of the block
    assert leg2("Live3-E2-g1.5f") == 3799.0  # far edge
    s = session(CONFIRM + [[flat(3801.2)]], "Live3-E2-g1.5f")
    assert s.state.skipped["ladder_moved_deeper"] == 1
    assert SYSTEM.version == 14 and "XAU-Blocks-Live3-E2" in SYSTEM.live_presets
    p, _ = SYSTEM.resolve_params("XAU-Blocks-Live3-E2")
    assert p["ladder_min_gap"] == 0.0  # the live preset keeps the backtested behaviour


def test_deeper_leg_falls_back_to_the_edge_when_too_close_to_the_stop() -> None:
    # min_risk 3.0: far edge 3799.00 is only 2.50 above the SL 3796.50 -> keep the near edge (3.50 away)
    legs = placed(session(CONFIRM + [[flat(3801.2)]], "Live3-E2-g1.5f", {"min_risk": 3.0}))
    assert [o.price for o in legs if o.meta.get("leg") == 2] == [3800.0]


# ------------------------------------------------- restart on the same day: continue the last session

def _runner(tmp_path, sid: str, started: str, **kw) -> LiveSystemRunner:
    journal = Journal(Journal.dir_for(tmp_path, SYSTEM.name, dt.date.fromisoformat(DAY), replay=False), sid)

    class Quiet:
        def notify(self, title, body, *, kind, en=None):  # noqa: ANN001
            pass

    return LiveSystemRunner(SYSTEM, preset="XAU-Blocks-Live3-E2", symbol="XAUUSD.x",
                            inputs=load_inputs(SYSTEM, {"blocks": grid_blocks()}), day=dt.date.fromisoformat(DAY),
                            started_at=pd.Timestamp(f"{DAY} {started}", tz="UTC"), journal=journal, notifier=Quiet(),
                            **kw)


def _drive(runner: LiveSystemRunner, frames, start: str, stop: str) -> None:
    at = pd.Timestamp(f"{DAY} {start}", tz="UTC")
    runner.warm_up(Snapshot(frames=closed_frames(frames, at), until=at, source="replay"))
    t = at
    while t < pd.Timestamp(f"{DAY} {stop}", tz="UTC"):
        t += pd.Timedelta(minutes=15)
        runner.step(Snapshot(frames=closed_frames(frames, t), until=t, bid=3800.0, ask=3800.3, tick_utc=t,
                             source="replay", fill_until=t))


def test_continue_reproduces_the_stopped_session(tmp_path) -> None:
    frames = random_walk_frames(seed=7, start=f"{DAY} 00:00", minutes=24 * 60, vol=0.9)
    first = _runner(tmp_path, "060000", "06:00", start_mode="now")
    _drive(first, frames, "06:00", "14:00")
    assert first.session.placed_log, "fixture must place orders"
    again = _runner(tmp_path, "140000", "14:00", start_mode="continue", run_from=first.run.start,
                    continues=("060000",))
    _drive(again, frames, "14:00", "14:00")
    assert again.run.start == first.run.start
    assert [o.order_id for o, _ in again.session.placed_log] == [o.order_id for o, _ in first.session.placed_log]
    assert [p.position_id for p in again.session.position_views()] == \
        [p.position_id for p in first.session.position_views()]
    assert [o.order_id for o in again.session.pending_views()] == [o.order_id for o in first.session.pending_views()]
    info = again.session_info()
    assert info["start_mode"] == "continue" and info["continues"] == ["060000"]
    assert info["run_start_utc"] == first.session_info()["run_start_utc"]
    # a fresh start instead knows nothing of the earlier orders
    fresh = _runner(tmp_path, "140001", "14:00", start_mode="now")
    _drive(fresh, frames, "14:00", "14:00")
    assert not fresh.session.placed_log


def test_continue_needs_run_from() -> None:
    with pytest.raises(ValueError):
        LiveSystemRunner(SYSTEM, preset="XAU-Blocks-Live3-E2", symbol="XAUUSD.x", inputs={}, day=dt.date(2026, 12, 1),
                         started_at=pd.Timestamp("2026-12-01 10:00", tz="UTC"), journal=None, notifier=None,
                         start_mode="continue")


# ------------------------------------------- v7: fixed-step ladder (leg 2 $3 deeper, its SL $3 further)

def test_step2_prices_stops_and_volumes() -> None:
    # confirm close 3801.00, block 3800/3799 -> leg 1 market, SL 3796.50 (d 4.50); leg 2 limit 3798.00, SL 3793.50
    # risk 2 % of 2500 = 50: v1 x (4.50 + 2 x 4.50) x 100 = 50 -> 0.037 -> 0.03, leg 2 = 0.06
    legs = placed(session(CONFIRM + [[flat(3801.2)]], "XAU-Blocks-Live3-S2", {"initial_balance": 2500.0}))
    by_leg = {o.meta.get("leg", 1): o for o in legs}
    assert (by_leg[1].kind, by_leg[1].sl, by_leg[1].volume) == ("MARKET", 3796.5, 0.03)
    assert (by_leg[2].kind, by_leg[2].price, by_leg[2].sl, by_leg[2].volume) == ("LIMIT", 3798.0, 3793.5, 0.06)
    assert by_leg[1].trail_group == by_leg[2].trail_group == by_leg[1].order_id
    assert by_leg[1].tp_r_multiple is None and by_leg[2].tp_r_multiple is None  # no TP
    # small balance: leg 1 at the minimum lot with a warning, leg 2 = 2 x
    small = {o.meta.get("leg", 1): o for o in placed(session(CONFIRM + [[flat(3801.2)]], "XAU-Blocks-Live3-S2"))}
    assert (small[1].volume, small[2].volume) == (0.01, 0.02)


def test_step2_settings_change_distance_stop_and_ratio() -> None:
    legs = placed(session(CONFIRM + [[flat(3801.2)]], "XAU-Blocks-Live3-S2",
                          {"initial_balance": 2500.0, "ladder_step": 2.0, "ladder_sl_step": 1.0, "ladder_ratio": 1.0}))
    leg2 = next(o for o in legs if o.meta.get("leg") == 2)
    assert (leg2.price, leg2.sl) == (3799.0, 3795.5)


def test_step2_trails_both_legs_from_the_average_entry() -> None:
    # leg 1 fills 3801.00 (0.01), leg 2 3798.00 (0.02): average 3799.00, average SL 3794.50 -> R 4.50;
    # a high of 3801.50 (0.55R) moves BOTH stops to 3799.00
    s = session(CONFIRM + [[(3801.0, 3801.0, 3797.9, 3798.0), (3798.0, 3801.5, 3798.0, 3801.4)]],
                "XAU-Blocks-Live3-S2")
    mods = [e for e in s.events if isinstance(e, Modified)]
    assert {(e.sl, e.reached_r) for e in mods} == {(3799.0, 0.5)} and len(mods) == 2
    assert sorted(t.sl for t in s.trades) == [3799.0, 3799.0]


def test_step2_leg_two_stays_after_leg_one_is_stopped() -> None:
    # step 5: leg 2 at 3796.00 is below leg 1's SL 3796.50; leg 1 stopped, the block breaks down, leg 2 still fills
    s = session(CONFIRM + [[(3801.0, 3801.0, 3796.4, 3796.4)], [(3796.4, 3796.4, 3795.9, 3796.0)]],
                "XAU-Blocks-Live3-S2", {"ladder_step": 5.0})
    assert not [e for e in s.events if isinstance(e, Cancelled)]
    legs = sorted((t.meta.get("leg", 1), t.entry_price, t.exit_reason) for t in s.trades)
    assert legs[0] == (1, 3801.0, "SL") and legs[1][:2] == (2, 3796.0)
    assert s.state.day_losses == 1  # one signal, counted when its last leg closed


def test_step2_leg_two_is_withdrawn_when_leg_one_trailed_out() -> None:
    # leg 1 trails to its entry and is stopped there (TRAIL): the signal played out, leg 2 is cancelled
    s = session(CONFIRM + [[(3801.0, 3803.5, 3801.0, 3803.4), (3803.4, 3803.4, 3800.9, 3801.0)]],
                "XAU-Blocks-Live3-S2")
    assert [t.exit_reason for t in s.trades] == ["TRAIL"]
    assert [(e.reason) for e in s.events if isinstance(e, Cancelled)] == ["first_leg_done"]


def test_edge2_leg_two_kept_when_one_m1_bar_runs_through_edge_and_stop() -> None:
    # market buy 3801 (SL 3796.50); ONE M1 bar runs through the edge limit 3800 AND the stop: exits are processed
    # before fills, but price passed the limit first -> leg 2 still fills and is stopped in that bar (2026-12-11 fix)
    s = session(CONFIRM + [[(3801.0, 3801.2, 3800.9, 3801.0), (3801.0, 3801.0, 3796.0, 3796.2)]], "Live3-E2")
    assert sorted((t.entry_price, t.exit_reason) for t in s.trades) == [(3800.0, "SL"), (3801.0, "SL")]
    assert not [e for e in s.events if isinstance(e, Cancelled) and e.reason == "first_leg_done"]
    assert s.state.day_losses == 1
# ------------------------------------------------------------------------------ daily stop with open risk

def test_daily_stop_with_open_risk_refuses_an_order_that_could_pass_the_stop() -> None:
    # Live3-R, risk 2 % -> the confirmed buy risks 0.04 x 450 = 18.00 (+0.16 spread/commission... 1.36 costs)
    on = session(CONFIRM + [[flat(3801.2)]], "XAU-Blocks-Live3-R",
                 {"daily_loss_stop_pct": 1.5, "daily_stop_open_risk": True})
    assert placed(on) == [] and on.day_risk_refused == 1
    assert [e.reason for e in on.events if isinstance(e, Cancelled)] == ["day_risk"]
    off = session(CONFIRM + [[flat(3801.2)]], "XAU-Blocks-Live3-R", {"daily_loss_stop_pct": 1.5})
    assert len(placed(off)) == 1 and off.day_risk_refused == 0
    roomy = session(CONFIRM + [[flat(3801.2)]], "XAU-Blocks-Live3-R",
                    {"daily_loss_stop_pct": 3.0, "daily_stop_open_risk": True})
    assert len(placed(roomy)) == 1  # 18.00 + 1.36 < 30.00
