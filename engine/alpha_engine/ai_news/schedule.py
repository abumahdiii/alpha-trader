"""When the AI news analysis runs (P13). Pure functions of (now, settings, events, zone); the service keeps what ran.

* ``morning:<local day>`` -- once a local day at ``morning_time`` in the PAGE's time zone (its DST applied by
  ``zoneinfo``); due from that moment for 3 hours (an app started at 09:00 still gets the 08:30 analysis; one started
  after 11:30 does not).
* ``pre:<event time>`` -- for every timed high-impact event of the calendar currencies: due from ``before_min``
  before the release until the release. Events at the same minute (NFP + unemployment rate) are ONE run.
* ``post:<event time>`` -- due from ``after_min`` after the release, for 60 minutes.

Worked example (page zone Tehran = UTC+3:30, morning 08:30, before 30, after 15, NFP 13:30 UTC): morning slot due
05:00 UTC; ``pre`` due 13:00 UTC; ``post`` due 13:45 UTC. In London (summer UTC+1, winter UTC+0) the 08:30 morning slot
is 07:30 UTC on 2026-07-01 and 08:30 UTC on 2026-12-01.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

MORNING_GRACE = dt.timedelta(hours=3)
POST_GRACE = dt.timedelta(minutes=60)


@dataclass(frozen=True)
class Slot:
    key: str
    kind: str  # morning / pre / post
    due_utc: dt.datetime
    until_utc: dt.datetime
    event_time_utc: dt.datetime | None = None
    event_ids: tuple[str, ...] = ()

    def due(self, now: dt.datetime) -> bool:
        return self.due_utc <= now < self.until_utc


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def local_day(now: dt.datetime, zone: dt.tzinfo | None) -> dt.date:
    return (now.astimezone(zone) if zone is not None else now.astimezone()).date()


def morning_slot(now: dt.datetime, hm: tuple[int, int], zone: dt.tzinfo | None) -> Slot:
    day = local_day(now, zone)
    naive = dt.datetime.combine(day, dt.time(hm[0], hm[1]))
    start = (naive.replace(tzinfo=zone) if zone is not None else naive.astimezone()).astimezone(dt.timezone.utc)
    return Slot(key=f"morning:{day.isoformat()}", kind="morning", due_utc=start, until_utc=start + MORNING_GRACE)


def event_slots(events: Iterable[Any], before_min: int, after_min: int) -> list[Slot]:
    """``events``: objects with ``time`` (aware UTC), ``id`` and ``all_day`` (already filtered: high, currencies)."""
    groups: dict[dt.datetime, list[str]] = {}
    for e in events:
        if getattr(e, "all_day", False):
            continue
        groups.setdefault(e.time.astimezone(dt.timezone.utc), []).append(str(e.id))
    out: list[Slot] = []
    for t, ids in sorted(groups.items()):
        out.append(Slot(key=f"pre:{_iso(t)}", kind="pre", due_utc=t - dt.timedelta(minutes=before_min),
                        until_utc=t, event_time_utc=t, event_ids=tuple(ids)))
        post = t + dt.timedelta(minutes=after_min)
        out.append(Slot(key=f"post:{_iso(t)}", kind="post", due_utc=post, until_utc=post + POST_GRACE,
                        event_time_utc=t, event_ids=tuple(ids)))
    return out


def due_slots(now: dt.datetime, settings: Any, events: Sequence[Any], zone: dt.tzinfo | None) -> list[Slot]:
    """The slots due at ``now`` (morning first, then by time)."""
    out: list[Slot] = []
    if settings.morning_enabled:
        m = morning_slot(now, settings.morning_hm, zone)
        if m.due(now):
            out.append(m)
    if settings.events_enabled:
        out.extend(s for s in event_slots(events, settings.before_min, settings.after_min) if s.due(now))
    return out


def upcoming(now: dt.datetime, settings: Any, events: Sequence[Any], zone: dt.tzinfo | None,
             limit: int = 6) -> list[Slot]:
    """The next slots that are not due yet (for the page)."""
    out: list[Slot] = []
    if settings.morning_enabled:
        m = morning_slot(now, settings.morning_hm, zone)
        if m.due_utc <= now:
            m = morning_slot(now + dt.timedelta(days=1), settings.morning_hm, zone)
        out.append(m)
    if settings.events_enabled:
        out.extend(s for s in event_slots(events, settings.before_min, settings.after_min) if s.due_utc > now)
    return sorted(out, key=lambda s: s.due_utc)[:limit]


__all__ = ["MORNING_GRACE", "POST_GRACE", "Slot", "due_slots", "event_slots", "local_day", "morning_slot", "upcoming"]
