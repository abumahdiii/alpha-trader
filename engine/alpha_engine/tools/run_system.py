"""Backtest an order-based trading system from the local OHLCV cache (no MT5 connection).

Usage (from ``engine/``)::

    .venv\\Scripts\\python.exe -m alpha_engine.tools.run_system --system price_blocks --symbol XAUUSD.x
        --start 2026-11-30 --end 2026-12-05 --input blocks=<csv> --variants all [--out DIR]

Several files for one input (e.g. one blocks CSV per week): repeat ``--input blocks=a.csv --input blocks=b.csv``
or give a comma list ``--input blocks=a.csv,b.csv``; the system combines them (duplicate block ids are an error).

News pause (P9, off by default): ``--news-pause 15,15`` refuses new signals from 15 minutes before to 15 minutes
after each high-impact event of ``--news-currencies`` (default ``USD``), read from ``--calendar-file`` (repeatable;
the import format of :mod:`alpha_engine.econ_calendar.cache`) or, without a file, from the calendar cache
``data/calendar/``. Its provenance and refused-order count are stored in each result's ``notes["news_pause"]``.

Runs every requested variant on the same cached data, writes ``trades.csv``, ``stats.csv``,
``breakdown_*.csv``, ``run.json`` and ``report.html`` into ``--out`` (default
``<data_dir>/systems/<system>/runs/<UTC timestamp>_<id>/``), copies the input files to ``inputs/`` with their
sha256 and prints a summary table. Exit code 0 = done, 1 = the run could not start (missing data, failed
sanity check, bad input), 2 = invalid arguments.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

import pandas as pd

from ..config import Settings, get_settings
from ..data.cache import OhlcvCache
from ..data.symbols import validate_symbol_name
from ..logging_setup import configure_logging, get_logger
from ..systems.base import TradingSystem
from ..systems.registry import UnknownSystemError, default_registry
from ..systems.report import stats_table, write_outputs
from ..systems.runner import SystemRunError, load_frames, load_inputs, run_system_backtest, utc

logger = get_logger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m alpha_engine.tools.run_system",
                                     description="Backtest an order-based trading system on cached data.")
    parser.add_argument("--system", required=True, help="system name (e.g. price_blocks)")
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--start", required=True, help="UTC start (inclusive), e.g. 2026-11-30")
    parser.add_argument("--end", required=True, help="UTC end (exclusive), e.g. 2026-12-05")
    parser.add_argument("--input", action="append", default=[], metavar="NAME=PATH", help="system input file")
    parser.add_argument("--variants", default="Base", help="'all' or comma-separated (e.g. Base,A,F)")
    parser.add_argument("--out", default=None, help="output directory")
    parser.add_argument("--news-pause", default=None, metavar="BEFORE,AFTER",
                        help="news pause in minutes around high-impact events, e.g. 15,15 (default off)")
    parser.add_argument("--news-currencies", default="USD", help="currencies of the news pause (comma list)")
    parser.add_argument("--calendar-file", action="append", default=[], metavar="PATH",
                        help="historical event file (.json/.csv) for the news pause; default: the calendar cache")
    return parser


def _news_pause(args: argparse.Namespace, settings: Settings, start: pd.Timestamp, end: pd.Timestamp):  # noqa: ANN202
    """The NewsPause of ``--news-pause`` (None = off). Raises ``ValueError`` (Persian)."""
    if not args.news_pause:
        return None
    from ..econ_calendar import EconomicCalendar
    from ..econ_calendar.pause import file_pause
    from ..systems.news_pause import NewsPause

    try:
        before, after = (int(x) for x in args.news_pause.split(","))
    except ValueError:
        raise ValueError("--news-pause باید به شکل BEFORE,AFTER (دقیقه) باشد، مثلا 15,15.") from None
    if not (0 <= before <= 240 and 0 <= after <= 240):
        raise ValueError("دقیقه‌های --news-pause باید بین ۰ و ۲۴۰ باشند.")
    currencies = [c.strip().upper() for c in args.news_currencies.split(",") if c.strip()] or ["USD"]
    if args.calendar_file:
        return file_pause([Path(p) for p in args.calendar_file], before_min=before, after_min=after,
                          currencies=currencies)
    cal = EconomicCalendar(settings.data_dir)  # cache + import files only: refresh() is never called here
    s, e = start.to_pydatetime(), end.to_pydatetime()
    events = [x for x in cal.events(s - pd.Timedelta(minutes=after), e + pd.Timedelta(minutes=before),
                                    importance={"high"}, currencies=currencies) if not x.all_day]
    return NewsPause.from_events(events, before_min=before, after_min=after, currencies=currencies,
                                 source="calendar_cache", covered=cal.covered(s, e))


def _safe_out(out: TextIO) -> TextIO:
    reconfigure = getattr(out, "reconfigure", None)
    if reconfigure is not None:
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass
    return out


def _fmt(value: object, digits: int = 2) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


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
        print(f"{args.system} سیستم قدیمی (سیستم ۱) است؛ بک‌تست آن از مسیر فعلی بک‌تست انجام می‌شود.", file=out)
        return 2
    try:
        symbol = validate_symbol_name(args.symbol)
        start, end = utc(args.start), utc(args.end)
    except ValueError as exc:
        print(f"آرگومان نامعتبر: {exc}", file=out)
        return 2
    if end <= start:
        print("پایان بازه باید بعد از شروع باشد.", file=out)
        return 2
    sources: dict[str, list[Path]] = {}
    for item in args.input:
        name, sep, paths = item.partition("=")
        parts = [p.strip() for p in paths.split(",") if p.strip()]
        if not sep or not name.strip() or not parts:
            print(f"--input باید به شکل NAME=PATH[,PATH...] باشد: {item}", file=out)
            return 2
        sources.setdefault(name.strip(), []).extend(Path(p) for p in parts)
    if args.variants.strip().lower() == "all":
        variants = list(system.variants)
    else:
        variants = [v.strip() for v in args.variants.split(",") if v.strip()]
        unknown = [v for v in variants if v not in system.variants]
        if unknown or not variants:
            print(f"نسخه ناشناخته: {', '.join(unknown)} (موجود: {', '.join(system.variants)})", file=out)
            return 2

    try:
        pause = _news_pause(args, settings, start, end)
    except (ValueError, OSError, UnicodeDecodeError) as exc:
        print(f"آرگومان نامعتبر: {exc}", file=out)
        return 2
    cache = OhlcvCache(settings.data_dir)
    try:
        loaded = load_inputs(system, {k: (v[0] if len(v) == 1 else v) for k, v in sources.items()})
        frames = load_frames(cache, symbol, system.timeframes, start, end)
        results = [run_system_backtest(system, symbol, start, end, inputs=loaded, variant=v, cache=cache,
                                       frames=frames, news_pause=pause) for v in variants]
    except SystemRunError as exc:
        print("اجرا انجام نشد:", file=out)
        for message in exc.messages_fa:
            print(f"  - {message}", file=out)
        return 1

    stamp = pd.Timestamp.now(tz="UTC").strftime("%Y%m%dT%H%M%SZ")
    digest = hashlib.sha256(json.dumps([r.identity() for r in results], sort_keys=True, default=str)
                            .encode("utf-8")).hexdigest()[:8]
    run_id = f"{stamp}_{digest}"
    out_dir = Path(args.out) if args.out else settings.data_dir / "systems" / system.name / "runs" / run_id
    inputs_dir = out_dir / "inputs"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    copied: dict[str, list[dict[str, str]]] = {}
    for name, info in loaded.items():
        files = info.files or ({"source": info.source, "sha256": info.sha256},)
        for k, f in enumerate(files, start=1):
            src = Path(f["source"])
            if not src.is_file():
                continue
            stem = name if len(files) == 1 else f"{name}_{k}"
            dst = inputs_dir / f"{stem}{src.suffix or '.dat'}"
            shutil.copyfile(src, dst)
            copied.setdefault(name, []).append({"file": dst.name, "sha256": f["sha256"], "original": str(src)})
    (inputs_dir / "inputs.json").write_text(json.dumps(copied, ensure_ascii=False, indent=2), encoding="utf-8")
    paths = write_outputs(results, out_dir, run_id=run_id,
                          extra_identity={"command": ["run_system", *(argv if argv is not None else sys.argv[1:])]})

    print(f"system={system.name} v{system.version} symbol={symbol} {start:%Y-%m-%d %H:%M} .. {end:%Y-%m-%d %H:%M} UTC "
          f"run_id={run_id}", file=out)
    header = (f"{'variant':<11}{'strat':<7}{'trades':>7}{'win%':>8}{'net$':>10}{'ret%':>8}{'PF':>7}{'avgR':>8}"
              f"{'maxDD$':>9}{'DD%':>7}{'amb':>5}{'stop':>5}")
    print(header, file=out)
    print("-" * len(header), file=out)
    for row in stats_table(results):
        print(f"{row['variant']:<11}{row['strategy']:<7}{row['trades']:>7}{_fmt(row['win_rate_pct'], 1):>8}"
              f"{_fmt(row['net_pnl_usd']):>10}{_fmt(row['return_pct']):>8}{_fmt(row['profit_factor']):>7}"
              f"{_fmt(row['avg_r'], 3):>8}{_fmt(row['max_drawdown_usd']):>9}{_fmt(row['max_drawdown_pct']):>7}"
              f"{row['ambiguous_candles']:>5}{row['stopped_days']:>5}", file=out)
    merged = results[0].merged_blocks if results else []
    print(f"merged blocks: {len(merged)}; report: {paths['report']}", file=out)
    print("هشدار: یک یا چند هفته داده نمونه کوچکی است و برای قضاوت نهایی کافی نیست.", file=out)
    return 0


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
