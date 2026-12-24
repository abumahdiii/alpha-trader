"""Password hashing with the standard library only (``hashlib.scrypt``, RFC 7914) + a random salt per password.

Stored format (one ASCII string, never logged)::

    scrypt$<n>$<r>$<p>$<salt, base64url>$<derived key, base64url>

Defaults ``n=2**14, r=8, p=1``, 16-byte salt, 32-byte key: about 16 MB of memory and ~50 ms per check on a
desktop CPU, so a stolen database costs an attacker the same per guess. :func:`verify_password` compares with
:func:`hmac.compare_digest` (constant time) and re-reads the parameters from the stored string, so raising the
defaults later keeps old hashes valid (:func:`needs_rehash` tells when to upgrade one at the next login).

Worked example (fixed salt, test only): ``hash_password("correct horse", salt=b"0123456789abcdef")`` ->
``"scrypt$16384$8$1$MDEyMzQ1Njc4OWFiY2RlZg$..."`` (``MDEy...`` = the salt in base64url without padding); a
second call with another random salt gives a different string for the same password.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

SCHEME = "scrypt"
N, R, P = 2 ** 14, 8, 1
SALT_BYTES = 16
KEY_BYTES = 32
MAXMEM = 64 * 1024 * 1024
MIN_PASSWORD = 8
MAX_PASSWORD = 256


class PasswordError(ValueError):
    """A password that does not meet the rules (Persian message for the page / CLI)."""

    def __init__(self, message_fa: str) -> None:
        super().__init__(message_fa)
        self.message_fa = message_fa


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def check_policy(password: str) -> None:
    """At least 8 characters, at most 256, not only spaces (raises :class:`PasswordError`)."""
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        raise PasswordError(f"رمز باید دست‌کم {MIN_PASSWORD} نویسه باشد.")
    if len(password) > MAX_PASSWORD:
        raise PasswordError(f"رمز حداکثر {MAX_PASSWORD} نویسه است.")
    if not password.strip():
        raise PasswordError("رمز نمی‌تواند فقط فاصله باشد.")


def _derive(password: str, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=dklen, maxmem=MAXMEM)


def hash_password(password: str, *, salt: bytes | None = None) -> str:
    """The stored form of ``password`` (checks the policy first)."""
    check_policy(password)
    salt = salt if salt is not None else secrets.token_bytes(SALT_BYTES)
    key = _derive(password, salt, N, R, P, KEY_BYTES)
    return f"{SCHEME}${N}${R}${P}${_b64(salt)}${_b64(key)}"


def verify_password(password: str, stored: str | None) -> bool:
    """True when ``password`` matches ``stored``. A malformed / empty ``stored`` is False (never raises).

    With ``stored=None`` (unknown user) a dummy hash is still computed, so the answer time does not tell whether
    the user name exists."""
    if not isinstance(password, str) or len(password) > MAX_PASSWORD:
        password = ""
    try:
        scheme, n, r, p, salt, key = (stored or "").split("$")
        if scheme != SCHEME:
            raise ValueError
        n_i, r_i, p_i = int(n), int(r), int(p)
        if not (2 ** 10 <= n_i <= 2 ** 20 and 1 <= r_i <= 32 and 1 <= p_i <= 16):
            raise ValueError
        expected = _unb64(key)
        got = _derive(password, _unb64(salt), n_i, r_i, p_i, len(expected))
    except (ValueError, TypeError):
        _derive(password, b"\0" * SALT_BYTES, N, R, P, KEY_BYTES)  # same cost as a real check
        return False
    return hmac.compare_digest(got, expected)


def needs_rehash(stored: str) -> bool:
    try:
        scheme, n, r, p, _salt, _key = stored.split("$")
        return scheme != SCHEME or (int(n), int(r), int(p)) != (N, R, P)
    except ValueError:
        return True


__all__ = ["PasswordError", "check_policy", "hash_password", "needs_rehash", "verify_password"]
