"""Mutable per-run state of the price-blocks system (one :class:`BlockState` per merged block)."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any, Literal

from .inputs import PriceBlock

PriceSide = Literal["above", "below"]
BreakDir = Literal["up", "down"]


@dataclass
class BlockState:
    block: PriceBlock
    side: PriceSide | None = None  # from the last closed decision bar outside the block (None = not known yet)
    active: bool = False  # valid_from reached (a decision bar inside the validity was seen)
    expired: bool = False
    broken_dir: BreakDir | None = None  # None = "normal" (S1); up/down = "broken", S2 pullback pending
    s2_placed: bool = False  # the one S2 order of the current breakout was placed
    armed: bool = True  # S1 re-entry gate (disarmed after every closed trade until the rearm close)
    pending_order: str | None = None
    pending_tag: str | None = None
    open_position: int | None = None
    open_tag: str | None = None
    s1_fills: int = 0
    breakouts: int = 0
    # v5 entry ladder: extra legs of the current signal (the first leg is pending_order/open_position)
    ladder_orders: list[str] = field(default_factory=list)  # working extra-leg orders
    ladder_positions: list[int] = field(default_factory=list)  # open extra-leg positions
    # v12 mixed style with split_free_block: open quick parts that no longer keep the block busy
    quick_positions: list[int] = field(default_factory=list)
    signal_id: str | None = None  # current signal group (all legs)
    final_sl: float | None = None  # step2: SL of the deepest leg (a decision close beyond it ends the signal)
    final_side: str | None = None  # step2: the signal's side (buy/sell)
    group_net: float = 0.0  # net P&L of the closed legs of the current signal
    pyramided: bool = False  # the pyramid add-on of the current signal was issued
    pending_buy: bool | None = None  # pending mode (v8): side of the current two-limit signal
    split_vols: list[float] = field(default_factory=list)  # v16 ladder_split: volumes of the extra legs being placed

    @property
    def busy(self) -> bool:
        """A leg of the current signal is still working or open."""
        return (self.pending_order is not None or self.open_position is not None or bool(self.ladder_orders)
                or bool(self.ladder_positions))


@dataclass
class ExitPart:
    """One part of a split order (v14 SL steps): parts of the same entry share ``root`` (the original order id)."""

    root: str
    level: float | None  # its TP in R (None = runner / trailed part)
    sl_after_r: float  # SL of the remaining parts once this part's TP was hit, in R from the entry
    tp_reason: str
    position_id: int | None = None
    entry: float = 0.0
    sl: float | None = None
    sign: int = 1


@dataclass
class PriceBlocksState:
    params: dict[str, Any]
    variant: str
    blocks: list[BlockState]
    by_id: dict[str, BlockState] = field(default_factory=dict)
    order_seq: int = 0
    # trend filter (variant C): direction of the current streak of consecutive breakouts and its length
    streak_dir: BreakDir | None = None
    streak: int = 0
    breakout_log: list[dict[str, Any]] = field(default_factory=list)
    # daily loss cap (variant E), UTC days
    loss_day: dt.date | None = None
    day_losses: int = 0
    day_consecutive_losses: int = 0
    halted_days: list[dt.date] = field(default_factory=list)
    day_signals: dict[dt.date, int] = field(default_factory=dict)  # v10 max_signals_per_day
    quick_ids: set[str] = field(default_factory=set)  # v11/v12 order ids of the quick parts (mixed style)
    exit_parts: dict[str, ExitPart] = field(default_factory=dict)  # v14: order id -> part (only with SL steps)
    skipped: dict[str, int] = field(default_factory=dict)  # reason -> count (orders not placed by a rule)
    contract_size: float = 100.0
    digits: int = 2
    last_balance: float = 1000.0  # closed balance seen at the last sizing (pyramid add-ons size with it)
    last_atr: float | None = None  # v16 ATR trail: ATR of the closed M15 bars at the last decision

    def __post_init__(self) -> None:
        self.by_id = {b.block.block_id: b for b in self.blocks}

    def next_order_id(self, tag: str, block_id: str) -> str:
        self.order_seq += 1
        return f"{tag}-{block_id}-{self.order_seq}"

    @property
    def trend(self) -> BreakDir | None:
        return self.streak_dir if self.streak >= 2 else None

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1


__all__ = ["BlockState", "BreakDir", "ExitPart", "PriceBlocksState", "PriceSide"]
