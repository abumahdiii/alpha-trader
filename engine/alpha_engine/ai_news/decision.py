"""The model's answer, its strict validation, and the SAFETY CAP (P13).

The model's text is untrusted twice over: it is a model, and it read untrusted news. So:

1. :func:`parse_answer` -- strict JSON + :class:`ModelAnswer` (extra keys forbidden, exact types and enums). Any
   violation -> :class:`AnswerError` -> the analysis has NO effect (the system works as today).
2. :func:`clamp` -- the safety cap, in code, whatever the prompt said: the applied decision can only be EQUAL or MORE
   cautious than "no AI at all":

   * ``pause_new_signals`` -- may only stop NEW signals (open positions and working orders are never touched);
   * ``risk_scale`` -- kept only inside (0, 1], rounded DOWN to 0.01; > 1, <= 0, NaN, inf -> 1.0 (no change);
   * ``refuse_direction`` -- ``buy`` or ``sell`` only (one side; the other keeps working);
   * ``switch_preset`` -- only a preset in a strictly LOWER tier of :mod:`.presets` than the current one; anything
     else (higher, equal, unknown, the same) is dropped;
   * ``effect_minutes`` -- clipped to ``[0, max_effect_minutes]``; the effect starts at the analysis time (never
     earlier: no look-ahead) and ends at that time + minutes;
   * ``reason_fa`` -- control characters removed, whitespace collapsed, cut to 300 characters (it is shown on the
     page as text and sent to Telegram as plain text).

Worked example: the current preset is پرریسک (tier 5); a poisoned headline makes the model answer ``{"risk_scale": 3,
"switch_preset": "پرریسک", "refuse_direction": "none", "pause_new_signals": false, ...}`` -> clamp -> scale 1.0 (an
increase is not allowed), preset dropped (not lower), no pause: the applied decision has NO effect. An honest answer
``{"risk_scale": 0.456, "switch_preset": "صبور", "refuse_direction": "buy", "effect_minutes": 90}`` at 13:00 UTC ->
scale 0.45, next session صبور (tier 4 < 5), buys refused, from 13:00 to 14:30 UTC.

3. :func:`combine` -- several active decisions -> the MOST cautious of each part (pause if any says so, the smallest
   scale, the union of refused sides, the lowest preset). A later analysis can never undo an earlier caution before
   its end time.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, ValidationError

from . import presets

MAX_REASON = 300
_CTRL = re.compile(r"[\x00-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]")

# the JSON schema sent to the providers (structured output); the code validates again with ModelAnswer
ANSWER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "news_risk": {"type": "string", "enum": ["low", "medium", "high", "extreme"],
                      "description": "how dangerous the news is for gold right now"},
        "bias": {"type": "string", "enum": ["up", "down", "neutral", "unknown"],
                 "description": "likely direction of XAUUSD from the news, unknown when unclear"},
        "pause_new_signals": {"type": "boolean", "description": "stop NEW signals during the effect window"},
        "risk_scale": {"type": "number", "minimum": 0.0, "maximum": 1.0,
                       "description": "multiplier of the risk per new signal, 1 = unchanged, only <= 1"},
        "refuse_direction": {"type": "string", "enum": ["none", "buy", "sell"],
                             "description": "refuse new signals of this direction"},
        "switch_preset": {"type": ["string", "null"],
                          "description": "a LOWER-risk preset id from allowed_lower_presets for the next session, "
                                         "or null"},
        "effect_minutes": {"type": "integer", "minimum": 0, "maximum": 720,
                           "description": "how long the caution lasts from now"},
        "reason_fa": {"type": "string", "description": "one or two short sentences in Persian"},
    },
    "required": ["news_risk", "bias", "pause_new_signals", "risk_scale", "refuse_direction", "switch_preset",
                 "effect_minutes", "reason_fa"],
}


class AnswerError(ValueError):
    """The answer is not valid JSON of the schema. ``code``: ``not_json`` / ``schema``."""

    def __init__(self, code: str, message_fa: str) -> None:
        super().__init__(message_fa)
        self.code = code
        self.message_fa = message_fa


class ModelAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    news_risk: Literal["low", "medium", "high", "extreme"]
    bias: Literal["up", "down", "neutral", "unknown"]
    pause_new_signals: StrictBool
    risk_scale: StrictFloat | StrictInt  # any number is ACCEPTED here; the clamp decides what it may do
    refuse_direction: Literal["none", "buy", "sell"]
    switch_preset: StrictStr | None
    effect_minutes: StrictInt
    reason_fa: StrictStr = Field(max_length=2000)


def _strip_fence(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```[A-Za-z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    return t.strip()


def parse_answer(text: str) -> ModelAnswer:
    """Strict: one JSON object exactly of :data:`ANSWER_SCHEMA` (a ```json fence around it is tolerated)."""
    try:
        raw = json.loads(_strip_fence(text), parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
    except (ValueError, TypeError):
        raise AnswerError("not_json", "پاسخ مدل JSON معتبر نبود؛ اثری اعمال نشد.") from None
    if not isinstance(raw, dict):
        raise AnswerError("not_json", "پاسخ مدل یک شیء JSON نبود؛ اثری اعمال نشد.")
    try:
        return ModelAnswer.model_validate(raw)
    except ValidationError as exc:
        fields = sorted({str(e["loc"][0]) for e in exc.errors() if e.get("loc")})
        raise AnswerError("schema", "پاسخ مدل با قالب مورد انتظار نمی‌خواند (" + "، ".join(fields)
                          + ")؛ اثری اعمال نشد.") from None


def clean_reason(text: str) -> str:
    out = _CTRL.sub(" ", str(text or ""))
    out = re.sub(r"\s+", " ", out).strip()
    return out if len(out) <= MAX_REASON else out[:MAX_REASON - 1] + "…"


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(text: Any) -> dt.datetime:
    return dt.datetime.fromisoformat(str(text).replace("Z", "+00:00")).astimezone(dt.timezone.utc)


@dataclass(frozen=True)
class Decision:
    """The CLAMPED decision of one analysis (what may act on the system), with its effect window ``[start, end)``."""

    analysis_id: str
    start_utc: dt.datetime
    end_utc: dt.datetime
    mode: str  # "shadow" (recorded only) / "apply"
    pause: bool = False
    risk_scale: float = 1.0
    refuse: str | None = None  # "buy" / "sell"
    preset: str | None = None  # lower preset for the NEXT session start
    news_risk: str = "unknown"
    bias: str = "unknown"
    reason_fa: str = ""
    notes_fa: tuple[str, ...] = ()

    @property
    def has_effect(self) -> bool:
        return self.end_utc > self.start_utc and (self.pause or self.risk_scale < 1.0 or self.refuse is not None
                                                  or self.preset is not None)

    def active(self, at: dt.datetime) -> bool:
        return self.start_utc <= at < self.end_utc

    def to_dict(self) -> dict[str, Any]:
        return {"analysis_id": self.analysis_id, "start_utc": _iso(self.start_utc), "end_utc": _iso(self.end_utc),
                "mode": self.mode, "pause": self.pause, "risk_scale": self.risk_scale, "refuse": self.refuse,
                "preset": self.preset, "news_risk": self.news_risk, "bias": self.bias, "reason_fa": self.reason_fa,
                "notes_fa": list(self.notes_fa), "has_effect": self.has_effect}

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> Decision:
        """Re-reads a stored decision and CLAMPS it again (a hand-edited record cannot add risk either)."""
        scale = d.get("risk_scale", 1.0)
        scale = float(scale) if isinstance(scale, (int, float)) and math.isfinite(scale) and 0 < scale <= 1 else 1.0
        refuse = d.get("refuse") if d.get("refuse") in ("buy", "sell") else None
        preset = d.get("preset") if presets.rank(d.get("preset")) is not None else None
        return cls(analysis_id=str(d.get("analysis_id", "")), start_utc=_parse(d["start_utc"]),
                   end_utc=_parse(d["end_utc"]), mode="apply" if d.get("mode") == "apply" else "shadow",
                   pause=d.get("pause") is True, risk_scale=scale, refuse=refuse, preset=preset,
                   news_risk=str(d.get("news_risk", "unknown")), bias=str(d.get("bias", "unknown")),
                   reason_fa=clean_reason(str(d.get("reason_fa", ""))), notes_fa=tuple(d.get("notes_fa") or ()))


def clamp(answer: ModelAnswer, *, analysis_id: str, now: dt.datetime, current_preset: str | None,
          max_minutes: int, mode: str) -> Decision:
    """The safety cap (module docstring). Never raises for a validated answer."""
    notes: list[str] = []
    scale_in = float(answer.risk_scale)
    if not math.isfinite(scale_in) or scale_in <= 0:
        scale, _ = 1.0, notes.append("ضریب ریسک نامعتبر بود و نادیده گرفته شد.")
    elif scale_in > 1.0:
        scale, _ = 1.0, notes.append("افزایش ریسک مجاز نیست؛ ضریب ۱ ماند.")
    else:
        scale = max(0.01, math.floor(scale_in * 100 + 1e-9) / 100)
    preset = None
    if answer.switch_preset:
        target = presets.resolve(answer.switch_preset)
        if target is not None and presets.is_lower(target, current_preset):
            preset = target
        else:
            notes.append(f"تعویض به «{clean_reason(answer.switch_preset)[:40]}» مجاز نیست (فقط پریست کم‌ریسک‌تر).")
    minutes = min(max(int(answer.effect_minutes), 0), int(max_minutes))
    if int(answer.effect_minutes) > max_minutes:
        notes.append(f"مدت اثر به {max_minutes} دقیقه محدود شد.")
    start = now.astimezone(dt.timezone.utc)
    return Decision(analysis_id=analysis_id, start_utc=start, end_utc=start + dt.timedelta(minutes=minutes),
                    mode="apply" if mode == "apply" else "shadow", pause=bool(answer.pause_new_signals),
                    risk_scale=scale, refuse=answer.refuse_direction if answer.refuse_direction in ("buy", "sell")
                    else None, preset=preset, news_risk=answer.news_risk, bias=answer.bias,
                    reason_fa=clean_reason(answer.reason_fa), notes_fa=tuple(notes))


@dataclass(frozen=True)
class Effect:
    """What all active decisions do together at one moment (the most cautious of each part)."""

    pause: bool = False
    risk_scale: float = 1.0
    refuse: frozenset[str] = field(default_factory=frozenset)
    preset: str | None = None
    analyses: tuple[str, ...] = ()

    @property
    def any(self) -> bool:
        return self.pause or self.risk_scale < 1.0 or bool(self.refuse) or self.preset is not None

    def to_dict(self) -> dict[str, Any]:
        return {"pause": self.pause, "risk_scale": self.risk_scale, "refuse": sorted(self.refuse),
                "preset": self.preset, "analyses": list(self.analyses), "any": self.any}


def combine(decisions: Iterable[Decision], at: dt.datetime) -> Effect:
    active = [d for d in decisions if d.active(at) and d.has_effect]
    if not active:
        return Effect()
    lowest = None
    for d in active:
        if d.preset is not None and (lowest is None or presets.rank(d.preset) < presets.rank(lowest)):  # type: ignore[operator]
            lowest = d.preset
    return Effect(pause=any(d.pause for d in active), risk_scale=min(d.risk_scale for d in active),
                  refuse=frozenset(d.refuse for d in active if d.refuse), preset=lowest,
                  analyses=tuple(d.analysis_id for d in active))


def describe_fa(d: Decision | Effect, *, name: Any = presets.name_fa) -> str:
    """Short Persian line of what a decision / effect does ("بدون اثر" when nothing)."""
    parts: list[str] = []
    if d.pause:
        parts.append("توقف سیگنال تازه")
    if d.risk_scale < 1.0:
        parts.append(f"ریسک ×{d.risk_scale:g}")
    if isinstance(d, Decision):
        refuse = [d.refuse] if d.refuse else []
    else:
        refuse = sorted(d.refuse)
    for side in refuse:
        parts.append("رد خرید" if side == "buy" else "رد فروش")
    if d.preset:
        parts.append(f"جلسه بعد با «{name(d.preset)}»")
    return "، ".join(parts) or "بدون اثر"


def replace(d: Decision, **kw: Any) -> Decision:
    return dataclasses.replace(d, **kw)


__all__ = ["ANSWER_SCHEMA", "AnswerError", "Decision", "Effect", "ModelAnswer", "clamp", "clean_reason", "combine",
           "describe_fa", "parse_answer"]
