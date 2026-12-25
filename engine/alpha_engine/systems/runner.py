"""Backtest runner for order-based trading systems (``run_system_backtest``).

Steps: resolve the variant/params, load inputs (sha256 of the raw bytes), load the cached OHLCV of every
timeframe the system needs for ``[start, end)``, run the preflight checks (data coverage + the system's own
sanity hook, Persian errors, nothing is simulated on bad data), drive a
:class:`~alpha_engine.systems.execution.SystemSession` over the whole window and return a
:class:`SystemRunResult` with full provenance (system name/version, params + hash, inputs sha256, data
fingerprint per timeframe, cost model, assumptions).
"""

from __future__ import annotations

from collections import Counter

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ..data.cache import OhlcvCache
from ..data.schema import Timeframe, iso_z
from ..data.symbols import SymbolSpec
from ..logging_setup import get_logger, is_dev_mode
from ..strategy.params import params_hash
from .base import LoadedInput, RunSpec, TradingSystem
from .execution import SystemSession, time_ns
from .news_pause import EntryFilter
from .orders import ExecutionCosts, TradeRecord

logger = get_logger(__name__)


class SystemRunError(ValueError):
    """A run cannot start; ``messages_fa`` are shown to the user as-is."""

    def __init__(self, messages_fa: Sequence[str]) -> None:
        self.messages_fa = list(messages_fa)
        super().__init__("\n".join(self.messages_fa))


@dataclass
class SystemRunResult:
    system_name: str
    system_version: int
    system_title_fa: str
    variant: str
    variant_title_fa: str
    symbol: str
    start: pd.Timestamp
    end: pd.Timestamp
    params: dict[str, Any]
    params_hash: str
    inputs: dict[str, dict[str, Any]]
    data: dict[str, dict[str, Any]]
    costs: dict[str, Any]
    trades: list[TradeRecord]
    max_concurrent: int
    decision_bars: int
    fill_bars: int
    fallback_fill_bars: int
    orders_placed: int
    initial_balance: float = 1000.0
    final_balance: float = 1000.0
    guard_stopped_days: dict[str, str] = field(default_factory=dict)  # UTC day -> "loss" | "profit"
    assumptions_fa: list[str] = field(default_factory=list)
    notes: dict[str, Any] = field(default_factory=dict)

    @property
    def ambiguous_count(self) -> int:
        return sum(1 for t in self.trades if t.ambiguous)

    @property
    def merged_blocks(self) -> list[dict[str, Any]]:
        return list(self.notes.get("merged_blocks", []))

    def identity(self) -> dict[str, Any]:
        return {
            "system": self.system_name, "system_version": self.system_version, "variant": self.variant,
            "symbol": self.symbol, "start_utc": iso_z(self.start), "end_utc": iso_z(self.end),
            "params": self.params, "params_hash": self.params_hash, "inputs": self.inputs, "data": self.data,
            "costs": self.costs, "initial_balance": self.initial_balance,
        }

    @property
    def stopped_days(self) -> list[str]:
        """UTC days on which a daily stop (account guard or variant E's loss count) halted new entries."""
        return sorted(set(self.guard_stopped_days) | set(self.notes.get("halted_days", [])))


# ------------------------------------------------------------------------------------------- helpers

def utc(value: str | pd.Timestamp) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


InputSource = Path | str | bytes | LoadedInput | Sequence[Path | str | bytes]


def load_inputs(system: TradingSystem, sources: Mapping[str, InputSource]) -> dict[str, LoadedInput]:
    """Read + parse every input of ``system`` (raises :class:`SystemRunError` on missing/invalid inputs).

    An input may be given as several files (a list); each is parsed and the system's ``combine_inputs`` joins them.
    The recorded sha256 is the file's own for one file, else the sha256 of the per-file digests joined by a newline.
    """
    errors: list[str] = []
    out: dict[str, LoadedInput] = {}
    known = {spec.name for spec in system.inputs}
    for name in sources:
        if name not in known:
            errors.append(f"سیستم {system.name} ورودی «{name}» ندارد (ورودی‌ها: {', '.join(sorted(known)) or '-'}).")
    for spec in system.inputs:
        src = sources.get(spec.name)
        if src is None:
            if spec.required:
                errors.append(f"ورودی «{spec.title_fa}» ({spec.name}) داده نشده است.")
            continue
        if isinstance(src, LoadedInput):
            out[spec.name] = src
            continue
        items = list(src) if isinstance(src, (list, tuple)) else [src]
        files: list[dict[str, Any]] = []
        values: list[Any] = []
        for k, item in enumerate(items, start=1):
            if isinstance(item, bytes):
                data, label = item, f"<{spec.name}#{k}>" if len(items) > 1 else f"<{spec.name}>"
            else:
                path = Path(item)
                if not path.is_file():
                    errors.append(f"فایل ورودی «{spec.name}» پیدا نشد: {path}")
                    continue
                data, label = path.read_bytes(), str(path)
            try:
                values.append(system.load_input(spec.name, data, label))
            except ValueError as exc:
                errors.append(f"ورودی «{spec.name}» ({label}): {exc}")
                continue
            files.append({"source": label, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)})
        if not values or len(values) != len(items):
            continue
        try:
            value = system.combine_inputs(spec.name, values)
        except ValueError as exc:
            errors.append(f"ورودی «{spec.name}»: {exc}")
            continue
        joined = "\n".join(f["sha256"] for f in files)
        digest = files[0]["sha256"] if len(files) == 1 else hashlib.sha256(joined.encode("ascii")).hexdigest()
        out[spec.name] = LoadedInput(name=spec.name, source=";".join(f["source"] for f in files), sha256=digest,
                                     size=sum(f["size"] for f in files), value=value, files=tuple(files))
    if errors:
        raise SystemRunError(errors)
    return out


def load_frames(cache: OhlcvCache, symbol: str, timeframes: Sequence[Timeframe], start: pd.Timestamp,
                end: pd.Timestamp) -> dict[Timeframe, pd.DataFrame]:
    """Cached bars of each timeframe with open time in ``[start, end)``."""
    frames: dict[Timeframe, pd.DataFrame] = {}
    errors: list[str] = []
    for tf in timeframes:
        cached = cache.read(symbol, tf)
        if cached is None:
            errors.append(f"داده {symbol} {tf.value} در کش نیست. اول تاریخچه را بگیرید "
                          f"(fetch_history --symbols {symbol} --timeframes {tf.value}).")
            continue
        frame, _ = cached
        mask = (frame["time"] >= start) & (frame["time"] < end)
        frames[tf] = frame.loc[mask].reset_index(drop=True)
    if errors:
        raise SystemRunError(errors)
    return frames


def check_coverage(frames: Mapping[Timeframe, pd.DataFrame], start: pd.Timestamp, end: pd.Timestamp) -> list[str]:
    """Every timeframe must have bars on every weekday (Mon-Fri, UTC) of ``[start, end)``."""
    errors: list[str] = []
    days = pd.date_range(start.normalize(), (end - pd.Timedelta(microseconds=1)).normalize(), freq="D", tz="UTC")
    weekdays = [d for d in days if d.weekday() < 5]
    for tf, frame in frames.items():
        if frame.empty:
            errors.append(f"داده {tf.value} در بازه {start:%Y-%m-%d} تا {end:%Y-%m-%d} خالی است.")
            continue
        have = set(frame["time"].dt.normalize())
        missing = [d.strftime("%Y-%m-%d") for d in weekdays if d not in have]
        if missing:
            errors.append(f"داده {tf.value} برای این روزهای کاری هیچ کندلی ندارد: {', '.join(missing)} "
                          "(کش را به‌روز کنید یا بازه را عوض کنید).")
    return errors


def data_fingerprint(frame: pd.DataFrame) -> dict[str, Any]:
    h = hashlib.sha256()
    h.update(time_ns(frame).tobytes())
    for col in ("open", "high", "low", "close"):
        h.update(frame[col].to_numpy(dtype=np.float64).tobytes())
    h.update(frame["spread"].to_numpy(dtype=np.int64).tobytes() if "spread" in frame.columns else b"")
    nonzero = int((frame["spread"] > 0).sum()) if "spread" in frame.columns else 0
    return {"rows": int(len(frame)), "first_bar_utc": iso_z(frame["time"].iloc[0]) if len(frame) else None,
            "last_bar_utc": iso_z(frame["time"].iloc[-1]) if len(frame) else None, "sha256": h.hexdigest(),
            "bars_with_spread": nonzero}


# -------------------------------------------------------------------------------------------- runner

def run_system_backtest(
    system: TradingSystem,
    symbol: str,
    start: str | pd.Timestamp,
    end: str | pd.Timestamp,
    *,
    inputs: Mapping[str, InputSource],
    variant: str | None = None,
    params: Mapping[str, Any] | None = None,
    cost: ExecutionCosts | None = None,
    cache: OhlcvCache | None = None,
    frames: Mapping[Timeframe, pd.DataFrame] | None = None,
    symbol_spec: SymbolSpec | None = None,
    news_pause: EntryFilter | None = None,
    entries_until: str | pd.Timestamp | None = None,
) -> SystemRunResult:
    """Run one system x variant over ``[start, end)`` (UTC). Raises :class:`SystemRunError` on bad setup.

    ``news_pause`` (P9, default off): the entry filter of :mod:`alpha_engine.systems.news_pause`; its provenance and
    the number of refused signals are stored in ``notes["news_pause"]``. ``entries_until`` (default off): no new entry
    from that time on, open positions run on to ``end`` (``notes["entries_until"]``)."""
    start_ts, end_ts = utc(start), utc(end)
    if end_ts <= start_ts:
        raise SystemRunError(["پایان بازه باید بعد از شروع آن باشد."])
    if system.symbols is not None and symbol not in system.symbols:
        raise SystemRunError([f"سیستم {system.name} فقط برای این نمادهاست: {', '.join(system.symbols)}."])
    variant_name = variant or "Base"
    clean, errors = system.resolve_params(variant_name, params)
    if errors:
        raise SystemRunError(errors)
    loaded = load_inputs(system, inputs)

    if frames is None:
        if cache is None:
            raise SystemRunError(["نه کش داده داده شده و نه داده قیمت."])
        frames = load_frames(cache, symbol, system.timeframes, start_ts, end_ts)
    else:
        frames = {tf: f.loc[(f["time"] >= start_ts) & (f["time"] < end_ts)].reset_index(drop=True)
                  for tf, f in frames.items()}
        missing = [tf.value for tf in system.timeframes if tf not in frames]
        if missing:
            raise SystemRunError([f"داده این تایم‌فریم‌ها داده نشده: {', '.join(missing)}."])
    if symbol_spec is None and cache is not None:
        spec_entry = cache.read_spec(symbol)
        symbol_spec = spec_entry[0] if spec_entry else None
    costs = cost or system.default_costs(clean, symbol_spec)
    run = RunSpec(symbol=symbol, start=start_ts, end=end_ts, variant=variant_name, costs=costs)

    problems = check_coverage({tf: frames[tf] for tf in system.timeframes}, start_ts, end_ts)
    if not problems:
        problems = system.preflight(clean, loaded, frames, run)
    if problems:
        raise SystemRunError(problems)

    dev = is_dev_mode()
    if dev:
        logger.debug("system run %s v%d variant=%s %s %s..%s params=%s costs=%s", system.name, system.version,
                     variant_name, symbol, start_ts, end_ts, clean, costs.to_dict())
    session = SystemSession(system, clean, loaded, run, entry_filter=news_pause,
                            entries_until=None if entries_until is None else utc(entries_until))
    session.sync(frames, end_ts)
    session.finish(frames, end_ts)

    assumptions = list(system.assumptions_fa(clean))
    if symbol_spec is None:
        assumptions.append(f"مشخصات نماد {symbol} در کش نبود؛ point={costs.point:g} و digits={costs.digits} فرض شد.")
    elif abs(symbol_spec.trade_contract_size - costs.contract_size) > 1e-9:
        assumptions.append(f"اندازه قرارداد بروکر {symbol_spec.trade_contract_size:g} است ولی طبق سند "
                           f"{costs.contract_size:g} به کار رفت.")
    if session.fallback_fill_bars:
        assumptions.append(f"{session.fallback_fill_bars} کندل {system.decision_timeframe.value} بدون داده "
                           f"{system.fill_timeframe.value} بود و خودش به‌عنوان کندل اجرا به کار رفت.")
    if costs.zero_cost:
        assumptions.append("این اجرا بدون هزینه (اسپرد جایگزین و کمیسیون صفر) است.")

    notes = dict(system.input_notes(loaded))
    notes.update(system.state_notes(session.state))
    notes["cancelled_orders"] = sum(1 for e in session.events if type(e).__name__ == "Cancelled")
    notes["expired_orders"] = sum(1 for e in session.events if type(e).__name__ == "Expired")
    notes["guard_refused_orders"] = session.guard_refused
    if entries_until is not None:
        notes["entries_until"] = {"utc": utc(entries_until).isoformat(), "refused_orders": session.entry_end_refused}
    if news_pause is not None:
        notes["news_pause"] = {**news_pause.describe(), "refused_orders": session.pause_refused}
        if hasattr(news_pause, "review"):  # P13: the AI news layer's own counts, by cancel reason
            notes["ai_news"] = {"refused_orders": session.ai_refused, "reduced_orders": session.ai_reduced,
                                "reasons": dict(sorted(Counter(
                                    e.reason for e in session.events if type(e).__name__ == "Cancelled"
                                    and str(getattr(e, "reason", "")).startswith("ai_")).items()))}
        if not news_pause.describe().get("covered", True):
            assumptions.append("برای بخشی از این بازه رویداد تقویم اقتصادی در دست نبود؛ توقف خبری آنجا اثری نداشت.")
    result = SystemRunResult(
        system_name=system.name, system_version=system.version, system_title_fa=system.title_fa,
        variant=variant_name, variant_title_fa=system.variant_titles_fa.get(variant_name, variant_name),
        symbol=symbol, start=start_ts, end=end_ts, params=clean, params_hash=params_hash(clean),
        inputs={k: {"source": v.source, "sha256": v.sha256, "size": v.size, "files": list(v.files)}
                for k, v in loaded.items()},
        data={tf.value: data_fingerprint(frames[tf]) for tf in system.timeframes},
        costs=costs.to_dict(), trades=list(session.trades), max_concurrent=session.max_concurrent,
        decision_bars=session.decision_bars, fill_bars=session.fill_bars,
        fallback_fill_bars=session.fallback_fill_bars, orders_placed=session.orders_placed,
        initial_balance=session.account.initial_balance, final_balance=session.balance,
        guard_stopped_days={d.isoformat(): r for d, r in sorted(session.guard.stopped.items())},
        assumptions_fa=assumptions, notes=notes)
    if dev:
        logger.debug("system run done %s %s: trades=%d ambiguous=%d max_concurrent=%d decisions=%d fills=%d",
                     system.name, variant_name, len(result.trades), result.ambiguous_count, result.max_concurrent,
                     result.decision_bars, result.fill_bars)
    return result


__all__ = ["SystemRunError", "SystemRunResult", "check_coverage", "data_fingerprint", "load_frames", "load_inputs",
           "run_system_backtest", "utc"]
