"""The FIXED risk order of the live presets (P13): the AI layer may only switch to a strictly LOWER tier.

Defined in code on purpose (not in the settings, not by the model): the safety cap must not depend on anything the
model, a feed or a settings file could change. Tiers, lowest risk first, derived from the preset definitions in
:mod:`alpha_engine.systems.price_blocks.system` and the backtests in ``price-blocks-system.md``:

====  ===========================  ======================================================================================
tier  presets                      why
====  ===========================  ======================================================================================
0     مبتدی (Live1), محتاط (Live2)  fixed minimum lot 0.01 (about 0.2 % risk at 2500), confirmed market entry, TP 1.5R;
                                   محتاط adds the early exit and a 10 % open-risk cap. Same tier: no switch between them
1     شاهین, ترکیبی                risk-based 2 %, ONE confirmed entry, half of the volume at a fixed 1.5R TP, round-number
                                   filter (fewer signals); W47-W51 drawdown 29.7 % vs 42.6 % for پرریسک. Same params
2     کمین (Live3-NC)              2 % shared by two pre-placed limits; trailing without TP
3     حرفه‌ای (Live3-E2)            2 % on market + edge limit; trailing without TP
4     صبور (Live3-S2)              2 % with 2/3 of it on a limit 3 $ deeper and a 3 $ wider SL; "drawdown can be high"
5     پرریسک (Live3-R)             2 % on one market entry, trailing without TP: the largest swings (its own name)
      کوهنورد, فاتح (Six)          new (2026-12-24), six TPs, full 1R risk until TP1 at 2R, 6 weeks of data only: ranked
                                   with the highest so the AI never switches TO them
====  ===========================  ======================================================================================

A preset that is not listed has NO rank: the AI layer never switches to it or away from it (a new live preset must
be ranked here first; a test checks that every live preset is).
"""

from __future__ import annotations

from ..systems.price_blocks.system import (
    LIVE_PRESET_1,
    LIVE_PRESET_2,
    LIVE_PRESET_3E2,
    LIVE_PRESET_3NC,
    LIVE_PRESET_3R,
    LIVE_PRESET_3S,
    LIVE_PRESET_MIX,
    LIVE_PRESET_SHAHIN,
    LIVE_PRESET_SIX1,
    LIVE_PRESET_SIX2,
    PRESET_NAMES_FA,
)

PRESET_RISK_TIERS: tuple[tuple[str, ...], ...] = (
    (LIVE_PRESET_1, LIVE_PRESET_2),
    (LIVE_PRESET_SHAHIN, LIVE_PRESET_MIX),
    (LIVE_PRESET_3NC,),
    (LIVE_PRESET_3E2,),
    (LIVE_PRESET_3S,),
    (LIVE_PRESET_3R, LIVE_PRESET_SIX2, LIVE_PRESET_SIX1),
)
RISK_RANK: dict[str, int] = {p: i for i, tier in enumerate(PRESET_RISK_TIERS) for p in tier}
_BY_NAME = {name.strip(): pid for pid, name in PRESET_NAMES_FA.items()}


def rank(preset: str | None) -> int | None:
    return RISK_RANK.get(str(preset or ""))


def resolve(text: str | None) -> str | None:
    """A preset id or its Persian name (the model may answer either) -> the id; None when unknown."""
    raw = str(text or "").strip()
    if raw in RISK_RANK:
        return raw
    return _BY_NAME.get(raw)


def is_lower(target: str | None, current: str | None) -> bool:
    """True only when both are ranked and ``target`` is in a strictly lower tier than ``current``."""
    a, b = rank(target), rank(current)
    return a is not None and b is not None and a < b


def lower_than(current: str | None) -> list[str]:
    """Every preset strictly lower than ``current`` (lowest first); [] when ``current`` is unranked or lowest."""
    r = rank(current)
    if r is None:
        return []
    return [p for tier in PRESET_RISK_TIERS[:r] for p in tier]


def name_fa(preset: str | None) -> str:
    return PRESET_NAMES_FA.get(str(preset or ""), str(preset or ""))


__all__ = ["PRESET_RISK_TIERS", "RISK_RANK", "is_lower", "lower_than", "name_fa", "rank", "resolve"]
