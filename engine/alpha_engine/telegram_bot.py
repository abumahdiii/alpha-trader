"""Telegram bot of the signals UI (P3, 2026-12-23): alerts out, a few commands and the daily block file in.

Nothing here places, modifies or checks an order. Commands only call what the signals page itself calls (start / stop
/ instant stop), through the same trade-permission gate.

Configuration -- only from ``.env`` / the OS environment (:class:`alpha_engine.config.Settings`):

* ``TELEGRAM_BOT_TOKEN`` (from BotFather) and ``TELEGRAM_CHAT_ID`` (the ONE chat allowed to command the bot); both
  are needed, otherwise the bot is off and nothing is contacted;
* ``TELEGRAM_PROXY`` (optional): an HTTP(S) proxy URL for networks where Telegram is blocked.

The token is a secret: it is never logged, never put in an error text, an API response or a file. Every text that
could carry it (request URLs, httpx errors) goes through :meth:`TelegramApi.mask`; network errors keep only their
type name; the redaction filter of :mod:`alpha_engine.logging_setup` knows the token too (defence in depth), and the
``httpx`` / ``httpcore`` loggers are held at WARNING (their INFO lines carry the request URL).

Outgoing (:meth:`TelegramBot.on_event`, subscribed to the page's :class:`~alpha_engine.signals_ui.worker.EventLog`,
i.e. the same stream that drives the Windows and browser alerts): short Persian texts for a new signal, the
"اقدام: SL" action, each signal's result (exit / cancel / expiry), session start/stop with the reason, auto-stops,
the day summary, real-order alarms and the economic-calendar warnings (P9). Each kind has a tick in the settings page
(``telegram_*_enabled``, read at every event so a change applies at once). Replays never go to Telegram (a calendar
warning does: it is about the real clock, whatever session runs).

Delivery never touches the live loop: :meth:`TelegramBot.on_event` only formats and appends to a bounded queue
(oldest dropped when full); a sender thread posts it with timeouts, and on a network error / HTTP 5xx / 429 retries
the same message with exponential backoff (``base x 2^(n-1)``, capped; Telegram's ``retry_after`` wins), giving up
after ``max_attempts``. Example with base 2 s, cap 60 s: waits 2, 4, 8, 16 s, then the 5th failure drops it.

Incoming (long polling ``getUpdates`` in its own thread): only messages of ``TELEGRAM_CHAT_ID`` are read; anything
else is ignored (DEV_MODE log with a masked chat id, no reply). On start the backlog is skipped (``offset=-1``), so
a command sent while the program was closed never runs later; a ``/start`` or ``/stop`` older than
:data:`STALE_COMMAND_S` is refused as well (``/panic`` always runs: it can only stop trading).

* ``/status``; ``/start [preset] [continue|fresh] [new]`` (default preset = the last used one of the settings page,
  block file = the selected one); ``/stop``; ``/panic`` (the page's "instant stop": trade permission off, the
  program's orders and positions closed, the session goes on as signal only); ``/help``.
* A ``.txt`` (channel post) or ``.csv`` document -> downloaded -> :func:`alpha_engine.signals_ui.store.save_blocks`
  (the page's upload path: text -> ``blocks_<day>_channel.csv``) -> selected as the block file of the next start.

Users' chats (P7, :mod:`alpha_engine.users`): any other chat may only send ``/link <code>`` (the one-time code of
the user panel; at most :data:`LINK_TRIES` tries per chat in :data:`LINK_WINDOW_S`) and ``/start`` (answered with
how to link). Every control command stays admin-chat only. A linked user's chat gets the signals the user's plan
shows and their follow-ups (``BotActions.fanout``), through the same queue and retries as the admin's messages.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from .config import Settings, mask_login
from .logging_setup import get_logger, is_dev_mode
from .users.texts import T

logger = get_logger(__name__)

API_BASE = "https://api.telegram.org"
MAX_TEXT = 3500  # Telegram allows 4096 characters
MAX_FILE = 5 * 1024 * 1024  # same limit as the page's upload
STALE_COMMAND_S = 120.0
LINK_TRIES = 5
LINK_WINDOW_S = 600.0
_TOKEN_RE = re.compile(r"^\d{3,}:[A-Za-z0-9_-]{20,}$")
_CHAT_RE = re.compile(r"^-?\d{1,20}$")
_ANY_TOKEN_RE = re.compile(r"bot\d{3,}:[A-Za-z0-9_-]+")

# settings-page tick of each outgoing kind
FLAG_KEYS = {"signal": "telegram_signal_enabled", "action": "telegram_action_enabled",
             "result": "telegram_result_enabled", "session": "telegram_session_enabled",
             "summary": "telegram_summary_enabled", "trade": "telegram_trade_enabled",
             "calendar": "telegram_calendar_enabled",
             "discipline": "telegram_discipline_enabled",  # account discipline warnings (P10)
             "ai": "telegram_ai_enabled"}  # AI news decisions (P13)
HELP_FA = ("فرمان‌ها:\n"
           "/status وضعیت جلسه\n"
           "/start [پریست] [continue|fresh] [new] شروع جلسه لایو (پیش‌فرض: آخرین پریست و فایل بلوک صفحه)\n"
           "/stop توقف جلسه\n"
           "/panic توقف فوری معامله (جلسه فقط با سیگنال ادامه می‌دهد)\n"
           "فایل بلوک (.txt متن کانال یا .csv) را هم می‌توانید همین‌جا بفرستید.")


class TelegramError(Exception):
    """A failed Bot API call; the message never contains the token. ``permanent`` = retrying cannot help."""

    def __init__(self, message: str, *, retry_after: float | None = None, permanent: bool = False) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.permanent = permanent


@dataclass(frozen=True)
class TelegramConfig:
    token: str
    chat_id: str
    proxy: str | None = None

    def __repr__(self) -> str:  # never the token or the proxy URL
        return f"TelegramConfig(chat_id={mask_login(self.chat_id)!r}, proxy={'set' if self.proxy else None})"

    __str__ = __repr__

    @classmethod
    def from_settings(cls, settings: Settings) -> TelegramConfig | None:
        """None = the bot is off (not configured, or a value is malformed: warned without echoing it)."""
        token = settings.telegram_bot_token.get_secret_value() if settings.telegram_bot_token else None
        chat = (settings.telegram_chat_id or "").strip()
        if not token and not chat:
            return None
        if not token or not _TOKEN_RE.match(token):
            logger.warning("telegram: TELEGRAM_BOT_TOKEN is missing or malformed; the bot is off")
            return None
        if not _CHAT_RE.match(chat):
            logger.warning("telegram: TELEGRAM_CHAT_ID is missing or not a number; the bot is off")
            return None
        proxy = settings.telegram_proxy.get_secret_value() if settings.telegram_proxy else None
        return cls(token=token, chat_id=chat, proxy=proxy)


def _quiet_http_loggers() -> None:
    # httpx logs every request URL at INFO; the URL contains the token
    for name in ("httpx", "httpcore"):
        lg = logging.getLogger(name)
        if lg.level < logging.WARNING:
            lg.setLevel(logging.WARNING)


class TelegramApi:
    """Minimal Bot API client (sync httpx). One instance per thread."""

    def __init__(self, token: str, *, transport: httpx.BaseTransport | None = None, proxy: str | None = None,
                 timeout: float = 15.0, base_url: str = API_BASE) -> None:
        self._token = token
        self._base = base_url.rstrip("/")
        kwargs: dict[str, Any] = {"timeout": httpx.Timeout(timeout, connect=min(10.0, timeout))}
        if transport is not None:
            kwargs["transport"] = transport
        elif proxy:
            kwargs["proxy"] = proxy
        try:
            self._client = httpx.Client(**kwargs)
        except ImportError:  # e.g. a socks:// proxy without the optional package
            raise TelegramError("proxy scheme not supported (use an http:// proxy)", permanent=True) from None
        except ValueError:
            raise TelegramError("TELEGRAM_PROXY is not a valid proxy URL", permanent=True) from None

    def mask(self, text: str) -> str:
        if self._token:
            text = text.replace(self._token, "****")
        return _ANY_TOKEN_RE.sub("bot****", text)

    def close(self) -> None:
        self._client.close()

    def call(self, method: str, payload: Mapping[str, Any] | None = None, *, timeout: float | None = None) -> Any:
        url = f"{self._base}/bot{self._token}/{method}"
        try:
            kw: dict[str, Any] = {"json": dict(payload or {})}
            if timeout is not None:
                kw["timeout"] = timeout
            resp = self._client.post(url, **kw)
        except httpx.HTTPError as exc:  # the text of a network error may carry the URL: type name only
            raise TelegramError(f"network error ({type(exc).__name__})") from None
        return self._result(resp)

    def download(self, file_path: str) -> bytes:
        url = f"{self._base}/file/bot{self._token}/{file_path}"
        try:
            resp = self._client.get(url)
        except httpx.HTTPError as exc:
            raise TelegramError(f"network error ({type(exc).__name__})") from None
        if resp.status_code != 200:
            raise TelegramError(f"file download HTTP {resp.status_code}", permanent=resp.status_code in (400, 404))
        return resp.content

    def _result(self, resp: httpx.Response) -> Any:
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        if resp.status_code == 200 and body.get("ok"):
            return body.get("result")
        params = body.get("parameters") if isinstance(body.get("parameters"), dict) else {}
        retry = params.get("retry_after")
        desc = self.mask(str(body.get("description") or ""))[:200]
        permanent = resp.status_code in (400, 401, 403, 404)
        raise TelegramError(f"HTTP {resp.status_code}{': ' + desc if desc else ''}",
                            retry_after=float(retry) if isinstance(retry, (int, float)) else None, permanent=permanent)


# ------------------------------------------------------------------------------------------- formatting

def _num(value: Any) -> str:
    if value is None or value == "":
        return "-"
    try:
        out = f"{float(value):.5f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return str(value)
    return out


def format_event(event: Mapping[str, Any], info: Mapping[str, Any] | None = None) -> tuple[str, str] | None:
    """``(flag kind, text)`` of one page event, or None when it does not go to Telegram.

    Worked example -- an "order" alert with toast ``("Buy Limit XAUUSD.x", "نقطه ورود: 3801.6")`` and data
    ``{side: buy, price: 3801.6, sl: 3797.5, tp: 3807.75, volume: 0.02}`` in a session of preset "ترکیبی" ->
    ``("signal", "سیگنال: Buy Limit XAUUSD.x\\nنقطه ورود: 3801.6\\nSL 3797.5 | TP 3807.75\\nحجم 0.02 لات | ترکیبی")``."""
    info = info or {}
    kind = str(event.get("kind") or "")
    title = str(event.get("title") or "")
    body = str(event.get("body") or "")
    short = event.get("short") or [title, ""]
    s_title, s_body = (str(short[0]), str(short[1]) if len(short) > 1 else "")
    data = event.get("data") if isinstance(event.get("data"), Mapping) else {}
    if kind == "order" and event.get("alert"):
        lines = [f"سیگنال: {s_title}"]
        if s_body:
            lines.append(s_body)
        tp = data.get("tp")
        lines.append(f"SL {_num(data.get('sl'))} | TP {_num(tp) if tp is not None else 'ندارد'}")
        vol = data.get("volume")
        tail = [f"حجم {_num(vol)} لات"] if vol is not None else []
        if info.get("preset_name_fa"):
            tail.append(str(info["preset_name_fa"]))
        if tail:
            lines.append(" | ".join(tail))
        return "signal", "\n".join(lines)
    if kind == "modify" and event.get("alert"):
        return "action", "\n".join(x for x in ("اقدام: SL", s_title, s_body) if x)
    if kind in ("exit", "cancel") and event.get("alert"):
        return "result", "نتیجه: " + s_title + (f"\n{s_body}" if s_body else "")
    if kind == "stop" and event.get("alert"):
        return "session", s_title + (f"\n{s_body}" if s_body else "")
    if kind == "summary" and event.get("alert"):
        return "summary", f"{title}\n{body}".strip()
    if kind == "discipline" and event.get("alert"):
        return "discipline", "انضباط حساب: " + title + (f"\n{body}" if body else "")
    if kind == "trade" and event.get("alert"):
        return "trade", f"معامله واقعی: {title}" + (f"\n{body}" if body else "")
    if kind == "calendar" and event.get("alert"):  # economic-event warning (P9), not tied to a session
        return "calendar", f"{title}\n{body}".strip()
    if kind == "ai" and event.get("alert"):  # AI news decision (P13): plain text, the reason is the model's (cleaned)
        return "ai", f"{title}\n{body}".strip()
    if kind in ("session", "error") and event.get("ended_reason"):
        return "session", f"پایان جلسه: {title}"
    if kind == "session":
        if title.startswith("شروع جلسه"):
            mode = "معامله خودکار روشن" if info.get("trading") else "فقط سیگنال"
            return "session", "\n".join(x for x in (title, body, f"حالت: {mode}") if x)
        return "session", title
    return None  # fill, runner start (the worker's session row covers it), console lines, warnings


def format_status(st: Mapping[str, Any], trade: Mapping[str, Any] | None = None) -> str:
    preset = st.get("preset")
    name = (st.get("preset_names_fa") or {}).get(preset, preset) if preset else None
    from .signals_ui.store import tehran  # lazy: the signals_ui package imports this module

    if st.get("running"):
        lines = [f"جلسه {'لایو' if st.get('mode') == 'live' else 'بازپخش'} در حال اجراست."]
    else:
        lines = ["هیچ جلسه‌ای در حال اجرا نیست."]
        if st.get("message_fa"):
            lines.append(f"آخرین جلسه: {st['message_fa']}")
    if name:
        lines.append(f"پریست: {name} ({preset})")
    if st.get("blocks_file"):
        lines.append(f"فایل بلوک: {st['blocks_file']}")
    if st.get("running"):
        ts = st.get("trade_session")
        lines.append("حالت: " + (f"معامله خودکار روشن ({ts.get('login_masked')})" if ts else "فقط سیگنال"))
        lines.append(f"MT5: {(st.get('mt5') or {}).get('state', '-')}")
        lines.append(f"پیشنهادهای امروز: {st.get('suggestions_today', 0)} | سود/زیان مجازی امروز: "
                     f"{float(st.get('virtual_pnl_today') or 0):+.2f}$")
        if st.get("last_poll_utc"):
            lines.append(f"آخرین بررسی: {tehran(st['last_poll_utc'])} تهران")
        if st.get("daily_stop"):
            lines.append("توقف پیشنهادها در این جلسه فعال است.")
    if trade is not None:
        acc = trade.get("account") or {}
        lines.append("اجازه معامله: " + ("روشن" + (" (ذخیره‌شده)" if trade.get("saved") else "")
                                         + (f" برای {acc.get('login_masked')}" if acc.get("login_masked") else "")
                                         if trade.get("mode") == "may_trade" else "خاموش"))
    return "\n".join(lines)


# ---------------------------------------------------------------------------------------------- the bot

@dataclass
class BotActions:
    """What the bot may do, wired by :func:`alpha_engine.signals_ui.app.create_app` to the page's own code paths.

    ``start(preset, resume, day_account)`` returns the status dict of the start (``choice_needed`` /
    ``day_account_choice`` when the page would ask) plus ``trade_note_fa``, or ``{"refused": [messages]}``.
    ``save_blocks(data, filename)`` returns the page's upload result or ``{"refused": [messages]}``."""

    status: Callable[[], dict[str, Any]]
    trade_view: Callable[[], dict[str, Any]]
    start: Callable[[str, str, str], dict[str, Any]]
    stop: Callable[[], dict[str, Any]]
    panic: Callable[[], bool]
    save_blocks: Callable[[bytes, str | None], dict[str, Any]]
    session_info: Callable[[], dict[str, Any]]
    prefs: Callable[[], Mapping[str, Any]]
    default_preset: Callable[[], str | None]
    # P7: ``fanout(event)`` -> ``[(user chat id, text)]`` for the users' own chats; ``link(chat id, code)`` -> reply
    fanout: Callable[[Mapping[str, Any]], list[tuple[str, str]]] | None = None
    link: Callable[[str, str], str] | None = None


@dataclass
class _Out:
    text: str
    attempts: int = 0
    chat_id: str | None = None  # None = the admin chat (TELEGRAM_CHAT_ID)


class TelegramBot:
    """Sender + long-polling threads; every public method is thread-safe and never blocks on the network except
    :meth:`handle_update` (runs in the polling thread) and :meth:`send_next` (the sender thread)."""

    def __init__(self, config: TelegramConfig, actions: BotActions, *, transport: httpx.BaseTransport | None = None,
                 max_queue: int = 200, max_attempts: int = 5, backoff_base: float = 2.0, backoff_max: float = 60.0,
                 poll_timeout: int = 25, send_timeout: float = 15.0,
                 clock: Callable[[], float] = time.time) -> None:
        self.config = config
        self.actions = actions
        self._transport = transport
        self.max_queue = int(max_queue)
        self.max_attempts = int(max_attempts)
        self.backoff_base = float(backoff_base)
        self.backoff_max = float(backoff_max)
        self.poll_timeout = int(poll_timeout)
        self.send_timeout = float(send_timeout)
        self._clock = clock
        self._queue: deque[_Out] = deque()
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._offset: int | None = None
        self._link_tries: dict[str, deque[float]] = {}
        self._send_api: TelegramApi | None = None
        self._poll_api: TelegramApi | None = None
        self.sent = self.failed = self.dropped = 0
        self.last_error: str | None = None
        self.started_at: float | None = None
        _quiet_http_loggers()

    # ----------------------------------------------------------------------------------- lifecycle
    def _api(self, timeout: float) -> TelegramApi:
        return TelegramApi(self.config.token, transport=self._transport, proxy=self.config.proxy, timeout=timeout)

    def start(self, *, poll: bool = True) -> None:
        if self._threads:
            return
        self._stop.clear()
        self.started_at = self._clock()
        try:
            self._send_api = self._api(self.send_timeout)
            self._poll_api = self._api(self.poll_timeout + 10.0) if poll else None
        except TelegramError as exc:
            self.last_error = str(exc)
            logger.warning("telegram: bot not started: %s", exc)
            return
        self._threads = [threading.Thread(target=self._send_loop, name="telegram-send", daemon=True)]
        if poll:
            self._threads.append(threading.Thread(target=self._poll_loop, name="telegram-poll", daemon=True))
        for t in self._threads:
            t.start()
        if is_dev_mode():
            logger.debug("telegram: bot started (%r, polling=%s)", self.config, poll)

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        self._wake.set()
        for t in self._threads:
            t.join(timeout)
        self._threads = []
        for api in (self._send_api, self._poll_api):
            if api is not None:
                try:
                    api.close()
                except Exception:  # noqa: BLE001
                    pass
        if is_dev_mode():
            logger.debug("telegram: bot stopped (sent %d, failed %d, dropped %d)", self.sent, self.failed,
                         self.dropped)

    @property
    def running(self) -> bool:
        return any(t.is_alive() for t in self._threads)

    def view(self) -> dict[str, Any]:
        """For the page: never the token or the full chat id."""
        with self._lock:
            queued = len(self._queue)
        return {"configured": True, "running": self.running, "chat_id_masked": mask_login(self.config.chat_id),
                "proxy": bool(self.config.proxy), "queued": queued, "sent": self.sent, "failed": self.failed,
                "dropped": self.dropped, "last_error": self.last_error}

    # ------------------------------------------------------------------------------------ outgoing
    def enqueue(self, text: str, chat_id: str | None = None) -> None:
        text = text if len(text) <= MAX_TEXT else text[:MAX_TEXT - 1] + "…"
        with self._lock:
            while len(self._queue) >= self.max_queue:
                self._queue.popleft()
                self.dropped += 1
            self._queue.append(_Out(text, chat_id=chat_id))
        self._wake.set()
        if is_dev_mode():
            logger.debug("telegram: queued %d chars (%d waiting)", len(text), len(self._queue))

    def on_event(self, event: Mapping[str, Any]) -> None:
        """EventLog listener: format, check the kind's tick, queue. Never raises, never touches the network."""
        try:
            if event.get("kind") in ("log", None):
                return
            info = self.actions.session_info()
            if info.get("mode") == "replay" and event.get("kind") not in ("calendar", "ai"):  # real-clock events
                return
            out = format_event(event, info)
            if out is not None:
                flag, text = out
                if self.actions.prefs().get(FLAG_KEYS[flag], True):
                    self.enqueue(text)
                elif is_dev_mode():
                    logger.debug("telegram: %s message switched off in the settings", flag)
        except Exception:  # noqa: BLE001 - never break the session
            if is_dev_mode():
                logger.debug("telegram: event not queued", exc_info=True)
        self._fan_out(event)

    def _fan_out(self, event: Mapping[str, Any]) -> None:
        """The users' chats (P7); never raises, never touches the network."""
        if self.actions.fanout is None:
            return
        try:
            for chat, text in self.actions.fanout(event):
                if str(chat) != self.config.chat_id:
                    self.enqueue(text, chat_id=str(chat))
        except Exception:  # noqa: BLE001 - never break the session
            if is_dev_mode():
                logger.debug("telegram: user messages not queued", exc_info=True)

    def send_next(self) -> float | None:
        """Send the oldest queued message once. None = queue empty; 0.0 = done (sent or given up); > 0 = it failed
        and stays first in the queue: wait that many seconds before the next try."""
        with self._lock:
            if not self._queue:
                return None
            item = self._queue.popleft()
        if self._send_api is None:
            self._send_api = self._api(self.send_timeout)
        try:
            self._send_api.call("sendMessage", {"chat_id": item.chat_id or self.config.chat_id, "text": item.text,
                                                "disable_web_page_preview": True})
        except TelegramError as exc:
            item.attempts += 1
            self.last_error = str(exc)
            if exc.permanent or item.attempts >= self.max_attempts:
                self.failed += 1
                logger.warning("telegram: message dropped after %d attempt(s): %s", item.attempts, exc)
                return 0.0
            delay = exc.retry_after if exc.retry_after is not None else \
                min(self.backoff_base * 2 ** (item.attempts - 1), self.backoff_max)
            with self._lock:
                self._queue.appendleft(item)
            if is_dev_mode():
                logger.debug("telegram: send failed (%s), attempt %d, retry in %.1fs", exc, item.attempts, delay)
            return float(delay)
        self.sent += 1
        self.last_error = None
        return 0.0

    def _send_loop(self) -> None:
        while not self._stop.is_set():
            try:
                delay = self.send_next()
            except Exception as exc:  # noqa: BLE001 - keep the thread alive
                delay = self.backoff_base
                logger.warning("telegram: sender error %s", type(exc).__name__)
            if delay is None:
                self._wake.wait(5.0)
                self._wake.clear()
            elif delay > 0:
                self._stop.wait(delay)

    # ------------------------------------------------------------------------------------ incoming
    def skip_backlog(self) -> None:
        """Confirm everything sent while the program was closed, without running it."""
        api = self._poll_api or self._api(self.poll_timeout + 10.0)
        result = api.call("getUpdates", {"offset": -1, "timeout": 0}, timeout=self.send_timeout)
        if result:
            self._offset = int(result[-1]["update_id"]) + 1
        else:
            self._offset = 0
        if is_dev_mode():
            logger.debug("telegram: backlog skipped (%d update(s))", len(result or []))

    def poll_once(self) -> int:
        """One ``getUpdates`` round; returns the number of updates handled."""
        api = self._poll_api or self._api(self.poll_timeout + 10.0)
        payload: dict[str, Any] = {"timeout": self.poll_timeout, "allowed_updates": ["message"]}
        if self._offset:
            payload["offset"] = self._offset
        updates = api.call("getUpdates", payload) or []
        for upd in updates:
            self._offset = int(upd.get("update_id", 0)) + 1
            try:
                self.handle_update(upd)
            except Exception as exc:  # noqa: BLE001 - one bad update never stops the bot
                logger.warning("telegram: update not handled (%s)", type(exc).__name__)
                if is_dev_mode():
                    logger.debug("telegram: update failure", exc_info=True)
        return len(updates)

    def _poll_loop(self) -> None:
        failures = 0
        while not self._stop.is_set():
            try:
                if self._offset is None:
                    self.skip_backlog()
                else:
                    self.poll_once()
                failures = 0
            except TelegramError as exc:
                failures += 1
                self.last_error = str(exc)
                delay = exc.retry_after or min(self.backoff_base * 2 ** (failures - 1),
                                               self.backoff_max * (5 if exc.permanent else 1))
                if is_dev_mode():
                    logger.debug("telegram: polling failed (%s), retry in %.1fs", exc, delay)
                self._stop.wait(delay)

    def _authorized(self, message: Mapping[str, Any]) -> bool:
        chat = str((message.get("chat") or {}).get("id", ""))
        if chat == self.config.chat_id:
            return True
        if is_dev_mode():
            logger.debug("telegram: message from another chat %s ignored", mask_login(chat))
        return False

    def _other_chat(self, message: Mapping[str, Any]) -> None:
        """A chat that is not the admin's: only ``/link <code>`` (and ``/start``: how to link)."""
        chat = str((message.get("chat") or {}).get("id", ""))
        text = str(message.get("text") or "").strip()
        command = text.split()[0].split("@", 1)[0].lower() if text.startswith("/") else ""
        if self.actions.link is None or not _CHAT_RE.match(chat) or command not in ("/link", "/start"):
            return
        if command == "/start":
            self.enqueue(T["tg_how"], chat_id=chat)
            return
        now = self._clock()
        tries = self._link_tries.setdefault(chat, deque())
        while tries and now - tries[0] > LINK_WINDOW_S:
            tries.popleft()
        if len(tries) >= LINK_TRIES:
            self.enqueue(T["tg_too_many"], chat_id=chat)
            return
        tries.append(now)
        parts = text.split()
        reply = self.actions.link(chat, parts[1] if len(parts) > 1 else "")
        if is_dev_mode():
            logger.debug("telegram: /link from chat %s", mask_login(chat))
        self.enqueue(reply, chat_id=chat)

    def handle_update(self, update: Mapping[str, Any]) -> None:
        message = update.get("message")
        if not isinstance(message, Mapping):
            return
        if not self._authorized(message):
            self._other_chat(message)
            return
        if isinstance(message.get("document"), Mapping):
            self._document(message["document"])
            return
        text = str(message.get("text") or "").strip()
        if not text.startswith("/"):
            self.enqueue(HELP_FA)
            return
        parts = text.split()
        command = parts[0].split("@", 1)[0].lower()
        args = parts[1:]
        age = self._clock() - float(message.get("date") or 0)
        if is_dev_mode():
            logger.debug("telegram: command %s %s (age %.0fs)", command, args, age)
        if command in ("/start", "/stop") and age > STALE_COMMAND_S:
            self.enqueue(f"فرمان {command} دیر رسید (بیش از {STALE_COMMAND_S / 60:g} دقیقه)؛ اجرا نشد. "
                         "دوباره بفرستید.")
            return
        if command == "/link":
            self.enqueue(T["tg_admin_chat"])
            return
        handler = {"/status": self._cmd_status, "/start": self._cmd_start, "/stop": self._cmd_stop,
                   "/panic": self._cmd_panic, "/help": self._cmd_help}.get(command)
        if handler is None:
            self.enqueue("فرمان ناشناخته.\n" + HELP_FA)
            return
        handler(args)

    # ------------------------------------------------------------------------------------ commands
    def _cmd_help(self, _: list[str]) -> None:
        self.enqueue(HELP_FA)

    def _cmd_status(self, _: list[str]) -> None:
        self.enqueue(format_status(self.actions.status(), self.actions.trade_view()))

    def _resolve_preset(self, wanted: str, st: Mapping[str, Any]) -> str | None:
        presets = list(st.get("live_presets") or [])
        names = st.get("preset_names_fa") or {}
        for p in presets:
            if wanted.lower() == p.lower() or wanted == names.get(p):
                return p
        return None

    def _cmd_start(self, args: list[str]) -> None:
        resume, day_account, words = "ask", "ask", []
        for a in args:
            if a.lower() in ("continue", "fresh"):
                resume = a.lower()
            elif a.lower() == "new":
                day_account = "new"
            else:
                words.append(a)
        st = self.actions.status()
        if words:
            preset = self._resolve_preset(" ".join(words), st)
            if preset is None:
                names = st.get("preset_names_fa") or {}
                self.enqueue("پریست پیدا نشد. پریست‌های لایو:\n"
                             + "\n".join(f"{names.get(p, p)} ({p})" for p in st.get("live_presets") or []))
                return
        else:
            preset = self.actions.default_preset()
            if not preset:
                self.enqueue("پریست قبلی ذخیره نشده است؛ نام پریست را بفرستید: /start <پریست>")
                return
        r = self.actions.start(preset, resume, day_account)
        if r.get("refused"):
            self.enqueue("جلسه شروع نشد:\n" + "\n".join(r["refused"]))
            return
        if r.get("choice_needed"):
            self.enqueue("جلسه قبلی امروز کار باز دارد. یکی را بفرستید:\n"
                         f"/start {preset} continue  (ادامه همان جلسه)\n/start {preset} fresh  (شروع تازه)")
            return
        if r.get("day_account_choice"):
            self.enqueue("حد ضرر روزانه مشترک روشن است و امروز جلسه قبلی دارد. برای حساب دیگر (از صفر) بفرستید:\n"
                         f"/start {preset} new\nبرای همان حساب، از صفحه سیگنال شروع کنید.")
            return
        if not r.get("running"):
            self.enqueue("جلسه شروع نشد." + (f"\n{r['message_fa']}" if r.get("message_fa") else ""))
            return
        name = (r.get("preset_names_fa") or {}).get(preset, preset)
        mode = "معامله خودکار روشن" if r.get("trade_session") else "فقط سیگنال"
        self.enqueue("\n".join(x for x in (f"جلسه لایو شروع شد: {name}، فایل بلوک {r.get('blocks_file')}",
                                           f"حالت: {mode}", r.get("trade_note_fa")) if x))

    def _cmd_stop(self, _: list[str]) -> None:
        if not self.actions.status().get("running"):
            self.enqueue("هیچ جلسه‌ای در حال اجرا نیست.")
            return
        st = self.actions.stop()
        if st.get("running"):
            self.enqueue("درخواست توقف ثبت شد؛ جلسه هنوز در حال بستن است. /status را بعدا بفرستید.")
        else:
            self.enqueue("جلسه متوقف شد." + (f"\n{st['message_fa']}" if st.get("message_fa") else ""))

    def _cmd_panic(self, _: list[str]) -> None:
        had = self.actions.panic()
        self.enqueue("توقف فوری انجام شد: «اجازه معامله» خاموش است"
                     + ("؛ سفارش‌ها و پوزیشن‌های برنامه بسته شدند" if had else "")
                     + ". جلسه (اگر باز باشد) فقط با سیگنال ادامه می‌دهد؛ برای توقف کامل /stop بفرستید.")

    def _document(self, doc: Mapping[str, Any]) -> None:
        name = str(doc.get("file_name") or "")
        if not name.lower().endswith((".txt", ".csv")):
            self.enqueue("فقط فایل بلوک .txt (متن کانال) یا .csv پذیرفته می‌شود.")
            return
        if int(doc.get("file_size") or 0) > MAX_FILE:
            self.enqueue("فایل بلوک‌ها بزرگ‌تر از ۵ مگابایت است.")
            return
        api = self._poll_api or self._api(self.poll_timeout + 10.0)
        try:
            info = api.call("getFile", {"file_id": doc.get("file_id")}, timeout=self.send_timeout)
            path = str((info or {}).get("file_path") or "")
            if not path:
                raise TelegramError("no file_path")
            data = api.download(path)
        except TelegramError as exc:
            self.last_error = str(exc)
            if is_dev_mode():
                logger.debug("telegram: block file download failed (%s)", exc)
            self.enqueue("دریافت فایل از تلگرام ناموفق بود؛ دوباره بفرستید.")
            return
        if len(data) > MAX_FILE:
            self.enqueue("فایل بلوک‌ها بزرگ‌تر از ۵ مگابایت است.")
            return
        r = self.actions.save_blocks(data, name)
        if r.get("refused"):
            self.enqueue("فایل بلوک پذیرفته نشد:\n" + "\n".join(r["refused"]))
            return
        if is_dev_mode():
            logger.debug("telegram: block file %s saved as %s (%s blocks)", name, r.get("name"), r.get("blocks_total"))
        self.enqueue("\n".join([f"بلوک‌ها ذخیره شد: {r.get('name')}", *r.get("messages_fa", []),
                                "برای شروع بعدی انتخاب شد" + ("؛ جلسه در حال اجرا با فایل قبلی ادامه می‌دهد."
                                                              if r.get("session_running") else ".")]))


def create_bot(settings: Settings, actions: BotActions, **kwargs: Any) -> TelegramBot | None:
    """The bot of these settings, or None when Telegram is not configured (nothing is contacted then)."""
    config = TelegramConfig.from_settings(settings)
    if config is None:
        if is_dev_mode():
            logger.debug("telegram: not configured; the bot is off")
        return None
    return TelegramBot(config, actions, **kwargs)


__all__ = ["BotActions", "FLAG_KEYS", "LINK_TRIES", "STALE_COMMAND_S", "TelegramApi", "TelegramBot", "TelegramConfig",
           "TelegramError", "create_bot", "format_event", "format_status"]
