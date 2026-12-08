"""PROVISIONAL (موقت): build a price-blocks CSV for one day from a hand-transcribed CME gold options OI CSV.

Usage (from ``engine/``)::

    .venv\\Scripts\\python.exe -m alpha_engine.tools.generate_blocks --oi <oi.csv> --date 2026-12-09
        --spot-close 3778 [--basis 26 | --spot-ref 3778] [--threshold 300] [--window 150] [--blue-oi 1500]
        [--underlyings GCG7,GCJ7] [--block-width 1] [--allow-same-day-oi]
        [--out data/systems/price_blocks/blocks/blocks_gen_<date>.csv] [--compare <channel_blocks.csv>] [--force]

Writes the blocks CSV (the exact format :mod:`alpha_engine.systems.price_blocks.inputs` reads) and an
``*_explain.csv`` next to it (one row per OI level: kept / merged / outside_window), then prints a Persian
summary; with ``--compare`` also the zone overlap against a reference (channel) blocks file, restricted to the
target date. The model and OI CSV format are documented in :mod:`alpha_engine.systems.price_blocks.generator`.
Pure file tool: no MT5 connection. An existing output file is not overwritten without ``--force``.
Exit code 0 = written, 1 = generation failed (bad OI file, no blocks, bad reference), 2 = invalid arguments.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

import pandas as pd

from ..config import Settings, get_settings
from ..logging_setup import configure_logging, get_logger, is_dev_mode
from ..systems.price_blocks.generator import GeneratorParams, compare_blocks, generate_blocks, parse_oi_csv
from ..systems.price_blocks.inputs import parse_blocks_csv

logger = get_logger(__name__)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m alpha_engine.tools.generate_blocks",
                                description="PROVISIONAL: price blocks from CME gold options open interest.")
    p.add_argument("--oi", required=True, help="OI CSV (trade_date,expiry,underlying,underlying_price,strike,call_oi,put_oi)")
    p.add_argument("--date", required=True, help="target day of the blocks (UTC), e.g. 2026-12-09")
    p.add_argument("--spot-close", required=True, type=float, help="previous day's XAUUSD close")
    p.add_argument("--basis", type=float, default=None, help="front futures - spot (default: computed)")
    p.add_argument("--spot-ref", type=float, default=None, help="spot used to compute the basis (default: spot-close)")
    p.add_argument("--threshold", type=float, default=300.0, help="min OI (C+P) per strike per underlying")
    p.add_argument("--window", type=float, default=150.0, help="keep levels within spot-close +- window")
    p.add_argument("--blue-oi", type=float, default=1500.0, help="OI from which a block is 'blue'")
    p.add_argument("--underlyings", default=None, help="comma list (default: the two nearest present)")
    p.add_argument("--block-width", type=float, default=1.0)
    p.add_argument("--allow-same-day-oi", action="store_true", help="allow OI of the target date (look-ahead)")
    p.add_argument("--out", default=None, help="blocks CSV path")
    p.add_argument("--compare", default=None, help="reference (channel) blocks CSV")
    p.add_argument("--tolerance", type=float, default=1.0, help="zone match tolerance in USD (--compare)")
    p.add_argument("--force", action="store_true", help="overwrite an existing output file")
    return p


def _safe_out(out: TextIO) -> TextIO:
    reconfigure = getattr(out, "reconfigure", None)
    if reconfigure is not None:
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass
    return out


def _zone(z) -> str:  # noqa: ANN001 - generator.Zone
    return f"{z.lower:.2f}-{z.upper:.2f}"


def run(argv: Sequence[str] | None = None, *, settings: Settings | None = None, out: TextIO | None = None) -> int:
    out = _safe_out(out or sys.stdout)
    args = build_parser().parse_args(argv)
    settings = settings or get_settings()
    configure_logging(settings)

    try:
        target = pd.Timestamp(args.date)
        if pd.isna(target):
            raise ValueError(args.date)
        target = target.normalize()
    except (ValueError, TypeError):
        print(f"تاریخ نامعتبر: {args.date}", file=out)
        return 2
    underlyings = tuple(u.strip() for u in args.underlyings.split(",") if u.strip()) if args.underlyings else None
    params = GeneratorParams(spot_close=args.spot_close, basis=args.basis, spot_ref=args.spot_ref,
                             oi_threshold=args.threshold, window=args.window, underlyings=underlyings,
                             block_width=args.block_width, blue_oi=args.blue_oi,
                             allow_same_day=args.allow_same_day_oi)
    try:
        params.validate()
    except ValueError as exc:
        print(f"آرگومان نامعتبر: {exc}", file=out)
        return 2
    oi_path = Path(args.oi)
    if not oi_path.is_file():
        print(f"فایل OI پیدا نشد: {oi_path}", file=out)
        return 2
    day = target.strftime("%Y-%m-%d")
    out_path = Path(args.out) if args.out else (settings.data_dir / "systems" / "price_blocks" / "blocks"
                                                / f"blocks_gen_{day}.csv")
    explain_path = out_path.with_name(out_path.stem + "_explain.csv")
    if not args.force and (out_path.exists() or explain_path.exists()):
        print(f"فایل خروجی از قبل هست (برای بازنویسی --force): {out_path}", file=out)
        return 2

    try:
        result = generate_blocks(parse_oi_csv(oi_path.read_bytes()), target, params)
        reference = None
        if args.compare:
            ref_path = Path(args.compare)
            if not ref_path.is_file():
                raise ValueError(f"فایل مرجع پیدا نشد: {ref_path}")
            reference = [b for b in parse_blocks_csv(ref_path.read_bytes()) if b.day == day]
    except ValueError as exc:
        print(f"تولید بلوک انجام نشد: {exc}", file=out)
        return 1
    if not result.blocks:
        print("تولید بلوک انجام نشد: هیچ سطحی با این آستانه و پنجره نماند.", file=out)
        return 1
    # round-trip guard: the file must load through the system's own parser
    parse_blocks_csv(result.blocks_csv().encode("utf-8"))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(result.blocks_csv(), encoding="utf-8", newline="")
    explain_path.write_text(result.explain_csv(), encoding="utf-8", newline="")
    if is_dev_mode():
        logger.debug("generate_blocks: wrote %s (%d blocks) and %s", out_path, len(result.blocks), explain_path)

    shifts = "، ".join(f"{u} @{result.underlying_prices[u]:g} → شیفت {result.shifts[u]:.2f}" for u in result.underlyings)
    blue = sum(1 for b in result.blocks if b.importance == "blue")
    print("[موقت / provisional] تولید بلوک از OI آپشن طلای CME", file=out)
    print(f"روز هدف: {day} | تاریخ OI: {result.trade_date.date()} | close قبلی: {params.spot_close:g} "
          f"| basis: {result.basis:.2f}", file=out)
    print(f"قراردادها: {shifts}", file=out)
    print(f"آستانه OI: {params.oi_threshold:g} | پنجره: ±{params.window:g} | آبی از OI {params.blue_oi:g}", file=out)
    print(f"تعداد بلوک: {len(result.blocks)} (آبی: {blue})", file=out)
    for note in result.notes_fa[1:]:
        print(f"هشدار: {note}", file=out)
    print(f"فایل بلوک‌ها: {out_path}", file=out)
    print(f"فایل توضیح: {explain_path}", file=out)

    if reference is not None:
        if not reference:
            print(f"مقایسه: فایل مرجع برای {day} هیچ بلوکی ندارد.", file=out)
        else:
            cmp = compare_blocks(result.blocks, reference, tolerance=args.tolerance)
            print(f"مقایسه با مرجع (تلورانس {cmp.tolerance:g} دلار):", file=out)
            print(f"  زون‌های مرجع پوشش‌داده‌شده: {len(cmp.matched)}/{len(cmp.reference_zones)} "
                  f"({cmp.zones_covered_pct:.1f}%)", file=out)
            print(f"  زون‌های تولیدی روی زون مرجع: {len(cmp.generated_zones) - len(cmp.extra)}/"
                  f"{len(cmp.generated_zones)} ({cmp.generated_on_zone_pct:.1f}%)", file=out)
            print("  جاافتاده: " + (", ".join(_zone(z) for z in cmp.missed) or "-"), file=out)
            print("  اضافه: " + (", ".join(_zone(z) for z in cmp.extra) or "-"), file=out)
    return 0


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
