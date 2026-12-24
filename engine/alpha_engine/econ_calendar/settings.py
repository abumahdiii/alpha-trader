"""Calendar settings (P9), saved in ``data/calendar/settings.json`` (kept apart from the signals page's
``ui_settings.json``, so the calendar never rewrites the trading settings).

=====================  =========  ===============================================================================
key                    default    meaning
=====================  =========  ===============================================================================
``currencies``         ``USD``    currencies whose HIGH-impact events matter (gold = USD); 3-letter codes
``warn_enabled``       true       warn before each high-impact event of those currencies
``warn_minutes``       15         how many minutes before (1..240)
``pause_enabled``      false      "news pause": no NEW signal from ``pause_before_min`` before to
                                  ``pause_after_min`` after such an event (live sessions and backtests)
``pause_before_min``   15         0..240
``pause_after_min``    15         0..240
``refresh_minutes``    60         how often the Forex Factory feed is asked (30..1440; the publisher limits it)
=====================  =========  ===============================================================================

The Telegram tick of the warnings is ``telegram_calendar_enabled`` in the page settings, next to the other
Telegram ticks (the bot reads all its ticks from there).
"""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .cache import calendar_dir, read_json, write_json

_CODE = re.compile(r"^[A-Z]{3}$")


class CalendarSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    currencies: list[str] = Field(default_factory=lambda: ["USD"], min_length=1, max_length=12)
    warn_enabled: bool = True
    warn_minutes: int = Field(default=15, ge=1, le=240)
    pause_enabled: bool = False
    pause_before_min: int = Field(default=15, ge=0, le=240)
    pause_after_min: int = Field(default=15, ge=0, le=240)
    refresh_minutes: int = Field(default=60, ge=30, le=1440)

    @field_validator("currencies", mode="before")
    @classmethod
    def _codes(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = [v for v in re.split(r"[,\s]+", value) if v]
        if not isinstance(value, list):
            raise ValueError("currencies must be a list")
        out: list[str] = []
        for item in value:
            code = str(item).strip().upper()
            if not _CODE.match(code):
                raise ValueError(f"ارز نامعتبر: {item}")
            if code not in out:
                out.append(code)
        return out


SETTINGS_ERRORS_FA = {
    "currencies": "ارزها باید کد سه‌حرفی باشند (مثلا USD یا USD,EUR).",
    "warn_minutes": "زمان هشدار باید بین ۱ و ۲۴۰ دقیقه باشد.",
    "pause_before_min": "توقف پیش از خبر باید بین ۰ و ۲۴۰ دقیقه باشد.",
    "pause_after_min": "توقف بعد از خبر باید بین ۰ و ۲۴۰ دقیقه باشد.",
    "refresh_minutes": "فاصله به‌روزرسانی باید بین ۳۰ و ۱۴۴۰ دقیقه باشد.",
}


class SettingsError(ValueError):
    def __init__(self, messages_fa: list[str]) -> None:
        super().__init__("\n".join(messages_fa))
        self.messages_fa = messages_fa


class SettingsStore:
    def __init__(self, data_dir: Path | str) -> None:
        self.path = calendar_dir(data_dir) / "settings.json"
        self._lock = threading.Lock()

    def read(self) -> CalendarSettings:
        raw = read_json(self.path)
        if isinstance(raw, dict):
            try:
                return CalendarSettings.model_validate(raw)
            except ValidationError:
                pass  # a hand-edited bad file: the defaults (the next save rewrites it)
        return CalendarSettings()

    def update(self, values: dict[str, Any]) -> CalendarSettings:
        """Validate ``values`` over the saved settings and save; raises :class:`SettingsError` (Persian)."""
        with self._lock:
            merged = {**self.read().model_dump(), **{k: v for k, v in values.items() if v is not None}}
            try:
                settings = CalendarSettings.model_validate(merged)
            except ValidationError as exc:
                fields = {str(e["loc"][0]) for e in exc.errors() if e.get("loc")}
                raise SettingsError([SETTINGS_ERRORS_FA.get(f, f"مقدار {f} نامعتبر است.") for f in sorted(fields)]
                                    or ["تنظیمات تقویم نامعتبر است."]) from None
            write_json(self.path, settings.model_dump())
            return settings


__all__ = ["CalendarSettings", "SettingsError", "SettingsStore"]
