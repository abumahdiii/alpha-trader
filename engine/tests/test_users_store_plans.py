"""Accounts (P7): scrypt hashes, the SQLite store and its migrations, plan durations, signal grouping and the
stored per-user decisions (the plans docstring's worked example). No MT5, no network."""

from __future__ import annotations

import datetime as dt
import sqlite3

import pytest

from alpha_engine.users import db as users_db
from alpha_engine.users.db import SCHEMA_VERSION, UserDbError, UserError, UserStore
from alpha_engine.users.passwords import PasswordError, hash_password, needs_rehash, verify_password
from alpha_engine.users.plans import add_months, decide, effective_plan, group_signals, plan_expiry, signal_of
from fixtures.users_journal import DAY, make_user, signal_rows

UTC = dt.timezone.utc


# ----------------------------------------------------------------------------------------------- passwords

def test_scrypt_hash_format_salt_and_verify() -> None:
    fixed = hash_password("correct horse", salt=b"0123456789abcdef")
    assert fixed.startswith("scrypt$16384$8$1$MDEyMzQ1Njc4OWFiY2RlZg$")
    assert hash_password("correct horse", salt=b"0123456789abcdef") == fixed
    a, b = hash_password("correct horse"), hash_password("correct horse")
    assert a != b  # a random salt each time
    assert verify_password("correct horse", a) and not verify_password("correct hors", a)
    for bad in (None, "", "md5$x", "scrypt$1$1$1$x$y", "scrypt$16384$8$1$!!$??"):
        assert verify_password("correct horse", bad) is False
    assert not needs_rehash(a) and needs_rehash("scrypt$1024$8$1$AA$AA")
    for weak in ("short", " " * 9, "x" * 257):
        with pytest.raises(PasswordError):
            hash_password(weak)


# ------------------------------------------------------------------------------------------------- store

def test_store_is_created_by_the_first_write_and_migrated(tmp_path) -> None:
    path = tmp_path / "users" / "users.sqlite"
    store = UserStore(path)
    assert store.users() == [] and not store.has_admin() and store.plan_caps() == {"free": 1, "pro": 3,
                                                                                    "ultra": None}
    assert not path.exists()
    user = store.create("  Ali.R ", "h", "user", plan="pro")
    assert path.exists() and store.schema_version() == SCHEMA_VERSION == len(users_db.MIGRATIONS)
    assert user.username == "ali.r" and store.by_username("ALI.R").id == user.id
    assert UserStore(path).get(user.id) == user  # a second process reads the same file
    with pytest.raises(UserError) as exc:
        store.create("ali.r", "h", "user")
    assert exc.value.status_code == 409
    for bad in ("ab", "-ab", "a b c", "علی", "x" * 33):
        with pytest.raises(UserError):
            store.create(bad, "h", "user")
    with pytest.raises(UserError):
        store.create("okname", "h", "root")


def test_a_newer_schema_is_refused(tmp_path) -> None:
    path = tmp_path / "users.sqlite"
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.close()
    with pytest.raises(UserDbError):
        UserStore(path).users()


def test_plan_caps_validation(tmp_path) -> None:
    store = UserStore(tmp_path / "u.sqlite")
    assert store.set_plan_caps({"free": 0, "ultra": 50}) == {"free": 0, "pro": 3, "ultra": 50}
    for bad in ({"gold": 1}, {"pro": -1}, {"pro": 1001}, {"pro": True}):
        with pytest.raises(UserError):
            store.set_plan_caps(bad)


def test_link_code_is_one_use_and_moves_the_chat(tmp_path) -> None:
    store = UserStore(tmp_path / "u.sqlite")
    a, b = make_user(store, "aaa"), make_user(store, "bbb")
    future = dt.datetime.now(UTC) + dt.timedelta(minutes=5)
    store.add_link_code(a.id, users_db.sha256("CODE1234"), future)
    assert store.use_link_code(users_db.sha256("CODE1234"), "777").telegram_chat_id == "777"
    assert store.use_link_code(users_db.sha256("CODE1234"), "777") is None  # used
    store.add_link_code(b.id, users_db.sha256("CODE5678"), future)
    store.use_link_code(users_db.sha256("CODE5678"), "777")  # the same chat now belongs to b only
    assert store.get(a.id).telegram_chat_id is None and store.get(b.id).telegram_chat_id == "777"
    store.add_link_code(a.id, users_db.sha256("OLDCODE1"), dt.datetime.now(UTC) - dt.timedelta(seconds=1))
    assert store.use_link_code(users_db.sha256("OLDCODE1"), "888") is None  # expired


# ------------------------------------------------------------------------------------------------- plans

def test_durations_and_effective_plan(tmp_path) -> None:
    start = dt.datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
    assert plan_expiry("1m", start) == "2027-01-23T10:00:00Z"
    assert plan_expiry("3m", start) == "2027-03-23T10:00:00Z"
    assert plan_expiry("1y", start) == "2027-12-23T10:00:00Z"
    assert plan_expiry("permanent", start) is None
    assert add_months(dt.datetime(2026, 11, 30, tzinfo=UTC), 3).date() == dt.date(2027, 2, 28)
    assert add_months(dt.datetime(2027, 11, 30, tzinfo=UTC), 3).date() == dt.date(2028, 2, 29)
    with pytest.raises(UserError):
        plan_expiry("2w", start)
    store = UserStore(tmp_path / "u.sqlite")
    user = make_user(store, "ali", plan="pro", plan_expires_utc="2027-01-23T10:00:00Z")
    assert effective_plan(user, dt.datetime(2027, 1, 23, 9, 59, tzinfo=UTC)) == "pro"
    assert effective_plan(user, dt.datetime(2027, 1, 23, 10, 0, tzinfo=UTC)) == "free"  # expiry -> free


def test_group_signals_joins_legs_same_time_rows_and_continued_sessions() -> None:
    rows = signal_rows()
    rows.append({"session_id": "080000", "order_id": "S1-B8-50", "placed_utc": "2026-12-07T07:00:00Z",
                 "block": "B8", "side": "buy", "phase": "warmup"})  # never announced: not a signal
    rows.append({"session_id": "080000", "order_id": "S1P-B10-60", "strategy": "S1P",
                 "placed_utc": "2026-12-07T10:30:00Z", "block": "B10", "side": "buy"})  # add-on of 10:00
    rows.append({"session_id": "080000", "order_id": "S1-B10-61", "strategy": "S1",
                 "placed_utc": "2026-12-07T10:30:00Z", "block": "B10", "side": "sell"})  # other side: new signal
    for r in rows:
        r.setdefault("session_id", "080000")
    sigs = group_signals("2026-12-07", reversed(rows))
    assert [s.placed_utc[11:16] for s in sigs] == ["08:00", "09:00", "10:00", "10:30", "11:00", "12:00"]
    assert [len(s.orders) for s in sigs] == [1, 2, 2, 1, 1, 1]
    assert signal_of(sigs, "080000", "S1L2-B9-99").key == "080000:S1-B9-9"
    assert signal_of(sigs, "080000", "S1-B8-50") is None
    # two no-confirmation limits share the placement time and tag S1
    nc = [{"session_id": "s", "order_id": "S1-X-1", "strategy": "S1", "placed_utc": "T1", "block": "X", "side": "buy"},
          {"session_id": "s", "order_id": "S1-X-2", "strategy": "S1", "placed_utc": "T1", "block": "X", "side": "buy"},
          {"session_id": "s", "order_id": "S1-X-3", "strategy": "S1", "placed_utc": "T2", "block": "X", "side": "buy"}]
    assert [len(s.orders) for s in group_signals("d", nc)] == [2, 1]
    # a continued session keeps the key of the first session
    cont = [{"session_id": "new", "continued_from": "old", "order_id": "S1-X-1", "placed_utc": "T1", "block": "X",
             "side": "buy"}]
    assert group_signals("d", cont)[0].key == "old:S1-X-1"


def test_decide_worked_example_cap_change_and_stability(tmp_path) -> None:
    store = UserStore(tmp_path / "u.sqlite")
    pro = make_user(store, "pro1", plan="pro", joined="2026-12-07T08:30:00Z")
    free = make_user(store, "free1", joined="2026-12-07T00:00:00Z")
    off = make_user(store, "off1", plan="ultra", joined="2026-12-07T00:00:00Z", disabled=True)
    make_user(store, "boss", "admin")
    rows = [{**r, "session_id": "080000"} for r in signal_rows()]
    sigs = group_signals(DAY.isoformat(), rows)
    shown = decide(store, DAY.isoformat(), sigs[:4])  # 08:00 .. 11:00 arrive first
    assert sorted((u.username, s.placed_utc[11:16]) for u, s in shown) == [
        ("free1", "08:00"), ("pro1", "09:00"), ("pro1", "10:00"), ("pro1", "11:00")]
    assert decide(store, DAY.isoformat(), sigs[:4]) == []  # decisions are stored once
    store.set_plan_caps({"pro": 5})
    again = decide(store, DAY.isoformat(), sigs)  # 12:00 arrives after the admin raised pro to 5
    assert [(u.username, s.placed_utc[11:16]) for u, s in again] == [("pro1", "12:00")]
    got = store.decisions(pro.id, DAY.isoformat())
    assert [got.get(s.key) for s in sigs] == [None, True, True, True, True]  # 12:00 shown after the raise
    assert sum(store.decisions(free.id, DAY.isoformat()).values()) == 1
    assert not any(store.decisions(off.id, DAY.isoformat()).values())  # disabled: recorded as not shown
    assert store.users_shown(DAY.isoformat(), sigs[1].key) == [pro.id]


def test_decide_cap_hides_and_upgrade_does_not_reveal_past_signals(tmp_path) -> None:
    store = UserStore(tmp_path / "u.sqlite")
    pro = make_user(store, "pro1", plan="pro", joined="2026-12-07T08:30:00Z")
    rows = [{**r, "session_id": "080000"} for r in signal_rows()]
    sigs = group_signals(DAY.isoformat(), rows)
    decide(store, DAY.isoformat(), sigs)  # all five arrive: 08:00 before joining, 09-11 shown, 12:00 cap
    got = store.decisions(pro.id, DAY.isoformat())
    assert [got.get(s.key) for s in sigs] == [None, True, True, True, False]
    store.set_plan_caps({"pro": 10})
    decide(store, DAY.isoformat(), sigs)
    assert store.decisions(pro.id, DAY.isoformat())[sigs[4].key] is False  # stays hidden
    store.update(pro.id, plan_expires_utc="2026-12-07T09:30:00Z")  # expired between 09:00 and 10:00
    day2 = [{**r, "session_id": "s2", "order_id": "2" + r["order_id"]} for r in signal_rows(dt.date(2026, 12, 8))]
    sigs2 = group_signals("2026-12-08", day2)
    decide(store, "2026-12-08", sigs2)
    assert sum(store.decisions(pro.id, "2026-12-08").values()) == 1  # back to free (cap 1)
