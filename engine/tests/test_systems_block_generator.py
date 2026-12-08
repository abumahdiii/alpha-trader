"""PROVISIONAL price-blocks generator (CME gold options OI -> daily blocks CSV) and its CLI.

Fixture ``fixtures/price_blocks_oi_sample.csv`` (trade date 2026-12-08, GCG7 @3804, GCJ7 @3835, GCM7 @3866):
with spot_close 3778 and basis 26 the shifts are GCG7 26, GCJ7 26 + (3835 - 3804) = 57.

    GCG7 3700  350 -> 3674       GCG7 3750 1300 -> 3724     GCG7 3800 2000+500=2500 -> 3774
    GCG7 3825  250 (dropped)     GCG7 3850  700 -> 3824     GCG7 3900  350 -> 3874
    GCG7 4000  500 -> 3974 (> 3928, outside)                GCG7 3500 1600 -> 3474 (< 3628, outside)
    GCJ7 3831  400 -> 3774 (same floor as GCG7 3800: one block, OI 2900, blue)
    GCJ7 3900  700 -> 3843       GCJ7 3950  200 (dropped)   GCJ7 3700  400 -> 3643
    GCM7 3900 4000 -> excluded by default (third underlying); the 2026-12-05 row is older -> ignored
"""

from __future__ import annotations

import io
from pathlib import Path

import pandas as pd
import pytest

from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.price_blocks.generator import (
    GeneratorParams,
    compare_blocks,
    contract_sort_key,
    generate_blocks,
    parse_oi_csv,
)
from alpha_engine.systems.price_blocks.inputs import BlockSet, parse_blocks_csv
from alpha_engine.systems.runner import load_inputs
from alpha_engine.tools import generate_blocks as cli

FIXTURE = Path(__file__).parent / "fixtures" / "price_blocks_oi_sample.csv"
DAY = "2026-12-09"
EXPECTED_LOWERS = [3643.0, 3674.0, 3724.0, 3774.0, 3824.0, 3843.0, 3874.0]

REFERENCE_CSV = """block_id,valid_from,valid_to,upper,lower,importance
R1,2026-12-09 00:00,2026-12-09 23:59,3775,3774,blue
R2,2026-12-09 00:00,2026-12-09 23:59,3776,3775,none
R3,2026-12-09 00:00,2026-12-09 23:59,3725.5,3724.5,none
R4,2026-12-09 00:00,2026-12-09 23:59,3701,3700,none
R5,2026-12-09 00:00,2026-12-09 23:59,3844,3843,red
R6,2026-12-09 00:00,2026-12-09 23:59,3827,3826,none
R7,2026-12-10 00:00,2026-12-10 23:59,3901,3900,none
"""


def rows():
    return parse_oi_csv(FIXTURE.read_bytes())


def gen(**kw):
    kw.setdefault("spot_close", 3778.0)
    return generate_blocks(rows(), DAY, GeneratorParams(**kw))


# --------------------------------------------------------------------------------------------- parsing

def test_parse_fixture_rows_and_blank_oi_is_zero() -> None:
    parsed = rows()
    assert len(parsed) == 15
    r4000 = next(r for r in parsed if r.strike == 4000)
    assert (r4000.call_oi, r4000.put_oi, r4000.oi) == (500.0, 0.0, 500.0)


@pytest.mark.parametrize(("text", "fragment"), [
    ("trade_date,expiry,underlying,strike,call_oi,put_oi\n2026-12-08,OGF7,GCG7,3800,1,1\n", "underlying_price"),
    ("trade_date,expiry,underlying,underlying_price,strike,call_oi,put_oi,foo\n", "ناشناخته"),
    ("trade_date,expiry,underlying,underlying_price,strike,call_oi,put_oi\n2026-12-08,OGF7,GCG7,3804,3800,x,1\n", "عدد نیست"),
    ("trade_date,expiry,underlying,underlying_price,strike,call_oi,put_oi\n2026-12-08,OGF7,GCG7,3804,3800,-5,1\n", "نامنفی"),
    ("trade_date,expiry,underlying,underlying_price,strike,call_oi,put_oi\n"
     "2026-12-08,OGF7,GCG7,3804,3800,1,1\n2026-12-08,OGF7,GCG7,3804,3800,2,2\n", "تکراری"),
    ("trade_date,expiry,underlying,underlying_price,strike,call_oi,put_oi\n", "هیچ ردیفی"),
])
def test_parse_rejects_bad_files(text: str, fragment: str) -> None:
    with pytest.raises(ValueError, match=fragment):
        parse_oi_csv(text.encode("utf-8"))


def test_contract_sort_key() -> None:
    assert contract_sort_key("GCG7", 2026) == (2027, 2)
    assert contract_sort_key("GCZ6", 2026) == (2026, 12)
    assert contract_sort_key("GCJ27", 2026) == (2027, 4)
    assert contract_sort_key("weird", 2026) is None


# --------------------------------------------------------------------------------------------- generation

def test_default_generation_levels_ids_importance() -> None:
    result = gen(basis=26.0)
    assert result.trade_date == pd.Timestamp("2026-12-08")  # the older 2026-12-05 row is ignored
    assert result.underlyings == ("GCG7", "GCJ7")            # GCM7 excluded: only the two nearest
    assert result.shifts == {"GCG7": 26.0, "GCJ7": 57.0}
    assert [b.lower for b in result.blocks] == EXPECTED_LOWERS
    assert all(b.upper - b.lower == 1.0 for b in result.blocks)
    assert [b.block_id for b in result.blocks] == [f"GEN-20261209-{i:02d}" for i in range(1, 8)]
    by_lower = {b.lower: b for b in result.blocks}
    assert by_lower[3774.0].oi == 2900.0 and by_lower[3774.0].importance == "blue"
    assert by_lower[3724.0].oi == 1300.0 and by_lower[3724.0].importance == "none"
    assert all(b.valid_from == pd.Timestamp("2026-12-09 00:00") for b in result.blocks)
    assert all(b.valid_to == pd.Timestamp("2026-12-09 23:59") for b in result.blocks)


def test_basis_computed_from_front_underlying_when_absent() -> None:
    assert gen().basis == 26.0                                # 3804 - spot_close 3778
    shifted = gen(spot_ref=3780.0)                            # basis 24 -> every level +2
    assert shifted.basis == 24.0 and shifted.shifts["GCJ7"] == 55.0
    assert [b.lower for b in shifted.blocks] == [x + 2 for x in EXPECTED_LOWERS]


def test_fractional_level_floors_into_block() -> None:
    result = gen(basis=26.4)                                  # GCG7 3800 -> 3773.6 -> block 3773/3774
    assert 3773.0 in [b.lower for b in result.blocks]


def test_threshold_filters_per_strike_sum() -> None:
    # >= 500: GCG7 3750 (1300), 3800 (2500), 3850 (700) and GCJ7 3900 (700); GCJ7 3831 (400) drops but 3774 stays
    result = gen(basis=26.0, oi_threshold=500)
    assert [b.lower for b in result.blocks] == [3724.0, 3774.0, 3824.0, 3843.0]
    assert next(b for b in result.blocks if b.lower == 3774.0).oi == 2500.0
    # exactly at the threshold is kept (GCG7 3700 = 350, GCG7 3900 = 350)
    assert {3674.0, 3874.0} <= {b.lower for b in gen(basis=26.0, oi_threshold=350).blocks}
    assert not {3674.0, 3874.0} & {b.lower for b in gen(basis=26.0, oi_threshold=351).blocks}


def test_window_limits_levels_around_spot_close() -> None:
    result = gen(basis=26.0, window=50)                       # 3728 .. 3828
    assert [b.lower for b in result.blocks] == [3774.0, 3824.0]
    outside = {e.level for e in result.explain if e.status == "outside_window"}
    assert {3724.0, 3974.0, 3474.0, 3643.0} <= outside


def test_dedup_same_floor_and_explain_rows() -> None:
    result = gen(basis=26.0)
    members = [e for e in result.explain if e.block_id == "GEN-20261209-04"]
    assert [(e.status, e.underlying, e.strike, e.oi) for e in members] == [
        ("kept", "GCG7", 3800.0, 2500.0), ("merged", "GCJ7", 3831.0, 400.0)]
    assert {e.status for e in result.explain} == {"kept", "merged", "outside_window"}
    assert sum(1 for e in result.explain if e.status == "kept") == len(result.blocks)


def test_explicit_underlyings_include_third_series() -> None:
    result = gen(basis=26.0, underlyings=("GCM7", "GCG7", "GCJ7"))
    assert result.underlyings == ("GCG7", "GCJ7", "GCM7") and result.shifts["GCM7"] == 88.0
    by_lower = {b.lower: b for b in result.blocks}
    assert by_lower[3812.0].oi == 4000.0 and by_lower[3812.0].importance == "blue"   # 3900 - 88
    with pytest.raises(ValueError, match="GCZ9"):
        gen(basis=26.0, underlyings=("GCZ9",))


def test_no_look_ahead_on_oi_trade_date() -> None:
    with pytest.raises(ValueError, match="قبل از روز هدف"):
        generate_blocks(rows(), "2026-12-05", GeneratorParams(spot_close=3778))
    same_day = generate_blocks(rows(), "2026-12-08", GeneratorParams(spot_close=3778, allow_same_day=True))
    assert same_day.trade_date == pd.Timestamp("2026-12-08")
    assert any("look-ahead" in n for n in same_day.notes_fa)
    older = generate_blocks(rows(), "2026-12-08", GeneratorParams(spot_close=3778, basis=12))
    assert older.trade_date == pd.Timestamp("2026-12-05")   # strictly-before rule picks the older table
    assert [b.lower for b in older.blocks] == [3768.0]       # 3780 - 12


def test_invalid_params() -> None:
    with pytest.raises(ValueError, match="spot_close"):
        gen(spot_close=0)
    with pytest.raises(ValueError, match="window"):
        gen(window=-1)


def test_output_csv_loads_through_price_blocks_input_loader(tmp_path: Path) -> None:
    result = gen(basis=26.0)
    data = result.blocks_csv().encode("utf-8")
    assert data.decode().splitlines()[0] == "block_id,valid_from,valid_to,upper,lower,importance"
    assert data.decode().splitlines()[4] == "GEN-20261209-04,2026-12-09 00:00,2026-12-09 23:59,3775.00,3774.00,blue"
    block_set = PriceBlocksSystem().load_input("blocks", data, "gen.csv")
    assert isinstance(block_set, BlockSet) and len(block_set.blocks) == 7
    path = tmp_path / "gen.csv"
    path.write_bytes(data)
    loaded = load_inputs(PriceBlocksSystem(), {"blocks": path})
    assert len(loaded["blocks"].value.raw) == 7


# --------------------------------------------------------------------------------------------- compare

def test_compare_blocks_metrics() -> None:
    generated = gen(basis=26.0).blocks
    reference = [b for b in parse_blocks_csv(REFERENCE_CSV.encode()) if b.day == DAY]
    cmp = compare_blocks(generated, reference, tolerance=1.0)
    # reference zones: 3700-3701, 3724.5-3725.5, 3774-3776 (R1+R2 touching), 3826-3827, 3843-3844
    assert [(z.lower, z.upper) for z in cmp.reference_zones] == [
        (3700, 3701), (3724.5, 3725.5), (3774, 3776), (3826, 3827), (3843, 3844)]
    assert cmp.reference_zones[2].block_ids == ("R1", "R2")
    assert [(z.lower, z.upper) for z in cmp.missed] == [(3700, 3701)]
    assert cmp.zones_covered_pct == pytest.approx(80.0)                 # 4 / 5 (3826 matched at gap 1.0)
    assert [z.lower for z in cmp.extra] == [3643.0, 3674.0, 3874.0]
    assert cmp.generated_on_zone_pct == pytest.approx(400 / 7)          # 4 / 7 = 57.14 %
    strict = compare_blocks(generated, reference, tolerance=0.5)        # 3824-3825 vs 3826 gap 1.0 > 0.5
    assert strict.zones_covered_pct == pytest.approx(60.0)


def test_compare_is_per_day() -> None:
    generated = gen(basis=26.0).blocks
    cmp = compare_blocks(generated, parse_blocks_csv(REFERENCE_CSV.encode()))
    assert any(z.day == "2026-12-10" for z in cmp.missed)               # other day never matches 2026-12-09


# --------------------------------------------------------------------------------------------- CLI

def test_cli_end_to_end(tmp_path: Path, make_settings) -> None:
    data_dir = tmp_path / "data"
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    ref = tmp_path / "channel.csv"
    ref.write_text(REFERENCE_CSV, encoding="utf-8")
    buf = io.StringIO()
    code = cli.run(["--oi", str(FIXTURE), "--date", DAY, "--spot-close", "3778", "--basis", "26",
                    "--compare", str(ref)], settings=settings, out=buf)
    text = buf.getvalue()
    assert code == 0, text
    out_csv = data_dir / "systems" / "price_blocks" / "blocks" / f"blocks_gen_{DAY}.csv"
    explain = out_csv.with_name(f"blocks_gen_{DAY}_explain.csv")
    assert out_csv.is_file() and explain.is_file()
    assert len(parse_blocks_csv(out_csv.read_bytes())) == 7
    assert explain.read_text(encoding="utf-8").splitlines()[0].startswith("block_id,status,level")
    assert "موقت" in text and "provisional" in text
    assert "تعداد بلوک: 7 (آبی: 1)" in text
    assert "4/5 (80.0%)" in text and "4/7 (57.1%)" in text
    assert "3700.00-3701.00" in text

    # refuses to overwrite without --force, then overwrites with it
    assert cli.run(["--oi", str(FIXTURE), "--date", DAY, "--spot-close", "3778"], settings=settings,
                   out=io.StringIO()) == 2
    assert cli.run(["--oi", str(FIXTURE), "--date", DAY, "--spot-close", "3778", "--window", "50", "--force"],
                   settings=settings, out=io.StringIO()) == 0
    assert len(parse_blocks_csv(out_csv.read_bytes())) == 2


@pytest.mark.parametrize(("extra", "code", "fragment"), [
    (["--date", "not-a-date"], 2, "تاریخ نامعتبر"),
    (["--window", "-3"], 2, "آرگومان نامعتبر"),
    (["--threshold", "999999"], 1, "هیچ سطحی"),
    (["--date", "2026-12-01"], 1, "قبل از روز هدف"),
    (["--underlyings", "GCZ9"], 1, "GCZ9"),
])
def test_cli_refusals(tmp_path: Path, make_settings, extra: list[str], code: int, fragment: str) -> None:
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(tmp_path / "data")})
    argv = ["--oi", str(FIXTURE), "--date", DAY, "--spot-close", "3778", "--out", str(tmp_path / "o.csv")]
    buf = io.StringIO()
    assert cli.run(argv + extra, settings=settings, out=buf) == code
    assert fragment in buf.getvalue()
    assert not (tmp_path / "o.csv").exists()
