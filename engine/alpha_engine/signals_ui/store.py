"""File storage of the signals UI: saved block files, the live journal read-back, the user's tracking, summaries.

Everything lives under ``<data>/systems/<system>/``:

* ``blocks/<name>.csv`` -- uploaded block files (validated with the system's own input loader before saving);
* ``live/<YYYY-MM-DD>/suggestions.csv`` + ``events.csv`` -- written by :class:`~alpha_engine.systems.live.Journal`
  (read-only here); replays are in ``live/replay-<YYYY-MM-DD>/``;
* ``live/ui_settings.json`` -- the settings page (preset, block file, account balance, open-risk budget, console);
* ``live/tracking.csv`` -- what the user did with each suggestion (taken / skipped / closed = "I exited by hand" /
  pending + actual prices),
  upserted by ``(date, session_id, order_id)``; every write goes to a temp file first and then replaces the file,
  so a crash can never leave a half-written tracking file.

Virtual outcome of a suggestion = the journal events of the same ``(session_id, order_id)``: ``fill`` -> open,
``exit`` -> TP / SL / closed with its net P&L, ``cancel`` / ``expire`` -> withdrawn; nothing yet -> pending.

Risk and reward at 0.01 lot (gross, before costs): ``|ref - SL| x contract_size x 0.01`` and
``|TP - ref| x contract_size x 0.01``, where ``ref`` is the Limit price, or for a MARKET entry the reference
price the SL/TP were computed from (the bid at the alert). Example: Buy MARKET, bid 3801.60, SL 3797.50,
TP 3807.75, contract 100 oz -> risk 4.10 x 100 x 0.01 = 4.10 USD, reward 6.15 x 100 x 0.01 = 6.15 USD.

Real orders of the program (roadmap E6, :mod:`alpha_engine.real_journal`): a suggestion the program handled itself gets
``real`` (state, entry, exit, net P&L from the broker's history). Without a report of the user it also fills the user's
columns (``track_source`` = ``robot``): open -> ``taken``, closed -> ``closed`` with the real numbers, not sent or never
filled -> ``skipped``. A report of the user always wins. The shared daily loss limit thus counts the real results.

Summary math (per day and per ISO week), worked example -- one day, three suggestions:
A exits at TP net +9.66, B at SL net -6.34, C is cancelled; the user took A (actual +8.50) and B (actual -7.00)
and skipped C. Then: suggestions 3, taken 2, skipped 1, virtual wins 1, losses 1 (a closed trade with net <= 0
is a loss), virtual net +3.32, win rate 1 / 2 = 50 %, actual net +1.50, virtual net of the TAKEN ones +3.32,
difference actual - virtual(taken) = -1.82.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import math
import os
import re
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pandas as pd

from ..logging_setup import get_logger, is_dev_mode
from ..real_journal import read_real, totals
from ..systems.base import TradingSystem
from ..systems.price_blocks.text_blocks import looks_like_blocks_text, parse_blocks_text, text_blocks_filename
from . import discipline_rules

logger = get_logger(__name__)

TEHRAN_OFFSET = pd.Timedelta(hours=3, minutes=30)  # Iran Standard Time, no DST since 2022
TRACK_STATUSES = ("taken", "skipped", "closed", "pending")  # closed = taken, then exited by hand
# display time zones the page offers (IANA names; "local" = the browser/Windows clock). Display only: trading
# days, blocks and journals stay on UTC.
DISPLAY_TZS = ("Asia/Tehran", "Europe/London", "UTC", "America/New_York", "local")
UI_SETTINGS_DEFAULTS: dict[str, Any] = {"preset": None, "blocks_file": None, "initial_balance": 1000.0,
                                        "max_open_risk_pct": 10.0, "display_tz": "Asia/Tehran",
                                        # risk per signal for presets with risk-based volume (Live 3, 2026-12-11)
                                        "risk_pct": 2.0,
                                        # fixed-step ladder (Live3-S2, 2026-12-11): leg 2 distance, its SL offset, ratio
                                        "ladder_step": 3.0, "ladder_sl_step": 3.0, "ladder_ratio": 2.0,
                                        # no-confirmation entry (Live3-NC, 2026-12-11): placing distance, near-edge share %
                                        "pending_arm": 3.0, "pending_near_pct": 40.0,
                                        # session auto-stop (user 2026-12-11): each rule on/off + its number
                                        "stop_consec_enabled": True, "stop_consec_count": 2,
                                        "stop_losses_enabled": True, "stop_losses_count": 3,
                                        "stop_loss_pct_enabled": False, "stop_loss_pct": 3.0,
                                        "stop_profit_pct_enabled": False, "stop_profit_pct": 6.0,
                                        # shared daily account loss limit (user 2026-12-15): % of the day-start
                                        # balance, all of today's sessions together; worst-case check with open risk
                                        "day_loss_pct_enabled": False, "day_loss_pct": 7.0,
                                        "day_open_risk_enabled": False,
                                        # account rule "no hedging" (user 2026-12-18): never buy and sell at once
                                        "no_hedge_enabled": False,
                                        # live: no NEW entry from this local time on, open positions go on
                                        # (user 2026-12-25)
                                        "entry_end_enabled": False, "entry_end_local": "14:00",
                                        # notifications (user 2026-12-18): each one can be switched off entirely
                                        "notify_toast_enabled": True, "notify_browser_enabled": True,
                                        "notify_sound_enabled": True,
                                        # Telegram messages (P3, 2026-12-23): each kind on/off (the bot itself is
                                        # on only with TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID in .env)
                                        "telegram_signal_enabled": True, "telegram_action_enabled": True,
                                        "telegram_result_enabled": True, "telegram_session_enabled": True,
                                        "telegram_summary_enabled": True, "telegram_trade_enabled": True,
                                        "telegram_calendar_enabled": True,  # economic-event warnings (P9)
                                        "telegram_ai_enabled": True,  # AI news decisions (P13)
                                        # the ONE MT5 console of prices, signals and orders (section 1.3, user
                                        # 2026-12-23); "" = default (xChief if found, else MT5_TERMINAL_PATH)
                                        "console": "",
                                        # "may trade" is saved for later sessions unless the user unticks it (one
                                        # initial permission, user 2026-12-23); the tick remembers the last choice
                                        "trade_save_default": True,
                                        # account discipline (P10): day/week/month loss caps and profit targets
                                        **discipline_rules.defaults()}
# session auto-stop rules: (enabled key, value key, min, max, integer?)
STOP_RULES: tuple[tuple[str, str, float, float, bool], ...] = (
    ("stop_consec_enabled", "stop_consec_count", 1, 100, True),
    ("stop_losses_enabled", "stop_losses_count", 1, 100, True),
    ("stop_loss_pct_enabled", "stop_loss_pct", 0.1, 100.0, False),
    ("stop_profit_pct_enabled", "stop_profit_pct", 0.1, 1000.0, False),
    ("day_loss_pct_enabled", "day_loss_pct", 0.1, 100.0, False),
)
TELEGRAM_FLAGS = ("telegram_signal_enabled", "telegram_action_enabled", "telegram_result_enabled",
                  "telegram_session_enabled", "telegram_summary_enabled", "telegram_trade_enabled",
                  "telegram_calendar_enabled", "telegram_ai_enabled")
SETTINGS_FLAGS = ("day_open_risk_enabled", "no_hedge_enabled", "entry_end_enabled", "notify_toast_enabled", "notify_browser_enabled",
                  "notify_sound_enabled", "trade_save_default", *TELEGRAM_FLAGS)  # plain on/off settings
TRACK_COLUMNS = ("date", "session_id", "order_id", "status", "actual_entry", "actual_sl", "actual_tp",
                 "actual_exit", "actual_pnl_usd", "note", "updated_utc", "actual_volume")
TRACK_NUMBERS = ("actual_entry", "actual_sl", "actual_tp", "actual_exit", "actual_pnl_usd", "actual_volume")
EXPORT_COLUMNS = ("date", "mode", "session_id", "order_id", "phase", "placed_utc", "placed_tehran", "preset",
                  "params_hash", "strategy", "block", "side", "kind", "entry_price", "market_bid", "market_ask",
                  "ref_price", "ref_source", "sl", "tp", "tp_note", "volume", "expires_utc", "reason_fa",
                  "risk_usd_001", "reward_usd_001", "virtual_status", "fill_utc", "fill_price", "exit_utc",
                  "exit_price", "exit_reason", "virtual_pnl", "cancel_reason", "track_status", "actual_entry",
                  "actual_sl", "actual_tp", "actual_exit", "actual_pnl_usd", "actual_volume", "note", "track_updated_utc",
                  "cur_sl", "cur_tp", "moves", "last_move_utc", "last_move_r",
                  "track_source", "real_state", "real_reason", "real_entry_slip", "real_exit_slip")
DEFAULT_CONTRACT_SIZE = 100.0
MAX_NOTE = 500
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._\-]+")
_track_lock = threading.Lock()


class StoreError(ValueError):
    """A request the store refuses; ``messages_fa`` are shown as-is."""

    def __init__(self, messages_fa: Sequence[str]) -> None:
        self.messages_fa = list(messages_fa)
        super().__init__("\n".join(self.messages_fa))


# ------------------------------------------------------------------------------------------------ helpers

def system_dir(data_dir: Path, system: str) -> Path:
    return Path(data_dir) / "systems" / system


def blocks_dir(data_dir: Path, system: str) -> Path:
    return system_dir(data_dir, system) / "blocks"


def live_dir(data_dir: Path, system: str) -> Path:
    return system_dir(data_dir, system) / "live"


def discipline_path(data_dir: Path, system: str) -> Path:
    """The account-discipline book (P10, :mod:`.discipline_rules`)."""
    return live_dir(data_dir, system) / "discipline.jsonl"


def tracking_path(data_dir: Path, system: str) -> Path:
    return live_dir(data_dir, system) / "tracking.csv"


def ui_settings_path(data_dir: Path, system: str) -> Path:
    return live_dir(data_dir, system) / "ui_settings.json"


def read_ui_settings(data_dir: Path, system: str, *, strict: bool = False) -> dict[str, Any]:
    """Saved settings over the defaults. A file that cannot be read gives the defaults, or with ``strict`` (before a
    write) a :class:`StoreError`, so a briefly locked file is never overwritten with the defaults."""
    import json

    out = dict(UI_SETTINGS_DEFAULTS)
    path = ui_settings_path(data_dir, system)
    if path.is_file():
        try:
            saved = json.loads(_read_retry(path))
            if isinstance(saved, dict):
                out.update({k: saved[k] for k in UI_SETTINGS_DEFAULTS if k in saved})
                if "console" not in saved and saved.get("trade_console"):  # before 2026-12-23: the trade console
                    out["console"] = str(saved["trade_console"])
        except (OSError, ValueError):
            if strict:
                raise StoreError(["فایل تنظیمات الان خوانده نشد؛ دوباره ذخیره کنید."]) from None
            if is_dev_mode():
                logger.debug("signals ui: unreadable settings %s", path, exc_info=True)
    return out


def session_stop_params(ui: Mapping[str, Any]) -> dict[str, Any]:
    """The settings page's session auto-stop rules -> live parameter overrides of the price-blocks system.

    A rule that is off maps to 0 (= off): ``max_consecutive_losses`` / ``max_daily_losses`` (counts; both off ->
    ``daily_loss_limit`` False) and ``daily_loss_stop_pct`` / ``daily_profit_stop_pct`` (% of the balance at the
    session start). Example: consecutive 2 on, total 3 off, loss 3 % on, profit off -> ``daily_loss_limit`` True,
    ``max_consecutive_losses`` 2, ``max_daily_losses`` 0, ``daily_loss_stop_pct`` 3.0, ``daily_profit_stop_pct`` 0.0.
    ``day_open_risk_enabled`` -> ``daily_stop_open_risk`` (always passed, True or False: False is the parameter's
    default, so two sessions with the same settings keep the same ``params_hash``). The shared daily limit
    (``day_loss_pct``) is NOT a parameter: see :func:`day_carry` and the worker. ``no_hedge_enabled`` -> ``no_hedge``
    (account rule, always passed like ``daily_stop_open_risk``)."""
    d = {**UI_SETTINGS_DEFAULTS, **{k: v for k, v in ui.items() if v is not None}}
    consec = int(d["stop_consec_count"]) if d["stop_consec_enabled"] else 0
    losses = int(d["stop_losses_count"]) if d["stop_losses_enabled"] else 0
    return {"daily_loss_limit": bool(consec or losses), "max_consecutive_losses": consec, "max_daily_losses": losses,
            "daily_loss_stop_pct": float(d["stop_loss_pct"]) if d["stop_loss_pct_enabled"] else 0.0,
            "daily_profit_stop_pct": float(d["stop_profit_pct"]) if d["stop_profit_pct_enabled"] else 0.0,
            "daily_stop_open_risk": bool(d["day_open_risk_enabled"]),
            "no_hedge": bool(d["no_hedge_enabled"])}


def session_overrides(system: TradingSystem, preset: str, saved: Mapping[str, Any],
                      explicit: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Live parameter overrides of one session from the settings page (shared by live sessions and backtests).

    ``explicit`` (balance / open-risk budget of the start request) wins over ``saved``. The ladder / no-confirmation
    values are passed only to the presets that read them (keeps the other presets' ``params_hash``); then the stop
    rules and account rules (:func:`session_stop_params`)."""
    explicit = explicit or {}
    overrides: dict[str, Any] = {k: (explicit.get(k) if explicit.get(k) is not None else saved.get(k))
                                 for k in ("initial_balance", "max_open_risk_pct")}
    overrides["risk_pct"] = float(saved.get("risk_pct", 2.0))  # used by presets with risk-based volume
    preset_params, _ = system.resolve_params(preset) if preset in system.variants else ({}, [])
    if preset_params.get("entry_ladder") == "step2":
        for key, default in (("ladder_step", 3.0), ("ladder_sl_step", 3.0), ("ladder_ratio", 2.0)):
            overrides[key] = float(saved.get(key, default))
    if preset_params.get("entry_mode") == "pending":
        overrides["pending_arm"] = float(saved.get("pending_arm", 3.0))
        overrides["pending_near_share"] = float(saved.get("pending_near_pct", 40.0)) / 100.0
    overrides.update(session_stop_params(saved))
    return overrides


def write_ui_settings(data_dir: Path, system: str, values: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and save; returns the stored settings. Balance > 0, budget 0..100 % (0 = no cap)."""
    import json

    current = read_ui_settings(data_dir, system, strict=True)
    errors: list[str] = []
    for key in ("initial_balance", "max_open_risk_pct", "risk_pct", "ladder_step", "ladder_sl_step", "ladder_ratio",
                "pending_arm", "pending_near_pct"):
        if key in values and values[key] is not None:
            num = _num(values[key])
            if num is None:
                errors.append(f"مقدار {key} عدد معتبر نیست.")
                continue
            current[key] = num
    for key in ("preset", "blocks_file"):
        if key in values and values[key] is not None:
            current[key] = str(values[key])[:200]
    if values.get("console") is not None:  # "" = the default console; the API checks that the console exists
        current["console"] = str(values["console"])[:500]
    for flag in SETTINGS_FLAGS:
        if values.get(flag) is not None:
            current[flag] = bool(values[flag])
    for flag, key, lo, hi, integer in STOP_RULES:
        if values.get(flag) is not None:
            current[flag] = bool(values[flag])
        if values.get(key) is not None:
            num = _num(values[key])
            if num is None or not (lo <= num <= hi) or (integer and num != int(num)):
                kind = "عدد صحیح" if integer else "عدد"
                errors.append(f"مقدار {key} باید {kind} بین {lo:g} و {hi:g} باشد.")
                continue
            current[key] = int(num) if integer else num
    if values.get("entry_end_local") is not None:
        hm = str(values["entry_end_local"])
        if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", hm):
            current["entry_end_local"] = hm
        else:
            errors.append("ساعت پایان سیگنال جدید باید به شکل HH:MM باشد.")
    if values.get("display_tz") is not None:
        if values["display_tz"] in DISPLAY_TZS:
            current["display_tz"] = values["display_tz"]
        else:
            errors.append(f"منطقه زمانی باید یکی از {', '.join(DISPLAY_TZS)} باشد.")
    if not (1.0 <= float(current["initial_balance"]) <= 1e9):
        errors.append("موجودی حساب باید بین ۱ و ۱۰۰۰۰۰۰۰۰۰ دلار باشد.")
    if not (0.0 <= float(current["max_open_risk_pct"]) <= 100.0):
        errors.append("سقف ریسک باید بین ۰ و ۱۰۰ درصد باشد.")
    if not (0.1 <= float(current["risk_pct"]) <= 20.0):
        errors.append("ریسک هر سیگنال باید بین ۰٫۱ و ۲۰ درصد باشد.")
    if not (0.1 <= float(current["ladder_step"]) <= 100.0):
        errors.append("فاصله پله دوم باید بین ۰٫۱ و ۱۰۰ دلار باشد.")
    if not (0.0 <= float(current["ladder_sl_step"]) <= 100.0):
        errors.append("فاصله حد ضرر پله دوم باید بین ۰ و ۱۰۰ دلار باشد.")
    if not (0.1 <= float(current["ladder_ratio"]) <= 20.0):
        errors.append("نسبت حجم پله دوم باید بین ۰٫۱ و ۲۰ باشد.")
    if not (0.5 <= float(current["pending_arm"]) <= 20.0):
        errors.append("فاصله گذاشتن Limit باید بین ۰٫۵ و ۲۰ دلار باشد.")
    if not (5.0 <= float(current["pending_near_pct"]) <= 95.0):
        errors.append("سهم حجم لبه نزدیک باید بین ۵ و ۹۵ درصد باشد.")
    errors.extend(discipline_rules.validate(current, values))
    if errors:
        raise StoreError(errors)
    _atomic_write(ui_settings_path(data_dir, system),
                  json.dumps(current, ensure_ascii=False, indent=2).encode("utf-8"))
    return current


def tehran(ts: Any) -> str:
    """``2026-12-08T10:30:00Z`` -> ``14:00`` (UTC+3:30); ``""`` for an empty value."""
    if ts in (None, ""):
        return ""
    t = pd.Timestamp(ts)
    t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
    return (t + TEHRAN_OFFSET).strftime("%H:%M")


def _num(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return [dict(r) for r in csv.DictReader(fh)]


def _read_retry(path: Path, attempts: int = 5, delay: float = 0.05) -> str:
    """Read a small file that another thread may be replacing at this moment (Windows locks it briefly)."""
    for _ in range(attempts - 1):
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise
        except OSError:
            time.sleep(delay)
    return path.read_text(encoding="utf-8")


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _csv_bytes(columns: Sequence[str], rows: Iterable[Mapping[str, Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(columns), extrasaction="ignore", lineterminator="\r\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({c: ("" if row.get(c) is None else row.get(c)) for c in columns})
    return ("﻿" + buf.getvalue()).encode("utf-8")


def parse_day(text: str | None, *, default: dt.date | None = None) -> dt.date:
    if not text:
        if default is None:
            raise StoreError(["تاریخ داده نشده است."])
        return default
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        raise StoreError([f"تاریخ «{text}» باید به شکل YYYY-MM-DD باشد."]) from None


# ------------------------------------------------------------------------------------------------- blocks

def safe_blocks_name(original: str | None, today: dt.date) -> str:
    """Base name only, ``[A-Za-z0-9._-]``, ``.csv``; otherwise ``blocks_<date>.csv``."""
    base = Path((original or "").replace("\\", "/")).name
    stem = _SAFE_NAME.sub("_", Path(base).stem).strip("._-")
    if not stem:
        return f"blocks_{today.isoformat()}.csv"
    return f"{stem[:80]}.csv"


def describe_blocks(system: TradingSystem, data: bytes, source: str, day: dt.date) -> dict[str, Any]:
    """Validate ``data`` with the system's own input loader; Persian messages, counts and day coverage."""
    try:
        block_set = system.load_input("blocks", data, source)
    except ValueError as exc:
        return {"ok": False, "messages_fa": [str(exc)], "blocks_total": 0, "blocks_today": 0, "days": []}
    blocks = list(block_set.blocks)
    start = pd.Timestamp(day.isoformat(), tz="UTC")
    end = start + pd.Timedelta(days=1)
    today = [b for b in blocks if b.valid_from < end and b.expires_at > start]
    days = sorted({b.day for b in blocks})
    messages = [f"{len(block_set.raw)} بلوک خوانده شد ({len(blocks)} بلوک پس از ادغام بلوک‌های چسبیده)."]
    if today:
        messages.append(f"{len(today)} بلوک برای امروز ({day.isoformat()}) معتبر است.")
    else:
        span = f"{days[0]} تا {days[-1]}" if days else "-"
        messages.append(f"هیچ بلوکی برای امروز ({day.isoformat()}) معتبر نیست؛ روزهای فایل: {span}.")
    return {"ok": True, "messages_fa": messages, "blocks_total": len(blocks), "blocks_today": len(today),
            "days": days, "first_day": days[0] if days else None, "last_day": days[-1] if days else None}


def save_blocks(data_dir: Path, system: TradingSystem, data: bytes, original_name: str | None,
                day: dt.date) -> dict[str, Any]:
    """Validate, then save to ``blocks/<safe name>``; an invalid file is never saved (:class:`StoreError`).

    Price blocks also accept the channel's daily post as plain text (a ``.txt`` file, or any body that does not
    start with the CSV header): it is converted by :mod:`alpha_engine.systems.price_blocks.text_blocks` and saved
    as ``blocks_<day>_channel.csv``."""
    if not data:
        raise StoreError(["فایل خالی است."])
    if len(data) > 5 * 1024 * 1024:
        raise StoreError(["فایل بلوک‌ها بزرگ‌تر از ۵ مگابایت است."])
    converted: list[str] = []
    if system.name == "price_blocks" and looks_like_blocks_text(data, original_name):
        # the channel's daily post as plain text -> the blocks CSV (see text_blocks); saved as the CSV only
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise StoreError(["فایل متنی بلوک‌ها باید با کدگذاری UTF-8 ذخیره شده باشد."]) from None
        try:
            parsed = parse_blocks_text(text, fallback_day=day)
        except ValueError as exc:
            raise StoreError([str(exc)]) from None
        data, original_name = parsed.csv_bytes, text_blocks_filename(parsed.day)
        converted.append(f"فایل متنی به CSV تبدیل شد: {parsed.count} بلوک برای روز {parsed.day.isoformat()}"
                         + (" (تاریخ در متن نبود؛ امروز در نظر گرفته شد)." if parsed.day_source == "fallback" else "."))
    name = safe_blocks_name(original_name, day)
    info = describe_blocks(system, data, name, day)
    if not info["ok"]:
        raise StoreError(info["messages_fa"])
    info["messages_fa"] = converted + info["messages_fa"]
    path = blocks_dir(data_dir, system.name) / name
    replaced = path.exists()
    _atomic_write(path, data)
    if replaced:
        info["messages_fa"].append(f"فایل هم‌نام «{name}» جایگزین شد.")
    if is_dev_mode():
        logger.debug("signals ui: blocks saved %s (%d bytes, %d today, replaced=%s)", path, len(data),
                     info["blocks_today"], replaced)
    return {**info, "name": name, "replaced": replaced}


def resolve_blocks_file(data_dir: Path, system: str, name: str) -> Path:
    """A saved block file by its bare name (no paths: ``..``/folders are refused)."""
    if not name or Path(name).name != name or name.startswith("."):
        raise StoreError([f"نام فایل بلوک نامعتبر است: {name}"])
    path = blocks_dir(data_dir, system) / name
    if not path.is_file():
        raise StoreError([f"فایل بلوک «{name}» پیدا نشد؛ اول آن را بارگذاری کنید."])
    return path


def list_blocks(data_dir: Path, system: TradingSystem, day: dt.date) -> list[dict[str, Any]]:
    folder = blocks_dir(data_dir, system.name)
    if not folder.is_dir():
        return []
    out = []
    for path in sorted(folder.glob("*.csv"), key=lambda p: p.stat().st_mtime, reverse=True):
        info = describe_blocks(system, path.read_bytes(), path.name, day)
        modified = pd.Timestamp(path.stat().st_mtime, unit="s", tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ")
        out.append({"name": path.name, "size": path.stat().st_size, "modified_utc": modified, **info})
    return out


# ------------------------------------------------------------------------------------------------ journal

def _journal_dir(data_dir: Path, system: str, day: dt.date, replay: bool) -> Path:
    return live_dir(data_dir, system) / (f"replay-{day.isoformat()}" if replay else day.isoformat())


def _contract_sizes(folder: Path) -> dict[str, float]:
    import json

    out: dict[str, float] = {}
    for path in folder.glob("session-*.json"):
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
            out[str(info.get("session_id"))] = float(info.get("costs", {}).get("contract_size") or
                                                     DEFAULT_CONTRACT_SIZE)
        except (OSError, ValueError, TypeError, AttributeError):
            if is_dev_mode():
                logger.debug("signals ui: unreadable session file %s", path, exc_info=True)
    return out


def _outcome(events: list[dict[str, str]]) -> dict[str, Any]:
    out: dict[str, Any] = {"virtual_status": "pending", "fill_utc": None, "fill_price": None, "exit_utc": None,
                           "exit_price": None, "exit_reason": None, "virtual_pnl": None, "cancel_reason": None,
                           # R-step trail (Live 3): the latest virtual SL/TP after the "modify" events
                           "cur_sl": None, "cur_tp": None, "moves": 0, "last_move_utc": None, "last_move_r": None}
    for ev in events:
        kind = ev.get("event")
        if kind == "fill":
            out.update(fill_utc=ev.get("time_utc"), fill_price=_num(ev.get("price")))
            if out["virtual_status"] == "pending":
                out["virtual_status"] = "open"
        elif kind == "modify":
            out.update(cur_sl=_num(ev.get("sl")), cur_tp=_num(ev.get("tp")), moves=out["moves"] + 1,
                       last_move_utc=ev.get("time_utc"), last_move_r=ev.get("reason") or None)
        elif kind == "partial":  # P12: profit locked by an automatic partial close, part of the order's result
            out["partial_pnl"] = round((out.get("partial_pnl") or 0.0) + (_num(ev.get("net_pnl")) or 0.0), 2)
        elif kind == "exit":
            reason = ev.get("reason") or ""
            net = _num(ev.get("net_pnl"))
            if net is not None and out.get("partial_pnl"):
                net = round(net + out["partial_pnl"], 2)
            out.update(exit_utc=ev.get("time_utc"), exit_price=_num(ev.get("price")), exit_reason=reason,
                       virtual_pnl=net,
                       virtual_status={"TP": "tp", "SL": "sl", "END_OF_DATA": "eod", "WINDOW_END": "window_end",
                                       "TRAIL": "trail", "DAY_CLOSE": "day_close",
                                       "INVALIDATED": "invalidated"}.get(reason, "closed"))
        elif kind in ("cancel", "expire") and out["virtual_status"] in ("pending", "open"):
            out.update(virtual_status="expired" if kind == "expire" else "cancelled", cancel_reason=ev.get("reason"))
    return out


def _risk_reward(row: Mapping[str, str], contract: float) -> tuple[float | None, float | None]:
    ref = _num(row.get("entry_price")) if row.get("kind") != "MARKET" else _num(row.get("ref_price"))
    sl, tp = _num(row.get("sl")), _num(row.get("tp"))
    lots = 0.01
    risk = round(abs(ref - sl) * contract * lots, 2) if ref is not None and sl is not None else None
    reward = round(abs(tp - ref) * contract * lots, 2) if ref is not None and tp is not None else None
    return risk, reward


def read_tracking(data_dir: Path, system: str) -> dict[tuple[str, str, str], dict[str, str]]:
    return {(r.get("date", ""), r.get("session_id", ""), r.get("order_id", "")): r
            for r in _read_csv(tracking_path(data_dir, system))}


def _real_sessions(folder: Path) -> dict[str, dict[str, Any]]:
    """Real orders of a live day, by session id (sessions that only gave signals have no file)."""
    found = {p.stem[len("real-"):]: read_real(p) for p in sorted(folder.glob("real-*.jsonl"))}
    return {sid: real for sid, real in found.items() if real is not None}


def _apply_real(item: dict[str, Any], real: Mapping[str, Any]) -> None:
    """Show what the program really did; fill the user's columns unless the user reported something."""
    item["real"] = {k: v for k, v in real.items() if k not in ("token", "ticket", "order_id")}
    item.update(real_state=real["state"], real_reason=real["reason"], real_entry_slip=real["entry_slip"],
                real_exit_slip=real["exit_slip"])
    status = {"open": "taken", "closed": "closed", "not_sent": "skipped", "unfilled": "skipped"}.get(real["state"])
    if item["track_status"] or status is None:
        return
    item.update(track_status=status, track_source="robot")
    if status != "skipped":
        item.update(actual_entry=real["entry"], actual_sl=real["sl"], actual_tp=real["tp"], actual_exit=real["exit"],
                    actual_volume=real["volume"])
    if status == "closed":
        item["actual_pnl_usd"] = real["pnl"]


def day_suggestions(data_dir: Path, system: str, day: dt.date, *, replay: bool = False,
                    tracking: Mapping[tuple[str, str, str], Mapping[str, str]] | None = None) -> list[dict[str, Any]]:
    """The day's suggestions (newest first) + virtual outcome + the user's tracking fields."""
    folder = _journal_dir(data_dir, system, day, replay)
    suggestions = _read_csv(folder / "suggestions.csv")
    if not suggestions:
        return []
    suggestions, inherited = _merge_continued(folder, suggestions)
    events: dict[tuple[str, str], list[dict[str, str]]] = {}
    for ev in _read_csv(folder / "events.csv"):
        if ev.get("order_id"):
            events.setdefault((ev.get("session_id", ""), ev["order_id"]), []).append(ev)
    contracts = _contract_sizes(folder)
    reals = {} if replay else _real_sessions(folder)
    tracking = tracking if tracking is not None else read_tracking(data_dir, system)
    after = {} if replay else discipline_rules.book(discipline_path(data_dir, system)).after_limit()
    out: list[dict[str, Any]] = []
    for row in suggestions:
        sid, oid = row.get("session_id", ""), row.get("order_id", "")
        risk, reward = _risk_reward(row, contracts.get(sid, DEFAULT_CONTRACT_SIZE))
        track = tracking.get((day.isoformat(), sid, oid)) or {}
        for old in inherited.get((sid, oid), ()):  # a continued session keeps the user's report of the old row
            if track:
                break
            track = tracking.get((day.isoformat(), old, oid)) or {}
        item: dict[str, Any] = {
            "date": day.isoformat(), "mode": "replay" if replay else "live", **row,
            "placed_tehran": tehran(row.get("placed_utc")),
            "risk_usd_001": risk, "reward_usd_001": reward, **_outcome(events.get((sid, oid), [])),
            "track_status": track.get("status") or None,
            "track_updated_utc": track.get("updated_utc") or None, "note": track.get("note") or "",
            "track_source": "user" if track.get("status") else None, "real": None, "real_state": None,
            "real_reason": None, "real_entry_slip": None, "real_exit_slip": None,
            # made after an account-discipline limit (P10): shown as «بعد از حد», never traded automatically
            "after_limit": after.get((sid, oid)) or next((after[(s, oid)] for s in inherited.get((sid, oid), ())
                                                          if (s, oid) in after), None),
        }
        for col in TRACK_NUMBERS:
            item[col] = _num(track.get(col))
        for s in (sid, *inherited.get((sid, oid), ())):  # a continued row: what the earlier session really did
            if oid in reals.get(s, {}).get("orders", {}):
                _apply_real(item, reals[s]["orders"][oid])
                break
        for col in ("entry_price", "market_bid", "market_ask", "ref_price", "sl", "tp", "volume"):
            item[col] = _num(row.get(col))
        out.append(item)
    out.sort(key=lambda r: (r.get("placed_utc") or "", r.get("logged_utc") or ""), reverse=True)
    return out


def _session_infos(folder: Path) -> dict[str, dict[str, Any]]:
    """Every ``session-<id>.json`` of a journal folder, by session id."""
    out: dict[str, dict[str, Any]] = {}
    for path in sorted(folder.glob("session-*.json")):
        sid = path.stem[len("session-"):]
        info = _session_info(folder, sid)
        if info:
            out[sid] = info
    return out


def _merge_continued(folder: Path, suggestions: list[dict[str, str]]
                     ) -> tuple[list[dict[str, str]], dict[tuple[str, str], tuple[str, ...]]]:
    """Rows of a session that a later session continued (``continues`` in its session file) are replaced by the
    later session's row of the same order id: one row per order, the original placement data (time, market price,
    levels) kept, and the old session ids returned (newest first) so the user's tracking carries over."""
    infos = _session_infos(folder)
    chains = {sid: tuple(info.get("continues") or ()) for sid, info in infos.items() if info.get("continues")}
    if not chains:
        return suggestions, {}
    by_key = {(r.get("session_id", ""), r.get("order_id", "")): r for r in suggestions}
    hidden: set[tuple[str, str]] = set()
    inherited: dict[tuple[str, str], tuple[str, ...]] = {}
    merged: list[dict[str, str]] = []
    for row in suggestions:
        sid, oid = row.get("session_id", ""), row.get("order_id", "")
        olds = tuple(reversed(chains.get(sid, ())))
        found = [old for old in olds if (old, oid) in by_key]
        if found:
            hidden.update((old, oid) for old in found)
            inherited[(sid, oid)] = tuple(found)
            original = by_key[(found[-1], oid)]  # the first session that announced it
            row = {**original, "session_id": sid, "continued_from": found[-1]}
        merged.append(row)
    return [r for r in merged if (r.get("session_id", ""), r.get("order_id", "")) not in hidden], inherited


def open_orders(folder: Path, session_id: str) -> list[str]:
    """Order ids of a session still working or open (virtual) when its journal ends."""
    state: dict[str, str] = {}
    for ev in _read_csv(folder / "events.csv"):
        if ev.get("session_id") != session_id or not ev.get("order_id"):
            continue
        kind = ev.get("event") or ""
        if kind in ("order", "fill", "modify"):
            state.setdefault(ev["order_id"], "open")
        elif kind in ("exit", "cancel", "expire"):
            state[ev["order_id"]] = "done"
    return [oid for oid, st in state.items() if st == "open"]


def continue_candidate(data_dir: Path, system: str, day: dt.date, *, preset: str, params_hash: str,
                       blocks_sha256: str | None) -> dict[str, Any] | None:
    """The day's latest live session, when it left orders/positions open (else ``None``): may the new session
    continue it? Only with the same preset, parameters and blocks (``reasons_fa`` say why not)."""
    folder = _journal_dir(data_dir, system, day, False)
    infos = _session_infos(folder)
    if not infos:
        return None
    sid = max(infos)
    info = infos[sid]
    pending = open_orders(folder, sid)
    if not pending:
        return None
    reasons: list[str] = []
    if info.get("preset") != preset:
        reasons.append(f"پریست جلسه قبلی «{info.get('preset')}» بود.")
    elif info.get("params_hash") != params_hash:
        reasons.append("تنظیمات (موجودی، ریسک یا محدودیت‌ها) با جلسه قبلی فرق دارد.")
    old_sha = ((info.get("inputs") or {}).get("blocks") or {}).get("sha256")
    if blocks_sha256 is not None and old_sha != blocks_sha256:
        reasons.append("فایل بلوک با جلسه قبلی فرق دارد.")
    return {"session_id": sid, "started_at_utc": info.get("started_at_utc"),
            "run_start_utc": info.get("run_start_utc"), "continues": [*(info.get("continues") or []), sid],
            "open": len(pending), "preset": info.get("preset"), "continuable": not reasons, "reasons_fa": reasons,
            "day_group": session_group(sid, info), "entries_until_utc": info.get("entries_until_utc")}


def _suggestion_pnl(row: Mapping[str, Any]) -> tuple[float, str]:
    """P&L of one suggestion for the shared daily limit and where it came from: the user's actual P&L when the
    suggestion was taken (``taken``/``closed``) and reported, 0 when ``skipped``, else the closed virtual result
    (open, pending, cancelled or no result -> 0)."""
    status = row.get("track_status")
    if status in ("taken", "closed") and row.get("actual_pnl_usd") is not None:
        return float(row["actual_pnl_usd"]), "actual"
    if status == "skipped":
        return 0.0, "skipped"
    pnl = row.get("virtual_pnl")
    if row.get("exit_utc") and pnl is not None:
        return float(pnl), "virtual"
    return 0.0, "none"


def session_group(session_id: str, info: Mapping[str, Any] | None) -> str:
    """Day-account group of a session (user 2026-12-15): ``day_group`` from its session file (the id of the first
    session of that account today); sessions written before it existed: the root of their continue chain
    (``continues[0]``), else their own id."""
    info = info or {}
    if info.get("day_group"):
        return str(info["day_group"])
    chain = info.get("continues") or []
    return str(chain[0]) if chain else str(session_id)


def _journaled_infos(folder: Path, replay: bool) -> list[tuple[str, str, dict[str, Any]]]:
    """``(started_at_utc, session id, info)`` of the sessions of this journal folder that wrote to it, oldest first."""
    journaled = {ev.get("session_id") for ev in _read_csv(folder / "events.csv")}
    out = [(str(info.get("started_at_utc") or ""), sid, info) for sid, info in _session_infos(folder).items()
           if sid in journaled and info.get("mode") in (None, "replay" if replay else "live")]
    return sorted(out, key=lambda x: (x[0], x[1]))


def day_carry(data_dir: Path, system: str, day: dt.date, *, replay: bool = False,
              exclude_sessions: Sequence[str] = (), group: str | None = None) -> dict[str, Any]:
    """The loss/profit of the day's EARLIER sessions for the shared daily account loss limit (user 2026-12-15).

    Per suggestion of ``day`` (continued sessions already merged into one row per order, see
    :func:`_merge_continued`, so nothing is counted twice): :func:`_suggestion_pnl`. Rows of ``exclude_sessions``
    (the sessions a "continue" start rebuilds: they are replayed inside the new session) are left out.
    ``group`` (a day-account group, :func:`session_group`; ``None`` = every session of the day): only the sessions
    of that account count -- another account traded the same day has its own limit.
    ``day_start_balance`` = ``initial_balance`` of the FIRST session (earliest start, of the group) that wrote to the
    journal; ``None`` when there is none (the caller then uses the current balance). Replays: the replay journal holds
    only the last replay's rows (it is reset on every run), so that replay's own recorded ``day_carry_pnl`` /
    ``day_start_balance`` (its session file) are chained in -- complete while the rule stays on.

    Worked example: morning session 080000 (balance 2500): A taken, actual -42.00 (virtual -40.10); B skipped
    (virtual -38.00); C not reported, virtual SL -40.30; D cancelled -> carry = -42.00 + 0 - 40.30 + 0 = -82.30,
    base 2500; with a 7 % limit (175.00) the evening session of the SAME account has 92.70 left; an evening session
    of another account (group of its own) starts from 0."""
    folder = _journal_dir(data_dir, system, day, replay)
    excluded = {str(s) for s in exclude_sessions}
    all_infos = _session_infos(folder)

    def in_group(sid: str) -> bool:
        return group is None or session_group(sid, all_infos.get(sid)) == group

    carry, counted = 0.0, 0
    per: dict[str, dict[str, Any]] = {}
    for row in day_suggestions(data_dir, system, day, replay=replay):
        sid = str(row.get("session_id") or "")
        if sid in excluded or not in_group(sid):
            continue
        pnl, source = _suggestion_pnl(row)
        bucket = per.setdefault(sid, {"session_id": sid, "pnl": 0.0, "actual": 0, "virtual": 0, "skipped": 0})
        if source in ("actual", "virtual", "skipped"):
            bucket[source] += 1
        if source in ("actual", "virtual"):
            counted += 1
        bucket["pnl"] += pnl
        carry += pnl
    infos = [x for x in _journaled_infos(folder, replay) if in_group(x[1])]
    base = None
    if infos:
        first = infos[0][2]
        base = _num((first.get("params") or {}).get("initial_balance"))
        if replay:
            # a replay journal starts fresh on every run, so only the LAST replay's rows are left: chain the carry
            # (and day-start balance) that replay itself started with, as recorded in its session file
            for _, sid, info in infos:
                if sid not in excluded:
                    carry += _num(info.get("day_carry_pnl")) or 0.0
            base = _num(first.get("day_start_balance")) or base
    sessions = [{**b, "pnl": round(b["pnl"], 2)} for _, b in sorted(per.items())]
    if is_dev_mode():
        logger.debug("signals ui: day carry %s (replay=%s, group %s, excluded %s): %.2f from %d result(s) of %d "
                     "session(s), day-start balance %s", day, replay, group, sorted(excluded), carry, counted,
                     len(sessions), base)
    return {"day_start_balance": base, "carry_pnl": round(carry, 2), "counted": counted, "sessions": sessions}


def day_groups(data_dir: Path, system: str, day: dt.date, *, replay: bool = False) -> list[dict[str, Any]]:
    """The day's account groups (oldest first): ``{group, first_started_utc, first_started_tehran, preset,
    sessions, day_start_balance, carry_pnl, counted}`` -- what the start dialog offers ("same account as ...")."""
    folder = _journal_dir(data_dir, system, day, replay)
    groups: dict[str, list[tuple[str, str, dict[str, Any]]]] = {}
    for item in _journaled_infos(folder, replay):
        groups.setdefault(session_group(item[1], item[2]), []).append(item)
    out = []
    for gid, items in groups.items():
        carry = day_carry(data_dir, system, day, replay=replay, group=gid)
        first_utc, _, first = items[0]
        out.append({"group": gid, "first_started_utc": first_utc or None,
                    "first_started_tehran": tehran(first_utc) if first_utc else "",
                    "preset": first.get("preset"), "sessions": [sid for _, sid, _ in items],
                    "day_start_balance": carry["day_start_balance"], "carry_pnl": carry["carry_pnl"],
                    "counted": carry["counted"]})
    out.sort(key=lambda g: (g["first_started_utc"] or "", g["group"]))
    return out


def _session_info(folder: Path, session_id: str) -> dict[str, Any]:
    import json

    path = folder / f"session-{session_id}.json"
    if not path.is_file():
        return {}
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
        return info if isinstance(info, dict) else {}
    except (OSError, ValueError):
        if is_dev_mode():
            logger.debug("signals ui: unreadable session file %s", path, exc_info=True)
        return {}


def _block_info(info: Mapping[str, Any], block: str) -> dict[str, Any] | None:
    """Bounds and colours of a (possibly merged ``a+b``) block, read from the session's own blocks files."""
    parts = [p for p in (block or "").split("+") if p]
    if not parts:
        return None
    blocks = (info.get("inputs") or {}).get("blocks") or {}
    sources = [f.get("source") for f in blocks.get("files") or [] if f.get("source")] or \
        ([blocks["source"]] if blocks.get("source") else [])
    found: list[dict[str, str]] = []
    for src in sources:
        found += [r for r in _read_csv(Path(src)) if r.get("block_id") in parts]
    uppers = [v for v in (_num(r.get("upper")) for r in found) if v is not None]
    lowers = [v for v in (_num(r.get("lower")) for r in found) if v is not None]
    if not uppers or not lowers:
        return {"id": block, "parts": parts, "upper": None, "lower": None, "importance": [], "found": False}
    colours = sorted({c for r in found for c in (r.get("importance") or "none").split("_") if c != "none"})
    return {"id": block, "parts": parts, "upper": max(uppers), "lower": min(lowers), "importance": colours,
            "found": True, "valid_from": min(r.get("valid_from", "") for r in found),
            "valid_to": max(r.get("valid_to", "") for r in found)}


DETAIL_PARAMS = ("entry_mode", "confirm_distance", "sl_buffer", "rr", "near_distance", "min_risk", "max_risk",
                 "daily_loss_limit", "max_consecutive_losses", "max_daily_losses", "invalidation_exit",
                 "max_open_risk_pct", "initial_balance", "lot", "sizing", "risk_pct", "entry_ladder", "trail",
                 "pending_arm", "pending_withdraw_extra", "pending_near_share")


def suggestion_detail(data_dir: Path, system: str, day: dt.date, session_id: str, order_id: str, *,
                      replay: bool = False) -> dict[str, Any]:
    """Everything about one suggestion: the row, its block, the session's rules and its own journal events."""
    rows = [r for r in day_suggestions(data_dir, system, day, replay=replay)
            if r.get("session_id") == session_id and r.get("order_id") == order_id]
    if not rows:
        raise StoreError(["این پیشنهاد پیدا نشد."])
    folder = _journal_dir(data_dir, system, day, replay)
    info = _session_info(folder, session_id)
    events = [{k: ev.get(k) for k in ("event", "time_utc", "logged_utc", "price", "sl", "tp", "net_pnl", "reason",
                                      "message_fa")}
              for ev in _read_csv(folder / "events.csv")
              if ev.get("session_id") == session_id and ev.get("order_id") == order_id]
    params = info.get("params") or {}
    return {"suggestion": rows[0], "block": _block_info(info, rows[0].get("block") or ""), "events": events,
            "session": {"preset": info.get("preset"), "preset_title_fa": info.get("preset_title_fa"),
                        "started_at_utc": info.get("started_at_utc"), "symbol": info.get("symbol"),
                        "params": {k: params[k] for k in DETAIL_PARAMS if k in params}}}


def live_days(data_dir: Path, system: str, start: dt.date, end: dt.date) -> list[dt.date]:
    folder = live_dir(data_dir, system)
    if not folder.is_dir():
        return []
    days = []
    for child in folder.iterdir():
        if not child.is_dir():
            continue
        try:
            d = dt.date.fromisoformat(child.name)
        except ValueError:
            continue  # replay-* folders and anything else
        if start <= d <= end:
            days.append(d)
    return sorted(days)


# ------------------------------------------------------------------------------------------- day journal (B5.5)

STOP_REASONS_FA = {"daily_loss_limit": "سقف تعداد ضرر", "account_guard": "حد ضرر یا سود جلسه",
                   "day_loss": "حد ضرر روزانه حساب", "day_risk": "ضرر احتمالی روز"}


def journal_days(data_dir: Path, system: str, *, limit: int = 120) -> list[str]:
    """The live journal days (newest first); replays and backtests are never in the journal (user 2026-12-18)."""
    today = dt.date.today() + dt.timedelta(days=2)
    return [d.isoformat() for d in reversed(live_days(data_dir, system, dt.date(2000, 1, 1), today))][:limit]


def day_view(data_dir: Path, system: str, day: dt.date, *, running_session: str | None = None) -> dict[str, Any]:
    """One live day for the merged journal page: the sessions that ran (start/end, preset, how it ended, counts, P&L),
    the day's suggestions with outcome and tracking, and the raw events. ``source`` of an event = ``signal``, or
    ``direct`` for the program's own real orders; ``real`` of a session = those in numbers (None = signal only)."""
    folder = _journal_dir(data_dir, system, day, False)
    events = _read_csv(folder / "events.csv")
    suggestions = day_suggestions(data_dir, system, day)
    infos = _session_infos(folder)
    reals = _real_sessions(folder)
    sessions = []
    for sid in sorted(set(infos) | {e.get("session_id", "") for e in events} - {""}):
        info = infos.get(sid, {})
        mine = [e for e in events if e.get("session_id") == sid]
        exits = [_num(e.get("net_pnl")) for e in mine if e.get("event") == "exit"]
        stops = [e for e in mine if e.get("event") == "daily_stop"]
        summaries = [e for e in mine if e.get("event") == "summary"]
        day_end = (pd.Timestamp(day.isoformat(), tz="UTC") + pd.Timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        if sid == running_session:
            end_kind, end_fa = "running", "در حال اجرا"
        elif stops:
            reason = stops[0].get("reason") or ""
            end_kind, end_fa = "stop_rule", f"شرط توقف: {STOP_REASONS_FA.get(reason, reason)}"
        elif summaries and summaries[-1].get("time_utc") == day_end:
            end_kind, end_fa = "day_end", "پایان روز"
        elif summaries:
            end_kind, end_fa = "manual", "توقف دستی"
        else:
            end_kind, end_fa = "unknown", "بدون پایان ثبت‌شده (بسته شدن برنامه؟)"
        rows = [s for s in suggestions if s.get("session_id") == sid]
        actual = [s["actual_pnl_usd"] for s in rows if s.get("actual_pnl_usd") is not None]
        sessions.append({
            "session_id": sid, "source": "signal", "preset": info.get("preset"),
            "started_utc": info.get("started_at_utc") or (mine[0].get("logged_utc") if mine else None),
            "run_start_utc": info.get("run_start_utc"),
            "ended_utc": (summaries[-1].get("logged_utc") if summaries else None) if end_kind != "running" else None,
            "start_mode": info.get("start_mode"), "continues": info.get("continues") or [],
            "day_group": info.get("day_group"), "end_kind": end_kind, "end_fa": end_fa,
            "stop_at_utc": stops[0].get("time_utc") if stops else None,
            "signals": sum(1 for e in mine if e.get("event") == "order"),
            "fills": sum(1 for e in mine if e.get("event") == "fill"), "exits": len(exits),
            "virtual_pnl": round(sum(x for x in exits if x is not None), 2) if exits else 0.0,
            "taken": sum(1 for s in rows if s.get("track_status") in ("taken", "closed")),
            "actual_pnl": round(sum(actual), 2) if actual else None,
            "initial_balance": (info.get("params") or {}).get("initial_balance"),
            "real": {"account": reals[sid]["account"], "finished": reals[sid]["finished"],
                     **totals(reals[sid]["orders"].values())} if sid in reals else None,
        })
    sessions.sort(key=lambda s: s.get("started_utc") or "")
    for s in suggestions:
        s.setdefault("source", "signal")
    return {"date": day.isoformat(), "sessions": sessions, "suggestions": suggestions,
            "events": [{**e, "source": "signal"} for e in events]
            + [{**e, "session_id": sid, "source": "direct"} for sid, real in reals.items() for e in real["events"]]}


# ----------------------------------------------------------------------------------------------- tracking

def upsert_tracking(data_dir: Path, system: str, entry: Mapping[str, Any]) -> dict[str, Any]:
    """Insert/replace the row of ``(date, session_id, order_id)``; the suggestion must exist in that journal."""
    day = parse_day(str(entry.get("date") or ""))
    sid, oid = str(entry.get("session_id") or ""), str(entry.get("order_id") or "")
    status = str(entry.get("status") or "")
    errors: list[str] = []
    if status not in TRACK_STATUSES:
        errors.append(f"وضعیت باید یکی از {', '.join(TRACK_STATUSES)} باشد.")
    replay = sid.startswith("replay-")
    known = {(r.get("session_id"), r.get("order_id"))
             for r in _read_csv(_journal_dir(data_dir, system, day, replay) / "suggestions.csv")}
    if (sid, oid) not in known:
        errors.append(f"پیشنهاد {oid} (جلسه {sid}) در ژورنال روز {day.isoformat()} پیدا نشد.")
    row: dict[str, Any] = {"date": day.isoformat(), "session_id": sid, "order_id": oid, "status": status}
    for col in TRACK_NUMBERS:
        value = entry.get(col)
        if value in (None, ""):
            row[col] = ""
            continue
        num = _num(value)
        if num is None:
            errors.append(f"مقدار {col} عدد معتبر نیست: {value}")
        else:
            row[col] = num
    if status == "closed" and row.get("actual_pnl_usd") in ("", None) and row.get("actual_exit") not in ("", None):
        entry_price = row.get("actual_entry")
        sugg = next((r for r in _read_csv(_journal_dir(data_dir, system, day, replay) / "suggestions.csv")
                     if r.get("session_id") == sid and r.get("order_id") == oid), None)
        fill = None
        if entry_price in ("", None):
            for ev in _read_csv(_journal_dir(data_dir, system, day, replay) / "events.csv"):
                if ev.get("session_id") == sid and ev.get("order_id") == oid and ev.get("event") == "fill":
                    fill = _num(ev.get("price"))
            entry_price = fill
        if sugg is not None and entry_price not in ("", None):
            sign = 1.0 if (sugg.get("side") or "").lower() == "buy" else -1.0
            volume = _num(row.get("actual_volume")) or _num(sugg.get("volume")) or 0.01
            contract = _contract_sizes(_journal_dir(data_dir, system, day, replay)).get(sid, DEFAULT_CONTRACT_SIZE)
            row["actual_pnl_usd"] = round((float(row["actual_exit"]) - float(entry_price)) * sign * contract * volume, 2)
            if row.get("actual_entry") in ("", None):
                row["actual_entry"] = float(entry_price)
    note = str(entry.get("note") or "").replace("\r", " ").replace("\n", " ").strip()[:MAX_NOTE]
    if note[:1] in ("=", "+", "-", "@"):
        note = "'" + note  # never a spreadsheet formula
    row["note"] = note
    if errors:
        raise StoreError(errors)
    row["updated_utc"] = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ")
    path = tracking_path(data_dir, system)
    with _track_lock:
        rows = _read_csv(path)
        key = (row["date"], sid, oid)
        replaced = False
        for i, existing in enumerate(rows):
            if (existing.get("date"), existing.get("session_id"), existing.get("order_id")) == key:
                rows[i] = row
                replaced = True
                break
        if not replaced:
            rows.append(row)
        _atomic_write(path, _csv_bytes(TRACK_COLUMNS, rows))
    if is_dev_mode():
        logger.debug("signals ui: tracking %s %s/%s -> %s (replaced=%s)", row["date"], sid, oid, status, replaced)
    return {**row, "replaced": replaced}


# ------------------------------------------------------------------------------------------------ summary

def _empty_bucket(key: str) -> dict[str, Any]:
    return {"key": key, "suggestions": 0, "taken": 0, "skipped": 0, "untracked": 0, "virtual_closed": 0,
            "virtual_wins": 0, "virtual_losses": 0, "virtual_net": 0.0, "virtual_net_taken": 0.0,
            "actual_net": 0.0, "actual_count": 0}


def _add(bucket: dict[str, Any], s: Mapping[str, Any]) -> None:
    bucket["suggestions"] += 1
    status = s.get("track_status")
    if status == "closed":
        status = "taken"  # exited by hand: still a taken suggestion
    if status == "taken":
        bucket["taken"] += 1
    elif status == "skipped":
        bucket["skipped"] += 1
    else:
        bucket["untracked"] += 1
    pnl = s.get("virtual_pnl")
    if s.get("exit_utc") and pnl is not None:
        bucket["virtual_closed"] += 1
        bucket["virtual_net"] += pnl
        if pnl > 0:
            bucket["virtual_wins"] += 1
        else:
            bucket["virtual_losses"] += 1
        if status == "taken":
            bucket["virtual_net_taken"] += pnl
    if status == "taken" and s.get("actual_pnl_usd") is not None:
        bucket["actual_net"] += s["actual_pnl_usd"]
        bucket["actual_count"] += 1


def _finish(bucket: dict[str, Any]) -> dict[str, Any]:
    closed = bucket["virtual_wins"] + bucket["virtual_losses"]
    for k in ("virtual_net", "virtual_net_taken", "actual_net"):
        bucket[k] = round(bucket[k], 2)
    bucket["win_rate"] = round(bucket["virtual_wins"] / closed, 4) if closed else None
    bucket["diff_actual_vs_virtual"] = round(bucket["actual_net"] - bucket["virtual_net_taken"], 2)
    return bucket


def collect(data_dir: Path, system: str, start: dt.date, end: dt.date) -> list[dict[str, Any]]:
    """All live suggestions of ``[start, end]`` (oldest first) with outcome and tracking."""
    tracking = read_tracking(data_dir, system)
    rows: list[dict[str, Any]] = []
    for d in live_days(data_dir, system, start, end):
        rows.extend(reversed(day_suggestions(data_dir, system, d, tracking=tracking)))
    return rows


def real_summary(data_dir: Path, system: str, start: dt.date, end: dt.date) -> list[dict[str, Any]]:
    """Real orders of ``[start, end]`` per account (a demo test is never added to the contest account)."""
    accounts: dict[tuple[str, ...], dict[str, Any]] = {}
    for d in live_days(data_dir, system, start, end):
        for real in _real_sessions(live_dir(data_dir, system) / d.isoformat()).values():
            key = tuple(str(real["account"].get(k) or "") for k in ("company", "login_masked", "trade_mode"))
            bucket = accounts.setdefault(key, {"account": real["account"], "sessions": 0, "orders": []})
            bucket["sessions"] += 1
            bucket["orders"] += real["orders"].values()
    return [{"account": b["account"], "sessions": b["sessions"], **totals(b["orders"])} for b in accounts.values()]


def summary(data_dir: Path, system: str, start: dt.date, end: dt.date) -> dict[str, Any]:
    if end < start:
        raise StoreError(["تاریخ پایان پیش از تاریخ شروع است."])
    days: dict[str, dict[str, Any]] = {}
    weeks: dict[str, dict[str, Any]] = {}
    total = _empty_bucket("total")
    for s in collect(data_dir, system, start, end):
        d = dt.date.fromisoformat(s["date"])
        iso = d.isocalendar()
        wkey = f"{iso.year}-W{iso.week:02d}"
        _add(days.setdefault(s["date"], _empty_bucket(s["date"])), s)
        _add(weeks.setdefault(wkey, _empty_bucket(wkey)), s)
        _add(total, s)
    return {"from": start.isoformat(), "to": end.isoformat(),
            "days": [_finish(days[k]) for k in sorted(days)], "weeks": [_finish(weeks[k]) for k in sorted(weeks)],
            "total": _finish(total), "real": real_summary(data_dir, system, start, end)}


def export_csv(data_dir: Path, system: str, start: dt.date, end: dt.date) -> bytes:
    if end < start:
        raise StoreError(["تاریخ پایان پیش از تاریخ شروع است."])
    return _csv_bytes(EXPORT_COLUMNS, collect(data_dir, system, start, end))


__all__ = ["DISPLAY_TZS", "EXPORT_COLUMNS", "StoreError", "TEHRAN_OFFSET", "TRACK_COLUMNS", "TRACK_STATUSES", "blocks_dir",
           "collect", "continue_candidate", "day_carry", "day_groups", "day_suggestions", "describe_blocks", "export_csv", "list_blocks", "live_days", "open_orders", "parse_day",
           "read_tracking", "read_ui_settings", "real_summary", "resolve_blocks_file", "safe_blocks_name", "save_blocks", "session_group", "suggestion_detail",
           "summary", "tehran", "tracking_path", "ui_settings_path", "upsert_tracking", "write_ui_settings"]
