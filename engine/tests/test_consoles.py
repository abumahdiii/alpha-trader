"""MT5 console discovery and the read-only account probe (roadmap E3). Fake folders / processes / MT5: nothing here
attaches to a terminal."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from alpha_engine import consoles
from alpha_engine.__main__ import CONSOLE_PROBE_FLAG
from alpha_engine.config import Settings
from alpha_engine.consoles import Console
from alpha_engine.mt5_adapter import Mt5Adapter
from alpha_engine.signals_ui.app import create_app

A, B = r"C:\Program Files\Broker A\terminal64.exe", r"D:\MT5 B\terminal64.exe"


def test_installed_consoles_come_from_program_files_and_origin_files(tmp_path) -> None:
    pf, elsewhere, appdata = tmp_path / "pf", tmp_path / "other" / "کارگزار", tmp_path / "appdata"
    for folder in (pf / "Broker A", elsewhere):
        folder.mkdir(parents=True)
        (folder / "terminal64.exe").write_bytes(b"")
    (pf / "Not MT5").mkdir()
    root = appdata / "MetaQuotes" / "Terminal"
    for name, data in (("id1", str(elsewhere).encode("utf-16")), ("id2", str(tmp_path / "removed").encode("utf-16")),
                       ("id3", b"\xff\xfe\x00"), ("id4", str(pf / "Broker A").encode("utf-8"))):
        (root / name).mkdir(parents=True)
        (root / name / "origin.txt").write_bytes(data)
    found = consoles.installed_terminal_paths({"ProgramFiles": str(pf), "APPDATA": str(appdata)})
    assert {consoles.path_key(p) for p in found} == {consoles.path_key(pf / "Broker A" / "terminal64.exe"),
                                                     consoles.path_key(elsewhere / "terminal64.exe")}
    assert len(consoles.discover(running=[], installed=found)) == 2  # id4 repeats Broker A: one row


@pytest.mark.skipif(sys.platform != "win32", reason="Windows paths")
def test_discover_merges_by_path_and_lists_running_first() -> None:
    rows = consoles.discover(running=[B.upper()], installed=[A, B])
    assert [(c.name, c.running) for c in rows] == [("MT5 B", True), ("Broker A", False)]
    assert consoles.find(A.lower().replace("\\", "/"), rows) == rows[1] and consoles.find(r"C:\x.exe", rows) is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows API")
def test_process_listing_only_returns_terminals() -> None:
    assert all(p.lower().endswith("\\terminal64.exe") for p in consoles.running_terminal_paths())


# ----------------------------------------------------------------------------------------------- probe

class FakeMt5:
    """Only what the probe may use; any other attribute raises."""

    def __init__(self, path: str, *, ok: bool = True, **account: Any) -> None:
        self.calls: list[str] = []
        self.kwargs: dict[str, Any] = {}
        self._ok = ok
        self._term = SimpleNamespace(path=str(Path(path).parent), connected=True, trade_allowed=True)
        self._acc = SimpleNamespace(**{"login": 12345678, "server": "Demo-Srv", "company": "Broker", "trade_mode": 0,
                                       "margin_mode": 2, "trade_allowed": True, "trade_expert": True, "balance": 777.0,
                                       "name": "Secret Person", **account})

    def initialize(self, **kwargs: Any) -> bool:
        self.calls.append("initialize")
        self.kwargs = kwargs
        return self._ok

    def shutdown(self) -> None:
        self.calls.append("shutdown")

    def last_error(self) -> tuple[int, str]:
        return (-6, "no account")

    def version(self) -> tuple[int, int, str]:
        return (5, 1, "x")

    def account_info(self) -> Any:
        return self._acc

    def terminal_info(self) -> Any:
        return self._term


def _read(fake: FakeMt5, path: str = A) -> dict[str, Any]:
    return consoles.read_account(path, Mt5Adapter(Settings(mt5_terminal_path=path), fake, attempts=1))


@pytest.mark.parametrize(("mode", "margin", "want"), [(0, 2, ("demo", "hedge")), (2, 0, ("real", "netting")),
                                                      (9, 9, ("unknown", "unknown"))])
def test_account_is_described_without_secrets(mode: int, margin: int, want: tuple[str, str]) -> None:
    fake = FakeMt5(A, trade_mode=mode, margin_mode=margin)
    got = _read(fake)
    assert got["ok"] and (got["trade_mode"], got["margin_mode"]) == want and got["algo_trading"] is True
    text = json.dumps(got)
    assert got["login_masked"] == "****5678" and "12345678" not in text
    assert "Secret" not in text and "777" not in text
    assert fake.kwargs["path"] == A and not {"login", "password", "server"} & set(fake.kwargs)  # attach only
    assert fake.calls[-1] == "shutdown"


def test_failed_attach_and_a_different_terminal_are_errors() -> None:
    down = _read(FakeMt5(A, ok=False))
    assert down["ok"] is False and down["error_fa"]
    other = FakeMt5(B)
    got = _read(other, A)  # the package answered from another terminal
    assert got["ok"] is False and "login_masked" not in got and other.calls[-1] == "shutdown"


def test_a_closed_console_is_never_started(monkeypatch, capsys) -> None:
    def no_run(*_: Any, **__: Any) -> Any:
        raise AssertionError("must not start a process")

    assert consoles.probe(Console(A, "Broker A", False), run=no_run)["ok"] is False
    # closed between the listing and the child: the child checks again before it attaches
    monkeypatch.setattr(consoles, "running_terminal_paths", lambda: [B])
    monkeypatch.setattr("alpha_engine.mt5_adapter.Mt5Adapter.connect", no_run)
    assert consoles.probe_child(A) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_probe_runs_a_child_and_survives_bad_output() -> None:
    assert consoles.PROBE_FLAG == CONSOLE_PROBE_FLAG
    console, seen = Console(A, "Broker A", True), []

    def child(stdout: bytes):
        def run(argv: list[str], **kwargs: Any) -> Any:
            seen.append((argv, kwargs))
            return SimpleNamespace(stdout=stdout)
        return run

    assert consoles.probe(console, run=child(b'warn\r\n{"ok": true, "trade_mode": "demo"}\r\n'))["trade_mode"] == "demo"
    assert seen[0][0][-2:] == [consoles.PROBE_FLAG, A] and "shell" not in seen[0][1] and seen[0][1]["timeout"] > 0
    for junk in (b"", b"boom", b"[1]"):
        assert consoles.probe(console, run=child(junk))["ok"] is False

    def slow(*_: Any, **__: Any) -> Any:
        raise subprocess.TimeoutExpired("x", 1)

    assert consoles.probe(console, run=slow)["ok"] is False


# ------------------------------------------------------------------------------------------------- API

@pytest.fixture
def ui(tmp_path, make_settings):
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(tmp_path / "data"), "MT5_TERMINAL_PATH": A})
    rows, probed = [Console(A, "Broker A", True), Console(B, "MT5 B", False)], []

    def probe(c: Console) -> dict[str, Any]:
        probed.append(c.path)
        return {"ok": True, "trade_mode": "demo"}

    client = TestClient(create_app(settings, discover_consoles=lambda: list(rows), probe_console=probe))
    return SimpleNamespace(client=client, rows=rows, probed=probed)


def test_listing_never_probes_and_marks_the_one_console(ui) -> None:
    got = ui.client.get("/api/consoles").json()
    # nothing saved and no xChief console: the legacy MT5_TERMINAL_PATH is THE console
    assert [(c["name"], c["running"], c["is_console"]) for c in got["consoles"]] == [
        ("Broker A", True, True), ("MT5 B", False, False)]
    assert got["console"] == "" and got["source"] == "env" and got["effective"]["path"] == A and not ui.probed


def test_console_is_saved_cleared_and_must_exist(ui) -> None:
    save = lambda v: ui.client.post("/api/settings", json={"console": v})  # noqa: E731
    assert save(B).json()["console"] == B
    assert ui.client.post("/api/settings", json={"initial_balance": 300}).json()["console"] == B  # kept
    assert ui.client.get("/api/consoles").json()["consoles"][1]["is_console"] is True
    assert save(r"C:\Windows\System32\cmd.exe").status_code == 400
    assert ui.client.get("/api/settings").json()["console"] == B
    ui.rows.pop()  # uninstalled later: reported, not silently replaced
    got = ui.client.get("/api/consoles").json()
    assert got["console_missing"] is True and got["effective"] is None
    assert save("").json()["console"] == ""


def test_probe_endpoint_only_accepts_discovered_consoles(ui) -> None:
    assert ui.client.post("/api/consoles/probe", json={"path": A}).json()["trade_mode"] == "demo"
    assert ui.client.post("/api/consoles/probe", json={"path": r"C:\evil\terminal64.exe"}).status_code == 400
    assert ui.client.post("/api/consoles/probe", json={"path": A}, headers={"Origin": "http://evil.test"}).status_code == 403
    assert ui.probed == [A]


def test_page_has_the_consoles_panel(ui) -> None:
    html = ui.client.get("/").text
    assert 'id="conList"' in html and "بررسی حساب" in html and "همین یک کنسول" in html and 'id="tradeMode"' in html
    assert "tmLast" not in html and "console_closed" in html and "/api/consoles/launch" in html


# ------------------------------------------------------------------------------------- the one console

X = r"C:\Program Files\xChief MT5 Terminal\terminal64.exe"


def test_pick_console_prefers_the_setting_then_xchief_then_the_env_path() -> None:
    rows = [Console(A, "Broker A", True), Console(X, "xChief MT5 Terminal", False), Console(B, "MT5 B", False)]
    assert consoles.pick_console(B, rows, A) == {"console": rows[2], "source": "setting", "missing": False}
    assert consoles.pick_console(r"D:\gone\terminal64.exe", rows, A)["missing"] is True
    assert consoles.pick_console("", rows, A) == {"console": rows[1], "source": "xchief", "missing": False}
    assert consoles.pick_console("", rows[::2], A)["source"] == "env"
    assert consoles.pick_console("", rows[2:], A) == {"console": None, "source": None, "missing": False}  # A not here


def test_console_settings_never_hand_the_env_login_to_another_console(make_settings) -> None:
    settings = make_settings("", environ={"MT5_TERMINAL_PATH": A, "MT5_LOGIN": "12345678", "MT5_PASSWORD": "pw",
                                          "MT5_SERVER": "Srv"})
    assert consoles.console_settings(settings, None) is settings
    assert consoles.console_settings(settings, A.upper()) is settings  # same console: its own .env login
    other = consoles.console_settings(settings, X)
    assert other.mt5_terminal_path == X and other.mt5_login is None and other.mt5_password is None
    assert other.mt5_server is None and other.data_dir == settings.data_dir


def test_describe_account_of_a_terminal_that_is_still_starting() -> None:
    got = _read(FakeMt5(A, login=0))
    assert got["ok"] is False and "لاگین" in got["error_fa"]


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def sleep(self, s: float) -> None:
        self.t += s

    def now(self) -> float:
        return self.t


def _launcher(rows: list[Console], *, running: Any, probe: Any, popen: Any, clock: Clock) -> Any:
    listing = running if callable(running) else (lambda: list(running))
    return consoles.ConsoleLauncher(discover=lambda: list(rows), probe=probe, running=listing, popen=popen,
                                    sleep=clock.sleep, monotonic=clock.now, run_timeout=30, login_timeout=60, poll=5)


def test_launcher_opens_only_the_discovered_terminal_and_waits_for_the_login() -> None:
    clock, started, reads = Clock(), [], []

    def popen(argv: list[str], **kw: Any) -> Any:
        started.append((argv, kw))
        return SimpleNamespace()

    def running() -> list[str]:  # the process shows up 10 s after the start
        return [X] if started and clock.t >= 10 else []

    def probe(c: Console) -> dict[str, Any]:
        reads.append(clock.t)
        if clock.t < 25:  # running, but not yet connected to its server
            return {"ok": True, "connected": False, "login_masked": "****5678"}
        return {"ok": True, "connected": True, "login_masked": "****5678", "account_key": "secret", "server": "S"}

    launcher = _launcher([Console(X, "xChief MT5 Terminal", False)], running=running, probe=probe, popen=popen,
                         clock=clock)
    got = launcher.launch(X.lower())
    assert got["ok"] and got["started"] and got["console"]["path"] == X and "account_key" not in got["account"]
    (argv, kw), = started
    assert argv == [X] and "shell" not in kw and kw["cwd"].endswith("xChief MT5 Terminal") and kw["close_fds"]
    assert reads[0] >= 10 and len(reads) > 1  # read only once the process runs, again until logged in


def test_launcher_refuses_unknown_paths_and_reports_timeouts() -> None:
    clock = Clock()

    def never(*_: Any, **__: Any) -> Any:
        raise AssertionError("must not start a program")

    rows = [Console(X, "xChief MT5 Terminal", False)]
    for path in ("", r"C:\Windows\System32\cmd.exe", r"C:\Program Files\xChief MT5 Terminal\other.exe"):
        assert _launcher(rows, running=[], probe=never, popen=never, clock=clock).launch(path)["ok"] is False
    assert _launcher([Console(r"C:\x\evil.exe", "x", False)], running=[], probe=never, popen=never,
                     clock=clock).launch(r"C:\x\evil.exe")["ok"] is False  # only terminal64.exe
    slow = _launcher(rows, running=[], probe=never, popen=lambda *a, **k: None, clock=clock).launch(X)
    assert slow["ok"] is False and "باز نشد" in slow["error_fa"]
    clock.t = 0.0
    stuck = _launcher(rows, running=[X], probe=lambda c: {"ok": False, "error_fa": "هنوز حسابی لاگین نیست."},
                      popen=never, clock=clock).launch(X)  # already running: not started again
    assert stuck["ok"] is False and stuck["started"] is False and "لاگین" in stuck["error_fa"]

    def broken(*_: Any, **__: Any) -> Any:
        raise OSError("access denied")

    assert "اجرا نشد" in _launcher(rows, running=[], probe=never, popen=broken, clock=clock).launch(X)["error_fa"]
