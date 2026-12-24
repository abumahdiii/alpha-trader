"""HTTP side of the economic calendar (P9, :mod:`alpha_engine.econ_calendar`).

==================================  ======  ========================================================================
route                               role    what
==================================  ======  ========================================================================
``GET /api/calendar``               admin   events of local days ``from..to`` + next high-impact event + status +
                                            settings
``GET /api/user/calendar``          user    the same events and next event (no status, no settings)
``GET /api/calendar/settings``      admin   :class:`~alpha_engine.econ_calendar.settings.CalendarSettings`
``POST /api/calendar/settings``     admin   partial update; 400 with ``messages_fa``
``POST /api/calendar/refresh``      admin   ask the feed now (15 s timeout per feed); returns the status
==================================  ======  ========================================================================

Query of both GETs (all optional): ``from`` / ``to`` (local days ``YYYY-MM-DD``; default today .. +6 days; at most
62 days), ``tz`` (IANA zone or ``local``; default the settings page's zone), ``importance`` (comma list of
``low,medium,high``; default all), ``currencies`` (comma list, e.g. ``USD,EUR``; default all). Times are stored and
filtered in UTC; ``time_local`` / ``day_local`` are in ``tz`` (DST of that zone applied per event).
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from ..econ_calendar import CalendarWarning, CalendarWatcher, EconomicCalendar, SettingsError
from ..econ_calendar.events import IMPORTANCE_LEVELS, CalendarEvent
from ..econ_calendar.pause import day_pause, session_pause
from ..logging_setup import get_logger, is_dev_mode
from . import store
from .worker import UiNotifier

logger = get_logger(__name__)

MAX_DAYS = 62


class CalendarSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    currencies: list[str] | str | None = None
    warn_enabled: bool | None = None
    warn_minutes: int | None = None
    pause_enabled: bool | None = None
    pause_before_min: int | None = None
    pause_after_min: int | None = None
    refresh_minutes: int | None = None


class CalendarEventOut(BaseModel):
    id: str
    time_utc: str
    time_local: str
    day_local: str
    minutes_to: int
    currency: str
    importance: str
    title: str
    forecast: str
    previous: str
    actual: str
    source: str
    all_day: bool
    holiday: bool


class CalendarResponse(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    from_: str = Field(alias="from")
    to: str
    tz: str
    now_utc: str
    events: list[CalendarEventOut]
    next_high: CalendarEventOut | None
    status: dict[str, Any] | None = None
    settings: dict[str, Any] | None = None


def _bad(messages: list[str], code: int = 400) -> HTTPException:
    return HTTPException(status_code=code, detail={"messages_fa": messages})


def _zone(name: str) -> dt.tzinfo | None:
    """None = this PC's clock (``local``)."""
    if name == "local":
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise _bad([f"منطقه زمانی نامعتبر: {name}"]) from None


def _local(t: dt.datetime, zone: dt.tzinfo | None) -> dt.datetime:
    return t.astimezone(zone) if zone is not None else t.astimezone()


def _list(text: str | None, *, upper: bool) -> list[str] | None:
    items = [p.strip() for p in (text or "").split(",") if p.strip()]
    return [p.upper() if upper else p.lower() for p in items] or None


def _out(e: CalendarEvent, zone: dt.tzinfo | None, now: dt.datetime) -> dict[str, Any]:
    local = _local(e.time, zone)
    return {**e.to_dict(), "time_local": local.strftime("%Y-%m-%d %H:%M"), "day_local": local.date().isoformat(),
            "minutes_to": int((e.time - now).total_seconds() // 60)}


def calendar_router(calendar: EconomicCalendar, data_dir: Path, system: str) -> APIRouter:
    router = APIRouter()

    def build(from_: str | None, to: str | None, tz: str | None, importance: str | None,
              currencies: str | None) -> dict[str, Any]:
        name = tz or str(store.read_ui_settings(data_dir, system).get("display_tz") or "Asia/Tehran")
        zone = _zone(name)
        now = calendar.clock()
        today = _local(now, zone).date()
        try:
            start = store.parse_day(from_, default=today)
            end = store.parse_day(to, default=start + dt.timedelta(days=6))
        except store.StoreError as exc:
            raise _bad(exc.messages_fa) from None
        if end < start:
            raise _bad(["تاریخ پایان پیش از تاریخ شروع است."])
        if (end - start).days + 1 > MAX_DAYS:
            raise _bad([f"بازه تقویم حداکثر {MAX_DAYS} روز است."])
        levels = _list(importance, upper=False)
        if levels is not None and any(v not in IMPORTANCE_LEVELS for v in levels):
            raise _bad(["اهمیت باید از low، medium و high باشد."])
        curs = _list(currencies, upper=True)

        def at(day: dt.date) -> dt.datetime:
            naive = dt.datetime.combine(day, dt.time(0, 0))
            return (naive.replace(tzinfo=zone) if zone is not None else naive.astimezone()).astimezone(dt.timezone.utc)

        events = calendar.events(at(start), at(end + dt.timedelta(days=1)), importance=levels, currencies=curs)
        settings = calendar.settings()
        nxt = calendar.next_event(now, importance={"high"}, currencies=settings.currencies)
        if is_dev_mode():
            logger.debug("calendar api %s..%s %s importance=%s currencies=%s -> %d event(s)", start, end, name,
                         levels, curs, len(events))
        return {"from": start.isoformat(), "to": end.isoformat(), "tz": name,
                "now_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "events": [_out(e, zone, now) for e in events],
                "next_high": _out(nxt, zone, now) if nxt is not None else None}

    @router.get("/api/calendar", response_model=CalendarResponse, response_model_by_alias=True)
    def get_calendar(from_: str | None = Query(default=None, alias="from", max_length=10),
                     to: str | None = Query(default=None, max_length=10),
                     tz: str | None = Query(default=None, max_length=64),
                     importance: str | None = Query(default=None, max_length=40),
                     currencies: str | None = Query(default=None, max_length=120)) -> dict[str, Any]:
        out = build(from_, to, tz, importance, currencies)
        return {**out, "status": calendar.status(), "settings": calendar.settings().model_dump()}

    @router.get("/api/user/calendar", response_model=CalendarResponse, response_model_by_alias=True,
                response_model_exclude_none=True)
    def get_user_calendar(from_: str | None = Query(default=None, alias="from", max_length=10),
                          to: str | None = Query(default=None, max_length=10),
                          tz: str | None = Query(default=None, max_length=64),
                          importance: str | None = Query(default=None, max_length=40),
                          currencies: str | None = Query(default=None, max_length=120)) -> dict[str, Any]:
        return build(from_, to, tz, importance, currencies)  # public facts only: no status, no settings

    @router.get("/api/calendar/settings")
    def get_settings() -> dict[str, Any]:
        return calendar.settings().model_dump()

    @router.post("/api/calendar/settings")
    def post_settings(req: CalendarSettingsRequest) -> dict[str, Any]:
        try:
            saved = calendar.settings_store.update(req.model_dump(exclude_none=True))
        except SettingsError as exc:
            raise _bad(exc.messages_fa) from None
        if is_dev_mode():
            logger.debug("calendar settings saved: %s", saved.model_dump())
        return saved.model_dump()

    @router.post("/api/calendar/refresh")
    def post_refresh() -> dict[str, Any]:
        return calendar.refresh(force=True)

    return router


def wire_calendar(calendar: EconomicCalendar, *, log: Any, notifier: Callable[[], Any], sessions: Any,
                  backtests: Any, data_dir: Path, system: str) -> CalendarWatcher:
    """Warnings -> the page's event log (alert row, read by the Telegram bot and the users' chats) + the Windows
    toast / beep of a session notifier (the page's notification ticks apply); the news pause -> every new live
    session (``sessions.entry_filter_factory``) and every backtest day (``backtests.entry_filter_for``)."""

    def prefs() -> dict[str, Any]:
        return store.read_ui_settings(data_dir, system)

    def deliver(warning: CalendarWarning) -> None:
        name = str(prefs().get("display_tz") or "Asia/Tehran")
        try:
            zone = _zone(name)
        except HTTPException:
            zone = ZoneInfo("Asia/Tehran")
        title, body, toast = warning.texts(lambda t: _local(t, zone).strftime("%H:%M"))
        UiNotifier(log, notifier(), prefs=prefs).notify(title, body, kind="calendar", toast=toast,
                                                        data=warning.to_dict())

    watcher = CalendarWatcher(calendar, deliver)
    calendar.on_tick(watcher)
    sessions.entry_filter_factory = lambda: session_pause(calendar)
    backtests.entry_filter_for = lambda day: day_pause(calendar, day)
    return watcher


__all__ = ["CalendarResponse", "CalendarSettingsRequest", "calendar_router", "wire_calendar"]
