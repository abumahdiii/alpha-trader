"""P12 automatic management (price_blocks v16): break-even with a locked profit, partial close, price/ATR trailing, the
``ladder_split`` of multi-leg entries, and their live mapping to the executor. Fixtures and a fake broker only, no MT5.

Fill rules under test (see ``systems/orders.py`` :class:`Management`): never on the entry bar; after the bar's SL/TP
checks with the current levels (a bar touching the SL and a trigger exits at the SL); SL moves act from the next bar and
never go backwards; a partial close is done at the trigger bar's CLOSE."""

from __future__ import annotations

import json
from typing import Any, ClassVar

import pandas as pd
import pytest

from alpha_engine.data.schema import Timeframe
from alpha_engine.strategy.params import ParamSchema
from alpha_engine.systems.account import ACCOUNT_PARAM_SPECS
from alpha_engine.systems.base import BarContext, RunSpec, TradingSystem
from alpha_engine.systems.execution import SystemSession
from alpha_engine.systems.ladder_split import planned_risk, split_volumes
from alpha_engine.systems.live import Journal, LiveSystemRunner, ReplayFeed, Snapshot
from alpha_engine.systems.orders import (ClosePartial, ExecutionCosts, Exited, Management, Modified, ModifyPosition,
                                         PartialClosed, PlaceOrder)
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.price_blocks import system as pbs
from alpha_engine.systems.price_blocks.system import SCHEMA
from alpha_engine.systems.runner import load_inputs, run_system_backtest
from alpha_engine.signals_ui.store import _outcome
from fixtures.fake_trade_mt5 import FakeTradeMt5
from fixtures.system_bars import DAY, flat, frames_from_m15, grid_blocks, random_walk_frames

SYSTEM = PriceBlocksSystem()
START = pd.Timestamp(f"{DAY} 01:00", tz="UTC")
END = pd.Timestamp(f"{DAY} 21:00", tz="UTC")


# ------------------------------------------------------------------------------------------ core test system

class _Orders(TradingSystem):
    """Places ``orders`` at the first decision close (01:15); ``later`` = actions at the second close (01:30)."""

    name: ClassVar[str] = "p12_orders"
    version: ClassVar[int] = 1
    title_fa: ClassVar[str] = "آزمایشی"
    timeframes: ClassVar[tuple[Timeframe, ...]] = (Timeframe.M1, Timeframe.M15)
    decision_timeframe: ClassVar[Timeframe] = Timeframe.M15
    fill_timeframe: ClassVar[Timeframe] = Timeframe.M1
    param_schema: ClassVar[ParamSchema] = ParamSchema(list(ACCOUNT_PARAM_SPECS))

    def __init__(self, orders: list[PlaceOrder], later: list[Any] | None = None) -> None:
        self.orders, self.later = orders, later or []

    def new_state(self, params, inputs, run) -> dict[str, Any]:
        return {"n": 0}

    def on_bar_close(self, state, ctx: BarContext):
        state["n"] += 1
        if state["n"] == 1:
            return list(self.orders)
        if state["n"] == 2:
            return list(self.later)
        return []


def _session(orders: list[PlaceOrder], *segments, later: list[Any] | None = None) -> SystemSession:
    """Segment 1 = flat 3800 (decision at 01:15); the market orders fill at the open of segment 2's first M1 bar."""
    system = _Orders(orders, later)
    segs = [[flat(3800)], *segments]
    frames = frames_from_m15(segs)
    end = START + pd.Timedelta(minutes=15 * len(segs))
    params, _ = system.resolve_params()
    s = SystemSession(system, params, {}, RunSpec(symbol="XAUUSD.x", start=START, end=end, variant="Base",
                                                  costs=ExecutionCosts()))
    s.sync(frames, end)
    s.finish(frames, end)
    return s


def _buy(oid: str = "a", volume: float = 0.04, **kw: Any) -> PlaceOrder:
    return PlaceOrder(**{"order_id": oid, "kind": "MARKET", "side": "buy", "volume": volume, "sl": 3795.0,
                         "tag": "T", "ref": "r", **kw})


def _events(s: SystemSession, kind: type) -> list[Any]:
    return [e for e in s.events if isinstance(e, kind)]


# ----------------------------------------------------------------------------------------------- break-even

def test_break_even_locks_the_profit_from_the_next_bar() -> None:
    m = Management(be_trigger_r=1.0, be_lock=0.5)
    s = _session([_buy(manage=m)], [flat(3800), (3801, 3805.2, 3801, 3804), (3804, 3804, 3800.3, 3801)])
    (mod,) = _events(s, Modified)
    assert (mod.sl, mod.prev_sl, mod.reached_r, mod.level) == (3800.5, 3795.0, 1.0, 3805.0)
    (t,) = s.trades
    # the bar after the trigger dips to 3800.30: out at the locked level, +0.50 x 100 x 0.04 = 2.00 gross
    assert (t.exit_reason, t.exit_price, round(t.gross_pnl, 2)) == ("TRAIL", 3800.5, 2.0)


def test_break_even_lock_in_pips_and_r_units_and_never_on_the_entry_bar() -> None:
    r_lock = Management(be_trigger_r=1.0, be_lock=0.2, be_lock_in_r=True)  # 0.2 R = 1.00
    s = _session([_buy(manage=r_lock)], [(3800, 3806, 3800, 3805), (3805, 3805.5, 3804, 3805)])
    # the entry bar (high 3806 = 1.2 R) never triggers; the next bar (3805.5 >= 3805) does
    (mod,) = _events(s, Modified)
    assert mod.sl == 3801.0 and mod.time == START + pd.Timedelta(minutes=16)
    with pytest.raises(ValueError):
        Management(be_trigger_r=1.0, be_lock=1.0, be_lock_in_r=True)


def test_break_even_never_moves_the_sl_backwards_and_waits_for_the_market() -> None:
    m = Management(be_trigger_r=1.0, be_lock=0.5)
    # SL already at 3802 (system move at 01:30, acts at once outside a bar): the 3800.50 break-even is ignored
    s = _session([_buy(manage=m)], [flat(3800), (3800, 3803, 3800, 3803)],
                 [(3803, 3805.5, 3803, 3805), flat(3805)], later=[ModifyPosition(1, 3802.0)])
    assert [e.sl for e in _events(s, Modified)] == [3802.0]
    # the trigger bar closes BELOW the locked level: nothing set on that bar, set on the next one that closes above
    s = _session([_buy(manage=m)], [flat(3800), (3800.3, 3805.2, 3800.2, 3800.4), (3800.4, 3801, 3800.4, 3801)])
    (mod,) = _events(s, Modified)
    assert mod.sl == 3800.5 and mod.time == START + pd.Timedelta(minutes=17)


def test_same_bar_stop_wins_over_every_trigger() -> None:
    m = Management(be_trigger_r=1.0, be_lock=0.5, partial_at_r=1.0)
    s = _session([_buy(manage=m)], [flat(3800), (3800, 3805.5, 3794.5, 3796)])
    (t,) = s.trades
    assert t.exit_reason == "SL" and t.volume == 0.04 and not _events(s, PartialClosed) and not _events(s, Modified)


def test_group_break_even_uses_the_weighted_entry_of_the_open_legs() -> None:
    m = Management(be_trigger_r=1.0, be_lock=0.3, be_group=True)
    legs = [_buy("a", 0.01, manage=m, manage_group="g"),
            PlaceOrder(order_id="b", kind="LIMIT", side="buy", volume=0.03, price=3798.0, sl=3795.0, tag="T", ref="r",
                       manage=m, manage_group="g")]
    # a fills 3800, b fills 3798 -> weighted entry 3798.50, weighted SL 3795 -> R 3.50, trigger 3802.00
    s = _session(legs, [flat(3800), (3800, 3800, 3797.9, 3799), (3799, 3802.1, 3799, 3802)])
    mods = _events(s, Modified)
    assert sorted(e.order_id for e in mods) == ["a", "b"] and {e.sl for e in mods} == {3798.8}
    assert all(e.level == 3802.0 for e in mods)


def test_break_even_after_the_tp_of_another_part() -> None:
    quick = _buy("q", 0.02, tp_r_multiple=1.0, manage_group="g")
    rest = _buy("r", 0.02, manage=Management(be_after_tp=True, be_lock=1.0), manage_group="g")
    s = _session([quick, rest], [flat(3800), (3800, 3805.1, 3800, 3804), (3804, 3804, 3800.9, 3802)])
    (q,) = [t for t in s.trades if t.order_id == "q"]
    assert q.exit_reason == "TP"
    (mod,) = _events(s, Modified)
    assert mod.order_id == "r" and mod.sl == 3801.0 and mod.time == q.exit_time  # acts from the next bar
    (r,) = [t for t in s.trades if t.order_id == "r"]
    assert (r.exit_reason, r.exit_price) == ("TRAIL", 3801.0)


# ---------------------------------------------------------------------------------------------- partial close

def test_partial_close_at_the_trigger_bar_close_and_the_rest_keeps_running() -> None:
    m = Management(partial_at_r=1.0, partial_share=0.5)
    s = _session([_buy(manage=m)], [flat(3800), (3801, 3805.2, 3801, 3804.1), (3804, 3808, 3804, 3808)])
    (pc,) = _events(s, PartialClosed)
    assert (pc.volume, pc.remaining, pc.price) == (0.02, 0.02, 3804.1)
    # worked example: gross 4.10 x 100 x 0.02 = 8.20; spread 0.30 x 100 x 0.02 = 0.60; commission 0.04 x 2 = 0.08
    assert round(pc.net_pnl, 2) == 7.52
    part, rest = s.trades
    assert (part.exit_reason, part.volume, part.meta["partial"]) == ("PARTIAL", 0.02, True)
    assert rest.volume == 0.02 and rest.exit_reason == "END_OF_DATA" and rest.meta["rest_after_partial"]
    assert round(part.initial_risk_usd + rest.initial_risk_usd, 6) == round(5.0 * 100 * 0.04, 6)
    # costs over both records = the costs of one unsplit 0.04 trade
    assert round(part.spread_cost + rest.spread_cost, 6) == round(0.30 * 100 * 0.04, 6)
    assert round(part.commission + rest.commission, 6) == round(0.04 * 4, 6)
    assert s.balance == pytest.approx(s.account.initial_balance + part.net_pnl + rest.net_pnl)


def test_partial_close_by_price_distance_once_and_not_below_the_minimum_lot() -> None:
    m = Management(partial_at_price=2.0, partial_share=0.5)
    s = _session([_buy(manage=m)], [flat(3800), (3800, 3802.5, 3800, 3802), (3802, 3803, 3802, 3803)])
    assert [e.volume for e in _events(s, PartialClosed)] == [0.02]  # once only
    s = _session([_buy(volume=0.01, manage=m)], [flat(3800), (3800, 3802.5, 3800, 3802)])
    assert not _events(s, PartialClosed) and [t.volume for t in s.trades] == [0.01]


def test_close_partial_action_at_the_next_bar_open() -> None:
    s = _session([_buy()], [flat(3800), flat(3801)] + [flat(3801)] * 13, [(3802, 3803, 3802, 3803)],
                 later=[ClosePartial(1, 0.03)])
    (pc,) = _events(s, PartialClosed)
    assert (pc.volume, pc.remaining, pc.price, pc.time) == (0.03, 0.01, 3802.0, START + pd.Timedelta(minutes=30))
    assert [t.volume for t in s.trades] == [0.03, 0.01]


# ------------------------------------------------------------------------------------------------ trailing

def test_price_trailing_starts_after_its_distance_and_only_tightens() -> None:
    m = Management(trail_start=3.0, trail_distance=2.0, trail_min_move=0.5)
    s = _session([_buy(manage=m)], [flat(3800), (3800, 3802.9, 3800, 3802.5),  # 2.9 < 3: not started
                                    (3802.5, 3804, 3802.5, 3803.5),  # best 3804 -> SL 3802
                                    (3803.5, 3804.3, 3803.5, 3804),  # +0.3 < min move 0.5: unchanged
                                    (3804, 3805, 3803.4, 3804.8),  # SL 3803 from the next bar (low 3803.4 safe)
                                    (3804.8, 3804.8, 3802.9, 3803)])  # out at 3803.00
    assert [e.sl for e in _events(s, Modified)] == [3802.0, 3803.0]
    (t,) = s.trades
    assert (t.exit_reason, t.exit_price) == ("TRAIL", 3803.0)


def test_atr_trail_distances_come_from_closed_bars_only() -> None:
    seen: list[tuple[pd.Timestamp, float | None, Any]] = []

    class Probe(PriceBlocksSystem):
        def on_bar_close(self, state, ctx):
            actions = super().on_bar_close(state, ctx)
            seen.append((ctx.now, state.last_atr, [a.manage for a in actions if isinstance(a, PlaceOrder)]))
            return actions

    params = {"initial_balance": 5000.0, "trail_kind": "atr", "trail_start": 1.0, "trail_distance": 1.5,
              "trail_atr_period": 8}
    frames = random_walk_frames(seed=3, vol=1.4)
    run_system_backtest(Probe(), "XAUUSD.x", START, END, inputs={"blocks": grid_blocks(low=3755.0)},
                        variant="XAU-Blocks-Live3-R", frames=frames, params=params)
    first = list(seen)
    m15 = frames[Timeframe.M15]
    now, atr, _ = first[20]
    closed = m15[m15["time"] + pd.Timedelta(minutes=15) <= now].iloc[-9:]
    hi, lo, cl = closed["high"].to_numpy(), closed["low"].to_numpy(), closed["close"].to_numpy()
    expect = sum(max(hi[i] - lo[i], abs(hi[i] - cl[i - 1]), abs(lo[i] - cl[i - 1])) for i in range(1, 9)) / 8
    assert atr == pytest.approx(expect)
    assert first[0][1] is None  # fewer than period + 1 closed bars: no ATR yet
    managed = [m for _, a, ms in first for m in ms if m is not None]
    assert managed and all(m.trail_distance == pytest.approx(1.5 * m.trail_start) for m in managed)
    # change every bar AFTER ``now``: the ATR seen up to ``now`` is the same (no look-ahead)
    cut = now
    changed = {tf: f.copy() for tf, f in frames.items()}
    for f in changed.values():
        later = f["time"] >= cut
        f.loc[later, ["open", "high", "low", "close"]] = f.loc[later, ["open", "high", "low", "close"]] + 7.0
    seen.clear()
    run_system_backtest(Probe(), "XAUUSD.x", START, END, inputs={"blocks": grid_blocks(low=3755.0)},
                        variant="XAU-Blocks-Live3-R", frames=changed, params=params)
    assert [(n, a) for n, a, _ in seen if n <= cut] == [(n, a) for n, a, _ in first if n <= cut]


# ----------------------------------------------------------------------------------------------- ladder split

@pytest.mark.parametrize("distances", [[5.7, 3.5], [6.0, 4.0, 2.0], [2.5, 4.0, 1.25, 7.0]])
@pytest.mark.parametrize(("mode", "weights"), [("equal_risk", None), ("equal_lots", None),
                                               ("custom", [1.0, 2.0, 3.0, 0.5])])
def test_split_keeps_the_signal_risk_whatever_the_number_of_legs(distances, mode, weights) -> None:
    raw = split_volumes(50.0, distances, mode, weights, 100.0)
    assert planned_risk(raw, distances) == pytest.approx(50.0, abs=1e-9)
    if mode == "equal_risk":
        assert len({round(v * d, 9) for v, d in zip(raw, distances)}) == 1
    if mode == "equal_lots":
        assert len({round(v, 12) for v in raw}) == 1


def test_split_worked_example() -> None:
    assert [round(v, 4) for v in split_volumes(50, [5.7, 3.5], "equal_risk")] == [0.0439, 0.0714]
    assert [round(v, 4) for v in split_volumes(50, [5.7, 3.5], "equal_lots")] == [0.0543, 0.0543]
    assert [round(v, 4) for v in split_volumes(50, [5.7, 3.5], "custom", [1, 2])] == [0.0394, 0.0787]


def _legs(variant: str, **params: Any) -> dict[str, list[PlaceOrder]]:
    res = run_system_backtest(SYSTEM, "XAUUSD.x", START, END, inputs={"blocks": grid_blocks()}, variant=variant,
                              frames=random_walk_frames(seed=2, vol=1.4),
                              params={"initial_balance": 100000.0, "max_open_risk_pct": 0.0, **params})
    groups: dict[str, list[Any]] = {}
    for t in res.trades:
        groups.setdefault(str(t.meta.get("signal_id")), []).append(t)
    return groups


@pytest.mark.parametrize("variant", ["XAU-Blocks-Live3-E2", "Live3-E3", "XAU-Blocks-Live3-NC", "XAU-Blocks-Live3-S2"])
@pytest.mark.parametrize("mode", ["equal_risk", "equal_lots", "custom"])
def test_every_multi_leg_entry_keeps_the_configured_risk(variant, mode) -> None:
    groups = _legs(variant, ladder_split=mode, ladder_w1=1.0, ladder_w2=2.0, ladder_w3=3.0)
    multi = [g for g in groups.values() if len(g) > 1]
    assert multi
    for legs in multi:
        planned = sum(float(t.meta["risk_pct_actual"]) for t in legs)  # % of the closed balance at the signal
        # planned on the estimated entries: never above risk_pct (2 %), below it only by the lot-step flooring
        assert 1.9 <= planned <= 2.0 + 1e-6, legs
        assert all(t.meta.get("ladder_split") == mode for t in legs)
        if mode == "equal_lots":
            assert len({t.volume for t in legs}) == 1


def test_split_is_off_by_default_and_ignored_with_a_fixed_lot() -> None:
    d = SCHEMA.defaults()
    assert d["ladder_split"] == "preset" and d["be_trigger"] == "off" and d["partial_close"] == "off"
    assert d["trail_kind"] == "off"
    fixed = _legs("Live3-E2", sizing="fixed", ladder_split="equal_risk")
    assert all("ladder_split" not in t.meta for g in fixed.values() for t in g)


# -------------------------------------------------------------------------------------- presets unchanged

# digests of the price_blocks presets on fixture data made with the code BEFORE P12 (engine 8825c3a, v15): trade
# count, total net and a hash of every trade (order id, side, volume, entry/exit time and price, reason, net)
BEFORE_P12 = {
    "XAU-Blocks-Mix|1": [50, 75.07, "875fb8b95c604574"],
    "XAU-Blocks-Mix|3": [52, -421.05, "e02883237c64f4a6"],
    "XAU-Blocks-Shahin|1": [50, 75.07, "875fb8b95c604574"],
    "XAU-Blocks-Shahin|3": [52, -421.05, "e02883237c64f4a6"],
    "XAU-Blocks-Live3-S2|1": [77, -273.04, "4d8c75cb87b01915"],
    "XAU-Blocks-Live3-S2|3": [90, -119.88, "2686355077c6a294"],
    "XAU-Blocks-Live3-R|1": [54, -580.67, "f202530cdc7093f8"],
    "XAU-Blocks-Live3-R|3": [66, -194.02, "80e4d807ab2e9efa"],
    "XAU-Blocks-Live3-E2|1": [81, -487.63, "8bdb49065f9e179f"],
    "XAU-Blocks-Live3-E2|3": [97, -217.27, "ac6776ffd506cf6f"],
    "XAU-Blocks-Live3-NC|1": [79, 304.03, "e4548ac23fb76499"],
    "XAU-Blocks-Live3-NC|3": [78, -871.83, "a1a1a647c86d3057"],
    "XAU-Blocks-Live1|1": [44, 11.42, "08029f56447fa93e"],
    "XAU-Blocks-Live1|3": [55, -6.03, "56a93d2bff03bcc4"],
    "Base|1": [67, 3.2, "23bbec3240d9e59a"],
    "Base|3": [69, 76.81, "d2f388cce0e98b13"],
    "Live3-E3|1": [20, 42.1, "9689df65d969ea9c"],
    "Live3-E3|3": [5, 43.98, "3e2cecdf4aef4fc3"],
    "Live3-P|1": [7, -3.0, "a7bc64fd839efefd"],
    "Live3-P|3": [7, 182.93, "a800ede9769eb6b1"],
}


def _digest(preset: str, seed: int) -> list[Any]:
    import hashlib

    res = run_system_backtest(SYSTEM, "XAUUSD.x", START, END, inputs={"blocks": grid_blocks(step=5.0)}, variant=preset,
                              params={"initial_balance": 5000.0}, frames=random_walk_frames(seed=seed, vol=1.4))
    rows = [(t.order_id, t.side, round(t.volume, 2), str(t.entry_time), round(t.entry_price, 2), str(t.exit_time),
             round(t.exit_price, 2), t.exit_reason, round(t.net_pnl, 6)) for t in res.trades]
    return [len(rows), round(sum(t.net_pnl for t in res.trades), 6),
            hashlib.sha256(json.dumps(rows).encode()).hexdigest()[:16]]


@pytest.mark.parametrize("key", sorted(BEFORE_P12))
def test_presets_give_the_same_trades_as_before_p12(key) -> None:
    preset, seed = key.split("|")
    assert _digest(preset, int(seed)) == BEFORE_P12[key]


def test_no_preset_turns_a_p12_rule_on() -> None:
    for name, values in SYSTEM.variants.items():
        params, errors = SYSTEM.resolve_params(name, {})
        assert not errors and not pbs._manage_on(params), name
        # v17: the two-entry six-TP preset shares its lots 2 : 1 on purpose (user 2026-12-24)
        assert pbs._split_on(params) is (name == "XAU-Blocks-Six-E2"), name


# ------------------------------------------------------------------------------- system: rules on real presets

def _run(variant: str = "XAU-Blocks-Mix", seed: int = 7, **params: Any):
    return run_system_backtest(SYSTEM, "XAUUSD.x", START, END, inputs={"blocks": grid_blocks(low=3755.0)},
                               variant=variant, frames=random_walk_frames(seed=seed, vol=1.4),
                               params={"initial_balance": 5000.0, **params})


def test_mix_break_even_after_the_quick_tp_moves_the_trail_part() -> None:
    res = _run(be_trigger="tp", be_lock=0.5)
    base = _run()
    quick_tp = [t for t in res.trades if t.meta.get("split") == "quick" and t.exit_reason == "TP"]
    assert quick_tp
    for q in quick_tp:
        twin = next(t for t in res.trades if t.meta.get("split") == "trail" and t.entry_time == q.entry_time
                    and t.side == q.side)
        sign = 1 if q.side == "buy" else -1
        if twin.exit_time > q.exit_time:  # still open after the quick TP: its SL is at least entry + 0.50
            assert (twin.sl - (twin.entry_price + sign * 0.5)) * sign >= -1e-9, twin
    assert len(res.trades) == len(base.trades)  # management never adds or drops a signal here


def test_partial_close_inside_the_exit_plan_parts_and_the_runner() -> None:
    res = _run("XAU-Blocks-Live3-R", exit_plan="1.5_3", exit_runner=True, partial_close="r", partial_at=1.0,
               partial_share=0.5)
    parts = [t for t in res.trades if t.exit_reason == "PARTIAL"]
    assert parts and all(t.meta.get("split") in ("tp1.5", "tp3", "runner") for t in parts)
    # every partial record has the rest of its position closed later (same order, later exit)
    for p in parts:
        rest = [t for t in res.trades if t.order_id == p.order_id and t.exit_reason != "PARTIAL"]
        assert len(rest) == 1 and rest[0].exit_seq > p.exit_seq and rest[0].entry_time == p.entry_time


def test_partial_profit_counts_once_in_the_signal_result() -> None:
    """The locked profit joins the signal's ONE result of the daily loss count; the block stays busy meanwhile."""
    params, _ = SYSTEM.resolve_params("XAU-Blocks-Live3-R", {"daily_loss_limit": True, "max_consecutive_losses": 1})
    inputs = load_inputs(SYSTEM, {"blocks": grid_blocks()})
    state = SYSTEM.new_state(params, inputs, RunSpec(symbol="XAUUSD.x", start=START, end=END, variant="x",
                                                     costs=ExecutionCosts()))
    bs = state.blocks[0]
    bs.open_position, bs.open_tag = 1, "S1"
    t = START + pd.Timedelta(hours=2)
    ref = bs.block.block_id
    assert SYSTEM.on_event(state, PartialClosed("o", 1, t, 3805.0, 0.02, 0.02, "PARTIAL", "buy", "S1", ref, 9.0)) == []
    assert bs.busy and bs.group_net == 9.0
    SYSTEM.on_event(state, Exited("o", 1, t, 3801.0, "TRAIL", "buy", "S1", ref, -3.0, False))
    assert not bs.busy and state.day_losses == 0 and not state.halted_days  # +9 - 3 = +6: not a loss


def test_no_look_ahead_management_with_all_rules_matches_minute_by_minute_live() -> None:
    """Batch backtest == a live poller that sees only closed bars, with every rule on."""
    params = {"be_trigger": "r_or_tp", "be_at_r": 0.8, "be_lock": 0.2, "be_scope": "group", "partial_close": "r",
              "partial_at": 1.0, "trail_kind": "atr", "trail_start": 1.0, "trail_distance": 1.0,
              "trail_atr_period": 8}
    frames = random_walk_frames(seed=5, vol=1.4)
    blocks = {"blocks": grid_blocks(low=3755.0)}
    batch = run_system_backtest(SYSTEM, "XAUUSD.x", START, END, inputs=blocks, variant="XAU-Blocks-Mix", frames=frames,
                                params={"initial_balance": 5000.0, **params})
    clean, _ = SYSTEM.resolve_params("XAU-Blocks-Mix", {"initial_balance": 5000.0, **params})
    s = SystemSession(SYSTEM, clean, load_inputs(SYSTEM, blocks),
                      RunSpec(symbol="XAUUSD.x", start=START, end=END, variant="XAU-Blocks-Mix",
                              costs=SYSTEM.default_costs(clean, None)))
    for at in pd.date_range(START + pd.Timedelta(minutes=1), END, freq="1min"):
        closed = {tf: f[f["time"] + tf.delta <= at].reset_index(drop=True) for tf, f in frames.items()}
        s.sync(closed, at)
        s.advance(closed, at)
    s.finish(frames, END)
    key = lambda t: (t.order_id, t.volume, t.exit_reason, round(t.exit_price, 2), round(t.net_pnl, 6))  # noqa: E731
    assert [key(t) for t in s.trades] == [key(t) for t in batch.trades]
    assert any(t.exit_reason == "PARTIAL" for t in batch.trades)


# ---------------------------------------------------------------------------------------------- live mapping

def test_live_runner_reports_the_partial_close_and_the_store_adds_it(tmp_path) -> None:
    class Silent:
        def notify(self, *a: Any, **kw: Any) -> None:
            pass

    path = tmp_path / "b.csv"
    path.write_bytes(grid_blocks(low=3755.0))
    start = pd.Timestamp(DAY, tz="UTC") + pd.Timedelta(hours=1)
    runner = LiveSystemRunner(SYSTEM, preset="XAU-Blocks-Mix", symbol="XAUUSD.x",
                              inputs=load_inputs(SYSTEM, {"blocks": path}), day=start.date(), started_at=start,
                              journal=Journal(tmp_path / "j", "s1"), notifier=Silent(), start_mode="now",
                              overrides={"initial_balance": 5000.0, "partial_close": "r", "partial_at": 1.0})
    frames = random_walk_frames(seed=7, vol=1.4)
    feed = ReplayFeed(frames, runner.system.decision_timeframe, start.date())
    runner.warm_up(feed.snapshot(start))
    for at in pd.date_range(start + pd.Timedelta(minutes=1), END, freq="1min"):
        closed = {tf: f[f["time"] + tf.delta <= at].reset_index(drop=True) for tf, f in frames.items()}
        runner.step(Snapshot(frames=closed, until=at.floor("15min"), bid=None, ask=None, tick_utc=at, source="replay",
                             fill_until=at))
    parts = [e for e in runner.session.events if isinstance(e, PartialClosed)]
    assert parts
    import csv

    rows = list(csv.DictReader((tmp_path / "j" / "events.csv").open(encoding="utf-8")))
    partial = [r for r in rows if r["event"] == "partial"]
    assert len(partial) == len(parts) and partial[0]["net_pnl"]
    oid = partial[0]["order_id"]
    mine = [r for r in rows if r["order_id"] == oid]
    out = _outcome(mine)
    exit_row = next((r for r in mine if r["event"] == "exit"), None)
    if exit_row is not None:
        assert out["virtual_pnl"] == pytest.approx(float(exit_row["net_pnl"]) + float(partial[0]["net_pnl"]), abs=0.011)


def test_bridge_partial_close_keeps_the_share_and_is_never_done_twice(tmp_path) -> None:
    from test_trade_executor import T0, Desk

    mt5 = FakeTradeMt5()
    desk = Desk(mt5, tmp_path).start()
    desk.batch(PlaceOrder(order_id="o1", kind="MARKET", side="buy", volume=0.04, sl=3995.0, tag="S1", ref="T1"))
    (pos,) = mt5.positions.values()
    mt5.bid = 4004.0
    part = PartialClosed("o1", 1, T0, 4004.0, 0.02, 0.02, "PARTIAL", "buy", "S1", "T1", 7.5)
    desk.batch(part)
    assert pos.volume == pytest.approx(0.02) and pos.sl > 0
    sent = len(mt5.requests)
    desk.bridge._partials["o1"] = 0.02  # the same request again (a lost answer): nothing more is closed
    desk.batch()
    assert len(mt5.requests) == sent and pos.volume == pytest.approx(0.02)
    assert any("بخشی" in t for t, _, _ in desk.said)
    desk.batch(Exited("o1", 1, T0, 4001.0, "TRAIL", "buy", "S1", "T1", 2.0, False))
    assert not mt5.positions
    rows = [json.loads(x) for x in (tmp_path / "real-s1.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    assert any(r.get("request", {}).get("op") == "partial" for r in rows)


def test_executor_refuses_a_partial_below_the_minimum_or_without_a_stop(tmp_path) -> None:
    from test_trade_executor import _executor, _order

    mt5 = FakeTradeMt5()
    ex = _executor(mt5)
    a = ex.handle(_order(volume=0.02))
    ticket = a["ticket"]
    bad = ex.handle({"op": "partial", "token": "awtest", "ticket": ticket, "keep": 0.0})
    assert not bad["ok"] and bad["error"] == "volume" and mt5.positions[ticket].volume == 0.02
    mt5.positions[ticket].sl = 0.0
    no_sl = ex.handle({"op": "partial", "token": "awtest", "ticket": ticket, "keep": 0.01})
    assert not no_sl["ok"] and no_sl["error"] == "no_sl" and mt5.positions[ticket].volume == 0.02
    mt5.positions[ticket].sl = 3995.0
    ok = ex.handle({"op": "partial", "token": "awtest", "ticket": ticket, "keep": 0.01})
    assert ok["ok"] and ok["state"] == "partial" and mt5.positions[ticket].volume == pytest.approx(0.01)
    assert ex.handle({"op": "partial", "token": "awtest", "ticket": ticket, "keep": 0.01})["state"] == "unchanged"
    assert ex.handle({"op": "partial", "token": "nope", "ticket": 999, "keep": 0.01})["state"] == "gone"


def test_a_live_day_with_every_rule_mirrors_volumes_and_stops_in_the_account(tmp_path) -> None:
    """Minute by minute with one permission: partial closes, break-even and the ATR trail reach the real positions."""
    from test_trade_executor import Desk, _runner

    frames = random_walk_frames(seed=7, vol=1.4)
    start = pd.Timestamp(DAY, tz="UTC") + pd.Timedelta(hours=1)
    runner = _runner(tmp_path, "XAU-Blocks-Mix", start, start_mode="now",
                     overrides={"initial_balance": 5000.0, "partial_close": "r", "partial_at": 1.0,
                                "be_trigger": "r_or_tp", "be_at_r": 0.8, "be_lock": 0.2, "trail_kind": "atr",
                                "trail_start": 1.0, "trail_distance": 1.2, "trail_atr_period": 8})
    mt5 = FakeTradeMt5(spread=0.0)
    mt5.account.equity = 1e7
    desk = Desk(mt5, tmp_path, max_risk_pct=50.0).start()
    feed = ReplayFeed(frames, runner.system.decision_timeframe, start.date())
    runner.warm_up(feed.snapshot(start))
    runner.trader = desk.bridge
    checked = 0
    for bar in frames[runner.system.fill_timeframe].itertuples():
        at = bar.time + pd.Timedelta(minutes=1)
        mt5.bid = float(bar.close)
        for o in [o for o in mt5.orders.values() if (mt5.bid - o.price_open) * (1 if o.type == 2 else -1) <= 0]:
            mt5.fill_limit(o.ticket)
        closed = {tf: f[f["time"] + tf.delta <= at].reset_index(drop=True) for tf, f in frames.items()}
        runner.step(Snapshot(frames=closed, until=at.floor("15min"), bid=mt5.bid, ask=mt5.bid, tick_utc=at, source="mt5",
                             fill_until=at))
        tokens = {r["token"]: oid for oid, r in desk.bridge._orders.items()}
        virtual = {p.order_id: p for p in runner.session.position_views()}
        pending = {o.order_id for o in runner.session.pending_views()}
        for p in mt5.positions.values():
            oid = tokens.get(p.comment)
            assert p.sl > 0 and (oid in virtual or oid in pending), at  # a market order is sent before its virtual fill
            if oid in virtual:
                assert p.volume == pytest.approx(virtual[oid].volume), (at, p.comment)
                checked += 1
    assert checked > 0 and any(isinstance(e, PartialClosed) for e in runner.session.events)
    rows = [json.loads(x) for x in (tmp_path / "real-s1.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    assert any(r.get("request", {}).get("op") == "partial" and r["answer"].get("state") == "partial" for r in rows)
    assert any(r.get("request", {}).get("op") == "modify" and r["answer"].get("state") == "moved" for r in rows)
    assert desk.bridge.view()["waiting"] == 0
    runner.end_of_day(frames)
    assert not mt5.positions and not mt5.orders
    assert all(r["sl"] > 0 for r in mt5.requests if r["action"] in (1, 5) and not r.get("position"))


def test_assumptions_describe_the_rules_only_when_on() -> None:
    off, _ = SYSTEM.resolve_params("XAU-Blocks-Live3-S2", {})
    on, _ = SYSTEM.resolve_params("XAU-Blocks-Live3-S2", {"ladder_split": "custom", "be_trigger": "r_or_tp",
                                                          "partial_close": "r", "trail_kind": "atr"})
    text_off, text_on = " ".join(SYSTEM.assumptions_fa(off)), " ".join(SYSTEM.assumptions_fa(on))
    for word in ("ریسک‌فری خودکار", "بستن بخشی خودکار", "حد ضرر متحرک با فاصله", "تقسیم حجم پله‌ها"):
        assert word in text_on and word not in text_off
