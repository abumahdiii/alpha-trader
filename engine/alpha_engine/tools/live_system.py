"""Live SUGGESTIONS of an order-based trading system (signal-only: it never places, modifies or checks an order).

Usage (from ``engine/``)::

    # live: attaches to the running, logged-in MT5 terminal (read-only), today's UTC day
    .venv\\Scripts\\python.exe -m alpha_engine.tools.live_system --system price_blocks --preset XAU-Blocks-Live1
        --symbol XAUUSD.x --input blocks=<today.csv> [--no-toast]

    # replay a cached day (no MT5 import, no connection); --from = simulated start time, --speed = s per M15 bar
    .venv\\Scripts\\python.exe -m alpha_engine.tools.live_system --system price_blocks --preset XAU-Blocks-Live1
        --symbol XAUUSD.x --input blocks=<csv> --replay 2026-12-03 [--from 09:00] [--speed 0] [--no-toast]

Only the system's live presets are accepted, and the inputs must be valid for the day (price blocks: at least one
block of that day). Console lines are English (the toast and the journal are Persian). Alerts: console + beep, plus a Windows toast unless ``--no-toast``. Journal:
``<data>/systems/<system>/live/<YYYY-MM-DD>/`` (replays: ``.../live/replay-<YYYY-MM-DD>/``). Ctrl+C stops and
prints the day summary. Exit code 0 = done, 1 = refused (inputs/data), 2 = bad arguments or MT5 unavailable.
See :mod:`alpha_engine.systems.live`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, TextIO

import pandas as pd

from ..config import Settings, get_settings
from ..data.cache import OhlcvCache
from ..data.symbols import validate_symbol_name
from ..logging_setup import configure_logging, get_logger, is_dev_mode
from ..systems.base import TradingSystem
from ..systems.live import (
    ConsoleNotifier,
    Journal,
    LiveRefused,
    LiveSystemRunner,
    Mt5Feed,
    Notifier,
    ReplayFeed,
    ToastNotifier,
    day_bounds,
    run_live,
    run_replay,
)
from ..systems.registry import UnknownSystemError, default_registry
from ..systems.runner import SystemRunError, load_frames, load_inputs
from .run_system import _safe_out

logger = get_logger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m alpha_engine.tools.live_system",
                                     description="Live suggestions of an order-based trading system (signal-only).")
    parser.add_argument("--system", required=True)
    parser.add_argument("--preset", required=True, help="a live preset of the system (e.g. XAU-Blocks-Live1)")
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--input", action="append", default=[], metavar="NAME=PATH[,PATH]")
    parser.add_argument("--replay", default=None, metavar="YYYY-MM-DD", help="replay a cached UTC day (no MT5)")
    parser.add_argument("--from", dest="from_time", default="00:00", metavar="HH:MM",
                        help="replay only: simulated start time (UTC); earlier bars are the warm-up")
    parser.add_argument("--from-day-start", action="store_true",
                        help="count the whole UTC day from 00:00 (old behaviour); default: start fresh at the start time")
    parser.add_argument("--speed", type=float, default=0.0, help="replay only: seconds to wait per M15 bar (0 = none)")
    parser.add_argument("--no-toast", action="store_true", help="console + beep only")
    return parser


def _parse_hm(text: str) -> pd.Timedelta:
    hh, sep, mm = text.partition(":")
    if not sep or not hh.isdigit() or not mm.isdigit() or not (0 <= int(hh) < 24 and 0 <= int(mm) < 60):
        raise ValueError(f"زمان باید به شکل HH:MM باشد: {text}")
    return pd.Timedelta(hours=int(hh), minutes=int(mm))


def run(argv: Sequence[str] | None = None, *, settings: Settings | None = None, out: TextIO | None = None,
        notifier: Notifier | None = None, adapter: Any = None) -> int:
    out = _safe_out(out or sys.stdout)
    args = build_parser().parse_args(argv)
    settings = settings or get_settings()
    configure_logging(settings)

    try:
        system = default_registry.get(args.system)
    except UnknownSystemError:
        print(f"Unknown system: {args.system} (available: {', '.join(default_registry.names())})", file=out)
        return 2
    if not isinstance(system, TradingSystem):
        print(f"{args.system} is not an order-based system; this tool cannot run it live.", file=out)
        return 2
    if args.preset not in system.live_presets:
        allowed = ", ".join(system.live_presets) or "none"
        print(f"Preset '{args.preset}' may not run live. Live presets of {system.name}: {allowed}.", file=out)
        return 2
    try:
        symbol = validate_symbol_name(args.symbol)
        replay_day = dt.date.fromisoformat(args.replay) if args.replay else None
        from_offset = _parse_hm(args.from_time)
    except ValueError as exc:
        print(f"Invalid argument: {exc}", file=out)
        return 2
    if args.speed < 0:
        print("--speed cannot be negative.", file=out)
        return 2
    sources: dict[str, list[Path]] = {}
    for item in args.input:
        name, sep, paths = item.partition("=")
        parts = [p.strip() for p in paths.split(",") if p.strip()]
        if not sep or not name.strip() or not parts:
            print(f"--input must look like NAME=PATH[,PATH...]: {item}", file=out)
            return 2
        sources.setdefault(name.strip(), []).extend(Path(p) for p in parts)
    try:
        loaded = load_inputs(system, {k: (v[0] if len(v) == 1 else v) for k, v in sources.items()})
    except SystemRunError as exc:
        print("Not run:", file=out)
        for message in exc.messages_fa:
            print(f"  - {message}", file=out)
        return 1

    console = ConsoleNotifier(out=out)
    notifier = notifier or (console if args.no_toast else ToastNotifier(console=console))
    cache = OhlcvCache(settings.data_dir)
    try:
        runner, symbol_spec = build_live_runner(system, preset=args.preset, symbol=symbol, inputs=loaded,
                                                settings=settings, notifier=notifier, replay_day=replay_day,
                                                from_offset=from_offset,
                                                start_mode="day" if args.from_day_start else "now")
    except LiveRefused as exc:
        print("Live run refused:", file=out)
        for message in exc.messages_fa:
            print(f"  - {message}", file=out)
        return 1
    if symbol_spec is None:
        print(f"Warning: no cached symbol spec for {symbol}; assuming point=0.01 and digits=2.", file=out)

    if replay_day is not None:
        return _replay(runner, system, cache, symbol, runner.day, args.speed, out)
    return _live(runner, system, settings, symbol, runner.day, out, adapter)


def build_live_runner(system: TradingSystem, *, preset: str, symbol: str, inputs: Any, settings: Settings,
                      notifier: Notifier, replay_day: dt.date | None = None,
                      from_offset: pd.Timedelta = pd.Timedelta(0), start_mode: str = "now",
                      now: pd.Timestamp | None = None,
                      overrides: dict[str, Any] | None = None, run_from: pd.Timestamp | None = None,
                      continues: tuple[str, ...] = (), day_carry_pnl: float = 0.0, day_limit_usd: float = 0.0,
                      day_start_balance: float | None = None,
                      day_group: str | None = None, entry_filter: Any = None,
                      entries_until: pd.Timestamp | None = None) -> tuple[LiveSystemRunner, Any]:
    """The runner + journal of one session, exactly as the CLI builds it (shared with the signals UI).

    Live: today's UTC day, started now, journal ``live/<day>/`` appended with session id ``HHMMSS``. Replay: the
    given day from ``00:00 + from_offset``, fresh journal ``live/replay-<day>/``, session id ``replay-HHMM``.
    ``day_carry_pnl`` / ``day_limit_usd`` / ``day_start_balance`` / ``day_group``: the shared daily account loss
    limit (0 = off) and the day-account group (None = this session starts its own), see
    :class:`LiveSystemRunner`. ``entry_filter``: the news pause (P9; None = off).
    ``entries_until``: end time of new entries (None = off). Raises :class:`LiveRefused`.
    Returns ``(runner, symbol_spec or None)``."""
    cache = OhlcvCache(settings.data_dir)
    spec_entry = cache.read_spec(symbol)
    symbol_spec = spec_entry[0] if spec_entry else None
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    day = replay_day or now.date()
    day_start, _ = day_bounds(day)
    started_at = day_start + from_offset if replay_day else now
    session_id = (now.strftime("%H%M%S") if not replay_day
                  else f"replay-{from_offset.components.hours:02d}{from_offset.components.minutes:02d}")
    journal = Journal(Journal.dir_for(settings.data_dir, system.name, day, replay=replay_day is not None), session_id,
                      fresh=replay_day is not None)
    runner = LiveSystemRunner(system, preset=preset, symbol=symbol, inputs=inputs, day=day, started_at=started_at,
                              journal=journal, notifier=notifier, symbol_spec=symbol_spec,
                              replay=replay_day is not None, start_mode=start_mode, overrides=overrides,
                              run_from=run_from, continues=continues, day_carry_pnl=day_carry_pnl,
                              day_limit_usd=day_limit_usd, day_start_balance=day_start_balance,
                              day_group=day_group, entry_filter=entry_filter, entries_until=entries_until)
    return runner, symbol_spec


def load_replay_frames(cache: OhlcvCache, system: TradingSystem, symbol: str, day: dt.date) -> Any:
    """Cached bars of ``day`` for a replay; raises :class:`SystemRunError` (Persian) when absent."""
    day_start, day_end = day_bounds(day)
    frames = load_frames(cache, symbol, system.timeframes, day_start, day_end)
    if frames[system.decision_timeframe].empty:
        raise SystemRunError([f"داده {symbol} برای روز {day.isoformat()} در کش نیست (تعطیل یا کش به‌روز نیست)."])
    return frames


def open_market(settings: Settings, adapter: Any, server: str | None, symbol: str) -> tuple[Any, str]:
    """``(MarketDataService, server symbol)`` of a CONNECTED terminal: the cache of its server, the server's name of
    ``symbol`` (mapped, else found in the terminal and remembered) and its stored spec."""
    from ..data import servers
    from ..market_data import MarketDataService
    from ..mt5_adapter import Mt5Error

    feed_symbol = symbol
    if not servers.is_legacy(server):
        servers.register_server(settings.data_dir, server)
        feed_symbol = servers.broker_symbol(settings.data_dir, server, symbol)
        if feed_symbol == symbol:  # nothing mapped yet: ask the terminal (read-only)
            try:
                found = adapter.find_symbol(symbol)
            except Mt5Error as exc:
                found = None
                logger.warning("symbol name of %s on %s unknown: %s", symbol, server, exc)
            if found:
                servers.remember_symbol(settings.data_dir, server, symbol, found)
                feed_symbol = found
    if is_dev_mode():
        logger.debug("live feed: server %s, cache %s, symbol %s -> %s", server, servers.server_slug(server) or "legacy",
                     symbol, feed_symbol)
    market = MarketDataService.create(settings, adapter, server=server, clock=adapter.clock,
                                      fit_symbol_name=None if servers.is_legacy(server) else feed_symbol)
    try:
        spec = adapter.symbol_spec(feed_symbol)
        market.cache.write_spec(spec, "mt5")
    except Mt5Error as exc:
        logger.warning("symbol spec %s unavailable: %s", feed_symbol, exc)
    return market, feed_symbol


def connect_live_feed(settings: Settings, system: TradingSystem, symbol: str, day: dt.date,
                      adapter: Any = None) -> tuple[Any, Any, Mt5Feed | None]:
    """Attach to the logged-in MT5 terminal (read-only) and build the live feed.

    The bars go to the cache of the terminal's SERVER (:mod:`alpha_engine.data.servers`: the SGB server keeps the
    legacy cache, every other server its own folder, offset fit and symbol name). ``symbol`` is the app's name; the
    feed reads the server's name of it (mapped in ``server.json``, else found in the terminal and remembered).

    Returns ``(adapter, status, feed)``; ``feed`` is None when the terminal is not connected (the caller reports
    ``status`` and must still call ``adapter.shutdown()``)."""
    from ..mt5_adapter import Mt5Adapter

    adapter = adapter or Mt5Adapter(settings)
    status = adapter.connect()
    if status.state != "connected":
        return adapter, status, None
    market, feed_symbol = open_market(settings, adapter, getattr(status, "server", None), symbol)
    return adapter, status, Mt5Feed(market, feed_symbol, system.timeframes, system.decision_timeframe, day,
                                    fill_tf=system.fill_timeframe)


def _replay(runner: LiveSystemRunner, system: TradingSystem, cache: OhlcvCache, symbol: str, day: dt.date,
            speed: float, out: TextIO) -> int:
    try:
        frames = load_replay_frames(cache, system, symbol, day)
    except SystemRunError as exc:
        print("Replay not run:", file=out)
        for message in exc.messages_fa:
            print(f"  - {message}", file=out)
        return 1
    print(f"Replay {system.name} / {runner.preset} on {symbol} {day.isoformat()} from "
          f"{runner.started_at:%H:%M} UTC (signal-only, no MT5 connection).", file=out)
    feed = ReplayFeed(frames, system.decision_timeframe, day)
    try:
        run_replay(runner, feed, speed=speed)
    except LiveRefused as exc:
        for message in exc.messages_fa:
            print(f"  - {message}", file=out)
        return 1
    except KeyboardInterrupt:
        runner.summary(final=False)
    print(f"Journal: {runner.journal.dir}", file=out)
    return 0


def _live(runner: LiveSystemRunner, system: TradingSystem, settings: Settings, symbol: str, day: dt.date,
          out: TextIO, adapter: Any) -> int:
    from ..mt5_adapter import Mt5Adapter

    adapter = adapter or Mt5Adapter(settings)
    try:
        adapter, status, feed = connect_live_feed(settings, system, symbol, day, adapter)
        print(f"MT5: state={status.state} server={status.server} login={status.login_masked} ({status.message})",
              file=out)
        if feed is None:
            print("Could not attach to the MT5 terminal; open it, log in and run again.", file=out)
            return 2
        print(f"Live suggestions {system.name} / {runner.preset} on {symbol} for {day.isoformat()} started "
              "(signal-only: no order is ever sent). Stop: Ctrl+C", file=out)
        try:
            run_live(runner, feed, clock=lambda: pd.Timestamp.now(tz="UTC"), out=out)
        except LiveRefused as exc:
            print("Live run refused:", file=out)
            for message in exc.messages_fa:
                print(f"  - {message}", file=out)
            return 1
        except KeyboardInterrupt:
            if is_dev_mode():
                logger.debug("live: Ctrl+C")
            if runner.warmed_up:
                runner.summary(final=False)
        print(f"Journal: {runner.journal.dir}", file=out)
        return 0
    finally:
        adapter.shutdown()


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
