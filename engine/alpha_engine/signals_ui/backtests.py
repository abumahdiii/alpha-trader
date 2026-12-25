"""Past-day backtests of the signals page (user 2026-12-18): storage, summaries, history, aggregate and comparison.

Signal-only and offline: a backtest replays cached M1/M15 bars of one trading (UTC) day with a live preset and the
settings page's account settings; it never connects to MT5 and never alerts. Every run gets its own folder (nothing
is overwritten)::

    <data>/systems/<system>/backtests/<run_id>/
        meta.json        system + version, preset, params + params_hash, settings snapshot, day, window (UTC + local
                         + tz), blocks file + sha256, costs, job id, created time, status
        summary.json     net, trades, wins/losses, win rate, profit factor, max drawdown, best/worst trade, avg R,
                         stop reason, equity curve
        trades.csv       one row per closed (virtual) trade
        events.csv / suggestions.csv / session-bt.json   the usual journal of the run

The older replay journals (``live/replay-<day>/``, one ``session-*.json`` per run) are listed read-only as
``legacy`` runs; their summary is rebuilt from ``events.csv``. They are never modified or deleted here.

Times: all stored times are UTC. The page picks the start/end time in the settings page's time zone; a local
``HH:MM`` is mapped into the trading day ``[00:00, 24:00) UTC`` (see :func:`local_window`).
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import math
import re
import shutil
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pandas as pd

from ..logging_setup import get_logger, is_dev_mode
from . import store

logger = get_logger(__name__)

BACKTESTS_DIRNAME = "backtests"
RUN_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z_[0-9]{4}-[0-9]{2}-[0-9]{2}_[A-Za-z0-9._-]{1,40}$")
LEGACY_PREFIX = "legacy:"
TRADE_COLUMNS = ("trade_id", "order_id", "tag", "ref", "side", "volume", "placed_utc", "entry_utc", "entry_price",
                 "sl", "tp", "initial_sl", "exit_utc", "exit_price", "exit_reason", "net_pnl", "r_multiple")
BLOCK_PREFS = ("channel", "oi")


class BacktestError(ValueError):
    """Bad request for a backtest; ``messages_fa`` are shown as-is."""

    def __init__(self, messages_fa: Sequence[str], status_code: int = 400) -> None:
        super().__init__("; ".join(messages_fa))
        self.messages_fa = list(messages_fa)
        self.status_code = status_code


# ------------------------------------------------------------------------------------------------ paths / time

def backtests_dir(data_dir: Path, system: str) -> Path:
    return store.system_dir(data_dir, system) / BACKTESTS_DIRNAME


def zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        raise BacktestError([f"منطقه زمانی نامعتبر: {name}"]) from None


def _parse_hm(text: str) -> tuple[int, int]:
    m = re.fullmatch(r"([01]?[0-9]|2[0-4]):([0-5][0-9])", (text or "").strip())
    if not m or (int(m.group(1)) == 24 and int(m.group(2)) != 0):
        raise BacktestError([f"ساعت نامعتبر: {text} (قالب HH:MM)"])
    return int(m.group(1)), int(m.group(2))


def local_to_utc(day: dt.date, hm: str, tz: str) -> pd.Timestamp:
    """A local wall time of the trading day ``day`` -> UTC, mapped into ``[day 00:00, day+1 00:00) UTC``.

    Example (Asia/Tehran, +03:30): day 2026-12-16, "09:00" -> 05:30 UTC the same day; "02:00" -> 22:30 UTC of the
    day (the local date is the next one: 02:00 Tehran of 2026-12-17)."""
    h, m = _parse_hm(hm)
    tzinfo = zone(tz)
    day_start = pd.Timestamp(day.isoformat(), tz="UTC")
    base = pd.Timestamp(dt.datetime.combine(day, dt.time(0, 0)), tz=tzinfo) + pd.Timedelta(hours=h, minutes=m)
    out = base.tz_convert("UTC")
    while out < day_start:
        out += pd.Timedelta(days=1)
    while out >= day_start + pd.Timedelta(days=1):
        out -= pd.Timedelta(days=1)
    return out


def local_window(day: dt.date, start_local: str | None, end_local: str | None, tz: str,
                 default: tuple[pd.Timestamp, pd.Timestamp] | None = None) -> tuple[pd.Timestamp, pd.Timestamp]:
    """``(start_utc, end_utc)`` of a backtest window; missing ends fall back to ``default`` (the day's first and
    last bar) or the whole UTC day. An end not after the start is the end of the day (e.g. local 03:30 in Tehran
    = 00:00 UTC of the next day)."""
    day_start = pd.Timestamp(day.isoformat(), tz="UTC")
    day_end = day_start + pd.Timedelta(days=1)
    d_start, d_end = default or (day_start, day_end)
    start = local_to_utc(day, start_local, tz) if start_local else d_start
    end = local_to_utc(day, end_local, tz) if end_local else d_end
    if end <= start:
        end = day_end if end_local and end == day_start else end
    if end <= start:
        raise BacktestError(["ساعت پایان باید بعد از ساعت شروع باشد (هر دو داخل همان روز معاملاتی)."])
    if is_dev_mode():
        logger.debug("backtest window %s %s..%s (%s) -> %s..%s UTC", day, start_local, end_local, tz, start, end)
    return start, min(end, day_end)


def fmt_local(ts: Any, tz: str) -> str | None:
    if ts is None or ts == "":
        return None
    t = pd.Timestamp(ts)
    t = t.tz_localize("UTC") if t.tzinfo is None else t
    return t.tz_convert(zone(tz)).strftime("%Y-%m-%d %H:%M")


# ------------------------------------------------------------------------------------------------ day info

def pick_blocks(data_dir: Path, system: str, day: dt.date, pref: str = "channel") -> str | None:
    """The day's block file: ``blocks_<day>_channel.csv`` (channel text) or ``blocks_gen_<day>.csv`` /
    ``blocks_<day>.csv`` (OI), the preferred kind first; ``None`` when the day has none."""
    folder = store.blocks_dir(data_dir, system)
    d = day.isoformat()
    channel = [f"blocks_{d}_channel.csv"]
    oi = [f"blocks_gen_{d}.csv", f"blocks_{d}.csv"]
    order = channel + oi if pref != "oi" else oi + channel
    for name in order:
        if (folder / name).is_file():
            return name
    return None


def day_blocks(data_dir: Path, system: str, day: dt.date) -> list[str]:
    folder = store.blocks_dir(data_dir, system)
    if not folder.is_dir():
        return []
    d = day.isoformat()
    return sorted(p.name for p in folder.glob("*.csv") if d in p.name and "_explain" not in p.name)


def day_info(data_dir: Path, system: Any, symbol: str, day: dt.date, tz: str,
             server: str | None = None) -> dict[str, Any]:
    """Cache coverage of one trading day (first/last M1 bar, UTC + local) and its block files, in the cache a
    backtest would read (``server`` None = xChief if cached, else the legacy SGB cache)."""
    from ..data.cache import OhlcvCache
    from ..data.servers import pick_backtest_server
    from ..systems.runner import load_frames

    day_start = pd.Timestamp(day.isoformat(), tz="UTC")
    day_end = day_start + pd.Timedelta(days=1)
    out: dict[str, Any] = {"date": day.isoformat(), "symbol": symbol, "tz": tz, "cached": False, "server": server,
                           "blocks": day_blocks(data_dir, system.name, day),
                           "blocks_pick": {p: pick_blocks(data_dir, system.name, day, p) for p in BLOCK_PREFS}}
    try:
        chosen, data_symbol = pick_backtest_server(data_dir, symbol, system.timeframes, server)
        out["server"] = chosen
        frames = load_frames(OhlcvCache(data_dir, server=chosen), data_symbol, system.timeframes, day_start, day_end)
    except Exception:  # noqa: BLE001 - no server with data / a missing or unreadable cache is just "not cached"
        if is_dev_mode():
            logger.debug("backtest day info %s: cache unreadable", day, exc_info=True)
        return out
    m1 = frames.get(system.fill_timeframe)
    if m1 is None or m1.empty:
        return out
    first = pd.Timestamp(m1["time"].iloc[0])
    last_end = pd.Timestamp(m1["time"].iloc[-1]) + pd.Timedelta(minutes=1)
    out.update(cached=True, bars=int(len(m1)), first_utc=_iso(first), end_utc=_iso(last_end),
               first_local=fmt_local(first, tz), end_local=fmt_local(last_end, tz),
               first_local_hm=fmt_local(first, tz)[-5:], end_local_hm=fmt_local(last_end, tz)[-5:])
    return out


MAX_COVERAGE_DAYS = 800


def coverage(data_dir: Path, system: Any, symbol: str, start: dt.date, end: dt.date,
             server: str | None = None) -> dict[str, Any]:
    """Which weekdays (Mon-Fri, UTC) of ``start..end`` lack bars (any timeframe) or a block file, in the cache a
    backtest would read. ``first_bar``: the oldest day cached for every timeframe."""
    from ..data.cache import OhlcvCache
    from ..data.servers import ServerDataError, pick_backtest_server
    from ..fetch_bars import missing_days, weekdays

    if end < start:
        raise BacktestError(["روز پایان باید بعد از روز شروع باشد."])
    if (end - start).days >= MAX_COVERAGE_DAYS:
        raise BacktestError([f"بازه بیشتر از {MAX_COVERAGE_DAYS} روز است."])
    days = weekdays(start, end)
    gone: set[str] = set()
    firsts: list[str] = []
    chosen = server
    try:
        chosen, name = pick_backtest_server(data_dir, symbol, system.timeframes, server)
        cache = OhlcvCache(data_dir, server=chosen)
        for tf in system.timeframes:
            cached = cache.read(name, tf)
            gone.update(missing_days(cached[0] if cached else None, days))
            if cached and len(cached[0]):
                firsts.append(cached[0]["time"].iloc[0].date().isoformat())
    except ServerDataError:
        gone = {d.isoformat() for d in days}
    return {"server": chosen, "days": len(days), "missing_bars": sorted(gone),
            "missing_blocks": [d.isoformat() for d in days if pick_blocks(data_dir, system.name, d) is None],
            "first_bar": max(firsts) if len(firsts) == len(system.timeframes) else None}


def utc_ts(ts: Any) -> pd.Timestamp:
    t = pd.Timestamp(ts)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _iso(ts: Any) -> str | None:
    if ts is None or ts == "":
        return None
    return utc_ts(ts).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------------------------------------ summaries

def summarize(trades: Sequence[Any], initial_balance: float, *, signals: int, stop_reasons: Sequence[str] = (),
              start_utc: Any = None) -> dict[str, Any]:
    """Metrics of one run from its closed trades (``TradeRecord``-like objects or dicts with the same names)."""
    rows = [_trade_row(t) for t in trades]
    rows.sort(key=lambda r: (r["exit_utc"] or "", r["trade_id"]))
    nets = [float(r["net_pnl"]) for r in rows]
    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n < 0]
    gross_win, gross_loss = sum(wins), -sum(losses)
    balance = float(initial_balance)
    equity: list[dict[str, Any]] = []
    if start_utc is not None:
        equity.append({"t": _iso(start_utc), "pnl": 0.0})
    peak, max_dd, running = 0.0, 0.0, 0.0
    best_at = None
    for r in rows:
        running += float(r["net_pnl"])
        equity.append({"t": r["exit_utc"], "pnl": round(running, 2)})
        if running > peak + 1e-12:
            peak, best_at = running, r["exit_utc"]
        max_dd = max(max_dd, peak - running)
    rs = [float(r["r_multiple"]) for r in rows if r["r_multiple"] not in (None, "")]
    net = sum(nets)
    return {
        "signals": int(signals), "trades": len(rows), "wins": len(wins), "losses": len(losses),
        "win_rate": round(100.0 * len(wins) / len(rows), 1) if rows else None,
        "net_pnl": round(net, 2), "net_pct": round(100.0 * net / balance, 2) if balance > 0 else None,
        "gross_win": round(gross_win, 2), "gross_loss": round(gross_loss, 2),
        "profit_factor": (round(gross_win / gross_loss, 2) if gross_loss > 0 else (None if not wins else math.inf)),
        "max_dd": round(max_dd, 2), "max_dd_pct": round(100.0 * max_dd / balance, 2) if balance > 0 else None,
        "best_trade": round(max(nets), 2) if nets else None, "worst_trade": round(min(nets), 2) if nets else None,
        "avg_r": round(sum(rs) / len(rs), 2) if rs else None,
        "peak_pnl": round(peak, 2), "peak_utc": best_at,
        "stop_reasons": list(stop_reasons), "stopped": bool(stop_reasons),
        "window_end_exits": sum(1 for r in rows if r["exit_reason"] == "WINDOW_END"),
        "initial_balance": round(balance, 2), "equity": equity,
    }


def _trade_row(t: Any) -> dict[str, Any]:
    if isinstance(t, Mapping):
        return {c: t.get(c) for c in TRADE_COLUMNS}
    r = t.r_multiple
    return {"trade_id": t.trade_id, "order_id": t.order_id, "tag": t.tag, "ref": t.ref, "side": t.side,
            "volume": t.volume, "placed_utc": _iso(t.placed_at), "entry_utc": _iso(t.entry_time),
            "entry_price": t.entry_price, "sl": t.sl, "tp": t.tp, "initial_sl": t.initial_sl,
            "exit_utc": _iso(t.exit_time), "exit_price": t.exit_price, "exit_reason": t.exit_reason,
            "net_pnl": round(float(t.net_pnl), 4), "r_multiple": None if r is None else round(float(r), 3)}


def _json_default(value: Any) -> Any:
    if isinstance(value, float) and math.isinf(value):
        return None
    if isinstance(value, (pd.Timestamp, dt.datetime, dt.date)):
        return value.isoformat()
    return str(value)


def _clean(obj: Any) -> Any:
    """inf -> None (JSON has no infinity)."""
    if isinstance(obj, float) and (math.isinf(obj) or math.isnan(obj)):
        return None
    if isinstance(obj, Mapping):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    return obj


def write_json(path: Path, data: Mapping[str, Any]) -> None:
    store._atomic_write(path, json.dumps(_clean(data), ensure_ascii=False, indent=2,
                                         default=_json_default).encode("utf-8"))


def write_trades(path: Path, trades: Sequence[Any]) -> None:
    store._atomic_write(path, store._csv_bytes(TRADE_COLUMNS, [_trade_row(t) for t in trades]))


def new_run_id(now: pd.Timestamp, day: dt.date, preset: str, taken: Iterable[str] = ()) -> str:
    short = re.sub(r"[^A-Za-z0-9._-]", "", preset.replace("XAU-Blocks-", ""))[:30] or "preset"
    base = f"{now.strftime('%Y%m%dT%H%M%SZ')}_{day.isoformat()}_{short}"
    taken = set(taken)
    run_id, n = base, 1
    while run_id in taken:
        n += 1
        run_id = f"{base}-{n}"
    return run_id


# ------------------------------------------------------------------------------------------------ reading runs

def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        if is_dev_mode():
            logger.debug("backtests: unreadable %s", path, exc_info=True)
        return None


def _brief(meta: Mapping[str, Any], summary: Mapping[str, Any] | None) -> dict[str, Any]:
    s = dict(summary or {})
    s.pop("equity", None)
    return {"run_id": meta.get("run_id"), "legacy": bool(meta.get("legacy")), "status": meta.get("status", "done"),
            "day": meta.get("day"), "preset": meta.get("preset"), "preset_name_fa": meta.get("preset_name_fa"),
            "system_version": meta.get("system_version"), "start_utc": meta.get("start_utc"),
            "end_utc": meta.get("end_utc"), "entries_until_utc": meta.get("entries_until_utc"),
            "created_utc": meta.get("created_utc"), "job_id": meta.get("job_id"),
            "blocks_file": meta.get("blocks_file"), "settings_key": meta.get("settings_key"),
            "error_fa": meta.get("error_fa"), "summary": s}


def _own_runs(data_dir: Path, system: str) -> list[tuple[Path, dict[str, Any]]]:
    folder = backtests_dir(data_dir, system)
    if not folder.is_dir():
        return []
    out = []
    for d in folder.iterdir():
        if d.is_dir() and RUN_ID_RE.match(d.name):
            meta = _read_json(d / "meta.json")
            if meta is not None:
                out.append((d, meta))
    return out


def _legacy_runs(data_dir: Path, system: str) -> list[dict[str, Any]]:
    """Older replay journals (``live/replay-<day>/session-*.json``) as read-only runs (summary from events)."""
    root = store.live_dir(data_dir, system)
    if not root.is_dir():
        return []
    out = []
    for folder in sorted(root.glob("replay-*")):
        events = store._read_csv(folder / "events.csv") if (folder / "events.csv").is_file() else []
        for info_path in sorted(folder.glob("session-*.json")):
            info = _read_json(info_path)
            if not info:
                continue
            sid = str(info.get("session_id") or info_path.stem.removeprefix("session-"))
            mine = [e for e in events if e.get("session_id") == sid]
            exits = [e for e in mine if e.get("event") == "exit" and store._num(e.get("net_pnl")) is not None]
            trades = [{"trade_id": i + 1, "order_id": e.get("order_id"), "tag": e.get("strategy"),
                       "ref": e.get("block"), "side": e.get("side"), "volume": store._num(e.get("volume")),
                       "exit_utc": e.get("time_utc"), "exit_price": store._num(e.get("price")),
                       "exit_reason": e.get("reason"), "net_pnl": store._num(e.get("net_pnl")), "r_multiple": None}
                      for i, e in enumerate(exits)]
            stops = sorted({e.get("reason") or "" for e in mine if e.get("event") == "daily_stop"} - {""})
            signals = sum(1 for e in mine if e.get("event") == "order")
            balance = float((info.get("params") or {}).get("initial_balance") or 1000.0)
            meta = {"run_id": f"{LEGACY_PREFIX}{folder.name}/{sid}", "legacy": True, "status": "done",
                    "day": info.get("day"), "preset": info.get("preset"),
                    "system_version": info.get("system_version"), "start_utc": info.get("run_start_utc"),
                    "end_utc": None, "created_utc": None, "params_hash": info.get("params_hash"),
                    "settings_key": info.get("params_hash"),
                    "blocks_file": ((info.get("inputs") or {}).get("blocks") or {}).get("source")}
            out.append({"meta": meta, "trades": trades,
                        "summary": summarize(trades, balance, signals=signals, stop_reasons=stops,
                                             start_utc=info.get("run_start_utc"))})
    return out


def list_runs(data_dir: Path, system: str, *, start: dt.date | None = None, end: dt.date | None = None,
              presets: Sequence[str] | None = None, include_legacy: bool = True,
              min_version: int | None = None) -> list[dict[str, Any]]:
    """Brief rows (newest first) of the runs whose trading day is in ``[start, end]``."""
    rows = [_brief(meta, _read_json(d / "summary.json")) for d, meta in _own_runs(data_dir, system)]
    if include_legacy:
        rows += [_brief(r["meta"], r["summary"]) for r in _legacy_runs(data_dir, system)]

    def keep(r: Mapping[str, Any]) -> bool:
        day = r.get("day")
        if not day:
            return False
        if start is not None and day < start.isoformat():
            return False
        if end is not None and day > end.isoformat():
            return False
        if presets and r.get("preset") not in presets:
            return False
        if min_version is not None and int(r.get("system_version") or 0) < min_version:
            return False
        return True

    rows = [r for r in rows if keep(r)]
    rows.sort(key=lambda r: (r.get("day") or "", r.get("created_utc") or "", r.get("run_id") or ""), reverse=True)
    return rows


def read_run(data_dir: Path, system: str, run_id: str) -> dict[str, Any]:
    """Meta, summary (with the equity curve) and trades of one run (own or legacy)."""
    if run_id.startswith(LEGACY_PREFIX):
        for r in _legacy_runs(data_dir, system):
            if r["meta"]["run_id"] == run_id:
                return {"meta": r["meta"], "summary": r["summary"], "trades": r["trades"]}
        raise BacktestError(["اجرای بک‌تست پیدا نشد."], 404)
    folder = _run_folder(data_dir, system, run_id)
    meta = _read_json(folder / "meta.json") or {}
    summary = _read_json(folder / "summary.json") or {}
    trades = store._read_csv(folder / "trades.csv") if (folder / "trades.csv").is_file() else []
    for t in trades:
        for k in ("entry_price", "exit_price", "sl", "tp", "initial_sl", "net_pnl", "r_multiple", "volume"):
            t[k] = store._num(t.get(k))
    return {"meta": meta, "summary": summary, "trades": trades}


def _run_folder(data_dir: Path, system: str, run_id: str) -> Path:
    if not RUN_ID_RE.match(run_id or ""):
        raise BacktestError(["شناسه اجرا نامعتبر است."])
    folder = backtests_dir(data_dir, system) / run_id
    if not (folder / "meta.json").is_file():
        raise BacktestError(["اجرای بک‌تست پیدا نشد."], 404)
    return folder


def delete_run(data_dir: Path, system: str, run_id: str) -> None:
    """Delete one OWN run folder (legacy replay journals are never deleted here)."""
    if run_id.startswith(LEGACY_PREFIX):
        raise BacktestError(["اجراهای قدیمی (بازپخش) فقط خواندنی هستند و از اینجا حذف نمی‌شوند."])
    folder = _run_folder(data_dir, system, run_id)
    shutil.rmtree(folder)
    if is_dev_mode():
        logger.debug("backtests: deleted %s", folder)


# ------------------------------------------------------------------------------------------------ aggregate / compare

def _dedupe_latest(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    latest: dict[tuple[str, str], Mapping[str, Any]] = {}
    for r in sorted(rows, key=lambda r: (r.get("created_utc") or "", r.get("run_id") or "")):
        latest[(str(r.get("day")), str(r.get("preset")))] = r  # newer replaces older
    return list(latest.values())


def aggregate(rows: Sequence[Mapping[str, Any]], *, dedupe: str = "latest") -> dict[str, Any]:
    """One row per preset over the given runs (``dedupe=latest``: the newest run of each day x preset)."""
    done = [r for r in rows if r.get("status", "done") == "done"]
    used = _dedupe_latest(done) if dedupe == "latest" else list(done)
    by: dict[str, list[Mapping[str, Any]]] = {}
    for r in used:
        by.setdefault(str(r.get("preset")), []).append(r)
    out = []
    for preset, runs in sorted(by.items()):
        # one value per day (with dedupe=all several runs of a day are summed into that day)
        days: dict[str, float] = {}
        for r in runs:
            days[str(r["day"])] = days.get(str(r["day"]), 0.0) + float(r["summary"].get("net_pnl") or 0.0)
        day_nets = [days[d] for d in sorted(days)]
        s = [r["summary"] for r in runs]
        trades = sum(int(x.get("trades") or 0) for x in s)
        wins = sum(int(x.get("wins") or 0) for x in s)
        gw = sum(float(x.get("gross_win") or 0.0) for x in s)
        gl = sum(float(x.get("gross_loss") or 0.0) for x in s)
        running, peak, dd = 0.0, 0.0, 0.0
        for n in day_nets:
            running += n
            peak = max(peak, running)
            dd = max(dd, peak - running)
        rs = [float(x["avg_r"]) * int(x.get("trades") or 0) for x in s if x.get("avg_r") is not None]
        r_trades = sum(int(x.get("trades") or 0) for x in s if x.get("avg_r") is not None)
        balances = {float(x.get("initial_balance") or 0) for x in s}
        out.append({
            "preset": preset, "preset_name_fa": runs[0].get("preset_name_fa"), "days": len(day_nets),
            "runs": len(runs), "signals": sum(int(x.get("signals") or 0) for x in s), "trades": trades,
            "wins": wins, "losses": sum(int(x.get("losses") or 0) for x in s),
            "win_rate": round(100.0 * wins / trades, 1) if trades else None,
            "net_pnl": round(sum(day_nets), 2),
            "avg_day": round(sum(day_nets) / len(day_nets), 2) if day_nets else None,
            "median_day": round(float(pd.Series(day_nets).median()), 2) if day_nets else None,
            "positive_days_pct": round(100.0 * sum(1 for n in day_nets if n > 0) / len(day_nets), 1) if day_nets
            else None,
            "best_day": round(max(day_nets), 2) if day_nets else None,
            "worst_day": round(min(day_nets), 2) if day_nets else None,
            "profit_factor": round(gw / gl, 2) if gl > 0 else None,
            "max_dd_days": round(dd, 2),
            "avg_r": round(sum(rs) / r_trades, 2) if r_trades else None,
            "stopped_days": sum(1 for x in s if x.get("stopped")),
            "mixed_settings": len({r.get("settings_key") for r in runs}) > 1 or len(balances) > 1,
            "legacy_runs": sum(1 for r in runs if r.get("legacy")),
        })
    return {"rows": out, "dedupe": dedupe, "runs_used": len(used)}


def compare(data_dir: Path, system: str, run_ids: Sequence[str]) -> dict[str, Any]:
    """Equity curves + metrics of several runs (normally one day, several presets)."""
    items = []
    for rid in run_ids:
        r = read_run(data_dir, system, rid)
        items.append({"run_id": rid, "preset": r["meta"].get("preset"),
                      "preset_name_fa": r["meta"].get("preset_name_fa"), "day": r["meta"].get("day"),
                      "start_utc": r["meta"].get("start_utc"), "end_utc": r["meta"].get("end_utc"),
                      "summary": r["summary"]})
    return {"items": items}


__all__ = ["BACKTESTS_DIRNAME", "BLOCK_PREFS", "BacktestError", "TRADE_COLUMNS", "aggregate", "backtests_dir",
           "compare", "day_blocks", "day_info", "delete_run", "fmt_local", "list_runs", "local_to_utc",
           "local_window", "new_run_id", "pick_blocks", "read_run", "summarize", "write_json", "write_trades"]
