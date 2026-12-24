"""V2 confirmation entries, account model, % guards, daily account guard, multi-file inputs, weekly breakdown."""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import Any, ClassVar

import pandas as pd
import pytest

from alpha_engine.data.schema import Timeframe
from alpha_engine.strategy.params import ParamSchema
from alpha_engine.systems.account import (
    ACCOUNT_PARAM_SPECS,
    AccountConfig,
    DailyAccountGuard,
    pct_to_price_distance,
)
from alpha_engine.systems.base import BarContext, RunSpec, TradingSystem
from alpha_engine.systems.execution import SystemSession
from alpha_engine.systems.orders import Cancelled, PlaceOrder, TradeRecord
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.report import breakdown_rows, iso_week, trade_stats, weekly_rows
from alpha_engine.systems.runner import SystemRunError, check_coverage, load_inputs, run_system_backtest
from alpha_engine.tools import run_system
from fixtures.system_bars import DAY, blocks_csv, flat, frames_from_m15

SYSTEM = PriceBlocksSystem()
START = pd.Timestamp(f"{DAY} 01:00", tz="UTC")
BLOCK = blocks_csv([("X", 3800.0, 3799.0, "blue")])


def run(segments, blocks=BLOCK, variant="V2-Base", params=None, start=START):
    frames = frames_from_m15(segments, start=str(start.tz_localize(None)))
    end = start + pd.Timedelta(minutes=15 * len(segments))
    return run_system_backtest(SYSTEM, "XAUUSD.x", start, end, inputs={"blocks": blocks}, variant=variant,
                               params=params, frames=frames)


def session(system, segments, params, blocks=BLOCK, start=START, variant="Base"):
    frames = frames_from_m15(segments, start=str(start.tz_localize(None)))
    end = start + pd.Timedelta(minutes=15 * len(segments))
    clean, errors = system.resolve_params(variant, params)
    assert not errors, errors
    inputs = load_inputs(system, {"blocks": blocks}) if system.inputs else {}
    spec = RunSpec(symbol="XAUUSD.x", start=start, end=end, variant=variant, costs=system.default_costs(clean, None))
    s = SystemSession(system, clean, inputs, spec)
    s.sync(frames, end)
    s.finish(frames, end)
    return s


# ------------------------------------------------------------------------------------- V2 entries

def test_v2_confirmed_bounce_enters_at_next_open_with_structural_sl_and_2r() -> None:
    result = run([
        [flat(3805)],
        [(3805, 3805, 3799.8, 3800.5), (3800.5, 3801.6, 3800.5, 3801.5)],  # touch 3800, close 3801.5 >= 3801
        [(3801.7, 3802.0, 3801.0, 3801.8), (3801.8, 3810.2, 3801.8, 3810.0)],
    ])
    t = result.trades[0]
    assert (t.tag, t.side, t.meta["entry_mode"]) == ("S1", "buy", "confirm")
    assert t.placed_at == START + pd.Timedelta(minutes=30)  # the confirmation bar's close
    assert t.entry_time == START + pd.Timedelta(minutes=30) and t.entry_price == 3801.7  # next bar's first M1 open
    assert t.sl == 3797.5  # lower 3799 - buffer 1.50
    assert t.tp == pytest.approx(3801.7 + 2 * 4.2)  # 2R from the fill: 3810.10
    assert t.exit_reason == "TP" and t.exit_price == pytest.approx(3810.1)
    assert t.initial_risk_usd == pytest.approx(4.2)
    assert t.r_multiple == pytest.approx((8.4 - 0.34) / 4.2)


def test_v2_3r_take_profit() -> None:
    result = run([
        [flat(3805)],
        [(3805, 3805, 3799.8, 3800.5), (3800.5, 3801.6, 3800.5, 3801.5)],
        [(3801.7, 3802.0, 3801.0, 3801.8)],
    ], variant="V2-3R")
    assert result.trades[0].tp == pytest.approx(3801.7 + 3 * 4.2)


def test_v2_confirmed_pullback_after_breakout() -> None:
    result = run([
        [flat(3795)],  # side below
        [(3795.0, 3802.0, 3795.0, 3802.0)],  # breakout up (touches 3800 but it is the breakout bar itself)
        [(3802.0, 3802.0, 3799.9, 3801.2)],  # later bar: touch the broken edge, close 1.2 above -> S2'
        [(3801.3, 3801.5, 3801.0, 3801.4), (3801.4, 3809.0, 3801.4, 3809.0)],
    ])
    assert [(t.tag, t.side, t.exit_reason) for t in result.trades] == [("S2", "buy", "TP")]
    t = result.trades[0]
    assert t.placed_at == START + pd.Timedelta(minutes=45) and t.entry_price == 3801.3
    assert t.sl == 3797.5 and t.tp == pytest.approx(3801.3 + 2 * 3.8)
    assert result.notes["breakouts_up"] == 1


def test_v2_s2only_ignores_bounces() -> None:
    bounce = [
        [flat(3805)],
        [(3805, 3805, 3799.8, 3800.5), (3800.5, 3801.6, 3800.5, 3801.5)],
        [(3801.7, 3802.0, 3801.0, 3801.8)],
    ]
    assert run(bounce, variant="V2-S2only").trades == []
    assert len(run(bounce, variant="V2-Base").trades) == 1


def test_v2_skips_when_risk_is_out_of_range() -> None:
    wide = blocks_csv([("X", 3810.0, 3799.0, "blue")])  # 11.00 wide: SL 3797.5, close 3811.5 -> risk 14.00
    result = run([
        [flat(3815)],
        [(3815, 3815, 3809.8, 3811.0), (3811.0, 3811.6, 3811.0, 3811.5)],
        [flat(3811.5)],
    ], blocks=wide)
    assert result.trades == [] and result.orders_placed == 0
    assert result.notes["skipped_orders"]["risk_out_of_range_S1"] == 1
    narrow = run([[flat(3815)], [(3815, 3815, 3809.8, 3811.0), (3811.0, 3811.6, 3811.0, 3811.5)],
                  [flat(3811.5)]], blocks=wide, params={"max_risk": 15.0})
    assert len(narrow.trades) == 1


def test_fill_beyond_structural_stop_closes_at_fill_price() -> None:
    result = run([
        [flat(3805)],
        [(3805, 3805, 3799.8, 3800.5), (3800.5, 3801.6, 3800.5, 3801.5)],
        [(3796.0, 3797.0, 3795.5, 3796.5)],  # next bar gaps below the SL 3797.5
    ])
    t = result.trades[0]
    assert t.entry_price == 3796.0 and t.exit_price == 3796.0 and t.exit_reason == "SL"
    assert t.gross_pnl == pytest.approx(0.0) and t.net_pnl == pytest.approx(-0.34)


# ----------------------------------------------------------------------------------- % per trade

def test_pct_to_price_distance() -> None:
    assert pct_to_price_distance(1000.0, 0.2, 100.0, 0.01, 2) == 2.0
    assert pct_to_price_distance(1000.0, 0.1, 100.0, 0.01, 2) == 1.0
    assert pct_to_price_distance(998.66, 0.2, 100.0, 0.01, 2) == 2.0  # 1.99732 -> 2.00
    assert pct_to_price_distance(1500.0, 0.1, 100.0, 0.02, 2) == 0.75
    with pytest.raises(ValueError):
        pct_to_price_distance(1000.0, 0.1, 0.0, 0.01)


@pytest.mark.parametrize("variant", ["U", "U0"])
def test_user_scenario_manual_exit_at_0_1_pct(variant: str) -> None:
    result = run([
        [flat(3805)],
        [(3805, 3805, 3799.6, 3800.5), (3800.5, 3801.2, 3800.5, 3801.1)],
    ], variant=variant)
    t = result.trades[0]
    assert (t.sl, t.tp) == (3798.0, 3801.0)  # 0.2 % / 0.1 % of 1000 at 0.01 lot = 2.00 / 1.00
    assert t.exit_reason == "MANUAL" and t.exit_price == 3801.0
    assert t.net_pnl == pytest.approx(1.0 - 0.34)
    assert result.final_balance == pytest.approx(1000.66)


# --------------------------------------------------------------------------------- daily account guard

def test_account_guard_unit() -> None:
    guard = DailyAccountGuard(AccountConfig(1000.0, daily_loss_stop_pct=3.0, daily_profit_stop_pct=6.0))
    d1, d2 = pd.Timestamp("2026-12-01").date(), pd.Timestamp("2026-12-02").date()
    balance = 1000.0
    for k in range(12):
        assert guard.on_exit(d1, -2.34, balance) is None
        balance -= 2.34
    assert guard.on_exit(d1, -2.34, balance) == "loss"  # 13 x -2.34 = -30.42 <= -30.00
    assert guard.blocked(d1) and not guard.blocked(d2)
    balance -= 2.34
    assert guard.on_exit(d2, 57.0, balance) is None  # 57.00 < 6 % x 969.58 = 58.17
    assert guard.on_exit(d2, 1.5, balance + 57.0) == "profit"  # 58.50 >= 58.17
    assert guard.day_start_balance == pytest.approx(969.58)


TWO_DAYS = blocks_csv([("X", 3800.0, 3799.0, "blue"), ("Y", 3820.0, 3819.0, "red")]) + \
    blocks_csv([("X2", 3800.0, 3799.0, "blue")], day="2026-12-02").split(b"\n", 1)[1]
LATE = pd.Timestamp(f"{DAY} 23:00", tz="UTC")
LOSS_THEN_NEXT_DAY = [
    [flat(3805)],  # X buy limit 3800 (SL 2.00), Y sell limit 3819
    [(3805, 3805, 3799.6, 3799.8), (3799.8, 3799.8, 3797.5, 3797.6)],  # fill X then SL: -2.34 -> daily stop
    [flat(3797.6)],
    [flat(3797.6)],
    [flat(3805)],  # 2026-12-02 00:00: a new day, X2 buy limit allowed
    [(3805, 3805, 3799.6, 3800.5), (3800.5, 3801.2, 3800.5, 3801.1)],
]


def test_daily_loss_stop_cancels_pending_and_blocks_rest_of_day_only() -> None:
    s = session(SYSTEM, LOSS_THEN_NEXT_DAY, {"daily_loss_stop_pct": 0.2, "sl_pct": 0.2, "manual_tp_pct": 0.1},
                blocks=TWO_DAYS, start=LATE)
    assert [(t.ref, t.exit_reason, t.exit_time.date().isoformat()) for t in s.trades] == [
        ("X", "SL", DAY), ("X2", "MANUAL", "2026-12-02")]
    guard_cancels = [e for e in s.events if isinstance(e, Cancelled) and e.reason == "account_guard"]
    assert [e.ref for e in guard_cancels] == ["Y"]
    assert s.guard.stopped == {pd.Timestamp(DAY).date(): "loss"}
    assert s.state.skipped.get("account_guard", 0) >= 1  # the X breakout's S2 was not placed that day
    assert not [t for t in s.trades if t.tag == "S2"]
    # without the guard the Y order stays and the S2 pullback order is placed
    free = session(SYSTEM, LOSS_THEN_NEXT_DAY, {"sl_pct": 0.2, "manual_tp_pct": 0.1}, blocks=TWO_DAYS, start=LATE)
    assert not [e for e in free.events if isinstance(e, Cancelled) and e.reason == "account_guard"]
    assert free.orders_placed > s.orders_placed


class _EveryBar(TradingSystem):
    """Test system: a market buy at every decision close while flat. It ignores ``ctx.entries_blocked`` on
    purpose, so the core's own refusal is exercised."""

    name: ClassVar[str] = "every_bar"
    version: ClassVar[int] = 1
    title_fa: ClassVar[str] = "آزمایشی"
    timeframes: ClassVar[tuple[Timeframe, ...]] = (Timeframe.M1, Timeframe.M15)
    decision_timeframe: ClassVar[Timeframe] = Timeframe.M15
    fill_timeframe: ClassVar[Timeframe] = Timeframe.M1
    param_schema: ClassVar[ParamSchema] = ParamSchema(list(ACCOUNT_PARAM_SPECS))

    def new_state(self, params, inputs, run) -> dict[str, Any]:
        return {"n": 0, "balances": [], "blocked": []}

    def on_bar_close(self, state, ctx: BarContext):
        state["balances"].append(ctx.balance)
        state["blocked"].append(ctx.entries_blocked)
        if ctx.positions or ctx.pending:
            return []
        state["n"] += 1
        return [PlaceOrder(order_id=f"o{state['n']}", kind="MARKET", side="buy", volume=0.01, sl_distance=2.0,
                           tp_distance=1.0, tag="T", ref="r")]


def test_daily_profit_stop_refuses_new_orders_in_the_core() -> None:
    system = _EveryBar()
    system.check_definition()
    # o1: market buy at 3800 (TP 3801 not checked on the entry bar), TP on the next M1 bar -> +0.66 -> stop
    segments = [[flat(3800)], [flat(3800), (3800, 3801.5, 3800, 3801.0)], [flat(3801.2)],
                [(3801.2, 3802.5, 3801.2, 3802.3)]]
    s = session(system, segments, {"daily_profit_stop_pct": 0.05})  # +0.50 USD
    assert len(s.trades) == 1 and s.trades[0].net_pnl == pytest.approx(0.66)
    assert s.guard.stopped == {pd.Timestamp(DAY).date(): "profit"}
    assert s.guard_refused >= 1
    assert any(isinstance(e, Cancelled) and e.reason == "account_guard" for e in s.events)
    assert s.state["balances"][-1] == pytest.approx(1000.66) and s.state["blocked"][-1] is True
    free = session(system, segments, {})
    assert len(free.trades) == 2 and free.guard_refused == 0


def test_open_position_keeps_running_after_a_stop() -> None:
    blocks = blocks_csv([("X", 3800.0, 3799.0, "blue"), ("Y", 3795.0, 3794.0, "red")])
    s = session(SYSTEM, [
        [flat(3805)],  # buy limits: X at 3800 (SL 3790), Y at 3795 (SL 3785); 1 % = 10.00
        [(3805, 3805, 3799.6, 3799.8),  # X filled
         (3799.8, 3799.8, 3794.8, 3795.2),  # Y filled
         (3795.2, 3795.2, 3789.5, 3790.0),  # X stopped: -10.34 <= -5.00 -> daily stop
         (3790.0, 3790.0, 3784.5, 3785.0)],  # Y was already open and still runs to its own SL
    ], {"daily_loss_stop_pct": 0.5, "sl_pct": 1.0, "manual_tp_pct": 1.0}, blocks=blocks)
    assert [(t.ref, t.exit_reason) for t in s.trades] == [("X", "SL"), ("Y", "SL")]
    assert s.trades[1].exit_time > s.trades[0].exit_time
    assert s.guard.stopped == {pd.Timestamp(DAY).date(): "loss"}


# ---------------------------------------------------------------------------------------- account stats

def test_account_and_r_metrics() -> None:
    def rec(seq: int, pnl: float, risk: float | None = 7.0) -> TradeRecord:
        t = pd.Timestamp(f"{DAY} 10:00", tz="UTC") + pd.Timedelta(minutes=seq)
        return TradeRecord(trade_id=seq, order_id=str(seq), tag="S1", ref="X", side="buy", volume=0.01, placed_at=t,
                           activated_at=None, entry_time=t, entry_price=1.0, sl=None, tp=None, exit_time=t,
                           exit_price=1.0, exit_reason="TP", gross_pnl=pnl, spread_cost=0.0, commission=0.0,
                           net_pnl=pnl, ambiguous=False, gap_fill=False, entry_spread_price=0.0,
                           spread_source="data", entry_seq=2 * seq, exit_seq=2 * seq + 1, initial_risk_usd=risk)

    s = trade_stats([rec(1, 6.66), rec(2, -7.34), rec(3, -7.34), rec(4, 6.66, None)], initial_balance=1000.0)
    assert s["return_pct"] == pytest.approx(-0.136)
    assert s["max_drawdown_pct"] == pytest.approx(1.468)
    assert s["trades_with_r"] == 3
    assert s["avg_r"] == pytest.approx((6.66 - 7.34 - 7.34) / 7.0 / 3)
    assert trade_stats([rec(1, 1.0)])["return_pct"] is None  # no balance given


# ------------------------------------------------------------------------------- multi-file / weeks

def test_multi_file_blocks_are_combined_and_duplicates_rejected() -> None:
    a = blocks_csv([("A1", 3800.0, 3799.0, "blue")], day="2026-11-27")
    b = blocks_csv([("B1", 3800.0, 3799.0, "red"), ("B2", 3799.0, 3798.0, "none")], day="2026-11-30")
    loaded = load_inputs(SYSTEM, {"blocks": [a, b]})["blocks"]
    assert [blk.block_id for blk in loaded.value.blocks] == ["A1", "B1+B2"]
    assert len(loaded.files) == 2 and loaded.sha256 not in {f["sha256"] for f in loaded.files}
    dup = blocks_csv([("A1", 3790.0, 3789.0, "red")], day="2026-11-30")
    with pytest.raises(SystemRunError, match="تکراری"):
        load_inputs(SYSTEM, {"blocks": [a, dup]})


def test_iso_week_and_weekly_breakdown() -> None:
    assert iso_week(pd.Timestamp("2026-11-27 10:00", tz="UTC")) == "2026-W48"
    assert iso_week(pd.Timestamp("2026-11-30 10:00", tz="UTC")) == "2026-W49"

    def rec(seq: int, day: str, pnl: float, tag: str = "S1") -> TradeRecord:
        t = pd.Timestamp(f"{day} 10:00", tz="UTC")
        return TradeRecord(trade_id=seq, order_id=str(seq), tag=tag, ref="X", side="buy", volume=0.01, placed_at=t,
                           activated_at=None, entry_time=t, entry_price=1.0, sl=None, tp=None, exit_time=t,
                           exit_price=1.0, exit_reason="TP", gross_pnl=pnl, spread_cost=0.0, commission=0.0,
                           net_pnl=pnl, ambiguous=False, gap_fill=False, entry_spread_price=0.0,
                           spread_source="data", entry_seq=2 * seq, exit_seq=2 * seq + 1)

    fake = SimpleNamespace(variant="V", initial_balance=1000.0,
                           trades=[rec(1, "2026-11-26", 5.0), rec(2, "2026-11-27", -2.0, "S2"),
                                   rec(3, "2026-12-01", 3.0)])
    rows = {(r["strategy"], r["week"]): r for r in breakdown_rows([fake], "week")}
    assert rows[("total", "2026-W48")]["net_pnl_usd"] == pytest.approx(3.0)
    assert rows[("total", "2026-W48")]["trades"] == 2 and rows[("S2", "2026-W48")]["trades"] == 1
    assert rows[("total", "2026-W49")]["net_pnl_usd"] == pytest.approx(3.0)
    weekly = weekly_rows([fake])
    assert [w[1] for w in weekly] == ["2026-W48", "2026-W49"] and weekly[0][7] == pytest.approx(0.3)


def test_partial_weekday_does_not_abort_only_an_empty_one() -> None:
    frames = frames_from_m15([[flat(3800)]] * 4, start="2026-11-26 19:00")  # 19:00-20:00 only
    tail = frames_from_m15([[flat(3800)]] * 2, start="2026-11-26 23:00")
    nxt = frames_from_m15([[flat(3800)]] * 3, start="2026-11-27 18:00")
    merged = {tf: pd.concat([frames[tf], tail[tf], nxt[tf]], ignore_index=True) for tf in frames}
    start, end = pd.Timestamp("2026-11-26", tz="UTC"), pd.Timestamp("2026-11-28", tz="UTC")
    assert check_coverage(merged, start, end) == []  # gap 20:00-23:00 and an early Friday close are fine
    empty_friday = {tf: f[f["time"] < pd.Timestamp("2026-11-27", tz="UTC")] for tf, f in merged.items()}
    errors = check_coverage(empty_friday, start, end)
    assert errors and "2026-11-27" in errors[0]


def test_cli_accepts_several_block_files(tmp_path, make_settings) -> None:
    from alpha_engine.data.cache import CacheMeta, OhlcvCache

    data_dir = tmp_path / "data"
    frames = frames_from_m15([[flat(3805)], [(3805, 3805, 3799.6, 3800.5), (3800.5, 3807.2, 3800.5, 3807.0)]])
    cache = OhlcvCache(data_dir)
    for tf, frame in frames.items():
        cache.write("XAUUSD.x", tf, frame, CacheMeta(symbol="XAUUSD.x", timeframe=tf.value, source="seed",
                                                     fetched_at_utc="2026-12-08T00:00:00Z"))
    a, b, c = tmp_path / "a.csv", tmp_path / "b.csv", tmp_path / "c.csv"
    a.write_bytes(BLOCK)
    b.write_bytes(blocks_csv([("Y", 3820.0, 3819.0, "red")]))
    c.write_bytes(blocks_csv([("Z", 3790.0, 3789.0, "none")]))
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    out_dir = tmp_path / "out"
    out = io.StringIO()
    code = run_system.run(["--system", "price_blocks", "--symbol", "XAUUSD.x", "--start", f"{DAY} 01:00",
                           "--end", f"{DAY} 01:30", "--input", f"blocks={a}", "--input", f"blocks={b},{c}",
                           "--variants", "Base,U,V2-Base", "--out", str(out_dir)], settings=settings, out=out)
    assert code == 0, out.getvalue()
    for name in ("blocks_1.csv", "blocks_2.csv", "blocks_3.csv"):
        assert (out_dir / "inputs" / name).is_file()
    assert (out_dir / "breakdown_week.csv").is_file()
    html = (out_dir / "report.html").read_text(encoding="utf-8")
    assert "مقایسه همه نسخه‌ها" in html and "V2-Base" in html and "2026-W49" in html
    out2 = io.StringIO()
    assert run_system.run(["--system", "price_blocks", "--symbol", "XAUUSD.x", "--start", f"{DAY} 01:00",
                           "--end", f"{DAY} 01:30", "--input", f"blocks={a},{a}"], settings=settings, out=out2) == 1
    assert "تکراری" in out2.getvalue()


def test_new_variants_are_listed_with_base_and_a_to_f() -> None:
    assert list(SYSTEM.variants) == ["Base", "A", "B", "C", "D", "E", "F", "U", "U0", "V2-Base", "V2-3R",
                                     "V2-S2only", "V2-E", "V2-U", "XAU-Blocks-Live1",
                                     "XAU-Blocks-Live2", "Live1-X", "Live2-R2", "Live3-T",
                                     "Live3-T-noTP", "Live3-E2", "Live3-E2-noTP", "Live3-E3", "Live3-P",
                                     "XAU-Blocks-Live3-R", "XAU-Blocks-Live3-E2", "XAU-Blocks-Live3-S2", "Live3-E2-g0.5m", "Live3-E2-g0.5f", "Live3-E2-g1m", "Live3-E2-g1f", "Live3-E2-g1.5m", "Live3-E2-g1.5f", "XAU-Blocks-Live3-NC", "NC-a2", "NC-a4", "NC-a5", "NC-s50", "XAU-Blocks-Shahin", "XAU-Blocks-Mix", "XAU-Blocks-Shahin-0.1", "XAU-Blocks-Mix-1", "XAU-Blocks-Six-E2", "XAU-Blocks-Six"]
    for name in SYSTEM.variants:
        params, errors = SYSTEM.resolve_params(name)
        assert not errors, name
    base, _ = SYSTEM.resolve_params("Base")
    assert base["entry_mode"] == "limit" and base["sl_pct"] == 0 and base["daily_loss_stop_pct"] == 0
    u, _ = SYSTEM.resolve_params("U")
    assert (u["sl_pct"], u["manual_tp_pct"], u["daily_loss_stop_pct"], u["daily_profit_stop_pct"]) == (0.2, 0.1, 3, 6)
    v2u, _ = SYSTEM.resolve_params("V2-U")
    assert v2u["entry_mode"] == "confirm" and v2u["sl_pct"] == 0 and v2u["daily_profit_stop_pct"] == 6
