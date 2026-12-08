"""The order-based ``TradingSystem`` contract (phase 9).

A trading system is a deterministic state machine driven by the execution core
(:mod:`alpha_engine.systems.execution`):

* :meth:`TradingSystem.new_state` builds the mutable per-run state from validated params, parsed inputs
  and the :class:`RunSpec`.
* :meth:`TradingSystem.on_bar_close` is called once per CLOSED ``decision_timeframe`` bar with a
  :class:`BarContext` that exposes only data known at that moment (closed bars of every timeframe up to
  the decision time, the system's own working orders and open positions). It returns actions.
* :meth:`TradingSystem.on_event` is told about fills, exits, cancellations and expiries (between decision
  closes, on the ``fill_timeframe`` path) and may return actions as well (they take effect from the next
  fill bar).

The very same contract is meant for live use: a live runner feeds newly closed bars through the same
core and turns ``PlaceOrder`` actions into *suggestions* (never real orders, signal-only rule).

This contract lives next to (not instead of) the single-position H1 ``Strategy`` contract of system 1,
which is untouched; see :mod:`alpha_engine.systems.legacy`.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar

import numpy as np
import pandas as pd

from ..data.schema import Timeframe
from ..data.symbols import SymbolSpec
from ..strategy.params import ParamSchema, ParamValue
from .orders import Action, Event, ExecutionCosts, OrderView, PositionView

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


@dataclass(frozen=True)
class InputSpec:
    """An external input file of a system (e.g. a CSV of hand-drawn price blocks)."""

    name: str
    title_fa: str
    description_fa: str = ""
    format: str = "csv"
    columns: tuple[str, ...] = ()
    required: bool = True


@dataclass(frozen=True)
class LoadedInput:
    """A parsed input plus its provenance (sha256 of the raw bytes)."""

    name: str
    source: str
    sha256: str
    size: int
    value: Any
    files: tuple[dict[str, Any], ...] = ()  # per-file provenance {"source", "sha256", "size"} (multi-file inputs)


@dataclass(frozen=True)
class RunSpec:
    """What a run is about (given to ``new_state``)."""

    symbol: str
    start: pd.Timestamp
    end: pd.Timestamp
    variant: str
    costs: ExecutionCosts


class BarContext:
    """Everything a system may look at when a decision bar closes -- and nothing from the future.

    ``bars(tf)`` returns the CLOSED bars of ``tf`` (``open_time + tf.delta <= now``); the frames are sliced
    lazily and cached per call. ``bar`` is the decision bar that just closed. ``balance`` is the CLOSED account
    balance (initial + closed net PnL) and ``entries_blocked`` is True while the daily account guard of the core
    refuses new orders (see :mod:`alpha_engine.systems.account`).
    """

    __slots__ = ("now", "symbol", "decision_timeframe", "index", "bar", "pending", "positions", "balance",
                 "entries_blocked", "_frames", "_close_ns", "_cache")

    def __init__(self, *, now: pd.Timestamp, symbol: str, decision_timeframe: Timeframe, index: int,
                 bar: Mapping[str, Any], pending: Sequence[OrderView], positions: Sequence[PositionView],
                 frames: Mapping[Timeframe, pd.DataFrame], close_ns: Mapping[Timeframe, np.ndarray],
                 balance: float = 1000.0, entries_blocked: bool = False) -> None:
        self.now = now
        self.balance = float(balance)
        self.entries_blocked = bool(entries_blocked)
        self.symbol = symbol
        self.decision_timeframe = decision_timeframe
        self.index = index
        self.bar = dict(bar)
        self.pending = tuple(pending)
        self.positions = tuple(positions)
        self._frames = frames
        self._close_ns = close_ns
        self._cache: dict[Timeframe, pd.DataFrame] = {}

    def bars(self, timeframe: Timeframe | str | None = None) -> pd.DataFrame:
        tf = self.decision_timeframe if timeframe is None else Timeframe.parse(timeframe)
        if tf not in self._cache:
            frame = self._frames.get(tf)
            if frame is None:
                raise KeyError(f"timeframe {tf.value} is not loaded for this system")
            k = int(np.searchsorted(self._close_ns[tf], self.now.value, side="right"))
            self._cache[tf] = frame.iloc[:k]
        return self._cache[tf]


class TradingSystem(ABC):
    """Base class of every order-based trading system (instances are stateless; state lives in ``new_state``)."""

    kind: ClassVar[str] = "orders"
    name: ClassVar[str]
    version: ClassVar[int]
    title_fa: ClassVar[str]
    description_fa: ClassVar[str] = ""
    symbols: ClassVar[tuple[str, ...] | None] = None  # None = any symbol
    timeframes: ClassVar[tuple[Timeframe, ...]]
    decision_timeframe: ClassVar[Timeframe]
    fill_timeframe: ClassVar[Timeframe]
    param_schema: ClassVar[ParamSchema]
    inputs: ClassVar[tuple[InputSpec, ...]] = ()
    variants: ClassVar[Mapping[str, Mapping[str, ParamValue]]] = {"Base": {}}
    variant_titles_fa: ClassVar[Mapping[str, str]] = {}
    # Named variants the LIVE suggestion runner may use (``alpha_engine.systems.live``); every other variant is
    # backtest-only. Empty = the system cannot run live.
    live_presets: ClassVar[tuple[str, ...]] = ()

    # ----------------------------------------------------------------------------------- metadata
    @classmethod
    def check_definition(cls) -> None:
        """Raise ``TypeError`` when the class does not satisfy the contract (used by the registry)."""
        if not isinstance(getattr(cls, "name", None), str) or not NAME_RE.match(cls.name):
            raise TypeError(f"{cls.__name__}.name must match {NAME_RE.pattern}")
        version = getattr(cls, "version", None)
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise TypeError(f"{cls.__name__}.version must be an int >= 1")
        if not isinstance(getattr(cls, "title_fa", None), str) or not cls.title_fa.strip():
            raise TypeError(f"{cls.__name__}.title_fa must be non-empty")
        if not isinstance(getattr(cls, "param_schema", None), ParamSchema):
            raise TypeError(f"{cls.__name__}.param_schema must be a ParamSchema")
        tfs = getattr(cls, "timeframes", None)
        if not tfs or not all(isinstance(t, Timeframe) for t in tfs):
            raise TypeError(f"{cls.__name__}.timeframes must be a non-empty tuple of Timeframe")
        if cls.decision_timeframe not in tfs or cls.fill_timeframe not in tfs:
            raise TypeError(f"{cls.__name__}: decision/fill timeframes must be listed in timeframes")
        if cls.fill_timeframe.seconds > cls.decision_timeframe.seconds:
            raise TypeError(f"{cls.__name__}: fill_timeframe must not be coarser than decision_timeframe")
        if "Base" not in cls.variants:
            raise TypeError(f"{cls.__name__}.variants must contain 'Base'")
        presets = getattr(cls, "live_presets", ())
        if not isinstance(presets, tuple) or not all(isinstance(n, str) for n in presets):
            raise TypeError(f"{cls.__name__}.live_presets must be a tuple of variant names")
        unknown = [n for n in presets if n not in cls.variants]
        if unknown:
            raise TypeError(f"{cls.__name__}.live_presets are not variants: {unknown}")
        for vname, overrides in cls.variants.items():
            _, errors = cls.param_schema.validate(dict(overrides))
            if errors:
                raise TypeError(f"{cls.__name__} variant {vname!r} is invalid: {errors}")

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name, "version": self.version, "kind": self.kind, "title_fa": self.title_fa,
            "description_fa": self.description_fa,
            "symbols": None if self.symbols is None else list(self.symbols),
            "timeframes": [t.value for t in self.timeframes],
            "decision_timeframe": self.decision_timeframe.value, "fill_timeframe": self.fill_timeframe.value,
            "params": self.param_schema.to_list(),
            "inputs": [{"name": i.name, "title_fa": i.title_fa, "format": i.format, "columns": list(i.columns),
                        "required": i.required} for i in self.inputs],
            "variants": {k: dict(v) for k, v in self.variants.items()},
            "variant_titles_fa": dict(self.variant_titles_fa),
            "live_presets": list(self.live_presets),
        }

    # --------------------------------------------------------------------------------- parameters
    def resolve_params(self, variant: str | None = None,
                       overrides: Mapping[str, Any] | None = None) -> tuple[dict[str, ParamValue], list[str]]:
        """Variant preset (``Base`` by default) overlaid with explicit ``overrides``, validated."""
        name = variant or "Base"
        if name not in self.variants:
            known = "، ".join(self.variants)
            return {}, [f"نسخه ناشناخته «{name}». نسخه‌های موجود: {known}."]
        merged: dict[str, Any] = dict(self.variants[name])
        merged.update(overrides or {})
        return self.param_schema.validate(merged)

    # ------------------------------------------------------------------------------------- inputs
    def load_input(self, name: str, data: bytes, source: str) -> Any:
        """Parse the raw bytes of input ``name``; raise ``ValueError`` with a Persian message on bad data."""
        raise ValueError(f"سیستم {self.name} ورودی «{name}» ندارد.")

    def combine_inputs(self, name: str, values: Sequence[Any]) -> Any:
        """Combine the parsed values of several files given for the same input (default: one file only)."""
        if len(values) == 1:
            return values[0]
        raise ValueError(f"ورودی «{name}» فقط یک فایل می‌پذیرد.")

    def input_notes(self, inputs: Mapping[str, LoadedInput]) -> dict[str, Any]:
        """Extra facts about the parsed inputs worth reporting (e.g. merged blocks)."""
        return {}

    # ---------------------------------------------------------------------------------- run hooks
    def default_costs(self, params: Mapping[str, Any], spec: SymbolSpec | None) -> ExecutionCosts:
        if spec is None:
            return ExecutionCosts()
        return ExecutionCosts(contract_size=spec.trade_contract_size, point=spec.point, digits=spec.digits)

    def preflight(self, params: Mapping[str, Any], inputs: Mapping[str, LoadedInput],
                  frames: Mapping[Timeframe, pd.DataFrame], run: RunSpec) -> list[str]:
        """System-specific sanity checks before a run; return Persian error messages (empty = OK)."""
        return []

    def live_readiness(self, params: Mapping[str, Any], inputs: Mapping[str, LoadedInput], start: pd.Timestamp,
                       end: pd.Timestamp) -> list[str]:
        """Can a LIVE session run on ``[start, end)`` with these inputs? Persian refusal messages (empty = OK)."""
        return []

    def assumptions_fa(self, params: Mapping[str, Any]) -> list[str]:
        return []

    def state_notes(self, state: Any) -> dict[str, Any]:
        """JSON-friendly facts about a finished run's state (e.g. counts of orders a rule refused)."""
        return {}

    @abstractmethod
    def new_state(self, params: Mapping[str, Any], inputs: Mapping[str, LoadedInput], run: RunSpec) -> Any:
        """Fresh mutable state of one run."""

    @abstractmethod
    def on_bar_close(self, state: Any, ctx: BarContext) -> list[Action]:
        """Decide at the close of a decision bar (closed data only)."""

    def on_event(self, state: Any, event: Event) -> list[Action]:
        """Fill / exit / cancel / expire notification. May return actions (effective from the next fill bar)."""
        return []


SystemFactory = Callable[[], TradingSystem]

__all__ = ["BarContext", "InputSpec", "LoadedInput", "NAME_RE", "RunSpec", "SystemFactory", "TradingSystem"]
