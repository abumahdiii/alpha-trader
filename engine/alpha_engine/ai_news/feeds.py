"""RSS / Atom news feeds for the AI news analysis (P13). Their text is UNTRUSTED (prompt injection): it is only ever
passed to the model as quoted data, and whatever the model makes of it goes through the safety cap in code.

* fetched with ``httpx`` (``transport`` injectable for the tests), 10 s timeout, at most 1 MB read (streamed; a
  larger answer is cut and refused), ``http``/``https`` only, a generic User-Agent (nothing about the user);
* cached under ``<ai dir>/feeds/<sha16 of url>.xml`` + ``feeds/state.json``; asked again only when the cache is older
  than ``max_age_min`` (default 15); on error the cache is used;
* parsed with the stdlib ``xml.etree`` like the calendar feed: a document with a DTD or an entity declaration is
  refused (no entity expansion tricks), HTML is stripped from titles / summaries, every text is cut short.
"""

from __future__ import annotations

import datetime as dt
import email.utils
import hashlib
import html
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from ..econ_calendar.cache import atomic_write
from ..logging_setup import get_logger, is_dev_mode

logger = get_logger(__name__)

FETCH_TIMEOUT_S = 10.0
MAX_FEED_BYTES = 1024 * 1024
MAX_TITLE = 200
MAX_SUMMARY = 300
USER_AGENT = "AlphaTrader-News/1.0"
_TAG = re.compile(r"<[^>]{0,2000}>")
_WS = re.compile(r"\s+")


class FeedParseError(ValueError):
    pass


@dataclass(frozen=True)
class FeedItem:
    source: str
    title: str
    summary: str
    published_utc: str | None  # ISO UTC, None when the feed gave no readable date

    def to_dict(self) -> dict[str, Any]:
        return {"source": self.source, "title": self.title, "summary": self.summary,
                "published_utc": self.published_utc}


def _text(value: str | None, limit: int) -> str:
    out = html.unescape(_TAG.sub(" ", value or ""))
    out = _WS.sub(" ", out).strip()
    return out if len(out) <= limit else out[:limit - 1] + "…"


def _date(value: str | None) -> str | None:
    raw = (value or "").strip()
    if not raw:
        return None
    t: dt.datetime | None = None
    try:
        t = email.utils.parsedate_to_datetime(raw)  # RSS: RFC 822
    except (TypeError, ValueError, IndexError):
        try:
            t = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))  # Atom: RFC 3339
        except ValueError:
            return None
    if t is None:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def parse_feed(data: bytes, source: str = "") -> list[FeedItem]:
    """Items of an RSS 2.0 or Atom document (newest first when dated). Raises :class:`FeedParseError`."""
    head = data[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in data.upper():
        raise FeedParseError("feed declares a DTD / entities")
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        raise FeedParseError("not XML") from None
    out: list[FeedItem] = []
    for node in root.iter():
        name = _local(node.tag)
        if name not in ("item", "entry"):
            continue
        fields: dict[str, str] = {}
        for child in node:
            cname = _local(child.tag)
            if cname in ("title", "description", "summary", "content", "pubDate", "published", "updated"):
                fields.setdefault(cname, "".join(child.itertext()))
        title = _text(fields.get("title"), MAX_TITLE)
        if not title:
            continue
        summary = _text(fields.get("description") or fields.get("summary") or fields.get("content"), MAX_SUMMARY)
        when = _date(fields.get("pubDate") or fields.get("published") or fields.get("updated"))
        out.append(FeedItem(source=source, title=title, summary=summary, published_utc=when))
    out.sort(key=lambda i: i.published_utc or "", reverse=True)
    return out


def _key(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


class FeedReader:
    def __init__(self, folder: Path | str, *, transport: httpx.BaseTransport | None = None,
                 clock: Callable[[], dt.datetime] | None = None) -> None:
        self.folder = Path(folder) / "feeds"
        self._transport = transport
        self._clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))

    def _state(self) -> dict[str, Any]:
        try:
            raw = json.loads((self.folder / "state.json").read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            return {}

    def _fetch(self, url: str) -> bytes:
        if not re.match(r"^https?://", url):
            raise FeedParseError("not http(s)")
        with httpx.Client(transport=self._transport, timeout=FETCH_TIMEOUT_S, follow_redirects=True) as client:
            with client.stream("GET", url, headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, "
                                                    "application/atom+xml, application/xml, text/xml"}) as r:
                if r.status_code != 200:
                    raise FeedParseError(f"HTTP {r.status_code}")
                buf = bytearray()
                for chunk in r.iter_bytes():
                    buf.extend(chunk)
                    if len(buf) > MAX_FEED_BYTES:
                        raise FeedParseError("feed too large")
                return bytes(buf)

    def items(self, urls: Sequence[str], *, max_items: int = 20, max_age_min: int = 15
              ) -> tuple[list[FeedItem], list[str]]:
        """``(newest items of all feeds, Persian notes)``; never raises."""
        now = self._clock()
        state = self._state()
        notes: list[str] = []
        items: list[FeedItem] = []
        changed = False
        for url in urls:
            key = _key(url)
            path = self.folder / f"{key}.xml"
            row = state.get(key) or {}
            fresh = False
            try:
                last = dt.datetime.fromisoformat(str(row.get("fetched_utc", "")).replace("Z", "+00:00"))
                fresh = path.is_file() and now - last < dt.timedelta(minutes=max_age_min)
            except ValueError:
                pass
            host = re.sub(r"^https?://([^/]+).*$", r"\1", url)
            if not fresh:
                try:
                    data = self._fetch(url)
                    parse_feed(data, host)  # only a readable feed replaces the cache
                    atomic_write(path, data)
                    state[key] = {"url": url, "fetched_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "error": None}
                except (httpx.HTTPError, FeedParseError, OSError) as exc:
                    state[key] = {**row, "url": url, "error": type(exc).__name__}
                    notes.append(f"فید {host} خوانده نشد؛ " + ("از نسخه ذخیره‌شده استفاده شد." if path.is_file()
                                                            else "تیتری از آن نیامد."))
                    if is_dev_mode():
                        logger.debug("ai feeds: %s not fetched (%s)", host, type(exc).__name__)
                changed = True
            if path.is_file():
                try:
                    items.extend(parse_feed(path.read_bytes(), host))
                except (FeedParseError, OSError):
                    notes.append(f"نسخه ذخیره‌شده فید {host} خوانده نشد.")
        if changed:
            try:
                atomic_write(self.folder / "state.json", json.dumps(state).encode("utf-8"))
            except OSError:
                pass
        items.sort(key=lambda i: i.published_utc or "", reverse=True)
        return items[:max(0, int(max_items))], notes


__all__ = ["FeedItem", "FeedParseError", "FeedReader", "parse_feed"]
