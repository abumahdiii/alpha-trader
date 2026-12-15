"""Shared daily account loss limit (user 2026-12-15): one loss limit for ALL sessions of a UTC day (prop/competition
accounts). Core guard with the carry of earlier sessions (reason ``day_loss``), the worst-case refusal
(``day_risk``) with the tighter of the session stop and the shared limit, ``store.day_carry`` (actual > skipped >
virtual, continued sessions excluded / merged, day-start balance), the settings keys, and the signals UI start
refusal + ``day_guard`` status. Fixtures only, no MT5."""

from __future__ import annotations

import datetime as dt
import io
import json
from pathlib import Path
from typing import Any, ClassVar

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from alpha_engine.data.cache import CacheMeta, OhlcvCache
from alpha_engine.data.schema import Timeframe
from alpha_engine.signals_ui import store
from alpha_engine.signals_ui.app import create_app
from alpha_engine.signals_ui.worker import SessionManager, StartRefused
from alpha_engine.strategy.params import ParamSchema, params_hash
from alpha_engine.systems.account import ACCOUNT_PARAM_SPECS, AccountConfig, DailyAccountGuard
from alpha_engine.systems.base import BarContext, RunSpec, TradingSystem
from alpha_engine.systems.execution import SystemSession
from alpha_engine.systems.live import Journal
from alpha_engine.systems.orders import Cancelled, ExecutionCosts, PlaceOrder
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from fixtures.system_bars import DAY, blocks_csv, flat, frames_from_m15, grid_blocks, random_walk_frames

D = dt.date(2026, 12, 1)
START = pd.Timestamp(f"{DAY} 01:00", tz="UTC")
PRESET = "XAU-Blocks-Live1"
SYSTEM = PriceBlocksSystem()


# ------------------------------------------------------------------------------------------- guard (unit)

def test_guard_carry_reaches_the_shared_limit_at_the_exact_boundary() -> None:
    # the module docstring's example: base 2500, 7 % = 175.00; morning -120.40; evening -30.00 then -25.10
    g = DailyAccountGuard(AccountConfig(initial_balance=2500.0), carry_pnl=-120.40, day_limit_usd=175.0, limit_day=D)
    assert g.on_exit(D, -30.00, 2500.0) is None
    assert g.on_exit(D, -24.60, 2470.0) == "day_loss"  # -120.40 - 54.60 = -175.00 exactly
    assert g.blocked(D) and g.stopped == {D: "day_loss"}
    assert g.on_exit(D, -5.0, 2445.4) is None  # already stopped: no second stop
    g2 = DailyAccountGuard(AccountConfig(initial_balance=2500.0), carry_pnl=-120.40, day_limit_usd=175.0, limit_day=D)
    assert g2.on_exit(D, -54.59, 2500.0) is None and not g2.blocked(D)  # -174.99: one cent of room left


def test_guard_without_carry_or_limit_is_the_old_behaviour() -> None:
    off = DailyAccountGuard(AccountConfig(initial_balance=1000.0))
    for _ in range(20):
        assert off.on_exit(D, -30.0, 1000.0) is None  # no rule on: never stops
    assert off.loss_floors(D, 1000.0) == []
    # the session % rule alone, as before (docstring: 13 x -2.34 = -30.42 <= -30.00 after the 13th)
    old = DailyAccountGuard(AccountConfig(initial_balance=1000.0, daily_loss_stop_pct=3.0))
    reasons = [old.on_exit(D, -2.34, 1000.0) for _ in range(13)]
    assert reasons[:12] == [None] * 12 and reasons[12] == "loss"


def test_guard_shared_limit_only_on_its_day_and_wins_a_tie_with_the_session_stop() -> None:
    g = DailyAccountGuard(AccountConfig(), carry_pnl=-50.0, day_limit_usd=60.0, limit_day=D)
    other = D + dt.timedelta(days=1)
    assert g.shared(D) == (-50.0, 60.0) and g.shared(other) == (0.0, 0.0)
    assert g.on_exit(other, -15.0, 1000.0) is None  # the next day has no carry and no shared limit
    both = DailyAccountGuard(AccountConfig(initial_balance=1000.0, daily_loss_stop_pct=1.0), carry_pnl=-50.0,
                             day_limit_usd=60.0, limit_day=D)
    assert both.on_exit(D, -10.0, 1000.0) == "day_loss"  # both hit (-10 vs -10, -60 vs -60): the day-wide one
    session_first = DailyAccountGuard(AccountConfig(initial_balance=1000.0, daily_loss_stop_pct=1.0),
                                      carry_pnl=-10.0, day_limit_usd=60.0, limit_day=D)
    assert session_first.on_exit(D, -10.0, 1000.0) == "loss"  # session stop first; the shared one has 40 left
    assert both.loss_floors(D, 1000.0) == [pytest.approx(-10.0), pytest.approx(-10.0)]


# --------------------------------------------------------------------------------------- core (session)

class _OneBuy(TradingSystem):
    """ONE market buy 0.01 at the first decision close, SL 3795.00 (fill 3800.00 -> risk 5.00 + 0.34 costs)."""

    name: ClassVar[str] = "one_buy_day"
    version: ClassVar[int] = 1
    title_fa: ClassVar[str] = "آزمایشی"
    timeframes: ClassVar[tuple[Timeframe, ...]] = (Timeframe.M1, Timeframe.M15)
    decision_timeframe: ClassVar[Timeframe] = Timeframe.M15
    fill_timeframe: ClassVar[Timeframe] = Timeframe.M1
    param_schema: ClassVar[ParamSchema] = ParamSchema(list(ACCOUNT_PARAM_SPECS))

    def new_state(self, params, inputs, run) -> dict[str, Any]:
        return {"placed": False}

    def on_bar_close(self, state, ctx: BarContext):
        if state["placed"]:
            return []
        state["placed"] = True
        return [PlaceOrder(order_id="o1", kind="MARKET", side="buy", volume=0.01, sl=3795.0, tag="T", ref="r")]

    def on_event(self, state, event):
        return []


# 01:15 market fill at 3800.00, the same M1 bar trades down to 3794 -> SL 3795.00: net -5.00 - 0.30 - 0.04 = -5.34
LOSING = [[flat(3800)], [(3800.0, 3800.0, 3794.0, 3794.5)]]


def core(params: dict[str, Any] | None = None, **kwargs: Any) -> SystemSession:
    system = _OneBuy()
    frames = frames_from_m15(LOSING)
    end = START + pd.Timedelta(minutes=15 * len(LOSING))
    p, errors = system.resolve_params(None, params)
    assert not errors
    s = SystemSession(system, p, {}, RunSpec(symbol="XAUUSD.x", start=START, end=end, variant="Base",
                                             costs=ExecutionCosts()), **kwargs)
    s.sync(frames, end)
    s.finish(frames, end)
    return s


def test_session_stops_with_day_loss_when_the_carry_plus_this_session_reaches_the_limit() -> None:
    base = core()
    assert [t.net_pnl for t in base.trades] == [pytest.approx(-5.34)] and base.guard.stopped == {}
    hit = core(day_carry_pnl=-4.66, day_limit_usd=10.0)  # -4.66 - 5.34 = -10.00
    assert hit.guard.stopped == {D: "day_loss"} and hit.guard.carry_pnl == -4.66
    near = core(day_carry_pnl=-4.65, day_limit_usd=10.0)  # -9.99
    assert near.guard.stopped == {}
    assert [t.net_pnl for t in hit.trades] == [t.net_pnl for t in base.trades]  # same trades, only the stop


def test_day_risk_with_carry_works_with_only_the_shared_limit_and_takes_the_tighter_floor() -> None:
    def refused(s: SystemSession) -> bool:
        return s.day_risk_refused == 1 and [e.reason for e in s.events if isinstance(e, Cancelled)] == ["day_risk"]

    on = {"daily_stop_open_risk": True}
    # worst case of the new order: 0 - 5.00 - 0.34 = -5.34; shared floor -10.00 - carry
    assert refused(core(on, day_carry_pnl=-4.66, day_limit_usd=10.0))  # floor -5.34: -5.34 <= -5.34
    ok = core(on, day_carry_pnl=-4.65, day_limit_usd=10.0)  # floor -5.35
    assert ok.day_risk_refused == 0 and len(ok.trades) == 1
    assert core(day_carry_pnl=-4.66, day_limit_usd=10.0).day_risk_refused == 0  # checkbox off: never refused
    assert core(on).day_risk_refused == 0  # checkbox on but no loss limit at all
    # session stop alone, as before: 0.5 % of 1000 = 5.00 -> -5.34 <= -5.00 refused
    assert refused(core({**on, "daily_loss_stop_pct": 0.5}))
    # session stop roomy (1 % = 10.00) but the shared limit is tighter -> refused; roomy shared limit -> accepted
    assert refused(core({**on, "daily_loss_stop_pct": 1.0}, day_carry_pnl=-4.66, day_limit_usd=10.0))
    assert core({**on, "daily_loss_stop_pct": 1.0}, day_carry_pnl=-4.66, day_limit_usd=100.0).day_risk_refused == 0


# ----------------------------------------------------------------------------------------- store.day_carry

def _write_day(data: Path, day: dt.date) -> Path:
    """Morning 080000 (balance 2500): A taken actual -42.00 (virtual -40.10), B skipped (virtual -38.00), C not
    reported (virtual -40.30), D cancelled. 120000 (balance 3000) placed E; 130000 continued it, E exits -10.00 there
    (and, to prove no double count, a stale -10.00 exit under 120000 too); E reported under 120000 as actual -12.00."""
    folder = Journal.dir_for(data, "price_blocks", day, replay=False)
    m = Journal(folder, "080000")
    m.write_session({"session_id": "080000", "mode": "live", "started_at_utc": f"{day}T08:00:00Z",
                     "params": {"initial_balance": 2500.0}, "costs": {"contract_size": 100.0}})
    m.event({"phase": "live", "event": "start", "time_utc": f"{day}T08:00:00Z"})
    for oid in "ABCD":
        m.suggestion({"phase": "live", "order_id": oid, "placed_utc": f"{day}T08:15:00Z", "side": "buy",
                      "kind": "LIMIT", "entry_price": 3800.0, "sl": 3796.0, "volume": 0.1})
    for oid, pnl in (("A", -40.10), ("B", -38.00), ("C", -40.30)):
        m.event({"phase": "live", "event": "fill", "order_id": oid, "time_utc": f"{day}T08:20:00Z", "price": 3800.0})
        m.event({"phase": "live", "event": "exit", "order_id": oid, "time_utc": f"{day}T09:00:00Z", "price": 3796.0,
                 "net_pnl": pnl, "reason": "SL"})
    m.event({"phase": "live", "event": "cancel", "order_id": "D", "time_utc": f"{day}T08:30:00Z",
             "reason": "breakout"})
    e1 = Journal(folder, "120000")
    e1.write_session({"session_id": "120000", "mode": "live", "started_at_utc": f"{day}T12:00:00Z",
                      "params": {"initial_balance": 3000.0}})
    e1.suggestion({"phase": "live", "order_id": "E", "placed_utc": f"{day}T12:15:00Z", "side": "sell",
                   "kind": "MARKET", "ref_price": 3810.0, "sl": 3813.0, "volume": 0.03})
    e1.event({"phase": "live", "event": "exit", "order_id": "E", "time_utc": f"{day}T12:40:00Z", "price": 3813.0,
              "net_pnl": -10.0, "reason": "SL"})
    e2 = Journal(folder, "130000")
    e2.write_session({"session_id": "130000", "mode": "live", "started_at_utc": f"{day}T13:00:00Z",
                      "params": {"initial_balance": 3000.0}, "continues": ["120000"]})
    e2.suggestion({"phase": "warmup", "order_id": "E", "placed_utc": f"{day}T12:15:00Z", "side": "sell",
                   "kind": "MARKET", "ref_price": 3811.0, "sl": 3813.0, "volume": 0.03})
    e2.event({"phase": "live", "event": "exit", "order_id": "E", "time_utc": f"{day}T13:40:00Z", "price": 3813.0,
              "net_pnl": -10.0, "reason": "SL"})
    for oid, sid, status, pnl in (("A", "080000", "taken", -42.0), ("B", "080000", "skipped", None),
                                  ("E", "120000", "taken", -12.0)):
        store.upsert_tracking(data, "price_blocks", {"date": day.isoformat(), "session_id": sid, "order_id": oid,
                                                     "status": status, "actual_pnl_usd": pnl})
    return folder


def test_day_carry_actual_then_skipped_then_virtual_and_base_of_the_first_session(tmp_path) -> None:
    data = tmp_path / "data"
    _write_day(data, D)
    c = store.day_carry(data, "price_blocks", D)
    # A -42.00 (actual) + B 0 (skipped) + C -40.30 (virtual) + D 0 + E -12.00 (actual, inherited, counted ONCE)
    assert c["carry_pnl"] == pytest.approx(-94.30) and c["counted"] == 3
    assert c["day_start_balance"] == 2500.0  # the first session's balance, not the later 3000
    by = {s["session_id"]: s for s in c["sessions"]}
    assert set(by) == {"080000", "130000"} and by["080000"]["pnl"] == pytest.approx(-82.30)
    assert by["080000"]["skipped"] == 1 and by["080000"]["virtual"] == 1 and by["080000"]["actual"] == 1
    # the sessions a "continue" start rebuilds are not carried (they are replayed inside the new session)
    ex = store.day_carry(data, "price_blocks", D, exclude_sessions=("120000", "130000"))
    assert ex["carry_pnl"] == pytest.approx(-82.30) and ex["day_start_balance"] == 2500.0
    empty = store.day_carry(data, "price_blocks", D + dt.timedelta(days=1))
    assert empty == {"day_start_balance": None, "carry_pnl": 0.0, "counted": 0, "sessions": []}


def test_day_carry_of_a_replay_day_ignores_stale_session_files(tmp_path) -> None:
    data = tmp_path / "data"
    folder = Journal.dir_for(data, "price_blocks", D, replay=True)
    stale = Journal(folder, "replay-0000")  # an older replay: only its session file is left
    stale.write_session({"session_id": "replay-0000", "mode": "replay", "started_at_utc": f"{DAY}T00:00:00Z",
                         "params": {"initial_balance": 500.0}})
    r = Journal(folder, "replay-0600", fresh=True)
    r.write_session({"session_id": "replay-0600", "mode": "replay", "started_at_utc": f"{DAY}T06:00:00Z",
                     "params": {"initial_balance": 2000.0}})
    r.suggestion({"phase": "replay", "order_id": "R", "placed_utc": f"{DAY}T06:15:00Z", "side": "buy",
                  "kind": "LIMIT", "entry_price": 3800.0, "sl": 3795.0, "volume": 0.01})
    r.event({"phase": "replay", "event": "exit", "order_id": "R", "time_utc": f"{DAY}T07:00:00Z", "price": 3795.0,
             "net_pnl": -5.34, "reason": "SL"})
    c = store.day_carry(data, "price_blocks", D, replay=True)
    assert c["carry_pnl"] == pytest.approx(-5.34) and c["day_start_balance"] == 2000.0
    assert store.day_carry(data, "price_blocks", D)["carry_pnl"] == 0.0  # the live day is separate
    # the replay journal is reset on every run: the last replay's own recorded carry and base are chained in
    r.write_session({"session_id": "replay-0600", "mode": "replay", "started_at_utc": f"{DAY}T06:00:00Z",
                     "params": {"initial_balance": 2000.0}, "day_carry_pnl": -3.0, "day_start_balance": 2500.0})
    c = store.day_carry(data, "price_blocks", D, replay=True)
    assert c["carry_pnl"] == pytest.approx(-8.34) and c["day_start_balance"] == 2500.0


# ---------------------------------------------------------------------------------------- settings + API

def _seed_cache(data_dir: Path) -> None:
    cache = OhlcvCache(data_dir)
    frames = random_walk_frames(seed=7, start=f"{DAY} 00:00", minutes=24 * 60, vol=0.9)
    for tf, frame in frames.items():
        cache.write("XAUUSD.x", tf, frame, CacheMeta(symbol="XAUUSD.x", timeframe=tf.value, source="seed",
                                                     fetched_at_utc="2026-12-08T00:00:00Z"))


class _Silent:
    def notify(self, title: str, body: str, *, kind: str) -> None:
        pass


@pytest.fixture
def ui(tmp_path, make_settings):
    data_dir = tmp_path / "data"
    _seed_cache(data_dir)
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    made: list[SessionManager] = []

    def build(**kwargs: Any) -> tuple[TestClient, SessionManager]:
        mgr = SessionManager(settings, notifier_factory=_Silent, echo=io.StringIO(), **kwargs)
        made.append(mgr)
        return TestClient(create_app(settings, mgr)), mgr

    client, mgr = build()
    yield {"client": client, "mgr": mgr, "data": data_dir, "settings": settings, "build": build}
    for m in made:
        m.stop(timeout=10)


def test_settings_keys_roundtrip_validation_and_param_mapping(ui) -> None:
    client = ui["client"]
    got = client.get("/api/settings").json()
    assert got["day_loss_pct_enabled"] is False and got["day_loss_pct"] == 7.0 and got["day_open_risk_enabled"] is False
    r = client.post("/api/settings", json={"day_loss_pct_enabled": True, "day_loss_pct": 4.5,
                                           "day_open_risk_enabled": True})
    assert r.status_code == 200, r.text
    got = client.get("/api/settings").json()
    assert got["day_loss_pct_enabled"] is True and got["day_loss_pct"] == 4.5 and got["day_open_risk_enabled"] is True
    for bad in ({"day_loss_pct": 0}, {"day_loss_pct": 150}, {"day_loss_pct": "x"}):
        assert client.post("/api/settings", json=bad).status_code in (400, 422), bad
    assert store.session_stop_params(got)["daily_stop_open_risk"] is True
    assert store.session_stop_params({})["daily_stop_open_risk"] is False
    # passing the default (False) explicitly keeps the params hash of a session without it (continue matching)
    plain, _ = SYSTEM.resolve_params(PRESET, {"initial_balance": 1000.0})
    with_off, _ = SYSTEM.resolve_params(PRESET, {"initial_balance": 1000.0, "daily_stop_open_risk": False})
    assert params_hash(plain) == params_hash(with_off)


def _replay_loss(data: Path, pnl: float, balance: float = 1000.0) -> Path:
    """An earlier replay of DAY with one virtual exit of ``pnl`` (the replay folder of the same day)."""
    folder = Journal.dir_for(data, "price_blocks", D, replay=True)
    j = Journal(folder, "replay-0000", fresh=True)
    j.write_session({"session_id": "replay-0000", "mode": "replay", "started_at_utc": f"{DAY}T00:00:00Z",
                     "params": {"initial_balance": balance}})
    j.suggestion({"phase": "replay", "order_id": "P", "placed_utc": f"{DAY}T00:15:00Z", "side": "buy",
                  "kind": "LIMIT", "entry_price": 3800.0, "sl": 3795.0, "volume": 0.1})
    j.event({"phase": "replay", "event": "exit", "order_id": "P", "time_utc": f"{DAY}T01:00:00Z", "price": 3795.0,
             "net_pnl": pnl, "reason": "SL"})
    return folder


def _start_replay(client: TestClient, **extra: Any):
    return client.post("/api/session/start", json={"preset": PRESET, "blocks_file": "blocks.csv", "mode": "replay",
                                                   "replay_date": DAY, **extra})


def _choice(r) -> dict[str, Any]:
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["running"] is False and body["day_account_choice"], body
    return body["day_account_choice"]


def test_replay_asks_which_account_and_a_full_account_is_refused_but_another_one_starts(ui) -> None:
    client, mgr, data = ui["client"], ui["mgr"], ui["data"]
    client.post("/api/blocks", files={"file": ("blocks.csv", grid_blocks(), "text/csv")})
    folder = _replay_loss(data, -50.0)  # an earlier replay (legacy: no day_group -> its own group)
    client.post("/api/settings", json={"initial_balance": 1000, "day_loss_pct_enabled": True, "day_loss_pct": 2})
    c = _choice(_start_replay(client, **{"from": "06:00"}))  # limit 2 % of 1000 = 20.00, that account lost 50.00
    assert c["pct"] == 2.0 and len(c["groups"]) == 1
    g = c["groups"][0]
    assert g["group"] == "replay-0000" and g["full"] is True and g["carry_pnl"] == -50.0 and g["limit_usd"] == 20.0
    assert g["left_usd"] == -30.0 and g["base"] == 1000.0 and g["first_started_tehran"] == "03:30"
    assert (folder / "suggestions.csv").is_file()  # asking never resets the replay journal
    r = _start_replay(client, **{"from": "06:00", "day_account": "replay-0000"})
    assert r.status_code == 400, r.text
    msg = r.json()["detail"]["messages_fa"][0]
    assert "حد ضرر روزانه این حساب امروز پر شده است" in msg and "50.00$" in msg and "20.00$" in msg
    assert "حساب دیگر" in msg and (folder / "suggestions.csv").is_file()  # refused BEFORE the reset
    bad = _start_replay(client, **{"from": "06:00", "day_account": "nope"})
    assert bad.status_code == 400 and "پیدا نشد" in bad.json()["detail"]["messages_fa"][0]
    # another account: its own group, from zero
    r = _start_replay(client, **{"from": "06:00", "day_account": "new"})
    assert r.status_code == 200 and r.json()["running"], r.text
    assert mgr.wait(30)
    st = client.get("/api/status").json()
    dg = st["day_guard"]
    assert dg["enabled"] and dg["group"] == "replay-0600" == st["session_id"] and dg["carry_pnl"] == 0.0
    assert dg["limit_usd"] == 20.0 and dg["group_started_tehran"] == "09:30"
    info = json.loads((folder / "session-replay-0600.json").read_text(encoding="utf-8"))
    assert info["day_group"] == "replay-0600" and info["day_carry_pnl"] == 0.0
    # the rule off: no question, the session is its own group
    client.post("/api/settings", json={"day_loss_pct_enabled": False})
    r = _start_replay(client, **{"from": "07:00"})
    assert r.status_code == 200 and r.json().get("day_account_choice") is None and r.json()["running"]
    assert mgr.wait(30)
    assert client.get("/api/status").json()["day_guard"] == {"enabled": False}
    assert json.loads((folder / "session-replay-0700.json").read_text(encoding="utf-8"))["day_group"] == "replay-0700"


def test_status_reports_day_guard_and_the_session_file_records_it(ui) -> None:
    client, mgr, data = ui["client"], ui["mgr"], ui["data"]
    client.post("/api/blocks", files={"file": ("blocks.csv", grid_blocks(), "text/csv")})
    folder = _replay_loss(data, -5.0, balance=2000.0)
    client.post("/api/settings", json={"initial_balance": 1000, "day_loss_pct_enabled": True, "day_loss_pct": 2})
    r = _start_replay(client, **{"from": "06:00", "day_account": "replay-0000"})
    assert r.status_code == 200, r.text
    assert mgr.wait(30)
    st = client.get("/api/status").json()
    dg = st["day_guard"]
    # base = the account's first session (2000), not this session's 1000 -> 2 % = 40.00
    assert dg["enabled"] and dg["base"] == 2000.0 and dg["limit_usd"] == 40.0 and dg["carry_pnl"] == -5.0
    assert dg["group"] == "replay-0000" and dg["group_started_tehran"] == "03:30"
    session_pnl = mgr._runner.session.guard.day_pnl if mgr._runner.session.guard.day == D else 0.0
    assert dg["session_pnl"] == pytest.approx(round(session_pnl, 2))
    assert dg["used_usd"] == pytest.approx(round(5.0 - session_pnl, 2))
    assert dg["left_usd"] == pytest.approx(round(40.0 - dg["used_usd"], 2))
    info = json.loads((folder / f"session-{st['session_id']}.json").read_text(encoding="utf-8"))
    assert info["day_carry_pnl"] == -5.0 and info["day_limit_usd"] == 40.0 and info["day_start_balance"] == 2000.0
    assert info["day_group"] == "replay-0000"
    assert mgr._runner.session.guard.limit_day == D


class _DownAdapter:
    def connect(self) -> Any:
        class S:
            state, server, login_masked, message = "error", "X", None, "terminal not running"

        return S()

    def shutdown(self) -> None:
        pass


def _live_session(data: Path, sid: str, day: dt.date, *, balance: float, pnl: float, group: str | None = None,
                  continues: list[str] | None = None, open_order: bool = False) -> None:
    j = Journal(Journal.dir_for(data, "price_blocks", day, replay=False), sid)
    info: dict[str, Any] = {"session_id": sid, "mode": "live", "preset": PRESET,
                            "started_at_utc": f"{day}T{sid[:2]}:{sid[2:4]}:{sid[4:]}Z",
                            "params": {"initial_balance": balance}, "costs": {"contract_size": 100.0}}
    if group:
        info["day_group"] = group
    if continues:
        info["continues"] = continues
    j.write_session(info)
    t = f"{day}T{sid[:2]}:{sid[2:4]}:30Z"
    j.suggestion({"phase": "live", "order_id": f"L{sid}", "placed_utc": t, "side": "buy", "kind": "LIMIT",
                  "entry_price": 3800.0, "sl": 3795.0, "volume": 0.1})
    j.event({"phase": "live", "event": "exit", "order_id": f"L{sid}", "time_utc": t, "net_pnl": pnl, "reason": "SL"})
    if open_order:
        j.event({"phase": "live", "event": "order", "order_id": "S1-T1-1", "time_utc": t})


def test_day_groups_legacy_sessions_and_continue_chains(tmp_path) -> None:
    data = tmp_path / "data"
    _live_session(data, "080000", D, balance=1000.0, pnl=-50.0)  # legacy: its own group
    _live_session(data, "090000", D, balance=1000.0, pnl=-5.0, continues=["080000"])  # legacy chain -> 080000
    _live_session(data, "140000", D, balance=5000.0, pnl=-10.0, group="140000")  # another account
    _live_session(data, "150000", D, balance=5000.0, pnl=-7.0, group="140000")
    groups = store.day_groups(data, "price_blocks", D)
    assert [(g["group"], g["sessions"], g["carry_pnl"], g["day_start_balance"]) for g in groups] == [
        ("080000", ["080000", "090000"], -55.0, 1000.0), ("140000", ["140000", "150000"], -17.0, 5000.0)]
    assert groups[0]["first_started_tehran"] == "11:30" and groups[1]["preset"] == PRESET
    assert store.day_carry(data, "price_blocks", D, group="140000")["carry_pnl"] == -17.0
    assert store.day_carry(data, "price_blocks", D)["carry_pnl"] == -72.0  # no group = every session
    assert store.session_group("x", {"day_group": "g", "continues": ["a"]}) == "g"
    assert store.session_group("x", {"continues": ["a", "b"]}) == "a" and store.session_group("x", None) == "x"


def test_live_two_accounts_on_one_day_and_continue_keeps_its_account(ui) -> None:
    client, mgr = ui["build"](adapter_factory=_DownAdapter)
    data = ui["data"]
    today = pd.Timestamp.now(tz="UTC").floor("D")
    day = today.date()
    client.post("/api/blocks", files={"file": ("today.csv", blocks_csv([("T1", 3800.0, 3799.0, "blue")],
                                                                       day=today.strftime("%Y-%m-%d")), "text/csv")})
    _live_session(data, "000001", day, balance=1000.0, pnl=-50.0)  # account A: 2 % x 1000 = 20.00, lost 50 -> full
    _live_session(data, "000002", day, balance=2000.0, pnl=-10.0, group="000002")  # account B: 40.00, lost 10
    r = mgr.start(preset=PRESET, blocks_file="today.csv", day_loss_pct=2.0)
    c = r["day_account_choice"]
    assert not r["running"] and c["pct"] == 2.0
    assert [(g["group"], g["full"], g["carry_pnl"], g["limit_usd"], g["left_usd"]) for g in c["groups"]] == [
        ("000001", True, -50.0, 20.0, -30.0), ("000002", False, -10.0, 40.0, 30.0)]
    with pytest.raises(StartRefused) as exc:  # account A is full: refused even when sent anyway
        mgr.start(preset=PRESET, blocks_file="today.csv", day_loss_pct=2.0, day_account="000001")
    assert "حد ضرر روزانه این حساب امروز پر شده است" in exc.value.messages_fa[0]
    mgr.start(preset=PRESET, blocks_file="today.csv", day_loss_pct=2.0, day_account="000002")  # account B
    assert mgr._runner.day_group == "000002" and mgr._runner.day_carry_pnl == -10.0
    assert mgr._runner.day_limit_usd == 40.0 and mgr._runner.day_start_balance == 2000.0
    assert mgr.status()["day_guard"]["group"] == "000002"
    assert mgr.wait(15)
    mgr.start(preset=PRESET, blocks_file="today.csv", day_loss_pct=2.0, day_account="new")  # a third account
    assert mgr._runner.day_group == mgr._runner.journal.session_id and mgr._runner.day_carry_pnl == 0.0
    assert mgr._runner.day_limit_usd == 20.0  # 2 % of this session's own 1000
    assert mgr.wait(15)
    mgr.start(preset=PRESET, blocks_file="today.csv")  # rule off: no question, its own group
    assert mgr._runner.day_group == mgr._runner.journal.session_id and mgr._runner.day_limit_usd == 0.0
    assert mgr.wait(15)


def test_continue_keeps_the_account_and_does_not_carry_the_sessions_it_rebuilds(ui) -> None:
    from alpha_engine.systems.runner import load_inputs
    from alpha_engine.tools.live_system import build_live_runner

    client, mgr = ui["build"](adapter_factory=_DownAdapter)
    today = pd.Timestamp.now(tz="UTC").floor("D")
    client.post("/api/blocks", files={"file": ("today.csv", blocks_csv([("T1", 3800.0, 3799.0, "blue")],
                                                                       day=today.strftime("%Y-%m-%d")), "text/csv")})
    path = store.resolve_blocks_file(ui["data"], "price_blocks", "today.csv")
    prev, _ = build_live_runner(PriceBlocksSystem(), preset=PRESET, symbol="XAUUSD.x",
                                inputs=load_inputs(PriceBlocksSystem(), {"blocks": path}), settings=ui["settings"],
                                notifier=_Silent(), now=today + pd.Timedelta(seconds=1), day_group="000000")
    prev.journal.write_session(prev.session_info())
    t = (today + pd.Timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
    prev.journal.suggestion({"phase": "live", "order_id": "L1", "placed_utc": t, "side": "buy", "kind": "LIMIT",
                             "entry_price": 3800.0, "sl": 3795.0, "volume": 0.1})
    prev.journal.event({"phase": "live", "event": "exit", "order_id": "L1", "time_utc": t, "net_pnl": -50.0,
                        "reason": "SL"})
    prev.journal.event({"phase": "live", "event": "order", "order_id": "S1-T1-1", "time_utc": t})  # still open
    # the continue/fresh question comes first; a fresh start then asks which account
    r = mgr.start(preset=PRESET, blocks_file="today.csv", resume="ask", day_loss_pct=2.0)
    assert r["choice_needed"]["continuable"] and r["choice_needed"]["day_group"] == "000000"
    assert r.get("day_account_choice") is None
    r = mgr.start(preset=PRESET, blocks_file="today.csv", resume="fresh", day_loss_pct=2.0)
    assert [(g["group"], g["full"]) for g in r["day_account_choice"]["groups"]] == [("000000", True)]
    # continue: no second question, same account, the rebuilt session is not carried
    r = mgr.start(preset=PRESET, blocks_file="today.csv", resume="continue", day_loss_pct=2.0)
    assert r.get("choice_needed") is None and r.get("day_account_choice") is None
    assert mgr._runner.start_mode == "continue" and mgr._runner.day_group == "000000"
    assert mgr._runner.day_carry_pnl == 0.0 and mgr._runner.day_limit_usd == 20.0
    assert mgr.wait(15)


ALL_OFF = {"stop_consec_enabled": False, "stop_losses_enabled": False, "stop_loss_pct_enabled": False,
           "stop_profit_pct_enabled": False}


def _replay_exits(client: TestClient, mgr: SessionManager, folder: Path, from_: str,
                  **extra: Any) -> tuple[str, list[dict]]:
    import csv

    r = _start_replay(client, **{"from": from_}, **extra)
    assert r.status_code == 200 and r.json()["running"], r.text
    assert mgr.wait(30)
    sid = client.get("/api/status").json()["session_id"]
    with (folder / "events.csv").open(encoding="utf-8-sig", newline="") as fh:
        return sid, [e for e in csv.DictReader(fh) if e["session_id"] == sid]


def test_replay_session_stops_for_the_day_when_the_carry_plus_its_loss_reaches_the_limit(ui) -> None:
    client, mgr, data = ui["client"], ui["mgr"], ui["data"]
    client.post("/api/blocks", files={"file": ("blocks.csv", grid_blocks(), "text/csv")})
    folder = Journal.dir_for(data, "price_blocks", D, replay=True)
    # 1) a free replay (no stop rule) gives the session's running closed P&L; pick its first new low below 0
    client.post("/api/settings", json={"initial_balance": 1000, **ALL_OFF, "day_loss_pct_enabled": False})
    low, from_ = None, None
    for start in ("03:00", "05:00", "06:00", "08:00", "01:00"):
        _, free = _replay_exits(client, mgr, folder, start)
        running = 0.0
        for e in (e for e in free if e["event"] == "exit"):
            running = round(running + float(e["net_pnl"]), 2)
            if running < 0:
                low = (running, e["time_utc"])
                break
        if low is not None:
            from_ = start
            break
    assert low is not None, "fixture day must have a session that goes below 0"
    first_low, at = low
    # 2) an earlier replay of the SAME account lost exactly enough that this session's first low reaches 20.00
    carry = round(-20.0 - first_low, 2)
    _replay_loss(data, carry)
    client.post("/api/settings", json={"day_loss_pct_enabled": True, "day_loss_pct": 2})
    sid, events = _replay_exits(client, mgr, folder, from_, day_account="replay-0000")
    st = client.get("/api/status").json()
    stops = [e for e in events if e["event"] == "daily_stop"]
    assert [e["reason"] for e in stops] == ["day_loss"]
    assert f"حد ضرر روزانه حساب (20.00$؛ ضرر جلسه‌های قبلی امروز {carry:+.2f}$)" in stops[0]["message_fa"]
    assert "برای همین حساب امروز جلسه جدید شروع نمی‌شود" in stops[0]["message_fa"]
    assert "«حساب دیگر» را انتخاب کنید" in stops[0]["message_fa"]
    assert "توقف پیشنهادها برای این حساب تا پایان روز" in stops[0]["message_fa"]
    assert st["daily_stop"] and st["day_guard"]["stopped"] is True and st["day_guard"]["carry_pnl"] == carry
    stop_at = pd.Timestamp(stops[0]["time_utc"])
    assert stop_at >= pd.Timestamp(at)
    assert not [e for e in events if e["event"] == "order" and pd.Timestamp(e["time_utc"]) > stop_at]
    # 3) the next start asks again: that account is full (chained through the last replay), another one is not
    c = _choice(_start_replay(client, **{"from": "12:00"}))
    assert [(g["group"], g["full"], g["sessions"]) for g in c["groups"]] == [("replay-0000", True, [sid])]
    r = _start_replay(client, **{"from": "12:00", "day_account": "replay-0000"})
    assert r.status_code == 400 and "حد ضرر روزانه این حساب امروز پر شده است" in r.json()["detail"]["messages_fa"][0]
    assert _start_replay(client, **{"from": "12:00", "day_account": "new"}).status_code == 200
