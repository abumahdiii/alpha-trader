"""Work mode and session permission (roadmap E4): fake consoles and probes only; nothing here can place an order."""

from __future__ import annotations

import io
import json
import threading
from types import SimpleNamespace
from typing import Any, ClassVar

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from alpha_engine import trade_permission as tp
from alpha_engine.consoles import Console
from alpha_engine.signals_ui import store
from alpha_engine.signals_ui.app import create_app
from alpha_engine.signals_ui.worker import SessionManager
from alpha_engine.trade_bridge import TradeError
from alpha_engine.trade_permission import PermissionRefused, TradePermission, scope_error
from fixtures.system_bars import blocks_csv

X, Y = r"C:\Program Files\xChief MT5\terminal64.exe", r"C:\Program Files\Other\terminal64.exe"
DEMO = {"ok": True, "company": "xChief Ltd", "server": "xChief-MT5", "login_masked": "****5678", "trade_mode": "demo",
        "margin_mode": "hedge", "algo_trading": True, "account_key": "k1"}


class World:
    """Mutable fake PC: the consoles and the account logged in to them."""

    def __init__(self) -> None:
        self.rows = [Console(X, "xChief MT5", True), Console(Y, "Other", True)]
        self.account: dict[str, Any] = dict(DEMO)
        self.probes = 0
        self.on_probe: Any = None

    def discover(self) -> list[Console]:
        return list(self.rows)

    def probe(self, console: Console) -> dict[str, Any]:
        self.probes += 1
        if self.on_probe is not None:
            self.on_probe()
        return dict(self.account)


@pytest.fixture
def world() -> World:
    return World()


@pytest.fixture
def perm(world, tmp_path) -> TradePermission:
    return TradePermission(tmp_path / "live" / "trade_permission.json", discover=world.discover, probe=world.probe)


def _enable(perm: TradePermission, **kw: Any) -> dict[str, Any]:
    return perm.enable(X, **{"confirmed_type": "demo", "login_masked": "****5678", **kw})


def test_default_and_damaged_files_mean_signal_only(perm, tmp_path) -> None:
    path = tmp_path / "live" / "trade_permission.json"
    assert perm.view()["mode"] == "signal_only" and perm.session_gate("ask") == (None, None)
    path.parent.mkdir()
    for text in ("{", "[]", '{"mode": "may_trade"}', '{"mode": "may_trade", "console": "x", "account_key": ""}'):
        path.write_text(text, encoding="utf-8")
        assert perm.view()["mode"] == "signal_only" and perm.session_gate("ask") == (None, None)


@pytest.mark.parametrize("change", [{"trade_mode": "unknown"}, {"server": ""}, {"server": "Other-xChief"},
                                    {"company": "Sarmaye Gozare Bartar", "server": "SarmayeGozareBartar-Real"}])
def test_only_xchief_accounts_are_in_scope(perm, world, change) -> None:
    for mode in ("demo", "real", "contest"):  # safety rule section 1.2 (user 2026-12-19)
        assert scope_error({**DEMO, "trade_mode": mode}) is None
    world.account.update(change)
    with pytest.raises(PermissionRefused):
        _enable(perm, confirmed_type=world.account["trade_mode"], last4="5678")
    assert perm.view()["mode"] == "signal_only"


def test_enable_needs_the_account_the_user_confirmed(perm, world) -> None:
    for bad in ({"confirmed_type": "real"}, {"login_masked": "****0000"}):
        with pytest.raises(PermissionRefused):
            _enable(perm, **bad)
    world.rows[0] = Console(X, "xChief MT5", False)
    with pytest.raises(PermissionRefused):
        _enable(perm)
    assert perm.view()["mode"] == "signal_only"
    world.rows[0] = Console(X, "xChief MT5", True)
    view = _enable(perm)
    assert view["mode"] == "may_trade" and view["account"]["login_masked"] == "****5678" and "k1" not in json.dumps(view)


def test_a_real_account_also_needs_its_last_four_digits(perm, world) -> None:
    world.account["trade_mode"] = "real"
    for last4 in ("", "678", "1234", "*567"):
        with pytest.raises(PermissionRefused):
            _enable(perm, confirmed_type="real", last4=last4)
    assert _enable(perm, confirmed_type="real", last4="5678")["mode"] == "may_trade"


def test_session_question_remember_and_forget(perm, world) -> None:
    _enable(perm)
    permission, question = perm.session_gate("ask")
    assert permission is None and question["available"] is True and question["account"]["trade_mode"] == "demo"
    assert perm.session_gate("no") == (None, None)
    permission, question = perm.session_gate("yes")
    assert question is None and permission["account_key"] == "k1"
    assert perm.session_gate("ask")[1] is not None  # not saved: asked again
    perm.session_gate("yes", remember=True)
    permission, question = perm.session_gate("ask")
    assert permission is not None and question is None and perm.view()["saved"] is True
    perm.set_saved(False)
    assert perm.session_gate("ask")[1]["available"] is True
    perm.session_gate("yes", remember=True)
    perm.disable()
    assert _enable(perm)["saved"] is False  # switching it on again does not revive the saved answer


@pytest.mark.parametrize("answer", ["ask", "yes"])
def test_another_account_switches_the_mode_off(perm, world, answer) -> None:
    _enable(perm)
    perm.session_gate("yes", remember=True)
    world.account.update(account_key="k2", login_masked="****9999")
    permission, question = perm.session_gate(answer)
    assert permission is None and question["available"] is False and question["account"]["login_masked"] == "****9999"
    assert perm.view()["mode"] == "signal_only"


def test_unreadable_console_never_trades_but_keeps_the_mode(perm, world) -> None:
    _enable(perm)
    perm.session_gate("yes", remember=True)
    world.rows[0] = Console(X, "xChief MT5", False)
    permission, question = perm.session_gate("ask")
    assert permission is None and question["available"] is False and perm.view()["mode"] == "may_trade"


def test_stop_pressed_while_the_console_is_read_wins(perm, world) -> None:
    _enable(perm)
    world.on_probe = perm.disable
    permission, question = perm.session_gate("yes", remember=True)
    assert permission is None and question["available"] is False and perm.view()["mode"] == "signal_only"


def test_console_change_switches_off_only_for_another_console(perm) -> None:
    _enable(perm)
    assert perm.console_changed(X) is False and perm.view()["mode"] == "may_trade"
    assert perm.console_changed(Y) is True and perm.view()["mode"] == "signal_only"


# ------------------------------------------------------------------------------------------------- API

class WaitingAdapter:
    """A terminal that "connects" until the test releases it: the live session stays running, without MT5."""

    release: threading.Event

    def connect(self) -> Any:
        self.release.wait(30)
        return SimpleNamespace(state="error", server=None, login_masked=None, trade_mode=None, message="test")

    def shutdown(self) -> None:
        pass


class FakeBridge:
    """Stands in for the real orders of a session."""

    made: ClassVar[list[FakeBridge]] = []
    equity: ClassVar[float] = 500.0
    error: ClassVar[str | None] = None

    def __init__(self, permission: dict[str, Any], **kw: Any) -> None:
        self.permission, self.kw, self.finished = permission, kw, False
        FakeBridge.made.append(self)

    def connect(self) -> float:
        if FakeBridge.error:
            raise TradeError(FakeBridge.error)
        return FakeBridge.equity

    def attach(self, *a: Any) -> None:
        pass

    def finish(self, reason: str) -> bool:
        self.finished = True
        return True

    def view(self) -> dict[str, Any]:
        return {"finished": self.finished}


@pytest.fixture
def ui(tmp_path, make_settings, world):
    data = tmp_path / "data"
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data)})
    release = threading.Event()
    adapter = type("A", (WaitingAdapter,), {"release": release})
    mgr = SessionManager(settings, notifier_factory=lambda: None, echo=io.StringIO(), adapter_factory=adapter,
                         bridge_factory=FakeBridge)
    FakeBridge.made.clear()
    client = TestClient(create_app(settings, mgr, discover_consoles=world.discover, probe_console=world.probe))
    today = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d")
    blocks = store.system_dir(data, "price_blocks") / "blocks"
    blocks.mkdir(parents=True)
    (blocks / "b.csv").write_bytes(blocks_csv([("T1", 3800.0, 3799.0, "blue")], day=today))

    def start(**kw: Any) -> dict[str, Any]:
        r = client.post("/api/session/start", json={"preset": "XAU-Blocks-Live1", "blocks_file": "b.csv", **kw})
        assert r.status_code == 200, r.text
        return r.json()

    def stop() -> None:
        release.set()
        assert mgr.wait(15)
        release.clear()

    yield SimpleNamespace(client=client, mgr=mgr, start=start, stop=stop, world=world)
    release.set()
    mgr.stop(timeout=10)


def _turn_on(ui) -> None:
    assert ui.client.post("/api/settings", json={"trade_console": X}).status_code == 200
    r = ui.client.post("/api/trade/enable", json={"confirmed": True, "trade_mode": "demo", "login_masked": "****5678"})
    assert r.status_code == 200 and r.json()["mode"] == "may_trade" and "k1" not in r.text


def test_signal_only_sessions_start_without_any_question_or_probe(ui) -> None:
    st = ui.start(trade="ask")
    assert st["running"] and st["trade_choice"] is None and st["trade_session"] is None and ui.world.probes == 0


def test_enable_needs_a_console_and_the_confirmation(ui) -> None:
    body = {"confirmed": True, "trade_mode": "demo", "login_masked": "****5678"}
    assert ui.client.post("/api/trade/enable", json=body).status_code == 400  # no trade console chosen
    ui.client.post("/api/settings", json={"trade_console": X})
    assert ui.client.post("/api/trade/enable", json={**body, "confirmed": False}).status_code == 400
    assert ui.client.get("/api/trade").json()["mode"] == "signal_only"
    assert "account_key" not in ui.client.post("/api/consoles/probe", json={"path": X}).json()


def test_session_asks_once_then_runs_with_the_answer(ui) -> None:
    _turn_on(ui)
    asked = ui.start(trade="ask")
    assert asked["running"] is False and asked["trade_choice"]["available"] is True
    st = ui.start(trade="no")
    assert st["running"] and st["trade_session"] is None
    ui.stop()
    st = ui.start(trade="yes", trade_remember=True)
    assert st["running"] and st["trade_session"]["login_masked"] == "****5678" and st["signal_only"] is False
    bridge = FakeBridge.made[-1]
    assert len(FakeBridge.made) == 1 and bridge.permission["account_key"] == "k1" and bridge.kw["max_risk_pct"] > 0
    assert ui.mgr._runner.trader is bridge and ui.mgr._runner.params["initial_balance"] == 500.0  # real equity is less
    ui.stop()
    assert bridge.finished  # nothing stays open after the session
    assert ui.client.get("/api/status").json()["trade_session"] is None  # ended with the session
    assert ui.start(trade="ask")["trade_session"] is not None  # saved: no question
    ui.stop()
    assert ui.client.post("/api/trade/forget").json()["saved"] is False
    assert ui.start(trade="ask")["trade_choice"] is not None
    assert ui.start()["trade_session"] is None  # a caller that says nothing gets signal only


def test_instant_stop_and_console_change_end_the_running_permission(ui) -> None:
    for action in (lambda: ui.client.post("/api/trade/off"),
                   lambda: ui.client.post("/api/settings", json={"trade_console": Y})):
        _turn_on(ui)
        assert ui.start(trade="yes")["trade_session"] is not None
        assert action().status_code == 200
        st = ui.client.get("/api/status").json()
        assert st["running"] is True and st["trade_session"] is None  # goes on as signal only
        assert FakeBridge.made[-1].finished and ui.mgr._runner.trader is None and st["signal_only"] is True
        assert ui.client.get("/api/trade").json()["mode"] == "signal_only"
        ui.stop()


def test_a_session_whose_executor_fails_is_refused(ui, monkeypatch) -> None:
    _turn_on(ui)
    monkeypatch.setattr(FakeBridge, "error", "دکمه Algo Trading خاموش است.")
    r = ui.client.post("/api/session/start", json={"preset": "XAU-Blocks-Live1", "blocks_file": "b.csv", "trade": "yes"})
    assert r.status_code == 400 and "Algo Trading" in r.text
    assert ui.client.get("/api/status").json()["running"] is False


def test_a_bigger_real_account_keeps_the_balance_of_the_settings(ui, monkeypatch) -> None:
    _turn_on(ui)
    monkeypatch.setattr(FakeBridge, "equity", 10_000.0)
    assert ui.start(trade="yes", initial_balance=100)["running"]
    assert ui.mgr._runner.params["initial_balance"] == 100.0


def test_foreign_pages_cannot_switch_trading_on(ui) -> None:
    ui.client.post("/api/settings", json={"trade_console": X})
    r = ui.client.post("/api/trade/enable", headers={"Origin": "http://evil.test"},
                       json={"confirmed": True, "trade_mode": "demo", "login_masked": "****5678"})
    assert r.status_code == 403 and ui.client.get("/api/trade").json()["mode"] == "signal_only"
