"""Forward test + shadow measurement of the AI news layer (P13): "with AI" vs "without AI" over the SAME signals.

Inputs: the review rows (``reviews-<day>.jsonl``: what the layer did / would do to each order of a live session) and the
live journal's virtual outcome of each suggestion (:func:`alpha_engine.signals_ui.store.day_suggestions`).

Per reviewed order with a known virtual result ``P`` (closed, ``virtual_pnl`` set) and its journal volume ``V``:

=======================  ==========================  ====================================================================
what the layer did       without AI                  with AI
=======================  ==========================  ====================================================================
none (shadow or apply)   ``P``                       ``would`` = refuse -> 0; reduce to ``v`` -> ``P x v / V``; none -> P
reduce to ``V`` (apply)  ``P x V0 / V`` (``V0`` =     ``P``
                         the volume before the cut)
refuse (apply)           unknown (no virtual trade)  counted in ``unknown`` only; never in the sums
=======================  ==========================  ====================================================================

The P&L of a smaller volume is taken as proportional (spread and commission are per lot, so the approximation only
ignores rounding to 0.01 lot). Worked example (shadow): 3 signals +30, -20, -15; the layer would refuse the second and
halve the third (0.04 -> 0.02) -> without AI -5.00, with AI +22.50, difference +27.50.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

from .journal import AiJournal, ai_dir

REFUSALS = ("ai_pause", "ai_direction", "ai_min_volume")


def _num(v: Any) -> float | None:
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def compare(data_dir: Path | str, system: str, start: dt.date, end: dt.date) -> dict[str, Any]:
    """Days ``start..end`` (UTC, inclusive). See the module docstring."""
    from ..signals_ui import store  # lazy: the signals UI imports this package

    journal = AiJournal(ai_dir(data_dir, system))
    totals = {"signals": 0, "known": 0, "unknown": 0, "open": 0, "without_ai": 0.0, "with_ai": 0.0,
              "would_refuse": 0, "would_reduce": 0, "did_refuse": 0, "did_reduce": 0}
    days: list[dict[str, Any]] = []
    day = start
    while day <= end:
        reviews: dict[tuple[str, str], dict[str, Any]] = {}
        for r in journal.reviews(day):
            reviews[(str(r.get("session_id")), str(r.get("order_id")))] = r  # the last row of a re-run wins
        if reviews:
            rows = {(str(s.get("session_id")), str(s.get("order_id"))): s
                    for s in store.day_suggestions(Path(data_dir), system, day, tracking={})}
            d = {"date": day.isoformat(), "signals": 0, "known": 0, "without_ai": 0.0, "with_ai": 0.0}
            for k, r in reviews.items():
                did, would = (r.get("did") or {}), (r.get("would") or {})
                d["signals"] += 1
                if did.get("action") in REFUSALS:
                    totals["did_refuse"] += 1
                    totals["unknown"] += 1
                    continue
                row = rows.get(k)
                pnl = _num(row.get("virtual_pnl")) if row is not None else None
                vol = _num(row.get("volume")) if row is not None else None
                if pnl is None or not vol:
                    totals["open"] += 1
                    continue
                if did.get("action") == "reduce":
                    totals["did_reduce"] += 1
                    before = _num(r.get("volume")) or vol
                    without, with_ = pnl * before / vol, pnl
                else:
                    without = pnl
                    if would.get("action") in REFUSALS:
                        totals["would_refuse"] += 1
                        with_ = 0.0
                    elif would.get("action") == "reduce" and _num(would.get("volume")):
                        totals["would_reduce"] += 1
                        with_ = pnl * float(would["volume"]) / vol
                    else:
                        with_ = pnl
                d["known"] += 1
                d["without_ai"] += without
                d["with_ai"] += with_
            totals["signals"] += d["signals"]
            totals["known"] += d["known"]
            totals["without_ai"] += d["without_ai"]
            totals["with_ai"] += d["with_ai"]
            days.append({**d, "without_ai": round(d["without_ai"], 2), "with_ai": round(d["with_ai"], 2),
                         "difference": round(d["with_ai"] - d["without_ai"], 2)})
        day += dt.timedelta(days=1)
    totals["without_ai"] = round(totals["without_ai"], 2)
    totals["with_ai"] = round(totals["with_ai"], 2)
    totals["difference"] = round(totals["with_ai"] - totals["without_ai"], 2)
    return {"from": start.isoformat(), "to": end.isoformat(), "total": totals, "days": days}


def lines_fa(result: dict[str, Any]) -> list[str]:
    t = result["total"]
    if not t["signals"]:
        return ["هوش مصنوعی اخبار: در این بازه سیگنالی با بازبینی هوش مصنوعی ثبت نشده است."]
    return [f"هوش مصنوعی اخبار ({result['from']} تا {result['to']}): {t['signals']} سیگنال، {t['known']} با نتیجه معلوم",
            f"  بدون هوش مصنوعی {t['without_ai']:+.2f}$ | با هوش مصنوعی {t['with_ai']:+.2f}$ | تفاوت {t['difference']:+.2f}$",
            f"  سایه: رد {t['would_refuse']}، کاهش حجم {t['would_reduce']} | اعمال‌شده: رد {t['did_refuse']} "
            f"(نتیجه نامعلوم)، کاهش حجم {t['did_reduce']} | هنوز باز {t['open']}"]


__all__ = ["compare", "lines_fa"]
