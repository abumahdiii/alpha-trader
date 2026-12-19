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


def test_listing_never_probes_and_marks_the_data_console(ui) -> None:
    got = ui.client.get("/api/consoles").json()
    assert [(c["name"], c["running"], c["is_data"], c["is_trade"]) for c in got["consoles"]] == [
        ("Broker A", True, True, False), ("MT5 B", False, False, False)]
    assert got["trade_console"] == "" and not ui.probed


def test_trade_console_is_saved_cleared_and_must_exist(ui) -> None:
    save = lambda v: ui.client.post("/api/settings", json={"trade_console": v})  # noqa: E731
    assert save(B).json()["trade_console"] == B
    assert ui.client.post("/api/settings", json={"initial_balance": 300}).json()["trade_console"] == B  # kept
    assert ui.client.get("/api/consoles").json()["consoles"][1]["is_trade"] is True
    assert save(r"C:\Windows\System32\cmd.exe").status_code == 400
    assert ui.client.get("/api/settings").json()["trade_console"] == B
    ui.rows.pop()  # uninstalled later: reported, not silently replaced
    assert ui.client.get("/api/consoles").json()["trade_console_missing"] is True
    assert save("").json()["trade_console"] == ""


def test_probe_endpoint_only_accepts_discovered_consoles(ui) -> None:
    assert ui.client.post("/api/consoles/probe", json={"path": A}).json()["trade_mode"] == "demo"
    assert ui.client.post("/api/consoles/probe", json={"path": r"C:\evil\terminal64.exe"}).status_code == 400
    assert ui.client.post("/api/consoles/probe", json={"path": A}, headers={"Origin": "http://evil.test"}).status_code == 403
    assert ui.probed == [A]


def test_page_has_the_consoles_panel(ui) -> None:
    html = ui.client.get("/").text
    assert 'id="conList"' in html and "بررسی حساب" in html and "برنامه هیچ سفارشی نمی‌فرستد" in html and 'id="tradeMode"' in html
