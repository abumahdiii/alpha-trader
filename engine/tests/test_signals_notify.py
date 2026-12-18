"""Notification switches of the settings page (user 2026-12-18): Windows toast / browser / sound can each be switched
off entirely; read at every alert (a change applies mid-session); the page's event log is always written."""

from __future__ import annotations

import io
from typing import Any

from alpha_engine.signals_ui import store
from alpha_engine.signals_ui.worker import EventLog, UiNotifier
from alpha_engine.systems.live import ConsoleNotifier, ToastNotifier


def make(prefs: dict[str, Any]) -> tuple[UiNotifier, list[list[str]], list[int], EventLog]:
    toasts: list[list[str]] = []
    beeps: list[int] = []
    console = ConsoleNotifier(out=io.StringIO(), beep=lambda: beeps.append(1))
    inner = ToastNotifier(console=console, runner=lambda cmd: toasts.append(cmd) or 0, background=False)
    log = EventLog()
    return UiNotifier(log, inner, prefs=lambda: prefs), toasts, beeps, log


def test_defaults_keep_toast_and_sound() -> None:
    n, toasts, beeps, log = make({})
    n.notify("t", "b", kind="order")
    assert len(toasts) == 1 and len(beeps) == 1 and log.last_seq == 1


def test_switches_apply_at_the_next_alert() -> None:
    prefs: dict[str, Any] = {"notify_toast_enabled": False}
    n, toasts, beeps, log = make(prefs)
    n.notify("t", "b", kind="order")
    assert toasts == [] and len(beeps) == 1  # console + beep only
    prefs.update(notify_sound_enabled=False)
    n.notify("t", "b", kind="order")
    assert toasts == [] and len(beeps) == 1  # silent now
    prefs.update(notify_toast_enabled=True)
    n.notify("t", "b", kind="exit")
    assert len(toasts) == 1 and len(beeps) == 1  # toast back, still no beep
    assert log.last_seq == 3  # every alert still reaches the page


def test_settings_store_the_switches(tmp_path) -> None:
    saved = store.write_ui_settings(tmp_path, "price_blocks", {"notify_browser_enabled": False})
    assert saved["notify_browser_enabled"] is False and saved["notify_toast_enabled"] is True
    assert "notify_toast_enabled" not in store.session_stop_params(saved)  # not a strategy parameter
