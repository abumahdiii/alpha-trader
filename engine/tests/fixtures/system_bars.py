"""Hand-made M1 + M15 fixtures for the order-based trading-system tests (no MT5).

An M15 bar is given as a list of up to 15 M1 bars ``(open, high, low, close)``; missing minutes are padded with
flat bars at the last close. M15 bars are aggregated from their M1 bars, so both timeframes always agree.
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
import pandas as pd

from alpha_engine.data.schema import Timeframe, normalize_frame

M1Bar = tuple[float, float, float, float]
DAY = "2026-12-01"  # a Tuesday


def flat(price: float) -> M1Bar:
    return (price, price, price, price)


def frames_from_m15(segments: Sequence[Sequence[M1Bar]], start: str = f"{DAY} 01:00",
                    spread: int = 0) -> dict[Timeframe, pd.DataFrame]:
    t0 = pd.Timestamp(start, tz="UTC")
    m1_rows = []
    for k, seg in enumerate(segments):
        bars = list(seg)
        if not bars:
            raise ValueError("empty M15 segment")
        while len(bars) < 15:
            bars.append(flat(bars[-1][3]))
        if len(bars) > 15:
            raise ValueError("more than 15 M1 bars in one M15 bar")
        for i, (o, h, lo, c) in enumerate(bars):
            assert h >= max(o, c) and lo <= min(o, c), (k, i, (o, h, lo, c))
            m1_rows.append({"time": t0 + pd.Timedelta(minutes=15 * k + i), "open": o, "high": h, "low": lo,
                            "close": c, "tick_volume": 1, "spread": spread, "real_volume": 0})
    m1 = normalize_frame(pd.DataFrame(m1_rows))
    return {Timeframe.M1: m1, Timeframe.M15: aggregate_m15(m1)}


def aggregate_m15(m1: pd.DataFrame) -> pd.DataFrame:
    key = m1["time"].dt.floor("15min")
    agg = m1.groupby(key).agg(open=("open", "first"), high=("high", "max"), low=("low", "min"),
                              close=("close", "last"), tick_volume=("tick_volume", "sum"),
                              spread=("spread", "first"), real_volume=("real_volume", "sum"))
    agg = agg.reset_index().rename(columns={"index": "time"})
    agg.columns = ["time", *agg.columns[1:]]
    return normalize_frame(agg)


def random_walk_frames(seed: int = 7, start: str = f"{DAY} 01:00", minutes: int = 20 * 60, base: float = 3800.0,
                       vol: float = 0.9, spread: int = 32) -> dict[Timeframe, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    t0 = pd.Timestamp(start, tz="UTC")
    rows = []
    price = base
    for i in range(minutes):
        o = price
        c = round(o + float(rng.normal(0.0, vol)), 2)
        h = round(max(o, c) + abs(float(rng.normal(0.0, vol / 2))), 2)
        lo = round(min(o, c) - abs(float(rng.normal(0.0, vol / 2))), 2)
        rows.append({"time": t0 + pd.Timedelta(minutes=i), "open": o, "high": h, "low": lo, "close": c,
                     "tick_volume": 1, "spread": spread if i % 7 else 0, "real_volume": 0})
        price = c
    m1 = normalize_frame(pd.DataFrame(rows))
    return {Timeframe.M1: m1, Timeframe.M15: aggregate_m15(m1)}


def blocks_csv(rows: Sequence[tuple[str, float, float, str]], day: str = DAY, valid_from: str = "00:00",
               valid_to: str = "23:59") -> bytes:
    lines = ["block_id,valid_from,valid_to,upper,lower,importance"]
    for block_id, upper, lower, importance in rows:
        lines.append(f"{block_id},{day} {valid_from},{day} {valid_to},{upper:.2f},{lower:.2f},{importance}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def grid_blocks(day: str = DAY, low: float = 3750.0, high: float = 3850.0, step: float = 10.0) -> bytes:
    rows = []
    colours = ("blue", "red", "blue_red", "none")
    k = 0
    price = low
    while price <= high:
        rows.append((f"G{k:02d}", price + 1.0, price, colours[k % 4]))
        k += 1
        price += step
    return blocks_csv(rows, day=day)
