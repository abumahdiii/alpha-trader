"""Grid-optimise an order-based trading system on cached data, one separate run per week (no MT5 connection).

Usage (from ``engine/``)::

    .venv\\Scripts\\python.exe -m alpha_engine.tools.optimize_system --system price_blocks --symbol XAUUSD.x
        --input blocks=<week1.csv> --input blocks=<week2.csv>
        --week 2026-11-23:2026-11-28 --week 2026-11-30:2026-12-05 [--grid v2] [--workers N] [--out DIR]

Each worker process loads the cached M1/M15 bars and the inputs ONCE, then backtests its share of the grid with the
same code as ``run_system``. Outputs in ``--out`` (default ``<data_dir>/systems/<system>/optimize/<run_id>/``):
``grid.csv`` (every combination x week), ``selection.json`` (criteria, top 10, pick, cross-validation, reference
variants, input sha256 and data fingerprints) and ``summary.html`` (Persian). Selection rule:
:mod:`alpha_engine.systems.optimize`. Exit code 0 = done, 1 = could not start (data/inputs), 2 = bad arguments.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

import pandas as pd

from ..config import Settings, get_settings
from ..data.symbols import validate_symbol_name
from ..logging_setup import configure_logging, get_logger, is_dev_mode
from ..systems.base import TradingSystem
from ..systems.optimize import (
    GRIDS,
    Criteria,
    OptimizeJob,
    default_workers,
    fingerprints,
    live_preset_params,
    parse_week,
    prepare,
    run_grid,
    run_id_for,
    select,
    unique_week_labels,
    write_outputs,
)
from ..systems.registry import UnknownSystemError, default_registry
from ..systems.runner import SystemRunError
from .run_system import _safe_out

logger = get_logger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m alpha_engine.tools.optimize_system",
                                     description="Grid-optimise an order-based trading system on cached data.")
    parser.add_argument("--system", required=True)
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--input", action="append", default=[], metavar="NAME=PATH[,PATH]")
    parser.add_argument("--week", action="append", default=[], metavar="START:END",
                        help="UTC dates, END exclusive (repeat per week), e.g. 2026-11-23:2026-11-28")
    parser.add_argument("--grid", default="v2", help=f"named grid ({', '.join(GRIDS)})")
    parser.add_argument("--workers", type=int, default=None, help="processes (default cpu_count - 1)")
    parser.add_argument("--min-trades", type=int, default=20, help="minimum total trades (default 20)")
    parser.add_argument("--max-dd-pct", type=float, default=8.0, help="max drawdown %% per week, strict (default 8)")
    parser.add_argument("--out", default=None, help="output directory")
    return parser


def run(argv: Sequence[str] | None = None, *, settings: Settings | None = None, out: TextIO | None = None) -> int:
    out = _safe_out(out or sys.stdout)
    args = build_parser().parse_args(argv)
    settings = settings or get_settings()
    configure_logging(settings)

    try:
        system = default_registry.get(args.system)
    except UnknownSystemError:
        print(f"سیستم ناشناخته: {args.system} (موجود: {', '.join(default_registry.names())})", file=out)
        return 2
    if not isinstance(system, TradingSystem):
        print(f"{args.system} سیستم سفارش‌محور نیست.", file=out)
        return 2
    grid = GRIDS.get(args.grid)
    if grid is None:
        print(f"شبکه ناشناخته: {args.grid} (موجود: {', '.join(GRIDS)})", file=out)
        return 2
    try:
        symbol = validate_symbol_name(args.symbol)
        weeks = unique_week_labels([parse_week(w) for w in args.week])
    except ValueError as exc:
        print(f"آرگومان نامعتبر: {exc}", file=out)
        return 2
    if not weeks:
        print("دست‌کم یک --week START:END لازم است.", file=out)
        return 2
    sources: dict[str, list[str]] = {}
    for item in args.input:
        name, sep, paths = item.partition("=")
        parts = [p.strip() for p in paths.split(",") if p.strip()]
        if not sep or not name.strip() or not parts:
            print(f"--input باید به شکل NAME=PATH[,PATH...] باشد: {item}", file=out)
            return 2
        sources.setdefault(name.strip(), []).extend(str(Path(p).resolve()) for p in parts)
    workers = args.workers if args.workers is not None else default_workers()
    if workers < 1:
        print("--workers باید دست‌کم ۱ باشد.", file=out)
        return 2
    combos = grid.combos()
    bad = [c.combo_id for c in combos if system.resolve_params(c.variant, dict(c.overrides))[1]]
    if bad:
        print(f"این ترکیب‌ها برای سیستم {system.name} معتبر نیستند: {', '.join(bad[:5])}", file=out)
        return 2

    job = OptimizeJob(system_name=system.name, symbol=symbol, weeks=tuple(weeks),
                      input_sources={k: tuple(v) for k, v in sources.items()}, data_dir=str(settings.data_dir))
    try:
        prepared = prepare(job)  # validates inputs/data once in the parent (clear Persian errors) + provenance
    except SystemRunError as exc:
        print("اجرا انجام نشد:", file=out)
        for message in exc.messages_fa:
            print(f"  - {message}", file=out)
        return 1

    print(f"system={system.name} v{system.version} symbol={symbol} grid={grid.name} combos={len(combos)} "
          f"weeks={', '.join(f'{w.label}[{w.start:%Y-%m-%d}..{w.end:%Y-%m-%d})' for w in weeks)} workers={workers}",
          file=out)
    started = time.perf_counter()
    step = max(1, len(combos) // 20)

    def progress(done: int, total: int) -> None:
        if done % step == 0 or done == total:
            elapsed = time.perf_counter() - started
            eta = elapsed / done * (total - done)
            print(f"  {done}/{total} ({elapsed:.0f} s, ETA {eta:.0f} s)", file=out, flush=True)

    rows = run_grid(combos, job=job, prepared=prepared if workers <= 1 else None, workers=workers, progress=progress)
    elapsed = time.perf_counter() - started
    week_labels = [w.label for w in weeks]
    criteria = Criteria(min_total_trades=args.min_trades, max_dd_pct=args.max_dd_pct)
    selection = select(rows, grid, week_labels, combos=combos, criteria=criteria)

    combo_by_id = {c.combo_id: c for c in combos}
    pick = selection.get("pick")
    pick_params = live_preset_params(system, combo_by_id[pick["combo_id"]]) if pick else None
    provenance = {
        "system": system.name, "system_version": system.version, "symbol": symbol, "grid": grid.name,
        "weeks": [{"label": w.label, "start_utc": w.start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "end_utc": w.end.strftime("%Y-%m-%dT%H:%M:%SZ")} for w in weeks],
        "inputs": {k: {"sha256": v.sha256, "files": list(v.files)} for k, v in prepared.inputs.items()},
        "data_fingerprints": fingerprints(prepared),
        "symbol_spec_cached": prepared.symbol_spec is not None,
        "command": ["optimize_system", *(argv if argv is not None else sys.argv[1:])],
        "workers": workers, "elapsed_s": round(elapsed, 1),
        "created_utc": pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pick_live_preset_params": pick_params,
        "note_fa": "هر هفته یک اجرای جدا با موجودی اولیه است؛ پوزیشن باز آخر هفته با آخرین قیمت بسته می‌شود.",
    }
    run_id = run_id_for({k: provenance[k] for k in ("system", "system_version", "symbol", "grid", "weeks", "inputs")})
    provenance["run_id"] = run_id
    out_dir = Path(args.out) if args.out else settings.data_dir / "systems" / system.name / "optimize" / run_id
    paths = write_outputs(out_dir, rows, selection, grid, provenance)
    if is_dev_mode():
        logger.debug("optimize done in %.1f s: %s", elapsed, json.dumps(selection["counts"]))

    c = selection["counts"]
    print(f"done in {elapsed:.0f} s: {c['grid']} combos, eligible {c['eligible']} (sharp {c['eligible_sharp']}), "
          f"errors {c['errors']}", file=out)
    for r in selection["top"][:10]:
        weekly = " ".join(f"{w}={r.get(f'{w}_net') or 0:+.2f}" for w in week_labels)
        print(f"  #{r['rank']:<3} {r['combo_id']}  {weekly}  total={r['total_net']:+.2f} trades={r['total_trades']}"
              f"{'  (sharp)' if r['sharp'] else ''}", file=out)
    for ref in selection["references"]:
        weekly = " ".join(f"{w}={(ref.get(f'{w}_net') or 0):+.2f}" for w in week_labels)
        print(f"  ref {ref['combo_id']}: {weekly} trades={ref['total_trades']}", file=out)
    if pick:
        print(f"pick: {pick['combo_id']} -> preset params {json.dumps(pick_params, ensure_ascii=False)}", file=out)
    else:
        print(f"no pick: {selection['pick_reason_fa']}", file=out)
    for cv in selection["cross_validation"]:
        if cv.get("combo_id"):
            oos = ", ".join(f"{o}={(v['net'] or 0):+.2f}" for o, v in cv["out_of_sample"].items())
            print(f"cross-validation: best by {cv['selected_on']} = {cv['combo_id']} "
                  f"({cv['in_sample_net']:+.2f}) -> {oos}", file=out)
    print(f"outputs: {paths['summary']}", file=out)
    print("هشدار: دو هفته داده نمونه کوچکی است و بهترین ترکیب از میان صدها ترکیب تا حدی شانسی است.", file=out)
    return 0


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
