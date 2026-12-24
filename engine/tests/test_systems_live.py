"""Live suggestion runner (signal-only): warm-up + steps == batch, alerts only after start, refusals, journal,
notifiers (mocked), the MT5 loop with a fake feed (disconnect + reconnect), and the CLI replay. No MT5."""

from __future__ import annotations

import base64
import csv
import datetime as dt
import io
import re
from typing import Any, ClassVar

import pandas as pd
import pytest

from alpha_engine.data.cache import CacheMeta, OhlcvCache
from alpha_engine.data.schema import Timeframe
from alpha_engine.systems.live import (
    EVENT_COLUMNS,
    SUGGESTION_COLUMNS,
    ConsoleNotifier,
    FeedUnavailable,
    Journal,
    LiveRefused,
    LiveSystemRunner,
    ReplayFeed,
    Snapshot,
    ToastNotifier,
    closed_frames,
    next_poll_time,
    run_live,
    run_replay,
    toast_command,
    toast_script,
)
from alpha_engine.systems.price_blocks import PriceBlocksSystem
from alpha_engine.systems.runner import load_inputs, run_system_backtest
from alpha_engine.tools import live_system
from fixtures.system_bars import DAY, blocks_csv, grid_blocks, random_walk_frames

SYSTEM = PriceBlocksSystem()
PRESET = "XAU-Blocks-Live1"
DAY_DATE = dt.date.fromisoformat(DAY)
DAY_START = pd.Timestamp(DAY, tz="UTC")
DAY_END = DAY_START + pd.Timedelta(days=1)
BLOCKS = grid_blocks()


class LimitLiveSystem(PriceBlocksSystem):
    """Test-only: the limit-entry variant E as a live preset (Limit suggestions, cancels, expiries)."""

    live_presets: ClassVar[tuple[str, ...]] = ("E",)


class GuardLiveSystem(PriceBlocksSystem):
    """Test-only: V2-E (confirmation entries + daily loss guard) as a live preset, for the daily-stop paths."""

    live_presets: ClassVar[tuple[str, ...]] = ("V2-E",)


GUARD = GuardLiveSystem()


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    def notify(self, title: str, body: str, *, kind: str) -> None:
        self.calls.append((kind, title, body))


def day_frames(seed: int = 7, vol: float = 0.9) -> dict[Timeframe, pd.DataFrame]:
    return random_walk_frames(seed=seed, start=f"{DAY} 00:00", minutes=24 * 60, vol=vol)


def batch(frames, variant=PRESET, system=SYSTEM):
    return run_system_backtest(system, "XAUUSD.x", DAY_START, DAY_END, inputs={"blocks": BLOCKS}, variant=variant,
                               frames=frames)


def make_runner(tmp_path, *, start="00:00", preset=PRESET, system=SYSTEM, blocks=BLOCKS, replay=True,
                notifier=None, day=DAY_DATE):
    inputs = load_inputs(system, {"blocks": blocks})
    journal = Journal(Journal.dir_for(tmp_path, system.name, day, replay=replay), "t1", fresh=replay)
    started = pd.Timestamp(f"{day.isoformat()} {start}", tz="UTC")
    return LiveSystemRunner(system, preset=preset, symbol="XAUUSD.x", inputs=inputs, day=day, started_at=started,
                            journal=journal, notifier=notifier or Recorder(), replay=replay)


def read_csv(path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


# ------------------------------------------------------------------------------------------- presets

def test_live_preset_is_listed_and_equals_the_optimisation_pick() -> None:
    assert SYSTEM.live_presets == (PRESET, "XAU-Blocks-Live2", "XAU-Blocks-Live3-R", "XAU-Blocks-Live3-E2",
                                   "XAU-Blocks-Live3-S2", "XAU-Blocks-Live3-NC", "XAU-Blocks-Shahin", "XAU-Blocks-Mix",
                                   "XAU-Blocks-Six-E2", "XAU-Blocks-Six")
    assert SYSTEM.variant_titles_fa[PRESET] == "بلوک تاییدی طلا، فقط S1، حد سود ۱٫۵R — لایو ۱"
    live, errors = SYSTEM.resolve_params(PRESET)
    # v9 (user 2026-12-18): the optimisation pick WITHOUT its daily guard -- stops come only from the settings page
    pick, _ = SYSTEM.resolve_params("V2-Base", {"confirm_distance": 0.5, "sl_buffer": 2.5, "rr": 1.5,
                                                "s2_enabled": False, "daily_loss_limit": False,
                                                "max_consecutive_losses": 0, "max_daily_losses": 0})
    assert not errors and live == pick and live["session_filter"] == "all"


def test_live_presets_carry_no_stop_rule_but_comparison_variants_keep_the_guard() -> None:
    """v9 (user 2026-12-18): a live preset never stops a session by itself; the older comparison variants (results up
    to v8) keep the 2 consecutive / 3 a day guard."""
    for name in SYSTEM.live_presets:
        params, errors = SYSTEM.resolve_params(name)
        assert not errors
        assert (params["daily_loss_limit"], params["max_consecutive_losses"], params["max_daily_losses"]) == \
            (False, 0, 0), name
        assert params["daily_loss_stop_pct"] == 0 and params["daily_profit_stop_pct"] == 0, name
    for name in ("Live3-T", "Live3-E2", "Live2-R2", "NC-s50", "Live1-X"):
        params, _ = SYSTEM.resolve_params(name)
        assert (params["daily_loss_limit"], params["max_consecutive_losses"], params["max_daily_losses"]) == \
            (True, 2, 3), name
    assert SYSTEM.describe()["live_presets"] == [PRESET, "XAU-Blocks-Live2", "XAU-Blocks-Live3-R", "XAU-Blocks-Live3-E2",
                                                 "XAU-Blocks-Live3-S2", "XAU-Blocks-Live3-NC", "XAU-Blocks-Shahin", "XAU-Blocks-Mix",
                                                 "XAU-Blocks-Six-E2", "XAU-Blocks-Six"]


def test_live_presets_must_be_variants() -> None:
    class Broken(PriceBlocksSystem):
        live_presets: ClassVar[tuple[str, ...]] = ("Nope",)

    with pytest.raises(TypeError, match="live_presets"):
        Broken.check_definition()


def test_non_live_preset_is_refused(tmp_path) -> None:
    with pytest.raises(LiveRefused, match="برای لایو مجاز نیست"):
        make_runner(tmp_path, preset="V2-E")


def test_no_blocks_for_the_day_is_refused(tmp_path) -> None:
    other_day = blocks_csv([("X", 3800.0, 3799.0, "blue")], day="2026-11-30")
    with pytest.raises(LiveRefused, match="هیچ بلوکی برای 2026-12-01"):
        make_runner(tmp_path, blocks=other_day)
    # live (not replay): blocks valid only until 10:00 and the session starts at 11:00 -> refused as well
    morning = blocks_csv([("X", 3800.0, 3799.0, "blue")], valid_to="09:59")
    with pytest.raises(LiveRefused):
        make_runner(tmp_path, blocks=morning, start="11:00", replay=False)
    make_runner(tmp_path, blocks=morning, start="09:00", replay=False)  # still valid at the start: accepted


# ------------------------------------------------------------------------------- equality with batch

@pytest.mark.parametrize("start", ["00:00", "09:00", "15:37", "23:50"])
def test_warmup_plus_live_steps_equals_batch(tmp_path, start: str) -> None:
    frames = day_frames()
    expected = batch(frames, variant="V2-E", system=GUARD)
    assert len(expected.trades) >= 4 and expected.notes["halted_days"] == [DAY]
    runner = make_runner(tmp_path / start.replace(":", ""), start=start, preset="V2-E", system=GUARD)
    run_replay(runner, ReplayFeed(frames, Timeframe.M15, DAY_DATE))
    assert runner.session.trades == expected.trades
    assert runner.session.balance == pytest.approx(expected.final_balance)


@pytest.mark.parametrize("start", ["00:00", "03:00", "09:00"])
def test_real_live_preset_warmup_plus_steps_equals_batch(tmp_path, start: str) -> None:
    frames = day_frames()
    expected = batch(frames)
    assert expected.trades  # the live S1 preset trades on the fixture day
    runner = make_runner(tmp_path / start.replace(":", ""), start=start)
    run_replay(runner, ReplayFeed(frames, Timeframe.M15, DAY_DATE))
    assert runner.session.trades == expected.trades
    assert runner.session.balance == pytest.approx(expected.final_balance)


def test_end_of_day_close_matches_batch_and_is_reported(tmp_path) -> None:
    frames = day_frames(seed=10, vol=0.5)
    expected = batch(frames, variant="V2-E", system=GUARD)
    assert expected.trades[-1].exit_reason == "END_OF_DATA"
    rec = Recorder()
    runner = make_runner(tmp_path, notifier=rec, preset="V2-E", system=GUARD)
    run_replay(runner, ReplayFeed(frames, Timeframe.M15, DAY_DATE))
    assert runner.session.trades == expected.trades
    summary = [c for c in rec.calls if c[0] == "summary"]
    assert len(summary) == 1 and "مجازی با آخرین قیمت بسته" in summary[0][2]


def test_live_steps_are_idempotent(tmp_path) -> None:
    frames = day_frames()
    runner = make_runner(tmp_path)
    feed = ReplayFeed(frames, Timeframe.M15, DAY_DATE)
    runner.warm_up(feed.snapshot(DAY_START))
    for close in feed.closes():
        first = runner.step(feed.snapshot(close))
        assert runner.step(feed.snapshot(close)) == []  # same snapshot again: nothing new
        del first
    runner.end_of_day(feed.frames)
    assert runner.session.trades == batch(frames).trades


# --------------------------------------------------------------------------------------------- alerts

def test_alerts_only_after_start_and_warmup_is_journal_only(tmp_path) -> None:
    frames = day_frames()
    expected = batch(frames)
    start = pd.Timestamp(f"{DAY} 03:00", tz="UTC")
    # an order decided on the bar that closes exactly at the start belongs to the warm-up (journal only)
    early = [t for t in expected.trades if t.placed_at <= start]
    late = [t for t in expected.trades if t.placed_at > start]
    assert early and late  # the fixture has suggestions on both sides of the start
    rec = Recorder()
    runner = make_runner(tmp_path, start="03:00", notifier=rec)
    run_replay(runner, ReplayFeed(frames, Timeframe.M15, DAY_DATE))
    kinds = [c[0] for c in rec.calls]
    assert kinds[0] == "start" and kinds[-1] == "summary"
    orders = [c for c in rec.calls if c[0] == "order"]
    assert len(orders) == len(late)  # one alert per suggestion after the start, none for the warm-up
    for _, title, body in orders:
        assert title.startswith("[بازپخش] پیشنهاد ورود ") and "XAUUSD.x" in title
        assert "همین الان در قیمت بازار" in body and "حد ضرر" in body and "حجم: 0.01 لات" in body
        assert "استراتژی: S" in body and "بلوک: " in body and "اعتبار تا: 00:00 UTC" in body
    exits = [c for c in rec.calls if c[0] == "exit"]
    assert len(exits) == sum(1 for t in expected.trades if t.exit_time >= start)
    for _, title, body in exits:
        assert title.startswith("[بازپخش] بستن مجازی") and "سود/زیان خالص" in body

    jdir = Journal.dir_for(tmp_path, SYSTEM.name, DAY_DATE, replay=True)
    suggestions = read_csv(jdir / "suggestions.csv")
    assert [r["phase"] for r in suggestions] == ["warmup"] * len(early) + ["replay"] * len(late)
    assert list(suggestions[0]) == list(SUGGESTION_COLUMNS)
    by_placement = sorted(expected.trades, key=lambda t: (t.placed_at, t.entry_seq))
    assert [r["order_id"] for r in suggestions] == [t.order_id for t in by_placement]
    assert all(r["kind"] == "MARKET" and r["preset"] == PRESET and r["market_bid"] == "" for r in suggestions)
    events = read_csv(jdir / "events.csv")
    assert list(events[0]) == list(EVENT_COLUMNS)
    warm = [e for e in events if e["phase"] == "warmup"]
    assert warm and all(pd.Timestamp(e["time_utc"]) <= start for e in warm)
    assert {e["event"] for e in events} >= {"order", "fill", "exit", "start", "summary"}
    assert (jdir / "session-t1.json").is_file()


def test_daily_stop_alert_once(tmp_path) -> None:
    frames = day_frames()
    rec = Recorder()
    runner = make_runner(tmp_path, notifier=rec, preset="V2-E", system=GUARD)
    run_replay(runner, ReplayFeed(frames, Timeframe.M15, DAY_DATE))
    stops = [c for c in rec.calls if c[0] == "stop"]
    assert len(stops) == 1 and stops[0][1] == "[بازپخش] توقف پیشنهادها در این جلسه"
    assert "سقف تعداد ضرر" in stops[0][2] and "در این جلسه پیشنهاد جدیدی داده نمی‌شود" in stops[0][2]
    # after the stop no new suggestion was issued
    halt_alert_index = next(i for i, c in enumerate(rec.calls) if c[0] == "stop")
    assert not [c for c in rec.calls[halt_alert_index:] if c[0] == "order"]


def test_limit_preset_suggests_limit_price_and_withdraws_it(tmp_path) -> None:
    system = LimitLiveSystem()
    frames = day_frames()
    expected = batch(frames, variant="E", system=system)
    rec = Recorder()
    runner = make_runner(tmp_path, preset="E", system=system, notifier=rec)
    run_replay(runner, ReplayFeed(frames, Timeframe.M15, DAY_DATE))
    assert runner.session.trades == expected.trades
    orders = [c for c in rec.calls if c[0] == "order"]
    assert orders and all("Limit در " in body for _, _, body in orders)
    cancels = [c for c in rec.calls if c[0] == "cancel"]
    assert cancels and all("را حذف کنید" in body for _, _, body in cancels)
    # every working order the session placed was announced exactly once
    assert len(orders) == len(runner.session.placed_log)


def test_notifier_failure_never_breaks_the_runner(tmp_path) -> None:
    class Boom:
        def notify(self, title: str, body: str, *, kind: str) -> None:
            raise RuntimeError("no sound")

    frames = day_frames()
    runner = make_runner(tmp_path, notifier=Boom())
    run_replay(runner, ReplayFeed(frames, Timeframe.M15, DAY_DATE))
    assert runner.session.trades == batch(frames).trades


# ------------------------------------------------------------------------------------------ notifiers

def test_toast_script_escapes_and_encodes() -> None:
    script = toast_script("پیشنهاد <Buy> 'x'", 'a & "b"\nخط دوم')
    assert "&lt;Buy&gt;" in script and "&apos;x&apos;" in script and "a &amp; &quot;b&quot;" in script
    assert "ToastNotificationManager" in script and "CreateToastNotifier" in script
    cmd = toast_command("t", "b")
    assert cmd[0] == "powershell.exe" and cmd[-2] == "-EncodedCommand"
    assert base64.b64decode(cmd[-1]).decode("utf-16-le") == toast_script("t", "b")


def test_toast_notifier_kinds_and_fallback() -> None:
    out = io.StringIO()
    beeps: list[int] = []
    commands: list[list[str]] = []
    console = ConsoleNotifier(out=out, beep=lambda: beeps.append(1))
    ok = ToastNotifier(console=console, runner=lambda cmd: commands.append(cmd) or 0, background=False)
    ok.notify("پیشنهاد ورود Buy XAUUSD.x", "ورود: ...", kind="order")
    ok.notify("ورود مجازی", "...", kind="fill")  # console only
    assert len(commands) == 1 and len(beeps) == 2 and ok.failures == 0
    assert "پیشنهاد ورود Buy XAUUSD.x" in out.getvalue() and "ورود مجازی" in out.getvalue()

    def broken(cmd: list[str]) -> int:
        raise OSError("powershell missing")

    bad = ToastNotifier(console=console, runner=broken, background=False)
    bad.notify("لغو پیشنهاد", "...", kind="cancel")
    assert bad.failures == 1 and len(beeps) == 4  # console beep + fallback beep
    rc_fail = ToastNotifier(console=console, runner=lambda cmd: 1, background=False)
    rc_fail.notify("x", "y", kind="exit")
    assert rc_fail.failures == 1


# ------------------------------------------------------------------------------------------- journal

def test_journal_appends_with_one_header_and_replay_starts_fresh(tmp_path) -> None:
    live_dir = Journal.dir_for(tmp_path, "price_blocks", DAY_DATE, replay=False)
    assert live_dir.name == DAY and live_dir.parent.name == "live"
    replay_dir = Journal.dir_for(tmp_path, "price_blocks", DAY_DATE, replay=True)
    assert replay_dir.name == f"replay-{DAY}" and replay_dir != live_dir
    for sid in ("a", "b"):
        j = Journal(live_dir, sid)
        j.event({"phase": "live", "event": "start"})
    rows = read_csv(live_dir / "events.csv")
    assert [r["session_id"] for r in rows] == ["a", "b"]
    assert (live_dir / "events.csv").read_text(encoding="utf-8-sig").count("session_id") == 1
    for sid in ("r1", "r2"):
        Journal(replay_dir, sid, fresh=True).event({"phase": "replay", "event": "start"})
    assert [r["session_id"] for r in read_csv(replay_dir / "events.csv")] == ["r2"]


# ----------------------------------------------------------------------------------- live loop (fake)

class FakeClock:
    def __init__(self, start: pd.Timestamp) -> None:
        self.now = start

    def __call__(self) -> pd.Timestamp:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now = self.now + pd.Timedelta(seconds=seconds)


class FakeMt5Feed:
    """Stands in for Mt5Feed: reveals the cached day by the clock, drops out for a while (MT5 down)."""

    def __init__(self, frames, clock: FakeClock, down: tuple[pd.Timestamp, pd.Timestamp]) -> None:
        self.frames = {tf: f.loc[(f["time"] >= DAY_START) & (f["time"] < DAY_END)] for tf, f in frames.items()}
        self.clock = clock
        self.down = down
        self.failures = 0
        self.calls = 0

    def snapshot(self, at: pd.Timestamp) -> Snapshot:
        self.calls += 1
        if self.down[0] <= at < self.down[1]:
            self.failures += 1
            raise FeedUnavailable("MT5 is not connected")
        server_now = at - pd.Timedelta(seconds=2)  # the last tick is a little behind
        return Snapshot(frames=closed_frames(self.frames, server_now), until=server_now.floor("15min"), bid=3801.2,
                        ask=3801.5, tick_utc=server_now, fill_until=server_now.floor("1min"))


def test_run_live_loop_with_disconnect_matches_batch(tmp_path) -> None:
    frames = day_frames()
    clock = FakeClock(pd.Timestamp(f"{DAY} 02:07:30", tz="UTC"))
    feed = FakeMt5Feed(frames, clock, down=(pd.Timestamp(f"{DAY} 03:00", tz="UTC"),
                                            pd.Timestamp(f"{DAY} 04:10", tz="UTC")))
    rec = Recorder()
    runner = make_runner(tmp_path, start="02:07", replay=False, notifier=rec)
    runner.started_at = clock()
    out = io.StringIO()
    run_live(runner, feed, clock=clock, sleep=clock.sleep, out=out)  # type: ignore[arg-type]
    assert runner.finished and clock.now >= DAY_END
    assert runner.session.trades == batch(frames).trades
    assert feed.failures >= 3
    assert "unavailable" in out.getvalue() and "restored" in out.getvalue()
    events = read_csv(Journal.dir_for(tmp_path, SYSTEM.name, DAY_DATE, replay=False) / "events.csv")
    assert {"error", "reconnected", "start", "summary"} <= {e["event"] for e in events}
    orders = [c for c in rec.calls if c[0] == "order"]
    assert orders and all("Bid 3801.20 / Ask 3801.50" in body for _, _, body in orders)
    # polls every minute (virtual fills/exits within a minute) and around the M15 boundaries, not in a busy loop
    assert feed.calls < 24 * 60 + 4 * 96 + 20


def test_run_live_without_minute_updates_polls_at_m15_only_and_matches_batch(tmp_path) -> None:
    frames = day_frames()
    clock = FakeClock(pd.Timestamp(f"{DAY} 02:07:30", tz="UTC"))
    feed = FakeMt5Feed(frames, clock, down=(DAY_END, DAY_END))
    runner = make_runner(tmp_path, start="02:07", replay=False, notifier=Recorder())
    runner.started_at = clock()
    run_live(runner, feed, clock=clock, sleep=clock.sleep, out=io.StringIO(),  # type: ignore[arg-type]
             minute_updates=False)
    assert runner.finished and runner.session.trades == batch(frames).trades
    assert feed.calls < 4 * 96 + 20


def test_run_live_catch_up_after_outage_reports_each_order_once(tmp_path) -> None:
    frames = day_frames()
    expected = batch(frames)
    clock = FakeClock(pd.Timestamp(f"{DAY} 00:00:10", tz="UTC"))
    feed = FakeMt5Feed(frames, clock, down=(pd.Timestamp(f"{DAY} 00:30", tz="UTC"),
                                            pd.Timestamp(f"{DAY} 20:00", tz="UTC")))
    rec = Recorder()
    runner = make_runner(tmp_path, start="00:00", replay=False, notifier=rec)
    run_live(runner, feed, clock=clock, sleep=clock.sleep, out=io.StringIO())  # type: ignore[arg-type]
    assert runner.session.trades == expected.trades
    orders = [c for c in rec.calls if c[0] == "order"]
    assert len(orders) == len(runner.session.placed_log) == len(expected.trades)
    assert any("با تاخیر رسید" in body for _, _, body in orders)


def test_next_poll_time() -> None:
    tf = Timeframe.M15
    t = pd.Timestamp(f"{DAY} 10:15:02", tz="UTC")
    b = pd.Timestamp(f"{DAY} 10:15", tz="UTC")
    assert next_poll_time(t, b - tf.delta, tf) == b + pd.Timedelta(seconds=5)
    assert next_poll_time(b + pd.Timedelta(seconds=6), b - tf.delta, tf) == b + pd.Timedelta(seconds=20)
    assert next_poll_time(b + pd.Timedelta(seconds=200), b - tf.delta, tf) == b + tf.delta + pd.Timedelta(seconds=5)
    assert next_poll_time(b + pd.Timedelta(seconds=6), b, tf) == b + tf.delta + pd.Timedelta(seconds=5)


# ------------------------------------------------------------------------------------------------ CLI

def _seed_cache(data_dir, frames) -> None:
    cache = OhlcvCache(data_dir)
    for tf, frame in frames.items():
        cache.write("XAUUSD.x", tf, frame, CacheMeta(symbol="XAUUSD.x", timeframe=tf.value, source="seed",
                                                     fetched_at_utc="2026-12-08T00:00:00Z"))


def test_cli_replay_end_to_end(tmp_path, make_settings) -> None:
    data_dir = tmp_path / "data"
    frames = day_frames()
    _seed_cache(data_dir, frames)
    blocks = tmp_path / "blocks.csv"
    blocks.write_bytes(BLOCKS)
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    rec = Recorder()
    out = io.StringIO()
    code = live_system.run(["--system", "price_blocks", "--preset", PRESET, "--symbol", "XAUUSD.x",
                            "--input", f"blocks={blocks}", "--replay", DAY, "--from", "06:00", "--speed", "0",
                            "--no-toast"], settings=settings, out=out, notifier=rec)
    assert code == 0, out.getvalue()
    jdir = data_dir / "systems" / "price_blocks" / "live" / f"replay-{DAY}"
    assert (jdir / "suggestions.csv").is_file() and (jdir / "events.csv").is_file()
    assert rec.calls[0][0] == "start" and rec.calls[-1][0] == "summary"
    assert not (data_dir / "systems" / "price_blocks" / "live" / DAY).exists()  # never mixed with a live journal


@pytest.mark.parametrize(("args", "code", "fragment"), [
    (["--preset", "V2-E"], 2, "may not run live"),
    (["--preset", PRESET, "--replay", "2026-13-01"], 2, "Invalid argument"),
    (["--preset", PRESET, "--replay", DAY, "--from", "25:00"], 2, "HH:MM"),
    (["--preset", PRESET, "--replay", "2026-11-30"], 1, "هیچ بلوکی برای 2026-11-30"),
])
def test_cli_refusals(tmp_path, make_settings, args: list[str], code: int, fragment: str) -> None:
    data_dir = tmp_path / "data"
    _seed_cache(data_dir, day_frames())
    blocks = tmp_path / "blocks.csv"
    blocks.write_bytes(BLOCKS)
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    out = io.StringIO()
    assert live_system.run(["--system", "price_blocks", "--symbol", "XAUUSD.x", "--input", f"blocks={blocks}",
                            "--no-toast", *args], settings=settings, out=out, notifier=Recorder()) == code
    assert fragment in out.getvalue()


def test_cli_live_refuses_cleanly_when_mt5_is_not_connected(tmp_path, make_settings) -> None:
    class DownAdapter:
        shut = False

        def connect(self) -> Any:
            class S:
                state, server, login_masked, message = "error", None, None, "terminal not running"

            return S()

        def shutdown(self) -> None:
            DownAdapter.shut = True

    data_dir = tmp_path / "data"
    blocks = tmp_path / "blocks.csv"
    today = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d")
    blocks.write_bytes(blocks_csv([("X", 3800.0, 3799.0, "blue")], day=today))
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    out = io.StringIO()
    code = live_system.run(["--system", "price_blocks", "--preset", PRESET, "--symbol", "XAUUSD.x",
                            "--input", f"blocks={blocks}", "--no-toast"], settings=settings, out=out,
                           notifier=Recorder(), adapter=DownAdapter())
    assert code == 2 and "Could not attach to the MT5 terminal" in out.getvalue() and DownAdapter.shut


# ------------------------------------------------------------------------------ fresh start ("now")

@pytest.mark.parametrize("start", ["03:00", "09:07", "15:37"])
def test_fresh_start_ignores_the_morning_and_equals_backtest_from_start(tmp_path, start: str) -> None:
    frames = day_frames()
    started = pd.Timestamp(f"{DAY} {start}", tz="UTC")
    run_start = started.floor("15min")
    expected = run_system_backtest(GUARD, "XAUUSD.x", run_start, DAY_END, inputs={"blocks": BLOCKS},
                                   variant="V2-E", frames=frames)
    inputs = load_inputs(GUARD, {"blocks": BLOCKS})
    journal = Journal(Journal.dir_for(tmp_path, GUARD.name, DAY_DATE, replay=True), "t1", fresh=True)
    rec = Recorder()
    runner = LiveSystemRunner(GUARD, preset="V2-E", symbol="XAUUSD.x", inputs=inputs, day=DAY_DATE,
                              started_at=started, journal=journal, notifier=rec, replay=True, start_mode="now")
    run_replay(runner, ReplayFeed(frames, Timeframe.M15, DAY_DATE))
    assert runner.session.trades == expected.trades
    assert all(t.placed_at >= run_start for t in runner.session.trades)
    start_alert = next(c for c in rec.calls if c[0] == "start")
    assert "شروع تازه" in start_alert[2]


def test_cli_default_is_fresh_start() -> None:
    import inspect
    assert 'start_mode="day" if args.from_day_start else "now"' in inspect.getsource(live_system)


# ---------------------------------------------------------------------------- short toasts (2026-12-10)

class ToastRecorder:
    """Accepts the short toast text like ToastNotifier does."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, tuple[str, str] | None]] = []

    def notify(self, title: str, body: str, *, kind: str, toast: tuple[str, str] | None = None) -> None:
        self.calls.append((kind, title, body, toast))


@pytest.mark.parametrize("system, preset", [(SYSTEM, PRESET), (LimitLiveSystem(), "E")])
def test_windows_toasts_are_short_and_the_full_text_stays_in_the_journal(tmp_path, system, preset) -> None:
    rec = ToastRecorder()
    runner = make_runner(tmp_path, system=system, preset=preset, notifier=rec)
    run_replay(runner, ReplayFeed(day_frames(), Timeframe.M15, DAY_DATE))
    start = [c for c in rec.calls if c[0] == "start"]
    prefix = "[بازپخش] "  # replay marks every alert; a live session has no prefix
    assert start and start[0][3] == (prefix + "سیگنال‌دهی شروع شد", "")
    orders = [c for c in rec.calls if c[0] == "order"]
    assert orders
    kind = "Market" if preset == PRESET else "Limit"
    for _, title, body, toast in orders:
        assert toast is not None
        assert re.fullmatch(rf"{re.escape(prefix)}(Buy|Sell) {kind} XAUUSD\.x", toast[0]), toast
        assert re.fullmatch(r"نقطه ورود: \d+\.\d{2}( \(با تاخیر\))?", toast[1]), toast
        assert "حد ضرر" in body and "حد ضرر" not in toast[1]  # SL/TP only on the page
    for kind_, _, _, toast in rec.calls:
        if kind_ in ("start", "order", "exit", "cancel", "stop"):
            assert toast is not None and len(toast[0]) + len(toast[1]) < 80 + len(prefix)
    events = read_csv(runner.journal.dir / "events.csv")
    assert any("حد ضرر" in e["message_fa"] for e in events if e["event"] == "order")


def test_toast_without_body_and_toast_notifier_uses_the_short_text() -> None:
    script = toast_script("سیگنال‌دهی شروع شد", "")
    assert script.count("<text>") == 1
    commands: list[list[str]] = []
    out = io.StringIO()
    n = ToastNotifier(console=ConsoleNotifier(out=out, beep=None), runner=lambda cmd: commands.append(cmd) or 0,
                      background=False)
    n.notify("پیشنهاد ورود Buy XAUUSD.x", "ورود: ...\nحد ضرر: 1", kind="order",
             toast=("Buy Market XAUUSD.x", "نقطه ورود: 3766.00"))
    shown = base64.b64decode(commands[0][-1]).decode("utf-16-le")
    assert "Buy Market XAUUSD.x" in shown and "نقطه ورود: 3766.00" in shown and "حد ضرر" not in shown
    assert "پیشنهاد ورود Buy XAUUSD.x" in out.getvalue()  # the console keeps the full alert
