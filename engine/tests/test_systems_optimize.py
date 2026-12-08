"""Session filter of the price-blocks system (v3) and the grid optimiser: grid, selection rule, stability,
cross-validation, evaluation == run_system_backtest, outputs and the CLI (in-process and with a process pool)."""

from __future__ import annotations

import csv
import io
import json

import pandas as pd
import pytest

from alpha_engine.data.cache import CacheMeta, OhlcvCache
from alpha_engine.data.schema import Timeframe
from alpha_engine.systems.optimize import (
    GRID_V2,
    Combo,
    Criteria,
    Grid,
    GridAxis,
    Prepared,
    evaluate,
    is_eligible,
    live_preset_params,
    parse_week,
    run_grid,
    select,
    unique_week_labels,
    week_metrics,
)
from alpha_engine.systems.price_blocks import PriceBlocksSystem, session_allows
from alpha_engine.systems.runner import load_inputs, run_system_backtest
from alpha_engine.tools import optimize_system
from fixtures.system_bars import DAY, grid_blocks, random_walk_frames

SYSTEM = PriceBlocksSystem()
DAY2 = "2026-12-02"


def full_day(day: str = DAY, seed: int = 7, vol: float = 0.9):
    return random_walk_frames(seed=seed, start=f"{day} 00:00", minutes=24 * 60, vol=vol)


def run_day(variant: str, params=None, frames=None):
    frames = frames or full_day()
    return run_system_backtest(SYSTEM, "XAUUSD.x", f"{DAY} 00:00", DAY2, inputs={"blocks": grid_blocks()},
                               variant=variant, params=params, frames=frames)


def minute_of_day(ts: pd.Timestamp) -> int:
    return ts.hour * 60 + ts.minute


# ------------------------------------------------------------------------------------- session filter

def test_session_allows_worked_examples() -> None:
    t = lambda hm: pd.Timestamp(f"{DAY} {hm}", tz="UTC")  # noqa: E731
    assert session_allows("all", t("13:00"))
    assert session_allows("asia", t("00:00")) and session_allows("asia", t("06:45"))
    assert not session_allows("asia", t("07:00")) and not session_allows("asia", t("23:45"))
    assert session_allows("no_ny", t("11:45")) and session_allows("no_ny", t("21:00"))
    assert not session_allows("no_ny", t("12:00")) and not session_allows("no_ny", t("20:45"))
    with pytest.raises(ValueError):
        session_allows("london", t("09:00"))


def test_session_filter_default_is_all_and_version_3() -> None:
    assert SYSTEM.version == 3
    for name in SYSTEM.variants:
        params, errors = SYSTEM.resolve_params(name)
        expected = "asia" if name == "XAU-Blocks-Live1" else "all"  # the live preset is the Asian-session pick
        assert not errors and params["session_filter"] == expected, name
    _, errors = SYSTEM.resolve_params("Base", {"session_filter": "tokyo"})
    assert errors


@pytest.mark.parametrize("variant", ["Base", "V2-Base"])
def test_session_filter_all_is_identical_to_default(variant: str) -> None:
    assert run_day(variant, {"session_filter": "all"}).trades == run_day(variant).trades


@pytest.mark.parametrize("variant", ["Base", "V2-Base"])
def test_asia_issues_new_orders_only_from_00_to_07(variant: str) -> None:
    base = run_day(variant)
    asia = run_day(variant, {"session_filter": "asia"})
    assert asia.trades and len(asia.trades) < len(base.trades)
    assert all(minute_of_day(t.placed_at) < 7 * 60 for t in asia.trades)
    assert asia.notes["skipped_orders"].get("session_filter", 0) > 0
    # before 07:00 the filter changes nothing: those orders (and their trades) are the same as without it
    # (trade_id / event sequence numbers are global counters, so compare what the trade IS)
    early = lambda r: [(t.order_id, t.placed_at, t.entry_time, t.entry_price, t.exit_time, t.exit_price,  # noqa: E731
                        t.exit_reason, t.net_pnl) for t in r.trades if minute_of_day(t.placed_at) < 7 * 60]
    assert early(asia) == early(base)


def test_asia_keeps_working_orders_after_07() -> None:
    """A limit placed before 07:00 keeps working (and may fill) after 07:00: pending handling is unchanged."""
    frames = random_walk_frames(seed=3, start=f"{DAY} 00:00", minutes=24 * 60, vol=0.5)
    asia = run_day("Base", {"session_filter": "asia"}, frames=frames)
    assert any(t.entry_time.hour >= 7 for t in asia.trades)
    assert all(minute_of_day(t.placed_at) < 7 * 60 for t in asia.trades)


@pytest.mark.parametrize("variant", ["Base", "V2-Base"])
def test_no_ny_issues_no_orders_from_12_to_21(variant: str) -> None:
    no_ny = run_day(variant, {"session_filter": "no_ny"})
    assert no_ny.trades
    assert not [t for t in no_ny.trades if 12 * 60 <= minute_of_day(t.placed_at) < 21 * 60]
    assert any(minute_of_day(t.placed_at) >= 21 * 60 for t in no_ny.trades) or \
        any(minute_of_day(t.placed_at) < 12 * 60 for t in no_ny.trades)


def test_session_filter_assumption_text() -> None:
    params, _ = SYSTEM.resolve_params("V2-Base", {"session_filter": "asia"})
    assert any("فیلتر سشن asia" in a for a in SYSTEM.assumptions_fa(params))
    params, _ = SYSTEM.resolve_params("V2-Base")
    assert not any("فیلتر سشن" in a for a in SYSTEM.assumptions_fa(params))


# ------------------------------------------------------------------------------------------------ grid

def test_grid_v2_shape_and_reference_equivalence() -> None:
    combos = GRID_V2.combos()
    grid = [c for c in combos if c.kind == "grid"]
    assert GRID_V2.size == len(grid) == 3 * 3 * 3 * 4 * 2 * 3 == 648
    assert [c.combo_id for c in combos if c.kind == "reference"] == ["ref:E", "ref:V2-E"]
    assert len({c.combo_id for c in combos}) == len(combos)
    for c in combos:
        _, errors = SYSTEM.resolve_params(c.variant, dict(c.overrides))
        assert not errors, c.combo_id
    # the grid point that equals V2-E (confirm 1, buffer 1.5, 2R, guard 2/3, S1+S2, all sessions)
    same = next(c for c in grid if c.labels == {"confirm_distance": "1", "sl_buffer": "1.5", "rr": "2", "guard": "2-3",
                                                "strategies": "S1+S2", "session": "all"})
    assert SYSTEM.resolve_params(same.variant, dict(same.overrides))[0] == SYSTEM.resolve_params("V2-E")[0]
    off = next(c for c in grid if c.labels["guard"] == "off" and c.labels["strategies"] == "S1")
    resolved = SYSTEM.resolve_params(off.variant, dict(off.overrides))[0]
    assert resolved["daily_loss_limit"] is False and resolved["s2_enabled"] is False
    assert live_preset_params(SYSTEM, same) == {"entry_mode": "confirm", "daily_loss_limit": True}


def test_one_step_neighbours() -> None:
    combos = [c for c in GRID_V2.combos() if c.kind == "grid"]
    by_coords = {c.coords: c.combo_id for c in combos}
    middle = next(c for c in combos if c.coords == (1, 1, 1, 1, 0, 1))
    # 2 + 2 + 2 + 2 (ordered axes) + 1 (strategies) + 2 (session, categorical)
    assert len(GRID_V2.neighbour_ids(middle, by_coords)) == 11
    corner = next(c for c in combos if c.coords == (0, 0, 0, 3, 0, 0))
    ids = GRID_V2.neighbour_ids(corner, by_coords)
    assert len(ids) == 1 + 1 + 1 + 1 + 1 + 2
    assert all(sum(a != b for a, b in zip(corner.coords, next(c for c in combos if c.combo_id == i).coords,
                                          strict=True)) == 1 for i in ids)


def test_parse_week() -> None:
    w = parse_week("2026-11-23:2026-11-28")
    assert (w.label, w.start, w.end) == ("W48", pd.Timestamp("2026-11-23", tz="UTC"), pd.Timestamp("2026-11-28", tz="UTC"))
    assert parse_week("2026-11-30:2026-12-05").label == "W49"
    for bad in ("2026-11-23", "2026-11-28:2026-11-23", "x:y", "2026-11-23T00:00:2026-11-28"):
        with pytest.raises(ValueError):
            parse_week(bad)
    labels = [w.label for w in unique_week_labels([parse_week(f"{DAY}:{DAY2}"), parse_week(f"{DAY2}:2026-12-03")])]
    assert labels == ["W49", "W49.2"]


# ------------------------------------------------------------------------------------------- selection

TINY = Grid(name="tiny", title_fa="آزمایشی", variant="Base", fixed={"entry_mode": "confirm"},
            axes=(GridAxis("a", tuple((f"{v:g}", {"rr": v}) for v in (1.5, 2.0, 3.0))),
                  GridAxis("b", (("x", {"s2_enabled": True}), ("y", {"s2_enabled": False})), ordered=False)),
            references=(("ref:V2-E", "V2-E", {}),))


def fake_row(combo: Combo, nets: tuple[float, float], trades: tuple[int, int] = (12, 12),
             dds: tuple[float, float] = (2.0, 2.0)) -> dict:
    row = {"combo_id": combo.combo_id, "kind": combo.kind, "variant": combo.variant}
    for w, n, t, d in zip(("W48", "W49"), nets, trades, dds, strict=True):
        row.update({f"{w}_net": n, f"{w}_trades": t, f"{w}_max_dd_pct": d, f"{w}_win_pct": 50.0})
    row.update(total_trades=sum(trades), total_net=sum(nets), min_week_net=min(nets), max_week_dd_pct=max(dds))
    return row


def test_selection_rule_stability_and_cross_validation() -> None:
    combos = TINY.combos()
    c = {x.combo_id: x for x in combos}
    a15x, a2x, a3x = c["a=1.5_b=x"], c["a=2_b=x"], c["a=3_b=x"]
    a15y, a2y, a3y = c["a=1.5_b=y"], c["a=2_b=y"], c["a=3_b=y"]
    rows = [
        fake_row(a15x, (10.0, 9.0)),                       # eligible, min 9, neighbours a2x (min 1), a15y (-5) -> median -2 -> sharp
        fake_row(a2x, (1.0, 30.0)),                        # eligible, min 1 -> neighbours a15x 9, a3x 5, a2y 4 -> stable
        fake_row(a3x, (5.0, 6.0)),                         # eligible, min 5 -> neighbours a2x 1, a3y 2 -> stable -> PICK
        fake_row(a15y, (40.0, -5.0)),                      # week 2 negative -> not eligible; best by W48
        fake_row(a2y, (4.0, 8.0), trades=(5, 4)),          # only 9 trades -> not eligible
        fake_row(a3y, (2.0, 50.0), dds=(3.0, 9.5)),        # drawdown 9.5 % >= 8 -> not eligible
        fake_row(c["ref:V2-E"], (13.9, 19.8)),             # reference: never eligible / picked
    ]
    sel = select(rows, TINY, ["W48", "W49"], combos=combos)
    by = {r["combo_id"]: r for r in rows}
    assert [r["combo_id"] for r in sel["top"]] == ["a=1.5_b=x", "a=3_b=x", "a=2_b=x"]
    assert by["a=1.5_b=x"]["sharp"] is True and by["a=1.5_b=x"]["neighbour_median_min_net"] == pytest.approx(-2.0)
    assert by["a=3_b=x"]["sharp"] is False and by["a=3_b=x"]["neighbour_median_min_net"] == pytest.approx(1.5)
    assert sel["pick"]["combo_id"] == "a=3_b=x" and sel["pick"]["overrides"]["rr"] == 3.0
    assert not by["a=1.5_b=y"]["eligible"] and not by["a=2_b=y"]["eligible"] and not by["a=3_b=y"]["eligible"]
    assert not by["ref:V2-E"]["eligible"] and [r["combo_id"] for r in sel["references"]] == ["ref:V2-E"]
    assert sel["counts"] == {"rows": 7, "grid": 6, "eligible": 3, "eligible_sharp": 1, "errors": 0}
    cv = {x["selected_on"]: x for x in sel["cross_validation"]}
    assert cv["W48"]["combo_id"] == "a=1.5_b=y" and cv["W48"]["out_of_sample"]["W49"]["net"] == -5.0
    # W49: a=3_b=y has the best W49 net but 9.5 % drawdown there -> excluded; a=2_b=x (30.0) is best
    assert cv["W49"]["combo_id"] == "a=2_b=x" and cv["W49"]["out_of_sample"]["W48"]["net"] == 1.0


def test_no_pick_when_everything_is_sharp_or_ineligible() -> None:
    combos = TINY.combos()
    rows = [fake_row(x, (3.0, 2.0) if x.combo_id == "a=2_b=x" else (-1.0, 4.0)) for x in combos]
    sel = select(rows, TINY, ["W48", "W49"], combos=combos)
    assert [r["combo_id"] for r in sel["top"]] == ["a=2_b=x"] and sel["top"][0]["sharp"] is True
    assert sel["pick"] is None and "تیز" in sel["pick_reason_fa"]
    sel2 = select([fake_row(x, (-1.0, -1.0)) for x in combos], TINY, ["W48", "W49"], combos=combos)
    assert sel2["pick"] is None and sel2["top"] == [] and "هیچ ترکیبی" in sel2["pick_reason_fa"]


def test_eligibility_edges() -> None:
    combo = TINY.combos()[0]
    crit = Criteria()
    assert is_eligible(fake_row(combo, (0.01, 0.01), trades=(10, 10), dds=(7.99, 1.0)), ["W48", "W49"], crit)
    assert not is_eligible(fake_row(combo, (0.0, 5.0)), ["W48", "W49"], crit)  # zero is not > 0
    assert not is_eligible(fake_row(combo, (1.0, 1.0), dds=(8.0, 1.0)), ["W48", "W49"], crit)  # strict < 8
    assert not is_eligible(fake_row(combo, (1.0, 1.0), trades=(10, 9)), ["W48", "W49"], crit)
    assert not is_eligible({**fake_row(combo, (1.0, 1.0)), "error": "x"}, ["W48", "W49"], crit)


# ------------------------------------------------------------------------------------- evaluation

def two_day_frames():
    a, b = full_day(DAY, seed=7), full_day(DAY2, seed=10, vol=0.6)
    return {tf: pd.concat([a[tf], b[tf]], ignore_index=True) for tf in (Timeframe.M1, Timeframe.M15)}


def two_day_blocks() -> bytes:
    first = grid_blocks(day=DAY).decode().splitlines()
    second = grid_blocks(day=DAY2).decode().splitlines()[1:]
    return ("\n".join(first + [f"B{line}" for line in second]) + "\n").encode()


WEEKS = unique_week_labels([parse_week(f"{DAY}:{DAY2}"), parse_week(f"{DAY2}:2026-12-03")])


def prepared() -> Prepared:
    frames = two_day_frames()
    inputs = load_inputs(SYSTEM, {"blocks": two_day_blocks()})
    per_week = {w.label: {tf: f.loc[(f["time"] >= w.start) & (f["time"] < w.end)].reset_index(drop=True)
                          for tf, f in frames.items()} for w in WEEKS}
    return Prepared(system=SYSTEM, symbol="XAUUSD.x", inputs=inputs, weeks=list(WEEKS), frames=per_week)


def test_evaluate_matches_run_system_backtest_per_week() -> None:
    prep = prepared()
    combos = TINY.combos()
    rows = run_grid(combos, prepared=prep, workers=1)
    assert [r["combo_id"] for r in rows] == [c.combo_id for c in combos]
    ref = next(r for r in rows if r["combo_id"] == "ref:V2-E")
    for w in WEEKS:
        result = run_system_backtest(SYSTEM, "XAUUSD.x", w.start, w.end, inputs={"blocks": two_day_blocks()},
                                     variant="V2-E", frames=two_day_frames())
        m = week_metrics(result.trades, 1000.0)
        assert m["trades"] > 0
        for key, value in m.items():
            assert ref[f"{w.label}_{key}"] == (pytest.approx(value) if isinstance(value, float) else value), key
    assert ref["total_trades"] == sum(ref[f"{w.label}_trades"] for w in WEEKS)
    assert ref["min_week_net"] == pytest.approx(min(ref[f"{w.label}_net"] for w in WEEKS))
    # rr=2 with S1+S2 and no guard is V2-Base
    v2b = next(r for r in rows if r["combo_id"] == "a=2_b=x")
    base = evaluate(prep, Combo("v2b", "reference", "V2-Base", {}))
    assert all(v2b[f"{w.label}_net"] == pytest.approx(base[f"{w.label}_net"]) for w in WEEKS)


def test_evaluate_reports_errors_instead_of_crashing() -> None:
    prep = prepared()
    prep.frames[WEEKS[1].label] = {tf: f.iloc[0:0] for tf, f in prep.frames[WEEKS[1].label].items()}
    row = evaluate(prep, TINY.combos()[0])
    assert row["error"] and row["min_week_net"] is None and row[f"{WEEKS[1].label}_trades"] is None
    assert not is_eligible(row, [w.label for w in WEEKS], Criteria())


# ------------------------------------------------------------------------------------------------- CLI

def _seed(tmp_path):
    data_dir = tmp_path / "data"
    cache = OhlcvCache(data_dir)
    for tf, frame in two_day_frames().items():
        cache.write("XAUUSD.x", tf, frame, CacheMeta(symbol="XAUUSD.x", timeframe=tf.value, source="seed",
                                                     fetched_at_utc="2026-12-08T00:00:00Z"))
    blocks = tmp_path / "blocks.csv"
    blocks.write_bytes(two_day_blocks())
    return data_dir, blocks


@pytest.mark.parametrize("workers", ["1", "2"])
def test_cli_end_to_end(tmp_path, make_settings, monkeypatch, workers: str) -> None:
    monkeypatch.setitem(optimize_system.GRIDS, "tiny", TINY)
    data_dir, blocks = _seed(tmp_path)
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    out_dir = tmp_path / "opt"
    out = io.StringIO()
    code = optimize_system.run(["--system", "price_blocks", "--symbol", "XAUUSD.x", "--input", f"blocks={blocks}",
                                "--week", f"{DAY}:{DAY2}", "--week", f"{DAY2}:2026-12-03", "--grid", "tiny",
                                "--workers", workers, "--min-trades", "2", "--out", str(out_dir)],
                               settings=settings, out=out)
    assert code == 0, out.getvalue()
    with (out_dir / "grid.csv").open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert [r["combo_id"] for r in rows] == [c.combo_id for c in TINY.combos()]
    assert {"W49_net", "W49.2_net", "min_week_net", "sharp", "eligible"} <= set(rows[0])
    sel = json.loads((out_dir / "selection.json").read_text(encoding="utf-8"))
    assert sel["system"] == "price_blocks" and sel["system_version"] == 3 and sel["grid"] == "tiny"
    assert sel["criteria"]["min_total_trades"] == 2 and sel["criteria"]["max_dd_pct_lt"] == 8.0
    assert len(sel["inputs"]["blocks"]["sha256"]) == 64
    assert set(sel["data_fingerprints"]) == {"W49", "W49.2"}
    assert set(sel["data_fingerprints"]["W49"]["data"]) == {"M1", "M15"}
    assert len(sel["cross_validation"]) == 2 and sel["grid_definition"]["size"] == 6
    if sel["pick"]:
        assert sel["pick_live_preset_params"]["entry_mode"] == "confirm"
    html = (out_dir / "summary.html").read_text(encoding="utf-8")
    assert 'dir="rtl"' in html and "اعتبارسنجی متقابل" in html and "ref:V2-E" in html


def test_cli_rejects_bad_arguments(tmp_path, make_settings) -> None:
    data_dir, blocks = _seed(tmp_path)
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    base = ["--system", "price_blocks", "--symbol", "XAUUSD.x", "--input", f"blocks={blocks}"]
    for extra, code, fragment in (
        ([], 2, "--week"),
        (["--week", "2026-12-01"], 2, "START:END"),
        (["--week", f"{DAY}:{DAY2}", "--grid", "nope"], 2, "شبکه ناشناخته"),
        (["--week", f"{DAY}:{DAY2}", "--workers", "0"], 2, "--workers"),
        (["--week", "2026-11-23:2026-11-28", "--workers", "1"], 1, "اجرا انجام نشد"),  # no data that week
    ):
        out = io.StringIO()
        assert optimize_system.run([*base, *extra], settings=settings, out=out) == code, out.getvalue()
        assert fragment in out.getvalue()
