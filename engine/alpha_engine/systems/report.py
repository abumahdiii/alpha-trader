"""Statistics, breakdowns and file outputs (CSV + Persian HTML with an inline SVG equity chart).

Stats per variant x {S1, S2, total} (price-blocks document section "outputs"):

* trades, wins (net > 0), losses (net < 0), win rate % = wins / trades * 100;
* gross PnL (before spread and commission) and net PnL;
* average win / average loss (net), profit factor = sum of net wins / |sum of net losses| (``None`` without
  losses), expectancy = net PnL / trades;
* max consecutive losses, max drawdown in USD on the CLOSED-trade equity (starting at 0, exit order),
  worst day (UTC entry day with the lowest net PnL), max concurrently open trades (exact event order),
  ambiguous-candle count.

Worked example: net PnLs in exit order ``[6.66, -7.34, -7.34, 6.66]`` -> 4 trades, 2 wins, win rate 50 %,
net -1.36, PF 13.32 / 14.68 = 0.907, expectancy -0.34, max consecutive losses 2, equity 6.66, -0.68, -8.02,
-1.36 -> max drawdown 6.66 - (-8.02) = 14.68.

Breakdowns (by the ENTRY time, UTC): day, session (Asia 00-07, London 07-12, New York 12-21, other 21-24),
block (``ref``) and importance (``meta["importance"]``).
"""

from __future__ import annotations

import csv
import html
import json
import math
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

import pandas as pd

from ..data.schema import iso_z
from .orders import TradeRecord
from .runner import SystemRunResult

EPS = 1e-9
STRATEGY_KEYS = ("S1", "S2", "total")
TRADE_COLUMNS = ("trade_id", "variant", "strategy", "block_id", "direction", "entry_time", "entry_price", "sl", "tp",
                 "exit_time", "exit_price", "exit_reason", "pnl_usd", "ambiguous_candle")
EXTRA_COLUMNS = ("importance", "merged_block", "gross_pnl_usd", "spread_usd", "commission_usd", "volume", "gap_fill",
                 "spread_source", "placed_time", "activated_time", "session", "order_id")
STAT_COLUMNS = ("variant", "strategy", "trades", "wins", "losses", "win_rate_pct", "gross_pnl_usd", "net_pnl_usd",
                "avg_win_usd", "avg_loss_usd", "profit_factor", "expectancy_usd", "max_consecutive_losses",
                "max_drawdown_usd", "worst_day", "worst_day_pnl_usd", "max_concurrent", "ambiguous_candles")
SESSIONS = (("asia", "آسیا ۰۰–۰۷", 0, 7), ("london", "لندن ۰۷–۱۲", 7, 12), ("new_york", "نیویورک ۱۲–۲۱", 12, 21),
            ("other", "سایر ۲۱–۲۴", 21, 24))
COLOURS = ("#1f77b4", "#d62728", "#2ca02c", "#ff7f0e", "#9467bd", "#8c564b", "#e377c2", "#17becf", "#7f7f7f")
TIME_FMT = "%Y-%m-%d %H:%M"


def session_of(ts: pd.Timestamp) -> str:
    for key, _, lo, hi in SESSIONS:
        if lo <= ts.hour < hi:
            return key
    return "other"


def subset(trades: Sequence[TradeRecord], strategy: str) -> list[TradeRecord]:
    return list(trades) if strategy == "total" else [t for t in trades if t.tag == strategy]


def max_concurrent(trades: Iterable[TradeRecord]) -> int:
    events = sorted([(t.entry_seq, 1) for t in trades] + [(t.exit_seq, -1) for t in trades])
    level = best = 0
    for _, step in events:
        level += step
        best = max(best, level)
    return best


def trade_stats(trades: Sequence[TradeRecord]) -> dict[str, Any]:
    ordered = sorted(trades, key=lambda t: t.exit_seq)
    pnls = [t.net_pnl for t in ordered]
    wins = [p for p in pnls if p > EPS]
    losses = [p for p in pnls if p < -EPS]
    n = len(pnls)
    loss_sum = abs(math.fsum(losses))
    equity = peak = drawdown = 0.0
    streak = worst_streak = 0
    for p in pnls:
        equity += p
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
        streak = streak + 1 if p < -EPS else 0
        worst_streak = max(worst_streak, streak)
    by_day: dict[str, float] = {}
    for t in ordered:
        day = t.entry_time.strftime("%Y-%m-%d")
        by_day[day] = by_day.get(day, 0.0) + t.net_pnl
    worst_day = min(by_day.items(), key=lambda kv: (kv[1], kv[0])) if by_day else (None, None)
    return {
        "trades": n, "wins": len(wins), "losses": len(losses),
        "win_rate_pct": (len(wins) / n * 100.0) if n else None,
        "gross_pnl_usd": math.fsum(t.gross_pnl for t in ordered), "net_pnl_usd": math.fsum(pnls),
        "avg_win_usd": (math.fsum(wins) / len(wins)) if wins else None,
        "avg_loss_usd": (math.fsum(losses) / len(losses)) if losses else None,
        "profit_factor": (math.fsum(wins) / loss_sum) if loss_sum > 0 else None,
        "expectancy_usd": (math.fsum(pnls) / n) if n else None,
        "max_consecutive_losses": worst_streak, "max_drawdown_usd": drawdown,
        "worst_day": worst_day[0], "worst_day_pnl_usd": worst_day[1],
        "max_concurrent": max_concurrent(ordered),
        "ambiguous_candles": sum(1 for t in ordered if t.ambiguous),
    }


def stats_table(results: Sequence[SystemRunResult]) -> list[dict[str, Any]]:
    rows = []
    for r in results:
        for key in STRATEGY_KEYS:
            rows.append({"variant": r.variant, "strategy": key, **trade_stats(subset(r.trades, key))})
    return rows


def _group(trades: Sequence[TradeRecord], key: Callable[[TradeRecord], str]) -> dict[str, list[TradeRecord]]:
    out: dict[str, list[TradeRecord]] = {}
    for t in trades:
        out.setdefault(key(t), []).append(t)
    return dict(sorted(out.items()))


BREAKDOWNS: dict[str, Callable[[TradeRecord], str]] = {
    "day": lambda t: t.entry_time.strftime("%Y-%m-%d"),
    "session": lambda t: session_of(t.entry_time),
    "block": lambda t: t.ref,
    "importance": lambda t: str(t.meta.get("importance", "-")),
}


def breakdown_rows(results: Sequence[SystemRunResult], by: str) -> list[dict[str, Any]]:
    rows = []
    for r in results:
        for strategy in STRATEGY_KEYS:
            for key, group in _group(subset(r.trades, strategy), BREAKDOWNS[by]).items():
                wins = sum(1 for t in group if t.net_pnl > EPS)
                rows.append({"variant": r.variant, "strategy": strategy, by: key, "trades": len(group), "wins": wins,
                             "losses": sum(1 for t in group if t.net_pnl < -EPS),
                             "win_rate_pct": wins / len(group) * 100.0,
                             "net_pnl_usd": math.fsum(t.net_pnl for t in group)})
    return rows


# ----------------------------------------------------------------------------------------------- CSV

def _fmt(value: Any, digits: int = 2) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    if isinstance(value, pd.Timestamp):
        return value.strftime(TIME_FMT)
    return str(value)


def trade_rows(results: Sequence[SystemRunResult]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    n = 0
    for r in results:
        digits = int(r.costs.get("digits", 2))
        for t in sorted(r.trades, key=lambda x: x.entry_seq):
            n += 1
            rows.append({
                "trade_id": str(n), "variant": r.variant, "strategy": t.tag, "block_id": t.ref, "direction": t.side,
                "entry_time": _fmt(t.entry_time), "entry_price": _fmt(t.entry_price, digits),
                "sl": _fmt(t.sl, digits), "tp": _fmt(t.tp, digits), "exit_time": _fmt(t.exit_time),
                "exit_price": _fmt(t.exit_price, digits), "exit_reason": t.exit_reason, "pnl_usd": _fmt(t.net_pnl),
                "ambiguous_candle": _fmt(t.ambiguous),
                "importance": str(t.meta.get("importance", "")), "merged_block": _fmt(bool(t.meta.get("merged", False))),
                "gross_pnl_usd": _fmt(t.gross_pnl), "spread_usd": _fmt(t.spread_cost),
                "commission_usd": _fmt(t.commission), "volume": f"{t.volume:g}", "gap_fill": _fmt(t.gap_fill),
                "spread_source": t.spread_source, "placed_time": _fmt(t.placed_at),
                "activated_time": _fmt(t.activated_at), "session": session_of(t.entry_time), "order_id": t.order_id,
            })
    return rows


def _write_csv(path: Path, columns: Sequence[str], rows: Iterable[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(columns))
        writer.writeheader()
        for row in rows:
            writer.writerow({c: (row.get(c) if isinstance(row.get(c), str) else _fmt(row.get(c), 4 if c == "profit_factor" else 2))
                             for c in columns})


def write_outputs(results: Sequence[SystemRunResult], out_dir: Path, *, run_id: str,
                  extra_identity: dict[str, Any] | None = None) -> dict[str, Path]:
    """Write trades.csv, stats.csv, breakdown_*.csv, run.json and report.html into ``out_dir``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    paths["trades"] = out_dir / "trades.csv"
    _write_csv(paths["trades"], TRADE_COLUMNS + EXTRA_COLUMNS, trade_rows(results))
    paths["stats"] = out_dir / "stats.csv"
    _write_csv(paths["stats"], STAT_COLUMNS, stats_table(results))
    for by in BREAKDOWNS:
        paths[f"breakdown_{by}"] = out_dir / f"breakdown_{by}.csv"
        _write_csv(paths[f"breakdown_{by}"],
                   ("variant", "strategy", by, "trades", "wins", "losses", "win_rate_pct", "net_pnl_usd"),
                   breakdown_rows(results, by))
    run_info = {
        "run_id": run_id, **(extra_identity or {}),
        "results": [{**r.identity(), "trades": len(r.trades), "ambiguous_candles": r.ambiguous_count,
                     "max_concurrent": r.max_concurrent, "decision_bars": r.decision_bars, "fill_bars": r.fill_bars,
                     "fallback_fill_bars": r.fallback_fill_bars, "orders_placed": r.orders_placed,
                     "notes": r.notes, "assumptions_fa": r.assumptions_fa} for r in results],
    }
    paths["run"] = out_dir / "run.json"
    paths["run"].write_text(json.dumps(run_info, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    paths["report"] = out_dir / "report.html"
    paths["report"].write_text(render_html(results, run_id=run_id), encoding="utf-8")
    return paths


# ---------------------------------------------------------------------------------------------- HTML

def _num(value: Any, digits: int = 2) -> str:
    if value is None:
        return "–"
    if isinstance(value, float):
        return f"{value:,.{digits}f}"
    return html.escape(str(value))


def _cls(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return ' class="pos"' if value > EPS else ' class="neg"' if value < -EPS else ""
    return ""


def equity_svg(results: Sequence[SystemRunResult], width: int = 920, height: int = 380) -> str:
    """Closed-trade equity (cumulative net PnL at each exit) of every variant on one inline SVG chart."""
    if not results:
        return ""
    start, end = results[0].start, results[0].end
    series: list[tuple[str, list[tuple[pd.Timestamp, float]]]] = []
    for r in results:
        pts = [(start, 0.0)]
        eq = 0.0
        for t in sorted(r.trades, key=lambda x: x.exit_seq):
            eq += t.net_pnl
            pts.append((t.exit_time, eq))
        pts.append((end, eq))
        series.append((r.variant, pts))
    values = [v for _, pts in series for _, v in pts]
    lo, hi = min(values + [0.0]), max(values + [0.0])
    if hi - lo < 1e-6:
        lo, hi = lo - 1.0, hi + 1.0
    pad = (hi - lo) * 0.08
    lo, hi = lo - pad, hi + pad
    ml, mr, mt, mb = 60, 120, 20, 40
    pw, ph = width - ml - mr, height - mt - mb
    span = max((end - start).total_seconds(), 1.0)

    def x(ts: pd.Timestamp) -> float:
        return ml + pw * min(max((ts - start).total_seconds() / span, 0.0), 1.0)

    def y(v: float) -> float:
        return mt + ph * (hi - v) / (hi - lo)

    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" direction="ltr" '
             f'font-family="sans-serif" font-size="11">',
             f'<rect x="{ml}" y="{mt}" width="{pw}" height="{ph}" fill="#fff" stroke="#ccc"/>']
    for k in range(6):
        v = lo + (hi - lo) * k / 5
        parts.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{y(v):.1f}" y2="{y(v):.1f}" stroke="#eee"/>'
                     f'<text x="{ml - 6}" y="{y(v) + 4:.1f}" text-anchor="end">{v:.0f}</text>')
    parts.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{y(0):.1f}" y2="{y(0):.1f}" stroke="#888" stroke-dasharray="4 3"/>')
    for day in pd.date_range(start.normalize(), end, freq="D"):
        if start <= day <= end:
            parts.append(f'<line x1="{x(day):.1f}" x2="{x(day):.1f}" y1="{mt}" y2="{mt + ph}" stroke="#f0f0f0"/>'
                         f'<text x="{x(day):.1f}" y="{mt + ph + 16}" text-anchor="middle">{day:%m-%d}</text>')
    for i, (name, pts) in enumerate(series):
        colour = COLOURS[i % len(COLOURS)]
        path = []
        prev_v = 0.0
        for ts, v in pts:  # step line: equity only changes at exits
            path.append(f"{x(ts):.1f},{y(prev_v):.1f}")
            path.append(f"{x(ts):.1f},{y(v):.1f}")
            prev_v = v
        parts.append(f'<polyline fill="none" stroke="{colour}" stroke-width="1.8" points="{" ".join(path)}"/>')
        ly = mt + 14 + i * 18
        parts.append(f'<line x1="{ml + pw + 10}" x2="{ml + pw + 30}" y1="{ly - 4}" y2="{ly - 4}" stroke="{colour}" '
                     f'stroke-width="3"/><text x="{ml + pw + 36}" y="{ly}">{html.escape(name)} ({pts[-1][1]:.2f})</text>')
    parts.append("</svg>")
    return "".join(parts)


def _table(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> str:
    head = "".join(f"<th>{html.escape(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td{_cls(c)}>{_num(c)}</td>" for c in row) + "</tr>" for row in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _pivot(results: Sequence[SystemRunResult], by: str) -> str:
    keys: list[str] = sorted({BREAKDOWNS[by](t) for r in results for t in r.trades})
    if by == "session":
        keys = [s[0] for s in SESSIONS if s[0] in keys]
    labels = {s[0]: s[1] for s in SESSIONS}
    rows = []
    for key in keys:
        row: list[Any] = [labels.get(key, key) if by == "session" else key]
        for r in results:
            group = [t for t in r.trades if BREAKDOWNS[by](t) == key]
            row.append(f"{math.fsum(t.net_pnl for t in group):,.2f} ({len(group)})" if group else "–")
        rows.append(row)
    return _table([by] + [r.variant for r in results], rows)


def render_html(results: Sequence[SystemRunResult], *, run_id: str) -> str:
    first = results[0] if results else None
    stat_rows = []
    for row in stats_table(results):
        stat_rows.append([row["variant"], row["strategy"], row["trades"], row["wins"], row["losses"],
                          row["win_rate_pct"], row["gross_pnl_usd"], row["net_pnl_usd"], row["avg_win_usd"],
                          row["avg_loss_usd"], row["profit_factor"], row["expectancy_usd"],
                          row["max_consecutive_losses"], row["max_drawdown_usd"],
                          f"{row['worst_day'] or '–'} ({_num(row['worst_day_pnl_usd'])})", row["max_concurrent"],
                          row["ambiguous_candles"]])
    stats_html = _table(["نسخه", "استراتژی", "معاملات", "برد", "باخت", "درصد برد", "سود ناخالص", "سود خالص",
                         "میانگین سود", "میانگین ضرر", "PF", "امید ریاضی", "بیشترین ضرر پشت‌سرهم", "Max DD",
                         "بدترین روز", "بیشترین هم‌زمان", "کندل مبهم"], stat_rows)
    variants_html = _table(["نسخه", "توضیح", "پارامترها (hash)", "سفارش‌ها", "رد/حذف‌شده با قاعده"],
                           [[r.variant, r.variant_title_fa, r.params_hash[:12], r.orders_placed,
                             json.dumps(r.notes.get("skipped_orders", {}), ensure_ascii=False)] for r in results])
    assumptions: list[str] = []
    for r in results:
        for a in r.assumptions_fa:
            if a not in assumptions:
                assumptions.append(a)
    merged = first.merged_blocks if first else []
    merged_html = _table(["بلوک یکی‌شده", "روز", "upper", "lower", "اهمیت", "بلوک‌های اصلی"],
                         [[m["block_id"], m["day"], m["upper"], m["lower"], m["importance"],
                           "، ".join(f"{s['block_id']} ({s['lower']:.2f}–{s['upper']:.2f}, {s['importance']})"
                                    for s in m["sources"])] for m in merged]) if merged else "<p>هیچ بلوکی یکی نشد.</p>"
    prov_rows = []
    if first:
        for name, info in first.inputs.items():
            prov_rows.append([f"ورودی {name}", f"{info['source']} — sha256 {info['sha256']}"])
        for tf, info in first.data.items():
            prov_rows.append([f"داده {tf}", f"{info['rows']} کندل، {info['first_bar_utc']} تا {info['last_bar_utc']}، "
                                            f"کندل با اسپرد: {info['bars_with_spread']}، sha256 {info['sha256'][:16]}…"])
        prov_rows.append(["هزینه‌ها", json.dumps(first.costs, ensure_ascii=False)])
    title = f"{first.system_title_fa} ({first.system_name} v{first.system_version})" if first else "گزارش"
    period = f"{first.symbol} — {first.start:%Y-%m-%d %H:%M} تا {first.end:%Y-%m-%d %H:%M} UTC" if first else ""
    css = ("body{font-family:Tahoma,Vazirmatn,sans-serif;margin:24px;color:#222;background:#fafafa}"
           "table{border-collapse:collapse;margin:8px 0 20px;background:#fff;font-size:13px}"
           "th,td{border:1px solid #ddd;padding:4px 8px;text-align:center}th{background:#f0f0f0}"
           ".pos{color:#1a7f37}.neg{color:#c62828}.warn{background:#fff3cd;border:1px solid #e0c36c;padding:10px;"
           "border-radius:6px}h2{margin-top:28px}code{direction:ltr;unicode-bidi:embed}")
    return (
        f'<!DOCTYPE html><html lang="fa" dir="rtl"><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
        f"<style>{css}</style></head><body>"
        f"<h1>{html.escape(title)}</h1><p>{html.escape(period)} — شناسه اجرا: <code>{html.escape(run_id)}</code></p>"
        '<p class="warn">هشدار: یک هفته داده نمونه بسیار کوچکی است و نتیجه برای قضاوت نهایی درباره سیستم کافی نیست. '
        "این گزارش فقط شبیه‌سازی است و هیچ سفارشی ثبت نشده است.</p>"
        f"<h2>آمار هر نسخه (S1، S2 و مجموع)</h2>{stats_html}"
        f"<h2>نمودار موجودی (سود خالص تجمعی، همه نسخه‌ها)</h2>{equity_svg(results)}"
        f"<h2>نسخه‌ها</h2>{variants_html}"
        f"<h2>سود و زیان هر روز (تاریخ ورود، UTC)</h2>{_pivot(results, 'day')}"
        f"<h2>سود و زیان هر سشن (UTC)</h2>{_pivot(results, 'session')}"
        f"<h2>سود و زیان بر اساس اهمیت بلوک</h2>{_pivot(results, 'importance')}"
        f"<h2>سود و زیان هر بلوک</h2>{_pivot(results, 'block')}"
        f"<h2>بلوک‌های یکی‌شده</h2>{merged_html}"
        f"<h2>منشأ داده و هویت اجرا</h2>{_table(['مورد', 'مقدار'], prov_rows)}"
        "<h2>فرض‌ها و موارد مبهم</h2><ul>" + "".join(f"<li>{html.escape(a)}</li>" for a in assumptions) + "</ul>"
        f"<p>ساخته‌شده در {html.escape(iso_z(pd.Timestamp.now(tz='UTC')) or '')}</p></body></html>")


__all__ = ["STAT_COLUMNS", "TRADE_COLUMNS", "breakdown_rows", "equity_svg", "max_concurrent", "render_html",
           "session_of", "stats_table", "trade_rows", "trade_stats", "write_outputs"]
