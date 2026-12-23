"""Fixture helpers of the accounts tests (P7): a live journal day written with the real :class:`Journal`, accounts
created in a temporary database, and a backdated join time (raw SQL, tests only)."""

from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path
from typing import Any

from alpha_engine.systems.live import Journal
from alpha_engine.users.db import User, UserStore
from alpha_engine.users.passwords import hash_password

SYSTEM = "price_blocks"
DAY = dt.date(2026, 12, 7)
PASSWORD = "correct horse battery"
_HASH_CACHE: dict[str, str] = {}


def pw_hash(password: str = PASSWORD) -> str:
    if password not in _HASH_CACHE:
        _HASH_CACHE[password] = hash_password(password)
    return _HASH_CACHE[password]


def make_user(store: UserStore, name: str, role: str = "user", *, plan: str = "free", joined: str | None = None,
              **fields: Any) -> User:
    user = store.create(name, pw_hash(), role, plan=plan)
    if joined is not None:
        backdate(store, user.id, joined)
    if fields:
        store.update(user.id, **fields)
    return store.get(user.id)  # type: ignore[return-value]


def backdate(store: UserStore, user_id: int, created_utc: str) -> None:
    conn = sqlite3.connect(str(store.path))
    try:
        conn.execute("UPDATE users SET created_utc = ? WHERE id = ?", (created_utc, user_id))
        conn.commit()
    finally:
        conn.close()


def write_day(data: Path, rows: list[dict[str, Any]], events: list[dict[str, Any]] = (), *, day: dt.date = DAY,
              session: str = "080000", contract: float = 100.0, extra: dict[str, Any] | None = None) -> Journal:
    j = Journal(Journal.dir_for(data, SYSTEM, day, replay=False), session)
    j.write_session({"session_id": session, "costs": {"contract_size": contract}, **(extra or {})})
    for row in rows:
        j.suggestion({"phase": "live", "strategy": "S1", "block": "B1", "kind": "LIMIT", **row})
    for ev in events:
        j.event({"phase": "live", **ev})
    return j


def signal_rows(day: dt.date = DAY) -> list[dict[str, Any]]:
    """The plans docstring's day: 08:00, 09:00 (+ its leg 2), 10:00, 11:00, 12:00 (all buy limits on gold)."""
    d = day.isoformat()
    rows = [{"order_id": f"S1-B{h}-{h}", "placed_utc": f"{d}T{h:02d}:00:00Z", "block": f"B{h}", "side": "buy",
             "entry_price": 3801.6, "sl": 3797.5, "tp": 3807.75, "volume": 0.02, "reason_fa": "تایید لبه"}
            for h in (8, 9, 10, 11, 12)]
    rows.insert(2, {"order_id": "S1L2-B9-99", "strategy": "S1L2", "placed_utc": f"{d}T09:00:00Z", "block": "B9",
                    "side": "buy", "entry_price": 3799.0, "sl": 3797.5, "tp": 3805.0, "volume": 0.02})
    return rows


__all__ = ["DAY", "PASSWORD", "SYSTEM", "backdate", "make_user", "pw_hash", "signal_rows", "write_day"]
