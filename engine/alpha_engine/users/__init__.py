"""Accounts of the signals page (P7): admin / user roles, login, plans by number of signals, the user panel.

Modules: :mod:`.db` (SQLite + migrations), :mod:`.passwords` (scrypt), :mod:`.auth` (cookie, CSRF, lockout, the
role policy of every route), :mod:`.plans` (which signal each user sees), :mod:`.views` (sanitized rows, volume),
:mod:`.web` (routes), :mod:`.notify` (Telegram fan-out to the users' chats), :mod:`.texts` (Persian catalog).
Nothing here places, modifies or checks an order.
"""

from __future__ import annotations

from ..config import Settings
from .auth import AuthService
from .db import UserStore


def build_auth(settings: Settings, bind_host: str | None = None) -> AuthService:
    """The accounts of these settings (the database file is created only by the first account)."""
    secret = settings.session_secret.get_secret_value() if settings.session_secret else None
    if secret is not None and len(secret) < 16:
        raise ValueError("ALPHA_SESSION_SECRET must be at least 16 characters")
    host = bind_host or settings.signals_ui_host
    return AuthService(UserStore(settings.users_db_path), bind_host=host, secret_text=secret,
                       https=settings.ssl_certfile is not None)


__all__ = ["AuthService", "UserStore", "build_auth"]
