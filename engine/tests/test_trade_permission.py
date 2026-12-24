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
        "margin_mode": "hedge", "algo_trading": True, "account_key": "k1", "connected": True}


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


@pytest.mark.parametrize("change", [{}, {"server": ""}, {"server": "Other-Broker"},
                                    {"company": "Sarmaye Gozare Bartar", "server": "SarmayeGozareBartar-Real"}])
@pytest.mark.parametrize("mode", ["demo", "real", "contest"])
def test_any_broker_and_account_type_may_be_allowed(perm, world, change, mode) -> None:
    # safety rule section 1.3 (user 2026-12-23): no broker check, no last-4-digits confirmation
    world.account.update(change, trade_mode=mode)
    assert scope_error(world.account) is None
    view = _enable(perm, confirmed_type=mode)
    assert view["mode"] == "may_trade" and view["account"]["trade_mode"] == mode


def test_only_an_unknown_account_type_is_refused(perm, world) -> None:
    world.account["trade_mode"] = "unknown"
    assert scope_error(world.account)
    with pytest.raises(PermissionRefused, match="معلوم نیست"):
        _enable(perm, confirmed_type="unknown")
    assert perm.view()["mode"] == "signal_only"


@pytest.mark.parametrize("change", [{"connected": False}, {"login_masked": None}, {"ok": False, "error_fa": "x"}])
def test_enable_needs_a_logged_in_and_connected_console(perm, world, change) -> None:
    world.account.update(change)
    with pytest.raises(PermissionRefused):
        _enable(perm)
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


def test_session_question_remember_and_forget(perm, world) -> None:
    _enable(perm, save=False)  # the user unticked "save": every session asks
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
    assert _enable(perm, save=False)["saved"] is False  # switching it on again does not revive the saved answer
    assert _enable(perm)["saved"] is True  # default: one initial permission is saved for the later sessions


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


class FakeLauncher:
    """Opens a closed console of the fake PC (no process is ever started)."""

    def __init__(self, world: World) -> None:
        self.world, self.calls = world, []

    def launch(self, path: str) -> dict[str, Any]:
        self.calls.append(path)
        self.world.rows = [Console(c.path, c.name, True) if c.path == path else c for c in self.world.rows]
        return {"ok": True, "started": True, "console": {"path": path, "name": "x"}, "account": {}}


@pytest.fixture
def ui(tmp_path, make_settings, world):
    data = tmp_path / "data"
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data)})
    release = threading.Event()
    adapter = type("A", (WaitingAdapter,), {"release": release})
    launcher = FakeLauncher(world)
    env = SimpleNamespace(world=world, launcher=launcher, data=data)

    def boot() -> None:
        """(Re)start the program: new manager, new app, new permission object over the same data folder."""
        env.mgr = SessionManager(settings, notifier_factory=lambda: None, echo=io.StringIO(), adapter_factory=adapter,
                                 bridge_factory=FakeBridge)
        env.client = TestClient(create_app(settings, env.mgr, discover_consoles=world.discover,
                                           probe_console=world.probe, launcher=launcher))

    def restart() -> None:
        env.mgr.stop(timeout=10)
        boot()

    boot()
    FakeBridge.made.clear()
    today = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d")
    blocks = store.system_dir(data, "price_blocks") / "blocks"
    blocks.mkdir(parents=True)
    (blocks / "b.csv").write_bytes(blocks_csv([("T1", 3800.0, 3799.0, "blue")], day=today))

    def start(**kw: Any) -> dict[str, Any]:
        r = env.client.post("/api/session/start", json={"preset": "XAU-Blocks-Live1", "blocks_file": "b.csv", **kw})
        assert r.status_code == 200, r.text
        return r.json()

    def stop() -> None:
        release.set()
        assert env.mgr.wait(15)
        release.clear()

    env.start, env.stop, env.restart = start, stop, restart
    yield env
    release.set()
    env.mgr.stop(timeout=10)


def _turn_on(ui, **extra: Any) -> None:
    assert ui.client.post("/api/settings", json={"console": X}).status_code == 200
    r = ui.client.post("/api/trade/enable", json={"confirmed": True, "trade_mode": "demo", "login_masked": "****5678",
                                                  **extra})
    assert r.status_code == 200 and r.json()["mode"] == "may_trade" and "k1" not in r.text


def test_signal_only_sessions_start_without_any_question_or_probe(ui) -> None:
    st = ui.start(trade="ask")
    assert st["running"] and st["trade_choice"] is None and st["trade_session"] is None and ui.world.probes == 0


def test_enable_needs_a_console_and_the_confirmation(ui) -> None:
    body = {"confirmed": True, "trade_mode": "demo", "login_masked": "****5678"}
    ui.world.rows = [Console(Y, "Other", True)]  # no xChief console and no MT5_TERMINAL_PATH: no console at all
    assert ui.client.post("/api/trade/enable", json=body).status_code == 400
    ui.client.post("/api/settings", json={"console": Y})
    assert ui.client.post("/api/trade/enable", json={**body, "confirmed": False}).status_code == 400
    assert ui.client.get("/api/trade").json()["mode"] == "signal_only"
    assert "account_key" not in ui.client.post("/api/consoles/probe", json={"path": Y}).json()


def test_the_default_xchief_console_is_pinned_when_trading_is_allowed(ui) -> None:
    assert ui.client.get("/api/consoles").json()["effective"]["path"] == X  # default: the xChief console
    r = ui.client.post("/api/trade/enable", json={"confirmed": True, "trade_mode": "demo", "login_masked": "****5678"})
    assert r.status_code == 200 and r.json()["console"] == X
    assert ui.client.get("/api/settings").json()["console"] == X  # a later default can never move the permission


def test_session_asks_once_then_runs_with_the_answer(ui) -> None:
    _turn_on(ui, save=False)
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
                   lambda: ui.client.post("/api/settings", json={"console": Y})):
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
    ui.client.post("/api/settings", json={"console": X})
    r = ui.client.post("/api/trade/enable", headers={"Origin": "http://evil.test"},
                       json={"confirmed": True, "trade_mode": "demo", "login_masked": "****5678"})
    assert r.status_code == 403 and ui.client.get("/api/trade").json()["mode"] == "signal_only"


# ------------------------------------------------------------------------- restart (P1, user 2026-12-23)
# Root cause of "the permission is gone after a restart": a restart usually comes with a terminal that is still
# starting. Its first account read is not settled (not yet connected; the type may read as the default "demo"), and
# the old gate took that for "another account" and switched "may trade" and the saved answer off FOR GOOD.

def _saved_contest(perm: TradePermission, world: World) -> None:
    world.account["trade_mode"] = "contest"
    _enable(perm, confirmed_type="contest")
    assert perm.session_gate("yes", remember=True)[0] is not None


def test_mode_and_saved_answer_survive_a_restart(perm, world, tmp_path) -> None:
    _saved_contest(perm, world)
    again = TradePermission(tmp_path / "live" / "trade_permission.json", discover=world.discover, probe=world.probe)
    assert again.view()["mode"] == "may_trade" and again.view()["saved"] is True
    permission, question = again.session_gate("ask")
    assert question is None and permission["account_key"] == "k1"


@pytest.mark.parametrize("starting", [
    {"connected": False, "trade_mode": "demo"},  # not yet authorized: the type reads as the default
    {"connected": False, "account_key": "k0", "login_masked": "****0000"},  # no settled account yet
    {"ok": False, "error_fa": "هنوز حسابی در این کنسول لاگین نیست."},
])
def test_a_console_that_is_still_starting_never_switches_the_mode_off(perm, world, tmp_path, starting) -> None:
    _saved_contest(perm, world)
    settled_account = dict(world.account)
    world.account.update(starting)
    again = TradePermission(tmp_path / "live" / "trade_permission.json", discover=world.discover, probe=world.probe)
    permission, question = again.session_gate("ask")
    assert permission is None and question["available"] is False and question["reason_fa"]
    assert again.view()["mode"] == "may_trade" and again.view()["saved"] is True  # kept
    world.account = settled_account  # logged in now: trades again without a question
    permission, question = again.session_gate("ask")
    assert question is None and permission["account"]["trade_mode"] == "contest"


def test_a_closed_console_after_the_restart_keeps_the_permission(perm, world, tmp_path) -> None:
    _saved_contest(perm, world)
    world.rows[0] = Console(X, "xChief MT5", False)
    again = TradePermission(tmp_path / "live" / "trade_permission.json", discover=world.discover, probe=world.probe)
    assert again.session_gate("ask")[1]["available"] is False and again.view()["saved"] is True


def test_a_settled_other_account_still_switches_it_off_after_a_restart(perm, world, tmp_path) -> None:
    _saved_contest(perm, world)
    world.account.update(account_key="k2", login_masked="****9999")
    again = TradePermission(tmp_path / "live" / "trade_permission.json", discover=world.discover, probe=world.probe)
    assert again.session_gate("ask")[0] is None and again.view()["mode"] == "signal_only"


def test_a_briefly_locked_file_is_not_taken_for_signal_only(perm, world, monkeypatch) -> None:
    _enable(perm)
    real, fails = type(perm._path).read_text, {"n": 2}

    def locked(self: Any, *a: Any, **kw: Any) -> str:
        if self.name == "trade_permission.json" and fails["n"]:
            fails["n"] -= 1
            raise PermissionError("locked by another process")
        return real(self, *a, **kw)

    monkeypatch.setattr(type(perm._path), "read_text", locked)
    monkeypatch.setattr(tp, "READ_RETRY_S", 0.0)
    assert perm.view()["mode"] == "may_trade" and fails["n"] == 0


def test_the_api_keeps_trading_allowed_across_a_restart_and_settings_saves(ui) -> None:
    _turn_on(ui)
    assert ui.start(trade="yes", trade_remember=True)["trade_session"] is not None
    ui.stop()
    ui.restart()  # the program was closed and opened again
    full = ui.client.get("/api/settings").json()
    assert full["console"] == X
    for body in ({"initial_balance": 300}, {"console": X}, {"console": ""}, {"display_tz": "UTC"}):
        assert ui.client.post("/api/settings", json=body).status_code == 200  # "" = default = the same xChief console
        view = ui.client.get("/api/trade").json()
        assert view["mode"] == "may_trade" and view["saved"] is True, body
    st = ui.start(trade="ask")  # saved: no question, trades at once
    assert st["trade_choice"] is None and st["trade_session"]["login_masked"] == "****5678"
    assert st["console"] == X and ui.mgr._console == X  # prices from the same console as the orders
    ui.stop()
    ui.restart()
    assert ui.client.post("/api/settings", json={"console": Y}).status_code == 200  # the console really changed
    assert ui.client.get("/api/trade").json()["mode"] == "signal_only"


def test_a_settings_file_that_cannot_be_read_is_never_overwritten(ui, monkeypatch) -> None:
    _turn_on(ui)
    path = store.ui_settings_path(ui.data, "price_blocks")
    before = path.read_bytes()

    def locked(*_: Any, **__: Any) -> str:
        raise PermissionError("locked")

    monkeypatch.setattr(store, "_read_retry", locked)
    r = ui.client.post("/api/settings", json={"initial_balance": 300})
    assert r.status_code == 400 and path.read_bytes() == before  # the console setting is not replaced by defaults


def test_old_trade_console_setting_becomes_the_console(ui) -> None:
    path = store.ui_settings_path(ui.data, "price_blocks")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"trade_console": Y, "initial_balance": 500}), encoding="utf-8")
    assert ui.client.get("/api/settings").json()["console"] == Y
    assert ui.client.get("/api/consoles").json()["effective"]["path"] == Y


# ----------------------------------------------------------------------- closed console at session start

def test_a_closed_console_is_opened_only_after_the_users_yes(ui) -> None:
    ui.world.rows[0] = Console(X, "xChief MT5", False)
    asked = ui.start()
    assert asked["running"] is False and asked["console_closed"]["path"] == X and "باز نیست" in asked["console_closed"][
        "message_fa"] and ui.launcher.calls == []
    st = ui.start(open_console=True)
    assert ui.launcher.calls == [X] and st["running"] and st["console"] == X


def test_a_failed_launch_is_a_clear_refusal(ui, monkeypatch) -> None:
    ui.world.rows[0] = Console(X, "xChief MT5", False)
    monkeypatch.setattr(ui.launcher, "launch", lambda path: {"ok": False, "error_fa": "کنسول در زمان مجاز باز نشد."})
    r = ui.client.post("/api/session/start", json={"preset": "XAU-Blocks-Live1", "blocks_file": "b.csv",
                                                   "open_console": True})
    assert r.status_code == 400 and "زمان مجاز" in r.text and ui.client.get("/api/status").json()["running"] is False


def test_a_missing_saved_console_is_reported_not_replaced(ui) -> None:
    ui.client.post("/api/settings", json={"console": Y})
    ui.world.rows.pop()
    r = ui.client.post("/api/session/start", json={"preset": "XAU-Blocks-Live1", "blocks_file": "b.csv"})
    assert r.status_code == 400 and "پیدا نشد" in r.text
    assert ui.client.get("/api/consoles").json()["console_missing"] is True


def test_foreign_pages_cannot_open_a_console(ui) -> None:
    assert ui.client.post("/api/consoles/launch", json={"path": X}).json()["ok"] is True
    r = ui.client.post("/api/consoles/launch", json={"path": r"C:\Windows\System32\cmd.exe"},
                       headers={"Origin": "http://evil.test"})
    assert r.status_code == 403 and ui.launcher.calls == [X]
