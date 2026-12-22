"""Weekly champion / challenger report (phase S.5): metrics, weeks, block files, candidates, ledger rules, search
and the CLI end to end on fixture bars (no MT5)."""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, field
from typing import Any

import pandas as pd
import pytest

from alpha_engine.data.cache import CacheMeta, OhlcvCache
from alpha_engine.data.schema import Timeframe
from alpha_engine.systems import weekly as W
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.tools import weekly_report
from fixtures.system_bars import grid_blocks, random_walk_frames

MON1, MON2 = "2026-11-30", "2026-12-07"  # Mondays (W49, W50)
NOW = pd.Timestamp("2026-12-12 10:00", tz="UTC")  # Saturday


@dataclass
class T:
    net_pnl: float
    exit_seq: int
    exit_time: pd.Timestamp
    volume: float = 0.1
    meta: dict[str, Any] = field(default_factory=dict)
    ref: str = "b"
    placed_at: str = "t"


def _t(net, seq, day="2026-12-01", **meta):
    return T(net, seq, pd.Timestamp(f"{day} 10:00", tz="UTC"), meta={"signal_id": f"s{seq}", **meta})


# ------------------------------------------------------------------------------------------------ metrics

def test_run_metrics_worked_example() -> None:
    m = W.run_metrics([_t(30, 1), _t(-50, 2), _t(40, 3, day="2026-12-02")])
    assert (m["net"], m["max_dd"], m["score"], m["trades"], m["signals"]) == (20.0, 50.0, 0.4, 3, 3)
    assert m["worst_day"] == -20.0 and m["worst_day_pct"] == -2.0 and m["pf"] == pytest.approx(70 / 50, abs=1e-3)


def test_slip_only_on_market_entries() -> None:
    market = _t(10, 1, entry_mode="confirm", leg=1)
    leg2 = _t(10, 2, entry_mode="confirm", leg=2)
    pending = _t(10, 3, entry_mode="pending", leg=1)
    m = W.run_metrics([market, leg2, pending], slip=0.2, contract=100.0)
    assert m["net"] == pytest.approx(30 - 0.2 * 100 * 0.1)
    assert W.is_market_entry({"entry_mode": "confirm"}) and not W.is_market_entry({"entry_mode": "pending"})


def test_score_floor_and_empty() -> None:
    assert W.run_metrics([_t(5, 1)])["score"] == 0.5  # dd 0 -> floor 10
    empty = W.run_metrics([])
    assert empty["net"] == 0 and empty["worst_day"] == 0.0 and empty["pf"] is None


# -------------------------------------------------------------------------------------------------- weeks

def test_week_of_and_last_finished() -> None:
    w = W.week_of(MON1)
    assert w.label == "W49" and w.end == pd.Timestamp("2026-12-05", tz="UTC")
    with pytest.raises(ValueError):
        W.week_of("2026-12-01")
    assert W.last_finished_week(pd.Timestamp("2026-12-12", tz="UTC")) == pd.Timestamp(MON2, tz="UTC")  # Saturday
    assert W.last_finished_week(pd.Timestamp("2026-12-09", tz="UTC")) == pd.Timestamp(MON1, tz="UTC")  # Wednesday


def test_find_block_files(tmp_path) -> None:
    week = W.week_of(MON1)
    (tmp_path / "blocks_2026-11-30_channel.csv").write_text("x")
    (tmp_path / "blocks_2026-12-02_channel.csv").write_text("x")
    files, missing = W.find_block_files(tmp_path, week)
    assert [f.name for f in files] == ["blocks_2026-11-30_channel.csv", "blocks_2026-12-02_channel.csv"]
    assert missing == ["2026-12-01", "2026-12-03", "2026-12-04"]
    other = tmp_path / "o"
    other.mkdir()
    (other / "blocks_2026-11-30_to_2026-12-04.csv").write_text("x")
    files, missing = W.find_block_files(other, week)
    assert [f.name for f in files] == ["blocks_2026-11-30_to_2026-12-04.csv"] and missing == []


# --------------------------------------------------------------------------------------------- candidates

def test_candidates_resolve_with_the_system() -> None:
    system = PriceBlocksSystem()
    grid = W.grid_candidates()
    assert len(grid) == 288 and len({c.cid for c in grid}) == 288
    for cand in [*W.NAMED.values(), *grid]:
        _, errors = system.resolve_params(cand.variant, cand.params())
        assert not errors, (cand.cid, errors)
    c = W.candidate("grid:step2|trail|sweep|cap0|nostop")
    assert c.variant == "XAU-Blocks-Live3-S2" and c.overrides["sweep_filter"] is True
    assert c.name_fa.startswith("صبور")
    assert c.overrides["round_filter"] is False  # a first-round id without the round axis = noround
    r = W.candidate("grid:market|mix|nosweep|cap0|nostop|round2")
    assert r.overrides["round_filter"] is True and r.overrides["round_min_dist"] == 2.0 and "عدد رند" in r.name_fa
    assert W.is_known("mix") and not W.is_known("grid:x|y") and not W.is_known("nope")


# ------------------------------------------------------------------------------------------------- ledger

def _ledger_with(nets: list[tuple[float, float]]) -> dict:
    ledger = W.empty_ledger("XAUUSD.x")
    champ, chall = ledger["roles"]["champion"], ledger["roles"]["challenger"]
    for k, (a, b) in enumerate(nets):
        start = pd.Timestamp(MON1, tz="UTC") + pd.Timedelta(days=7 * k)
        ledger["weeks"].append({"label": f"W{49 + k}", "start": str(start.date()), "end": "x", "kind": "unseen",
                                "blocks": [], "unseen": {champ: {"net": a}, chall: {"net": b}}})
    return ledger


def test_duel_needs_two_unseen_weeks_in_a_row() -> None:
    assert not W.duel(_ledger_with([(10, 20)]))["recommend_swap"]
    assert not W.duel(_ledger_with([(10, 20), (10, 5)]))["recommend_swap"]
    assert W.duel(_ledger_with([(10, 5), (10, 20), (-5, 1)]))["recommend_swap"]
    seeded = _ledger_with([(10, 20), (10, 20)])
    seeded["weeks"][0]["unseen"] = None  # a seen week does not count
    assert not W.duel(seeded)["recommend_swap"]


def test_change_role_once_per_week() -> None:
    ledger = _ledger_with([(1, 2)])
    W.change_role(ledger, kind="promote", new="", now=NOW)
    assert ledger["roles"] == {"champion": "risky_exit_1.5_3fix", "challenger": "sabur_sweep"}
    with pytest.raises(ValueError, match="حداکثر یک تغییر"):
        W.change_role(ledger, kind="challenger", new="mix", now=NOW)
    ledger["weeks"].append({"label": "W50", "start": MON2, "end": "x", "kind": "seed", "blocks": [], "unseen": None})
    with pytest.raises(ValueError, match="ناشناخته"):
        W.change_role(ledger, kind="challenger", new="nope", now=NOW)
    with pytest.raises(ValueError, match="قهرمان"):
        W.change_role(ledger, kind="challenger", new="risky_exit_1.5_3fix", now=NOW)
    W.change_role(ledger, kind="challenger", new="mix", now=NOW)
    assert ledger["roles"]["challenger"] == "mix" and len(ledger["changes"]) == 2


def test_add_week_refuses_duplicates() -> None:
    ledger = W.empty_ledger("XAUUSD.x")
    W.add_week(ledger, W.week_of(MON1), [], kind="seed", unseen=None, now=NOW)
    with pytest.raises(ValueError):
        W.add_week(ledger, W.week_of(MON1), [], kind="unseen", unseen={}, now=NOW)


# ------------------------------------------------------------------------------------------------- search

def _row(cid, nets, signals=20):
    return {"cid": cid, "weeks": {f"W{k}": {"net": n, "max_dd": max(0.0, -n), "signals": signals,
                                            "worst_day_pct": -1.0} for k, n in enumerate(nets)}}


def test_search_ranks_validates_and_proposes() -> None:
    rows = {"a": _row("a", [50, 40, 30]), "b": _row("b", [200, -150, -100]), "c": _row("c", [10, 5, 8], signals=2)}
    s = W.search(rows, ["W0", "W1", "W2"], W.SearchCriteria(), champion="sabur_sweep")
    assert s["top"][0]["cid"] == "a" and s["top"][0]["eligible"]
    assert not next(r for r in s["top"] if r["cid"] == "b")["eligible"]  # 1 of 3 weeks positive
    assert not next(r for r in s["top"] if r["cid"] == "c")["eligible"]  # too few signals
    assert [x["pick"] for x in s["lowo"]] == ["a", "a", "a"] and s["lowo_total"] == 120
    assert s["proposal"] == "a"
    assert W.search(rows, ["W0", "W1", "W2"], W.SearchCriteria(), champion="a")["proposal"] is None


def test_aggregate_chains_weeks() -> None:
    agg = W.aggregate(_row("a", [30, -50, 40]), ["W0", "W1", "W2"])
    assert agg["net"] == 20 and agg["max_dd"] == 50 and agg["pos_weeks"] == 2
    assert W.aggregate(_row("a", [1]), ["W0", "W9"]) is None


# ---------------------------------------------------------------------------------------------------- CLI

def _seed(tmp_path):
    data_dir = tmp_path / "data"
    blocks = data_dir / "systems" / "price_blocks" / "blocks"
    blocks.mkdir(parents=True)
    frames = []
    for k, day in enumerate((MON1, MON2)):
        frames.append(random_walk_frames(seed=7 + k, start=f"{day} 00:00", minutes=24 * 60))
        (blocks / f"blocks_{day}_channel.csv").write_bytes(grid_blocks(day=day))
    cache = OhlcvCache(data_dir)
    for tf in (Timeframe.M1, Timeframe.M15):
        frame = pd.concat([f[tf] for f in frames], ignore_index=True)
        cache.write("XAUUSD.x", tf, frame, CacheMeta(symbol="XAUUSD.x", timeframe=tf.value, source="seed",
                                                     fetched_at_utc="2026-12-08T00:00:00Z"))
    return data_dir


def _cli(settings, *args, now=NOW):
    out = io.StringIO()
    code = weekly_report.run(list(args), settings=settings, out=out, now=now)
    return code, out.getvalue()


def test_cli_end_to_end(tmp_path, make_settings, monkeypatch) -> None:
    data_dir = _seed(tmp_path)
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    ledger_path = data_dir / "systems" / "price_blocks" / "weekly" / "ledger.json"
    small = [W.grid_candidate("grid:market|trail|nosweep|cap0|nostop"), W.grid_candidate("grid:edge2|mix|nosweep|cap2|nostop")]
    monkeypatch.setattr(W, "grid_candidates", lambda: small)

    code, text = _cli(settings, "--week", MON1, "--days", "1", "--seen")
    assert code == 0, text
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert [w["kind"] for w in ledger["weeks"]] == ["seed"] and ledger["weeks"][0]["unseen"] is None

    code, text = _cli(settings, "--week", MON2, "--days", "1", "--search", "--workers", "1")
    assert code == 0, text
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert [w["kind"] for w in ledger["weeks"]] == ["seed", "unseen"]
    unseen = ledger["weeks"][1]["unseen"]
    assert {"sabur_sweep", "risky_exit_1.5_3fix", "mix", "shahin"} <= set(unseen)
    report = json.loads((data_dir / "systems/price_blocks/weekly/W50_2026-12-07/report.json").read_text(encoding="utf-8"))
    assert report["kind"] == "unseen" and report["search"]["weeks"] == ["W49", "W50"] and report["search"]["size"] == 2
    page = (data_dir / "systems/price_blocks/weekly/W50_2026-12-07/report.html").read_text(encoding="utf-8")
    assert 'dir="rtl"' in page or "dir='rtl'" in page
    assert "آزمون ندیده" in page and "اعتبارسنجی" in page

    code, text = _cli(settings, "--week", MON2, "--days", "1")
    assert code == 3 and "قبلا در دفتر" in text
    code, text = _cli(settings, "--week", MON2, "--days", "1", "--dry-run", "--out", str(tmp_path / "dry"))
    assert code == 0 and (tmp_path / "dry" / "report.html").is_file()
    assert len(json.loads(ledger_path.read_text(encoding="utf-8"))["weeks"]) == 2

    code, text = _cli(settings, "--promote")
    assert code == 0, text
    code, text = _cli(settings, "--challenger", "mix")
    assert code == 2 and "حداکثر یک تغییر" in text


def test_cli_rejects(tmp_path, make_settings) -> None:
    data_dir = _seed(tmp_path)
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    assert _cli(settings, "--week", "2026-12-01")[0] == 2  # not a Monday
    assert _cli(settings, "--workers", "0")[0] == 2
    assert _cli(settings, "--promote", "--challenger", "mix")[0] == 2
    code, text = _cli(settings, "--week", "2026-12-14", now=pd.Timestamp("2026-12-16", tz="UTC"))
    assert code == 2 and "تمام نشده" in text
    code, text = _cli(settings, "--week", "2026-11-23", "--days", "1")
    assert code == 1  # no block files that week
    code, text = _cli(settings, "--promote")
    assert code == 2 and "خالی" in text
