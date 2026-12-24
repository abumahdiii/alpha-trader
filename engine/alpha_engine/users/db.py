"""SQLite store of the signal-page accounts (P7): users + roles, login sessions, plans, per-user signal access,
the users' own journal rows and the one-time Telegram link codes.

File: ``<data>/users/users.sqlite`` by default (``ALPHA_USERS_DB`` overrides it). The file is created only by the
first write (creating a user): a program that never had an account never gets the file, and every read of a
missing file answers "no users" (= today's single-user page on 127.0.0.1).

Versioned migrations: ``PRAGMA user_version`` holds the schema version; :data:`MIGRATIONS` [i] brings version i to
i + 1, each in one transaction. A database newer than this code is refused (:class:`UserDbError`) instead of being
written with an old schema.

Never stored in clear: passwords (scrypt hash, :mod:`.passwords`), session ids and Telegram link codes (SHA-256 of
the random value; the cookie / the code shown once to the user carry the value). Nothing here is ever logged.

Times are UTC ISO strings ``YYYY-MM-DDTHH:MM:SSZ`` (sortable as text).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import sqlite3
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..logging_setup import get_logger, is_dev_mode

logger = get_logger(__name__)

ROLES = ("admin", "user")
PLANS = ("free", "pro", "ultra")
DEFAULT_CAPS: dict[str, int | None] = {"free": 1, "pro": 3, "ultra": None}  # signals per day; None = unlimited
RISK_MODES = ("pct", "usd")
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,31}$")
TRACK_STATUSES = ("taken", "skipped", "closed", "pending")
TRACK_NUMBERS = ("actual_entry", "actual_sl", "actual_tp", "actual_exit", "actual_pnl_usd", "actual_volume")

MIGRATIONS: tuple[str, ...] = (
    # v1 (2026-12-23)
    """
    CREATE TABLE users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL UNIQUE,
        role TEXT NOT NULL CHECK (role IN ('admin', 'user')),
        password_hash TEXT NOT NULL,
        disabled INTEGER NOT NULL DEFAULT 0,
        created_utc TEXT NOT NULL,
        password_changed_utc TEXT NOT NULL,
        plan TEXT NOT NULL DEFAULT 'free',
        plan_expires_utc TEXT,
        failed_count INTEGER NOT NULL DEFAULT 0,
        locked_until_utc TEXT,
        balance REAL,
        risk_mode TEXT NOT NULL DEFAULT 'pct',
        risk_value REAL NOT NULL DEFAULT 1.0,
        leverage REAL NOT NULL DEFAULT 100,
        telegram_chat_id TEXT,
        note TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE sessions (
        id_hash TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        csrf TEXT NOT NULL,
        created_utc TEXT NOT NULL,
        expires_utc TEXT NOT NULL,
        last_seen_utc TEXT NOT NULL
    );
    CREATE INDEX sessions_user ON sessions(user_id);
    CREATE TABLE plan_caps (
        plan TEXT PRIMARY KEY,
        daily_signals INTEGER
    );
    INSERT INTO plan_caps(plan, daily_signals) VALUES ('free', 1), ('pro', 3), ('ultra', NULL);
    CREATE TABLE signal_access (
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        day TEXT NOT NULL,
        signal_key TEXT NOT NULL,
        shown INTEGER NOT NULL,
        reason TEXT NOT NULL,
        plan TEXT NOT NULL,
        decided_utc TEXT NOT NULL,
        PRIMARY KEY (user_id, day, signal_key)
    );
    CREATE TABLE user_tracking (
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        date TEXT NOT NULL,
        session_id TEXT NOT NULL,
        order_id TEXT NOT NULL,
        status TEXT NOT NULL,
        actual_entry REAL, actual_sl REAL, actual_tp REAL, actual_exit REAL, actual_pnl_usd REAL,
        actual_volume REAL,
        note TEXT NOT NULL DEFAULT '',
        updated_utc TEXT NOT NULL,
        PRIMARY KEY (user_id, date, session_id, order_id)
    );
    CREATE TABLE telegram_codes (
        code_hash TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        expires_utc TEXT NOT NULL
    );
    CREATE TABLE audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        time_utc TEXT NOT NULL,
        actor TEXT NOT NULL,
        action TEXT NOT NULL,
        target_id INTEGER,
        detail TEXT NOT NULL DEFAULT ''
    );
    """,
)
SCHEMA_VERSION = len(MIGRATIONS)


class UserDbError(RuntimeError):
    """The database cannot be used (newer schema, unreadable file)."""


class UserError(ValueError):
    """A refused change (Persian messages for the page / CLI)."""

    def __init__(self, messages_fa: list[str] | str, status_code: int = 400) -> None:
        msgs = [messages_fa] if isinstance(messages_fa, str) else list(messages_fa)
        super().__init__("; ".join(msgs))
        self.messages_fa = msgs
        self.status_code = status_code


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def iso(ts: dt.datetime | None) -> str | None:
    if ts is None:
        return None
    return ts.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: str | None) -> dt.datetime | None:
    if not text:
        return None
    return dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_username(name: str) -> str:
    text = (name or "").strip().lower()
    if not USERNAME_RE.match(text):
        raise UserError("نام کاربری ۳ تا ۳۲ نویسه است: حروف کوچک انگلیسی، رقم، نقطه، خط تیره یا زیرخط "
                        "(با حرف یا رقم شروع شود).")
    return text


@dataclass(frozen=True)
class User:
    id: int
    username: str
    role: str
    disabled: bool
    created_utc: str
    plan: str
    plan_expires_utc: str | None
    failed_count: int
    locked_until_utc: str | None
    balance: float | None
    risk_mode: str
    risk_value: float
    leverage: float
    telegram_chat_id: str | None
    note: str
    password_changed_utc: str

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> User:
        return cls(id=int(row["id"]), username=row["username"], role=row["role"], disabled=bool(row["disabled"]),
                   created_utc=row["created_utc"], plan=row["plan"], plan_expires_utc=row["plan_expires_utc"],
                   failed_count=int(row["failed_count"]), locked_until_utc=row["locked_until_utc"],
                   balance=row["balance"], risk_mode=row["risk_mode"], risk_value=float(row["risk_value"]),
                   leverage=float(row["leverage"]),
                   telegram_chat_id=row["telegram_chat_id"], note=row["note"],
                   password_changed_utc=row["password_changed_utc"])

    def public(self) -> dict[str, Any]:
        """For the admin page: never the hash, the full chat id or a session."""
        from ..config import mask_login

        return {"id": self.id, "username": self.username, "role": self.role, "disabled": self.disabled,
                "created_utc": self.created_utc, "plan": self.plan, "plan_expires_utc": self.plan_expires_utc,
                "locked_until_utc": self.locked_until_utc, "failed_count": self.failed_count,
                "telegram_linked": bool(self.telegram_chat_id),
                "telegram_chat_masked": mask_login(self.telegram_chat_id), "note": self.note}


class UserStore:
    """Thread-safe (one short connection per call + a process lock around writes)."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.lock = threading.RLock()
        self._ready = False

    # ------------------------------------------------------------------------------------------- plumbing
    def exists(self) -> bool:
        return self.path.is_file()

    @contextmanager
    def _conn(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if not write and not self.exists():
            raise FileNotFoundError(self.path)
        if write:
            if not self.exists():
                self._ready = False  # a new (or removed) file: run the migrations again
            self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            if not self._ready:
                self._migrate(conn)
            yield conn
        finally:
            conn.close()

    def _migrate(self, conn: sqlite3.Connection) -> None:
        with self.lock:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise UserDbError(f"users database schema v{version} is newer than this program (v{SCHEMA_VERSION})")
            if version == 0:
                conn.execute("PRAGMA journal_mode = WAL")
            for target in range(version, SCHEMA_VERSION):
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for statement in _statements(MIGRATIONS[target]):
                        conn.execute(statement)
                    conn.execute(f"PRAGMA user_version = {target + 1}")
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
                if is_dev_mode():
                    logger.debug("users db: migrated to schema v%d", target + 1)
            self._ready = True

    def schema_version(self) -> int:
        if not self.exists():
            return 0
        with self._conn() as conn:
            return int(conn.execute("PRAGMA user_version").fetchone()[0])

    def _read(self, sql: str, args: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        try:
            with self._conn() as conn:
                return list(conn.execute(sql, args).fetchall())
        except FileNotFoundError:
            return []

    def _write(self, sql: str, args: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self.lock, self._conn(write=True) as conn:
            return conn.execute(sql, args)

    def audit(self, actor: str, action: str, target_id: int | None = None, detail: str = "") -> None:
        self._write("INSERT INTO audit(time_utc, actor, action, target_id, detail) VALUES (?, ?, ?, ?, ?)",
                    (iso(now_utc()), actor, action, target_id, detail[:500]))

    def audit_rows(self, limit: int = 200) -> list[dict[str, Any]]:
        return [dict(r) for r in self._read("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (int(limit),))]

    # ---------------------------------------------------------------------------------------------- users
    def count(self, role: str | None = None) -> int:
        if role is None:
            rows = self._read("SELECT COUNT(*) AS n FROM users")
        else:
            rows = self._read("SELECT COUNT(*) AS n FROM users WHERE role = ?", (role,))
        return int(rows[0]["n"]) if rows else 0

    def has_admin(self) -> bool:
        return self.count("admin") > 0

    def users(self, role: str | None = None) -> list[User]:
        sql, args = "SELECT * FROM users", ()
        if role is not None:
            sql, args = sql + " WHERE role = ?", (role,)
        return [User.from_row(r) for r in self._read(sql + " ORDER BY id", args)]

    def get(self, user_id: int) -> User | None:
        rows = self._read("SELECT * FROM users WHERE id = ?", (int(user_id),))
        return User.from_row(rows[0]) if rows else None

    def by_username(self, username: str) -> User | None:
        rows = self._read("SELECT * FROM users WHERE username = ?", ((username or "").strip().lower(),))
        return User.from_row(rows[0]) if rows else None

    def password_hash(self, user_id: int) -> str | None:
        rows = self._read("SELECT password_hash FROM users WHERE id = ?", (int(user_id),))
        return rows[0]["password_hash"] if rows else None

    def create(self, username: str, password_hash: str, role: str, *, plan: str = "free",
               plan_expires_utc: str | None = None, note: str = "") -> User:
        name = normalize_username(username)
        if role not in ROLES:
            raise UserError("نقش باید admin یا user باشد.")
        if plan not in PLANS:
            raise UserError(f"پلن باید یکی از {', '.join(PLANS)} باشد.")
        stamp = iso(now_utc())
        try:
            cur = self._write("INSERT INTO users(username, role, password_hash, created_utc, password_changed_utc, plan, "
                              "plan_expires_utc, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                              (name, role, password_hash, stamp, stamp, plan, plan_expires_utc, note[:200]))
        except sqlite3.IntegrityError:
            raise UserError(f"نام کاربری «{name}» قبلا ثبت شده است.", 409) from None
        user = self.get(int(cur.lastrowid or 0))
        assert user is not None
        return user

    def update(self, user_id: int, **fields: Any) -> User:
        allowed = {"role", "disabled", "plan", "plan_expires_utc", "failed_count", "locked_until_utc", "balance",
                   "risk_mode", "risk_value", "leverage", "telegram_chat_id", "note"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"unknown user fields {sorted(bad)}")
        if not fields:
            user = self.get(user_id)
            if user is None:
                raise UserError("کاربر پیدا نشد.", 404)
            return user
        cols = ", ".join(f"{k} = ?" for k in fields)
        args = tuple(int(v) if isinstance(v, bool) else v for v in fields.values())
        cur = self._write(f"UPDATE users SET {cols} WHERE id = ?", (*args, int(user_id)))  # noqa: S608 - fixed names
        if cur.rowcount == 0:
            raise UserError("کاربر پیدا نشد.", 404)
        user = self.get(user_id)
        assert user is not None
        return user

    def set_password(self, user_id: int, password_hash: str) -> None:
        with self.lock, self._conn(write=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute("UPDATE users SET password_hash = ?, password_changed_utc = ?, failed_count = 0, "
                               "locked_until_utc = NULL WHERE id = ?", (password_hash, iso(now_utc()), int(user_id)))
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (int(user_id),))  # every login ends
            conn.execute("COMMIT")
        if cur.rowcount == 0:
            raise UserError("کاربر پیدا نشد.", 404)

    # ------------------------------------------------------------------------------------------- sessions
    def add_session(self, id_hash: str, user_id: int, csrf: str, expires: dt.datetime,
                    now: dt.datetime | None = None) -> None:
        """``now``: the caller's clock (the login's), also for dropping expired sessions."""
        stamp = iso(now or now_utc())
        self._write("INSERT INTO sessions(id_hash, user_id, csrf, created_utc, expires_utc, last_seen_utc) "
                    "VALUES (?, ?, ?, ?, ?, ?)", (id_hash, int(user_id), csrf, stamp, iso(expires), stamp))
        self._write("DELETE FROM sessions WHERE expires_utc < ?", (stamp,))

    def session(self, id_hash: str) -> dict[str, Any] | None:
        rows = self._read("SELECT * FROM sessions WHERE id_hash = ?", (id_hash,))
        return dict(rows[0]) if rows else None

    def drop_session(self, id_hash: str) -> None:
        if self.exists():
            self._write("DELETE FROM sessions WHERE id_hash = ?", (id_hash,))

    def drop_sessions(self, user_id: int) -> None:
        if self.exists():
            self._write("DELETE FROM sessions WHERE user_id = ?", (int(user_id),))

    # ---------------------------------------------------------------------------------------------- plans
    def plan_caps(self) -> dict[str, int | None]:
        caps = dict(DEFAULT_CAPS)
        for row in self._read("SELECT plan, daily_signals FROM plan_caps"):
            if row["plan"] in caps:
                caps[row["plan"]] = None if row["daily_signals"] is None else int(row["daily_signals"])
        return caps

    def set_plan_caps(self, caps: Mapping[str, int | None]) -> dict[str, int | None]:
        for plan, cap in caps.items():
            if plan not in PLANS:
                raise UserError(f"پلن ناشناخته: {plan}")
            if cap is not None and (not isinstance(cap, int) or isinstance(cap, bool) or not 0 <= cap <= 1000):
                raise UserError("سقف سیگنال روزانه عدد صحیح ۰ تا ۱۰۰۰ است (خالی = نامحدود).")
        with self.lock, self._conn(write=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            for plan, cap in caps.items():
                conn.execute("INSERT INTO plan_caps(plan, daily_signals) VALUES (?, ?) "
                             "ON CONFLICT(plan) DO UPDATE SET daily_signals = excluded.daily_signals", (plan, cap))
            conn.execute("COMMIT")
        return self.plan_caps()

    # -------------------------------------------------------------------------------------- signal access
    def decisions(self, user_id: int, day: str) -> dict[str, bool]:
        return {r["signal_key"]: bool(r["shown"]) for r in
                self._read("SELECT signal_key, shown FROM signal_access WHERE user_id = ? AND day = ?",
                           (int(user_id), day))}

    def record_decisions(self, rows: list[tuple[int, str, str, bool, str, str]]) -> int:
        """``(user_id, day, key, shown, reason, plan)`` rows; an existing decision is never changed. Returns the
        number of NEW decisions."""
        if not rows:
            return 0
        stamp = iso(now_utc())
        added = 0
        with self.lock, self._conn(write=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            for uid, day, key, shown, reason, plan in rows:
                cur = conn.execute("INSERT OR IGNORE INTO signal_access(user_id, day, signal_key, shown, reason, plan, "
                                   "decided_utc) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                   (int(uid), day, key, int(bool(shown)), reason, plan, stamp))
                added += cur.rowcount
            conn.execute("COMMIT")
        return added

    def users_shown(self, day: str, key: str) -> list[int]:
        return [int(r["user_id"]) for r in
                self._read("SELECT user_id FROM signal_access WHERE day = ? AND signal_key = ? AND shown = 1",
                           (day, key))]

    # ------------------------------------------------------------------------------------------ tracking
    def upsert_tracking(self, user_id: int, row: Mapping[str, Any]) -> bool:
        key = (int(user_id), row["date"], row["session_id"], row["order_id"])
        with self.lock, self._conn(write=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            existed = conn.execute("SELECT 1 FROM user_tracking WHERE user_id = ? AND date = ? AND session_id = ? "
                                   "AND order_id = ?", key).fetchone() is not None
            conn.execute("INSERT OR REPLACE INTO user_tracking(user_id, date, session_id, order_id, status, "
                         "actual_entry, actual_sl, actual_tp, actual_exit, actual_pnl_usd, actual_volume, note, "
                         "updated_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (*key, row["status"], *(row.get(c) for c in TRACK_NUMBERS), row.get("note") or "",
                          iso(now_utc())))
            conn.execute("COMMIT")
        return existed

    def tracking(self, user_id: int, start: str, end: str) -> dict[tuple[str, str, str], dict[str, Any]]:
        return {(r["date"], r["session_id"], r["order_id"]): dict(r) for r in
                self._read("SELECT * FROM user_tracking WHERE user_id = ? AND date >= ? AND date <= ?",
                           (int(user_id), start, end))}

    # ------------------------------------------------------------------------------------ telegram codes
    def add_link_code(self, user_id: int, code_hash: str, expires: dt.datetime) -> None:
        with self.lock, self._conn(write=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM telegram_codes WHERE user_id = ? OR expires_utc < ?",
                         (int(user_id), iso(now_utc())))
            conn.execute("INSERT INTO telegram_codes(code_hash, user_id, expires_utc) VALUES (?, ?, ?)",
                         (code_hash, int(user_id), iso(expires)))
            conn.execute("COMMIT")

    def use_link_code(self, code_hash: str, chat_id: str) -> User | None:
        """Consume a valid code (one use) and bind ``chat_id`` to its user (moved away from any other user)."""
        if not self.exists():
            return None
        with self.lock, self._conn(write=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT user_id, expires_utc FROM telegram_codes WHERE code_hash = ?",
                               (code_hash,)).fetchone()
            conn.execute("DELETE FROM telegram_codes WHERE code_hash = ? OR expires_utc < ?",
                         (code_hash, iso(now_utc())))
            if row is None or row["expires_utc"] < (iso(now_utc()) or ""):
                conn.execute("COMMIT")
                return None
            conn.execute("UPDATE users SET telegram_chat_id = NULL WHERE telegram_chat_id = ?", (str(chat_id),))
            conn.execute("UPDATE users SET telegram_chat_id = ? WHERE id = ?", (str(chat_id), int(row["user_id"])))
            conn.execute("COMMIT")
        return self.get(int(row["user_id"]))


def _statements(script: str) -> list[str]:
    """Split a migration script on ``;`` (the scripts contain no ``;`` inside literals)."""
    return [s.strip() for s in script.split(";") if s.strip()]


__all__ = ["DEFAULT_CAPS", "MIGRATIONS", "PLANS", "RISK_MODES", "ROLES", "SCHEMA_VERSION", "TRACK_NUMBERS",
           "TRACK_STATUSES", "User", "UserDbError", "UserError", "UserStore", "iso", "normalize_username", "now_utc",
           "parse_iso", "sha256"]
