"""Bars for the backtest days (user 2026-12-24): range fill that never drops cached bars, the console's own server,
missing days, the background child, and the page's routes. A fake MT5 only."""

from __future__ import annotations

import datetime as dt
import io
import json
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from alpha_engine import fetch_bars
from alpha_engine.consoles import Console
from alpha_engine.data.cache import OhlcvCache
from alpha_engine.data.schema import Timeframe
from alpha_engine.data.servers import register_server
from alpha_engine.data.timezone import OffsetError, OffsetModel
from alpha_engine.fetch_bars import BarsFetcher, FetchError, fetch
from alpha_engine.market_data import MarketDataService
from alpha_engine.mt5_adapter import Mt5Adapter
from alpha_engine.signals_ui.app import create_app
from alpha_engine.signals_ui.worker import SessionManager
from fixtures.fake_mt5 import FakeMt5
from fixtures.synthetic_ohlcv import MT5_RATES_DTYPE, symbol_info_dict

NOW = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc)
XC = "xChief-Demo"
PATH = r"C:\MT5 xChief\terminal64.exe"
TFS = (Timeframe.M1, Timeframe.M15)


def raw_bars(tf: Timeframe, start: str, end: str) -> np.ndarray:
    """Weekday bars; server time = UTC."""
    t = pd.date_range(start, end, freq=tf.delta, tz="UTC", inclusive="left")
    t = t[t.weekday < 5]
    out = np.zeros(len(t), dtype=MT5_RATES_DTYPE)
    out["time"] = (t - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(seconds=1)
    out["open"] = out["close"] = 3700.0
    out["high"], out["low"], out["tick_volume"], out["spread"] = 3701.0, 3699.0, 10, 20
    return out


class Terminal(FakeMt5):
    def __init__(self, *, start: str = "2026-12-01", server: str = XC, folder: str = r"C:\MT5 xChief",
                 hidden: int = 0) -> None:
        super().__init__(account_server=server)
        self.symbols["XAUUSD"] = symbol_info_dict("XAUUSD.x") | {"name": "XAUUSD"}
        for tf in TFS:
            self.rates[("XAUUSD", tf)] = raw_bars(tf, start, "2026-12-24")
        self.folder, self.hidden = folder, hidden  # hidden: first requests before the terminal has downloaded

    def terminal_info(self) -> Any:
        return SimpleNamespace(path=self.folder, connected=True)

    def symbols_get(self, *_: Any, **__: Any) -> Any:
        return [SimpleNamespace(name=n) for n in self.symbols]

    def copy_rates_range(self, *args: Any) -> Any:
        if self.hidden:
            self.hidden -= 1
            return np.zeros(0, dtype=MT5_RATES_DTYPE)
        return super().copy_rates_range(*args)


@pytest.fixture
def settings(tmp_path, make_settings):
    s = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(tmp_path / "data")})
    register_server(s.data_dir, XC)
    cfg = OhlcvCache(s.data_dir, server=XC).root / "server.json"
    cfg.write_text(json.dumps({"server": XC, "offset_hours": 0, "symbols": {}}), encoding="utf-8")
    return s


def run_fetch(settings, term: Terminal, start: str, end: str, **kw: Any) -> dict[str, Any]:
    adapter = Mt5Adapter(settings, term, clock=lambda: NOW, sleep=lambda _: None, attempts=1)
    return fetch(settings, adapter, path=PATH, symbol="XAUUSD.x", timeframes=TFS, start=dt.date.fromisoformat(start),
                 end=dt.date.fromisoformat(end), sleep=lambda _: None, **kw)


def days_of(settings, tf: Timeframe = Timeframe.M1) -> list[str]:
    frame, _ = OhlcvCache(settings.data_dir, server=XC).read("XAUUSD", tf)
    return sorted({d.isoformat() for d in frame["time"].dt.date})


# ------------------------------------------------------------------------------------------------- fetch

def test_fetch_writes_the_consoles_own_server_cache_only(settings) -> None:
    term, steps = Terminal(), []
    out = run_fetch(settings, term, "2026-12-07", "2026-12-11", want_server=XC, emit=steps.append)
    assert out["ok"] and out["server"] == XC and out["symbol"] == "XAUUSD" and out["days"] == 5
    assert out["missing"] == {"M1": [], "M15": []}
    assert days_of(settings) == days_of(settings, Timeframe.M15) == [f"2026-12-{d:02d}" for d in range(7, 12)]
    assert not (OhlcvCache(settings.data_dir).ohlcv_dir).exists()  # the SGB cache is untouched
    assert [s["timeframe"] for s in steps] == ["M1", "M15"]
    assert not term.initialized  # disconnected at the end
    assert "12345678" not in json.dumps(out)


def test_older_range_joins_the_cached_days_without_a_hole_and_keeps_bars_the_broker_lost(settings) -> None:
    run_fetch(settings, Terminal(), "2026-12-14", "2026-12-15")
    short = Terminal(start="2026-12-15")  # the terminal no longer has 2026-12-14
    assert run_fetch(settings, short, "2026-12-15", "2026-12-16")["ok"]
    assert days_of(settings) == ["2026-12-14", "2026-12-15", "2026-12-16"]
    assert run_fetch(settings, Terminal(), "2026-12-08", "2026-12-09")["ok"]
    assert days_of(settings) == [f"2026-12-{d:02d}" for d in (8, 9, 10, 11, 14, 15, 16)]


def test_days_the_broker_lacks_are_reported_after_retries_and_a_late_download_is_picked_up(settings) -> None:
    out = run_fetch(settings, Terminal(start="2026-12-09"), "2026-12-07", "2026-12-10")
    assert out["ok"] and out["missing"]["M1"] == ["2026-12-07", "2026-12-08"] and out["first"]["M1"] == "2026-12-09"
    out = run_fetch(settings, Terminal(hidden=1), "2026-12-01", "2026-12-02")  # empty answer first
    assert out["missing"] == {"M1": [], "M15": []}


def test_fetch_refuses_another_broker_another_console_and_no_login(settings) -> None:
    out = run_fetch(settings, Terminal(), "2026-12-07", "2026-12-07", want_server="SarmayeGozareBartar-Real")
    assert not out["ok"] and XC in out["error_fa"] and "SarmayeGozareBartar-Real" in out["error_fa"]
    out = run_fetch(settings, Terminal(folder=r"C:\Other"), "2026-12-07", "2026-12-07")
    assert not out["ok"] and "کنسول دیگری" in out["error_fa"]
    term = Terminal()
    term.account_available = False
    assert not run_fetch(settings, term, "2026-12-07", "2026-12-07")["ok"]
    assert OhlcvCache(settings.data_dir, server=XC).list_series() == []


def test_fill_range_refuses_a_cache_with_another_server_clock(settings) -> None:
    run_fetch(settings, Terminal(), "2026-12-14", "2026-12-14")
    cache = OhlcvCache(settings.data_dir, server=XC)
    frame, meta = cache.read("XAUUSD", Timeframe.M1)
    cache.write("XAUUSD", Timeframe.M1, frame, meta.model_copy(update={"offset_model": OffsetModel.fixed(2).label}))
    adapter = Mt5Adapter(settings, Terminal(), clock=lambda: NOW, attempts=1)
    adapter.connect()
    service = MarketDataService.create(settings, adapter, server=XC, clock=lambda: NOW)
    with pytest.raises(OffsetError):
        service.fill_range("XAUUSD", "M1", NOW - dt.timedelta(days=3), NOW)
    assert len(cache.read("XAUUSD", Timeframe.M1)[0]) == len(frame)
    assert not run_fetch(settings, Terminal(), "2026-12-10", "2026-12-10")["ok"]


# -------------------------------------------------------------------------------------------- the background

class Child:
    def __init__(self, lines: list[Any]) -> None:
        self.stdout = io.BytesIO(b"".join((x if isinstance(x, bytes) else json.dumps(x).encode()) + b"\n" for x in lines))
        self.killed = False

    def wait(self) -> int:
        return 0

    def kill(self) -> None:
        self.killed = True


OK = {"ok": True, "server": XC, "symbol": "XAUUSD", "series": [{"timeframe": "M1", "added": 5, "failed_chunks": 0}],
      "missing": {"M1": []}, "first": {"M1": "2026-12-07"}, "days": 1}
CONSOLE = Console(PATH, "xChief MT5 Terminal", True)


def start(f: BarsFetcher, a: str = "2026-12-07", b: str = "2026-12-07", **kw: Any) -> dict[str, Any]:
    return f.start(CONSOLE, symbol="XAUUSD.x", timeframes=TFS, start=dt.date.fromisoformat(a),
                   end=dt.date.fromisoformat(b), **kw)


def test_fetcher_runs_the_child_and_reports_result_or_error(tmp_path) -> None:
    seen: list[list[str]] = []
    lines: list[Any] = [b"noise", {"event": "step", "timeframe": "M1", "done": 0, "total": 2}, OK]

    def popen(argv: list[str], **_: Any) -> Child:
        seen.append(argv)
        return Child(lines)

    f = BarsFetcher(tmp_path, popen=popen)
    start(f, server=XC)
    assert f.wait()
    job = f.status()["job"]
    assert job["state"] == "done" and job["result"]["server"] == XC and job["step"]["timeframe"] == "M1"
    assert seen[0][-3:-1] == [fetch_bars.FETCH_FLAG, PATH]
    assert json.loads(seen[0][-1]) == {"data_dir": str(tmp_path.resolve()), "symbol": "XAUUSD.x", "server": XC,
                                       "timeframes": ["M1", "M15"], "start": "2026-12-07", "end": "2026-12-07"}
    for lines in ([{"ok": False, "error_fa": "x"}], []):
        start(f)
        assert f.wait() and f.status()["job"]["state"] == "error" and f.status()["job"]["error_fa"]


@pytest.mark.parametrize(("a", "b"), [("2026-12-08", "2026-12-07"), ("2999-01-01", "2999-01-02"),
                                      ("2026-12-05", "2026-12-06"), ("2020-01-01", "2026-12-07")])
def test_fetcher_refuses_bad_ranges(tmp_path, a, b) -> None:
    with pytest.raises(FetchError):
        start(BarsFetcher(tmp_path, popen=lambda *_, **__: pytest.fail("no child")), a, b)


def test_child_refuses_a_closed_console(monkeypatch, capsys) -> None:
    monkeypatch.setattr("alpha_engine.consoles.running_terminal_paths", lambda: [])
    assert fetch_bars.fetch_child(PATH, "{}") == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


# ------------------------------------------------------------------------------------------------ routes

@pytest.fixture
def page(settings):
    state = SimpleNamespace(running=True, seen=[])

    def popen(argv: list[str], **_: Any) -> Child:
        state.seen.append(json.loads(argv[-1]))
        return Child([OK])

    mgr = SessionManager(settings, echo=io.StringIO())
    fetcher = BarsFetcher(settings.data_dir, popen=popen)
    client = TestClient(create_app(settings, mgr, fetcher=fetcher, discover_consoles=lambda: [
        Console(PATH, "xChief MT5 Terminal", state.running)]))
    yield SimpleNamespace(client=client, state=state, fetcher=fetcher, settings=settings)
    fetcher.wait()
    mgr.stop(timeout=5)


def test_page_fetches_from_the_selected_console(page) -> None:
    r = page.client.post("/api/backtests/data", json={"from_date": "2026-12-07", "to_date": "2026-12-08", "server": XC})
    assert r.status_code == 200, r.text
    assert page.fetcher.wait()
    assert page.client.get("/api/backtests/data").json()["job"]["state"] == "done"
    assert page.state.seen[0]["server"] == XC and page.state.seen[0]["end"] == "2026-12-08"
    assert page.client.post("/api/backtests/data", json={"from_date": "x"}).status_code == 400


def test_page_reports_a_closed_console_and_starts_nothing(page) -> None:
    page.state.running = False
    r = page.client.post("/api/backtests/data", json={"from_date": "2026-12-07"}).json()
    assert r["console_closed"]["path"] == PATH and not r["running"] and page.state.seen == []


def test_coverage_lists_days_without_bars_or_blocks_per_server(page) -> None:
    run_fetch(page.settings, Terminal(), "2026-12-07", "2026-12-08")
    folder = page.settings.data_dir / "systems" / "price_blocks" / "blocks"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "blocks_2026-12-07_channel.csv").write_text("x", encoding="utf-8")
    q = "/api/backtests/coverage?from=2026-12-04&to=2026-12-08"
    c = page.client.get(q).json()
    assert c["server"] == XC and c["days"] == 3 and c["first_bar"] == "2026-12-07"
    assert c["missing_bars"] == ["2026-12-04"] and c["missing_blocks"] == ["2026-12-04", "2026-12-08"]
    other = page.client.get(q + "&server=Other-Server").json()
    assert len(other["missing_bars"]) == 3
    assert page.client.get("/api/backtests/coverage?from=2026-12-08&to=2026-12-04").status_code == 400
    s = page.client.get("/api/backtests/servers").json()
    assert s["default"] == XC and {"server": XC, "ready": True} in s["servers"]
