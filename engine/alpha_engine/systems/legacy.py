"""Thin adapter listing system 1 (``stddev_channel``) in the trading-system registry.

System 1 keeps its own single-position H1 ``Strategy`` contract, simulator and live path; nothing here changes
them. The adapter only exposes metadata and points at the existing backtest entry point
(:func:`alpha_engine.backtest.runner.run_backtest`).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..strategy.base import Strategy


@dataclass(frozen=True)
class LegacyStrategySystem:
    strategy_cls: type[Strategy]
    kind: str = "legacy"

    @property
    def name(self) -> str:
        return self.strategy_cls.name

    @property
    def version(self) -> int:
        return self.strategy_cls.version

    @property
    def title_fa(self) -> str:
        return self.strategy_cls.title_fa

    @property
    def run_backtest(self) -> Callable[..., Any]:
        from ..backtest.runner import run_backtest  # the unchanged system-1 runner

        return run_backtest

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "version": self.version, "kind": self.kind, "title_fa": self.title_fa,
                "description_fa": "سیستم ۱؛ بک‌تست و سیگنال لایو از مسیر فعلی (قرارداد Strategy تک‌پوزیشنی H1).",
                "timeframes": ["H1", "H4"], "decision_timeframe": "H1",
                "params": self.strategy_cls.param_schema.to_list(),
                "backtest_entry": "alpha_engine.backtest.runner.run_backtest"}


def stddev_channel_system() -> LegacyStrategySystem:
    from ..strategies.stddev_channel import StdDevChannelStrategy

    return LegacyStrategySystem(StdDevChannelStrategy)


__all__ = ["LegacyStrategySystem", "stddev_channel_system"]
