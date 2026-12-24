"""Runner, report, CLI and registry of order-based systems: causality, live-style stepping, stats consistency."""

from __future__ import annotations

import csv
import hashlib
import io
import math

import pandas as pd
import pytest

from alpha_engine.data.cache import CacheMeta, OhlcvCache
from alpha_engine.data.schema import Timeframe
from alpha_engine.systems import registry
from alpha_engine.systems.base import RunSpec, TradingSystem
from alpha_engine.systems.execution import SystemSession
from alpha_engine.systems.legacy import LegacyStrategySystem
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.report import TRADE_COLUMNS, stats_table, trade_rows, trade_stats, write_outputs
from alpha_engine.systems.runner import SystemRunError, check_coverage, load_inputs, run_system_backtest
from alpha_engine.tools import run_system
from fixtures.system_bars import DAY, aggregate_m15, grid_blocks, random_walk_frames

SYSTEM = PriceBlocksSystem()
START = pd.Timestamp(f"{DAY} 01:00", tz="UTC")
END = pd.Timestamp(f"{DAY} 21:00", tz="UTC")
BLOCKS = grid_blocks()


@pytest.fixture(scope="module")
def frames():
    return random_walk_frames()


@pytest.fixture(scope="module")
def all_results(frames):
    return [run_system_backtest(SYSTEM, "XAUUSD.x", START, END, inputs={"blocks": BLOCKS}, variant=v, frames=frames)
            for v in SYSTEM.variants]


def test_random_walk_produces_trades_of_both_strategies(all_results) -> None:
    base = all_results[0]
    assert base.variant == "Base"
    tags = {t.tag for t in base.trades}
    assert tags == {"S1", "S2"} and len(base.trades) >= 10
    assert base.max_concurrent >= 1 and base.decision_bars == 80 and base.fill_bars == 1200
    assert base.fallback_fill_bars == 0
    assert len(base.params_hash) == 64 and base.inputs["blocks"]["sha256"] == hashlib.sha256(BLOCKS).hexdigest()
    assert set(base.data) == {"M1", "M15"} and base.data["M1"]["rows"] == 1200


def test_stats_are_consistent(all_results) -> None:
    rows = stats_table(all_results)
    for r in all_results:
        by = {row["strategy"]: row for row in rows if row["variant"] == r.variant}
        assert by["S1"]["trades"] + by["S2"]["trades"] == by["total"]["trades"] == len(r.trades)
        assert by["S1"]["net_pnl_usd"] + by["S2"]["net_pnl_usd"] == pytest.approx(by["total"]["net_pnl_usd"])
        assert by["total"]["net_pnl_usd"] == pytest.approx(math.fsum(t.net_pnl for t in r.trades))
        assert by["total"]["wins"] + by["total"]["losses"] <= by["total"]["trades"]
        assert by["total"]["ambiguous_candles"] == r.ambiguous_count
        assert by["total"]["max_concurrent"] == r.max_concurrent
        for t in r.trades:
            assert t.net_pnl == pytest.approx(t.gross_pnl - t.spread_cost - t.commission)
    csv_rows = trade_rows(all_results)
    for r in all_results:
        csv_sum = sum(float(x["pnl_usd"]) for x in csv_rows if x["variant"] == r.variant)
        assert csv_sum == pytest.approx(sum(t.net_pnl for t in r.trades), abs=0.006 * max(len(r.trades), 1))


def test_trade_stats_worked_example() -> None:
    def rec(seq: int, pnl: float, day: str = DAY):
        from alpha_engine.systems.orders import TradeRecord

        t = pd.Timestamp(f"{day} 10:00", tz="UTC") + pd.Timedelta(minutes=seq)
        return TradeRecord(trade_id=seq, order_id=str(seq), tag="S1", ref="X", side="buy", volume=0.01, placed_at=t,
                           activated_at=t, entry_time=t, entry_price=1.0, sl=None, tp=None, exit_time=t,
                           exit_price=1.0, exit_reason="TP", gross_pnl=pnl + 0.34, spread_cost=0.30, commission=0.04,
                           net_pnl=pnl, ambiguous=False, gap_fill=False, entry_spread_price=0.3,
                           spread_source="fallback", entry_seq=2 * seq, exit_seq=2 * seq + 1)

    s = trade_stats([rec(1, 6.66), rec(2, -7.34), rec(3, -7.34), rec(4, 6.66)])
    assert (s["trades"], s["wins"], s["losses"], s["win_rate_pct"]) == (4, 2, 2, 50.0)
    assert s["net_pnl_usd"] == pytest.approx(-1.36)
    assert s["profit_factor"] == pytest.approx(13.32 / 14.68)
    assert s["expectancy_usd"] == pytest.approx(-0.34)
    assert s["max_consecutive_losses"] == 2 and s["max_drawdown_usd"] == pytest.approx(14.68)
    assert s["max_concurrent"] == 1 and s["gross_pnl_usd"] == pytest.approx(0.0)


def test_no_lookahead_future_bars_do_not_change_past_trades(frames, all_results) -> None:
    cut = pd.Timestamp(f"{DAY} 11:00", tz="UTC")
    m1 = frames[Timeframe.M1].copy()
    future = m1["time"] >= cut
    for col in ("open", "high", "low", "close"):
        m1.loc[future, col] = m1.loc[future, col] * 0.999 + 1.7
    mutated = {Timeframe.M1: m1, Timeframe.M15: aggregate_m15(m1)}
    assert {"U", "U0", "V2-Base", "V2-3R", "V2-S2only", "V2-E", "V2-U"} <= {r.variant for r in all_results}
    for base in all_results:
        changed = run_system_backtest(SYSTEM, "XAUUSD.x", START, END, inputs={"blocks": BLOCKS},
                                      variant=base.variant, frames=mutated)
        before = [t for t in base.trades if t.exit_time < cut]
        before2 = [t for t in changed.trades if t.exit_time < cut]
        resolved = SYSTEM.resolve_params(base.variant)[0]
        # Shahin 0.1: no sweep in this fixture day; Shahin 0.2: every fixture block edge sits on a $10 level
        filtered = resolved.get("sweep_filter") or resolved.get("round_filter")
        assert (before or filtered) and before == before2, base.variant


def test_live_style_stepping_equals_batch(frames, all_results) -> None:
    inputs = load_inputs(SYSTEM, {"blocks": BLOCKS})
    assert any(r.variant.startswith("V2") and r.trades for r in all_results)
    for base in all_results:
        params, _ = SYSTEM.resolve_params(base.variant)
        spec = RunSpec(symbol="XAUUSD.x", start=START, end=END, variant=base.variant,
                       costs=SYSTEM.default_costs(params, None))
        live = SystemSession(SYSTEM, params, inputs, spec)
        m1, m15 = frames[Timeframe.M1], frames[Timeframe.M15]
        for close in m15["time"] + pd.Timedelta(minutes=15):
            known = {Timeframe.M1: m1[m1["time"] < close], Timeframe.M15: m15[m15["time"] < close]}
            live.sync(known, close)
            live.sync(known, close)  # idempotent: nothing new
        live.finish(frames, END)
        assert live.trades == base.trades, base.variant


def test_coverage_check_reports_missing_weekdays(frames) -> None:
    short = {tf: f[f["time"] < pd.Timestamp(f"{DAY} 12:00", tz="UTC")] for tf, f in frames.items()}
    errors = check_coverage(short, START, pd.Timestamp("2026-12-03", tz="UTC"))
    assert errors and "2026-12-02" in errors[0]
    with pytest.raises(SystemRunError, match="2026-12-02"):
        run_system_backtest(SYSTEM, "XAUUSD.x", START, pd.Timestamp("2026-12-03", tz="UTC"),
                            inputs={"blocks": BLOCKS}, frames=short)


def test_write_outputs(tmp_path, all_results) -> None:
    paths = write_outputs(all_results, tmp_path, run_id="test")
    with paths["trades"].open(encoding="utf-8") as fh:
        reader = csv.reader(fh)
        header = next(reader)
        rows = list(reader)
    assert tuple(header[:len(TRADE_COLUMNS)]) == TRADE_COLUMNS
    assert len(rows) == sum(len(r.trades) for r in all_results)
    assert {r[1] for r in rows} == {r.variant for r in all_results if r.trades}
    assert rows[0][13] in ("true", "false")
    html_text = paths["report"].read_text(encoding="utf-8")
    assert 'dir="rtl"' in html_text and "<svg" in html_text and "یک هفته" in html_text
    assert html_text.count("<polyline") == len(all_results)
    assert paths["stats"].read_text(encoding="utf-8").startswith("variant,strategy,trades")
    for by in ("day", "session", "block", "importance"):
        assert paths[f"breakdown_{by}"].is_file()


def _seed_cache(data_dir, frames) -> None:
    cache = OhlcvCache(data_dir)
    for tf, frame in frames.items():
        cache.write("XAUUSD.x", tf, frame, CacheMeta(symbol="XAUUSD.x", timeframe=tf.value, source="seed",
                                                     fetched_at_utc="2026-12-08T00:00:00Z"))


def test_cli_end_to_end(tmp_path, make_settings, frames) -> None:
    data_dir = tmp_path / "data"
    _seed_cache(data_dir, frames)
    blocks = tmp_path / "blocks.csv"
    blocks.write_bytes(BLOCKS)
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    out = io.StringIO()
    code = run_system.run(["--system", "price_blocks", "--symbol", "XAUUSD.x", "--start", f"{DAY} 01:00",
                           "--end", f"{DAY} 21:00", "--input", f"blocks={blocks}", "--variants", "all"],
                          settings=settings, out=out)
    text = out.getvalue()
    assert code == 0, text
    assert "Base" in text and "F" in text and "هشدار" in text
    runs = list((data_dir / "systems" / "price_blocks" / "runs").iterdir())
    assert len(runs) == 1
    run_dir = runs[0]
    for name in ("trades.csv", "stats.csv", "report.html", "run.json", "inputs/blocks.csv", "inputs/inputs.json"):
        assert (run_dir / name).is_file(), name
    assert (run_dir / "inputs" / "blocks.csv").read_bytes() == BLOCKS


def test_cli_errors(tmp_path, make_settings, frames) -> None:
    data_dir = tmp_path / "data"
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    blocks = tmp_path / "blocks.csv"
    blocks.write_bytes(BLOCKS)
    base = ["--symbol", "XAUUSD.x", "--start", f"{DAY} 01:00", "--end", f"{DAY} 21:00", "--input", f"blocks={blocks}"]
    assert run_system.run(["--system", "nope", *base], settings=settings, out=io.StringIO()) == 2
    assert run_system.run(["--system", "stddev_channel", *base], settings=settings, out=io.StringIO()) == 2
    assert run_system.run(["--system", "price_blocks", *base, "--variants", "Q"], settings=settings,
                          out=io.StringIO()) == 2
    out = io.StringIO()
    assert run_system.run(["--system", "price_blocks", *base], settings=settings, out=out) == 1  # empty cache
    assert "در کش نیست" in out.getvalue()
    _seed_cache(data_dir, frames)
    far = tmp_path / "far.csv"
    far.write_bytes(BLOCKS.replace(b",37", b",41").replace(b",38", b",42"))
    args = ["--system", "price_blocks", "--symbol", "XAUUSD.x", "--start", f"{DAY} 01:00", "--end", f"{DAY} 21:00",
            "--input", f"blocks={far}"]
    out = io.StringIO()
    assert run_system.run(args, settings=settings, out=out) == 1
    assert "اجرا متوقف شد" in out.getvalue()
    assert not (data_dir / "systems").exists()


def test_registry_lists_both_systems() -> None:
    names = registry.default_registry.names()
    assert "price_blocks" in names and "stddev_channel" in names
    pb = registry.get("price_blocks")
    assert isinstance(pb, TradingSystem)
    desc = pb.describe()
    assert desc["decision_timeframe"] == "M15" and desc["fill_timeframe"] == "M1"
    assert set(desc["variants"]) == {"Base", "A", "B", "C", "D", "E", "F", "U", "U0", "V2-Base", "V2-3R",
                                     "V2-S2only", "V2-E", "V2-U", "XAU-Blocks-Live1",
                                     "XAU-Blocks-Live2", "Live1-X", "Live2-R2", "Live3-T", "Live3-T-noTP",
                                     "Live3-E2", "Live3-E2-noTP", "Live3-E3", "Live3-P", "XAU-Blocks-Live3-R",
                                     "XAU-Blocks-Live3-E2", "XAU-Blocks-Live3-S2", "Live3-E2-g0.5m", "Live3-E2-g0.5f", "Live3-E2-g1m", "Live3-E2-g1f", "Live3-E2-g1.5m", "Live3-E2-g1.5f", "XAU-Blocks-Live3-NC", "NC-a2", "NC-a4", "NC-a5", "NC-s50", "XAU-Blocks-Shahin", "XAU-Blocks-Mix", "XAU-Blocks-Shahin-0.1", "XAU-Blocks-Mix-1", "XAU-Blocks-Six-E2", "XAU-Blocks-Six"}
    assert desc["live_presets"] == ["XAU-Blocks-Live1", "XAU-Blocks-Live2", "XAU-Blocks-Live3-R", "XAU-Blocks-Live3-E2",
                                                 "XAU-Blocks-Live3-S2", "XAU-Blocks-Live3-NC", "XAU-Blocks-Shahin", "XAU-Blocks-Mix",
                                                 "XAU-Blocks-Six-E2", "XAU-Blocks-Six"]
    legacy = registry.get("stddev_channel")
    assert isinstance(legacy, LegacyStrategySystem) and legacy.kind == "legacy"
    from alpha_engine.backtest.runner import run_backtest

    assert legacy.run_backtest is run_backtest
    with pytest.raises(KeyError):
        registry.get("missing")


def test_dev_mode_logs_decisions_fills_and_exits(make_settings, frames, capsys) -> None:
    from alpha_engine.logging_setup import configure_logging, reset_logging

    stream = io.StringIO()
    configure_logging(make_settings("DEV_MODE=true"), stream=stream, force=True)
    try:
        for variant in SYSTEM.variants:
            run_system_backtest(SYSTEM, "XAUUSD.x", START, END, inputs={"blocks": BLOCKS}, variant=variant,
                                frames=frames)
    finally:
        reset_logging()
    text = stream.getvalue()
    for fragment in ("decision ", "order placed", "filled ", "exit ", "breakout", "system run done", "confirmed on"):
        assert fragment in text, fragment
    assert "--- Logging error ---" not in text
    assert "Logging error" not in capsys.readouterr().err  # a bad %-format would be reported on stderr
