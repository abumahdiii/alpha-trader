"""Telegram bot (P3): a fake Bot API server (``httpx.MockTransport``) only -- no network, no MT5, no order.

Covers: sending, the per-kind ticks, command auth, ``/start`` and the trade-permission gate, ``/panic`` (= the page's
instant stop), block files -> ``blocks_<day>_channel.csv``, network failure / backoff / bounded queue, token masking.
"""

from __future__ import annotations

import io
import json
import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import httpx
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from alpha_engine import logging_setup
from alpha_engine.consoles import Console
from alpha_engine.signals_ui import store
from alpha_engine.signals_ui.app import create_app
from alpha_engine.signals_ui.worker import EventLog, SessionManager, UiNotifier
from alpha_engine.telegram_bot import (FLAG_KEYS, STALE_COMMAND_S, BotActions, TelegramApi, TelegramBot,
                                       TelegramConfig, TelegramError, create_bot, format_event)
from fixtures.system_bars import blocks_csv, grid_blocks
from test_price_blocks_text import POST
from test_signals_ui import PRESET, env, start_replay, upload  # noqa: F401 - env is a fixture

TOKEN = "123456789:AAFakeTokenForTestsOnly_abcdefghijk"
CHAT = "424242"
NOW = 1_800_000_000.0
ENGINE_DIR = Path(__file__).resolve().parents[1]


class FakeTelegram:
    """The Bot API as an ``httpx.MockTransport``: records calls, serves updates and files, injects failures."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.updates: list[dict[str, Any]] = []
        self.files: dict[str, bytes] = {}
        self.fail: list[Any] = []  # per sendMessage: "net" | (status, body) ; consumed in order
        self.lock = threading.Lock()

    @property
    def sent(self) -> list[str]:
        return [p["text"] for m, p in self.calls if m == "sendMessage"]

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert request.url.host == "api.telegram.org"
        if path.startswith("/file/bot"):
            assert path.startswith(f"/file/bot{TOKEN}/")
            name = path.split("/", 3)[3].removeprefix("documents/")
            return httpx.Response(200, content=self.files[name]) if name in self.files else httpx.Response(404)
        assert path.startswith(f"/bot{TOKEN}/"), path
        method = path.rsplit("/", 1)[1]
        payload = json.loads(request.content or b"{}")
        with self.lock:
            self.calls.append((method, payload))
            if method == "sendMessage" and self.fail:
                what = self.fail.pop(0)
                if what == "net":
                    raise httpx.ConnectError(f"cannot reach {request.url}", request=request)
                return httpx.Response(what[0], json=what[1])
            if method == "getUpdates":
                offset = int(payload.get("offset") or 0)
                if offset < 0:
                    result = self.updates[offset:]
                else:
                    result = [u for u in self.updates if u["update_id"] >= offset]
                if not result:
                    time.sleep(0.02)  # a long poll that found nothing
                return httpx.Response(200, json={"ok": True, "result": result})
            if method == "getFile":
                return httpx.Response(200, json={"ok": True, "result": {"file_path": f"documents/{payload['file_id']}"}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.calls)}})


def msg(text: str = "", *, chat: str = CHAT, date: float = NOW, document: dict[str, Any] | None = None,
        update_id: int = 1) -> dict[str, Any]:
    m: dict[str, Any] = {"message_id": update_id, "date": int(date), "chat": {"id": int(chat)}, "text": text}
    if document is not None:
        m["document"] = document
    return {"update_id": update_id, "message": m}


def make_actions(**kw: Any) -> BotActions:
    base: dict[str, Any] = dict(
        status=lambda: {"running": False, "live_presets": [PRESET], "preset_names_fa": {PRESET: "مبتدی"}},
        trade_view=lambda: {"mode": "signal_only"}, start=lambda *a: {"refused": ["x"]},
        stop=lambda: {"running": False}, panic=lambda: False, save_blocks=lambda d, n: {"refused": ["x"]},
        session_info=lambda: {"mode": "live", "preset": PRESET, "preset_name_fa": "ترکیبی", "trading": False},
        prefs=lambda: {}, default_preset=lambda: PRESET)
    base.update(kw)
    return BotActions(**base)


def make_bot(fake: FakeTelegram, actions: BotActions | None = None, **kw: Any) -> TelegramBot:
    kw.setdefault("clock", lambda: NOW)
    return TelegramBot(TelegramConfig(TOKEN, CHAT), actions or make_actions(), transport=fake.transport(), **kw)


def drain(bot: TelegramBot) -> None:
    while bot.send_next() is not None:
        pass


ORDER = {"kind": "order", "alert": True, "title": "پیشنهاد ورود Buy XAUUSD.x", "body": "long text",
         "short": ["Buy Limit XAUUSD.x", "نقطه ورود: 3801.60"],
         "data": {"event": "order", "side": "buy", "kind": "LIMIT", "price": 3801.6, "sl": 3797.5, "tp": 3807.75,
                  "volume": 0.02}}
EVENTS = {  # flag kind -> one page event of that kind
    "signal": ORDER,
    "action": {"kind": "modify", "alert": True, "title": "t", "body": "b",
               "short": ["Buy XAUUSD.x ورود 3801.60: 0.5R", "SL → 3801.60"]},
    "result": {"kind": "exit", "alert": True, "title": "t", "body": "b",
               "short": ["خروج Buy XAUUSD.x — حد سود", "+9.66$"], "data": {"net_pnl": 9.66}},
    "session": {"kind": "session", "title": "جلسه لایو متوقف شد.", "body": "", "ended_reason": "stopped"},
    "summary": {"kind": "summary", "alert": True, "title": "خلاصه روز 2026-12-23 — XAUUSD.x",
                "body": "2 معامله مجازی بسته‌شده (1 سود)، خالص +3.32 دلار"},
    "trade": {"kind": "trade", "alert": True, "title": "سفارش واقعی رد شد", "body": "retcode 10019"},
    "calendar": {"kind": "calendar", "alert": True, "title": "خبر مهم تا 15 دقیقه دیگر: USD",
                 "body": "17:00 — USD Non-Farm Employment Change"},  # economic-event warning (P9)
    "discipline": {"kind": "discipline", "alert": True, "title": "نزدیک حد ضرر هفتگی",
                   "body": "-80.00$ از +100.00$ (80.0٪)."},  # account discipline (P10)
    "ai": {"kind": "ai", "alert": True, "title": "هوش مصنوعی اخبار (پیش از خبر مهم): توقف سیگنال تازه",
           "body": "پیش از NFP محتاط باشید."},  # AI news decision (P13)
}


# ------------------------------------------------------------------------------------------- configuration

def test_bot_is_off_without_env_and_never_shows_the_token(make_settings, caplog) -> None:
    assert create_bot(make_settings(""), make_actions()) is None
    caplog.set_level(logging.WARNING, logger="alpha_engine")
    bad = make_settings("TELEGRAM_BOT_TOKEN=not-a-token-but-secret\nTELEGRAM_CHAT_ID=1\n")
    assert create_bot(bad, make_actions()) is None
    assert "not-a-token-but-secret" not in caplog.text and "malformed" in caplog.text
    assert create_bot(make_settings(f"TELEGRAM_BOT_TOKEN={TOKEN}\nTELEGRAM_CHAT_ID=abc\n"), make_actions()) is None
    settings = make_settings(f"TELEGRAM_BOT_TOKEN={TOKEN}\nTELEGRAM_CHAT_ID={CHAT}\n"
                             "TELEGRAM_PROXY=http://user:pw@127.0.0.1:10809\n")
    bot = create_bot(settings, make_actions())
    assert bot is not None and bot.config.chat_id == CHAT and bot.config.proxy == "http://user:pw@127.0.0.1:10809"
    for view in (repr(settings), str(settings.safe_summary()), repr(bot.config), json.dumps(bot.view())):
        assert TOKEN not in view and "user:pw" not in view and CHAT not in view
    assert settings.safe_summary()["telegram_configured"] is True and bot.view()["chat_id_masked"] == "****4242"


def test_logging_redacts_the_token(make_settings) -> None:
    stream = io.StringIO()
    settings = make_settings(f"TELEGRAM_BOT_TOKEN={TOKEN}\nTELEGRAM_CHAT_ID={CHAT}\n")
    try:
        logging_setup.configure_logging(settings, stream=stream, force=True)
        logging_setup.get_logger("t").warning("url https://api.telegram.org/bot%s/sendMessage", TOKEN)
    finally:
        logging_setup.reset_logging()
    assert TOKEN not in stream.getvalue() and "bot****/sendMessage" in stream.getvalue()
    assert create_bot(settings, make_actions()) is not None
    assert logging.getLogger("httpx").level >= logging.WARNING  # its INFO lines carry the request URL


# ------------------------------------------------------------------------------------------------ sending

def test_signal_is_sent_short_in_persian_to_the_chat() -> None:
    fake = FakeTelegram()
    bot = make_bot(fake)
    bot.on_event(ORDER)
    assert bot.send_next() == 0.0 and bot.send_next() is None
    (method, payload), = fake.calls
    assert method == "sendMessage" and payload["chat_id"] == CHAT
    assert payload["text"] == ("سیگنال: Buy Limit XAUUSD.x\nنقطه ورود: 3801.60\nSL 3797.5 | TP 3807.75\n"
                               "حجم 0.02 لات | ترکیبی")
    assert bot.view()["sent"] == 1


def test_event_texts_of_every_kind() -> None:
    texts = {k: format_event(e, {"trading": True}) for k, e in EVENTS.items()}
    assert all(t is not None and t[0] == k for k, t in texts.items())
    assert texts["action"][1].startswith("اقدام: SL\n") and "SL → 3801.60" in texts["action"][1]
    assert texts["result"][1] == "نتیجه: خروج Buy XAUUSD.x — حد سود\n+9.66$"
    assert texts["session"][1] == "پایان جلسه: جلسه لایو متوقف شد."
    start = format_event({"kind": "session", "title": "شروع جلسه لایو XAUUSD.x — X", "body": "روز ..."},
                         {"trading": False})
    assert start == ("session", "شروع جلسه لایو XAUUSD.x — X\nروز ...\nحالت: فقط سیگنال")
    tp_less = format_event({**ORDER, "data": {**ORDER["data"], "tp": None}}, {})
    assert "TP ندارد" in tp_less[1]
    # not for Telegram: virtual fills, the runner's own start row, console lines, warnings, non-alert trade rows
    for ev in ({"kind": "fill", "alert": True, "title": "x"}, {"kind": "start", "alert": True, "title": "x"},
               {"kind": "log", "title": "x"}, {"kind": "error", "title": "x"}, {"kind": "trade", "title": "row"}):
        assert format_event(ev, {}) is None


@pytest.mark.parametrize("flag", list(FLAG_KEYS))
def test_each_kind_has_its_own_tick(flag) -> None:
    fake, prefs = FakeTelegram(), {key: True for key in FLAG_KEYS.values()}
    bot = make_bot(fake, make_actions(prefs=lambda: prefs))
    prefs[FLAG_KEYS[flag]] = False
    for ev in EVENTS.values():
        bot.on_event(ev)
    drain(bot)
    assert len(fake.sent) == len(EVENTS) - 1
    assert format_event(EVENTS[flag], {})[1] not in fake.sent
    prefs[FLAG_KEYS[flag]] = True  # read at every event: applies at once
    bot.on_event(EVENTS[flag])
    drain(bot)
    assert len(fake.sent) == len(EVENTS)


def test_replays_and_console_lines_never_go_out() -> None:
    fake = FakeTelegram()
    info = {"mode": "replay"}
    bot = make_bot(fake, make_actions(session_info=lambda: info))
    bot.on_event(ORDER)
    info["mode"] = "live"
    bot.on_event({"kind": "log", "title": "Live suggestions ... started"})
    assert bot.send_next() is None and fake.calls == []


def test_ui_notifier_events_carry_the_short_text_and_data_to_listeners() -> None:
    log, seen = EventLog(), []
    log.subscribe(seen.append)
    log.subscribe(lambda ev: 1 / 0)  # a broken listener never breaks the session
    n = UiNotifier(log, None)
    n.notify("t", "b", kind="order", toast=("Buy Limit X", "نقطه ورود: 1"), data={"sl": 1.0})
    assert log.last_seq == 1
    assert seen[0]["alert"] is True and seen[0]["short"] == ["Buy Limit X", "نقطه ورود: 1"]
    assert seen[0]["data"] == {"sl": 1.0}
    log.add("session", "x")
    assert len(seen) == 2 and "alert" not in seen[1]


def test_a_real_session_feeds_the_bot_with_structured_signals(env) -> None:
    """End to end on fixture bars: the runner's alerts reach the event stream with the journal fields."""
    client, mgr = env["client"], env["mgr"]
    upload(client, grid_blocks())
    assert start_replay(client).status_code == 200 and mgr.wait(30)
    events = client.get("/api/events?after=0").json()["events"]
    orders = [e for e in events if e["kind"] == "order"]
    assert orders and all(e["alert"] and e["data"]["sl"] is not None and e["data"]["volume"] > 0 for e in orders)
    kind, text = format_event(orders[0], {"preset_name_fa": "مبتدی"})
    assert kind == "signal" and "\nSL " in text and "حجم " in text and "مبتدی" in text
    assert any(format_event(e, {}) is not None for e in events if e["kind"] == "summary")


# ------------------------------------------------------------------------------------ failures and backoff

def test_network_errors_back_off_then_drop_and_never_leak_the_token(caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="alpha_engine")
    fake = FakeTelegram()
    bot = make_bot(fake, backoff_base=2.0, backoff_max=10.0, max_attempts=5)
    fake.fail = ["net", (502, {"ok": False, "description": "Bad Gateway"}), "net", "net", "net"]
    bot.enqueue("a")
    bot.enqueue("b")
    assert [bot.send_next() for _ in range(5)] == [2.0, 4.0, 8.0, 10.0, 0.0]  # capped, then given up
    assert bot.failed == 1 and fake.sent == ["a"] * 5
    assert bot.send_next() == 0.0 and fake.sent[-1] == "b" and bot.sent == 1  # the next one goes out
    fake.fail = [(429, {"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 7}}),
                 (401, {"ok": False, "description": f"Unauthorized for bot{TOKEN}"})]
    bot.enqueue("c")
    assert bot.send_next() == 7.0  # Telegram's retry_after wins
    assert bot.send_next() == 0.0 and bot.failed == 2  # permanent: dropped at once
    everything = caplog.text + json.dumps(bot.view()) + str(bot.last_error)
    assert TOKEN not in everything and "bot****" in str(bot.last_error)


def test_the_queue_is_bounded_and_drops_the_oldest() -> None:
    bot = make_bot(FakeTelegram(), max_queue=3)
    for i in range(5):
        bot.enqueue(str(i))
    assert bot.view()["queued"] == 3 and bot.dropped == 2
    bot.enqueue("x" * 5000)
    assert len(bot._queue[-1].text) <= 3500


def test_a_dead_network_never_slows_the_session() -> None:
    hang = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        hang.wait(5)
        raise httpx.ConnectTimeout("timeout", request=request)

    log = EventLog()
    bot = TelegramBot(TelegramConfig(TOKEN, CHAT), make_actions(), transport=httpx.MockTransport(handler),
                      backoff_base=0.01)
    log.subscribe(bot.on_event)
    bot.start(poll=False)
    try:
        t0 = time.monotonic()
        for _ in range(50):
            log.add("order", "t", "b", alert=True, short=["s", ""], data={"sl": 1, "tp": 2, "volume": 0.01})
        assert time.monotonic() - t0 < 0.5  # the session thread only queues
    finally:
        hang.set()
        t0 = time.monotonic()
        bot.stop(timeout=3)
        assert time.monotonic() - t0 < 4
    assert not bot.running


def test_api_errors_are_masked() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed {request.url}", request=request)

    api = TelegramApi(TOKEN, transport=httpx.MockTransport(handler))
    with pytest.raises(TelegramError) as info:
        api.call("getMe")
    assert TOKEN not in str(info.value) and info.value.__cause__ is None and info.value.__suppress_context__
    assert api.mask(f"x bot{TOKEN} y {TOKEN}") == "x bot**** y ****"
    with pytest.raises(TelegramError):
        TelegramApi(TOKEN, proxy="socks5://127.0.0.1:1080")  # optional package missing: off, not a crash


# ---------------------------------------------------------------------------------------------- commands

def test_only_the_allowed_chat_may_command(caplog, monkeypatch) -> None:
    monkeypatch.setattr(logging_setup, "DEV_MODE", True)
    caplog.set_level(logging.DEBUG, logger="alpha_engine")
    calls: list[str] = []
    fake = FakeTelegram()
    bot = make_bot(fake, make_actions(panic=lambda: calls.append("panic") or True,
                                      stop=lambda: calls.append("stop") or {}))
    for text in ("/panic", "/stop", "/status", "/start"):
        bot.handle_update(msg(text, chat="999999"))
    bot.handle_update({"update_id": 3, "channel_post": {"chat": {"id": int(CHAT)}, "text": "/panic"}})
    assert calls == [] and bot.send_next() is None  # no reply either
    assert "another chat ****9999 ignored" in caplog.text
    bot.handle_update(msg("/panic@AlphaBot"))
    assert calls == ["panic"]
    drain(bot)
    assert "توقف فوری انجام شد" in fake.sent[-1] and "بسته شدند" in fake.sent[-1]


def test_status_help_unknown_and_stale_commands() -> None:
    fake = FakeTelegram()
    started: list[Any] = []
    bot = make_bot(fake, make_actions(start=lambda *a: started.append(a) or {"refused": ["x"]}))
    bot.handle_update(msg("/status"))
    bot.handle_update(msg("/nope"))
    bot.handle_update(msg("hello"))
    bot.handle_update(msg("/start", date=NOW - STALE_COMMAND_S - 1))
    drain(bot)
    assert fake.sent[0].startswith("هیچ جلسه‌ای در حال اجرا نیست.") and "اجازه معامله: خاموش" in fake.sent[0]
    assert fake.sent[1].startswith("فرمان ناشناخته") and "/panic" in fake.sent[2]
    assert "دیر رسید" in fake.sent[3] and started == []  # a late /start never runs


def test_start_arguments_and_page_questions() -> None:
    fake = FakeTelegram()
    replies: list[dict[str, Any]] = [{"choice_needed": {"x": 1}}, {"day_account_choice": {"x": 1}},
                                     {"refused": ["فایل بلوک پیدا نشد."]},
                                     {"running": True, "preset_names_fa": {PRESET: "مبتدی"}, "blocks_file": "b.csv",
                                      "trade_session": None, "trade_note_fa": "یادداشت"}]
    seen: list[tuple[str, str, str]] = []
    bot = make_bot(fake, make_actions(start=lambda *a: seen.append(a) or replies.pop(0)))
    bot.handle_update(msg("/start"))
    bot.handle_update(msg(f"/start {PRESET} fresh"))
    bot.handle_update(msg("/start مبتدی new continue"))
    bot.handle_update(msg("/start"))
    bot.handle_update(msg("/start nothing"))
    drain(bot)
    assert seen == [(PRESET, "ask", "ask"), (PRESET, "fresh", "ask"), (PRESET, "continue", "new"),
                    (PRESET, "ask", "ask")]
    assert "continue" in fake.sent[0] and "fresh" in fake.sent[0]
    assert f"/start {PRESET} new" in fake.sent[1] and "فایل بلوک پیدا نشد." in fake.sent[2]
    assert fake.sent[3] == "جلسه لایو شروع شد: مبتدی، فایل بلوک b.csv\nحالت: فقط سیگنال\nیادداشت"
    assert fake.sent[4].startswith("پریست پیدا نشد") and PRESET in fake.sent[4]


def test_backlog_is_skipped_and_polling_continues_after_it() -> None:
    fake = FakeTelegram()
    fake.updates = [msg("/panic", update_id=5), msg("/stop", update_id=6)]
    panics: list[int] = []
    bot = make_bot(fake, make_actions(panic=lambda: panics.append(1) or False))
    bot.skip_backlog()
    assert bot.poll_once() == 0 and panics == []  # sent while the program was closed: never run
    assert fake.calls[0][1]["offset"] == -1 and fake.calls[1][1]["offset"] == 7
    fake.updates.append(msg("/panic", update_id=7))
    assert bot.poll_once() == 1 and panics == [1] and bot.poll_once() == 0


def test_polling_thread_answers_commands() -> None:
    fake = FakeTelegram()
    bot = make_bot(fake, poll_timeout=0, clock=time.time)
    bot.start()
    try:
        deadline = time.monotonic() + 5
        while bot._offset is None and time.monotonic() < deadline:
            time.sleep(0.01)
        fake.updates.append(msg("/status", update_id=1, date=time.time()))
        while not fake.sent and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        bot.stop()
    assert fake.sent and fake.sent[0].startswith("هیچ جلسه‌ای")


# ------------------------------------------------------------------------------ app wiring (fake consoles)

X = r"C:\Program Files\xChief MT5\terminal64.exe"
DEMO = {"ok": True, "company": "xChief Ltd", "server": "xChief-MT5", "login_masked": "****5678", "trade_mode": "demo", "connected": True,
        "margin_mode": "hedge", "algo_trading": True, "account_key": "k1"}


class WaitingAdapter:
    """A terminal that "connects" until released: the live session stays running, without MT5."""

    release: threading.Event

    def connect(self) -> Any:
        self.release.wait(30)
        return SimpleNamespace(state="error", server=None, login_masked=None, trade_mode=None, message="test")

    def shutdown(self) -> None:
        pass


class FakeBridge:
    made: ClassVar[list[FakeBridge]] = []

    def __init__(self, permission: dict[str, Any], **kw: Any) -> None:
        self.permission, self.finished = permission, False
        FakeBridge.made.append(self)

    def connect(self) -> float:
        return 500.0

    def attach(self, *a: Any) -> None:
        pass

    def finish(self, reason: str) -> bool:
        self.finished = True
        return True

    def view(self) -> dict[str, Any]:
        return {"finished": self.finished}


@pytest.fixture
def tg(tmp_path, make_settings):
    data = tmp_path / "data"
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data)})
    release = threading.Event()
    adapter = type("A", (WaitingAdapter,), {"release": release})
    mgr = SessionManager(settings, notifier_factory=lambda: None, echo=io.StringIO(), adapter_factory=adapter,
                         bridge_factory=FakeBridge)
    FakeBridge.made.clear()
    fake, made = FakeTelegram(), []

    def factory(actions: BotActions) -> TelegramBot:
        made.append(TelegramBot(TelegramConfig(TOKEN, CHAT), actions, transport=fake.transport(), clock=lambda: NOW))
        return made[0]

    world = SimpleNamespace(rows=[Console(X, "xChief MT5", True)], account=dict(DEMO))
    client = TestClient(create_app(settings, mgr, discover_consoles=lambda: list(world.rows),
                                   probe_console=lambda c: dict(world.account), telegram_factory=factory))
    today = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d")
    folder = store.blocks_dir(data, "price_blocks")
    folder.mkdir(parents=True)
    (folder / "b.csv").write_bytes(blocks_csv([("T1", 3800.0, 3799.0, "blue")], day=today))
    store.write_ui_settings(data, "price_blocks", {"preset": PRESET, "blocks_file": "b.csv"})

    def say(text: str, **kw: Any) -> str:
        n = len(fake.sent)
        made[0].handle_update(msg(text, **kw))
        drain(made[0])
        assert len(fake.sent) == n + 1, fake.sent
        return fake.sent[-1]

    def stop() -> None:
        release.set()
        assert mgr.wait(15)
        release.clear()

    yield SimpleNamespace(client=client, mgr=mgr, bot=made[0], fake=fake, say=say, stop=stop, data=data, world=world,
                          release=release)
    release.set()
    mgr.stop(timeout=10)


def _turn_on(tg, **extra: Any) -> None:
    assert tg.client.post("/api/settings", json={"console": X}).status_code == 200
    r = tg.client.post("/api/trade/enable", json={"confirmed": True, "trade_mode": "demo", "login_masked": "****5678",
                                                  **extra})
    assert r.status_code == 200 and r.json()["mode"] == "may_trade"


def test_start_from_telegram_trades_only_with_a_saved_permission(tg) -> None:
    reply = tg.say("/start")  # mode off: signal only
    assert reply.startswith("جلسه لایو شروع شد:") and "فقط سیگنال" in reply
    assert tg.mgr.running() and tg.mgr.trade_permission is None
    status = tg.say("/status")
    assert "در حال اجراست" in status and "حالت: فقط سیگنال" in status and "اجازه معامله: خاموش" in status
    assert "یک جلسه در حال اجراست" in tg.say("/start")  # one session at a time, as on the page
    tg.stop()
    _turn_on(tg, save=False)  # "may trade" on, "save" UNticked: Telegram never answers the question with yes
    reply = tg.say("/start")
    assert "فقط سیگنال" in reply and "ذخیره نشده" in reply
    assert tg.mgr.trade_permission is None and FakeBridge.made == []
    tg.stop()
    # the user saves the permission on the page (yes + remember) ...
    r = tg.client.post("/api/session/start", json={"preset": PRESET, "blocks_file": "b.csv", "trade": "yes",
                                                    "trade_remember": True})
    assert r.status_code == 200 and r.json()["trade_session"] is not None
    tg.stop()
    # ... then a Telegram start uses that saved permission of the same account
    reply = tg.say("/start")
    assert "معامله خودکار روشن" in reply and tg.mgr.trade_permission is not None
    assert len(FakeBridge.made) == 2 and not FakeBridge.made[-1].finished
    # /panic = the page's instant stop: permission off, the program's positions closed, the session goes on
    reply = tg.say("/panic")
    assert "بسته شدند" in reply and FakeBridge.made[-1].finished
    st = tg.client.get("/api/status").json()
    assert st["running"] and st["trade_session"] is None and st["signal_only"] is True
    assert tg.client.get("/api/trade").json()["mode"] == "signal_only"
    # /stop = the page's stop (the fake terminal lets the session end a moment later)
    threading.Timer(0.2, tg.release.set).start()
    assert tg.say("/stop").startswith("جلسه متوقف شد.") and not tg.mgr.running()
    assert tg.say("/stop") == "هیچ جلسه‌ای در حال اجرا نیست."


def test_another_account_in_the_console_means_signal_only(tg) -> None:
    _turn_on(tg)
    r = tg.client.post("/api/session/start", json={"preset": PRESET, "blocks_file": "b.csv", "trade": "yes",
                                                    "trade_remember": True})
    assert r.json()["trade_session"] is not None
    tg.stop()
    tg.world.account = {**DEMO, "account_key": "other", "login_masked": "****9999"}  # user logged in elsewhere
    reply = tg.say("/start")
    assert "فقط سیگنال" in reply and "معامله ممکن نیست" in reply and tg.mgr.trade_permission is None
    assert len(FakeBridge.made) == 1


def test_block_file_sent_to_the_bot_is_saved_like_the_page_upload(tg) -> None:
    tg.fake.files["f1"] = POST.encode("utf-8")
    reply = tg.say("", document={"file_id": "f1", "file_name": "today.txt", "file_size": len(POST.encode())})
    assert reply.startswith("بلوک‌ها ذخیره شد: blocks_2026-12-11_channel.csv") and "تبدیل شد" in reply
    assert "برای شروع بعدی انتخاب شد." in reply
    folder = store.blocks_dir(tg.data, "price_blocks")
    assert (folder / "blocks_2026-12-11_channel.csv").is_file()
    assert store.read_ui_settings(tg.data, "price_blocks")["blocks_file"] == "blocks_2026-12-11_channel.csv"
    page = tg.client.post("/api/blocks", files={"file": ("today.txt", POST.encode("utf-8"), "text/plain")}).json()
    assert (folder / page["name"]).read_bytes() == (folder / "blocks_2026-12-11_channel.csv").read_bytes()
    tg.fake.files["bad"] = "2026-12-11\n3819 3820\n".encode()
    assert tg.say("", document={"file_id": "bad", "file_name": "x.txt"}).startswith("فایل بلوک پذیرفته نشد:")
    assert "فقط فایل بلوک" in tg.say("", document={"file_id": "p", "file_name": "photo.jpg"})
    assert "۵ مگابایت" in tg.say("", document={"file_id": "f1", "file_name": "a.txt", "file_size": 6 * 1024 * 1024})
    assert "ناموفق" in tg.say("", document={"file_id": "missing", "file_name": "a.txt"})
    assert sorted(p.name for p in folder.iterdir()) == ["b.csv", "blocks_2026-12-11_channel.csv"]


def test_telegram_api_and_settings_ticks(tg, env) -> None:
    view = tg.client.get("/api/telegram").json()
    assert view["configured"] is True and view["chat_id_masked"] == "****4242" and TOKEN not in json.dumps(view)
    assert tg.client.post("/api/telegram/test").json()["queued"] == 1
    saved = tg.client.post("/api/settings", json={"telegram_signal_enabled": False}).json()
    assert saved["telegram_signal_enabled"] is False and saved["telegram_summary_enabled"] is True
    assert "telegram_signal_enabled" not in store.session_stop_params(saved)  # not a strategy parameter
    tg.bot.on_event(ORDER)
    tg.bot.on_event(EVENTS["summary"])
    drain(tg.bot)
    assert len(tg.fake.sent) == 2 and tg.fake.sent[1].startswith("خلاصه روز")
    # without .env keys: off, and the test button says how to switch it on
    off = env["client"]
    assert off.get("/api/telegram").json() == {"configured": False, "running": False}
    r = off.post("/api/telegram/test")
    assert r.status_code == 400 and "TELEGRAM_BOT_TOKEN" in r.json()["detail"]["messages_fa"][0]
    page = off.get("/").text
    assert 'id="tgSignal"' in page and "telegram_trade_enabled" in page


def test_lifespan_starts_and_stops_the_bot(tg) -> None:
    with tg.client:
        assert tg.bot.running
        tg.mgr.log.add("session", "جلسه لایو متوقف شد.", "", ended_reason="stopped")
        deadline = time.monotonic() + 5
        while not tg.fake.sent and time.monotonic() < deadline:
            time.sleep(0.02)
    assert not tg.bot.running and tg.fake.sent == ["پایان جلسه: جلسه لایو متوقف شد."]


def test_packaging_keeps_httpx_for_the_bot() -> None:
    spec = (ENGINE_DIR / "packaging" / "alpha_engine.spec").read_text(encoding="utf-8")
    excludes = spec[spec.index("excludes = ["): spec.index("a = Analysis(")]
    assert '"httpx"' not in excludes and 'hiddenimports += _submodules("httpx")' in spec
