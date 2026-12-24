"""How the risk of ONE signal is shared between the legs of a multi-leg entry (P12, ``ladder_split``).

The signal's risk budget ``B`` (USD, e.g. closed balance x ``risk_pct`` %) is fixed; leg ``i`` is entered at a price
whose (estimated) distance to its own stop-loss is ``d_i`` (price units), ``c`` = contract size. Raw volumes:

* ``equal_risk``: every leg risks the same, ``v_i = B / (n * d_i * c)``;
* ``equal_lots``: every leg has the same volume, ``v_i = B / (c * sum(d_j))``;
* ``custom``: volumes in the ratio of the weights ``w_i``, ``v_i = w_i * B / (c * sum(w_j * d_j))``.

In every mode ``sum(v_i * d_i * c) = B`` exactly, whatever the number of legs (before the volumes are floored to the
lot step, which can only LOWER the risk; a leg raised to the minimum lot is flagged by the caller as a risk warning).

Worked example (B = 50 USD, c = 100, edge2 buy: market leg d = 5.70, edge leg d = 3.50):

* equal_risk: 25 / 570 = 0.0439 -> 0.04 lot, 25 / 350 = 0.0714 -> 0.07 lot; risk 22.80 + 24.50 = 47.30 <= 50;
* equal_lots: 50 / (100 x 9.20) = 0.0543 -> 0.05 + 0.05 lot; risk 28.50 + 17.50 = 46.00;
* custom 1 : 2: k = 50 / (100 x (5.70 + 7.00)) = 0.0394 -> 0.03 lot and 0.0787 -> 0.07 lot; risk 17.10 + 24.50 = 41.60.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

SPLIT_MODES = ("preset", "equal_risk", "equal_lots", "custom")


def split_volumes(budget_usd: float, distances: Sequence[float], mode: str, weights: Sequence[float] | None = None,
                  contract_size: float = 100.0) -> list[float]:
    """Raw (unrounded) volume of every leg; a leg with a distance <= 0 gets 0 and the rest keep the whole budget."""
    if mode not in SPLIT_MODES or mode == "preset":
        raise ValueError(f"unknown split mode {mode!r}")
    d = [float(x) for x in distances]
    ok = [x > 1e-9 for x in d]
    n = sum(ok)
    if n == 0 or not (budget_usd > 0) or not (contract_size > 0):
        return [0.0] * len(d)
    if mode == "equal_risk":
        return [budget_usd / (n * x * contract_size) if good else 0.0 for x, good in zip(d, ok, strict=True)]
    if mode == "equal_lots":
        w = [1.0] * len(d)
    else:
        if weights is None or len(weights) < len(d):
            raise ValueError("custom split needs one weight per leg")
        w = [max(0.0, float(x)) for x in weights[:len(d)]]
    denom = math.fsum(wi * x for wi, x, good in zip(w, d, ok, strict=True) if good)
    if denom <= 0:
        return [0.0] * len(d)
    k = budget_usd / (contract_size * denom)
    return [k * wi if good else 0.0 for wi, good in zip(w, ok, strict=True)]


def planned_risk(volumes: Sequence[float], distances: Sequence[float], contract_size: float = 100.0) -> float:
    return math.fsum(v * d * contract_size for v, d in zip(volumes, distances, strict=True))


__all__ = ["SPLIT_MODES", "planned_risk", "split_volumes"]
