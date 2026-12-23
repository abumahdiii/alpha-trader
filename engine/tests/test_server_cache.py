"""Market-data cache per broker server (one console, safety rule section 1.3): the legacy SGB cache is only mapped,
every other server has its own folder, offset and symbol names; backtests record whose prices they replayed.
Fake adapters and seeded caches only: nothing here talks to a terminal."""

from __future__ import annotations

import datetime as dt
import io
import json
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from alpha_engine.data import servers
from alpha_engine.data.cache import CacheMeta, OhlcvCache
from alpha_engine.data.schema import Timeframe
from alpha_engine.data.symbols import SymbolSpec
from alpha_engine.market_data import MarketDataService
from alpha_engine.signals_ui import backtests as bt
from alpha_engine.signals_ui import store
from alpha_engine.signals_ui.app import create_app
from alpha_engine.signals_ui.backtest_jobs import BacktestManager
from alpha_engine.signals_ui.worker import SessionManager
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.tools.live_system import connect_live_feed
from fixtures.system_bars import DAY, grid_blocks, random_walk_frames

SYSTEM = PriceBlocksSystem()
XC = "xChief-Demo"
SGB = servers.LEGACY_SERVER


def _seed(data_dir, server: str | None, symbol: str, shift: float = 0.0) -> None:
    cache = OhlcvCache(data_dir, server=server)
    for tf, frame in random_walk_frames(seed=7, start=f"{DAY} 00:00", minutes=24 * 60, vol=0.9).items():
        frame = frame.copy()
        for col in ("open", "high", "low", "close"):
            frame[col] = frame[col] + shift
        cache.write(symbol, tf, frame, CacheMeta(symbol=symbol, timeframe=tf.value, source="seed",
                                                 fetched_at_utc="2026-12-08T00:00:00Z"))


# ------------------------------------------------------------------------------------------------ layout

def test_legacy_cache_is_the_sgb_servers_and_other_servers_get_their_own_folder(tmp_path) -> None:
    assert servers.server_slug("xChief-Demo") == "xchief-demo" and servers.server_slug(None) == ""
    assert OhlcvCache(tmp_path).root == OhlcvCache(tmp_path, server=SGB).root == tmp_path / "cache"
    assert OhlcvCache(tmp_path, server=XC).root == tmp_path / "cache" / "servers" / "xchief-demo"
    assert OhlcvCache(tmp_path, server=XC).offset_fit_path.parent.name == "xchief-demo"  # own server clock


def test_another_servers_data_never_touches_the_legacy_files(tmp_path) -> None:
    _seed(tmp_path, None, "XAUUSD.x")
    legacy = sorted((tmp_path / "cache" / "ohlcv").iterdir())
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in legacy}
    servers.remember_symbol(tmp_path, XC, "XAUUSD.x", "XAUUSD")
    _seed(tmp_path, XC, "XAUUSD", shift=0.4)
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted((tmp_path / "cache" / "ohlcv").iterdir())} \
        == before
    assert not (tmp_path / "cache" / servers.SERVER_FILE).exists()  # nothing is added to the legacy folder
    assert [s["server"] for s in servers.known_servers(tmp_path)] == [SGB, XC]


def test_symbol_names_are_mapped_per_server_and_user_edits_win(tmp_path) -> None:
    assert servers.broker_symbol(tmp_path, SGB, "XAUUSD.x") == "XAUUSD.x"
    assert servers.broker_symbol(tmp_path, XC, "XAUUSD.x") == "XAUUSD.x"  # nothing mapped yet
    servers.remember_symbol(tmp_path, XC, "XAUUSD.x", "XAUUSD")
    assert servers.broker_symbol(tmp_path, XC, "XAUUSD.x") == "XAUUSD"
    path = servers.cache_root(tmp_path, XC) / servers.SERVER_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    data["symbols"]["XAUUSD.x"] = "XAUUSD.pro"  # the user corrected it by hand
    path.write_text(json.dumps(data), encoding="utf-8")
    servers.remember_symbol(tmp_path, XC, "XAUUSD.x", "XAUUSD")
    assert servers.broker_symbol(tmp_path, XC, "XAUUSD.x") == "XAUUSD.pro"


def test_find_broker_symbol_uses_the_name_its_base_or_the_only_candidate() -> None:
    def term(*names: str):
        return (lambda n: n in names), (lambda p: [n for n in names if n.startswith(p)])

    assert servers.find_broker_symbol("XAUUSD.x", *term("XAUUSD.x", "XAUUSD")) == "XAUUSD.x"
    assert servers.find_broker_symbol("XAUUSD.x", *term("XAUUSD", "EURUSD")) == "XAUUSD"
    assert servers.find_broker_symbol("XAUUSD.x", *term("XAUUSDm")) == "XAUUSDm"
    assert servers.find_broker_symbol("XAUUSD.x", *term("XAUUSDm", "XAUUSD.pro")) is None  # ambiguous


def test_each_server_has_its_own_utc_offset(tmp_path, make_settings) -> None:
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(tmp_path), "MT5_SERVER_UTC_OFFSET": "2"})
    assert MarketDataService.create(settings, None).offset_override == 2.0  # the .env value is the SGB server's
    xc = MarketDataService.create(settings, None, server=XC)
    assert xc.offset_override is None and xc.cache.root.name == "xchief-demo"  # fitted from its own bars
    servers.register_server(tmp_path, XC)
    path = servers.cache_root(tmp_path, XC) / servers.SERVER_FILE
    path.write_text(json.dumps({"server": XC, "offset_hours": 3, "symbols": {}}), encoding="utf-8")
    assert xc.offset_override == 3.0 and xc.effective_model().label == MarketDataService.create(
        make_settings("", environ={"MT5_SERVER_UTC_OFFSET": "3"}), None).effective_model().label


# --------------------------------------------------------------------------------------------- live feed

class ConnectedAdapter:
    """A terminal that is connected to ``server``; it knows only ``names``."""

    def __init__(self, server: str, names: tuple[str, ...]) -> None:
        self.server, self.names, self.clock, self.asked = server, names, lambda: dt.datetime.now(dt.timezone.utc), []

    def connect(self) -> Any:
        return SimpleNamespace(state="connected", server=self.server, login_masked="****5678", message="ok")

    def find_symbol(self, name: str) -> str | None:
        self.asked.append(name)
        return servers.find_broker_symbol(name, lambda n: n in self.names,
                                          lambda p: [n for n in self.names if n.startswith(p)])

    def symbol_spec(self, name: str) -> SymbolSpec:
        assert name in self.names
        return SymbolSpec(name=name, digits=2, point=0.01, trade_contract_size=100.0, trade_tick_value=1.0,
                          trade_tick_size=0.01, volume_min=0.01, volume_step=0.01, volume_max=50.0,
                          currency_profit="USD", currency_base="XAU")


def test_live_feed_of_an_xchief_console_reads_its_own_symbol_into_its_own_cache(tmp_path, make_settings) -> None:
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(tmp_path)})
    adapter = ConnectedAdapter(XC, ("XAUUSD", "EURUSD"))
    _, status, feed = connect_live_feed(settings, SYSTEM, "XAUUSD.x", dt.date.fromisoformat(DAY), adapter)
    assert feed is not None and feed.symbol == "XAUUSD" and feed.market.server == XC
    assert feed.market.fit_symbol == "XAUUSD" and feed.market.cache.root.name == "xchief-demo"
    assert OhlcvCache(tmp_path, server=XC).read_spec("XAUUSD") is not None
    assert not (tmp_path / "cache" / "symbols").exists()  # the legacy cache was not written
    assert servers.broker_symbol(tmp_path, XC, "XAUUSD.x") == "XAUUSD"  # remembered
    connect_live_feed(settings, SYSTEM, "XAUUSD.x", dt.date.fromisoformat(DAY), adapter)
    assert adapter.asked == ["XAUUSD.x"]  # the second start uses the stored name


def test_live_feed_of_the_sgb_console_keeps_the_legacy_cache_and_name(tmp_path, make_settings) -> None:
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(tmp_path)})
    adapter = ConnectedAdapter(SGB, ("XAUUSD.x",))
    _, _, feed = connect_live_feed(settings, SYSTEM, "XAUUSD.x", dt.date.fromisoformat(DAY), adapter)
    assert feed.symbol == "XAUUSD.x" and feed.market.cache.root == tmp_path / "cache" and adapter.asked == []
    assert feed.market.fit_symbol == "XAUUSD.x"


# --------------------------------------------------------------------------------------------- backtests

@pytest.fixture
def bt_env(tmp_path, make_settings):
    data_dir = tmp_path / "data"
    blocks = store.blocks_dir(data_dir, SYSTEM.name)
    blocks.mkdir(parents=True)
    (blocks / f"blocks_{DAY}_channel.csv").write_bytes(grid_blocks())
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    mgr = SessionManager(settings, notifier_factory=lambda: None, echo=io.StringIO())
    btm = BacktestManager(settings, mgr.system)
    client = TestClient(create_app(settings, mgr, btm, discover_consoles=lambda: []))
    yield SimpleNamespace(client=client, btm=btm, data=data_dir)
    btm.cancel()
    btm.wait(30)
    mgr.stop(timeout=10)


def _run(env, **body: Any) -> dict[str, Any]:
    r = env.client.post("/api/backtests", json={"from_date": DAY, "presets": ["XAU-Blocks-Live1"], **body})
    assert r.status_code == 200, r.text
    assert env.btm.wait(60)
    job = env.client.get("/api/backtests/job").json()["job"]
    meta = bt.read_run(env.data, SYSTEM.name, job["run_ids"][0])["meta"]
    return {"job": job, "meta": meta}


def test_backtest_falls_back_to_the_sgb_cache_when_xchief_has_none(bt_env) -> None:
    _seed(bt_env.data, None, "XAUUSD.x")
    got = _run(bt_env)
    assert got["job"]["request"]["server"] == SGB and got["meta"]["status"] == "done"
    assert (got["meta"]["data_server"], got["meta"]["data_symbol"]) == (SGB, "XAUUSD.x")


def test_backtest_prefers_xchief_and_records_the_server_it_used(bt_env) -> None:
    _seed(bt_env.data, None, "XAUUSD.x")
    servers.remember_symbol(bt_env.data, XC, "XAUUSD.x", "XAUUSD")
    _seed(bt_env.data, XC, "XAUUSD", shift=0.5)
    got = _run(bt_env)
    assert got["job"]["request"]["server"] == XC and got["meta"]["status"] == "done"
    assert (got["meta"]["data_server"], got["meta"]["data_symbol"], got["meta"]["symbol"]) == (XC, "XAUUSD",
                                                                                                "XAUUSD.x")
    sgb = _run(bt_env, server=SGB)  # chosen explicitly
    assert sgb["meta"]["data_server"] == SGB
    info = bt_env.client.get("/api/backtests/day-info", params={"date": DAY}).json()
    assert info["server"] == XC and info["cached"] is True


def test_backtest_on_a_server_without_data_is_refused(bt_env) -> None:
    _seed(bt_env.data, None, "XAUUSD.x")
    r = bt_env.client.post("/api/backtests", json={"from_date": DAY, "presets": ["XAU-Blocks-Live1"],
                                                   "server": "Other-Real"})
    assert r.status_code == 400 and "Other-Real" in r.text
    with pytest.raises(servers.ServerDataError):
        servers.pick_backtest_server(bt_env.data, "XAUUSD.x", SYSTEM.timeframes, XC)
    assert servers.pick_backtest_server(bt_env.data, "XAUUSD.x", [Timeframe.M1], None) == (SGB, "XAUUSD.x")


def test_adapter_finds_the_broker_name_with_read_only_calls(make_settings) -> None:
    from alpha_engine.mt5_adapter import ALLOWED_MT5_FUNCTIONS, Mt5Adapter

    calls: list[str] = []

    class Module:
        def __getattr__(self, name: str) -> Any:
            calls.append(name)
            answers = {"initialize": lambda **_: True, "shutdown": lambda: None, "version": lambda: (5, 0, "x"),
                       "last_error": lambda: (0, "ok"),
                       "account_info": lambda: SimpleNamespace(login=12345678, server=XC, trade_mode=0),
                       "symbol_info": lambda n: SimpleNamespace(name=n) if n == "XAUUSD" else None,
                       "symbols_get": lambda pattern: [SimpleNamespace(name="XAUUSD")]}
            return answers[name]

    adapter = Mt5Adapter(make_settings(""), Module(), attempts=1)
    assert adapter.connect().state == "connected"
    assert adapter.find_symbol("XAUUSD.x") == "XAUUSD"
    assert set(calls) <= ALLOWED_MT5_FUNCTIONS and "symbols_get" in ALLOWED_MT5_FUNCTIONS
