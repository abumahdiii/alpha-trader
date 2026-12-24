"""Disk cache of the economic calendar (P9) under ``data/calendar/``.

Layout::

    data/calendar/
      events/<monday>.json   one file per ISO week (Monday of the week, UTC): {"week", "updated_utc", "events": [...]}
      state.json             last fetch: {last_ok_utc, last_try_utc, last_error_fa, source, notes_fa,
                             spans: [{start_utc, end_utc, source, fetched_utc}]}
      import/*.json|*.csv    the user's own history files (e.g. past weeks for backtests); read, never written
      settings.json          the calendar settings (:mod:`.settings`)
      warned.json            warnings already sent (no repeat after a restart)

Merging a fetch (:meth:`CalendarCache.merge`): the feed speaks for its time span (first .. last event), so every
cached event of the same source inside that span is replaced by the fresh list (a moved or cancelled release
disappears); events outside the span (earlier weeks) are kept. Over time the cache becomes the history the
backtests read. Writes are atomic (temp file + replace).

Import format: JSON (a list of :meth:`CalendarEvent.to_dict` objects, or ``{"events": [...]}``) or CSV with the
columns ``time_utc,currency,importance,title[,forecast,previous,actual]`` (``time_utc`` ISO, ``Z`` or an offset).
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import tempfile
import threading
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from ..logging_setup import get_logger, is_dev_mode
from .events import CalendarEvent, as_utc, iso_utc, parse_utc

logger = get_logger(__name__)

MAX_IMPORT_BYTES = 5 * 1024 * 1024


def calendar_dir(data_dir: Path | str) -> Path:
    return Path(data_dir) / "calendar"


def week_key(time: dt.datetime) -> str:
    day = as_utc(time).date()
    return (day - dt.timedelta(days=day.weekday())).isoformat()


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: Path) -> Any:
    """Parsed JSON, or None when the file is missing or unreadable (logged under DEV_MODE)."""
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        if is_dev_mode():
            logger.debug("calendar: unreadable %s", path, exc_info=True)
        return None


def write_json(path: Path, value: Any) -> None:
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=1).encode("utf-8"))


def parse_import(data: bytes, name: str) -> tuple[list[CalendarEvent], int]:
    """``(events, skipped)`` of one import file (format in the module docstring). Raises ``ValueError``."""
    if len(data) > MAX_IMPORT_BYTES:
        raise ValueError("فایل تقویم بزرگ‌تر از ۵ مگابایت است.")
    text = data.decode("utf-8-sig")
    rows: Iterable[Any]
    if name.lower().endswith(".json"):
        raw = json.loads(text)
        rows = raw.get("events", []) if isinstance(raw, dict) else raw
        if not isinstance(rows, list):
            raise ValueError("قالب JSON فایل تقویم ناشناخته است.")
    elif name.lower().endswith(".csv"):
        reader = csv.DictReader(io.StringIO(text))
        missing = {"time_utc", "currency", "importance", "title"} - set(reader.fieldnames or ())
        if missing:
            raise ValueError(f"ستون‌های لازم فایل تقویم نیستند: {', '.join(sorted(missing))}")
        rows = list(reader)
    else:
        raise ValueError("فایل تقویم باید .json یا .csv باشد.")
    out: list[CalendarEvent] = []
    skipped = 0
    for row in rows:
        try:
            out.append(CalendarEvent.from_dict({**row, "source": row.get("source") or "import"}))
        except (ValueError, AttributeError, TypeError):
            skipped += 1
    return out, skipped


class CalendarCache:
    """Thread-safe reader/writer of ``data/calendar/`` (see module docstring)."""

    def __init__(self, data_dir: Path | str) -> None:
        self.root = calendar_dir(data_dir)
        self._lock = threading.RLock()

    # ------------------------------------------------------------------------------ paths
    @property
    def events_dir(self) -> Path:
        return self.root / "events"

    @property
    def import_dir(self) -> Path:
        return self.root / "import"

    @property
    def state_path(self) -> Path:
        return self.root / "state.json"

    # ------------------------------------------------------------------------------ reading
    def _week_events(self, path: Path) -> list[CalendarEvent]:
        raw = read_json(path)
        items = raw.get("events", []) if isinstance(raw, dict) else []
        out: list[CalendarEvent] = []
        for item in items:
            try:
                out.append(CalendarEvent.from_dict(item))
            except (ValueError, AttributeError, TypeError):
                if is_dev_mode():
                    logger.debug("calendar: bad cached event in %s: %r", path.name, item)
        return out

    def cached_events(self) -> list[CalendarEvent]:
        with self._lock:
            if not self.events_dir.is_dir():
                return []
            out: list[CalendarEvent] = []
            for path in sorted(self.events_dir.glob("*.json")):
                out.extend(self._week_events(path))
            return out

    def imported_events(self) -> tuple[list[CalendarEvent], list[str]]:
        """Events of the user's import files + Persian notes about files that could not be read."""
        out: list[CalendarEvent] = []
        notes: list[str] = []
        if not self.import_dir.is_dir():
            return out, notes
        for path in sorted(self.import_dir.iterdir()):
            if path.suffix.lower() not in (".json", ".csv") or not path.is_file():
                continue
            try:
                events, skipped = parse_import(path.read_bytes(), path.name)
            except (OSError, ValueError, UnicodeDecodeError) as exc:
                notes.append(f"فایل تقویم {path.name} خوانده نشد: {exc}")
                continue
            out.extend(events)
            if skipped:
                notes.append(f"{skipped} ردیف فایل {path.name} خوانده نشد.")
        return out, notes

    def state(self) -> dict[str, Any]:
        raw = read_json(self.state_path)
        return raw if isinstance(raw, dict) else {}

    def write_state(self, state: dict[str, Any]) -> None:
        with self._lock:
            write_json(self.state_path, state)

    def spans(self) -> list[tuple[dt.datetime, dt.datetime, str]]:
        """Time ranges some fetch spoke for (coverage of the cached history)."""
        out = []
        for item in self.state().get("spans") or []:
            start, end = parse_utc(item.get("start_utc")), parse_utc(item.get("end_utc"))
            if start is not None and end is not None:
                out.append((start, end, str(item.get("source") or "")))
        return out

    # ------------------------------------------------------------------------------ writing
    def merge(self, events: Sequence[CalendarEvent], span: tuple[dt.datetime, dt.datetime], source: str,
              fetched: dt.datetime) -> int:
        """Replace the cached events of ``source``'s family inside ``span`` by ``events``; returns the week files
        written. ``source`` family: the stored events carry ``source="ff"`` for both feeds."""
        start, end = as_utc(span[0]), as_utc(span[1])
        family = {e.source for e in events} or {"ff"}
        weeks: dict[str, list[CalendarEvent]] = {}
        with self._lock:
            keys = {week_key(start + dt.timedelta(days=d)) for d in range(0, (end - start).days + 1)}
            keys.add(week_key(end))
            keys.update(week_key(e.time) for e in events)
            for key in keys:
                kept = [e for e in self._week_events(self.events_dir / f"{key}.json")
                        if not (e.source in family and start <= e.time <= end)]
                weeks[key] = kept
            for e in events:
                weeks.setdefault(week_key(e.time), []).append(e)
            for key, items in weeks.items():
                unique = {e.id: e for e in items}
                ordered = sorted(unique.values(), key=lambda e: (e.time, e.currency, e.title))
                write_json(self.events_dir / f"{key}.json",
                           {"week": key, "updated_utc": iso_utc(fetched), "events": [e.to_dict() for e in ordered]})
            state = self.state()
            spans = [s for s in state.get("spans") or [] if isinstance(s, dict)]
            spans.append({"start_utc": iso_utc(start), "end_utc": iso_utc(end), "source": source,
                          "fetched_utc": iso_utc(fetched)})
            state["spans"] = _merge_spans(spans)[-200:]
            self.write_state(state)
        if is_dev_mode():
            logger.debug("calendar cache: %d event(s) of %s merged into %d week file(s), span %s .. %s", len(events),
                         source, len(weeks), start, end)
        return len(weeks)


def _merge_spans(spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Coverage spans joined when they overlap or only a weekend lies between them (sorted by start)."""
    parsed = sorted(((parse_utc(s.get("start_utc")), parse_utc(s.get("end_utc")), s) for s in spans),
                    key=lambda x: (x[0] or dt.datetime.min.replace(tzinfo=dt.timezone.utc)))
    out: list[dict[str, Any]] = []
    for start, end, item in parsed:
        if start is None or end is None:
            continue
        if out:
            last_end = parse_utc(out[-1]["end_utc"])
            if last_end is not None and start <= last_end + dt.timedelta(days=3):
                if end > last_end:
                    out[-1] = {**out[-1], "end_utc": iso_utc(end), "fetched_utc": item.get("fetched_utc")}
                continue
        out.append(dict(item))
    return out


__all__ = ["CalendarCache", "atomic_write", "calendar_dir", "parse_import", "read_json", "week_key", "write_json"]
