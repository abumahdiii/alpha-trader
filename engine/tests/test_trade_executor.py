"""Real-order execution (roadmap E5) against a fake broker: executor checks, the bridge, and a whole live day."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from alpha_engine import trade_bridge
from alpha_engine.consoles import describe_account
from alpha_engine.systems.live import Journal, LiveSystemRunner, ReplayFeed, Snapshot
from alpha_engine.systems.orders import Cancelled, Exited, Modified, PlaceOrder, RTrail
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.runner import load_inputs
from alpha_engine.trade_bridge import TradeBridge, TradeError
from alpha_engine.trade_executor import MAGIC, Executor, serve
from fixtures.fake_trade_mt5 import CONSOLE, FakeTradeMt5
from fixtures.system_bars import DAY, grid_blocks, random_walk_frames

T0 = pd.Timestamp("2026-12-21 10:00", tz="UTC")


def _key(mt5: FakeTradeMt5) -> str:
    return describe_account(CONSOLE, mt5.account, mt5.terminal)["account_key"]


def _executor(mt5: FakeTradeMt5, **hello: Any) -> Executor:
    ex = Executor(mt5, CONSOLE, sleep=lambda s: None)
    answer = ex.handle({"op": "hello", "account_key": _key(mt5), "trade_mode": "demo", "symbol": "XAUUSD",
                        "max_risk_pct": 20.0, **hello})
    assert answer["ok"], answer
    return ex


def _order(**kw: Any) -> dict[str, Any]:
    return {"op": "open", "token": "awtest", "kind": "MARKET", "side": "buy", "volume": 0.02, "price": None, "sl": 3995.0,
            "tp": 4007.5, "data_bid": 4000.0, "contract_size": 100.0, **kw}


@pytest.fixture
def mt5() -> FakeTradeMt5:
    return FakeTradeMt5()


# ------------------------------------------------------------------------------------------------ executor

def test_buy_levels_follow_the_basis_and_sell_levels_also_the_spread(mt5) -> None:
    mt5.bid = 4000.5  # this broker is 0.50 above the data
    ex = _executor(mt5)
    a = ex.handle(_order())
    assert a["ok"] and a["state"] == "filled" and (a["price"], a["sl"], a["tp"], a["shift"]) == (4000.7, 3995.5, 4008.0, 0.5)
    b = ex.handle(_order(token="awsell", side="sell", sl=4005.0, tp=3992.5))
    assert (b["price"], b["sl"], b["tp"], b["shift"]) == (4000.5, 4005.7, 3993.2, 0.7)
    assert all(p.magic == MAGIC and p.sl > 0 for p in mt5.positions.values())


def test_limits_wait_at_the_shifted_price_and_a_passed_limit_enters_at_market(mt5) -> None:
    ex = _executor(mt5, max_risk_pct=50)
    a = ex.handle(_order(kind="LIMIT", price=3998.0))
    order = mt5.orders[a["ticket"]]
    assert a["state"] == "placed" and order.price_open == 3998.2 and order.type == mt5.ORDER_TYPE_BUY_LIMIT
    s = ex.handle(_order(token="aws", kind="LIMIT", side="sell", price=4002.0, sl=4006.0, tp=None))
    assert mt5.orders[s["ticket"]].price_open == 4002.0 and mt5.orders[s["ticket"]].sl == 4006.2
    assert ex.handle(_order(token="awp", kind="LIMIT", price=4001.0))["state"] == "filled"


def _set(obj: str, **values: Any) -> Any:
    def change(mt5: FakeTradeMt5) -> None:
        vars(getattr(mt5, obj)).update(values)
    return change


@pytest.mark.parametrize(("change", "order", "code"), [
    (_set("account", login=999), {}, "other_account"), (_set("account", trade_mode=2), {}, "other_account"),
    (_set("account", margin_mode=0), {}, "netting"), (_set("terminal", trade_allowed=False), {}, "algo_off"),
    (_set("terminal", connected=False), {}, "offline"), (_set("account", trade_expert=False), {}, "not_allowed"),
    (_set("symbol", trade_contract_size=1.0), {}, "contract"), (_set("symbol", trade_mode=3), {}, "closed"),
    (None, {"sl": None}, "no_sl"), (None, {"sl": 4003.0}, "at_sl"), (None, {"tp": 3999.0}, "at_tp"),
    (None, {"data_bid": 3990.0, "sl": 3985.0}, "basis"), (None, {"volume": 0.004}, "volume"),
    (None, {"volume": 0.06}, "risk_cap"), (None, {"kind": "STOP", "price": 4001.0}, "kind"),
    (lambda m: setattr(m, "spread", 3.0), {}, "spread"), (lambda m: setattr(m, "fail_reads", True), {}, "read"),
])
def test_every_check_refuses_before_anything_is_sent(mt5, change, order, code) -> None:
    ex = _executor(mt5)
    if change is not None:
        change(mt5)
    answer = ex.handle(_order(**order))
    assert answer["ok"] is False and answer["error"] == code and answer["error_fa"] and mt5.requests == []


def test_any_broker_may_trade_but_never_without_a_stop_loss_or_beyond_the_cap(mt5) -> None:
    # section 1.3 (user 2026-12-23): no broker check; the stop-loss and the risk caps stay
    mt5.account.server, mt5.account.company, mt5.account.trade_mode = "SarmayeGozareBartar-Real", "SGB", 2
    ex = Executor(mt5, CONSOLE, sleep=lambda s: None)
    assert ex.handle({"op": "hello", "account_key": _key(mt5), "trade_mode": "real", "symbol": "XAUUSD",
                      "max_risk_pct": 20.0})["ok"]
    assert ex.handle(_order(sl=None))["error"] == "no_sl"
    assert ex.handle(_order(volume=0.06))["error"] == "risk_cap" and mt5.requests == []
    assert ex.handle(_order())["ok"] and all(p.sl > 0 for p in mt5.positions.values())


def test_an_account_of_unknown_type_or_without_a_risk_cap_is_refused(mt5) -> None:
    mt5.account.trade_mode = 7  # the terminal reports a type the program does not know
    answer = Executor(mt5, CONSOLE).handle({"op": "hello", "account_key": _key(mt5), "trade_mode": "unknown",
                                            "symbol": "XAUUSD", "max_risk_pct": 10})
    assert answer["error"] == "scope" and mt5.requests == []
    answer = Executor(mt5, CONSOLE).handle({"op": "hello", "account_key": _key(mt5), "trade_mode": "unknown",
                                            "symbol": "XAUUSD", "max_risk_pct": 0})
    assert answer["error"] == "no_cap"


def test_risk_cap_counts_what_is_open_and_the_rate_is_limited(mt5) -> None:
    ex = _executor(mt5)  # cap = 100 x 20 % x 1.25 = 25 USD; one order risks (4000.2 - 3995) x 100 x 0.02 = 10.40
    assert ex.handle(_order(token="a1"))["ok"] and ex.handle(_order(token="a2"))["ok"]
    assert ex.handle(_order(token="a3"))["error"] == "risk_cap"
    mt5.account.equity = 1e6
    codes = [ex.handle(_order(token=f"b{i}")).get("error") for i in range(12)]
    assert codes[:8] == [None] * 8 and codes[8] == "too_fast"


def test_a_lost_answer_is_looked_up_and_never_sent_again(mt5) -> None:
    ex = _executor(mt5)
    mt5.answers = ["lost"]
    a = ex.handle(_order())
    assert a["ok"] and a["state"] == "filled" and len(mt5.requests) == 1 and len(mt5.positions) == 1
    assert ex.handle(_order())["ticket"] == a["ticket"] and len(mt5.requests) == 1  # same token again: nothing new
    mt5.answers = ["none"]
    assert ex.handle(_order(token="awx"))["error"] == "unknown" and len(mt5.requests) == 2
    mt5.answers = [10012]
    assert ex.handle(_order(token="awy"))["error"] == "unknown" and len(mt5.requests) == 3


def test_a_requote_is_sent_once_more_and_a_rejection_is_not(mt5) -> None:
    ex = _executor(mt5)
    mt5.answers = [10004]
    assert ex.handle(_order())["ok"] and len(mt5.requests) == 2
    mt5.answers = [10019]
    assert ex.handle(_order(token="awz", volume=0.01))["error"] == "rejected" and len(mt5.requests) == 3


def test_filling_mode_follows_the_symbol(mt5) -> None:
    mt5.symbol.filling_mode = 1
    assert _executor(mt5).handle(_order())["ok"] and mt5.requests[-1]["type_filling"] == mt5.ORDER_FILLING_FOK


def _move(a: dict[str, Any], **kw: Any) -> dict[str, Any]:
    return {"op": "modify", "token": "awtest", "ticket": a["ticket"], "shift": a["shift"], "sl": None, "tp": None, **kw}


def test_moves_only_tighten_and_close_when_price_is_already_past(mt5) -> None:
    ex = _executor(mt5)
    a = ex.handle(_order())
    pos = mt5.positions[a["ticket"]]
    mt5.bid = 4004.0
    assert ex.handle(_move(a, sl=4000.0))["state"] == "moved" and (pos.sl, pos.tp) == (4000.0, 4007.5)
    assert ex.handle(_move(a, sl=3990.0))["state"] == "unchanged" and pos.sl == 4000.0
    assert ex.handle(_move(a, sl=4001.0, tp=4010.0))["state"] == "moved" and (pos.sl, pos.tp) == (4001.0, 4010.0)
    mt5.symbol.trade_stops_level = 500  # 5 USD
    late = ex.handle(_move(a, sl=4002.0))
    assert late["error"] == "stops_level" and late["retry"]
    assert ex.handle(_move(a, sl=4004.5))["state"] == "closed" and not mt5.positions
    assert ex.handle(_move(a, sl=4005.0))["state"] == "gone"


def test_flat_handles_limits_positions_and_failures(mt5) -> None:
    ex = _executor(mt5)
    a = ex.handle(_order(kind="LIMIT", price=3998.0))
    assert ex.handle(_move(a, sl=4001.0))["state"] == "missed" and not mt5.orders  # the entry is gone
    b = ex.handle(_order(token="awb", kind="LIMIT", price=3998.0))
    mt5.fill_limit(b["ticket"])
    flat = {"op": "flat", "token": "awb", "ticket": b["ticket"]}
    mt5.answers = [10018, 10018, 10018]
    failed = ex.handle(flat)
    assert failed["error"] == "close" and failed["retry"] and len(mt5.positions) == 1
    assert ex.handle(flat)["closed"] == 1 and not mt5.positions
    assert ex.handle(flat)["closed"] == 0


def test_only_our_own_orders_are_ever_touched(mt5) -> None:
    mine, other = mt5.add_position(), mt5.add_position(magic=0, comment="awtest")
    ex = _executor(mt5)  # leftovers of an earlier run are closed at the start
    assert mine.ticket not in mt5.positions and other.ticket in mt5.positions
    ex.handle(_order())
    assert ex.handle({"op": "flatten"}) == {"id": None, "ok": True, "closed": 1, "failed": 0}
    assert list(mt5.positions) == [other.ticket]
    adopted = mt5.add_position()
    _executor(mt5, adopt=True)  # a restarted executor keeps them
    assert adopted.ticket in mt5.positions


def test_status_counts_lots_and_profit_of_the_session(mt5) -> None:
    old = mt5.add_position(volume=0.05)
    mt5.server_close(old.ticket, 4001.0)
    ex = _executor(mt5)
    a = ex.handle(_order())
    mt5.server_close(a["ticket"], 4007.5)
    s = ex.handle({"op": "status"})
    assert (s["lots_total"], s["lots_session"], s["closed_pnl_session"]) == (0.07, 0.02, 14.6) and s["positions"] == []
    assert "12345678" not in json.dumps(s) and "xChief" not in json.dumps(s)


def test_a_reopened_console_is_attached_again(mt5) -> None:
    account, calls = mt5.account, []

    def reconnect() -> bool:
        calls.append(1)
        mt5.account = account
        return True

    ex = _executor(mt5)
    mt5.account = None
    assert ex.handle({"op": "status"})["error"] == "account"
    ex._reconnect = reconnect
    assert ex.handle({"op": "status"})["ok"] and calls == [1]


def test_the_end_of_the_input_closes_everything_unless_the_parent_said_bye(mt5) -> None:
    hello = {"op": "hello", "account_key": _key(mt5), "trade_mode": "demo", "symbol": "XAUUSD", "max_risk_pct": 20}
    lines = [json.dumps(x) + "\n" for x in (hello, _order(), _order(token="l", kind="LIMIT", price=3998.0, volume=0.01))]
    out = io.StringIO()
    serve(Executor(mt5, CONSOLE, sleep=lambda s: None), [*lines, '{"op": "bye"}\n'], out, sleep=lambda s: None)
    assert len(mt5.positions) == 1 and len(mt5.orders) == 1 and all(json.loads(x)["ok"] for x in out.getvalue().splitlines())
    crash = FakeTradeMt5()
    crash.answers = ["ok", "ok", 10018, 10018, 10018, 10018]  # closing fails at first: tried until it works
    serve(Executor(crash, CONSOLE, sleep=lambda s: None), lines, io.StringIO(), sleep=lambda s: None)
    assert not crash.positions and not crash.orders


def test_the_worker_process_never_starts_a_closed_console() -> None:
    """The real child process, for a console path that does not exist: it answers and ends, MT5 is never loaded."""
    proc = subprocess.run([sys.executable, "-m", "alpha_engine", "--trade-worker", r"C:\no such\terminal64.exe"],
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=False,
                          cwd=str(Path(__file__).resolve().parents[1]))
    assert proc.returncode == 1 and json.loads(proc.stdout)["error"] == "not_running"


# -------------------------------------------------------------------------------------------------- bridge

class Link:
    """In-process executor instead of the child process."""

    def __init__(self, mt5: FakeTradeMt5) -> None:
        self.mt5, self.alive, self.closed = mt5, True, None
        self.ex = Executor(mt5, CONSOLE, sleep=lambda s: None, monotonic=lambda: self.clock)
        self.clock = 0.0

    def request(self, payload: dict[str, Any], timeout: float = 0) -> dict[str, Any]:
        self.clock += 10.0
        return self.ex.handle(json.loads(json.dumps(payload)))

    def close(self, timeout: float = 0, *, clean: bool = True) -> None:
        self.closed = clean


class Desk:
    def __init__(self, mt5: FakeTradeMt5, folder: Path, max_risk_pct: float = 20.0) -> None:
        self.mt5, self.links, self.said, self.now = mt5, [], [], T0 + pd.Timedelta(seconds=6)
        self.bridge = TradeBridge({"console": CONSOLE, "account_key": _key(mt5), "account": {"trade_mode": "demo"}},
                                  symbol="XAUUSD.x", contract_size=100.0, max_risk_pct=max_risk_pct, link=self._link,
                                  report=lambda t, b, alarm: self.said.append((t, b, alarm)), clock=lambda: self.now)
        self.dir = folder

    def _link(self, path: str) -> Link:
        assert path == CONSOLE
        self.links.append(Link(self.mt5))
        return self.links[-1]

    def start(self) -> Desk:
        self.bridge.connect()
        self.bridge.attach("s1", self.dir)
        return self

    def batch(self, *items: Any, ref: float = 4000.0) -> None:
        self.bridge.on_batch([("placed", i, T0) if isinstance(i, PlaceOrder) else ("event", i) for i in items],
                             levels=lambda o, b: (o.sl, o.tp), ref_price=lambda at: ref, quote=(self.mt5.bid, self.now))


@pytest.fixture
def desk(mt5, tmp_path) -> Desk:
    return Desk(mt5, tmp_path).start()


def _signal(order_id: str = "o1", **kw: Any) -> PlaceOrder:
    return PlaceOrder(**{"order_id": order_id, "kind": "MARKET", "side": "buy", "volume": 0.02, "sl": 3995.0, **kw})


def _exit(order_id: str = "o1") -> Exited:
    return Exited(order_id, 1, T0, 3995.0, "SL", "buy", "S1", "T1", -10.0, False)


def _moved(sl: float, order_id: str = "o1") -> Modified:
    return Modified(order_id, 1, T0, "buy", 0.5, 4002.5, sl, None, 3995.0, None, "S1", "T1")


def test_signal_move_and_exit_reach_the_account(desk, mt5) -> None:
    desk.batch(_signal(trail=RTrail()))
    (pos,) = mt5.positions.values()
    mt5.bid = 4003.0
    desk.batch(_moved(4000.0))
    assert pos.sl == 4000.0
    desk.batch(_exit())
    assert not mt5.positions
    view = desk.bridge.view()
    assert (view["sent"], view["failed"], view["waiting"], view["lots_session"]) == (1, 0, 0, 0.02)
    assert view["closed_pnl_session"] == pytest.approx(5.6)
    text = (desk.dir / "real-s1.jsonl").read_text(encoding="utf-8")
    assert "account_key" not in text and "12345678" not in text and '"op": "open"' in text


def test_a_position_that_hit_its_own_stop_is_simply_gone(desk, mt5) -> None:
    desk.batch(_signal())
    mt5.server_close(next(iter(mt5.positions)), 3995.0)
    desk.batch(_moved(4000.0), _exit())
    assert desk.bridge.view()["waiting"] == 0 and not any(alarm for _, _, alarm in desk.said)


def test_signals_that_are_over_late_or_ran_away_are_not_traded(desk, mt5) -> None:
    desk.batch(_signal("over"), Cancelled("over", T0, "x", "S1", "T1"))
    desk.batch(_signal("far"), ref=3997.0)  # price is 3.00 higher than at the decision
    desk.now = T0 + pd.Timedelta(seconds=200)
    desk.batch(_signal("late"))
    desk.batch(_signal("limit", kind="LIMIT", price=3998.0))  # a limit may still be placed
    assert len(mt5.orders) == 1 and not mt5.positions
    view = desk.bridge.view()
    assert (view["sent"], view["skipped"], view["failed"]) == (1, 1, 2)
    desk.batch(Cancelled("limit", T0, "x", "S1", "T1"), _exit("unknown"))
    assert not mt5.orders


def test_after_a_discipline_limit_nothing_new_opens_but_open_positions_are_managed(desk, mt5) -> None:
    """P10: once an account limit is reached the bridge sends no new order; the open position keeps its SL moves
    and its exit. The executor's own risk gate is not involved (nothing new reaches it)."""
    held: dict[str, Any] = {"why": None}
    desk.bridge._hold = lambda: held["why"]
    desk.batch(_signal(trail=RTrail()))
    (pos,) = mt5.positions.values()
    held["why"] = "«بعد از حد»: حد ضرر روزانه رسید"
    desk.batch(_signal("o2"), _signal("o3", kind="LIMIT", price=3998.0))
    assert list(mt5.positions.values()) == [pos] and not mt5.orders  # nothing new: no market, no limit
    mt5.bid = 4003.0
    desk.batch(_moved(4000.0))
    assert pos.sl == 4000.0  # the open position is still managed automatically
    desk.batch(_exit())
    assert not mt5.positions
    view = desk.bridge.view()
    assert (view["sent"], view["skipped"], view["failed"]) == (1, 2, 0)
    assert any("بعد از حد" in body and not alarm for _, body, alarm in desk.said)
    text = (desk.dir / "real-s1.jsonl").read_text(encoding="utf-8")
    assert '"skipped": "o2"' in text and '"skipped": "o3"' in text


def test_a_failing_discipline_check_holds_on_the_safe_side(desk, mt5) -> None:
    def broken() -> str | None:
        raise RuntimeError("disk")

    desk.bridge._hold = broken
    desk.batch(_signal())
    assert not mt5.positions and desk.bridge.view()["skipped"] == 1


def test_a_failed_close_is_tried_again_and_announced_once(desk, mt5) -> None:
    desk.batch(_signal())
    mt5.terminal.trade_allowed = False
    desk.batch(_exit())
    desk.batch()
    assert len(mt5.positions) == 1 and sum(t == "بستن پوزیشن انجام نشد" for t, _, _ in desk.said) == 1
    mt5.terminal.trade_allowed = True
    desk.batch()
    assert not mt5.positions and desk.bridge.view()["waiting"] == 0


def test_an_order_with_an_unknown_outcome_is_removed_when_it_shows_up(desk, mt5) -> None:
    mt5.answers = ["none"]
    desk.links[0].ex._lookup = lambda token: (mt5.add_position(comment=token), None)[1]  # arrives after the search
    desk.batch(_signal())
    assert not mt5.positions and desk.bridge.view()["failed"] == 1


def test_one_bad_signal_does_not_lose_the_exit_behind_it(desk, mt5) -> None:
    def broken() -> float:
        raise RuntimeError("data terminal gone")

    desk.bridge.attach("s1", desk.dir, broken)
    desk.batch(_signal())
    assert len(mt5.positions) == 1  # the snapshot's price was used
    desk.bridge.on_batch([("placed", _signal("bad"), T0), ("event", _exit())], levels=lambda o, b: 1 / 0,
                         ref_price=lambda at: 4000.0, quote=(4000.0, T0))
    assert not mt5.positions and any(t == "خطا در اجرای سیگنال" for t, _, _ in desk.said)


def test_a_dead_executor_is_replaced_and_keeps_managing(desk, mt5) -> None:
    desk.batch(_signal())
    desk.links[0].alive = False
    mt5.bid = 4003.0
    desk.batch(_moved(4000.0))
    assert len(desk.links) == 2 and next(iter(mt5.positions.values())).sl == 4000.0


def test_finish_closes_all_and_says_when_it_could_not(desk, mt5, tmp_path) -> None:
    desk.batch(_signal(), _signal("o2", kind="LIMIT", price=3998.0, volume=0.01))
    assert len(mt5.positions) == len(mt5.orders) == 1
    assert desk.bridge.finish("توقف.") and not mt5.positions and not mt5.orders and desk.links[0].closed is True
    desk.batch(_signal("o3"))
    assert not mt5.positions  # nothing after the end
    other = Desk(FakeTradeMt5(), tmp_path).start()
    other.batch(_signal())
    other.mt5.terminal.connected = False
    assert other.bridge.finish("توقف.") is False and other.links[0].closed is False  # the executor keeps trying
    assert other.bridge.view()["left_open"] and other.said[-1][2] is True


def test_connect_refuses_without_cap_hedge_or_algo_trading(tmp_path) -> None:
    for change, pct in ((None, 0.0), (_set("account", margin_mode=0), 10.0), (_set("terminal", trade_allowed=False), 10.0),
                        (_set("symbol", trade_contract_size=1.0), 10.0)):
        mt5 = FakeTradeMt5()
        if change is not None:
            change(mt5)
        desk = Desk(mt5, tmp_path, max_risk_pct=pct)
        with pytest.raises(TradeError):
            desk.bridge.connect()
        assert desk.links[0].closed is True and not mt5.requests


CHILD = """
import json, sys
sys.path[:0] = {paths!r}
from alpha_engine.trade_executor import Executor, serve
from fixtures.fake_trade_mt5 import CONSOLE, FakeTradeMt5
mt5 = FakeTradeMt5()
print("noise that is not JSON")
print(json.dumps({{"id": 0, "ok": True}}), flush=True)
serve(Executor(mt5, CONSOLE), sys.stdin, sys.stdout)
open(sys.argv[1], "w").write(f"{{len(mt5.positions)}} {{len(mt5.requests)}}")
"""


@pytest.mark.parametrize("ending", ["finish", "crash"])
def test_the_process_link_works_and_a_crash_of_the_parent_closes_everything(tmp_path, monkeypatch, ending) -> None:
    """A real child process and real pipes, with the fake broker inside the child."""
    engine = Path(__file__).resolve().parents[1]
    script, result = tmp_path / "child.py", tmp_path / "result.txt"
    script.write_text(CHILD.format(paths=[str(engine), str(engine / "tests")]), encoding="utf-8")
    monkeypatch.setattr(trade_bridge, "worker_argv", lambda console: [sys.executable, str(script), str(result)])
    bridge = TradeBridge({"console": CONSOLE, "account_key": _key(FakeTradeMt5()), "account": {"trade_mode": "demo"}},
                         symbol="XAUUSD.x", contract_size=100.0, max_risk_pct=20.0, clock=lambda: T0)
    assert bridge.connect() == 100.0
    bridge.attach("s1", tmp_path)
    bridge.on_batch([("placed", _signal(), T0)], levels=lambda o, b: (o.sl, o.tp), ref_price=lambda at: 4000.0,
                    quote=(4000.0, T0))
    assert bridge.view()["sent"] == 1 and len(bridge.view()["positions"]) == 1
    if ending == "finish":
        assert bridge.finish("پایان.")
    else:
        bridge._link._proc.stdin.close()  # what Windows does when this program dies
        bridge._link._proc.wait(30)
    assert result.read_text() == "0 2"  # opened once, closed once


# ---------------------------------------------------------------------------------------- a whole live day

class Silent:
    def notify(self, *a: Any, **kw: Any) -> None:
        pass


def _runner(folder: Path, preset: str, start: pd.Timestamp, **kw: Any) -> LiveSystemRunner:
    system = PriceBlocksSystem()
    path = folder / "b.csv"
    path.write_bytes(grid_blocks(**(OFF_ROUND if preset == "XAU-Blocks-Mix" or "Six" in preset else {})))
    return LiveSystemRunner(system, preset=preset, symbol="XAUUSD.x", inputs=load_inputs(system, {"blocks": path}),
                            day=start.date(), started_at=start, journal=Journal(folder / "j", "s1"), notifier=Silent(), **kw)


# The fixture grid blocks sit on $10 levels; Mix (round-number filter since v2) gets the same grid $5 higher
OFF_ROUND = {"low": 3755.0}


@pytest.mark.parametrize("preset", ["XAU-Blocks-Mix", "XAU-Blocks-Live3-E2", "XAU-Blocks-Live3-S2", "XAU-Blocks-Live3-NC",
                                    "XAU-Blocks-Six-E2", "XAU-Blocks-Six"])
def test_a_live_day_mirrors_the_virtual_positions(tmp_path, preset) -> None:
    """Minute by minute: every order is handed over, no real position without its virtual one, and the day ends flat."""
    frames = random_walk_frames()
    start = pd.Timestamp(DAY, tz="UTC") + pd.Timedelta(hours=1)
    runner = _runner(tmp_path, preset, start, start_mode="now", overrides={"initial_balance": 2500.0})
    mt5 = FakeTradeMt5(spread=0.0)
    mt5.account.equity = 1e7
    desk = Desk(mt5, tmp_path, max_risk_pct=50.0).start()
    feed = ReplayFeed(frames, runner.system.decision_timeframe, start.date())
    runner.warm_up(feed.snapshot(start))
    runner.trader = desk.bridge
    compared = 0
    for bar in frames[runner.system.fill_timeframe].itertuples():
        at = bar.time + pd.Timedelta(minutes=1)
        mt5.bid = float(bar.close)
        for o in [o for o in mt5.orders.values() if (mt5.bid - o.price_open) * (1 if o.type == 2 else -1) <= 0]:
            mt5.fill_limit(o.ticket)
        closed = {tf: f[f["time"] + tf.delta <= at].reset_index(drop=True) for tf, f in frames.items()}
        runner.step(Snapshot(frames=closed, until=at.floor("15min"), bid=mt5.bid, ask=mt5.bid, tick_utc=at, source="mt5",
                             fill_until=at))
        tokens = {r["token"]: oid for oid, r in desk.bridge._orders.items()}
        real = {tokens.get(p.comment) for p in mt5.positions.values()}
        allowed = {p.order_id for p in runner.session.position_views()} | {o.order_id for o in runner.session.pending_views()}
        assert real <= allowed, at
        compared += bool(real)
    view = desk.bridge.view()
    assert view["sent"] > 0 and compared > 0 and view["waiting"] == 0
    assert view["sent"] + view["failed"] + view["skipped"] == len(runner.session.placed_log)
    runner.end_of_day(frames)
    assert not mt5.positions and not mt5.orders
    assert all(r["sl"] > 0 for r in mt5.requests if r["action"] in (1, 5) and not r.get("position"))


@pytest.mark.parametrize("replay", [True, False])
def test_replays_and_the_warm_up_never_reach_the_bridge(tmp_path, replay) -> None:
    start = pd.Timestamp(DAY, tz="UTC") + pd.Timedelta(hours=19)
    runner = _runner(tmp_path, "XAU-Blocks-Mix", start, replay=replay, start_mode="day")
    runner.trader = object()
    runner._trade = lambda *a: pytest.fail("called")
    feed = ReplayFeed(random_walk_frames(), runner.system.decision_timeframe, start.date())
    runner.warm_up(feed.snapshot(start))
    assert runner.session.placed_log
    if replay:
        runner.step(feed.snapshot(start + pd.Timedelta(hours=1)))
