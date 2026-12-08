"""Grid optimisation of an order-based trading system over several separate weeks (pure logic + file outputs).

The CLI is :mod:`alpha_engine.tools.optimize_system`; everything testable lives here.

What is run
-----------
Every grid combination (and a few named reference variants) is backtested with
:func:`~alpha_engine.systems.runner.run_system_backtest` -- the very same code path as ``run_system`` -- once
PER WEEK: each ``--week START:END`` is its own run ``[START, END)`` that starts flat with the initial balance
(1000 by default). Positions open at a week end are closed at the last bar (``END_OF_DATA``), as in any run.

Metrics per combination x week (closed trades, :func:`~alpha_engine.systems.report.trade_stats`): trades, wins,
win %, net USD, profit factor, max drawdown USD and % of the initial balance, return %. Totals: sum of trades and
net, worst (= minimum) weekly net, worst weekly drawdown %.

Selection rule (:func:`select`)
-------------------------------
1. eligible = net > 0 in EVERY week, total trades >= ``min_total_trades`` (20), max drawdown % < ``max_dd_pct``
   (8 %) in every week;
2. rank the eligible rows by the minimum weekly net (descending), tie-break the combined net (descending), then
   the combo id (deterministic);
3. stability: the one-step neighbours of a combination change ONE grid axis by one step -- ordered axes
   (numbers, the daily-loss guard) to the adjacent value, categorical axes (strategies, session filter) to every
   other value. If the median of the neighbours' minimum weekly net is not > 0, the combination is "sharp" and
   cannot be the pick (it stays in the top-10 list, flagged);
4. pick = the best-ranked eligible, non-sharp row (``None`` if there is none);
5. cross-validation: for each week W, the best combination BY W ALONE (highest net in W among the rows with
   max drawdown % < ``max_dd_pct`` and at least ``ceil(min_total_trades / weeks)`` trades in W) is reported with
   its result in every other week -- an honest out-of-sample check of "picking on one week".

Worked example (two weeks): combo X nets +12.0 / +4.0 with 14 + 9 = 23 trades and drawdowns 3.1 % / 2.2 %
-> eligible, min weekly net 4.0. Combo Y nets +30.0 / -1.0 -> not eligible (week 2 negative) even though its
combined net (29.0) is higher. X's neighbours have min weekly nets [-2.0, 1.5, 3.0] -> median 1.5 > 0 -> stable.
With [-2.0, -0.5, 3.0] the median is -0.5 -> X is "sharp" and the next stable eligible row is the pick.
"""

from __future__ import annotations

import csv
import hashlib
import html
import json
import math
import multiprocessing as mp
import os
import statistics
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from ..data.cache import OhlcvCache
from ..data.schema import Timeframe, iso_z
from ..data.symbols import SymbolSpec
from ..logging_setup import get_logger, is_dev_mode
from .base import LoadedInput, TradingSystem
from .report import iso_week, trade_stats
from .runner import (
    SystemRunError,
    check_coverage,
    data_fingerprint,
    load_frames,
    load_inputs,
    run_system_backtest,
    utc,
)

logger = get_logger(__name__)

EPS = 1e-9


# ------------------------------------------------------------------------------------------------ grid

@dataclass(frozen=True)
class GridAxis:
    """One dimension of the grid: ``values`` are ``(label, param overrides)`` in grid order."""

    name: str
    values: tuple[tuple[str, Mapping[str, Any]], ...]
    ordered: bool = True  # ordered: neighbours are the adjacent values; categorical: every other value

    @property
    def labels(self) -> tuple[str, ...]:
        return tuple(label for label, _ in self.values)

    def neighbours(self, index: int) -> list[int]:
        if self.ordered:
            return [k for k in (index - 1, index + 1) if 0 <= k < len(self.values)]
        return [k for k in range(len(self.values)) if k != index]


@dataclass(frozen=True)
class Combo:
    combo_id: str
    kind: str  # "grid" | "reference"
    variant: str
    overrides: Mapping[str, Any]
    coords: tuple[int, ...] = ()
    labels: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Grid:
    name: str
    title_fa: str
    variant: str  # base variant the overrides are applied to
    fixed: Mapping[str, Any]
    axes: tuple[GridAxis, ...]
    references: tuple[tuple[str, str, Mapping[str, Any]], ...] = ()  # (combo id, variant, overrides)

    @property
    def size(self) -> int:
        return math.prod(len(a.values) for a in self.axes)

    def combos(self) -> list[Combo]:
        out: list[Combo] = []

        def walk(depth: int, coords: tuple[int, ...]) -> None:
            if depth == len(self.axes):
                overrides: dict[str, Any] = dict(self.fixed)
                labels: dict[str, str] = {}
                for axis, k in zip(self.axes, coords, strict=True):
                    label, values = axis.values[k]
                    overrides.update(values)
                    labels[axis.name] = label
                cid = "_".join(f"{axis.name}={labels[axis.name]}" for axis in self.axes)
                out.append(Combo(combo_id=cid, kind="grid", variant=self.variant, overrides=overrides, coords=coords,
                                 labels=labels))
                return
            for k in range(len(self.axes[depth].values)):
                walk(depth + 1, (*coords, k))

        walk(0, ())
        for cid, variant, overrides in self.references:
            out.append(Combo(combo_id=cid, kind="reference", variant=variant, overrides=dict(overrides)))
        return out

    def neighbour_ids(self, combo: Combo, by_coords: Mapping[tuple[int, ...], str]) -> list[str]:
        out: list[str] = []
        for d, axis in enumerate(self.axes):
            for k in axis.neighbours(combo.coords[d]):
                coords = (*combo.coords[:d], k, *combo.coords[d + 1:])
                if coords in by_coords:
                    out.append(by_coords[coords])
        return out

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "title_fa": self.title_fa, "variant": self.variant, "fixed": dict(self.fixed),
                "axes": [{"name": a.name, "ordered": a.ordered,
                          "values": [{"label": label, "overrides": dict(v)} for label, v in a.values]}
                         for a in self.axes],
                "references": [{"combo_id": c, "variant": v, "overrides": dict(o)} for c, v, o in self.references],
                "size": self.size}


def _guard(label: str, consecutive: int | None, daily: int | None) -> tuple[str, dict[str, Any]]:
    if consecutive is None or daily is None:
        return label, {"daily_loss_limit": False}
    return label, {"daily_loss_limit": True, "max_consecutive_losses": consecutive, "max_daily_losses": daily}


GRID_V2 = Grid(
    name="v2",
    title_fa="ورود تاییدی V2: فاصله تایید، بافر حد ضرر، R، محافظ روزانه، استراتژی‌ها، سشن",
    variant="Base",
    fixed={"entry_mode": "confirm"},
    axes=(
        GridAxis("confirm_distance", tuple((f"{v:g}", {"confirm_distance": v}) for v in (0.5, 1.0, 2.0))),
        GridAxis("sl_buffer", tuple((f"{v:g}", {"sl_buffer": v}) for v in (1.0, 1.5, 2.5))),
        GridAxis("rr", tuple((f"{v:g}", {"rr": v}) for v in (1.5, 2.0, 3.0))),
        # (max consecutive losses, max daily losses): tighter -> looser -> off, so "one step" is meaningful
        GridAxis("guard", (_guard("1-2", 1, 2), _guard("2-3", 2, 3), _guard("3-4", 3, 4), _guard("off", None, None))),
        GridAxis("strategies", (("S1+S2", {"s1_enabled": True, "s2_enabled": True}),
                                ("S1", {"s1_enabled": True, "s2_enabled": False})), ordered=False),
        GridAxis("session", tuple((v, {"session_filter": v}) for v in ("all", "asia", "no_ny")), ordered=False),
    ),
    references=(("ref:E", "E", {}), ("ref:V2-E", "V2-E", {})),
)

GRIDS: dict[str, Grid] = {GRID_V2.name: GRID_V2}


# --------------------------------------------------------------------------------------------- weeks

@dataclass(frozen=True)
class Week:
    label: str
    start: pd.Timestamp
    end: pd.Timestamp  # exclusive


def parse_week(text: str) -> Week:
    """``START:END`` (dates ``YYYY-MM-DD``, UTC 00:00, END exclusive) -> :class:`Week` labelled by its ISO week.

    Example: ``2026-11-23:2026-11-28`` -> ``W48`` = [2026-11-23 00:00, 2026-11-28 00:00) UTC (Mon..Fri)."""
    head, sep, tail = text.strip().partition(":")
    if not sep or len(head.strip()) != 10 or len(tail.strip()) != 10:
        raise ValueError(f"بازه هفته باید به شکل START:END با تاریخ باشد (مثلا 2026-11-23:2026-11-28): {text}")
    try:
        start, end = utc(head.strip()), utc(tail.strip())
    except (ValueError, TypeError):
        raise ValueError(f"تاریخ‌های بازه هفته قابل خواندن نیست: {text}") from None
    if end <= start:
        raise ValueError(f"پایان هفته باید بعد از شروع آن باشد: {text}")
    return Week(label=iso_week(start).split("-")[1], start=start, end=end)


def unique_week_labels(weeks: Sequence[Week]) -> list[Week]:
    seen: dict[str, int] = {}
    out: list[Week] = []
    for w in weeks:
        n = seen.get(w.label, 0)
        seen[w.label] = n + 1
        out.append(w if n == 0 else Week(label=f"{w.label}.{n + 1}", start=w.start, end=w.end))
    return out


# ------------------------------------------------------------------------------------------ evaluation

@dataclass
class Prepared:
    """Everything a worker needs, loaded ONCE: the system, parsed inputs, per-week frames and the symbol spec."""

    system: TradingSystem
    symbol: str
    inputs: dict[str, LoadedInput]
    weeks: list[Week]
    frames: dict[str, dict[Timeframe, pd.DataFrame]]  # week label -> frames of [start, end)
    symbol_spec: SymbolSpec | None = None


@dataclass(frozen=True)
class OptimizeJob:
    """Picklable description of the data a worker loads (multiprocessing on Windows = spawn)."""

    system_name: str
    symbol: str
    weeks: tuple[Week, ...]
    input_sources: Mapping[str, tuple[str, ...]]
    data_dir: str


def prepare(job: OptimizeJob) -> Prepared:
    from .registry import default_registry  # local: keep this module importable without side effects order issues

    system = default_registry.get(job.system_name)
    if not isinstance(system, TradingSystem):
        raise SystemRunError([f"{job.system_name} سیستم سفارش‌محور نیست."])
    sources = {k: (list(v) if len(v) > 1 else v[0]) for k, v in job.input_sources.items()}
    inputs = load_inputs(system, sources)
    cache = OhlcvCache(Path(job.data_dir))
    frames = {w.label: load_frames(cache, job.symbol, system.timeframes, w.start, w.end) for w in job.weeks}
    problems = [f"{w.label}: {m}" for w in job.weeks for m in check_coverage(frames[w.label], w.start, w.end)]
    if problems:
        raise SystemRunError(problems)
    spec_entry = cache.read_spec(job.symbol)
    return Prepared(system=system, symbol=job.symbol, inputs=inputs, weeks=list(job.weeks), frames=frames,
                    symbol_spec=spec_entry[0] if spec_entry else None)


def week_metrics(trades: Sequence[Any], initial_balance: float) -> dict[str, Any]:
    s = trade_stats(trades, initial_balance)
    return {"trades": s["trades"], "wins": s["wins"], "win_pct": s["win_rate_pct"], "net": s["net_pnl_usd"],
            "pf": s["profit_factor"], "max_dd": s["max_drawdown_usd"], "max_dd_pct": s["max_drawdown_pct"],
            "return_pct": s["return_pct"]}


WEEK_FIELDS = ("trades", "wins", "win_pct", "net", "pf", "max_dd", "max_dd_pct", "return_pct")


def evaluate(prepared: Prepared, combo: Combo) -> dict[str, Any]:
    """Backtest ``combo`` on every week; return one flat row (see :data:`WEEK_FIELDS`)."""
    row: dict[str, Any] = {"combo_id": combo.combo_id, "kind": combo.kind, "variant": combo.variant,
                           **{f"axis_{k}": v for k, v in combo.labels.items()}}
    weekly: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for week in prepared.weeks:
        try:
            result = run_system_backtest(prepared.system, prepared.symbol, week.start, week.end,
                                         inputs=prepared.inputs, variant=combo.variant, params=dict(combo.overrides),
                                         frames=prepared.frames[week.label], symbol_spec=prepared.symbol_spec)
        except SystemRunError as exc:
            errors.extend(f"{week.label}: {m}" for m in exc.messages_fa)
            continue
        weekly[week.label] = week_metrics(result.trades, result.initial_balance)
        row.setdefault("params_hash", result.params_hash)
    if errors:
        row["error"] = " | ".join(errors)
    for week in prepared.weeks:
        m = weekly.get(week.label)
        for key in WEEK_FIELDS:
            row[f"{week.label}_{key}"] = None if m is None else m[key]
    complete = len(weekly) == len(prepared.weeks)
    nets = [weekly[w.label]["net"] for w in prepared.weeks if w.label in weekly]
    dds = [weekly[w.label]["max_dd_pct"] for w in prepared.weeks if w.label in weekly]
    row["total_trades"] = sum(weekly[w]["trades"] for w in weekly)
    row["total_net"] = math.fsum(nets) if nets else None
    row["min_week_net"] = min(nets) if complete and nets else None
    row["max_week_dd_pct"] = max((d for d in dds if d is not None), default=None) if complete else None
    if is_dev_mode():
        logger.debug("optimize %s: trades=%s nets=%s dd%%=%s%s", combo.combo_id, row["total_trades"], nets, dds,
                     f" errors={errors}" if errors else "")
    return row


# Worker-process globals (spawn): the job is loaded once per worker by the pool initializer.
_WORKER: dict[str, Any] = {}


def _init_worker(job: OptimizeJob) -> None:
    from ..config import get_settings
    from ..logging_setup import configure_logging

    configure_logging(get_settings())  # a spawned worker reads DEV_MODE like the parent
    _WORKER["prepared"] = prepare(job)


def _eval_in_worker(combo: Combo) -> dict[str, Any]:
    return evaluate(_WORKER["prepared"], combo)


def default_workers() -> int:
    return max(1, (os.cpu_count() or 2) - 1)


def run_grid(combos: Sequence[Combo], *, job: OptimizeJob | None = None, prepared: Prepared | None = None,
             workers: int = 1, progress: Callable[[int, int], None] | None = None) -> list[dict[str, Any]]:
    """Evaluate every combo (in-process with ``workers <= 1``, else a process pool). Rows keep the combo order."""
    total = len(combos)
    order = {c.combo_id: k for k, c in enumerate(combos)}
    rows: list[dict[str, Any]] = []
    if workers <= 1 or total <= 1:
        if prepared is None:
            if job is None:
                raise ValueError("run_grid needs a job or prepared data")
            prepared = prepare(job)
        for k, combo in enumerate(combos, start=1):
            rows.append(evaluate(prepared, combo))
            if progress:
                progress(k, total)
        return rows
    if job is None:
        raise ValueError("parallel run_grid needs a picklable job")
    chunksize = max(1, min(16, total // (workers * 8) or 1))
    ctx = mp.get_context("spawn")
    with ctx.Pool(processes=workers, initializer=_init_worker, initargs=(job,)) as pool:
        for k, row in enumerate(pool.imap_unordered(_eval_in_worker, combos, chunksize=chunksize), start=1):
            rows.append(row)
            if progress:
                progress(k, total)
    rows.sort(key=lambda r: order[r["combo_id"]])
    return rows


# ------------------------------------------------------------------------------------------- selection

@dataclass(frozen=True)
class Criteria:
    min_total_trades: int = 20
    max_dd_pct: float = 8.0  # strict: every week's max drawdown % must be < this
    all_weeks_positive: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {"min_total_trades": self.min_total_trades, "max_dd_pct_lt": self.max_dd_pct,
                "all_weeks_positive": self.all_weeks_positive,
                "rank": "min weekly net desc, then combined net desc, then combo id",
                "stability": "median of one-step neighbours' min weekly net must be > 0 (else 'sharp', not picked)",
                "cross_validation": "best by one week alone (dd% < max, >= ceil(min_total_trades/weeks) trades), "
                                    "evaluated on the other weeks"}


def is_eligible(row: Mapping[str, Any], weeks: Sequence[str], criteria: Criteria) -> bool:
    if row.get("error") or row.get("min_week_net") is None:
        return False
    for w in weeks:
        net, dd = row.get(f"{w}_net"), row.get(f"{w}_max_dd_pct")
        if net is None or dd is None:
            return False
        if criteria.all_weeks_positive and not net > EPS:
            return False
        if not dd < criteria.max_dd_pct - EPS:
            return False
    return int(row.get("total_trades") or 0) >= criteria.min_total_trades


def _rank_key(row: Mapping[str, Any]) -> tuple[float, float, str]:
    return (-float(row["min_week_net"]), -float(row["total_net"]), str(row["combo_id"]))


def select(rows: Sequence[dict[str, Any]], grid: Grid, weeks: Sequence[str], combos: Sequence[Combo] | None = None,
           criteria: Criteria | None = None, top_n: int = 10) -> dict[str, Any]:
    """Apply the selection rule (module docstring). Annotates ``rows`` in place (eligible, sharp, rank, ...)."""
    criteria = criteria or Criteria()
    combos = list(combos) if combos is not None else grid.combos()
    by_id = {r["combo_id"]: r for r in rows}
    grid_combos = [c for c in combos if c.kind == "grid" and c.combo_id in by_id]
    by_coords = {c.coords: c.combo_id for c in grid_combos}
    for row in rows:
        row["eligible"] = row.get("kind") == "grid" and is_eligible(row, weeks, criteria)
        row["sharp"] = None
        row["neighbour_median_min_net"] = None
        row["neighbours"] = None
        row["rank"] = None
    for combo in grid_combos:
        row = by_id[combo.combo_id]
        ids = grid.neighbour_ids(combo, by_coords)
        values = [by_id[i]["min_week_net"] for i in ids if by_id[i].get("min_week_net") is not None]
        median = statistics.median(values) if values else None
        row["neighbours"] = len(ids)
        row["neighbour_median_min_net"] = median
        row["sharp"] = median is None or not median > EPS
    ranked = sorted((r for r in rows if r["eligible"]), key=_rank_key)
    for k, row in enumerate(ranked, start=1):
        row["rank"] = k
    pick = next((r for r in ranked if not r["sharp"]), None)
    combo_by_id = {c.combo_id: c for c in combos}

    def brief(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        combo = combo_by_id.get(row["combo_id"])
        return {**{k: v for k, v in row.items()},
                "overrides": dict(combo.overrides) if combo else None,
                "base_variant": combo.variant if combo else None}

    # cross-validation: best by one week alone, evaluated on the others
    per_week_min = math.ceil(criteria.min_total_trades / max(len(weeks), 1))
    cross: list[dict[str, Any]] = []
    for w in weeks:
        candidates = [r for r in rows if r.get("kind") == "grid" and r.get(f"{w}_net") is not None
                      and r.get(f"{w}_max_dd_pct") is not None and r[f"{w}_max_dd_pct"] < criteria.max_dd_pct - EPS
                      and int(r.get(f"{w}_trades") or 0) >= per_week_min]
        if not candidates:
            cross.append({"selected_on": w, "combo_id": None, "note_fa": "هیچ ترکیبی شرط این هفته را نداشت."})
            continue
        best = min(candidates, key=lambda r: (-float(r[f"{w}_net"]), -int(r[f"{w}_trades"]), str(r["combo_id"])))
        cross.append({
            "selected_on": w, "combo_id": best["combo_id"], "in_sample_net": best[f"{w}_net"],
            "in_sample_trades": best[f"{w}_trades"],
            "out_of_sample": {o: {"net": best.get(f"{o}_net"), "trades": best.get(f"{o}_trades"),
                                  "win_pct": best.get(f"{o}_win_pct"), "max_dd_pct": best.get(f"{o}_max_dd_pct")}
                              for o in weeks if o != w},
            "eligible_overall": bool(best["eligible"]), "rank_overall": best["rank"],
        })
    references = [brief(r) for r in rows if r.get("kind") == "reference"]
    if is_dev_mode():
        logger.debug("optimize selection: %d rows, %d eligible, %d sharp among eligible, pick=%s", len(rows),
                     len(ranked), sum(1 for r in ranked if r["sharp"]), pick["combo_id"] if pick else None)
    return {
        "criteria": criteria.to_dict(), "weeks": list(weeks),
        "counts": {"rows": len(rows), "grid": len(grid_combos), "eligible": len(ranked),
                   "eligible_sharp": sum(1 for r in ranked if r["sharp"]),
                   "errors": sum(1 for r in rows if r.get("error"))},
        "top": [brief(r) for r in ranked[:top_n]],
        "pick": brief(pick),
        "pick_reason_fa": None if pick else (
            "هیچ ترکیبی همه شرط‌ها را نداشت." if not ranked else
            "همه ترکیب‌های واجد شرایط «تیز» بودند (میانه همسایه‌ها مثبت نبود)."),
        "cross_validation": cross,
        "references": references,
    }


def live_preset_params(system: TradingSystem, combo: Combo) -> dict[str, Any]:
    """The pick as a ready-to-paste variant dict: the resolved params that differ from the system defaults."""
    resolved, errors = system.resolve_params(combo.variant, dict(combo.overrides))
    if errors:
        raise ValueError(errors)
    defaults, _ = system.resolve_params("Base")
    return {k: v for k, v in resolved.items() if defaults.get(k) != v}


# --------------------------------------------------------------------------------------------- outputs

def _csv_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, float):
        return f"{value:.6f}".rstrip("0").rstrip(".") if math.isfinite(value) else str(value)
    return value


def grid_columns(grid: Grid, weeks: Sequence[str]) -> list[str]:
    cols = ["combo_id", "kind", "variant", *[f"axis_{a.name}" for a in grid.axes]]
    for w in weeks:
        cols += [f"{w}_{k}" for k in WEEK_FIELDS]
    cols += ["total_trades", "total_net", "min_week_net", "max_week_dd_pct", "eligible", "rank", "sharp",
             "neighbours", "neighbour_median_min_net", "params_hash", "error"]
    return cols


def write_grid_csv(path: Path, rows: Iterable[Mapping[str, Any]], columns: Sequence[str]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(columns), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({c: _csv_value(row.get(c)) for c in columns})


def _num(value: Any, digits: int = 2) -> str:
    if value is None or value == "":
        return "-"
    if isinstance(value, bool):
        return "بله" if value else "خیر"
    if isinstance(value, float):
        return f"{value:,.{digits}f}"
    return html.escape(str(value))


def summary_html(selection: Mapping[str, Any], provenance: Mapping[str, Any]) -> str:
    weeks = list(selection["weeks"])
    head_weeks = "".join(f"<th>{html.escape(w)} معامله</th><th>{html.escape(w)} برد٪</th><th>{html.escape(w)} خالص$</th>"
                         f"<th>{html.escape(w)} PF</th><th>{html.escape(w)} افت٪</th>" for w in weeks)

    def row_html(r: Mapping[str, Any], mark: str = "") -> str:
        cells = "".join(f"<td>{_num(r.get(f'{w}_trades'), 0)}</td><td>{_num(r.get(f'{w}_win_pct'), 1)}</td>"
                        f"<td class='n'>{_num(r.get(f'{w}_net'))}</td><td>{_num(r.get(f'{w}_pf'))}</td>"
                        f"<td>{_num(r.get(f'{w}_max_dd_pct'))}</td>" for w in weeks)
        sharp = "" if r.get("sharp") is None else ("تیز" if r["sharp"] else "پایدار")
        return (f"<tr class='{mark}'><td>{_num(r.get('rank'), 0)}</td><td dir='ltr'>{html.escape(str(r['combo_id']))}</td>"
                f"{cells}<td>{_num(r.get('total_trades'), 0)}</td><td class='n'>{_num(r.get('total_net'))}</td>"
                f"<td class='n'>{_num(r.get('min_week_net'))}</td><td>{sharp}</td>"
                f"<td>{_num(r.get('neighbour_median_min_net'))}</td></tr>")

    header = (f"<tr><th>رتبه</th><th>ترکیب</th>{head_weeks}<th>کل معامله</th><th>کل خالص$</th>"
              "<th>کمترین خالص هفته$</th><th>پایداری</th><th>میانه همسایه‌ها$</th></tr>")
    pick = selection.get("pick")
    pick_id = pick["combo_id"] if pick else None
    top_rows = "".join(row_html(r, "pick" if r["combo_id"] == pick_id else "") for r in selection.get("top", []))
    ref_rows = "".join(row_html(r) for r in selection.get("references", []))
    cv_rows = ""
    for cv in selection.get("cross_validation", []):
        if not cv.get("combo_id"):
            cv_rows += f"<tr><td>{html.escape(cv['selected_on'])}</td><td colspan='3'>{html.escape(cv['note_fa'])}</td></tr>"
            continue
        oos = "؛ ".join(f"{html.escape(o)}: {_num(v['net'])}$ ({_num(v['trades'], 0)} معامله)"
                       for o, v in cv["out_of_sample"].items())
        cv_rows += (f"<tr><td>{html.escape(cv['selected_on'])}</td><td dir='ltr'>{html.escape(cv['combo_id'])}</td>"
                    f"<td class='n'>{_num(cv['in_sample_net'])}</td><td>{oos}</td></tr>")
    c = selection["counts"]
    crit = selection["criteria"]
    if pick:
        pick_html = (f"<p><b>انتخاب:</b> <span dir='ltr'>{html.escape(pick['combo_id'])}</span> — کمترین خالص هفته "
                     f"{_num(pick['min_week_net'])}$، کل {_num(pick['total_net'])}$ با {_num(pick['total_trades'], 0)} معامله.</p>"
                     f"<p>پارامترهای پیشنهادی برای پریست لایو: <code dir='ltr'>"
                     f"{html.escape(json.dumps(provenance.get('pick_live_preset_params') or {}, ensure_ascii=False))}</code></p>")
    else:
        pick_html = f"<p><b>انتخابی نشد:</b> {html.escape(selection.get('pick_reason_fa') or '')}</p>"
    weeks_desc = "، ".join(f"{html.escape(w['label'])}: {html.escape(w['start_utc'])} تا {html.escape(w['end_utc'])}"
                          for w in provenance.get("weeks", []))
    return f"""<!doctype html>
<html lang="fa" dir="rtl"><head><meta charset="utf-8"><title>بهینه‌سازی {html.escape(str(provenance.get('system')))}</title>
<style>
body{{font-family:Tahoma,Vazirmatn,sans-serif;margin:24px;color:#222}} table{{border-collapse:collapse;margin:12px 0;font-size:13px}}
th,td{{border:1px solid #ccc;padding:4px 8px;text-align:center}} th{{background:#f2f2f2}} tr.pick{{background:#e6f4ea;font-weight:bold}}
td.n{{direction:ltr}} code{{background:#f6f6f6;padding:2px 4px}} .warn{{color:#a33}}
</style></head><body>
<h1>بهینه‌سازی سیستم {html.escape(str(provenance.get('system')))} نسخه {html.escape(str(provenance.get('system_version')))}</h1>
<p>نماد {html.escape(str(provenance.get('symbol')))}، شبکه «{html.escape(str(provenance.get('grid')))}»، شناسه اجرا
<span dir="ltr">{html.escape(str(provenance.get('run_id')))}</span>. هفته‌ها (UTC، پایان باز): {weeks_desc}.</p>
<p>ترکیب‌ها: {c['grid']}، واجد شرایط: {c['eligible']} (تیز: {c['eligible_sharp']})، خطا: {c['errors']}.</p>
<p>شرط‌ها: خالص مثبت در همه هفته‌ها، دست‌کم {crit['min_total_trades']} معامله در کل، افت حداکثر هر هفته کمتر از
{crit['max_dd_pct_lt']}٪ موجودی اولیه. رتبه با کمترین خالص هفته و سپس خالص کل. ترکیبی که میانه کمترین خالص هفته
همسایه‌های یک‌قدمی‌اش مثبت نباشد «تیز» است و انتخاب نمی‌شود.</p>
{pick_html}
<h2>ده ترکیب برتر واجد شرایط</h2>
<table>{header}{top_rows or '<tr><td colspan="99">هیچ ترکیبی واجد شرایط نبود.</td></tr>'}</table>
<h2>نسخه‌های مرجع</h2>
<table>{header}{ref_rows}</table>
<h2>اعتبارسنجی متقابل (انتخاب روی یک هفته، سنجش روی بقیه)</h2>
<table><tr><th>انتخاب روی</th><th>ترکیب</th><th>خالص همان هفته$</th><th>نتیجه هفته‌های دیگر</th></tr>{cv_rows}</table>
<p class="warn">هشدار: دو هفته داده نمونه کوچکی است؛ با این همه ترکیب، بهترین نتیجه تا حدی شانسی است (خطر بیش‌برازش).
نتیجه اعتبارسنجی متقابل را جدی بگیرید.</p>
</body></html>
"""


def fingerprints(prepared: Prepared) -> dict[str, Any]:
    return {w.label: {"start_utc": iso_z(w.start), "end_utc": iso_z(w.end),
                      "data": {tf.value: data_fingerprint(prepared.frames[w.label][tf])
                               for tf in prepared.system.timeframes}}
            for w in prepared.weeks}


def run_id_for(payload: Mapping[str, Any]) -> str:
    stamp = pd.Timestamp.now(tz="UTC").strftime("%Y%m%dT%H%M%SZ")
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:8]
    return f"{stamp}_{digest}"


def write_outputs(out_dir: Path, rows: Sequence[Mapping[str, Any]], selection: Mapping[str, Any], grid: Grid,
                  provenance: Mapping[str, Any]) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    weeks = list(selection["weeks"])
    paths = {"grid": out_dir / "grid.csv", "selection": out_dir / "selection.json", "summary": out_dir / "summary.html"}
    write_grid_csv(paths["grid"], rows, grid_columns(grid, weeks))
    doc = {**provenance, "grid_definition": grid.describe(), **selection}
    paths["selection"].write_text(json.dumps(doc, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    paths["summary"].write_text(summary_html(selection, provenance), encoding="utf-8")
    return paths


__all__ = ["Combo", "Criteria", "GRIDS", "GRID_V2", "Grid", "GridAxis", "OptimizeJob", "Prepared", "WEEK_FIELDS", "Week",
           "default_workers", "evaluate", "fingerprints", "grid_columns", "is_eligible", "live_preset_params",
           "parse_week", "prepare", "run_grid", "run_id_for", "select", "summary_html", "unique_week_labels",
           "week_metrics", "write_outputs"]
