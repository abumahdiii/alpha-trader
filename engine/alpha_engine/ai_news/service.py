"""The AI news analysis service (P13): schedule -> inputs -> provider -> strict parse -> SAFETY CAP -> record ->
announce -> (apply mode) the live session's entry filter / the next session's preset.

Off (no call, no filter, the system works exactly as before) until the selected provider has a key and ``enabled`` is
on. Default mode ``shadow``: analyse and record, apply nothing. Any failure (no key, network, 429/5xx, timeout,
invalid JSON, schema violation, over the daily cost cap) -> a record with that status and NO effect.

Threads: its own background thread (``ai-news``, every 30 s) runs the due slots; one analysis at a time. Provider calls
never run in the calendar thread or the session thread, so a slow model never delays a warning or a signal.
"""

from __future__ import annotations

import datetime as dt
import secrets
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from ..logging_setup import get_logger, is_dev_mode
from . import presets
from .decision import ANSWER_SCHEMA, AnswerError, Decision, clamp, describe_fa, parse_answer
from .feeds import FeedReader
from .filter import AiEntryFilter, Board
from .journal import AiJournal, ai_dir
from .keys import KeyStore, secrets_path
from .prompt import KINDS_FA, PROMPT_VERSION, SYSTEM_PROMPT, build_inputs, digest, user_prompt
from .providers import ProviderError, make_provider
from .schedule import Slot, due_slots, local_day, upcoming
from .settings import AiSettings, AiSettingsStore

logger = get_logger(__name__)

TICK_S = 30.0
RETRY_AFTER = dt.timedelta(minutes=5)
MAX_ATTEMPTS = 2
CHARS_PER_TOKEN = 3.0  # conservative (more tokens than real) for the cost estimate BEFORE a call
TEST_PROMPT = ("Connection test. There is no news. Answer with the quiet-day decision: news_risk low, bias unknown, "
               "pause false, risk_scale 1, refuse none, switch_preset null, effect_minutes 0, reason_fa 'آزمایش'.")


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class AiNewsService:
    def __init__(self, data_dir: Path | str, *, system: str = "price_blocks",
                 env_keys: Mapping[str, str | None] | None = None, env_base_url: str | None = None,
                 calendar: Any = None, context: Callable[[], Mapping[str, Any]] | None = None,
                 zone_name: Callable[[], str] | None = None,
                 announce: Callable[[str, str, bool, dict[str, Any]], None] | None = None,
                 transport: httpx.BaseTransport | None = None, feed_transport: httpx.BaseTransport | None = None,
                 clock: Callable[[], dt.datetime] = _utc_now) -> None:
        self.folder = ai_dir(data_dir, system)
        self.settings_store = AiSettingsStore(self.folder)
        self.keys = KeyStore(secrets_path(data_dir), env_keys)
        self.journal = AiJournal(self.folder)
        self.feeds = FeedReader(self.folder, transport=feed_transport, clock=clock)
        self.calendar = calendar
        self.context = context or (lambda: {})
        self.zone_name = zone_name or (lambda: "Asia/Tehran")
        self.announce = announce
        self.clock = clock
        self._transport = transport
        self._env_base_url = env_base_url
        self._run_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.last_error_fa: str | None = None
        now = clock()
        self.board = Board.from_records([*self.journal.analyses(now.date() - dt.timedelta(days=1)),
                                         *self.journal.analyses(now.date())])

    # ------------------------------------------------------------------------------ settings / state
    def settings(self) -> AiSettings:
        return self.settings_store.read()

    def configured(self, s: AiSettings | None = None) -> bool:
        s = s or self.settings()
        return bool(s.enabled and self.keys.get(s.provider))

    def zone(self) -> dt.tzinfo | None:
        name = str(self.zone_name() or "Asia/Tehran")
        if name == "local":
            return None
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            return ZoneInfo("Asia/Tehran")

    def _local_day_bounds(self, now: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
        zone = self.zone()
        day = local_day(now, zone)

        def at(d: dt.date) -> dt.datetime:
            naive = dt.datetime.combine(d, dt.time(0, 0))
            return (naive.replace(tzinfo=zone) if zone is not None else naive.astimezone()).astimezone(dt.timezone.utc)

        return at(day), at(day + dt.timedelta(days=1))

    def spent_today(self, now: dt.datetime | None = None) -> float:
        start, end = self._local_day_bounds(now or self.clock())
        return self.journal.spent(start, end)

    def _base_url(self, s: AiSettings) -> str | None:
        return (s.openai_base_url or self._env_base_url or None) if s.provider == "openai" else None

    # ------------------------------------------------------------------------------ live hooks
    def session_filter(self, inner: Any) -> Any:
        """The entry filter of a new live session: ``inner`` (the P9 pause) unchanged while the feature is off."""
        s = self.settings()
        if not self.configured(s):
            return inner
        return AiEntryFilter(inner, self.board, self.journal,
                             describe_ai=lambda: {"mode": s.mode, "provider": s.provider, "model": s.model_for(),
                                                  "prompt_version": PROMPT_VERSION})

    def preset_for_start(self, requested: str, now: dt.datetime | None = None) -> tuple[str, str | None]:
        """The preset a NEW live session starts with: an applied, active decision may lower it (never raise it)."""
        if not self.configured():
            return requested, None
        eff = self.board.effect(now or self.clock(), applied=True)
        if eff.preset and presets.is_lower(eff.preset, requested):
            note = (f"هوش مصنوعی اخبار: جلسه با «{presets.name_fa(eff.preset)}» به‌جای «{presets.name_fa(requested)}» "
                    "شروع شد (کم‌ریسک‌تر، تا پایان اثر تحلیل).")
            if is_dev_mode():
                logger.debug("ai news: start preset %s -> %s (analyses %s)", requested, eff.preset, eff.analyses)
            return eff.preset, note
        return requested, None

    # ------------------------------------------------------------------------------ inputs
    def _events(self, start: dt.datetime, end: dt.datetime, now: dt.datetime) -> list[dict[str, Any]]:
        if self.calendar is None:
            return []
        try:
            curs = self.calendar.settings().currencies
            found = self.calendar.events(start, end, importance={"high"}, currencies=curs)
        except Exception:  # noqa: BLE001 - the calendar must never break an analysis
            if is_dev_mode():
                logger.debug("ai news: calendar not read", exc_info=True)
            return []
        return [{"time_utc": _iso(e.time), "currency": e.currency, "title": e.title, "forecast": e.forecast or "",
                 "previous": e.previous or "", "actual": e.actual or "unknown", "all_day": bool(e.all_day),
                 "minutes_to": int((e.time - now).total_seconds() // 60)} for e in found]

    def _raw_events(self, start: dt.datetime, end: dt.datetime) -> list[Any]:
        if self.calendar is None:
            return []
        try:
            return list(self.calendar.events(start, end, importance={"high"},
                                             currencies=self.calendar.settings().currencies))
        except Exception:  # noqa: BLE001
            return []

    def _window(self, kind: str, now: dt.datetime, event_time: dt.datetime | None) -> tuple[dt.datetime, dt.datetime]:
        if kind in ("pre", "post") and event_time is not None:
            return event_time - dt.timedelta(hours=3), event_time + dt.timedelta(hours=3)
        if kind == "morning":
            return now, now + dt.timedelta(hours=24)
        return now - dt.timedelta(hours=2), now + dt.timedelta(hours=12)

    def _context(self) -> dict[str, Any]:
        try:
            ctx = dict(self.context() or {})
        except Exception:  # noqa: BLE001
            ctx = {}
        return {"preset": ctx.get("preset"), "running": bool(ctx.get("running")), "price": ctx.get("price")}

    def _estimate(self, s: AiSettings, model: str, chars: int) -> float:
        price = s.price_for(model)
        tin = chars / CHARS_PER_TOKEN
        return (tin * price["input"] + s.max_output_tokens * price["output"]) / 1e6

    # ------------------------------------------------------------------------------ one analysis
    def run(self, kind: str = "manual", *, slot: str | None = None, event_time: dt.datetime | None = None,
            now: dt.datetime | None = None) -> dict[str, Any]:
        """One analysis; returns its record (also written to ``analyses-<day>.jsonl``). Never raises for provider /
        answer problems (they are the record's ``status``)."""
        with self._run_lock:
            return self._run(kind, slot=slot, event_time=event_time, now=now or self.clock())

    def _run(self, kind: str, *, slot: str | None, event_time: dt.datetime | None, now: dt.datetime) -> dict[str, Any]:
        s = self.settings()
        provider, model = s.provider, s.model_for()
        ctx = self._context()
        start, end = self._window(kind, now, event_time)
        events = self._events(start, end, now)
        headlines, notes = ([], [])
        if s.feeds and s.max_headlines > 0:
            items, notes = self.feeds.items(s.feeds, max_items=s.max_headlines)
            headlines = [i.to_dict() for i in items]
        inputs = build_inputs(kind=kind, now_utc=_iso(now), local_zone=str(self.zone_name()), events=events,
                              headlines=headlines, context=ctx)
        user = user_prompt(inputs)
        rec: dict[str, Any] = {
            "id": f"{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(3)}", "time_utc": _iso(now), "kind": kind,
            "slot": slot, "status": "error", "inputs_digest": digest(inputs), "inputs": inputs,
            "provider": provider, "model": model, "prompt_version": PROMPT_VERSION, "mode": s.mode,
            "raw_output": None, "answer": None, "decision": None, "usage": None, "cost_usd": 0.0, "latency_ms": None,
            "error": None, "feed_notes_fa": notes}
        key = self.keys.get(provider)
        if not s.enabled or not key:
            rec.update(status="skipped", error={"code": "no_key", "message_fa": "کلید API تنظیم نشده یا خاموش است."})
            return self._finish(rec, None, ctx)
        est = self._estimate(s, model, len(SYSTEM_PROMPT) + len(user))
        spent = self.spent_today(now)
        if spent + est > s.daily_cost_cap_usd + 1e-12:
            rec.update(status="skipped", error={"code": "budget", "message_fa":
                                                f"سقف هزینه امروز ({s.daily_cost_cap_usd:g}$) پر است؛ تحلیلی انجام "
                                                f"نشد (مصرف {spent:.4f}$ + برآورد {est:.4f}$)."})
            return self._finish(rec, None, ctx)
        client = make_provider(provider, key, model, transport=self._transport, base_url=self._base_url(s))
        del key
        try:
            result = client.complete(SYSTEM_PROMPT, user, ANSWER_SCHEMA, s.max_output_tokens)
        except ProviderError as exc:
            rec.update(status="error", error={"code": exc.code, "status": exc.status, "message_fa": exc.message_fa,
                                              "retryable": exc.retryable})
            return self._finish(rec, None, ctx)
        price = s.price_for(model)
        if result.input_tokens or result.output_tokens:
            cost = (result.input_tokens * price["input"] + result.output_tokens * price["output"]) / 1e6
        else:
            cost = est  # no usage in the answer: count the (pessimistic) estimate
        rec.update(raw_output=result.text, usage={"input_tokens": result.input_tokens,
                                                  "output_tokens": result.output_tokens},
                   cost_usd=round(cost, 6), latency_ms=result.latency_ms)
        try:
            answer = parse_answer(result.text)
        except AnswerError as exc:
            rec.update(status="invalid", error={"code": exc.code, "message_fa": exc.message_fa})
            return self._finish(rec, None, ctx)
        decision = clamp(answer, analysis_id=rec["id"], now=now, current_preset=ctx.get("preset"),
                         max_minutes=s.max_effect_minutes, mode=s.mode)
        rec.update(status="ok", answer=answer.model_dump(), decision=decision.to_dict())
        self.board.add(decision)
        self.board.prune(now - dt.timedelta(days=1))
        return self._finish(rec, decision, ctx)

    def _finish(self, rec: dict[str, Any], decision: Decision | None, ctx: Mapping[str, Any]) -> dict[str, Any]:
        try:
            self.journal.add_analysis(rec)
        except OSError:
            logger.warning("ai news: analysis record not written")
        self.last_error_fa = (rec.get("error") or {}).get("message_fa") if rec["status"] != "ok" else None
        if is_dev_mode():
            logger.debug("ai news %s %s %s/%s -> %s %s cost=%.5f decision=%s", rec["id"], rec["kind"], rec["provider"],
                         rec["model"], rec["status"], (rec.get("error") or {}).get("code"), rec["cost_usd"],
                         rec.get("decision"))
        if rec["kind"] != "test":
            self._announce(rec, decision, ctx)
        return rec

    def _hm(self, t: dt.datetime) -> str:
        zone = self.zone()
        return (t.astimezone(zone) if zone is not None else t.astimezone()).strftime("%H:%M")

    def _announce(self, rec: dict[str, Any], decision: Decision | None, ctx: Mapping[str, Any]) -> None:
        if self.announce is None:
            return
        kind_fa = KINDS_FA.get(rec["kind"], rec["kind"])
        try:
            if decision is None:
                err = rec.get("error") or {}
                self.announce(f"هوش مصنوعی اخبار ({kind_fa}): بدون اثر",
                              f"{err.get('message_fa') or 'تحلیل انجام نشد.'} سیستم مثل همیشه کار می‌کند.", False,
                              {"analysis_id": rec["id"], "status": rec["status"]})
                return
            what = describe_fa(decision)
            shadow = decision.mode != "apply"
            title = (f"هوش مصنوعی اخبار ({kind_fa})" + (" — سایه" if shadow else "") + f": {what}")
            lines = [decision.reason_fa or "-"]
            if decision.has_effect:
                lines.append(f"بازه اثر: {self._hm(decision.start_utc)} تا {self._hm(decision.end_utc)} "
                             f"({self.zone_name()}).")
                if shadow:
                    lines.append("حالت سایه: فقط ثبت شد و روی سیستم اعمال نمی‌شود.")
                if decision.preset and ctx.get("running"):
                    lines.append("جلسه در حال اجرا پریست خود را نگه می‌دارد؛ تعویض پریست از شروع جلسه بعد است.")
                lines.append("پوزیشن‌های باز و سفارش‌های قبلی دست نمی‌خورند.")
            lines.extend(decision.notes_fa)
            self.announce(title, "\n".join(lines), True, {"analysis_id": rec["id"], "decision": decision.to_dict()})
        except Exception:  # noqa: BLE001 - announcing must never break the service
            if is_dev_mode():
                logger.debug("ai news: announce failed", exc_info=True)

    # ------------------------------------------------------------------------------ schedule
    def _slots(self, now: dt.datetime, s: AiSettings) -> list[Slot]:
        events = self._raw_events(now - dt.timedelta(minutes=s.after_min + 61),
                                  now + dt.timedelta(minutes=s.before_min + 1))
        return due_slots(now, s, events, self.zone())

    def tick(self, now: dt.datetime | None = None) -> list[dict[str, Any]]:
        """Run every due slot not done yet. Never raises. Returns the records made."""
        now = now or self.clock()
        s = self.settings()
        if not self.configured(s):
            return []
        out: list[dict[str, Any]] = []
        try:
            slots = self._slots(now, s)
        except Exception:  # noqa: BLE001
            if is_dev_mode():
                logger.debug("ai news: schedule failed", exc_info=True)
            return []
        if not slots or not self._run_lock.acquire(blocking=False):
            return out
        try:
            state = self.journal.state()
            done = state.setdefault("slots", {})
            for slot in slots:
                row = done.get(slot.key)
                if row is not None:
                    last = dt.datetime.fromisoformat(str(row.get("last_try_utc")).replace("Z", "+00:00"))
                    if not (row.get("status") == "error" and row.get("retryable")
                            and int(row.get("attempts", 0)) < MAX_ATTEMPTS and now - last >= RETRY_AFTER):
                        continue
                rec = self._run(slot.kind, slot=slot.key, event_time=slot.event_time_utc, now=now)
                err = rec.get("error") or {}
                done[slot.key] = {"attempts": int((row or {}).get("attempts", 0)) + 1, "last_try_utc": _iso(now),
                                  "status": rec["status"], "retryable": bool(err.get("retryable")),
                                  "analysis_id": rec["id"]}
                out.append(rec)
            self.journal.save_state(state, now)
        except Exception:  # noqa: BLE001 - the thread must survive anything
            logger.warning("ai news: scheduled analysis failed")
            if is_dev_mode():
                logger.debug("ai news tick failure", exc_info=True)
        finally:
            self._run_lock.release()
        return out

    def test_connection(self, provider: str | None = None, now: dt.datetime | None = None) -> dict[str, Any]:
        """A tiny call to the provider (admin "test" button); counts in the day's cost; never applied."""
        now = now or self.clock()
        s = self.settings()
        name = provider or s.provider
        if name != s.provider:
            s = s.model_copy(update={"provider": name})
        model = s.model_for(name)
        key = self.keys.get(name)
        if not key:
            return {"ok": False, "provider": name, "model": model, "message_fa": "کلید API این ارائه‌دهنده تنظیم نشده است."}
        est = self._estimate(s, model, len(SYSTEM_PROMPT) + len(TEST_PROMPT))
        if self.spent_today(now) + est > s.daily_cost_cap_usd + 1e-12:
            return {"ok": False, "provider": name, "model": model, "message_fa": "سقف هزینه امروز پر است."}
        client = make_provider(name, key, model, transport=self._transport, base_url=self._base_url(s))
        del key
        rec: dict[str, Any] = {"id": f"{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(3)}", "time_utc": _iso(now),
                               "kind": "test", "slot": None, "status": "error", "inputs_digest": None, "inputs": None,
                               "provider": name, "model": model, "prompt_version": PROMPT_VERSION, "mode": s.mode,
                               "raw_output": None, "answer": None, "decision": None, "usage": None, "cost_usd": 0.0,
                               "latency_ms": None, "error": None}
        with self._run_lock:
            try:
                result = client.complete(SYSTEM_PROMPT, TEST_PROMPT, ANSWER_SCHEMA, min(s.max_output_tokens, 300))
            except ProviderError as exc:
                rec["error"] = {"code": exc.code, "status": exc.status, "message_fa": exc.message_fa}
                self._finish(rec, None, {})
                return {"ok": False, "provider": name, "model": model, "message_fa": exc.message_fa}
            price = s.price_for(model)
            cost = ((result.input_tokens * price["input"] + result.output_tokens * price["output"]) / 1e6
                    if result.input_tokens or result.output_tokens else est)
            rec.update(raw_output=result.text, usage={"input_tokens": result.input_tokens,
                                                      "output_tokens": result.output_tokens},
                       cost_usd=round(cost, 6), latency_ms=result.latency_ms)
            try:
                parse_answer(result.text)
                rec["status"], valid = "ok", True
            except AnswerError as exc:
                rec.update(status="invalid", error={"code": exc.code, "message_fa": exc.message_fa})
                valid = False
            self._finish(rec, None, {})
        return {"ok": True, "valid_json": valid, "provider": name, "model": model, "latency_ms": result.latency_ms,
                "cost_usd": rec["cost_usd"],
                "message_fa": "اتصال برقرار است." + ("" if valid else " ولی پاسخ با قالب نمی‌خواند.")}

    # ------------------------------------------------------------------------------ view
    def status(self, now: dt.datetime | None = None) -> dict[str, Any]:
        now = now or self.clock()
        s = self.settings()
        events = self._raw_events(now - dt.timedelta(hours=1), now + dt.timedelta(days=2))
        nxt = upcoming(now, s, events, self.zone()) if self.configured(s) else []
        applied, would = self.board.effect(now, applied=True), self.board.effect(now, applied=False)
        spent = self.spent_today(now)
        return {"configured": self.configured(s), "enabled": s.enabled, "mode": s.mode, "provider": s.provider,
                "model": s.model_for(), "keys": self.keys.view(), "spent_today_usd": round(spent, 6),
                "cap_usd": s.daily_cost_cap_usd, "budget_left_usd": round(max(0.0, s.daily_cost_cap_usd - spent), 6),
                "zone": str(self.zone_name()), "running": self.running, "prompt_version": PROMPT_VERSION,
                "next_runs": [{"key": x.key, "kind": x.kind, "kind_fa": KINDS_FA.get(x.kind, x.kind),
                               "due_utc": _iso(x.due_utc)} for x in nxt],
                "effect": {**applied.to_dict(), "text_fa": describe_fa(applied)},
                "shadow_effect": {**would.to_dict(), "text_fa": describe_fa(would)},
                "last_error_fa": self.last_error_fa, "preset_order": [list(t) for t in presets.PRESET_RISK_TIERS]}

    # ------------------------------------------------------------------------------ thread
    def start(self, interval_s: float = TICK_S) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()

        def loop() -> None:
            while not self._stop.wait(interval_s):
                self.tick()

        self._thread = threading.Thread(target=loop, name="ai-news", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
        self._thread = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()


__all__ = ["AiNewsService"]
