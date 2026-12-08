"""PROVISIONAL (موقت) block generator: daily price blocks for XAUUSD from CME gold options open interest.

Status: provisional heuristic, fitted on ONE day (2026-12-08) against a paid channel's published blocks. It is
kept simple and fully parameterised so it can be refined later; treat its output as an approximation of the
channel, not as the channel.

Model
-----
The channel's blocks match CME OG (gold options) strikes with high open interest, converted from the futures
price scale to the spot (XAUUSD) scale::

    basis_front = front_underlying_price - spot_ref          # e.g. GCG7 3804 - spot 3778 = 26
    shift(u)    = basis_front + (price(u) - price(front))    # e.g. GCJ7: 26 + (3835 - 3804) = 57
    level       = strike - shift(u)
    block       = [floor(level), floor(level) + block_width]

Per underlying ``u`` the call + put OI of every expiry on that underlying is summed per strike; strikes with
``OI >= oi_threshold`` become levels; only levels within ``spot_close +- window`` are kept (the channel lists
levels within about 150 USD of the previous day's close). Levels of different underlyings that land on the
same ``floor`` are de-duplicated into ONE block whose OI is the SUM of the contributions. Importance
(provisional): summed OI ``>= blue_oi`` -> ``blue``, else ``none``.

Worked example (fixture ``engine/tests/fixtures/price_blocks_oi_sample.csv``, target 2026-12-09, spot_close
3778, basis 26): GCG7 @3804 strike 3800 has OGF7 1200+800 and OGG7 300+200 = 2500 -> level 3774 -> block
3774/3775; GCJ7 @3835 strike 3831 has 200+200 = 400 -> level 3831 - 57 = 3774 -> same floor, merged: one block
3774/3775, OI 2900 >= 1500 -> ``blue``. GCG7 strike 3825 (250 < 300) is dropped; GCG7 strike 4000 (level 3974 >
3778 + 150 = 3928) is outside the window.

OI CSV format (UTF-8, header required, one row per option expiry x strike)::

    trade_date,expiry,underlying,underlying_price,strike,call_oi,put_oi
    2026-12-08,OGF7,GCG7,3804.0,3800,1200,800

* ``trade_date``: CME trade date of the OI (YYYY-MM-DD).
* ``expiry``: option series code (``OGF7``); ``underlying``: its futures contract (``GCG7``).
* ``underlying_price``: futures price of that underlying on ``trade_date`` (same value on every row of it).
* ``strike``: option strike (futures scale); ``call_oi`` / ``put_oi``: open interest (blank = 0).
* Optional columns ``call_volume``, ``put_volume`` are accepted and ignored for now.
* The same (trade_date, expiry, strike) may appear only once.

No look-ahead: OI of trade date T is only published after T's session, so blocks for target date D use the
latest ``trade_date`` strictly before D (``allow_same_day`` relaxes this to ``<= D`` and is recorded).

Pure module: no file or network I/O (callers pass bytes / objects).
"""

from __future__ import annotations

import csv
import io
import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

import pandas as pd

from ...logging_setup import get_logger, is_dev_mode
from .inputs import PriceBlock

logger = get_logger(__name__)

PROVISIONAL_NOTE_FA = "تولیدکننده بلوک موقت است (provisional): تقریب بلوک‌های کانال از روی OI آپشن طلای CME."
OI_REQUIRED_COLUMNS = ("trade_date", "expiry", "underlying", "underlying_price", "strike", "call_oi", "put_oi")
OI_OPTIONAL_COLUMNS = ("call_volume", "put_volume")
BLOCKS_CSV_HEADER = ("block_id", "valid_from", "valid_to", "upper", "lower", "importance")
EXPLAIN_CSV_HEADER = ("block_id", "status", "level", "strike", "underlying", "underlying_price", "shift", "oi")
MONTH_CODES = "FGHJKMNQUVXZ"
_CONTRACT_RE = re.compile(r"^[A-Z]{2}([FGHJKMNQUVXZ])(\d{1,2})$")
EPS = 1e-9


@dataclass(frozen=True)
class OiRow:
    trade_date: pd.Timestamp  # date (naive, midnight)
    expiry: str
    underlying: str
    underlying_price: float
    strike: float
    call_oi: float
    put_oi: float

    @property
    def oi(self) -> float:
        return self.call_oi + self.put_oi


@dataclass(frozen=True)
class GeneratorParams:
    """Provisional parameters (defaults = best fit of 2026-12-08)."""

    spot_close: float                       # previous day's XAUUSD close (window centre)
    basis: float | None = None              # front_underlying_price - spot; None -> computed from spot_ref
    spot_ref: float | None = None           # spot used to compute the basis (None -> spot_close)
    oi_threshold: float = 300.0             # summed C+P OI per strike per underlying
    window: float = 150.0                   # keep levels within spot_close +- window
    underlyings: tuple[str, ...] | None = None  # None -> the two nearest underlyings present
    block_width: float = 1.0
    blue_oi: float = 1500.0                 # summed OI >= blue_oi -> importance "blue"
    allow_same_day: bool = False            # allow OI of the target date itself (look-ahead in backtests)

    def validate(self) -> None:
        for name in ("spot_close", "block_width"):
            value = getattr(self, name)
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} باید عددی مثبت باشد.")
        if not math.isfinite(self.window) or self.window < 0:
            raise ValueError("window نباید منفی باشد.")
        if not math.isfinite(self.oi_threshold) or self.oi_threshold < 0:
            raise ValueError("oi_threshold نباید منفی باشد.")
        if self.basis is not None and not math.isfinite(self.basis):
            raise ValueError("basis باید عدد باشد.")
        if self.spot_ref is not None and (not math.isfinite(self.spot_ref) or self.spot_ref <= 0):
            raise ValueError("spot_ref باید عددی مثبت باشد.")


@dataclass(frozen=True)
class ExplainRow:
    block_id: str           # "" when the level was not kept
    status: str             # "kept" | "merged" (deduplicated into another level's block) | "outside_window"
    level: float
    strike: float
    underlying: str
    underlying_price: float
    shift: float
    oi: float


@dataclass(frozen=True)
class GeneratedBlock:
    block_id: str
    valid_from: pd.Timestamp
    valid_to: pd.Timestamp
    lower: float
    upper: float
    importance: str
    oi: float

    def csv_row(self) -> dict[str, str]:
        return {"block_id": self.block_id, "valid_from": self.valid_from.strftime("%Y-%m-%d %H:%M"),
                "valid_to": self.valid_to.strftime("%Y-%m-%d %H:%M"), "upper": f"{self.upper:.2f}",
                "lower": f"{self.lower:.2f}", "importance": self.importance}


@dataclass(frozen=True)
class GenerationResult:
    target_date: pd.Timestamp
    trade_date: pd.Timestamp
    underlyings: tuple[str, ...]
    underlying_prices: dict[str, float]
    basis: float
    shifts: dict[str, float]
    params: GeneratorParams
    blocks: tuple[GeneratedBlock, ...]
    explain: tuple[ExplainRow, ...]
    notes_fa: tuple[str, ...] = field(default_factory=tuple)

    def blocks_csv(self) -> str:
        return _to_csv(BLOCKS_CSV_HEADER, [b.csv_row() for b in self.blocks])

    def explain_csv(self) -> str:
        rows = [{"block_id": e.block_id, "status": e.status, "level": f"{e.level:.2f}", "strike": f"{e.strike:g}",
                 "underlying": e.underlying, "underlying_price": f"{e.underlying_price:.2f}",
                 "shift": f"{e.shift:.2f}", "oi": f"{e.oi:g}"} for e in self.explain]
        return _to_csv(EXPLAIN_CSV_HEADER, rows)


def _to_csv(header: Sequence[str], rows: Iterable[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(header), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue()


# ------------------------------------------------------------------------------------------- parsing

def _num(text: str, n: int, column: str, *, blank_zero: bool = False) -> float:
    text = text.strip()
    if not text and blank_zero:
        return 0.0
    try:
        value = float(text)
    except ValueError:
        raise ValueError(f"ردیف {n}: مقدار «{text}» در ستون {column} عدد نیست.") from None
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"ردیف {n}: ستون {column} باید عددی نامنفی باشد.")
    return value


def parse_oi_csv(data: bytes) -> tuple[OiRow, ...]:
    """Parse the hand-transcribed OI CSV (format in the module docstring). Raises ``ValueError`` (Persian)."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("فایل OI باید با کدگذاری UTF-8 باشد.") from None
    reader = csv.DictReader(io.StringIO(text))
    header = [h.strip() for h in (reader.fieldnames or [])]
    missing = [c for c in OI_REQUIRED_COLUMNS if c not in header]
    if missing:
        raise ValueError(f"ستون‌های لازم در فایل OI نیست: {', '.join(missing)}.")
    unknown = [c for c in header if c not in OI_REQUIRED_COLUMNS + OI_OPTIONAL_COLUMNS]
    if unknown:
        raise ValueError(f"ستون ناشناخته در فایل OI: {', '.join(unknown)}.")
    rows: list[OiRow] = []
    seen: set[tuple[pd.Timestamp, str, float]] = set()
    for n, raw in enumerate(reader, start=2):
        row = {(k or "").strip(): (v or "").strip() for k, v in raw.items()}
        if not any(row.values()):
            continue
        try:
            trade_date = pd.Timestamp(row["trade_date"]).normalize()
        except (ValueError, TypeError):
            raise ValueError(f"ردیف {n}: تاریخ «{row['trade_date']}» قابل خواندن نیست.") from None
        if pd.isna(trade_date):
            raise ValueError(f"ردیف {n}: trade_date خالی است.")
        if trade_date.tzinfo is not None:
            trade_date = trade_date.tz_localize(None)
        expiry, underlying = row["expiry"].upper(), row["underlying"].upper()
        if not expiry or not underlying:
            raise ValueError(f"ردیف {n}: expiry یا underlying خالی است.")
        price = _num(row["underlying_price"], n, "underlying_price")
        strike = _num(row["strike"], n, "strike")
        if price <= 0 or strike <= 0:
            raise ValueError(f"ردیف {n}: underlying_price و strike باید مثبت باشند.")
        key = (trade_date, expiry, strike)
        if key in seen:
            raise ValueError(f"ردیف {n}: سری {expiry} با strike {strike:g} در {trade_date.date()} تکراری است.")
        seen.add(key)
        rows.append(OiRow(trade_date=trade_date, expiry=expiry, underlying=underlying, underlying_price=price,
                          strike=strike, call_oi=_num(row["call_oi"], n, "call_oi", blank_zero=True),
                          put_oi=_num(row["put_oi"], n, "put_oi", blank_zero=True)))
    if not rows:
        raise ValueError("فایل OI هیچ ردیفی ندارد.")
    return tuple(rows)


def contract_sort_key(code: str, ref_year: int) -> tuple[int, int] | None:
    """(year, month) of a futures code like ``GCG7`` relative to ``ref_year`` (single digit -> next such year)."""
    m = _CONTRACT_RE.match(code)
    if not m:
        return None
    month = MONTH_CODES.index(m.group(1)) + 1
    digits = m.group(2)
    if len(digits) == 2:
        year = 2000 + int(digits)
    else:
        year = ref_year - ref_year % 10 + int(digits)
        if year < ref_year:
            year += 10
    return year, month


# ------------------------------------------------------------------------------------------- generation

def generate_blocks(rows: Sequence[OiRow], target_date: str | pd.Timestamp, params: GeneratorParams) -> GenerationResult:
    """Build the provisional blocks of ``target_date`` (see module docstring). Raises ``ValueError`` (Persian)."""
    params.validate()
    target = pd.Timestamp(target_date)
    target = (target.tz_convert(None) if target.tzinfo is not None else target).normalize()
    usable = [r for r in rows if (r.trade_date <= target if params.allow_same_day else r.trade_date < target)]
    if not usable:
        rule = "تا همان روز" if params.allow_same_day else "قبل از روز هدف"
        raise ValueError(f"هیچ ردیف OI با trade_date {rule} ({target.date()}) نیست.")
    trade_date = max(r.trade_date for r in usable)
    day_rows = [r for r in usable if r.trade_date == trade_date]
    notes: list[str] = [PROVISIONAL_NOTE_FA]
    if params.allow_same_day and trade_date == target:
        notes.append("OI همان روز هدف استفاده شد: برای بک‌تست look-ahead است.")

    prices: dict[str, float] = {}
    for u in sorted({r.underlying for r in day_rows}):
        values = sorted({r.underlying_price for r in day_rows if r.underlying == u})
        if values[-1] - values[0] > 0.5 + EPS:
            raise ValueError(f"قیمت underlying {u} در ردیف‌های {trade_date.date()} یکسان نیست: "
                             f"{values[0]:g} تا {values[-1]:g}.")
        prices[u] = float(pd.Series(values).median())

    def order(u: str) -> tuple[int, int, float]:
        key = contract_sort_key(u, trade_date.year)
        return (key[0], key[1], prices[u]) if key else (9999, 99, prices[u])

    present = sorted(prices, key=order)
    if params.underlyings is None:
        chosen = tuple(present[:2])
    else:
        wanted = tuple(u.strip().upper() for u in params.underlyings if u.strip())
        absent = [u for u in wanted if u not in prices]
        if absent or not wanted:
            raise ValueError(f"underlying در فایل OI ({trade_date.date()}) نیست: {', '.join(absent) or '-'} "
                             f"(موجود: {', '.join(present)}).")
        chosen = tuple(sorted(set(wanted), key=order))
    front = chosen[0]
    spot_ref = params.spot_ref if params.spot_ref is not None else params.spot_close
    basis = params.basis if params.basis is not None else prices[front] - spot_ref
    shifts = {u: basis + prices[u] - prices[front] for u in chosen}
    if is_dev_mode():
        logger.debug("block generator: target=%s trade_date=%s underlyings=%s prices=%s basis=%.2f shifts=%s",
                     target.date(), trade_date.date(), chosen, {u: prices[u] for u in chosen}, basis, shifts)

    oi_by_strike: dict[tuple[str, float], float] = {}
    for r in day_rows:
        if r.underlying in shifts:
            oi_by_strike[(r.underlying, r.strike)] = oi_by_strike.get((r.underlying, r.strike), 0.0) + r.oi

    lo_edge, hi_edge = params.spot_close - params.window, params.spot_close + params.window
    candidates: list[tuple[float, str, float, float]] = []  # (level, underlying, strike, oi)
    for (u, strike), oi in sorted(oi_by_strike.items(), key=lambda kv: (kv[0][1], order(kv[0][0]))):
        if oi + EPS < params.oi_threshold:
            continue
        candidates.append((strike - shifts[u], u, strike, oi))

    groups: dict[int, list[tuple[float, str, float, float]]] = {}
    outside: list[tuple[float, str, float, float]] = []
    for cand in candidates:
        level = cand[0]
        if level < lo_edge - EPS or level > hi_edge + EPS:
            outside.append(cand)
        else:
            groups.setdefault(math.floor(level + EPS), []).append(cand)

    day_tag = target.strftime("%Y%m%d")
    valid_from, valid_to = target, target + pd.Timedelta(hours=23, minutes=59)
    blocks: list[GeneratedBlock] = []
    explain: list[ExplainRow] = []
    for i, floor_level in enumerate(sorted(groups), start=1):
        members = sorted(groups[floor_level], key=lambda c: -c[3])
        total = sum(c[3] for c in members)
        block_id = f"GEN-{day_tag}-{i:02d}"
        importance = "blue" if total + EPS >= params.blue_oi else "none"
        blocks.append(GeneratedBlock(block_id=block_id, valid_from=valid_from, valid_to=valid_to,
                                     lower=float(floor_level), upper=float(floor_level) + params.block_width,
                                     importance=importance, oi=total))
        for j, (level, u, strike, oi) in enumerate(members):
            explain.append(ExplainRow(block_id=block_id, status="kept" if j == 0 else "merged", level=level,
                                      strike=strike, underlying=u, underlying_price=prices[u], shift=shifts[u], oi=oi))
        if is_dev_mode():
            logger.debug("block generator: %s %.2f/%.2f oi=%g importance=%s from %s", block_id,
                         floor_level + params.block_width, floor_level, total, importance,
                         [(u, s, o) for _, u, s, o in members])
    for level, u, strike, oi in outside:
        explain.append(ExplainRow(block_id="", status="outside_window", level=level, strike=strike, underlying=u,
                                  underlying_price=prices[u], shift=shifts[u], oi=oi))
    if is_dev_mode():
        logger.debug("block generator: %d candidate(s) >= %g OI, %d outside +-%g of %.2f -> %d block(s)",
                     len(candidates), params.oi_threshold, len(outside), params.window, params.spot_close,
                     len(blocks))
    return GenerationResult(target_date=target, trade_date=trade_date, underlyings=chosen,
                            underlying_prices={u: prices[u] for u in chosen}, basis=basis, shifts=shifts,
                            params=params, blocks=tuple(blocks), explain=tuple(explain), notes_fa=tuple(notes))


# ------------------------------------------------------------------------------------------- comparison

@dataclass(frozen=True)
class Zone:
    day: str
    lower: float
    upper: float
    block_ids: tuple[str, ...]

    def gap(self, other: Zone) -> float:
        """Distance between the two zones (0 when they overlap or touch)."""
        return max(0.0, max(self.lower, other.lower) - min(self.upper, other.upper))


def merge_zones(blocks: Iterable[PriceBlock | GeneratedBlock]) -> list[Zone]:
    """Merge overlapping / touching blocks of the same UTC day into zones (ids joined)."""
    items = sorted(((b.valid_from.strftime("%Y-%m-%d"), b.lower, b.upper, b.block_id) for b in blocks))
    zones: list[Zone] = []
    for day, lower, upper, bid in items:
        last = zones[-1] if zones else None
        if last is not None and last.day == day and lower <= last.upper + EPS:
            zones[-1] = Zone(day, last.lower, max(last.upper, upper), last.block_ids + (bid,))
        else:
            zones.append(Zone(day, lower, upper, (bid,)))
    return zones


@dataclass(frozen=True)
class Comparison:
    tolerance: float
    reference_zones: tuple[Zone, ...]
    generated_zones: tuple[Zone, ...]
    matched: tuple[tuple[Zone, tuple[Zone, ...]], ...]   # (reference zone, generated zones on it)
    missed: tuple[Zone, ...]                            # reference zones no generated zone reaches
    extra: tuple[Zone, ...]                             # generated zones on no reference zone

    @property
    def zones_covered_pct(self) -> float:
        n = len(self.reference_zones)
        return 100.0 * len(self.matched) / n if n else 0.0

    @property
    def generated_on_zone_pct(self) -> float:
        n = len(self.generated_zones)
        return 100.0 * (n - len(self.extra)) / n if n else 0.0


def compare_blocks(generated: Iterable[PriceBlock | GeneratedBlock], reference: Iterable[PriceBlock | GeneratedBlock],
                   tolerance: float = 1.0) -> Comparison:
    """Zone-level overlap of generated vs reference blocks (same day; zones match when their gap <= tolerance)."""
    gen_zones, ref_zones = merge_zones(generated), merge_zones(reference)

    def near(a: Zone, b: Zone) -> bool:
        return a.day == b.day and a.gap(b) <= tolerance + EPS

    matched: list[tuple[Zone, tuple[Zone, ...]]] = []
    missed: list[Zone] = []
    for rz in ref_zones:
        hits = tuple(gz for gz in gen_zones if near(rz, gz))
        if hits:
            matched.append((rz, hits))
        else:
            missed.append(rz)
    extra = tuple(gz for gz in gen_zones if not any(near(gz, rz) for rz in ref_zones))
    result = Comparison(tolerance=tolerance, reference_zones=tuple(ref_zones), generated_zones=tuple(gen_zones),
                        matched=tuple(matched), missed=tuple(missed), extra=extra)
    if is_dev_mode():
        logger.debug("compare_blocks: ref_zones=%d gen_zones=%d covered=%.1f%% on_zone=%.1f%% tol=%.2f",
                     len(ref_zones), len(gen_zones), result.zones_covered_pct, result.generated_on_zone_pct, tolerance)
    return result


__all__ = ["BLOCKS_CSV_HEADER", "Comparison", "ExplainRow", "GeneratedBlock", "GenerationResult", "GeneratorParams",
           "OI_OPTIONAL_COLUMNS", "OI_REQUIRED_COLUMNS", "OiRow", "PROVISIONAL_NOTE_FA", "Zone", "compare_blocks",
           "contract_sort_key", "generate_blocks", "merge_zones", "parse_oi_csv"]
