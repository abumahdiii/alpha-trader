"""Settings of the AI news analysis (P13), saved in ``data/systems/price_blocks/live/ai/settings.json``.

Kept apart from the page's ``ui_settings.json`` (like the calendar's), so the AI layer can never rewrite the trading
settings. The provider KEYS are not here: they live in ``.env`` / the OS environment or the local secret file
(:mod:`.keys`).

========================  ====================  ===============================================================
key                       default               meaning
========================  ====================  ===============================================================
``enabled``               true                  master switch (the feature is still off until a key is set)
``provider``              ``anthropic``         ``gemini`` / ``anthropic`` / ``openai`` (OpenAI-compatible)
``gemini_model``          ``gemini-2.5-flash``  free text
``anthropic_model``       ``claude-haiku-5-5``  e.g. ``claude-sonnet-5-6``
``openai_model``          ``gpt-4o-mini``       free text
``openai_base_url``       ``""``                "" = ``AI_OPENAI_BASE_URL`` from ``.env``, else the OpenAI API
``mode``                  ``shadow``            ``shadow`` = analyse + record, apply nothing; ``apply`` = the
                                                (clamped) decision acts on the live system
``morning_enabled``       true                  one analysis every morning ...
``morning_time``          ``08:30``             ... at this local time (the page's time zone, DST applied)
``events_enabled``        true                  for every high-impact calendar event of the calendar currencies:
``before_min``            30                    one run this many minutes before (5..240) ...
``after_min``             15                    ... and one this many minutes after the release (1..240)
``daily_cost_cap_usd``    0.50                  no more calls on that local day once reached (0 = no calls)
``max_effect_minutes``    360                   longest effect one decision may have (15..720)
``feeds``                 ``[]``                RSS/Atom URLs (http/https, at most 10); untrusted text
``max_headlines``         20                    newest items passed to the model (0..50)
``max_output_tokens``     600                   answer size cap (200..4000)
``prices``                see :data:`PRICES`    USD per MILLION tokens ``{model: {"input": x, "output": y}}``
========================  ====================  ===============================================================

The default prices are APPROXIMATE list prices (check the provider's page); ``"*"`` is used for an unknown model and is
deliberately high, so the cost cap errs on the safe side.
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ..econ_calendar.cache import atomic_write

PROVIDERS = ("gemini", "anthropic", "openai")
DEFAULT_MODELS = {"gemini": "gemini-2.5-flash", "anthropic": "claude-haiku-5-5", "openai": "gpt-4o-mini"}
# approximate USD per 1M tokens (input, output); editable in the settings
PRICES: dict[str, dict[str, float]] = {
    "claude-haiku-5-5": {"input": 1.0, "output": 5.0},
    "claude-sonnet-5-6": {"input": 3.0, "output": 15.0},
    "gemini-2.5-flash": {"input": 0.30, "output": 2.50},
    "gemini-2.5-pro": {"input": 1.25, "output": 10.0},
    "gpt-4o-mini": {"input": 0.15, "output": 0.60},
    "*": {"input": 5.0, "output": 25.0},
}
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-/]{0,99}$")
_HM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class AiSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    provider: Literal["gemini", "anthropic", "openai"] = "anthropic"
    gemini_model: str = DEFAULT_MODELS["gemini"]
    anthropic_model: str = DEFAULT_MODELS["anthropic"]
    openai_model: str = DEFAULT_MODELS["openai"]
    openai_base_url: str = ""
    mode: Literal["shadow", "apply"] = "shadow"
    morning_enabled: bool = True
    morning_time: str = "08:30"
    events_enabled: bool = True
    before_min: int = Field(default=30, ge=5, le=240)
    after_min: int = Field(default=15, ge=1, le=240)
    daily_cost_cap_usd: float = Field(default=0.50, ge=0.0, le=100.0)
    max_effect_minutes: int = Field(default=360, ge=15, le=720)
    feeds: list[str] = Field(default_factory=list, max_length=10)
    max_headlines: int = Field(default=20, ge=0, le=50)
    max_output_tokens: int = Field(default=600, ge=200, le=4000)
    prices: dict[str, dict[str, float]] = Field(default_factory=lambda: {k: dict(v) for k, v in PRICES.items()})

    @field_validator("gemini_model", "anthropic_model", "openai_model")
    @classmethod
    def _model(cls, value: str) -> str:
        value = str(value).strip()
        if not MODEL_RE.match(value):
            raise ValueError("bad model id")
        return value

    @field_validator("openai_base_url")
    @classmethod
    def _base(cls, value: str) -> str:
        value = str(value or "").strip().rstrip("/")
        if value and not re.match(r"^https?://[^\s/$.?#][^\s]*$", value):
            raise ValueError("bad base url")
        return value

    @field_validator("morning_time")
    @classmethod
    def _hm(cls, value: str) -> str:
        value = str(value).strip()
        if not _HM.match(value):
            raise ValueError("bad time")
        return value

    @field_validator("feeds", mode="before")
    @classmethod
    def _feeds(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = [v for v in re.split(r"[\s,]+", value) if v]
        if not isinstance(value, list):
            raise ValueError("feeds must be a list")
        out: list[str] = []
        for item in value:
            url = str(item).strip()
            if not re.match(r"^https?://[^\s/$.?#][^\s]{0,500}$", url):
                raise ValueError("bad feed url")
            if url not in out:
                out.append(url)
        return out

    @field_validator("prices")
    @classmethod
    def _prices(cls, value: dict[str, dict[str, float]]) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        for model, row in value.items():
            if model != "*" and not MODEL_RE.match(str(model)):
                raise ValueError("bad model id in prices")
            inp, outp = float(row.get("input", -1)), float(row.get("output", -1))
            if not (0 <= inp <= 1000 and 0 <= outp <= 1000):
                raise ValueError("price out of range")
            out[str(model)] = {"input": inp, "output": outp}
        if "*" not in out:
            out["*"] = dict(PRICES["*"])
        return out

    def model_for(self, provider: str | None = None) -> str:
        return str(getattr(self, f"{provider or self.provider}_model"))

    def price_for(self, model: str) -> dict[str, float]:
        return self.prices.get(model) or self.prices.get("*") or PRICES["*"]

    @property
    def morning_hm(self) -> tuple[int, int]:
        h, m = self.morning_time.split(":")
        return int(h), int(m)


SETTINGS_ERRORS_FA = {
    "provider": "ارائه‌دهنده باید gemini، anthropic یا openai باشد.",
    "gemini_model": "شناسه مدل Gemini نامعتبر است.",
    "anthropic_model": "شناسه مدل Claude نامعتبر است.",
    "openai_model": "شناسه مدل OpenAI نامعتبر است.",
    "openai_base_url": "آدرس پایه باید با http:// یا https:// شروع شود.",
    "mode": "حالت باید shadow (فقط سایه) یا apply (اعمال) باشد.",
    "morning_time": "ساعت تحلیل صبح باید به شکل HH:MM باشد.",
    "before_min": "دقیقه پیش از خبر باید بین ۵ و ۲۴۰ باشد.",
    "after_min": "دقیقه بعد از خبر باید بین ۱ و ۲۴۰ باشد.",
    "daily_cost_cap_usd": "سقف هزینه روزانه باید بین ۰ و ۱۰۰ دلار باشد.",
    "max_effect_minutes": "بیشترین مدت اثر باید بین ۱۵ و ۷۲۰ دقیقه باشد.",
    "feeds": "آدرس فیدها باید http یا https باشند (حداکثر ۱۰).",
    "max_headlines": "تعداد تیترها باید بین ۰ و ۵۰ باشد.",
    "max_output_tokens": "سقف طول پاسخ باید بین ۲۰۰ و ۴۰۰۰ توکن باشد.",
    "prices": "جدول قیمت نامعتبر است (دلار برای هر میلیون توکن، ۰ تا ۱۰۰۰).",
}


class AiSettingsError(ValueError):
    def __init__(self, messages_fa: list[str]) -> None:
        super().__init__("\n".join(messages_fa))
        self.messages_fa = messages_fa


class AiSettingsStore:
    def __init__(self, folder: Path | str) -> None:
        self.path = Path(folder) / "settings.json"
        self._lock = threading.Lock()

    def read(self) -> AiSettings:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8-sig")) if self.path.is_file() else None
        except (OSError, ValueError):
            raw = None
        if isinstance(raw, dict):
            try:
                return AiSettings.model_validate(raw)
            except ValidationError:
                pass  # a hand-edited bad file: the defaults (the next save rewrites it)
        return AiSettings()

    def update(self, values: dict[str, Any]) -> AiSettings:
        with self._lock:
            merged = {**self.read().model_dump(), **{k: v for k, v in values.items() if v is not None}}
            try:
                settings = AiSettings.model_validate(merged)
            except ValidationError as exc:
                fields = {str(e["loc"][0]) for e in exc.errors() if e.get("loc")}
                raise AiSettingsError([SETTINGS_ERRORS_FA.get(f, f"مقدار {f} نامعتبر است.") for f in sorted(fields)]
                                      or ["تنظیمات هوش مصنوعی نامعتبر است."]) from None
            atomic_write(self.path, json.dumps(settings.model_dump(), ensure_ascii=False, indent=1).encode("utf-8"))
            return settings


__all__ = ["DEFAULT_MODELS", "PRICES", "PROVIDERS", "AiSettings", "AiSettingsError", "AiSettingsStore"]
