"""Persian texts of the calendar warnings (one catalog; the page texts are in the ``CAL_TEXT`` object of the page)."""

from __future__ import annotations

T = {
    "warn_title": "خبر مهم تا {minutes} دقیقه دیگر: {currencies}",
    "warn_title_now": "خبر مهم همین حالا: {currencies}",
    "warn_line": "{time} — {currency} {title}",
    "forecast": "پیش‌بینی {value}",
    "previous": "قبلی {value}",
    "toast_title": "خبر مهم {currencies} تا {minutes} دقیقه",
}

__all__ = ["T"]
