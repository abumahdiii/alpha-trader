"""FastAPI app of the local signals UI (127.0.0.1 only; signal-only: no endpoint can place, modify or check an order).

Endpoints (JSON unless noted):

* ``GET /`` -- the single offline page (``static/index.html``: HTML + CSS + vanilla JS, no CDN);
* ``GET /api/status`` -- session state, MT5 state (masked login only), daily stop, virtual P&L today, next check,
  the shared daily account loss limit (``day_guard``);
* ``POST /api/blocks`` -- upload a blocks CSV (``multipart/form-data`` field ``file``, or the raw body with
  ``?filename=``); validated by the system's input loader, saved to ``data/systems/price_blocks/blocks/``;
  ``GET /api/blocks`` -- saved files with their day coverage;
* ``POST /api/session/start`` / ``POST /api/session/stop`` -- one session at a time (409 when busy);
* ``POST /api/session/refresh`` -- "check now": an immediate MT5 poll, then the status with the market picture;
* ``GET /api/settings`` / ``POST /api/settings`` -- the settings page (preset, block file, balance, risk budget, the
  ``console``);
* ``GET /api/consoles`` (MT5 terminals on this PC, no connection; which one is THE console) / ``POST
  /api/consoles/probe`` (account type of a running one, read-only, in a child process; :mod:`alpha_engine.consoles`) /
  ``POST /api/consoles/launch`` (open a discovered, closed console after the user's confirmation, wait for its login);
* ``GET /api/trade``, ``POST /api/trade/enable`` / ``off`` / ``forget`` -- the work mode (signal only / may trade) and the
  saved session permission (:mod:`alpha_engine.trade_permission`). ``off`` is the instant stop: it also closes what the
  running session has open in the account (:mod:`alpha_engine.trade_bridge`);
* ``GET /api/discipline`` -- account discipline (P10, :mod:`.discipline`): day / week / month loss caps and profit
  targets of the running session's account (else of the console's account, read only);
* ``GET /api/telegram`` (bot state: configured, running, queue, last error; never the token) /
  ``POST /api/telegram/test`` (queue a test message) -- the Telegram bot (:mod:`alpha_engine.telegram_bot`; on only
  with ``TELEGRAM_BOT_TOKEN`` + ``TELEGRAM_CHAT_ID`` in ``.env``). Its commands use the same start / stop / instant-stop
  paths as these endpoints;

One console does everything (safety rule section 1.3, user 2026-12-23): the settings' ``console`` (default: the xChief
console if one is found, else ``MT5_TERMINAL_PATH``) gives the live prices, the signals and, with the permission, the
orders. A live start on a closed console answers ``console_closed`` until the user confirms ``open_console``.
* ``GET /api/events?after=<seq>`` -- new alerts and console lines;
* ``GET /api/suggestions?date=&mode=live|replay`` -- the day's suggestions + virtual outcome + tracking;
* ``POST /api/track`` -- the user's own record of a suggestion (``live/tracking.csv``, upsert);
* ``GET /api/summary?from=&to=`` -- per day / per ISO week, virtual vs actual;
* ``GET /api/export.csv?from=&to=`` -- one CSV joining suggestions, outcome and tracking;
* ``GET /api/report`` / ``GET /api/report.csv`` -- the account report (P2): date + hour-of-day filters in the page's
  zone, virtual vs real side by side (:mod:`.report_api`; the real column reads the console's deal history read-only);
* ``GET /api/calendar`` (+ ``/api/user/calendar`` for users), ``GET``/``POST /api/calendar/settings``, ``POST
  /api/calendar/refresh`` -- the economic calendar (P9, :mod:`.calendar_api`): events in the page's zone, warnings
  before high-impact events, the optional news pause of new signals;
* ``GET /api/ai`` (+ ``/api/ai/settings``, ``/api/ai/key``, ``/api/ai/key/clear``, ``/api/ai/test``, ``/api/ai/run``,
  ``/api/ai/analyses``, ``/api/ai/compare``) -- the AI news analysis (P13, :mod:`.ai_api`): may only make the live
  system more cautious; off until a provider key is set; default mode shadow (record only);
* ``GET /api/days`` / ``GET /api/day?date=`` -- the merged journal (user 2026-12-18): live journal days, and one day's
  sessions (start/end, preset, how each ended, counts, P&L) + suggestions + raw events (no replays / backtests);
* bars for the backtest days (user 2026-12-24): ``GET /api/backtests/servers`` (caches on this PC), ``GET
  /api/backtests/coverage?from=&to=&server=`` (which days lack bars / a block file), ``POST /api/backtests/data``
  (fill the cache of the console's own server for the chosen days, read-only child process, or ``console_closed``),
  ``GET /api/backtests/data`` (progress);
* backtests of past days (user 2026-12-18; offline, silent, independent of the live session):
  ``GET /api/backtests/day-info?date=`` (cache coverage + block files), ``POST /api/backtests`` (start a job: days x
  presets; 409 when one runs), ``GET /api/backtests/job``, ``POST /api/backtests/job/cancel``,
  ``GET /api/backtests?from=&to=&preset=`` (history), ``GET /api/backtests/aggregate?from=&to=&presets=&dedupe=``,
  ``GET /api/backtests/compare?run_ids=``, ``GET /api/backtests/export.csv``, ``GET``/``DELETE /api/backtests/{id}``.

POST requests that carry a browser ``Origin`` other than this local host (or the page's own host, on a server) are
refused (403), so a web page open in the same browser cannot start/stop sessions or write tracking rows behind the
user's back.

Accounts (P7, :mod:`alpha_engine.users`): every route above is ADMIN-only; ``/login``, ``/app`` (user panel) and
``/api/user/*`` / ``/api/admin/*`` / ``/api/auth/*`` come from :mod:`alpha_engine.users.web`, and one middleware
(:func:`alpha_engine.users.auth.install_access`) checks the role of every request (default deny) and the CSRF token.
On 127.0.0.1 with no admin account the page stays today's single-user page (local admin, no login).
"""

from __future__ import annotations

import datetime as dt
import email.parser
import email.policy
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from .. import consoles
from ..ai_news import AiNewsService
from ..ai_news.keys import env_keys
from ..config import Settings, get_settings
from ..data.servers import has_series, known_servers, pick_backtest_server
from ..data.symbols import validate_symbol_name
from ..econ_calendar import EconomicCalendar
from ..fetch_bars import BarsFetcher, FetchError
from ..logging_setup import get_logger, is_dev_mode
from ..telegram_bot import BotActions, TelegramBot, create_bot
from ..trade_permission import MAY_TRADE, PermissionRefused, TradePermission
from ..users import AuthService, build_auth
from ..users.auth import install_access
from ..users.notify import UserFanout
from ..users.web import install_routes, link_telegram
from . import backtests as bt
from . import ai_api, calendar_api, report_api, store
from . import discipline
from .backtest_jobs import BacktestManager
from .discipline_rules import DisciplineSettings
from .worker import SessionManager, StartRefused, today_utc

logger = get_logger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
MAX_UPLOAD = 5 * 1024 * 1024


# ------------------------------------------------------------------------------------------------ models

class StartRequest(BaseModel):
    preset: str
    blocks_file: str
    mode: Literal["live", "replay"] = "live"
    replay_date: str | None = None
    from_: str | None = Field(default=None, alias="from")
    symbol: str | None = None
    initial_balance: float | None = Field(default=None, ge=1.0, le=1e9)
    max_open_risk_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    resume: Literal["fresh", "continue", "ask"] = "fresh"
    # which account the session is for when the shared daily limit is on and the day had sessions already:
    # "ask" (default: answer with day_account_choice), "new" (another account, from zero) or a day group id
    day_account: str = Field(default="ask", min_length=1, max_length=64)
    # may this live session trade? "no" (default) = signal only, "ask" = answer with trade_choice unless saved
    trade: Literal["no", "ask", "yes"] = "no"
    # with "yes": save the permission for later sessions of the same account (None = the remembered tick, default on)
    trade_remember: bool | None = None
    open_console: bool = False  # the user confirmed: open the closed console, wait for its login, then start

    model_config = {"populate_by_name": True}


class SettingsRequest(DisciplineSettings):  # + the account-discipline limits (P10)
    preset: str | None = None
    blocks_file: str | None = None
    display_tz: str | None = None
    initial_balance: float | None = Field(default=None, ge=1.0, le=1e9)
    max_open_risk_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    risk_pct: float | None = None  # risk per signal (validated in store.write_ui_settings)
    ladder_step: float | None = None  # fixed-step ladder (Live3-S2), validated in the store
    ladder_sl_step: float | None = None
    ladder_ratio: float | None = None
    pending_arm: float | None = None  # no-confirmation entry (Live3-NC), validated in the store
    pending_near_pct: float | None = None
    # session auto-stop rules (validated in store.write_ui_settings)
    stop_consec_enabled: bool | None = None
    stop_consec_count: float | None = None
    stop_losses_enabled: bool | None = None
    stop_losses_count: float | None = None
    stop_loss_pct_enabled: bool | None = None
    stop_loss_pct: float | None = None
    stop_profit_pct_enabled: bool | None = None
    stop_profit_pct: float | None = None
    # shared daily account loss limit (% of the day-start balance) + worst-case check with open risk
    day_loss_pct_enabled: bool | None = None
    day_loss_pct: float | None = None
    day_open_risk_enabled: bool | None = None
    no_hedge_enabled: bool | None = None  # account rule "no hedging" (user 2026-12-18)
    entry_end_enabled: bool | None = None  # no new entry after this local time (user 2026-12-25)
    entry_end_local: str | None = Field(default=None, max_length=5)
    notify_toast_enabled: bool | None = None  # notifications (user 2026-12-18)
    notify_browser_enabled: bool | None = None
    notify_sound_enabled: bool | None = None
    telegram_signal_enabled: bool | None = None  # Telegram messages, one tick per kind (P3)
    telegram_action_enabled: bool | None = None
    telegram_result_enabled: bool | None = None
    telegram_session_enabled: bool | None = None
    telegram_summary_enabled: bool | None = None
    telegram_trade_enabled: bool | None = None
    telegram_calendar_enabled: bool | None = None  # calendar warnings (P9)
    telegram_ai_enabled: bool | None = None  # AI news decisions (P13)
    console: str | None = Field(default=None, max_length=500)  # path of a discovered console; "" = the default
    trade_save_default: bool | None = None  # the "save for later sessions" tick (one initial permission)


class TradeEnableRequest(BaseModel):
    """What the user saw and confirmed; compared with a fresh probe of the console."""

    confirmed: bool
    trade_mode: str = Field(max_length=20)
    login_masked: str = Field(max_length=40)
    save: bool | None = None  # save for later sessions (None = the remembered tick, default on)


class ConsoleProbeRequest(BaseModel):
    path: str = Field(min_length=1, max_length=500)


class ConsoleLaunchRequest(BaseModel):
    path: str | None = Field(default=None, max_length=500)  # None = the effective console


class BacktestRequest(BaseModel):
    from_date: str
    to_date: str | None = None
    presets: list[str] = Field(min_length=1, max_length=20)
    start_local: str | None = Field(default=None, max_length=5)  # HH:MM in the settings page's time zone
    end_local: str | None = Field(default=None, max_length=5)
    keep_open: bool = False  # after end_local: no new entry, open positions run on (user 2026-12-25)
    blocks_pref: Literal["channel", "oi", "file"] = "channel"
    blocks_file: str | None = Field(default=None, max_length=200)
    symbol: str | None = None
    server: str | None = Field(default=None, max_length=100)  # whose cache (None = xChief if cached, else SGB)


class BarsFetchRequest(BaseModel):
    from_date: str
    to_date: str | None = None
    symbol: str | None = None
    server: str | None = Field(default=None, max_length=100)  # must be the console's server when given


class TrackRequest(BaseModel):
    date: str
    session_id: str
    order_id: str
    status: Literal["taken", "skipped", "closed", "pending"]
    actual_entry: float | None = None
    actual_sl: float | None = None
    actual_tp: float | None = None
    actual_exit: float | None = None
    actual_pnl_usd: float | None = None
    actual_volume: float | None = Field(default=None, gt=0.0, le=1000.0)
    note: str | None = Field(default=None, max_length=2000)


class Mt5State(BaseModel):
    state: str
    login_masked: str | None = None


class StatusResponse(BaseModel):
    running: bool
    system: str
    signal_only: bool
    live_presets: list[str]
    preset_titles_fa: dict[str, str]
    preset_names_fa: dict[str, str] = {}  # short Persian names (2026-12-11)
    preset_hints_fa: dict[str, str] = {}
    default_symbol: str
    now_utc: str
    mt5: Mt5State
    last_seq: int
    mode: str | None = None
    preset: str | None = None
    preset_title_fa: str | None = None
    symbol: str | None = None
    day: str | None = None
    blocks_file: str | None = None
    session_id: str | None = None
    started_at_utc: str | None = None
    ended_at_utc: str | None = None
    ended_reason: str | None = None
    message_fa: str | None = None
    last_poll_utc: str | None = None
    next_check_utc: str | None = None
    last_error: str | None = None
    polls: int = 0
    daily_stop: bool = False
    choice_needed: dict[str, Any] | None = None  # start refused until the user picks continue/fresh
    trade_choice: dict[str, Any] | None = None  # start waits for "may this session trade?" ({available, account, ...})
    trade_session: dict[str, Any] | None = None  # account the running session may trade on (None = signal only)
    trade_live: dict[str, Any] | None = None  # real orders of the current/last permitted session (TradeBridge.view)
    day_account_choice: dict[str, Any] | None = None  # start waits for "which account?" ({pct, groups: [...]})
    console_closed: dict[str, Any] | None = None  # start waits for "open the console?" ({path, name, message_fa})
    console: str | None = None  # path of the live session's console (None = MT5_TERMINAL_PATH / replay)
    daily_stop_days: list[str] = []
    virtual_pnl_today: float = 0.0
    suggestions_today: int = 0
    processed_until_utc: str | None = None
    market: dict[str, Any] | None = None
    overrides: dict[str, Any] = {}
    # shared daily account loss limit: {enabled, pct, base, limit_usd, carry_pnl, session_pnl, used_usd, left_usd,
    # stopped}; used_usd > 0 = loss of the day so far (earlier sessions + this one, closed)
    day_guard: dict[str, Any] = {"enabled": False}
    # account discipline (P10): {enabled, account, zone, warn_pct, held, reasons_fa, rows: [{period, rule, label_fa,
    # key, start_utc, end_utc, unit, value, base, limit_usd, pnl, used, progress, state: ok|warn|reached, latched}]}
    discipline: dict[str, Any] = {"enabled": False}


class BlocksUploadResponse(BaseModel):
    ok: bool
    name: str
    replaced: bool
    blocks_total: int
    blocks_today: int
    days: list[str]
    messages_fa: list[str]


class BlocksFile(BaseModel):
    name: str
    size: int
    modified_utc: str
    ok: bool
    blocks_total: int
    blocks_today: int
    days: list[str]
    first_day: str | None = None
    last_day: str | None = None
    messages_fa: list[str]


class EventsResponse(BaseModel):
    last_seq: int
    events: list[dict[str, Any]]


class SuggestionsResponse(BaseModel):
    date: str
    mode: str
    suggestions: list[dict[str, Any]]


class TrackResponse(BaseModel):
    ok: bool
    replaced: bool
    row: dict[str, Any]


class SummaryResponse(BaseModel):
    from_: str = Field(alias="from")
    to: str
    days: list[dict[str, Any]]
    weeks: list[dict[str, Any]]
    total: dict[str, Any]
    real: list[dict[str, Any]] = []  # the program's own orders, per account

    model_config = {"populate_by_name": True}


# ----------------------------------------------------------------------------------------------- helpers

def _bad(messages: list[str], code: int = 400) -> HTTPException:
    return HTTPException(status_code=code, detail={"messages_fa": messages})


def _origin_ok(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin or origin == "null":
        return origin is None
    parts = urlsplit(origin)
    host = parts.hostname or ""
    # a server (P7): the page's own address is same-origin, e.g. Origin https://signals.example == Host
    return host in LOCAL_HOSTS or (bool(parts.netloc) and parts.netloc == request.headers.get("host"))


def _parse_multipart(content_type: str, body: bytes) -> tuple[str | None, bytes] | None:
    """The first file part of a ``multipart/form-data`` body (stdlib only: no python-multipart needed)."""
    head = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1")
    msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(head + body)
    if not msg.is_multipart():
        return None
    for part in msg.iter_parts():
        if part.get_param("name", header="content-disposition") in ("file", "blocks") or part.get_filename():
            payload = part.get_payload(decode=True)
            return part.get_filename(), payload if isinstance(payload, bytes) else b""
    return None


def _range(from_: str | None, to: str | None) -> tuple[dt.date, dt.date]:
    end = store.parse_day(to, default=today_utc())
    start = store.parse_day(from_, default=end - dt.timedelta(days=30))
    return start, end


# ------------------------------------------------------------------------------------------------- app

def discover_default() -> list[consoles.Console]:
    """The MT5 consoles of this PC (a live start asks for them every time)."""
    return consoles.discover()


def default_calendar(settings: Settings) -> EconomicCalendar:
    """The economic calendar of ``data/calendar/`` with the real network (the tests replace this function)."""
    return EconomicCalendar(settings.data_dir)


def create_app(settings: Settings | None = None, manager: SessionManager | None = None,
               backtests: BacktestManager | None = None, *,
               discover_consoles: Callable[[], list[consoles.Console]] | None = None,
               probe_console: Callable[[consoles.Console], dict[str, Any]] = consoles.probe,
               launcher: consoles.ConsoleLauncher | None = None,
               telegram_factory: Callable[[BotActions], TelegramBot | None] | None = None,
               deals_source: report_api.DealsSource | None = None,
               auth: AuthService | None = None, calendar: EconomicCalendar | None = None,
               ai: AiNewsService | None = None, fetcher: BarsFetcher | None = None) -> FastAPI:
    """``telegram_factory`` (tests): builds the bot from its actions; default = from ``.env`` (None when unset).
    ``deals_source`` (tests): the console's read-only deal history for the report; default = a child process.
    ``auth``: the accounts (default: :func:`alpha_engine.users.build_auth` of ``settings``).
    ``calendar`` (tests): the economic calendar (default: :func:`default_calendar`; its thread runs in the lifespan).
    ``ai`` (tests): the AI news analysis (default: from ``settings`` with the real network; its thread runs in the
    lifespan and calls nothing until a provider key is set)."""
    discover_consoles = discover_consoles or discover_default  # looked up now: the tests hide this PC's consoles
    settings = settings or get_settings()
    mgr = manager or SessionManager(settings)
    btm = backtests or BacktestManager(settings, mgr.system)
    bars = fetcher or BarsFetcher(settings.data_dir)
    launch = launcher or consoles.ConsoleLauncher(discover=discover_consoles, probe=probe_console)
    bot: TelegramBot | None = None
    cal = calendar or default_calendar(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if bot is not None:
            mgr.log.subscribe(bot.on_event)
            bot.start()
        cal.start()
        ai_news.start()
        yield
        ai_news.stop()
        cal.stop()
        btm.cancel()
        bars.stop()
        mgr.stop(timeout=10.0)
        if bot is not None:
            mgr.log.unsubscribe(bot.on_event)
            bot.stop()

    app = FastAPI(title="Alpha Trader — signals UI", version="1.0", lifespan=lifespan, docs_url=None,
                  redoc_url=None, openapi_url="/api/openapi.json")
    app.state.manager = mgr
    app.state.backtests = btm
    data_dir = Path(settings.data_dir)
    system = mgr.system
    permission = TradePermission(store.live_dir(data_dir, system.name) / "trade_permission.json",
                                 discover=discover_consoles, probe=probe_console)
    auth = auth or build_auth(settings)
    app.state.auth = auth

    # role (default admin) + CSRF in front of every route; registered before the Origin guard, so the guard (outermost)
    # still answers a foreign Origin with 403 first
    install_access(app, auth)

    app.include_router(report_api.report_router(
        settings, data_dir, system.name,
        deals_source or report_api.default_deals_source(settings, data_dir, system.name, discover_consoles)))
    app.include_router(calendar_api.calendar_router(cal, data_dir, system.name))
    app.state.calendar = cal
    calendar_api.wire_calendar(cal, log=mgr.log, notifier=mgr.new_notifier, sessions=mgr, backtests=btm,
                               data_dir=data_dir, system=system.name)

    # ------------------------------------------------------------------------------ AI news (P13)
    def ai_context() -> dict[str, Any]:
        """What the analysis may know about the system: the running live session's preset (else the saved one) and
        the last bid."""
        st = mgr.status()
        live = bool(st.get("running")) and st.get("mode") == "live"
        preset = st.get("preset") if live else store.read_ui_settings(data_dir, system.name).get("preset")
        return {"preset": preset, "running": live, "price": (st.get("market") or {}).get("bid") if live else None}

    def ai_announce(title: str, body: str, alert: bool, data: dict[str, Any]) -> None:
        mgr.log.add("ai", title, body, session_id=None, alert=alert, short=[title, ""], data=data)

    ai_news = ai or AiNewsService(data_dir, system=system.name, env_keys=env_keys(settings),
                                  env_base_url=settings.ai_openai_base_url, calendar=cal, context=ai_context,
                                  zone_name=lambda: str(store.read_ui_settings(data_dir, system.name).get("display_tz")
                                                        or "Asia/Tehran"),
                                  announce=ai_announce)
    if ai is not None:  # an injected service (tests) gets the app's hooks unless it has its own
        ai.calendar = ai.calendar if ai.calendar is not None else cal
        ai.announce = ai.announce or ai_announce
    app.state.ai = ai_news
    pause_factory = mgr.entry_filter_factory
    mgr.entry_filter_factory = lambda: ai_news.session_filter(pause_factory() if pause_factory else None)
    app.include_router(ai_api.ai_router(ai_news, data_dir, system.name))

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Response:
        if request.method not in ("GET", "HEAD", "OPTIONS") and not _origin_ok(request):
            return JSONResponse({"detail": {"messages_fa": ["درخواست از مبدأ غیرمحلی پذیرفته نمی‌شود."]}},
                                status_code=403)
        response = await call_next(request)
        if is_dev_mode() and request.url.path.startswith("/api/") and request.url.path != "/api/events":
            logger.debug("signals ui %s %s -> %s", request.method, request.url.path, response.status_code)
        return response


    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html; charset=utf-8",
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/status", response_model=StatusResponse)
    def status() -> dict[str, Any]:
        return mgr.status()

    @app.post("/api/blocks", response_model=BlocksUploadResponse)
    async def upload_blocks(request: Request, filename: str | None = Query(default=None)) -> dict[str, Any]:
        body = await request.body()
        if len(body) > MAX_UPLOAD + 64 * 1024:
            raise _bad(["فایل بلوک‌ها بزرگ‌تر از ۵ مگابایت است."], 413)
        ctype = request.headers.get("content-type", "")
        name, data = filename, body
        if ctype.startswith("multipart/form-data"):
            part = _parse_multipart(ctype, body)
            if part is None:
                raise _bad(["فایلی در درخواست نیست (فیلد file)."])
            name, data = part[0] or filename, part[1]
        try:
            return store.save_blocks(data_dir, system, data, name, today_utc())
        except store.StoreError as exc:
            raise _bad(exc.messages_fa) from None

    @app.get("/api/blocks", response_model=list[BlocksFile])
    def blocks() -> list[dict[str, Any]]:
        return store.list_blocks(data_dir, system, today_utc())

    def _console(saved: dict[str, Any], rows: list[consoles.Console] | None = None) -> dict[str, Any]:
        return consoles.pick_console(str(saved.get("console") or ""),
                                     discover_consoles() if rows is None else rows, settings.mt5_terminal_path)

    def _open_console(req: StartRequest, saved: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
        """``(console path, console_closed question)`` of a live start; a closed console is opened only when the
        user confirmed it (``open_console``)."""
        picked = _console(saved)
        if picked["missing"]:
            raise _bad(["کنسول انتخاب‌شده روی سیستم پیدا نشد؛ در تنظیمات کنسول را دوباره انتخاب کنید."])
        found = picked["console"]
        if found is None or found.running:
            return (found.path if found else None), None
        if not req.open_console:
            return None, {"path": found.path, "name": found.name,
                          "message_fa": f"کنسول «{found.name}» باز نیست. باز شود؟"}
        result = launch.launch(found.path)
        if not result["ok"]:
            raise _bad([result["error_fa"]])
        mgr.log.add("session", f"کنسول «{found.name}» باز شد.", "")
        return found.path, None

    def start_session(req: StartRequest, gate: Callable[[], tuple[dict[str, Any] | None, dict[str, Any] | None]]
                      ) -> dict[str, Any]:
        """The one start path (page and Telegram); raises :class:`StartRefused`. A live start on a closed console
        answers ``console_closed`` unless the user confirmed ``open_console``."""
        saved = store.read_ui_settings(data_dir, system.name)
        console: str | None = None
        if req.mode == "live" and not mgr.running():
            console, closed = _open_console(req, saved)
            if closed is not None:
                return {**mgr.status(), "console_closed": closed}

        def console_gate() -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
            view = permission.view()  # one console: the permission must belong to the console of the prices
            if (req.trade != "no" and view["mode"] == MAY_TRADE and console
                    and consoles.path_key(view["console"]) != consoles.path_key(console)):
                return None, {"available": False, "account": view["account"],
                              "reason_fa": "«اجازه معامله» برای کنسول دیگری است؛ در تنظیمات دوباره تایید کنید."}
            return gate()

        # P13: an applied AI decision may LOWER the preset of a NEW live session, never raise it ("continue" keeps the
        # continued session's preset: its orders and positions belong to it)
        if req.mode == "live" and not mgr.running() and req.resume != "continue":
            lowered, note = ai_news.preset_for_start(req.preset)
            if lowered != req.preset:
                req = req.model_copy(update={"preset": lowered})
                mgr.log.add("ai", note or "", "", alert=True, short=[note or "", ""], data={"preset": lowered})
        overrides = store.session_overrides(system, req.preset, saved,
                                            {"initial_balance": req.initial_balance,
                                             "max_open_risk_pct": req.max_open_risk_pct})
        result = mgr.start(preset=req.preset, blocks_file=req.blocks_file, mode=req.mode,
                           replay_date=req.replay_date, from_time=req.from_, symbol=req.symbol, overrides=overrides,
                           resume=req.resume,
                           day_loss_pct=float(saved["day_loss_pct"]) if saved.get("day_loss_pct_enabled") else None,
                           day_account=req.day_account, trade_gate=console_gate, console=console,
                           entry_end=((str(saved["entry_end_local"]), str(saved.get("display_tz") or "Asia/Tehran"))
                                      if saved.get("entry_end_enabled") else None),
                           account_hint=permission.account_hint(console) if req.mode == "live" else None)
        if mgr.trade_permission is not None and permission.view()["mode"] != MAY_TRADE:
            mgr.revoke_trade()  # switched off in the instant between the gate and the start
            return mgr.status()
        return result

    def instant_stop() -> bool:
        """The page's "instant stop" (and Telegram's /panic): signal only from now on, also for the running session;
        True when the running session had a permission."""
        permission.disable()
        return mgr.revoke_trade()

    def _save_tick(explicit: bool | None) -> bool:
        """The "save for later sessions" tick: the user's choice now (remembered for the next time), else the last one
        (default on: one initial permission is enough)."""
        if explicit is None:
            return bool(store.read_ui_settings(data_dir, system.name).get("trade_save_default", True))
        try:
            store.write_ui_settings(data_dir, system.name, {"trade_save_default": bool(explicit)})
        except store.StoreError:
            if is_dev_mode():
                logger.debug("signals ui: save tick not remembered (settings unreadable)")
        return bool(explicit)

    @app.post("/api/session/start", response_model=StatusResponse)
    def start(req: StartRequest) -> dict[str, Any]:
        remember = _save_tick(req.trade_remember) if req.trade == "yes" else False
        try:
            return start_session(req, lambda: permission.session_gate(req.trade, remember=remember))
        except StartRefused as exc:
            raise _bad(exc.messages_fa, exc.status_code) from None

    @app.post("/api/session/refresh", response_model=StatusResponse)
    def refresh() -> dict[str, Any]:
        return mgr.refresh()

    @app.get("/api/settings")
    def get_ui_settings() -> dict[str, Any]:
        return store.read_ui_settings(data_dir, system.name)

    @app.post("/api/settings")
    def set_ui_settings(req: SettingsRequest) -> dict[str, Any]:
        if req.preset is not None and req.preset not in system.live_presets:
            raise _bad([f"نسخه «{req.preset}» برای لایو مجاز نیست."])
        if req.console:  # only a terminal found on this PC, never an arbitrary program path
            found = consoles.find(req.console, discover_consoles())
            if found is None:
                raise _bad(["این کنسول روی سیستم پیدا نشد؛ فهرست کنسول‌ها را تازه کنید."])
            req.console = found.path
        try:
            saved = store.write_ui_settings(data_dir, system.name, req.model_dump())
        except store.StoreError as exc:
            raise _bad(exc.messages_fa) from None
        if req.console is not None:
            picked = _console(saved)["console"]  # "" = the default console: the permission may still be its own
            if permission.console_changed(picked.path if picked else ""):
                mgr.revoke_trade()  # the permission belonged to the other console
        return saved

    @app.get("/api/consoles")
    def list_consoles() -> dict[str, Any]:
        """MT5 consoles on this PC (no connection). ``is_console`` marks THE console (prices, signals, orders):
        the saved one, else the default (``source``: setting / xchief / env)."""
        rows = discover_consoles()
        saved = str(store.read_ui_settings(data_dir, system.name)["console"])
        picked = _console({"console": saved}, rows)
        chosen = picked["console"]
        return {"consoles": [{**c.to_dict(), "is_console": chosen is not None
                              and consoles.path_key(c.path) == consoles.path_key(chosen.path)} for c in rows],
                "console": saved, "effective": chosen.to_dict() if chosen else None, "source": picked["source"],
                "console_missing": picked["missing"], "legacy_env_console": settings.mt5_terminal_path}

    @app.post("/api/consoles/probe")
    def probe_account(req: ConsoleProbeRequest) -> dict[str, Any]:
        """Account type of one RUNNING console (read-only, separate process; masked login)."""
        found = consoles.find(req.path, discover_consoles())
        if found is None:
            raise _bad(["این کنسول روی سیستم پیدا نشد؛ فهرست کنسول‌ها را تازه کنید."])
        return {k: v for k, v in probe_console(found).items() if k != "account_key"}

    @app.post("/api/consoles/launch")
    def launch_console(req: ConsoleLaunchRequest) -> dict[str, Any]:
        """Open a CLOSED, discovered console (the user confirmed it) and wait until its account is logged in."""
        path = req.path
        if not path:
            picked = _console(store.read_ui_settings(data_dir, system.name))["console"]
            path = picked.path if picked else ""
        result = launch.launch(path)
        if not result["ok"]:
            raise _bad([result["error_fa"]])
        return result

    @app.get("/api/trade")
    def trade_view() -> dict[str, Any]:
        return permission.view()

    @app.post("/api/trade/enable")
    def trade_enable(req: TradeEnableRequest) -> dict[str, Any]:
        if not req.confirmed:
            raise _bad(["برای روشن کردن «اجازه معامله» باید نوع حساب را تایید کنید."])
        saved = store.read_ui_settings(data_dir, system.name)
        picked = _console(saved)["console"]
        try:
            view = permission.enable(picked.path if picked else "", confirmed_type=req.trade_mode,
                                     login_masked=req.login_masked, save=_save_tick(req.save))
        except PermissionRefused as exc:
            raise _bad([exc.message_fa]) from None
        if not saved["console"]:  # the default console is pinned: a later default can never move the permission
            try:
                store.write_ui_settings(data_dir, system.name, {"console": view["console"]})
            except store.StoreError as exc:
                raise _bad(exc.messages_fa) from None
        return view

    @app.post("/api/trade/off")
    def trade_off() -> dict[str, Any]:
        """Instant stop: signal only from now on, also for the running session."""
        instant_stop()
        return permission.view()

    @app.post("/api/trade/forget")
    def trade_forget() -> dict[str, Any]:
        """Drop the saved session permission: the next session asks again (the running one keeps its answer)."""
        return permission.set_saved(False)

    @app.post("/api/session/stop", response_model=StatusResponse)
    def stop() -> dict[str, Any]:
        return mgr.stop()

    @app.get("/api/events", response_model=EventsResponse)
    def events(after: int = Query(default=0, ge=0)) -> dict[str, Any]:
        return {"last_seq": mgr.log.last_seq, "events": mgr.log.since(after)}

    @app.get("/api/suggestions", response_model=SuggestionsResponse)
    def suggestions(date: str | None = None, mode: Literal["live", "replay"] = "live") -> dict[str, Any]:
        try:
            day = store.parse_day(date, default=today_utc())
        except store.StoreError as exc:
            raise _bad(exc.messages_fa) from None
        rows = store.day_suggestions(data_dir, system.name, day, replay=mode == "replay")
        return {"date": day.isoformat(), "mode": mode, "suggestions": rows}

    @app.get("/api/suggestion")
    def suggestion(date: str, session_id: str, order_id: str,
                   mode: Literal["live", "replay"] = "live") -> dict[str, Any]:
        try:
            day = store.parse_day(date)
        except store.StoreError as exc:
            raise _bad(exc.messages_fa) from None
        try:
            return store.suggestion_detail(data_dir, system.name, day, session_id, order_id,
                                           replay=mode == "replay")
        except store.StoreError as exc:
            raise _bad(exc.messages_fa, 404) from None

    @app.post("/api/track", response_model=TrackResponse)
    def track(req: TrackRequest) -> dict[str, Any]:
        try:
            row = store.upsert_tracking(data_dir, system.name, req.model_dump())
        except store.StoreError as exc:
            raise _bad(exc.messages_fa) from None
        replaced = bool(row.pop("replaced"))
        mgr.discipline_touch()  # a reported result counts for the account's limits
        return {"ok": True, "replaced": replaced, "row": row}

    @app.get("/api/discipline")
    def discipline_view() -> dict[str, Any]:
        """Limits of the running live session's account; without one, of the account the next session on the console
        would count for (read only: no warning is given from here)."""
        st = mgr.status()
        if st["running"] and st.get("mode") == "live":
            return st["discipline"]
        saved = store.read_ui_settings(data_dir, system.name)
        picked = _console(saved)["console"]
        path = picked.path if picked else None
        hint = permission.account_hint(path)
        return {**discipline.preview(data_dir, system.name, discipline.account_key(hint[0] if hint else None, path),
                                     saved, float(saved.get("initial_balance") or 1000.0)),
                "account_fa": (hint[1] if hint else None) or "حساب این کنسول (فقط سیگنال)"}

    @app.get("/api/summary", response_model=SummaryResponse, response_model_by_alias=True)
    def summary(from_: str | None = Query(default=None, alias="from"), to: str | None = None) -> dict[str, Any]:
        try:
            start, end = _range(from_, to)
            return store.summary(data_dir, system.name, start, end)
        except store.StoreError as exc:
            raise _bad(exc.messages_fa) from None

    @app.get("/api/export.csv")
    def export(from_: str | None = Query(default=None, alias="from"), to: str | None = None) -> Response:
        try:
            start, end = _range(from_, to)
            data = store.export_csv(data_dir, system.name, start, end)
        except store.StoreError as exc:
            raise _bad(exc.messages_fa) from None
        name = f"price_blocks_signals_{start.isoformat()}_{end.isoformat()}.csv"
        return Response(data, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    # ------------------------------------------------------------------------------------- Telegram (P3)
    def telegram_start(preset: str, resume: str, day_account: str) -> dict[str, Any]:
        """/start: the page's start path with the saved block file; trading only with a SAVED permission of the
        same account, otherwise signal only (Telegram never answers the "may this session trade?" question)."""
        blocks_file = store.read_ui_settings(data_dir, system.name).get("blocks_file")
        if not blocks_file:
            return {"refused": ["فایل بلوک انتخاب نشده است؛ فایل را همین‌جا بفرستید یا در صفحه انتخاب کنید."]}
        note: dict[str, str] = {}

        def gate() -> tuple[dict[str, Any] | None, None]:
            granted, question = permission.session_gate("ask")
            if question is not None:
                note["fa"] = ("اجازه معامله برای سشن‌ها ذخیره نشده است؛ جلسه فقط با سیگنال است."
                              if question.get("available") else
                              f"معامله ممکن نیست ({question.get('reason_fa')})؛ جلسه فقط با سیگنال است.")
            return granted, None

        try:
            req = StartRequest(preset=preset, blocks_file=blocks_file, resume=resume, day_account=day_account,
                               trade="ask")
            result = start_session(req, gate)
        except StartRefused as exc:
            return {"refused": exc.messages_fa}
        except HTTPException as exc:  # e.g. the chosen console is missing
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            return {"refused": detail.get("messages_fa") or ["جلسه شروع نشد."]}
        if result.get("console_closed"):
            return {"refused": [result["console_closed"]["message_fa"].replace(" باز شود؟", "")
                                + " آن را از صفحه سیگنال باز کنید."]}
        if result.get("running"):
            store.write_ui_settings(data_dir, system.name, {"preset": preset})  # "last used", as the page does
        return {**result, "trade_note_fa": note.get("fa")}

    def telegram_blocks(data: bytes, name: str | None) -> dict[str, Any]:
        """A block file sent to the bot: the page's upload path, then selected for the next start."""
        try:
            saved = store.save_blocks(data_dir, system, data, name, today_utc())
        except store.StoreError as exc:
            return {"refused": exc.messages_fa}
        store.write_ui_settings(data_dir, system.name, {"blocks_file": saved["name"]})
        return {**saved, "session_running": mgr.running()}

    # ---------------------------------------------------------------------------------- accounts (P7)
    def live_rows(day: dt.date) -> list[dict[str, Any]]:
        return store.day_suggestions(data_dir, system.name, day, tracking={})

    def contract_size(day: dt.date, session_id: str) -> float:
        sizes = store._contract_sizes(store._journal_dir(data_dir, system.name, day, False))
        return sizes.get(session_id, store.DEFAULT_CONTRACT_SIZE)

    install_routes(app, auth=auth, day_rows=live_rows, contract=contract_size,
                   live_days=lambda a, b: store.live_days(data_dir, system.name, a, b),
                   admin_page=STATIC_DIR / "index.html", telegram_on=lambda: bot is not None, today=today_utc)

    actions = BotActions(status=mgr.status, trade_view=permission.view, start=telegram_start,
                         stop=mgr.stop, panic=instant_stop, save_blocks=telegram_blocks,
                         session_info=mgr.session_info,
                         prefs=lambda: store.read_ui_settings(data_dir, system.name),
                         default_preset=lambda: store.read_ui_settings(data_dir, system.name).get("preset"),
                         fanout=UserFanout(auth.store, live_rows, contract_size),
                         link=lambda chat, code: link_telegram(auth.store, chat, code))
    bot = (telegram_factory or (lambda a: create_bot(settings, a)))(actions)
    app.state.telegram = bot

    @app.get("/api/telegram")
    def telegram_view() -> dict[str, Any]:
        return bot.view() if bot is not None else {"configured": False, "running": False}

    @app.post("/api/telegram/test")
    def telegram_test() -> dict[str, Any]:
        if bot is None:
            raise _bad(["تلگرام تنظیم نشده است: TELEGRAM_BOT_TOKEN و TELEGRAM_CHAT_ID را در فایل .env بگذارید."])
        bot.enqueue("پیام آزمایشی Alpha Trader: اتصال تلگرام برقرار است.")
        return bot.view()

    # ------------------------------------------------------------------------------- merged journal (B5.5)
    @app.get("/api/days")
    def journal_days() -> dict[str, Any]:
        return {"days": store.journal_days(data_dir, system.name)}

    @app.get("/api/day")
    def day_view(date: str | None = None) -> dict[str, Any]:
        try:
            day = store.parse_day(date, default=today_utc())
        except store.StoreError as exc:
            raise _bad(exc.messages_fa) from None
        st = mgr.status()
        running = st.get("session_id") if st.get("running") and st.get("mode") == "live" else None
        return store.day_view(data_dir, system.name, day, running_session=running)

    # ------------------------------------------------------------------------------------- backtests (B3/B4)
    def _tz() -> str:
        return str(store.read_ui_settings(data_dir, system.name).get("display_tz") or "Asia/Tehran")

    def _presets(text: str | None) -> list[str] | None:
        return [p for p in (text or "").split(",") if p] or None

    def _bt_rows(from_: str | None, to: str | None, presets: str | None, legacy: bool,
                 min_version: int | None) -> list[dict[str, Any]]:
        start, end = _range(from_, to)
        return bt.list_runs(data_dir, system.name, start=start, end=end, presets=_presets(presets),
                            include_legacy=legacy, min_version=min_version)

    @app.get("/api/backtests/day-info")
    def backtest_day_info(date: str, symbol: str | None = None, server: str | None = None) -> dict[str, Any]:
        try:
            return bt.day_info(data_dir, system, symbol or btm.default_symbol, store.parse_day(date), _tz(), server)
        except (store.StoreError, bt.BacktestError) as exc:
            raise _bad(exc.messages_fa) from None

    @app.get("/api/backtests/servers")
    def backtest_servers() -> dict[str, Any]:
        """Broker servers with cached bars; ``default`` = the one a backtest reads when none is chosen."""
        rows = known_servers(data_dir)
        default, _ = pick_backtest_server(data_dir, btm.default_symbol, system.timeframes, None)
        return {"servers": [{"server": r["server"], "ready": has_series(data_dir, r["server"], btm.default_symbol,
                                                                        system.timeframes)} for r in rows],
                "default": default}

    @app.get("/api/backtests/coverage")
    def backtest_coverage(from_: str = Query(alias="from"), to: str | None = None, symbol: str | None = None,
                          server: str | None = None) -> dict[str, Any]:
        try:
            d0 = store.parse_day(from_)
            return bt.coverage(data_dir, system, symbol or btm.default_symbol, d0,
                               store.parse_day(to) if to else d0, server or None)
        except (store.StoreError, bt.BacktestError) as exc:
            raise _bad(exc.messages_fa) from None

    @app.post("/api/backtests/data")
    def backtest_fetch(req: BarsFetchRequest) -> dict[str, Any]:
        """Fetch the chosen days from THE console (settings page) into the cache of its own server. A closed console
        is only reported (``console_closed``): the page asks the user and opens it with ``/api/consoles/launch``."""
        picked = _console(store.read_ui_settings(data_dir, system.name))
        if picked["missing"]:
            raise _bad(["کنسول انتخاب‌شده روی سیستم پیدا نشد؛ در تنظیمات کنسول را دوباره انتخاب کنید."])
        console = picked["console"]
        if console is None:
            raise _bad(["هیچ کنسول MT5 انتخاب نشده است؛ در تنظیمات کنسول را انتخاب کنید."])
        if not console.running:
            return {**bars.status(), "console_closed": {"path": console.path, "name": console.name}}
        try:
            d0 = store.parse_day(req.from_date)
            d1 = store.parse_day(req.to_date) if req.to_date else d0
            return bars.start(console, symbol=validate_symbol_name(req.symbol or btm.default_symbol),
                              timeframes=system.timeframes, start=d0, end=d1, server=req.server or None)
        except store.StoreError as exc:
            raise _bad(exc.messages_fa) from None
        except FetchError as exc:
            raise _bad([exc.message_fa], exc.status_code) from None
        except ValueError:
            raise _bad(["نام نماد نامعتبر است."]) from None

    @app.get("/api/backtests/data")
    def backtest_fetch_status() -> dict[str, Any]:
        return bars.status()

    @app.post("/api/backtests")
    def backtest_start(req: BacktestRequest) -> dict[str, Any]:
        try:
            return btm.start(from_date=req.from_date, to_date=req.to_date, presets=req.presets,
                             start_local=req.start_local or None, end_local=req.end_local or None,
                             keep_open=req.keep_open,
                             blocks_pref=req.blocks_pref, blocks_file=req.blocks_file, symbol=req.symbol,
                             server=req.server or None)
        except bt.BacktestError as exc:
            raise _bad(exc.messages_fa, exc.status_code) from None

    @app.get("/api/backtests/job")
    def backtest_job() -> dict[str, Any]:
        return btm.status()

    @app.post("/api/backtests/job/cancel")
    def backtest_cancel() -> dict[str, Any]:
        return btm.cancel()

    @app.get("/api/backtests")
    def backtest_list(from_: str | None = Query(default=None, alias="from"), to: str | None = None,
                      preset: str | None = None, legacy: bool = True) -> dict[str, Any]:
        try:
            return {"runs": _bt_rows(from_, to, preset, legacy, None), "tz": _tz()}
        except store.StoreError as exc:
            raise _bad(exc.messages_fa) from None

    @app.get("/api/backtests/aggregate")
    def backtest_aggregate(from_: str | None = Query(default=None, alias="from"), to: str | None = None,
                           presets: str | None = None, dedupe: Literal["latest", "all"] = "latest",
                           old: bool = False) -> dict[str, Any]:
        """``old`` = also runs of older system versions and the legacy replays (made with the preset guard)."""
        try:
            rows = _bt_rows(from_, to, presets, old, None if old else system.version)
        except store.StoreError as exc:
            raise _bad(exc.messages_fa) from None
        return {**bt.aggregate(rows, dedupe=dedupe), "system_version": system.version}

    @app.get("/api/backtests/compare")
    def backtest_compare(run_ids: str) -> dict[str, Any]:
        ids = [r for r in run_ids.split(",") if r][:12]
        try:
            return {**bt.compare(data_dir, system.name, ids), "tz": _tz()}
        except bt.BacktestError as exc:
            raise _bad(exc.messages_fa, exc.status_code) from None

    @app.get("/api/backtests/export.csv")
    def backtest_export(from_: str | None = Query(default=None, alias="from"), to: str | None = None,
                        presets: str | None = None, dedupe: Literal["latest", "all"] = "latest",
                        old: bool = False) -> Response:
        try:
            rows = _bt_rows(from_, to, presets, old, None if old else system.version)
        except store.StoreError as exc:
            raise _bad(exc.messages_fa) from None
        agg = bt.aggregate(rows, dedupe=dedupe)["rows"]
        cols = ("preset", "preset_name_fa", "days", "runs", "signals", "trades", "wins", "losses", "win_rate",
                "net_pnl", "avg_day", "median_day", "positive_days_pct", "best_day", "worst_day", "profit_factor",
                "max_dd_days", "avg_r", "stopped_days", "mixed_settings")
        data = store._csv_bytes(cols, agg)
        return Response(data, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="price_blocks_backtests.csv"'})

    @app.get("/api/backtests/{run_id:path}")
    def backtest_get(run_id: str) -> dict[str, Any]:
        try:
            return {**bt.read_run(data_dir, system.name, run_id), "tz": _tz()}
        except bt.BacktestError as exc:
            raise _bad(exc.messages_fa, exc.status_code) from None

    @app.delete("/api/backtests/{run_id:path}")
    def backtest_delete(run_id: str) -> dict[str, Any]:
        if btm.running():
            raise _bad(["تا پایان بک‌تست در حال اجرا، حذف ممکن نیست."], 409)
        try:
            bt.delete_run(data_dir, system.name, run_id)
        except bt.BacktestError as exc:
            raise _bad(exc.messages_fa, exc.status_code) from None
        return {"ok": True}

    return app


__all__ = ["BacktestRequest", "BlocksUploadResponse", "StartRequest", "StatusResponse", "TrackRequest", "create_app"]
