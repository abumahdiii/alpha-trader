"""Weekly champion / challenger report of the price-blocks system (phase S.5, pure logic + file outputs).

The CLI is :mod:`alpha_engine.tools.weekly_report`; everything testable lives here.

The question it answers every Friday
------------------------------------
"How did each candidate do on a week that NO selection has seen yet?" The new week is first reported as an
unseen test, and only afterwards added to the ledger (``<data_dir>/systems/price_blocks/weekly/ledger.json``),
whose weeks are the data of the strategy search. A week already in the ledger is never reported as unseen again.

Fixed yardstick (S.1, decided before any search)
------------------------------------------------
Every candidate x week is its own run that starts flat with 1000 USD, risk 2 % per signal and an open-risk budget
of 10 %. A slippage of ``slip`` USD per ounce is deducted afterwards from MARKET entries only (confirmed entries,
first leg), as in the first search round; it does not feed back into the stop rules. Per run:

* ``net`` = sum of the trades' net P/L after the slippage;
* ``max_dd`` = deepest fall of the closed-trade equity from its running peak (the peak starts at 0);
* ``score`` = ``net / max(max_dd, 10)``;
* ``worst_day`` = the worst UTC day (by exit time).

Worked example: trades +30, -50, +40 (in exit order) -> equity 30, -20, 20 -> peak 30, deepest fall 50
-> net 20, max_dd 50, score 0.4.

Champion and challenger (S.5)
-----------------------------
The ledger holds two roles. The report RECOMMENDS a swap only when the challenger's net beat the champion's net in
the last TWO unseen weeks in a row; the swap itself is the user's call (``--promote``), and the ledger allows at
most ONE role change per week (``--promote`` or ``--challenger``).

Search (``--search``)
---------------------
After the week is added, the S grid (entry x exit x filter x daily cap x stop rule = 144 combinations) is run on
every ledger week. Eligible = at least ``min_signals`` signals, at least 60 % of the weeks positive and the worst day
above ``-daily_cap_pct`` of the balance. Ranked by the score over all weeks; a leave-one-week-out check (pick on the
other weeks, test on the left-out one) is reported next to it. The best eligible combination is only PROPOSED as the
next challenger, and only when the leave-one-week-out total is positive.
"""

from __future__ import annotations

import hashlib
import html
import itertools
import json
import math
import multiprocessing as mp
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from ..data.cache import OhlcvCache
from ..data.schema import Timeframe
from ..data.symbols import SymbolSpec
from ..logging_setup import get_logger, is_dev_mode
from .base import LoadedInput, TradingSystem
from .report import iso_week
from .runner import SystemRunError, check_coverage, load_frames, load_inputs, run_system_backtest, utc

logger = get_logger(__name__)

LEDGER_VERSION = 1
INITIAL_BALANCE = 1000.0
BASE_PARAMS: dict[str, Any] = {"initial_balance": INITIAL_BALANCE, "risk_pct": 2.0, "max_open_risk_pct": 10.0}
DEFAULT_SLIP = 0.2
DEFAULT_CONTRACT = 100.0  # XAUUSD: 100 oz per lot (used when the cache has no symbol spec)
SCORE_FLOOR = 10.0


# --------------------------------------------------------------------------------------------- candidates

@dataclass(frozen=True)
class Candidate:
    cid: str
    name_fa: str
    variant: str
    overrides: Mapping[str, Any] = field(default_factory=dict)

    def params(self) -> dict[str, Any]:
        return {**BASE_PARAMS, **self.overrides}


# S grid axes (the first search round, 2026-12-19): label -> (variant or None, overrides)
ENTRY: dict[str, tuple[str, str]] = {"market": ("XAU-Blocks-Live3-R", "پرریسک"), "edge2": ("XAU-Blocks-Live3-E2", "حرفه‌ای"),
                                     "step2": ("XAU-Blocks-Live3-S2", "صبور"), "limits": ("XAU-Blocks-Live3-NC", "کمین")}
EXIT: dict[str, tuple[dict[str, Any], str]] = {
    "trail": ({}, "حد ضرر پله‌ای"),
    "mix": ({"split_enabled": True, "split_quick_share": 0.5, "split_quick_rr": 1.5}, "ترکیبی 1.5R"),
    "1.5_3fix": ({"exit_plan": "1.5_3", "exit_fixed_sl": True}, "1.5/3 با حد ضرر ثابت"),
}
SWEEP: dict[str, tuple[dict[str, Any], str]] = {"nosweep": ({"sweep_filter": False}, "بی‌فیلتر"),
                                                "sweep": ({"sweep_filter": True}, "جارو")}
CAP: dict[str, tuple[dict[str, Any], str]] = {f"cap{n}": ({"max_signals_per_day": n}, f"سقف {n}" if n else "بی‌سقف")
                                              for n in (0, 2, 4)}
STOP: dict[str, tuple[dict[str, Any], str]] = {
    "nostop": ({}, "بی‌توقف"),
    "stop23": ({"daily_loss_limit": True, "max_consecutive_losses": 2, "max_daily_losses": 3}, "توقف ۲/۳"),
}
# v15 round-number filter (2026-12-22, shahin-strategy.md §8): the edge at least $2 from a $10 level
ROUND: dict[str, tuple[dict[str, Any], str]] = {
    "noround": ({"round_filter": False}, "بی‌عدد رند"),
    "round2": ({"round_filter": True, "round_step": 10.0, "round_min_dist": 2.0}, "عدد رند ۲$"),
}
GRID_AXES = (ENTRY, EXIT, SWEEP, CAP, STOP, ROUND)


def grid_candidate(cid: str) -> Candidate:
    """``grid:<entry>|<exit>|<sweep>|<cap>|<stop>|<round>`` -> :class:`Candidate` (raises ``KeyError`` if unknown).
    An id of the first round without the last axis means ``noround``."""
    if not cid.startswith("grid:"):
        raise KeyError(cid)
    parts = cid[5:].split("|")
    if len(parts) == len(GRID_AXES) - 1:
        parts.append("noround")
    if len(parts) != len(GRID_AXES):
        raise KeyError(cid)
    variant, entry_fa = ENTRY[parts[0]]
    overrides: dict[str, Any] = {}
    names = [entry_fa]
    for axis, label in zip(GRID_AXES[1:], parts[1:], strict=True):
        values, fa = axis[label]
        overrides.update(values)
        names.append(fa)
    return Candidate(cid=cid, name_fa=" + ".join(names), variant=variant, overrides=overrides)


def grid_candidates() -> list[Candidate]:
    return [grid_candidate("grid:" + "|".join(k)) for k in itertools.product(*(list(a) for a in GRID_AXES))]


# Named candidates reported every week. Defaults of the roles: the provisional champion of the first search round
# ("Sabur + sweep") and the E1 candidate for W52 (Risky + exit 1.5/3 with a fixed SL).
NAMED: dict[str, Candidate] = {c.cid: c for c in (
    Candidate("sabur_sweep", "صبور + جارو", "XAU-Blocks-Live3-S2", {"sweep_filter": True}),
    Candidate("risky_exit_1.5_3fix", "پرریسک + خروج 1.5/3 ثابت", "XAU-Blocks-Live3-R",
              {"exit_plan": "1.5_3", "exit_fixed_sl": True}),
    Candidate("mix", "ترکیبی", "XAU-Blocks-Mix"),
    Candidate("mix_1", "ترکیبی ۱ (بدون عدد رند)", "XAU-Blocks-Mix-1"),
    Candidate("six_e2", "کوهنورد", "XAU-Blocks-Six-E2"),
    Candidate("six", "فاتح", "XAU-Blocks-Six"),
    Candidate("shahin", "شاهین", "XAU-Blocks-Shahin"),
    Candidate("shahin_0.1", "شاهین ۰.۱", "XAU-Blocks-Shahin-0.1"),
    Candidate("sabur", "صبور", "XAU-Blocks-Live3-S2"),
    Candidate("risky", "پرریسک", "XAU-Blocks-Live3-R"),
    Candidate("pro", "حرفه‌ای", "XAU-Blocks-Live3-E2"),
    Candidate("ambush", "کمین", "XAU-Blocks-Live3-NC"),
)}
DEFAULT_ROLES = {"champion": "sabur_sweep", "challenger": "risky_exit_1.5_3fix"}


def candidate(cid: str) -> Candidate:
    if cid in NAMED:
        return NAMED[cid]
    return grid_candidate(cid)


def is_known(cid: str) -> bool:
    try:
        candidate(cid)
    except KeyError:
        return False
    return True


# ------------------------------------------------------------------------------------------------- weeks

@dataclass(frozen=True)
class WeekSpec:
    label: str  # ISO week, e.g. W51
    start: pd.Timestamp  # Monday 00:00 UTC
    end: pd.Timestamp  # exclusive (Saturday 00:00 UTC for a 5-day week)


def week_of(monday: str | pd.Timestamp, days: int = 5) -> WeekSpec:
    start = utc(monday).normalize()
    if start.weekday() != 0:
        raise ValueError(f"شروع هفته باید دوشنبه باشد: {start.date()}")
    return WeekSpec(label=iso_week(start).split("-")[1], start=start, end=start + pd.Timedelta(days=days))


def last_finished_week(now: pd.Timestamp) -> pd.Timestamp:
    """Monday of the last week whose Friday is over: Sat/Sun -> this week, Mon..Fri -> the week before."""
    today = utc(now).normalize()
    monday = today - pd.Timedelta(days=today.weekday())
    return monday if today.weekday() >= 5 else monday - pd.Timedelta(days=7)


def find_block_files(blocks_dir: Path, week: WeekSpec) -> tuple[list[Path], list[str]]:
    """Per-day channel files ``blocks_<day>_channel.csv`` of the week's weekdays; a weekly range file
    ``blocks_<monday>_to_<friday>.csv`` is used when there is no daily file at all. Returns (files, missing days)."""
    days = [d for d in pd.date_range(week.start, week.end - pd.Timedelta(days=1), freq="D") if d.weekday() < 5]
    files: list[Path] = []
    missing: list[str] = []
    for d in days:
        p = blocks_dir / f"blocks_{d.date()}_channel.csv"
        if p.is_file():
            files.append(p)
        else:
            missing.append(str(d.date()))
    if not files:
        weekly = blocks_dir / f"blocks_{days[0].date()}_to_{days[-1].date()}.csv"
        if weekly.is_file():
            return [weekly], []
    return files, missing


def sha_of_files(paths: Iterable[Path]) -> str:
    h = hashlib.sha256()
    for p in paths:
        h.update(hashlib.sha256(Path(p).read_bytes()).hexdigest().encode("ascii") + b"\n")
    return h.hexdigest()


# ---------------------------------------------------------------------------------------------- metrics

def is_market_entry(meta: Mapping[str, Any]) -> bool:
    """A confirmed entry's first leg is a MARKET order; later legs and the no-confirmation mode are limits."""
    return meta.get("entry_mode") == "confirm" and int(meta.get("leg", 1) or 1) == 1


def run_metrics(trades: Sequence[Any], *, slip: float = 0.0, contract: float = DEFAULT_CONTRACT,
                balance: float = INITIAL_BALANCE) -> dict[str, Any]:
    ordered = sorted(trades, key=lambda t: t.exit_seq)
    nets = [float(t.net_pnl) - (slip * contract * float(t.volume) if is_market_entry(t.meta or {}) else 0.0)
            for t in ordered]
    equity = peak = dd = 0.0
    days: dict[str, float] = {}
    for t, n in zip(ordered, nets, strict=True):
        equity += n
        peak = max(peak, equity)
        dd = max(dd, peak - equity)
        key = str(utc(t.exit_time).date())
        days[key] = days.get(key, 0.0) + n
    signals = {str((t.meta or {}).get("signal_id") or f"{t.ref}|{t.placed_at}") for t in ordered}
    gains = math.fsum(n for n in nets if n > 0)
    losses = -math.fsum(n for n in nets if n < 0)
    net = math.fsum(nets)
    return {"trades": len(ordered), "signals": len(signals), "wins": sum(1 for n in nets if n > 0),
            "net": round(net, 2), "max_dd": round(dd, 2), "score": round(net / max(dd, SCORE_FLOOR), 3),
            "pf": round(gains / losses, 3) if losses > 0 else None,
            "worst_day": round(min(days.values()), 2) if days else 0.0,
            "worst_day_pct": round(100.0 * min(days.values()) / balance, 2) if days else 0.0}


# ------------------------------------------------------------------------------------------- evaluation

@dataclass
class Prepared:
    system: TradingSystem
    symbol: str
    weeks: list[WeekSpec]
    inputs: dict[str, dict[str, LoadedInput]]  # week label -> loaded inputs
    frames: dict[str, dict[Timeframe, pd.DataFrame]]
    spec: SymbolSpec | None
    slip: float

    @property
    def contract(self) -> float:
        size = getattr(self.spec, "trade_contract_size", None) if self.spec else None
        return float(size) if size else DEFAULT_CONTRACT


@dataclass(frozen=True)
class Job:
    """Picklable data description a (spawned) worker loads once."""

    symbol: str
    weeks: tuple[WeekSpec, ...]
    block_files: Mapping[str, tuple[str, ...]]  # week label -> files
    data_dir: str
    slip: float


def prepare(job: Job) -> Prepared:
    from .registry import default_registry

    system = default_registry.get("price_blocks")
    if not isinstance(system, TradingSystem):  # pragma: no cover - registry invariant
        raise SystemRunError(["price_blocks سیستم سفارش‌محور نیست."])
    cache = OhlcvCache(Path(job.data_dir))
    inputs: dict[str, dict[str, LoadedInput]] = {}
    frames: dict[str, dict[Timeframe, pd.DataFrame]] = {}
    problems: list[str] = []
    for w in job.weeks:
        files = job.block_files.get(w.label) or ()
        if not files:
            problems.append(f"{w.label}: هیچ فایل بلوکی پیدا نشد.")
            continue
        inputs[w.label] = load_inputs(system, {"blocks": list(files)})
        frames[w.label] = load_frames(cache, job.symbol, system.timeframes, w.start, w.end)
        problems.extend(f"{w.label}: {m}" for m in check_coverage(frames[w.label], w.start, w.end))
    if problems:
        raise SystemRunError(problems)
    spec_entry = cache.read_spec(job.symbol)
    return Prepared(system=system, symbol=job.symbol, weeks=list(job.weeks), inputs=inputs, frames=frames,
                    spec=spec_entry[0] if spec_entry else None, slip=job.slip)


def evaluate(prepared: Prepared, cand: Candidate) -> dict[str, Any]:
    """Run ``cand`` on every week of ``prepared``: ``{"cid", "weeks": {label: metrics | {"error"}}}``."""
    out: dict[str, Any] = {"cid": cand.cid, "weeks": {}}
    for w in prepared.weeks:
        try:
            res = run_system_backtest(prepared.system, prepared.symbol, w.start, w.end, inputs=prepared.inputs[w.label],
                                      variant=cand.variant, params=cand.params(), frames=prepared.frames[w.label],
                                      symbol_spec=prepared.spec)
        except SystemRunError as exc:
            out["weeks"][w.label] = {"error": " | ".join(exc.messages_fa)}
            continue
        out["weeks"][w.label] = run_metrics(res.trades, slip=prepared.slip, contract=prepared.contract)
        out.setdefault("params_hash", res.params_hash)
    if is_dev_mode():
        logger.debug("weekly %s: %s", cand.cid, {k: v.get("net") for k, v in out["weeks"].items()})
    return out


_WORKER: dict[str, Any] = {}


def _init_worker(job: Job) -> None:
    from ..config import get_settings
    from ..logging_setup import configure_logging

    configure_logging(get_settings())
    _WORKER["prepared"] = prepare(job)


def _eval_in_worker(cid: str) -> dict[str, Any]:
    return evaluate(_WORKER["prepared"], candidate(cid))


def run_candidates(cids: Sequence[str], *, job: Job, prepared: Prepared | None = None, workers: int = 1,
                   progress: Callable[[int, int], None] | None = None) -> dict[str, dict[str, Any]]:
    total = len(cids)
    out: dict[str, dict[str, Any]] = {}
    if workers <= 1 or total <= 1:
        prepared = prepared or prepare(job)
        for k, cid in enumerate(cids, start=1):
            out[cid] = evaluate(prepared, candidate(cid))
            if progress:
                progress(k, total)
        return out
    ctx = mp.get_context("spawn")
    with ctx.Pool(processes=workers, initializer=_init_worker, initargs=(job,)) as pool:
        for k, row in enumerate(pool.imap_unordered(_eval_in_worker, cids, chunksize=2), start=1):
            out[row["cid"]] = row
            if progress:
                progress(k, total)
    return {cid: out[cid] for cid in cids}


# ---------------------------------------------------------------------------------------------- ledger

def empty_ledger(symbol: str) -> dict[str, Any]:
    return {"version": LEDGER_VERSION, "system": "price_blocks", "symbol": symbol, "roles": dict(DEFAULT_ROLES),
            "weeks": [], "changes": []}


def load_ledger(path: Path, symbol: str) -> dict[str, Any]:
    if not path.is_file():
        return empty_ledger(symbol)
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("version") != LEDGER_VERSION:
        raise ValueError(f"نسخه دفتر هفته‌ها پشتیبانی نمی‌شود: {data.get('version')}")
    return data


def save_ledger(path: Path, ledger: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def ledger_week(ledger: Mapping[str, Any], start: pd.Timestamp) -> dict[str, Any] | None:
    key = str(start.date())
    return next((w for w in ledger["weeks"] if w["start"] == key), None)


def ledger_weeks(ledger: Mapping[str, Any]) -> list[tuple[WeekSpec, tuple[str, ...]]]:
    out = []
    for w in sorted(ledger["weeks"], key=lambda w: w["start"]):
        out.append((WeekSpec(label=w["label"], start=utc(w["start"]), end=utc(w["end"])), tuple(w["blocks"])))
    return out


def add_week(ledger: dict[str, Any], week: WeekSpec, files: Sequence[Path], *, kind: str,
             unseen: Mapping[str, Any] | None, now: pd.Timestamp) -> None:
    if ledger_week(ledger, week.start) is not None:
        raise ValueError(f"هفته {week.label} ({week.start.date()}) قبلا در دفتر هست.")
    ledger["weeks"].append({"label": week.label, "start": str(week.start.date()), "end": str(week.end.date()),
                            "kind": kind, "blocks": [str(p) for p in files], "blocks_sha256": sha_of_files(files),
                            "added_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "unseen": dict(unseen) if unseen is not None else None})
    ledger["weeks"].sort(key=lambda w: w["start"])


def change_role(ledger: dict[str, Any], *, kind: str, new: str, now: pd.Timestamp) -> str:
    """Record ONE role change for the latest ledger week (``promote``: challenger -> champion, the old champion
    becomes the challenger; ``challenger``: a new challenger). Raises ``ValueError`` when not allowed."""
    if not ledger["weeks"]:
        raise ValueError("دفتر هفته‌ها خالی است.")
    week = ledger["weeks"][-1]["label"] + "@" + ledger["weeks"][-1]["start"]
    if any(c["week"] == week for c in ledger["changes"]):
        raise ValueError(f"در هفته {week.split('@')[0]} یک تغییر ثبت شده است؛ حداکثر یک تغییر در هفته.")
    roles = ledger["roles"]
    if kind == "promote":
        old, new = roles["champion"], roles["challenger"]
        roles["champion"], roles["challenger"] = new, old
    elif kind == "challenger":
        if not is_known(new):
            raise ValueError(f"کاندید ناشناخته: {new}")
        if new == roles["champion"]:
            raise ValueError("رقیب نمی‌تواند همان قهرمان باشد.")
        old = roles["challenger"]
        roles["challenger"] = new
    else:  # pragma: no cover - caller bug
        raise ValueError(kind)
    ledger["changes"].append({"week": week, "kind": kind, "from": old, "to": new,
                              "at": now.strftime("%Y-%m-%dT%H:%M:%SZ")})
    return week.split("@")[0]


def duel(ledger: Mapping[str, Any]) -> dict[str, Any]:
    """Champion vs challenger over the unseen weeks in which both were reported (oldest first) + the swap rule."""
    champ, chall = ledger["roles"]["champion"], ledger["roles"]["challenger"]
    rows = []
    for w in ledger["weeks"]:
        u = w.get("unseen") or {}
        a, b = (u.get(champ) or {}), (u.get(chall) or {})
        if "net" in a and "net" in b:
            rows.append({"week": w["label"], "champion": a["net"], "challenger": b["net"],
                         "challenger_better": b["net"] > a["net"]})
    swap = len(rows) >= 2 and rows[-1]["challenger_better"] and rows[-2]["challenger_better"]
    return {"champion": champ, "challenger": chall, "rows": rows, "recommend_swap": swap}


# ---------------------------------------------------------------------------------------------- search

def aggregate(row: Mapping[str, Any], labels: Sequence[str]) -> dict[str, Any] | None:
    ws = [row["weeks"].get(lb) for lb in labels]
    if any(w is None or "net" not in w for w in ws):
        return None
    nets = [w["net"] for w in ws]
    net = math.fsum(nets)
    # the weeks are separate runs; chaining their nets gives one equity path for the drawdown
    equity = peak = dd = 0.0
    for w in ws:  # inside-week drawdown counts as well
        dd = max(dd, peak - (equity - w["max_dd"]))
        equity += w["net"]
        peak = max(peak, equity)
        dd = max(dd, peak - equity)
    return {"net": round(net, 2), "max_dd": round(dd, 2), "score": round(net / max(dd, SCORE_FLOOR), 3),
            "signals": sum(w["signals"] for w in ws), "pos_weeks": sum(1 for n in nets if n > 0),
            "weeks": len(ws), "worst_day_pct": min(w["worst_day_pct"] for w in ws),
            "by_week": {lb: w["net"] for lb, w in zip(labels, ws, strict=True)}}


@dataclass(frozen=True)
class SearchCriteria:
    min_signals: int = 30
    min_pos_share: float = 0.6
    daily_cap_pct: float = 10.0

    def eligible(self, agg: Mapping[str, Any] | None, n_weeks: int, full_weeks: int) -> bool:
        if agg is None:
            return False
        need = math.ceil(self.min_signals * n_weeks / max(full_weeks, 1))
        return (agg["signals"] >= need and agg["pos_weeks"] >= math.ceil(self.min_pos_share * n_weeks)
                and agg["worst_day_pct"] > -self.daily_cap_pct)


def search(rows: Mapping[str, Mapping[str, Any]], labels: Sequence[str], criteria: SearchCriteria,
           champion: str) -> dict[str, Any]:
    n = len(labels)
    table = []
    for cid, row in rows.items():
        agg = aggregate(row, labels)
        if agg is None:
            continue
        table.append({"cid": cid, **agg, "eligible": criteria.eligible(agg, n, n)})
    table.sort(key=lambda r: (not r["eligible"], -r["score"], -r["net"], r["cid"]))
    lowo = []
    held_total = 0.0
    for out in labels:
        train = [lb for lb in labels if lb != out]
        best = None
        for cid, row in rows.items():
            agg = aggregate(row, train)
            if not criteria.eligible(agg, len(train), n):
                continue
            key = (agg["score"], agg["net"], cid)
            if best is None or key > best[0]:
                best = (key, cid)
        if best is None:
            lowo.append({"held_out": out, "pick": None, "net": None})
            continue
        held = rows[best[1]]["weeks"][out]["net"]
        held_total += held
        lowo.append({"held_out": out, "pick": best[1], "net": held})
    top = next((r for r in table if r["eligible"]), None)
    complete = all(x["pick"] for x in lowo) and n >= 2
    propose = top["cid"] if top and complete and held_total > 0 and top["cid"] != champion else None
    return {"weeks": list(labels), "criteria": criteria.__dict__, "top": table[:10], "lowo": lowo,
            "lowo_total": round(held_total, 2), "proposal": propose, "eligible_count": sum(r["eligible"] for r in table),
            "size": len(table)}


# ---------------------------------------------------------------------------------------------- report

def _num(v: Any, digits: int = 2) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:,.{digits}f}"
    return str(v)


def _cls(v: Any) -> str:
    return "pos" if isinstance(v, (int, float)) and v > 0 else "neg" if isinstance(v, (int, float)) and v < 0 else ""


def _name(cid: str) -> str:
    try:
        return candidate(cid).name_fa
    except KeyError:
        return cid


def render_html(report: Mapping[str, Any]) -> str:
    e = html.escape
    roles = report["roles"]
    parts = [f"<h1>گزارش هفتگی سیستم بلوک‌ها: {e(report['week']['label'])} "
             f"({e(report['week']['start'])} تا {e(report['week']['end'])})</h1>"]
    kind = report["kind"]
    parts.append("<p class='note'>" + {
        "unseen": "این هفته پیش از این در هیچ جست‌وجویی دیده نشده است؛ نتیجه زیر آزمون ندیده است.",
        "seed": "این هفته قبلا در جست‌وجو دیده شده و فقط وارد دفتر شد (آزمون ندیده نیست).",
        "dry": "اجرای آزمایشی: دفتر هفته‌ها تغییری نکرد.",
    }[kind] + "</p>")
    if report.get("missing_days"):
        parts.append("<p class='warn'>روزهای بدون فایل بلوک (در این روزها سیگنالی نیست): "
                     + e("، ".join(report["missing_days"])) + "</p>")
    parts.append(f"<p>معیار ثابت: موجودی ۱۰۰۰، ریسک ۲٪ هر سیگنال، سقف ریسک باز ۱۰٪، لغزش {report['slip']:g} دلار "
                 "روی ورودهای Market. امتیاز = سود ÷ بیشترین افت (کف ۱۰).</p>")
    rows = []
    for cid, m in report["results"].items():
        role = "قهرمان" if cid == roles["champion"] else "رقیب" if cid == roles["challenger"] else ""
        if "error" in m:
            rows.append(f"<tr><td>{e(role)}</td><td>{e(_name(cid))}</td><td colspan='7'>{e(m['error'])}</td></tr>")
            continue
        rows.append(f"<tr class='{'role' if role else ''}'><td>{e(role)}</td><td>{e(_name(cid))}</td>"
                    f"<td class='{_cls(m['net'])}'>{_num(m['net'])}</td><td>{_num(m['max_dd'])}</td>"
                    f"<td>{_num(m['score'], 3)}</td><td>{m['signals']}</td><td>{m['trades']}</td>"
                    f"<td>{_num(m['pf'])}</td><td class='{_cls(m['worst_day'])}'>{_num(m['worst_day'])}</td></tr>")
    parts.append("<table><tr><th>نقش</th><th>کاندید</th><th>سود خالص</th><th>بیشترین افت</th><th>امتیاز</th>"
                 "<th>سیگنال</th><th>معامله</th><th>PF</th><th>بدترین روز</th></tr>" + "".join(rows) + "</table>")
    d = report["duel"]
    parts.append(f"<h2>قهرمان و رقیب</h2><p>قهرمان: <b>{e(_name(d['champion']))}</b> — رقیب: "
                 f"<b>{e(_name(d['challenger']))}</b></p>")
    if d["rows"]:
        parts.append("<table><tr><th>هفته ندیده</th><th>قهرمان</th><th>رقیب</th><th>رقیب بهتر؟</th></tr>" + "".join(
            f"<tr><td>{e(r['week'])}</td><td class='{_cls(r['champion'])}'>{_num(r['champion'])}</td>"
            f"<td class='{_cls(r['challenger'])}'>{_num(r['challenger'])}</td>"
            f"<td>{'بله' if r['challenger_better'] else 'نه'}</td></tr>" for r in d["rows"]) + "</table>")
    parts.append("<p class='verdict'>" + (
        "پیشنهاد: رقیب در دو هفته ندیده پشت‌سرهم بهتر بود؛ می‌توانید با <code>--promote</code> آن را قهرمان کنید."
        if d["recommend_swap"] else "پیشنهاد: قهرمان سر جایش می‌ماند.") + "</p>")
    s = report.get("search")
    if s:
        parts.append(f"<h2>جست‌وجو روی {len(s['weeks'])} هفته ({e('، '.join(s['weeks']))})</h2>"
                     f"<p>{s['size']} ترکیب، {s['eligible_count']} واجد شرایط (دست‌کم {s['criteria']['min_signals']} "
                     f"سیگنال، ۶۰٪ هفته‌ها مثبت، بدترین روز بالاتر از −{s['criteria']['daily_cap_pct']:g}٪).</p>")
        parts.append("<table><tr><th>ترکیب</th><th>واجد</th><th>سود</th><th>افت</th><th>امتیاز</th><th>سیگنال</th>"
                     "<th>هفته‌های مثبت</th></tr>" + "".join(
                         f"<tr><td>{e(_name(r['cid']))}</td><td>{'بله' if r['eligible'] else 'نه'}</td>"
                         f"<td class='{_cls(r['net'])}'>{_num(r['net'])}</td><td>{_num(r['max_dd'])}</td>"
                         f"<td>{_num(r['score'], 3)}</td><td>{r['signals']}</td><td>{r['pos_weeks']}/{r['weeks']}</td></tr>"
                         for r in s["top"]) + "</table>")
        parts.append("<h3>اعتبارسنجی (هر بار یک هفته کنار)</h3><table><tr><th>هفته کنار</th><th>انتخاب روی بقیه</th>"
                     "<th>نتیجه در هفته کنار</th></tr>" + "".join(
                         f"<tr><td>{e(x['held_out'])}</td><td>{e(_name(x['pick'])) if x['pick'] else '-'}</td>"
                         f"<td class='{_cls(x['net'])}'>{_num(x['net'])}</td></tr>" for x in s["lowo"]) + "</table>")
        parts.append(f"<p>جمع هفته‌های کنار: <b class='{_cls(s['lowo_total'])}'>{_num(s['lowo_total'])}</b>. "
                     + (f"پیشنهاد رقیب تازه: <b>{e(_name(s['proposal']))}</b> "
                        f"(<code>--challenger \"{e(s['proposal'])}\"</code>)." if s["proposal"]
                        else "رقیب تازه‌ای پیشنهاد نمی‌شود (اعتبارسنجی مثبت نیست یا بهترین همان قهرمان است).")
                     + "</p>")
    style = ("body{font-family:Tahoma,Vazirmatn,sans-serif;margin:24px;color:#222}table{border-collapse:collapse;"
             "margin:8px 0 18px}td,th{border:1px solid #ccc;padding:4px 8px;text-align:center}th{background:#f2f2f2}"
             ".pos{color:#0a7a2f}.neg{color:#b3261e}.role{background:#fff7d6}.warn{color:#b3261e}.note{color:#555}"
             ".verdict{font-weight:bold}")
    return (f"<!DOCTYPE html><html lang='fa' dir='rtl'><head><meta charset='utf-8'><title>گزارش هفتگی "
            f"{e(report['week']['label'])}</title><style>{style}</style></head><body>{''.join(parts)}</body></html>")


def write_report(out_dir: Path, report: Mapping[str, Any]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (out_dir / "report.html").write_text(render_html(report), encoding="utf-8")


__all__ = [
    "BASE_PARAMS", "DEFAULT_ROLES", "DEFAULT_SLIP", "Candidate", "Job", "NAMED", "Prepared", "SearchCriteria",
    "WeekSpec", "add_week", "aggregate", "candidate", "change_role", "duel", "empty_ledger", "evaluate",
    "find_block_files", "grid_candidate", "grid_candidates", "is_known", "is_market_entry", "last_finished_week",
    "ledger_week", "ledger_weeks", "load_ledger", "prepare", "render_html", "run_candidates", "run_metrics",
    "save_ledger", "search", "week_of", "write_report",
]
