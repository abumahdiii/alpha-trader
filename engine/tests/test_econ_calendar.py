"""Economic calendar (P9): parsing both feeds, UTC / DST, cache + offline fallback, warnings timing (no network:
``httpx.MockTransport`` only)."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import httpx
import pytest

from alpha_engine.econ_calendar import CalendarEvent, CalendarWatcher, EconomicCalendar
from alpha_engine.econ_calendar.cache import CalendarCache, parse_import
from alpha_engine.econ_calendar.forexfactory import (FF_JSON_URL, FF_XML_URL, FeedError, fetch_week, parse_ff_json,
                                                     parse_ff_xml)
from alpha_engine.econ_calendar.settings import SettingsError, SettingsStore

FIX = Path(__file__).resolve().parent / "fixtures" / "calendar"
JSON_BODY = (FIX / "ff_thisweek.json").read_bytes()
XML_BODY = (FIX / "ff_thisweek.xml").read_bytes()
UTC = dt.timezone.utc


def utc(*args: int) -> dt.datetime:
    return dt.datetime(*args, tzinfo=UTC)


class Clock:
    def __init__(self, now: dt.datetime) -> None:
        self.now = now

    def __call__(self) -> dt.datetime:
        return self.now


def transport(routes: dict[str, tuple[int, bytes]], calls: list[str] | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if calls is not None:
            calls.append(url)
        assert "AlphaTrader" in request.headers["user-agent"]  # generic client name only
        status, body = routes.get(url, (404, b""))
        return httpx.Response(status, content=body)

    return httpx.MockTransport(handler)


# ------------------------------------------------------------------------------------------------ parsing

def test_ff_json_new_york_offsets_become_utc_and_bad_rows_are_skipped() -> None:
    events, skipped = parse_ff_json(JSON_BODY)
    assert skipped == 2  # "not a date" + unknown impact
    nfp = next(e for e in events if e.title == "Non-Farm Employment Change")
    assert nfp.time == utc(2026, 12, 4, 13, 30)  # 08:30 New York (EST, -05:00)
    assert (nfp.currency, nfp.importance, nfp.forecast, nfp.previous, nfp.actual) == ("USD", "high", "180K", "150K", "")
    holiday = next(e for e in events if e.title == "Bank Holiday")
    assert holiday.holiday and holiday.importance == "low"
    assert {e.importance for e in events} == {"low", "medium", "high"}
    assert nfp.id == CalendarEvent(time=nfp.time, currency="USD", importance="High",
                                   title="Non-Farm Employment Change", source="ff").id  # stable id


def test_ff_json_summer_time_offset() -> None:
    body = json.dumps([{"title": "Non-Farm Employment Change", "country": "USD", "date": "2026-07-02T08:30:00-04:00",
                        "impact": "High"}]).encode()
    (ev,), _ = parse_ff_json(body)
    assert ev.time == utc(2026, 7, 2, 12, 30)  # EDT: one hour earlier in UTC than in winter


def test_ff_json_refuses_a_non_list_body() -> None:
    with pytest.raises(FeedError):
        parse_ff_json(b'{"error": "x"}')
    with pytest.raises(FeedError):
        parse_ff_json(b"<html>")


def test_ff_xml_gmt_clock_all_day_and_bad_time() -> None:
    events, skipped = parse_ff_xml(XML_BODY)
    assert skipped == 1
    nfp = next(e for e in events if e.title == "Non-Farm Employment Change")
    assert nfp.time == utc(2026, 12, 4, 13, 30) and not nfp.all_day
    holiday = next(e for e in events if e.title == "Bank Holiday")
    assert holiday.all_day and holiday.holiday and holiday.time == utc(2026, 11, 30)
    # the same clock text read in another zone (the parameter of the assumption)
    events_ny, _ = parse_ff_xml(XML_BODY, tz="America/New_York")
    assert next(e for e in events_ny if e.title.startswith("Non-Farm")).time == utc(2026, 12, 4, 18, 30)


def test_ff_xml_with_entities_is_refused() -> None:
    evil = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><weeklyevents>&a;</weeklyevents>'
    with pytest.raises(FeedError):
        parse_ff_xml(evil)


def test_import_csv_and_json() -> None:
    csv_body = ("time_utc,currency,importance,title,forecast,previous,actual\n"
                "2026-11-20T13:30:00Z,USD,3,Non-Farm Employment Change,100K,90K,120K\n"
                "bad,USD,high,x,,,\n").encode()
    events, skipped = parse_import(csv_body, "w47.csv")
    assert skipped == 1 and events[0].importance == "high" and events[0].actual == "120K"
    assert events[0].source == "import"
    js = json.dumps({"events": [events[0].to_dict()]}).encode()
    again, _ = parse_import(js, "w47.json")
    assert again[0].time == events[0].time and again[0].title == events[0].title
    with pytest.raises(ValueError):
        parse_import(b"x", "w47.txt")


# ------------------------------------------------------------------------------------------------ fetching

def test_fetch_falls_back_to_xml_when_json_fails() -> None:
    calls: list[str] = []
    with httpx.Client(transport=transport({FF_JSON_URL: (500, b""), FF_XML_URL: (200, XML_BODY)}, calls)) as c:
        result = fetch_week(c)
    assert calls == [FF_JSON_URL, FF_XML_URL]
    assert result.source == "ff_xml" and result.notes_fa and len(result.events) == 3


def test_fetch_stops_at_429() -> None:
    calls: list[str] = []
    with httpx.Client(transport=transport({FF_JSON_URL: (429, b"")}, calls)) as c:
        with pytest.raises(FeedError) as err:
            fetch_week(c)
    assert err.value.rate_limited and calls == [FF_JSON_URL]  # the XML of the same host is not asked


def test_fetch_network_error_is_a_feed_error() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    with httpx.Client(transport=httpx.MockTransport(boom)) as c:
        with pytest.raises(FeedError) as err:
            fetch_week(c)
    assert "ConnectError" in err.value.message_fa


# --------------------------------------------------------------------------------------- cache + service

def test_refresh_caches_on_disk_and_serves_offline(tmp_path: Path) -> None:
    clock = Clock(utc(2026, 11, 30, 8))
    cal = EconomicCalendar(tmp_path, transport=transport({FF_JSON_URL: (200, JSON_BODY)}), clock=clock)
    st = cal.refresh(force=True)
    assert st["source"] == "ff_json" and st["last_error_fa"] is None and st["events_cached"] == 7
    assert (tmp_path / "calendar" / "events" / "2026-11-30.json").is_file()
    high_usd = cal.events(utc(2026, 11, 30), utc(2026, 12, 7), importance={"high"}, currencies={"USD"})
    assert [e.title for e in high_usd] == ["ISM Manufacturing PMI", "Non-Farm Employment Change", "Unemployment Rate"]
    assert cal.next_event(utc(2026, 12, 2), importance={"high"}, currencies={"usd"}).title == "Non-Farm Employment Change"
    assert cal.upcoming(utc(2026, 12, 4, 13), dt.timedelta(hours=1), importance={"high"})[0].time == utc(2026, 12, 4, 13, 30)
    assert cal.covered(utc(2026, 12, 3), utc(2026, 12, 4)) and not cal.covered(utc(2026, 11, 16), utc(2026, 11, 17))

    # a new start with no network: the cache answers; the error is shown and the next try waits (backoff)
    calls: list[str] = []
    offline = EconomicCalendar(tmp_path, transport=transport({}, calls), clock=clock)
    st2 = offline.refresh(force=True)
    assert calls == [FF_JSON_URL, FF_XML_URL]
    assert st2["offline"] and st2["last_error_fa"] and st2["events_cached"] == 7
    assert st2["next_try_utc"] == "2026-11-30T08:05:00Z"
    assert len(offline.events(utc(2026, 11, 30), utc(2026, 12, 7))) == 7
    offline.refresh()  # not due yet: no new request
    assert len(calls) == 2


def test_merge_replaces_inside_the_span_and_keeps_older_weeks(tmp_path: Path) -> None:
    cache = CalendarCache(tmp_path)
    old = CalendarEvent(time=utc(2026, 11, 20, 13, 30), currency="USD", importance="high", title="Old week")
    moved = CalendarEvent(time=utc(2026, 12, 2, 15), currency="USD", importance="high", title="Moved release")
    cache.merge([old], (old.time, old.time), "ff_json", utc(2026, 11, 20))
    cache.merge([moved], (utc(2026, 11, 30), utc(2026, 12, 5)), "ff_json", utc(2026, 11, 30))
    moved_later = CalendarEvent(time=utc(2026, 12, 3, 15), currency="USD", importance="high", title="Moved release")
    cache.merge([moved_later], (utc(2026, 11, 30), utc(2026, 12, 5)), "ff_json", utc(2026, 12, 1))
    titles = [(e.title, e.time) for e in cache.cached_events()]
    assert titles == [("Old week", old.time), ("Moved release", moved_later.time)]  # the old time is gone
    assert len(cache.spans()) == 2  # 20 Nov and 30 Nov..5 Dec are more than a weekend apart


def test_due_waits_for_the_refresh_interval_after_a_restart(tmp_path: Path) -> None:
    clock = Clock(utc(2026, 11, 30, 8))
    calls: list[str] = []
    cal = EconomicCalendar(tmp_path, transport=transport({FF_JSON_URL: (200, JSON_BODY)}, calls), clock=clock)
    cal.tick()
    assert calls == [FF_JSON_URL]
    restarted = EconomicCalendar(tmp_path, transport=transport({FF_JSON_URL: (200, JSON_BODY)}, calls), clock=clock)
    clock.now += dt.timedelta(minutes=20)
    restarted.tick()
    assert len(calls) == 1  # the cache is 20 min old, interval 60
    clock.now += dt.timedelta(minutes=41)
    restarted.tick()
    assert len(calls) == 2


def test_import_files_join_the_index(tmp_path: Path) -> None:
    folder = tmp_path / "calendar" / "import"
    folder.mkdir(parents=True)
    (folder / "w47.csv").write_text("time_utc,currency,importance,title\n2026-11-20T13:30:00Z,USD,high,NFP\n",
                                    encoding="utf-8")
    (folder / "bad.json").write_text("{", encoding="utf-8")
    cal = EconomicCalendar(tmp_path, fetcher=lambda: (_ for _ in ()).throw(FeedError("x")))
    assert [e.title for e in cal.events(utc(2026, 11, 20), utc(2026, 11, 21))] == ["NFP"]
    assert cal.covered(utc(2026, 11, 20), utc(2026, 11, 21))
    assert any("bad.json" in n for n in cal.status()["notes_fa"])
    assert any("MT5" in n for n in cal.status()["notes_fa"]) and cal.status()["mt5_calendar"] is False


def test_settings_validation_and_persistence(tmp_path: Path) -> None:
    store = SettingsStore(tmp_path)
    assert store.read().model_dump() == {"currencies": ["USD"], "warn_enabled": True, "warn_minutes": 15,
                                         "pause_enabled": False, "pause_before_min": 15, "pause_after_min": 15,
                                         "refresh_minutes": 60}
    saved = store.update({"currencies": "usd, eur", "pause_enabled": True, "pause_after_min": 30})
    assert saved.currencies == ["USD", "EUR"] and SettingsStore(tmp_path).read().pause_after_min == 30
    with pytest.raises(SettingsError) as err:
        store.update({"warn_minutes": 0, "currencies": "DOLLAR"})
    assert len(err.value.messages_fa) == 2
    with pytest.raises(SettingsError):
        store.update({"refresh_minutes": 5})  # the publisher's limit


# ------------------------------------------------------------------------------------------------ warnings

def _calendar_with_events(tmp_path: Path, clock: Clock) -> EconomicCalendar:
    cal = EconomicCalendar(tmp_path, transport=transport({FF_JSON_URL: (200, JSON_BODY)}), clock=clock)
    cal.refresh(force=True)
    return cal


def test_warning_fires_once_at_the_lead_time_grouped_by_release(tmp_path: Path) -> None:
    clock = Clock(utc(2026, 12, 4, 13, 14, 40))
    cal = _calendar_with_events(tmp_path, clock)
    sent = []
    watcher = CalendarWatcher(cal, sent.append)
    watcher(clock.now)
    assert sent == []  # 15 min 20 s before the release
    clock.now = utc(2026, 12, 4, 13, 15, 10)
    watcher(clock.now)
    assert len(sent) == 1
    w = sent[0]
    assert w.minutes_left == 15 and w.time == utc(2026, 12, 4, 13, 30)
    assert [e.title for e in w.events] == ["Non-Farm Employment Change", "Unemployment Rate"]
    title, body, toast = w.texts(lambda t: t.astimezone(dt.timezone(dt.timedelta(hours=3, minutes=30))).strftime("%H:%M"))
    assert title == "خبر مهم تا 15 دقیقه دیگر: USD"
    assert body.splitlines()[0] == "17:00 — USD Non-Farm Employment Change (پیش‌بینی 180K، قبلی 150K)"
    assert toast == ("خبر مهم USD تا 15 دقیقه", "17:00 Non-Farm Employment Change +1")
    clock.now += dt.timedelta(seconds=30)
    watcher(clock.now)
    assert len(sent) == 1
    # a restart (new watcher, same data dir) does not repeat it
    again = []
    CalendarWatcher(cal, again.append)(clock.now)
    assert again == []


def test_late_start_warns_at_once_and_settings_filter(tmp_path: Path) -> None:
    clock = Clock(utc(2026, 12, 1, 14, 55))  # ISM 15:00 UTC, the app started 5 minutes before
    cal = _calendar_with_events(tmp_path, clock)
    sent = []
    CalendarWatcher(cal, sent.append)(clock.now)
    assert [w.minutes_left for w in sent] == [5] and sent[0].events[0].title == "ISM Manufacturing PMI"

    # EUR is not in the default currencies; the medium PMI (14:45) never warns
    clock.now = utc(2026, 12, 2, 13, 50)
    CalendarWatcher(cal, sent.append)(clock.now)
    assert len(sent) == 1
    cal.settings_store.update({"currencies": "USD,EUR"})
    CalendarWatcher(cal, sent.append)(clock.now)
    assert sent[-1].events[0].title == "ECB President Lagarde Speaks"
    cal.settings_store.update({"warn_enabled": False})
    clock.now = utc(2026, 12, 4, 13, 20)
    CalendarWatcher(cal, sent.append)(clock.now)
    assert len(sent) == 2


def test_a_failing_channel_does_not_break_the_tick(tmp_path: Path) -> None:
    clock = Clock(utc(2026, 12, 4, 13, 20))
    cal = _calendar_with_events(tmp_path, clock)

    def broken(_w: object) -> None:
        raise RuntimeError("toast down")

    cal.on_tick(CalendarWatcher(cal, broken))
    cal.tick()  # never raises
