"""Order-based trading systems (phase 9): contract, execution core, runner, report and registry.

Importing this package registers the built-in systems (``price_blocks`` and the legacy ``stddev_channel``
adapter) in :data:`alpha_engine.systems.registry.default_registry`.
"""

from .base import BarContext, InputSpec, LoadedInput, RunSpec, TradingSystem
from .execution import SystemSession
from .orders import CancelOrder, ExecutionCosts, PlaceOrder, TradeRecord
from .registry import default_registry
from .runner import SystemRunError, SystemRunResult, run_system_backtest

__all__ = ["BarContext", "CancelOrder", "ExecutionCosts", "InputSpec", "LoadedInput", "PlaceOrder", "RunSpec",
           "SystemRunError", "SystemRunResult", "SystemSession", "TradeRecord", "TradingSystem", "default_registry",
           "run_system_backtest"]
