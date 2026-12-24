"""The three model providers of the AI news analysis (P13), plain ``httpx`` REST (no SDK, no extra package).

==============  ================================================  ===========================================
provider        request                                            structured output
==============  ================================================  ===========================================
``gemini``      ``POST {base}/v1beta/models/{model}:generateContent``  ``responseMimeType=application/json`` +
                key in the ``x-goog-api-key`` HEADER (never in the URL)  ``responseSchema``
``anthropic``   ``POST https://api.anthropic.com/v1/messages``     one forced tool (``tool_choice``) whose
                ``x-api-key`` + ``anthropic-version: 2023-06-01``  ``input_schema`` is the answer schema
``openai``      ``POST {base_url}/chat/completions`` (any OpenAI-  ``response_format`` = ``json_schema``
                compatible server), ``Authorization: Bearer``      (``strict``)
==============  ================================================  ===========================================

Whatever the provider returns is validated again in code (:func:`~.decision.parse_answer`).

Errors are :class:`ProviderError` with a fixed Persian text and a code (``no_key``, ``auth``, ``rate_limited``,
``server``, ``bad_request``, ``timeout``, ``network``, ``bad_response``): never the key, never the response body,
never the request URL (an ``httpx`` exception text may carry it), so nothing secret can reach a page, a log or the
analysis record. ``retryable`` = 429 / 5xx / timeout / network.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

import httpx

from ..logging_setup import get_logger, is_dev_mode
from .settings import MODEL_RE

logger = get_logger(__name__)

TIMEOUT_S = 30.0
MAX_RESPONSE_BYTES = 512 * 1024
GEMINI_BASE = "https://generativelanguage.googleapis.com"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
OPENAI_BASE = "https://api.openai.com/v1"
TOOL_NAME = "record_gold_news_decision"
USER_AGENT = "AlphaTrader-AiNews/1.0"

ERRORS_FA = {
    "no_key": "کلید API این ارائه‌دهنده تنظیم نشده است.",
    "auth": "ارائه‌دهنده کلید را نپذیرفت (۴۰۱/۴۰۳).",
    "rate_limited": "ارائه‌دهنده درخواست زیاد را رد کرد (۴۲۹)؛ بعدا دوباره امتحان می‌شود.",
    "server": "سرور ارائه‌دهنده خطا داد (۵xx).",
    "bad_request": "ارائه‌دهنده درخواست را نپذیرفت (شناسه مدل یا تنظیمات را بررسی کنید).",
    "timeout": "ارائه‌دهنده در زمان مجاز پاسخ نداد.",
    "network": "اتصال به ارائه‌دهنده برقرار نشد.",
    "bad_response": "پاسخ ارائه‌دهنده قابل خواندن نبود.",
    "bad_model": "شناسه مدل نامعتبر است.",
}


class ProviderError(Exception):
    def __init__(self, code: str, status: int | None = None) -> None:
        self.code = code
        self.status = status
        self.message_fa = ERRORS_FA.get(code, ERRORS_FA["bad_response"])
        self.retryable = code in ("rate_limited", "server", "timeout", "network")
        super().__init__(f"{code}" + (f" ({status})" if status else ""))


@dataclass(frozen=True)
class ProviderResult:
    text: str  # the raw answer (the JSON text; for Anthropic the forced tool's input, serialised)
    input_tokens: int
    output_tokens: int
    model: str
    latency_ms: int


def _gemini_schema(schema: Any) -> Any:
    """Gemini's ``responseSchema`` is an OpenAPI subset: no ``additionalProperties``, nullable instead of a type
    list."""
    if isinstance(schema, dict):
        out: dict[str, Any] = {}
        for k, v in schema.items():
            if k == "additionalProperties":
                continue
            if k == "type" and isinstance(v, list):
                kinds = [t for t in v if t != "null"]
                out["type"] = kinds[0] if kinds else "string"
                if "null" in v:
                    out["nullable"] = True
                continue
            out[k] = _gemini_schema(v)
        return out
    if isinstance(schema, list):
        return [_gemini_schema(v) for v in schema]
    return schema


class Provider:
    name = ""

    def __init__(self, key: str | None, model: str, *, transport: httpx.BaseTransport | None = None,
                 base_url: str | None = None, timeout: float = TIMEOUT_S) -> None:
        self._key = key
        self.model = model
        self._transport = transport
        self.base_url = base_url
        self.timeout = timeout

    def __repr__(self) -> str:  # never the key
        return f"{type(self).__name__}(model={self.model!r})"

    # ----------------------------------------------------------------------------------- HTTP
    def _post(self, url: str, headers: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
        if not self._key:
            raise ProviderError("no_key")
        if not MODEL_RE.match(self.model):
            raise ProviderError("bad_model")
        try:
            with httpx.Client(transport=self._transport, timeout=self.timeout, follow_redirects=False) as client:
                r = client.post(url, headers={**headers, "User-Agent": USER_AGENT, "Content-Type": "application/json"},
                                content=json.dumps(body).encode("utf-8"))
        except httpx.TimeoutException:
            raise ProviderError("timeout") from None
        except httpx.HTTPError:
            raise ProviderError("network") from None
        if is_dev_mode():
            logger.debug("ai provider %s %s -> HTTP %s (%d bytes)", self.name, self.model, r.status_code,
                         len(r.content))
        if r.status_code in (401, 403):
            raise ProviderError("auth", r.status_code)
        if r.status_code == 429:
            raise ProviderError("rate_limited", 429)
        if r.status_code >= 500:
            raise ProviderError("server", r.status_code)
        if r.status_code != 200:
            raise ProviderError("bad_request", r.status_code)
        if len(r.content) > MAX_RESPONSE_BYTES:
            raise ProviderError("bad_response", r.status_code)
        try:
            data = r.json()
        except ValueError:
            raise ProviderError("bad_response", r.status_code) from None
        if not isinstance(data, dict):
            raise ProviderError("bad_response", r.status_code)
        return data

    def complete(self, system: str, user: str, schema: dict[str, Any], max_tokens: int) -> ProviderResult:
        t0 = time.perf_counter()
        text, tin, tout = self._complete(system, user, schema, max_tokens)
        return ProviderResult(text=text, input_tokens=max(0, int(tin or 0)), output_tokens=max(0, int(tout or 0)),
                              model=self.model, latency_ms=int((time.perf_counter() - t0) * 1000))

    def _complete(self, system: str, user: str, schema: dict[str, Any], max_tokens: int) -> tuple[str, int, int]:
        raise NotImplementedError


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


class GeminiProvider(Provider):
    name = "gemini"

    def _complete(self, system: str, user: str, schema: dict[str, Any], max_tokens: int) -> tuple[str, int, int]:
        base = (self.base_url or GEMINI_BASE).rstrip("/")
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": {"responseMimeType": "application/json",
                                     "responseSchema": _gemini_schema(schema),
                                     "maxOutputTokens": int(max_tokens), "temperature": 0}}
        data = self._post(f"{base}/v1beta/models/{self.model}:generateContent", {"x-goog-api-key": self._key or ""},
                          body)
        try:
            parts = data["candidates"][0]["content"]["parts"]
            text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))
        except (KeyError, IndexError, TypeError):
            raise ProviderError("bad_response") from None
        usage = data.get("usageMetadata") or {}
        return text, _int(usage.get("promptTokenCount")), _int(usage.get("candidatesTokenCount"))


class AnthropicProvider(Provider):
    name = "anthropic"

    def _complete(self, system: str, user: str, schema: dict[str, Any], max_tokens: int) -> tuple[str, int, int]:
        body = {"model": self.model, "max_tokens": int(max_tokens), "temperature": 0, "system": system,
                "messages": [{"role": "user", "content": user}],
                "tools": [{"name": TOOL_NAME, "description": "Record the cautious decision for XAUUSD.",
                           "input_schema": schema}],
                "tool_choice": {"type": "tool", "name": TOOL_NAME}}
        data = self._post(self.base_url or ANTHROPIC_URL,
                          {"x-api-key": self._key or "", "anthropic-version": ANTHROPIC_VERSION}, body)
        blocks = data.get("content")
        if not isinstance(blocks, list):
            raise ProviderError("bad_response")
        text = ""
        for b in blocks:
            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == TOOL_NAME:
                text = json.dumps(b.get("input"), ensure_ascii=False)
                break
        else:  # no tool call: whatever text came back is validated (and most likely refused) in code
            text = "".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text")
        usage = data.get("usage") or {}
        return text, _int(usage.get("input_tokens")), _int(usage.get("output_tokens"))


class OpenAIProvider(Provider):
    name = "openai"

    def _complete(self, system: str, user: str, schema: dict[str, Any], max_tokens: int) -> tuple[str, int, int]:
        base = (self.base_url or OPENAI_BASE).rstrip("/")
        body = {"model": self.model, "temperature": 0, "max_tokens": int(max_tokens),
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "response_format": {"type": "json_schema",
                                    "json_schema": {"name": "gold_news_decision", "strict": True, "schema": schema}}}
        data = self._post(f"{base}/chat/completions", {"Authorization": f"Bearer {self._key or ''}"}, body)
        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise ProviderError("bad_response") from None
        if not isinstance(text, str):
            raise ProviderError("bad_response")
        usage = data.get("usage") or {}
        return text, _int(usage.get("prompt_tokens")), _int(usage.get("completion_tokens"))


PROVIDER_CLASSES: dict[str, type[Provider]] = {"gemini": GeminiProvider, "anthropic": AnthropicProvider,
                                               "openai": OpenAIProvider}


def make_provider(name: str, key: str | None, model: str, *, transport: httpx.BaseTransport | None = None,
                  base_url: str | None = None, timeout: float = TIMEOUT_S) -> Provider:
    return PROVIDER_CLASSES[name](key, model, transport=transport, base_url=base_url, timeout=timeout)


__all__ = ["AnthropicProvider", "ERRORS_FA", "GeminiProvider", "OpenAIProvider", "PROVIDER_CLASSES", "Provider",
           "ProviderError", "ProviderResult", "make_provider"]
