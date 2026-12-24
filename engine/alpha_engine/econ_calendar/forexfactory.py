"""Forex Factory's public weekly calendar feed (P9): fetch with ``httpx`` and parse to :class:`CalendarEvent`.

Feeds (the current week only, Sunday..Saturday; published by Forex Factory's own CDN, no key):

* JSON ``ff_calendar_thisweek.json`` (tried first): ``[{"title", "country", "date", "impact", "forecast",
  "previous"}]`` where ``date`` is ISO 8601 WITH the offset of New York time (``-05:00`` in winter, ``-04:00`` in
  summer), so the UTC conversion needs no guess. ``country`` is the currency (``USD``).
* XML ``ff_calendar_thisweek.xml`` (fallback when the JSON is unreachable or unreadable): ``<event><title>
  <country><date>MM-DD-YYYY</date><time>8:30am</time><impact>...`` with NO zone in the text. The feed is
  generally used as GMT (that is what the common MT4/MT5 FF indicators assume); ``xml_tz`` is a parameter (default
  ``UTC``) and the assumption is reported in the status note.

The feed is rate limited by its publisher: :class:`~alpha_engine.econ_calendar.service.EconomicCalendar` asks at
most once per ``refresh_minutes`` (default 60, minimum 30) and backs off after an error. The HTTP client is
injectable (``httpx.MockTransport`` in the tests; no real network there).

Worked example (DST): ``"date": "2026-07-02T08:30:00-04:00"`` (NFP in summer) -> 12:30 UTC;
``"date": "2026-12-04T08:30:00-05:00"`` (winter) -> 13:30 UTC; in Tehran (UTC+3:30, no DST) 16:00 and 17:00.
"""

from __future__ import annotations

import datetime as dt
import json
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from ..logging_setup import get_logger, is_dev_mode
from .events import CalendarEvent, as_utc, normalize_importance

logger = get_logger(__name__)

FF_JSON_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FF_XML_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.xml"
FETCH_TIMEOUT_S = 15.0
MAX_FEED_BYTES = 2 * 1024 * 1024
USER_AGENT = "AlphaTrader-Calendar/1.0"  # generic client name, nothing about the user
SOURCE = "ff"


class FeedError(Exception):
    """A feed that could not be fetched or read. ``message_fa`` is shown to the user; ``rate_limited`` = HTTP 429,
    with ``retry_after_s`` when the server says how long to wait."""

    def __init__(self, message_fa: str, *, retry_after_s: float | None = None, rate_limited: bool = False) -> None:
        super().__init__(message_fa)
        self.message_fa = message_fa
        self.retry_after_s = retry_after_s
        self.rate_limited = rate_limited


@dataclass
class FeedResult:
    events: list[CalendarEvent]
    source: str  # "ff_json" | "ff_xml"
    url: str
    skipped: int = 0  # items that could not be read (bad date / unknown impact / no title)
    notes_fa: list[str] = field(default_factory=list)

    @property
    def span(self) -> tuple[dt.datetime, dt.datetime] | None:
        """Time range the feed speaks for (first .. last event); cached events inside it are replaced."""
        if not self.events:
            return None
        times = [e.time for e in self.events]
        return min(times), max(times)


# ------------------------------------------------------------------------------------------------ parsing

def _event(title: Any, currency: Any, when: dt.datetime, impact: Any, forecast: Any, previous: Any, actual: Any,
           all_day: bool = False) -> CalendarEvent | None:
    level = normalize_importance(impact)
    if level is None:
        return None
    try:
        return CalendarEvent(time=when, currency=str(currency or ""), importance=level, title=str(title or ""),
                             forecast=str(forecast or ""), previous=str(previous or ""), actual=str(actual or ""),
                             source=SOURCE, all_day=all_day,
                             holiday=str(impact or "").strip().lower() == "holiday")
    except ValueError:
        return None


def parse_ff_json(data: bytes) -> tuple[list[CalendarEvent], int]:
    """``(events, skipped)``. Raises :class:`FeedError` when the body is not the expected JSON list."""
    try:
        items = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        raise FeedError("پاسخ JSON تقویم خوانده نشد.") from None
    if not isinstance(items, list):
        raise FeedError("قالب JSON تقویم ناشناخته است.")
    out: list[CalendarEvent] = []
    skipped = 0
    for item in items:
        if not isinstance(item, dict):
            skipped += 1
            continue
        try:
            when = dt.datetime.fromisoformat(str(item.get("date") or "").replace("Z", "+00:00"))
        except ValueError:
            skipped += 1
            continue
        if when.tzinfo is None:  # never seen in the JSON feed; New York time would be a guess, so skip it
            skipped += 1
            continue
        ev = _event(item.get("title"), item.get("country"), as_utc(when), item.get("impact"), item.get("forecast"),
                    item.get("previous"), item.get("actual"))
        if ev is None:
            skipped += 1
        else:
            out.append(ev)
    return out, skipped


def _xml_time(day: str, clock: str, zone: dt.tzinfo) -> tuple[dt.datetime, bool] | None:
    try:
        date = dt.datetime.strptime(day.strip(), "%m-%d-%Y").date()
    except ValueError:
        return None
    text = clock.strip().lower().replace(" ", "")
    if not text or not text[0].isdigit():  # "All Day", "Tentative", "Day 1", empty
        return dt.datetime.combine(date, dt.time(0, 0), zone), True
    try:
        t = dt.datetime.strptime(text, "%I:%M%p").time()
    except ValueError:
        return None
    return dt.datetime.combine(date, t, zone), False


def parse_ff_xml(data: bytes, tz: str = "UTC") -> tuple[list[CalendarEvent], int]:
    """``(events, skipped)``; ``tz``: the zone of the feed's clock times (see module docstring)."""
    try:
        zone: dt.tzinfo = dt.timezone.utc if tz.upper() in ("UTC", "GMT") else ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise FeedError(f"منطقه زمانی نامعتبر برای فید XML: {tz}") from None
    if b"<!DOCTYPE" in data[:2048] or b"<!ENTITY" in data:
        raise FeedError("فید XML تقویم تعریف موجودیت دارد و خوانده نشد.")  # no entity tricks in a plain feed
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        raise FeedError("پاسخ XML تقویم خوانده نشد.") from None
    out: list[CalendarEvent] = []
    skipped = 0
    for node in root.iter("event"):
        def get(name: str) -> str:
            return (node.findtext(name) or "").strip()

        when = _xml_time(get("date"), get("time"), zone)
        if when is None:
            skipped += 1
            continue
        ev = _event(get("title"), get("country"), as_utc(when[0]), get("impact"), get("forecast"), get("previous"),
                    get("actual"), all_day=when[1])
        if ev is None:
            skipped += 1
        else:
            out.append(ev)
    return out, skipped


# ------------------------------------------------------------------------------------------------ fetching

def _get(client: httpx.Client, url: str) -> bytes:
    try:
        response = client.get(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"}, timeout=FETCH_TIMEOUT_S)
    except httpx.TimeoutException:
        raise FeedError("سایت تقویم در زمان مجاز پاسخ نداد.") from None
    except httpx.HTTPError as exc:
        raise FeedError(f"اتصال به سایت تقویم برقرار نشد ({type(exc).__name__}).") from None
    if response.status_code == 429:
        retry = response.headers.get("retry-after")
        try:
            wait = float(retry) if retry else None
        except ValueError:
            wait = None
        raise FeedError("سایت تقویم درخواست زیاد را رد کرد (۴۲۹)؛ بعدا دوباره امتحان می‌شود.", retry_after_s=wait,
                        rate_limited=True)
    if response.status_code != 200:
        raise FeedError(f"سایت تقویم پاسخ {response.status_code} داد.")
    body = response.content
    if len(body) > MAX_FEED_BYTES:
        raise FeedError("پاسخ سایت تقویم بیش از حد بزرگ است.")
    return body


def fetch_week(client: httpx.Client, *, urls: Sequence[tuple[str, str]] = (("ff_json", FF_JSON_URL),
                                                                           ("ff_xml", FF_XML_URL)),
               xml_tz: str = "UTC") -> FeedResult:
    """This week's events: the JSON feed, else the XML feed. Raises :class:`FeedError` (the LAST error) when none
    gives at least one event. A 429 stops at once (asking the other feed of the same host would not help)."""
    last: FeedError | None = None
    for source, url in urls:
        try:
            body = _get(client, url)
            events, skipped = parse_ff_json(body) if source == "ff_json" else parse_ff_xml(body, xml_tz)
        except FeedError as exc:
            if is_dev_mode():
                logger.debug("calendar feed %s failed: %s", source, exc)
            last = exc
            if exc.rate_limited:
                break
            continue
        if not events:
            last = FeedError("فید تقویم رویدادی نداشت.")
            continue
        notes = ([f"ساعت‌های فید XML به وقت {xml_tz} فرض شد."] if source == "ff_xml" else [])
        if is_dev_mode():
            logger.debug("calendar feed %s: %d event(s), %d skipped, %s .. %s", source, len(events), skipped,
                         min(e.time for e in events), max(e.time for e in events))
        return FeedResult(events=events, source=source, url=url, skipped=skipped, notes_fa=notes)
    raise last or FeedError("هیچ فید تقویمی تعریف نشده است.")


__all__ = ["FF_JSON_URL", "FF_XML_URL", "FeedError", "FeedResult", "fetch_week", "parse_ff_json", "parse_ff_xml"]
