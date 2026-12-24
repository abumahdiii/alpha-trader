"""Append-only files of the AI news analysis (P13), in ``data/systems/price_blocks/live/ai/``.

====================================  =============================================================================
file                                  one JSON line per ...
====================================  =============================================================================
``analyses-<UTC day>.jsonl``          analysis (or skipped run): ``id``, ``time_utc`` (= when the decision may start
                                      acting), ``kind``, ``slot``, ``status`` (ok / invalid / error / skipped),
                                      ``inputs_digest`` + ``inputs``, ``provider``, ``model``, ``prompt_version``,
                                      ``raw_output`` (cut at 20000 chars), ``answer`` (validated, before the cap),
                                      ``decision`` (after the cap, see :class:`~.decision.Decision`), ``mode``,
                                      ``usage`` (tokens), ``cost_usd`` (estimate), ``latency_ms``, ``error``
``reviews-<UTC day>.jsonl``           order a live session placed while the AI layer was on: ``time_utc`` (decision
                                      bar close), ``session_id``, ``order_id``, ``side``, ``volume``, ``decision``
                                      (new signal?), ``did`` / ``would`` (``{action, volume, analyses}``; action =
                                      none / reduce / ai_pause / ai_direction / ai_min_volume)
``state.json``                        slots already run (key -> attempts, last try, status), pruned after 3 days
====================================  =============================================================================

Nothing here ever holds a key: the record names the provider and the model only.
"""

from __future__ import annotations

import datetime as dt
import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ..econ_calendar.cache import atomic_write

MAX_RAW = 20000


def ai_dir(data_dir: Path | str, system: str = "price_blocks") -> Path:
    return Path(data_dir) / "systems" / system / "live" / "ai"


def _day(iso: str) -> str:
    return str(iso)[:10]


class AiJournal:
    def __init__(self, folder: Path | str) -> None:
        self.folder = Path(folder)
        self._lock = threading.Lock()

    # ------------------------------------------------------------------------------ append-only
    def _append(self, name: str, row: dict[str, Any]) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._lock, open(self.folder / name, "a", encoding="utf-8") as fh:
            fh.write(line)

    def add_analysis(self, row: dict[str, Any]) -> None:
        if isinstance(row.get("raw_output"), str) and len(row["raw_output"]) > MAX_RAW:
            row = {**row, "raw_output": row["raw_output"][:MAX_RAW], "raw_truncated": True}
        self._append(f"analyses-{_day(row['time_utc'])}.jsonl", row)

    def add_review(self, row: dict[str, Any]) -> None:
        self._append(f"reviews-{_day(row['time_utc'])}.jsonl", row)

    @staticmethod
    def _read(path: Path) -> Iterator[dict[str, Any]]:
        if not path.is_file():
            return
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue  # a half-written last line after a crash
                if isinstance(row, dict):
                    yield row

    def analyses(self, day: dt.date) -> list[dict[str, Any]]:
        return list(self._read(self.folder / f"analyses-{day.isoformat()}.jsonl"))

    def reviews(self, day: dt.date) -> list[dict[str, Any]]:
        return list(self._read(self.folder / f"reviews-{day.isoformat()}.jsonl"))

    def recent(self, limit: int = 20, days: int = 7, today: dt.date | None = None) -> list[dict[str, Any]]:
        today = today or dt.datetime.now(dt.timezone.utc).date()
        out: list[dict[str, Any]] = []
        for i in range(days):
            out.extend(reversed(self.analyses(today - dt.timedelta(days=i))))
            if len(out) >= limit:
                break
        return out[:limit]

    def spent(self, start_utc: dt.datetime, end_utc: dt.datetime) -> float:
        """Estimated USD of the analyses with ``start <= time < end`` (tests included)."""
        total = 0.0
        day = start_utc.date()
        while day <= end_utc.date():
            for row in self.analyses(day):
                t = str(row.get("time_utc", ""))
                if start_utc.strftime("%Y-%m-%dT%H:%M:%SZ") <= t < end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"):
                    total += float(row.get("cost_usd") or 0.0)
            day += dt.timedelta(days=1)
        return round(total, 6)

    # ------------------------------------------------------------------------------ state
    def state(self) -> dict[str, Any]:
        try:
            raw = json.loads((self.folder / "state.json").read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_state(self, state: dict[str, Any], now: dt.datetime) -> None:
        cut = (now - dt.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        slots = {k: v for k, v in (state.get("slots") or {}).items() if str(v.get("last_try_utc", "")) >= cut}
        atomic_write(self.folder / "state.json",
                     json.dumps({**state, "slots": slots}, ensure_ascii=False, indent=1).encode("utf-8"))


__all__ = ["AiJournal", "MAX_RAW", "ai_dir"]
