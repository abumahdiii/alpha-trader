"""HTTP side of the AI news analysis (P13, :mod:`alpha_engine.ai_news`). Every route is ADMIN-only (the P7
middleware denies anything not listed as public / user). No route ever returns a key: only ``set`` / ``masked``
(``****`` + last 4) / ``source`` (``env`` or ``file``).

==================================  ==========================================================================
route                               what
==================================  ==========================================================================
``GET /api/ai``                     status: configured, mode, provider, model, keys view, cost today / cap,
                                    next runs, the active effect (applied) and the shadow effect
``GET /api/ai/settings``            :class:`~alpha_engine.ai_news.settings.AiSettings`
``POST /api/ai/settings``           partial update; 400 ``messages_fa``; unknown key 422
``POST /api/ai/key``                ``{provider, key}`` -> saved in the local secret file; answers the keys view
``POST /api/ai/key/clear``          ``{provider}`` -> removed from the secret file (``.env`` is never touched)
``POST /api/ai/test``               ``{provider?}`` -> a tiny call: ``{ok, valid_json, latency_ms, cost_usd,
                                    message_fa}`` (counts in the day's cost, never applied)
``POST /api/ai/run``                one analysis now (kind ``manual``; same cap and safety clamp)
``GET /api/ai/analyses``            ``?date=YYYY-MM-DD`` (UTC; default the last days) ``&limit=`` -> compact rows
``GET /api/ai/compare``             ``?from=&to=`` -> with AI vs without AI over the same signals
==================================  ==========================================================================
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from ..ai_news import AiNewsService
from ..ai_news.keys import KeyError_
from ..ai_news.measure import compare
from ..ai_news.settings import AiSettingsError
from ..logging_setup import get_logger, is_dev_mode
from . import store

logger = get_logger(__name__)

Provider = Literal["gemini", "anthropic", "openai"]


class AiSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    provider: Provider | None = None
    gemini_model: str | None = Field(default=None, max_length=100)
    anthropic_model: str | None = Field(default=None, max_length=100)
    openai_model: str | None = Field(default=None, max_length=100)
    openai_base_url: str | None = Field(default=None, max_length=300)
    mode: Literal["shadow", "apply"] | None = None
    morning_enabled: bool | None = None
    morning_time: str | None = Field(default=None, max_length=5)
    events_enabled: bool | None = None
    before_min: int | None = None
    after_min: int | None = None
    daily_cost_cap_usd: float | None = None
    max_effect_minutes: int | None = None
    feeds: list[str] | str | None = None
    max_headlines: int | None = None
    max_output_tokens: int | None = None
    prices: dict[str, dict[str, float]] | None = None


class KeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Provider
    key: str = Field(min_length=1, max_length=400)

    def __repr__(self) -> str:  # never the key
        return f"KeyRequest(provider={self.provider!r})"


class ProviderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Provider | None = None


def _bad(messages: list[str], code: int = 400) -> HTTPException:
    return HTTPException(status_code=code, detail={"messages_fa": messages})


def compact(rec: dict[str, Any]) -> dict[str, Any]:
    """An analysis row for the page: no inputs, no raw text (those stay in the file)."""
    dec = rec.get("decision") or {}
    return {"id": rec.get("id"), "time_utc": rec.get("time_utc"), "kind": rec.get("kind"), "slot": rec.get("slot"),
            "status": rec.get("status"), "provider": rec.get("provider"), "model": rec.get("model"),
            "mode": rec.get("mode"), "cost_usd": rec.get("cost_usd"), "latency_ms": rec.get("latency_ms"),
            "decision": dec or None, "reason_fa": dec.get("reason_fa") if dec else None,
            "error_fa": (rec.get("error") or {}).get("message_fa"),
            "headlines": len((rec.get("inputs") or {}).get("headlines") or []),
            "events": len((rec.get("inputs") or {}).get("events") or [])}


def ai_router(ai: AiNewsService, data_dir: Any, system: str) -> APIRouter:
    router = APIRouter()

    @router.get("/api/ai")
    def get_status() -> dict[str, Any]:
        return ai.status()

    @router.get("/api/ai/settings")
    def get_settings() -> dict[str, Any]:
        return ai.settings().model_dump()

    @router.post("/api/ai/settings")
    def post_settings(req: AiSettingsRequest) -> dict[str, Any]:
        try:
            saved = ai.settings_store.update(req.model_dump(exclude_none=True))
        except AiSettingsError as exc:
            raise _bad(exc.messages_fa) from None
        if is_dev_mode():
            logger.debug("ai settings saved: provider=%s mode=%s", saved.provider, saved.mode)
        return saved.model_dump()

    @router.post("/api/ai/key")
    def post_key(req: KeyRequest) -> dict[str, Any]:
        try:
            ai.keys.set(req.provider, req.key)
        except KeyError_ as exc:
            raise _bad([exc.message_fa]) from None
        if is_dev_mode():
            logger.debug("ai key saved for %s (value not logged)", req.provider)
        return {"keys": ai.keys.view()}

    @router.post("/api/ai/key/clear")
    def clear_key(req: ProviderRequest) -> dict[str, Any]:
        if req.provider is None:
            raise _bad(["ارائه‌دهنده را مشخص کنید."])
        ai.keys.clear(req.provider)
        return {"keys": ai.keys.view()}

    @router.post("/api/ai/test")
    def post_test(req: ProviderRequest | None = None) -> dict[str, Any]:
        return ai.test_connection(req.provider if req is not None else None)

    @router.post("/api/ai/run")
    def post_run() -> dict[str, Any]:
        if not ai.configured():
            raise _bad(["هوش مصنوعی اخبار خاموش است یا کلید API ارائه‌دهنده انتخاب‌شده تنظیم نشده است."])
        return compact(ai.run("manual"))

    @router.get("/api/ai/analyses")
    def get_analyses(date: str | None = Query(default=None, max_length=10),
                     limit: int = Query(default=20, ge=1, le=200)) -> dict[str, Any]:
        if date:
            try:
                day = store.parse_day(date)
            except store.StoreError as exc:
                raise _bad(exc.messages_fa) from None
            rows = list(reversed(ai.journal.analyses(day)))[:limit]
        else:
            rows = ai.journal.recent(limit, today=ai.clock().date())
        return {"analyses": [compact(r) for r in rows]}

    @router.get("/api/ai/compare")
    def get_compare(from_: str | None = Query(default=None, alias="from", max_length=10),
                    to: str | None = Query(default=None, max_length=10)) -> dict[str, Any]:
        try:
            end = store.parse_day(to, default=ai.clock().date())
            start = store.parse_day(from_, default=end - dt.timedelta(days=6))
        except store.StoreError as exc:
            raise _bad(exc.messages_fa) from None
        if end < start or (end - start).days > 92:
            raise _bad(["بازه مقایسه نامعتبر است (حداکثر ۹۳ روز)."])
        return compare(data_dir, system, start, end)

    return router


__all__ = ["AiSettingsRequest", "ai_router", "compact"]
