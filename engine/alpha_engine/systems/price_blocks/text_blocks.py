"""Daily price blocks from plain text (the channel's post, pasted into a ``.txt`` file) -> the blocks CSV.

The text is the daily channel message as-is, for example::

    مورخ ۲۰ آذر ۱۴۰۵ (جمعه ۱۱ دسامبر)

    3819 - 3820  🔵
    3814 - 3815
    3768 - 3769  🔵🔴
    💰 قیمت کلوز: 3683.34
    3660 - 3661  🔵🔴

Rules:

* **Block line** = two prices separated by ``-`` / ``–`` / ``—`` / ``تا`` at the start of the line; their order does
  not matter (lower = min, upper = max). Persian/Arabic digits and the Persian decimal sign are accepted.
* **Importance** from the rest of the line: 🔵 (or ``blue`` / ``آبی``) and 🔴 (or ``red`` / ``قرمز``);
  both -> ``blue_red``; neither -> ``none``.
* **Day** (in order): the ``day`` argument; an ISO date ``2026-12-11`` in the text; a Jalali date
  ``۲۰ آذر ۱۴۰۵`` (converted to Gregorian; when the text also names the Gregorian day/month, e.g.
  ``۱۱ دسامبر``, both must agree); a Gregorian ``11 دسامبر`` / ``11 December`` with the year of ``fallback_day``;
  finally ``fallback_day`` itself. The blocks are valid for that whole UTC day (``00:00`` to ``23:59``).
* **Other symbols**: the post may also carry a map of another symbol (``یورو/دلار``). A non-block line naming one
  switches the blocks off until a line names gold (``طلا`` / ``اونس`` / ``XAU``), so its prices never become blocks.
* Everything else (the close-price line, titles, emojis-only lines) is ignored. A line that starts with a number
  but is not a valid block line is an error, so a typo never silently drops a block.

Output: the exact CSV :mod:`.inputs` reads, ids ``<yyyymmdd>-NN`` in ascending price order, prices with two
decimals. Worked example: ``3768 - 3769  🔵🔴`` on 2026-12-11 ->
``20261211-NN,2026-12-11 00:00,2026-12-11 23:59,3769.00,3768.00,blue_red``.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass

from .inputs import load_block_set

MAX_BLOCK_WIDTH = 20.0  # a wider "block" is almost surely a typo (e.g. 3819 - 3829)

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٫", "01234567890123456789.")
_NUM = r"(\d+(?:\.\d+)?)"
_BLOCK_RE = re.compile(rf"^\s*{_NUM}\s*(?:-|–|—|−|تا)\s*{_NUM}(.*)$")
_STARTS_NUM = re.compile(r"^\s*\d")
_ISO_RE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")

JALALI_MONTHS = {"فروردین": 1, "اردیبهشت": 2, "خرداد": 3, "تیر": 4, "مرداد": 5, "امرداد": 5, "شهریور": 6,
                 "مهر": 7, "آبان": 8, "آذر": 9, "دی": 10, "بهمن": 11, "اسفند": 12}
GREGORIAN_MONTHS = {
    "ژانویه": 1, "ژانویهٔ": 1, "فوریه": 2, "مارس": 3, "آوریل": 4, "مه": 5, "می": 5, "ژوئن": 6, "ژوئیه": 7,
    "جولای": 7, "اوت": 8, "آگوست": 8, "سپتامبر": 9, "اکتبر": 10, "نوامبر": 11, "دسامبر": 12,
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_JALALI_RE = re.compile(rf"(\d{{1,2}})\s+({'|'.join(sorted(JALALI_MONTHS, key=len, reverse=True))})\s+(\d{{4}})")
_GREG_RE = re.compile(rf"(\d{{1,2}})\s+({'|'.join(sorted(GREGORIAN_MONTHS, key=len, reverse=True))})(?![A-Za-z؀-ۿ])",
                      re.IGNORECASE)

_GOLD_RE = re.compile(r"طلا|اونس|gold|xau", re.IGNORECASE)
_OTHER_SYMBOL_RE = re.compile(r"یورو|پوند|نفت|نقره|بیت\s*کوین|بیتکوین|نزدک|داوجونز|\b(?:eur|gbp|btc|xag|usd/?jpy|nas100|us30|wti|brent)",
                              re.IGNORECASE)


@dataclass(frozen=True)
class TextBlocks:
    day: dt.date
    csv_bytes: bytes
    count: int
    day_source: str  # "argument" | "iso" | "jalali" | "gregorian" | "fallback"


def jalali_to_gregorian(jy: int, jm: int, jd: int) -> dt.date:
    """Jalali (Solar Hijri) -> Gregorian. 1405-09-20 -> 2026-12-11."""
    if not (1 <= jm <= 12 and 1 <= jd <= (31 if jm <= 6 else 30)):
        raise ValueError(f"تاریخ شمسی نامعتبر است: {jy}/{jm}/{jd}.")
    jy += 1595
    days = -355668 + 365 * jy + (jy // 33) * 8 + ((jy % 33) + 3) // 4 + jd
    days += (jm - 1) * 31 if jm < 7 else (jm - 7) * 30 + 186
    gy = 400 * (days // 146097)
    days %= 146097
    if days > 36524:
        days -= 1
        gy += 100 * (days // 36524)
        days %= 36524
        if days >= 365:
            days += 1
    gy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        gy += (days - 1) // 365
        days = (days - 1) % 365
    return dt.date(gy, 1, 1) + dt.timedelta(days=days)


def _normalize(text: str) -> str:
    return text.translate(_DIGITS).replace("‌", " ")


def _find_day(text: str, day: dt.date | None, fallback_day: dt.date | None) -> tuple[dt.date, str]:
    if day is not None:
        return day, "argument"
    iso = _ISO_RE.search(text)
    if iso:
        try:
            return dt.date(int(iso[1]), int(iso[2]), int(iso[3])), "iso"
        except ValueError:
            raise ValueError(f"تاریخ «{iso[0]}» نامعتبر است.") from None
    greg = _GREG_RE.search(text)
    jal = _JALALI_RE.search(text)
    if jal:
        found = jalali_to_gregorian(int(jal[3]), JALALI_MONTHS[jal[2]], int(jal[1]))
        if greg and (int(greg[1]), GREGORIAN_MONTHS[greg[2].lower()]) != (found.day, found.month):
            raise ValueError(f"تاریخ شمسی «{jal[0]}» ({found.isoformat()}) با تاریخ میلادی «{greg[0]}» "
                             "در متن نمی‌خواند؛ متن را اصلاح کنید.")
        return found, "jalali"
    if greg and fallback_day is not None:
        try:
            return dt.date(fallback_day.year, GREGORIAN_MONTHS[greg[2].lower()], int(greg[1])), "gregorian"
        except ValueError:
            raise ValueError(f"تاریخ «{greg[0]}» نامعتبر است.") from None
    if fallback_day is not None:
        return fallback_day, "fallback"
    raise ValueError("تاریخ در متن پیدا نشد؛ تاریخ را مشخص کنید (مثلا --date 2026-12-11).")


def _importance(rest: str) -> str:
    low = rest.lower()
    blue = "🔵" in rest or "blue" in low or "آبی" in rest
    red = "🔴" in rest or "red" in low or "قرمز" in rest
    return "blue_red" if blue and red else "blue" if blue else "red" if red else "none"


def parse_blocks_text(text: str, *, day: dt.date | None = None,
                      fallback_day: dt.date | None = None) -> TextBlocks:
    """Text -> validated blocks CSV bytes. Raises ``ValueError`` with a Persian message."""
    norm = _normalize(text.lstrip("﻿"))
    block_day, source = _find_day(norm, day, fallback_day)
    rows: list[tuple[float, float, str]] = []
    gold = True  # in the gold part of the post (see "Other symbols")
    for n, line in enumerate(norm.splitlines(), start=1):
        if _ISO_RE.search(line):  # a date line (2026-12-11) is not a block
            continue
        m = _BLOCK_RE.match(line)
        if not m and _GOLD_RE.search(line):
            gold = True
        elif not m and _OTHER_SYMBOL_RE.search(line):
            gold = False
        if not gold:
            continue
        if not m:
            if _STARTS_NUM.match(line) and not _JALALI_RE.search(line) and not _GREG_RE.search(line):
                raise ValueError(f"خط {n} قابل خواندن نیست: «{line.strip()}» (قالب درست: 3819 - 3820 🔵).")
            continue
        a, b = float(m[1]), float(m[2])
        lower, upper = min(a, b), max(a, b)
        if lower <= 0:
            raise ValueError(f"خط {n}: قیمت باید مثبت باشد: «{line.strip()}».")
        if upper - lower > MAX_BLOCK_WIDTH:
            raise ValueError(f"خط {n}: پهنای بلوک {upper - lower:g} دلار است (بیشتر از {MAX_BLOCK_WIDTH:g}); "
                             f"احتمالا اشتباه تایپی است: «{line.strip()}».")
        rows.append((lower, upper, _importance(m[3])))
    if not rows:
        raise ValueError("هیچ بلوکی در متن پیدا نشد (هر بلوک یک خط مثل «3819 - 3820 🔵»).")
    rows.sort()
    stamp, iso = block_day.strftime("%Y%m%d"), block_day.isoformat()
    lines = ["block_id,valid_from,valid_to,upper,lower,importance"]
    lines += [f"{stamp}-{i:02d},{iso} 00:00,{iso} 23:59,{upper:.2f},{lower:.2f},{imp}"
              for i, (lower, upper, imp) in enumerate(rows)]
    data = ("\n".join(lines) + "\n").encode("utf-8")
    load_block_set(data)  # same validation as an uploaded CSV
    return TextBlocks(day=block_day, csv_bytes=data, count=len(rows), day_source=source)


def looks_like_blocks_text(data: bytes, filename: str | None) -> bool:
    """A ``.txt`` file, or content whose first non-empty line is not the CSV header."""
    if (filename or "").lower().endswith(".txt"):
        return True
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    return bool(first) and not first.lower().startswith("block_id")


def text_blocks_filename(day: dt.date) -> str:
    return f"blocks_{day.isoformat()}_channel.csv"


__all__ = ["MAX_BLOCK_WIDTH", "TextBlocks", "jalali_to_gregorian", "looks_like_blocks_text", "parse_blocks_text",
           "text_blocks_filename"]
