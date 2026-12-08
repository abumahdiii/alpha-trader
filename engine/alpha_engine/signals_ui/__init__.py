"""Local web UI for the live suggestions of the price-blocks system (signal-only; 127.0.0.1 only).

Start it with ``python -m alpha_engine.tools.signals_ui`` (or ``scripts\alpha_signals.bat``). See
:mod:`alpha_engine.signals_ui.app` (endpoints), :mod:`.worker` (the one background session) and :mod:`.store`
(block files, journal read-back, tracking, summaries).
"""

from .app import create_app
from .worker import SessionManager

__all__ = ["SessionManager", "create_app"]
