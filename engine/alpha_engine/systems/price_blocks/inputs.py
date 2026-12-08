"""Blocks CSV of the price-blocks system: parsing, validation and merging.

Format (header required, times are broker server time == UTC, minute resolution)::

    block_id,valid_from,valid_to,upper,lower,importance
    20261130-01,2026-11-30 00:00,2026-11-30 23:59,3806.00,3805.00,blue

* ``importance`` is optional (``blue`` | ``red`` | ``blue_red`` | ``none``; default ``none``).
* ``valid_to`` is INCLUSIVE at minute resolution: ``23:59`` means the block is valid through the whole
  23:59 minute, i.e. working orders expire at 24:00 (``expires_at = valid_to + 1 minute``).
* Blocks of the SAME validity window that overlap or touch (``next.lower <= current.upper``) are merged into
  one (highest upper, lowest lower); the merge is transitive (3660-3661 + 3661-3663 -> 3660-3663). The merged
  id joins the source ids with ``+``, the merged importance is the union of the colours
  (``blue`` + ``red`` -> ``blue_red``; ``none`` adds nothing).

Worked example: ``A 3785/3784 none`` and ``B 3784/3782 red`` (same day) touch at 3784 -> one block
``A+B`` 3785/3782 importance ``red``.
"""

from __future__ import annotations

import csv
import io
import math
from dataclasses import dataclass
from functools import cached_property
from itertools import groupby

import pandas as pd

REQUIRED_COLUMNS = ("block_id", "valid_from", "valid_to", "upper", "lower")
OPTIONAL_COLUMNS = ("importance",)
IMPORTANCE_COLOURS: dict[str, frozenset[str]] = {
    "blue": frozenset({"blue"}),
    "red": frozenset({"red"}),
    "blue_red": frozenset({"blue", "red"}),
    "none": frozenset(),
}
EDGE_EPS = 1e-9


def importance_label(colours: frozenset[str]) -> str:
    if colours >= {"blue", "red"}:
        return "blue_red"
    if colours:
        return next(iter(sorted(colours)))
    return "none"


@dataclass(frozen=True)
class PriceBlock:
    block_id: str
    valid_from: pd.Timestamp
    valid_to: pd.Timestamp
    upper: float
    lower: float
    importance: str
    source_ids: tuple[str, ...]

    @cached_property
    def expires_at(self) -> pd.Timestamp:
        """First instant the block is no longer valid (``valid_to`` is inclusive at minute resolution).

        Cached (the block is immutable): it is read for every block at every decision bar."""
        step = pd.Timedelta(minutes=1) if self.valid_to.second == 0 else pd.Timedelta(seconds=1)
        return self.valid_to + step

    @property
    def colours(self) -> frozenset[str]:
        return IMPORTANCE_COLOURS[self.importance]

    @property
    def merged(self) -> bool:
        return len(self.source_ids) > 1

    @property
    def window(self) -> tuple[pd.Timestamp, pd.Timestamp]:
        return self.valid_from, self.valid_to

    @property
    def day(self) -> str:
        return self.valid_from.strftime("%Y-%m-%d")


@dataclass(frozen=True)
class BlockSet:
    raw: tuple[PriceBlock, ...]
    blocks: tuple[PriceBlock, ...]  # after merging, sorted by (valid_from, lower)

    @property
    def merges(self) -> list[dict[str, object]]:
        by_id = {b.block_id: b for b in self.raw}
        out: list[dict[str, object]] = []
        for b in self.blocks:
            if b.merged:
                out.append({
                    "block_id": b.block_id, "day": b.day, "upper": b.upper, "lower": b.lower,
                    "importance": b.importance,
                    "sources": [{"block_id": s, "upper": by_id[s].upper, "lower": by_id[s].lower,
                                 "importance": by_id[s].importance} for s in b.source_ids],
                })
        return out

    def windows(self) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
        return sorted({b.window for b in self.blocks})


def _parse_time(text: str, row: int, column: str) -> pd.Timestamp:
    try:
        ts = pd.Timestamp(text.strip())
    except (ValueError, TypeError):
        raise ValueError(f"ردیف {row}: زمان «{text}» در ستون {column} قابل خواندن نیست.") from None
    if pd.isna(ts):
        raise ValueError(f"ردیف {row}: ستون {column} خالی است.")
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def _parse_price(text: str, row: int, column: str) -> float:
    try:
        value = float(text.strip())
    except (ValueError, AttributeError):
        raise ValueError(f"ردیف {row}: قیمت «{text}» در ستون {column} عدد نیست.") from None
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"ردیف {row}: قیمت ستون {column} باید عددی مثبت باشد.")
    return value


def parse_blocks_csv(data: bytes) -> tuple[PriceBlock, ...]:
    """Parse and validate the raw CSV bytes (UTF-8, BOM allowed). Raises ``ValueError`` (Persian)."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("فایل بلوک‌ها باید با کدگذاری UTF-8 باشد.") from None
    reader = csv.DictReader(io.StringIO(text))
    header = [h.strip() for h in (reader.fieldnames or [])]
    missing = [c for c in REQUIRED_COLUMNS if c not in header]
    if missing:
        raise ValueError(f"ستون‌های لازم در فایل بلوک‌ها نیست: {', '.join(missing)}.")
    unknown = [c for c in header if c not in REQUIRED_COLUMNS + OPTIONAL_COLUMNS]
    if unknown:
        raise ValueError(f"ستون ناشناخته در فایل بلوک‌ها: {', '.join(unknown)}.")
    blocks: list[PriceBlock] = []
    seen: set[str] = set()
    for n, raw in enumerate(reader, start=2):
        row = {(k or "").strip(): (v or "").strip() for k, v in raw.items()}
        if not any(row.values()):
            continue
        block_id = row["block_id"]
        if not block_id:
            raise ValueError(f"ردیف {n}: block_id خالی است.")
        if block_id in seen:
            raise ValueError(f"ردیف {n}: block_id «{block_id}» تکراری است.")
        seen.add(block_id)
        valid_from = _parse_time(row["valid_from"], n, "valid_from")
        valid_to = _parse_time(row["valid_to"], n, "valid_to")
        if valid_to < valid_from:
            raise ValueError(f"ردیف {n} ({block_id}): valid_to قبل از valid_from است.")
        upper = _parse_price(row["upper"], n, "upper")
        lower = _parse_price(row["lower"], n, "lower")
        if upper < lower:
            raise ValueError(f"ردیف {n} ({block_id}): upper ({upper}) کمتر از lower ({lower}) است.")
        importance = (row.get("importance") or "none").lower()
        if importance not in IMPORTANCE_COLOURS:
            raise ValueError(f"ردیف {n} ({block_id}): importance «{importance}» نامعتبر است "
                             f"(مجاز: {', '.join(IMPORTANCE_COLOURS)}).")
        blocks.append(PriceBlock(block_id=block_id, valid_from=valid_from, valid_to=valid_to, upper=upper,
                                 lower=lower, importance=importance, source_ids=(block_id,)))
    if not blocks:
        raise ValueError("فایل بلوک‌ها هیچ ردیفی ندارد.")
    return tuple(blocks)


def merge_blocks(blocks: tuple[PriceBlock, ...] | list[PriceBlock]) -> tuple[PriceBlock, ...]:
    """Merge overlapping or touching blocks that share the same validity window (see module docstring)."""
    out: list[PriceBlock] = []
    ordered = sorted(blocks, key=lambda b: (b.valid_from, b.valid_to, b.lower, b.upper, b.block_id))
    for _, group_iter in groupby(ordered, key=lambda b: (b.valid_from, b.valid_to)):
        group = list(group_iter)
        current: list[PriceBlock] = [group[0]]
        upper = group[0].upper
        for block in group[1:]:
            if block.lower <= upper + EDGE_EPS:
                current.append(block)
                upper = max(upper, block.upper)
            else:
                out.append(_combine(current))
                current, upper = [block], block.upper
        out.append(_combine(current))
    return tuple(out)


def _combine(parts: list[PriceBlock]) -> PriceBlock:
    if len(parts) == 1:
        return parts[0]
    ids = tuple(sorted(i for p in parts for i in p.source_ids))
    colours: frozenset[str] = frozenset().union(*(p.colours for p in parts))
    return PriceBlock(block_id="+".join(ids), valid_from=parts[0].valid_from, valid_to=parts[0].valid_to,
                      upper=max(p.upper for p in parts), lower=min(p.lower for p in parts),
                      importance=importance_label(colours), source_ids=ids)


def combine_block_sets(sets: list[BlockSet]) -> BlockSet:
    """Concatenate several block files (e.g. one per week); a block_id may appear only once overall."""
    raw = tuple(b for bs in sets for b in bs.raw)
    seen: set[str] = set()
    duplicates = sorted({b.block_id for b in raw if b.block_id in seen or seen.add(b.block_id)})
    if duplicates:
        raise ValueError(f"block_id تکراری بین فایل‌های بلوک: {', '.join(duplicates[:10])}"
                         + (" ..." if len(duplicates) > 10 else ""))
    return BlockSet(raw=raw, blocks=merge_blocks(raw))


def load_block_set(data: bytes) -> BlockSet:
    raw = parse_blocks_csv(data)
    return BlockSet(raw=raw, blocks=merge_blocks(raw))


__all__ = ["BlockSet", "IMPORTANCE_COLOURS", "PriceBlock", "combine_block_sets", "importance_label", "load_block_set", "merge_blocks",
           "parse_blocks_csv"]
