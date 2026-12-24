"""Weekly champion / challenger report of the price-blocks system (phase S.5), one command after every Friday.

Usage (from ``engine/``)::

    .venv\\Scripts\\python.exe -m alpha_engine.tools.weekly_report                 # last finished week, unseen test
    .venv\\Scripts\\python.exe -m alpha_engine.tools.weekly_report --week 2026-12-14 --search
    .venv\\Scripts\\python.exe -m alpha_engine.tools.weekly_report --week 2026-11-16 --seen --blocks <file.csv>
    .venv\\Scripts\\python.exe -m alpha_engine.tools.weekly_report --promote        # challenger -> champion
    .venv\\Scripts\\python.exe -m alpha_engine.tools.weekly_report --challenger "grid:step2|trail|sweep|cap0|nostop"

No MT5 connection: cached bars + the day block files (``data/systems/price_blocks/blocks/``) only. Extra section (P13): the AI news layer "with AI" vs
"without AI" over the week's live signals (:func:`alpha_engine.ai_news.measure.compare`; empty without reviews). Logic, rules and
the worked example: :mod:`alpha_engine.systems.weekly`. Outputs: ``<data_dir>/systems/price_blocks/weekly/<label>_
<monday>/report.html`` + ``report.json``; the ledger is ``weekly/ledger.json``.

Exit codes: 0 = done, 1 = could not run (data / blocks / ledger), 2 = bad arguments, 3 = the week is already in
the ledger (use ``--dry-run`` to look at it again without changing anything).
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

import pandas as pd

from ..ai_news import measure as ai_measure
from ..config import Settings, get_settings
from ..logging_setup import configure_logging, get_logger, is_dev_mode
from ..systems import weekly as W
from ..systems.runner import SystemRunError
from .run_system import _safe_out

logger = get_logger(__name__)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m alpha_engine.tools.weekly_report",
                                description="Weekly unseen-week report of the price-blocks candidates.")
    p.add_argument("--week", default=None, help="Monday of the week, YYYY-MM-DD (default: last finished week)")
    p.add_argument("--days", type=int, default=5, help="days from Monday, end exclusive (default 5 = Mon..Fri)")
    p.add_argument("--symbol", default="XAUUSD.x")
    p.add_argument("--blocks", action="append", default=[], help="block file(s) instead of the day files")
    p.add_argument("--seen", action="store_true", help="the week was already used in a search: add it as seen")
    p.add_argument("--dry-run", action="store_true", help="report only, never change the ledger")
    p.add_argument("--search", action="store_true", help="after adding the week, run the S grid on all weeks")
    p.add_argument("--promote", action="store_true", help="make the challenger the champion (max one change a week)")
    p.add_argument("--challenger", default=None, help="set a new challenger (max one change a week)")
    p.add_argument("--slip", type=float, default=W.DEFAULT_SLIP, help="USD/oz on market entries (default 0.2)")
    p.add_argument("--workers", type=int, default=None, help="processes for --search (default cpu_count - 1)")
    p.add_argument("--out", default=None, help="output directory of the report")
    return p


def _now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC")


def run(argv: Sequence[str] | None = None, *, settings: Settings | None = None, out: TextIO | None = None,
        now: pd.Timestamp | None = None) -> int:
    out = _safe_out(out or sys.stdout)
    args = build_parser().parse_args(argv)
    settings = settings or get_settings()
    configure_logging(settings)
    now = now or _now()
    base = Path(settings.data_dir) / "systems" / "price_blocks"
    ledger_path = base / "weekly" / "ledger.json"

    if args.workers is not None and args.workers < 1:
        print("--workers باید دست‌کم ۱ باشد.", file=out)
        return 2
    if args.days < 1 or args.days > 7:
        print("--days باید بین ۱ و ۷ باشد.", file=out)
        return 2
    if args.promote and args.challenger:
        print("--promote و --challenger با هم نمی‌آیند؛ حداکثر یک تغییر در هفته.", file=out)
        return 2
    try:
        ledger = W.load_ledger(ledger_path, args.symbol)
    except (ValueError, OSError) as exc:
        print(f"دفتر هفته‌ها خوانده نشد: {exc}", file=out)
        return 1

    # role changes only: no backtest
    if args.promote or args.challenger:
        if args.dry_run:
            print("--dry-run با تغییر نقش معنا ندارد.", file=out)
            return 2
        try:
            label = W.change_role(ledger, kind="promote" if args.promote else "challenger",
                                  new=args.challenger or "", now=now)
        except ValueError as exc:
            print(str(exc), file=out)
            return 2
        W.save_ledger(ledger_path, ledger)
        roles = ledger["roles"]
        print(f"تغییر نقش برای {label} ثبت شد. قهرمان: {W._name(roles['champion'])} | رقیب: "
              f"{W._name(roles['challenger'])}", file=out)
        return 0

    try:
        week = W.week_of(args.week or W.last_finished_week(now), args.days)
    except (ValueError, TypeError) as exc:
        print(f"تاریخ هفته نامعتبر است: {exc}", file=out)
        return 2
    if not args.dry_run and week.end - pd.Timedelta(hours=2) > now and not args.seen:
        print(f"هفته {week.label} هنوز تمام نشده است ({week.end.date()})؛ برای نگاه موقت از --dry-run استفاده کنید.",
              file=out)
        return 2
    if W.ledger_week(ledger, week.start) is not None and not args.dry_run:
        print(f"هفته {week.label} ({week.start.date()}) قبلا در دفتر هست و دوباره «ندیده» حساب نمی‌شود. "
              "برای دیدن دوباره: --dry-run", file=out)
        return 3

    if args.blocks:
        files = [Path(b) for b in args.blocks]
        missing_days: list[str] = []
        absent = [str(f) for f in files if not f.is_file()]
        if absent:
            print("فایل بلوک پیدا نشد: " + "، ".join(absent), file=out)
            return 1
    else:
        files, missing_days = W.find_block_files(base / "blocks", week)
    if not files:
        print(f"برای هفته {week.label} هیچ فایل بلوکی در {base / 'blocks'} نیست.", file=out)
        return 1

    job = W.Job(symbol=args.symbol, weeks=(week,), block_files={week.label: tuple(str(f) for f in files)},
                data_dir=str(settings.data_dir), slip=args.slip)
    cids = list(dict.fromkeys([ledger["roles"]["champion"], ledger["roles"]["challenger"], *W.NAMED]))
    t0 = time.perf_counter()
    try:
        prepared = W.prepare(job)
        rows = W.run_candidates(cids, job=job, prepared=prepared)
    except SystemRunError as exc:
        print("اجرا انجام نشد:\n  " + "\n  ".join(exc.messages_fa), file=out)
        return 1
    results = {cid: rows[cid]["weeks"][week.label] for cid in cids}
    kind = "dry" if args.dry_run else "seed" if args.seen else "unseen"
    if is_dev_mode():
        logger.debug("weekly %s kind=%s files=%d missing=%s in %.1fs", week.label, kind, len(files), missing_days,
                     time.perf_counter() - t0)

    if not args.dry_run:
        W.add_week(ledger, week, files, kind=kind, unseen=results if kind == "unseen" else None, now=now)
        W.save_ledger(ledger_path, ledger)

    report: dict = {"week": {"label": week.label, "start": str(week.start.date()), "end": str(week.end.date())},
                    "kind": kind, "symbol": args.symbol, "slip": args.slip, "params": W.BASE_PARAMS,
                    "blocks": [str(f) for f in files], "missing_days": missing_days, "roles": dict(ledger["roles"]),
                    "results": results, "duel": W.duel(ledger), "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}

    if args.search:
        weeks = W.ledger_weeks(ledger) if not args.dry_run else [*W.ledger_weeks(ledger), (week, tuple(map(str, files)))]
        weeks = sorted({w.start: (w, f) for w, f in weeks}.values(), key=lambda x: x[0].start)
        sjob = W.Job(symbol=args.symbol, weeks=tuple(w for w, _ in weeks), block_files={w.label: f for w, f in weeks},
                     data_dir=str(settings.data_dir), slip=args.slip)
        grid = [c.cid for c in W.grid_candidates()]
        workers = args.workers or max(1, min(6, (os.cpu_count() or 2) - 1))
        print(f"جست‌وجو: {len(grid)} ترکیب × {len(weeks)} هفته با {workers} پروسس ...", file=out)
        try:
            srows = W.run_candidates(grid, job=sjob, workers=workers)
        except SystemRunError as exc:
            print("جست‌وجو انجام نشد:\n  " + "\n  ".join(exc.messages_fa), file=out)
            return 1
        report["search"] = W.search(srows, [w.label for w, _ in weeks], W.SearchCriteria(),
                                    ledger["roles"]["champion"])

    try:  # P13: the AI news layer on the same week's LIVE signals (forward test + shadow)
        report["ai_news"] = ai_measure.compare(settings.data_dir, "price_blocks", week.start.date(),
                                               (week.end - pd.Timedelta(days=1)).date())
    except (OSError, ValueError) as exc:
        report["ai_news"] = {"error": type(exc).__name__}

    out_dir = Path(args.out) if args.out else base / "weekly" / f"{week.label}_{week.start.date()}"
    W.write_report(out_dir, report)

    print(f"هفته {week.label} ({week.start.date()} تا {week.end.date()}), نوع: {kind}", file=out)
    if missing_days:
        print("  روزهای بدون بلوک: " + "، ".join(missing_days), file=out)
    for cid, m in results.items():
        if "error" in m:
            print(f"  {W._name(cid)}: خطا {m['error']}", file=out)
        else:
            print(f"  {W._name(cid):<28} سود {m['net']:>9.2f}  افت {m['max_dd']:>8.2f}  امتیاز {m['score']:>7.3f}  "
                  f"سیگنال {m['signals']}", file=out)
    d = report["duel"]
    print("  پیشنهاد: " + ("رقیب را قهرمان کنید (--promote)." if d["recommend_swap"] else "قهرمان می‌ماند."), file=out)
    if report.get("search"):
        s = report["search"]
        print(f"  جست‌وجو: جمع هفته‌های کنار {s['lowo_total']:.2f}؛ رقیب پیشنهادی: "
              f"{W._name(s['proposal']) if s['proposal'] else 'ندارد'}", file=out)
    if "total" in report.get("ai_news", {}):
        for line in ai_measure.lines_fa(report["ai_news"]):
            print("  " + line, file=out)
    print(f"گزارش: {out_dir / 'report.html'}", file=out)
    return 0


def main() -> None:  # pragma: no cover - thin wrapper
    raise SystemExit(run())


if __name__ == "__main__":  # pragma: no cover
    main()
