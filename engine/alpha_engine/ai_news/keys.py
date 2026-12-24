"""Provider API keys of the AI news analysis (P13): secrets, never returned, logged or recorded.

Where a key comes from, first match wins:

1. ``.env`` / the OS environment (:class:`~alpha_engine.config.Settings`): ``AI_GEMINI_API_KEY``,
   ``AI_ANTHROPIC_API_KEY``, ``AI_OPENAI_API_KEY`` (+ ``AI_OPENAI_BASE_URL``, not a secret);
2. the local secret file ``data/secrets/ai_keys.json`` (gitignored with the whole ``data/``), which the settings page
   may write. ``.env`` always wins, so a key typed into the page cannot replace the one the user put in ``.env``.

:meth:`KeyStore.view` is the ONLY outside view: ``{provider: {set, masked, source}}`` with ``masked`` = ``****`` +
the last 4 characters (or just ``****`` for a short key). The key itself never leaves :meth:`KeyStore.get`.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..econ_calendar.cache import atomic_write

ENV_NAMES = {"gemini": "AI_GEMINI_API_KEY", "anthropic": "AI_ANTHROPIC_API_KEY", "openai": "AI_OPENAI_API_KEY"}
_KEY_RE = re.compile(r"^[\x21-\x7e]{8,400}$")  # printable ASCII, no spaces


class KeyError_(ValueError):
    def __init__(self, message_fa: str) -> None:
        super().__init__(message_fa)
        self.message_fa = message_fa


def mask(key: str | None) -> str | None:
    if not key:
        return None
    return "****" + key[-4:] if len(key) > 12 else "****"


def secrets_path(data_dir: Path | str) -> Path:
    return Path(data_dir) / "secrets" / "ai_keys.json"


class KeyStore:
    """``env``: provider -> key from ``.env`` / OS environment (None = unset)."""

    def __init__(self, path: Path | str, env: Mapping[str, str | None] | None = None) -> None:
        self.path = Path(path)
        self._env = {k: v for k, v in (env or {}).items() if v}
        self._lock = threading.Lock()

    def _file(self) -> dict[str, str]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8")) if self.path.is_file() else {}
        except (OSError, ValueError):
            return {}
        return {k: str(v) for k, v in raw.items() if k in ENV_NAMES and isinstance(v, str) and v} \
            if isinstance(raw, dict) else {}

    def get(self, provider: str) -> str | None:
        return self._env.get(provider) or self._file().get(provider)

    def source(self, provider: str) -> str | None:
        if self._env.get(provider):
            return "env"
        return "file" if self._file().get(provider) else None

    def view(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for p in ENV_NAMES:
            key = self.get(p)
            out[p] = {"set": bool(key), "masked": mask(key), "source": self.source(p), "env_name": ENV_NAMES[p]}
        return out

    def set(self, provider: str, key: str) -> None:
        if provider not in ENV_NAMES:
            raise KeyError_("ارائه‌دهنده ناشناخته است.")
        key = str(key or "").strip()
        if not _KEY_RE.match(key):
            raise KeyError_("کلید نامعتبر است (۸ تا ۴۰۰ نویسه، بدون فاصله).")
        with self._lock:
            data = self._file()
            data[provider] = key
            atomic_write(self.path, json.dumps(data).encode("utf-8"))

    def clear(self, provider: str) -> None:
        if provider not in ENV_NAMES:
            raise KeyError_("ارائه‌دهنده ناشناخته است.")
        with self._lock:
            data = self._file()
            if data.pop(provider, None) is not None:
                atomic_write(self.path, json.dumps(data).encode("utf-8"))


def env_keys(settings: Any) -> dict[str, str | None]:
    """The keys of :class:`~alpha_engine.config.Settings` (``SecretStr``), unwrapped for :class:`KeyStore` only."""
    out: dict[str, str | None] = {}
    for p in ENV_NAMES:
        secret = getattr(settings, f"ai_{p}_api_key", None)
        out[p] = secret.get_secret_value() if secret is not None else None
    return out


__all__ = ["ENV_NAMES", "KeyError_", "KeyStore", "env_keys", "mask", "secrets_path"]
