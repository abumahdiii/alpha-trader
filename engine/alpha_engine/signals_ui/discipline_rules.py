"""Account discipline (P10, user 2026-12-23): the settings of the limits and their own small journal.

Kept apart from :mod:`.discipline` (the P&L and the decisions) so the settings store and the API models can import it
without a cycle. Nothing here reads a market, a terminal or the trade journal.

Settings (``live/ui_settings.json``), one set per period ``day`` / ``week`` / ``month`` and rule ``loss`` (cap) /
``profit`` (target): ``disc_<period>_<rule>_enabled`` (tick, default off), ``disc_<period>_<rule>`` (the number) and
``disc_<period>_<rule>_unit`` (``pct`` = % of the period's starting balance, ``usd`` = dollars). Plus
``disc_warn_pct`` (approach warning, % of the limit; default 80) and ``telegram_discipline_enabled``.

Book ``live/discipline.jsonl`` (append only, one JSON object per line):

* ``{"t": "session", "sid", "account", "account_fa", "balance", "utc"}`` -- which account a live session counts for;
* ``{"t": "after", "sid", "order_id", "labels": [..], "utc"}`` -- a suggestion made after a limit («بعد از حد»);
* ``{"t": "notice", "account", "period", "key", "rule", "level": "warn" | "reached", "pnl", "limit_usd", "utc"}``
  -- a warning that was given (each level once per account, period and rule) and the latch: once ``reached`` is
  written, the limit holds for the rest of that period even when the P&L comes back.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, create_model

from ..logging_setup import get_logger, is_dev_mode

logger = get_logger(__name__)

PERIODS = ("day", "week", "month")
RULES = ("loss", "profit")
UNITS = ("pct", "usd")
PERIOD_FA = {"day": "روزانه", "week": "هفتگی", "month": "ماهانه"}
RULE_FA = {"loss": "حد ضرر", "profit": "هدف سود"}
AFTER_LIMIT_FA = "بعد از حد"
WARN_DEFAULT = 80.0
_DEFAULT_VALUES = {("day", "loss"): 5.0, ("day", "profit"): 5.0, ("week", "loss"): 10.0, ("week", "profit"): 10.0,
                   ("month", "loss"): 15.0, ("month", "profit"): 25.0}
# allowed numbers: % of the starting balance, or dollars
_RANGES = {("loss", "pct"): (0.1, 100.0), ("profit", "pct"): (0.1, 1000.0), ("loss", "usd"): (0.01, 1e9),
           ("profit", "usd"): (0.01, 1e9)}


def keys(period: str, rule: str) -> tuple[str, str, str]:
    """``(tick, number, unit)`` setting keys of one limit."""
    base = f"disc_{period}_{rule}"
    return f"{base}_enabled", base, f"{base}_unit"


def defaults() -> dict[str, Any]:
    out: dict[str, Any] = {"disc_warn_pct": WARN_DEFAULT, "telegram_discipline_enabled": True}
    for period in PERIODS:
        for rule in RULES:
            on, value, unit = keys(period, rule)
            out.update({on: False, value: _DEFAULT_VALUES[(period, rule)], unit: "pct"})
    return out


def label_fa(period: str, rule: str) -> str:
    return f"{RULE_FA[rule]} {PERIOD_FA[period]}"


def validate(current: dict[str, Any], values: Mapping[str, Any]) -> list[str]:
    """Apply the discipline keys of ``values`` to ``current`` (the stored settings); returns Persian errors."""
    errors: list[str] = []
    for period in PERIODS:
        for rule in RULES:
            on, value, unit = keys(period, rule)
            if values.get(on) is not None:
                current[on] = bool(values[on])
            if values.get(unit) is not None:
                if values[unit] in UNITS:
                    current[unit] = values[unit]
                else:
                    errors.append(f"واحد {label_fa(period, rule)} باید درصد یا دلار باشد.")
            if values.get(value) is not None:
                try:
                    num = float(values[value])
                except (TypeError, ValueError):
                    errors.append(f"مقدار {label_fa(period, rule)} عدد معتبر نیست.")
                    continue
                current[value] = num
            lo, hi = _RANGES[(rule, current.get(unit, "pct"))]
            try:
                ok = lo <= float(current.get(value)) <= hi
            except (TypeError, ValueError):
                ok = False
            if not ok:
                sign = "٪" if current.get(unit, "pct") == "pct" else " دلار"
                errors.append(f"{label_fa(period, rule)} باید بین {lo:g}{sign} و {hi:g}{sign} باشد.")
    if values.get("disc_warn_pct") is not None:
        try:
            current["disc_warn_pct"] = float(values["disc_warn_pct"])
        except (TypeError, ValueError):
            errors.append("درصد هشدار نزدیک شدن عدد معتبر نیست.")
    try:
        warn_ok = 10.0 <= float(current.get("disc_warn_pct", WARN_DEFAULT)) <= 99.0
    except (TypeError, ValueError):
        warn_ok = False
    if not warn_ok:
        errors.append("هشدار نزدیک شدن باید بین ۱۰ و ۹۹ درصد حد باشد.")
    if values.get("telegram_discipline_enabled") is not None:
        current["telegram_discipline_enabled"] = bool(values["telegram_discipline_enabled"])
    return errors


def _fields() -> dict[str, Any]:
    out: dict[str, Any] = {"disc_warn_pct": (float | None, None), "telegram_discipline_enabled": (bool | None, None)}
    for period in PERIODS:
        for rule in RULES:
            on, value, unit = keys(period, rule)
            out.update({on: (bool | None, None), value: (float | None, None),
                        unit: (Literal["pct", "usd"] | None, None)})
    return out


# typed fields of the settings request (POST /api/settings); every one optional, validated by :func:`validate`
DisciplineSettings: type[BaseModel] = create_model("DisciplineSettings", **_fields())


# ------------------------------------------------------------------------------------------------- the book

class Book:
    """``live/discipline.jsonl``: append-only, read back whole (cached by size and time). Thread-safe."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._cache: tuple[tuple[int, int], list[dict[str, Any]]] | None = None

    def append(self, row: Mapping[str, Any]) -> None:
        line = json.dumps(dict(row), ensure_ascii=False)
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                logger.warning("discipline: book not written")
                return
            self._cache = None
        if is_dev_mode():
            logger.debug("discipline: book += %s", line)

    def rows(self) -> list[dict[str, Any]]:
        with self._lock:
            try:
                st = os.stat(self.path)
            except OSError:
                return []
            stamp = (st.st_size, st.st_mtime_ns)
            if self._cache is not None and self._cache[0] == stamp:
                return self._cache[1]
            out: list[dict[str, Any]] = []
            try:
                text = self.path.read_text(encoding="utf-8")
            except OSError:  # briefly locked: nothing new this time
                return self._cache[1] if self._cache is not None else []
            for line in text.splitlines():
                try:
                    row = json.loads(line)
                except ValueError:  # a half-written last line
                    continue
                if isinstance(row, dict):
                    out.append(row)
            self._cache = (stamp, out)
            return out

    def after_limit(self) -> dict[tuple[str, str], list[str]]:
        """``(session id, order id) -> labels`` of the suggestions made after a limit."""
        return {(str(r.get("sid")), str(r.get("order_id"))): list(r.get("labels") or [])
                for r in self.rows() if r.get("t") == "after"}

    def sessions(self) -> dict[str, dict[str, Any]]:
        return {str(r.get("sid")): r for r in self.rows() if r.get("t") == "session" and r.get("sid")}

    def notices(self, account: str) -> Iterable[dict[str, Any]]:
        return (r for r in self.rows() if r.get("t") == "notice" and r.get("account") == account)


_books: dict[str, Book] = {}
_books_lock = threading.Lock()


def book(path: Path) -> Book:
    """One :class:`Book` per file in this process (shared cache and lock)."""
    key = str(Path(path).resolve())
    with _books_lock:
        if key not in _books:
            _books[key] = Book(Path(path))
        return _books[key]


__all__ = ["AFTER_LIMIT_FA", "Book", "DisciplineSettings", "PERIODS", "PERIOD_FA", "RULES", "RULE_FA", "UNITS",
           "WARN_DEFAULT", "book", "defaults", "keys", "label_fa", "validate"]
