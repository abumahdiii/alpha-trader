"""Economic calendar (P9): Forex Factory's weekly feed + import files, disk cache, warnings, news pause.

* :mod:`.events` -- the normalized :class:`CalendarEvent` (UTC time, currency, importance low/medium/high, ...);
* :mod:`.forexfactory` -- fetch (``httpx``, injectable transport) and parse the JSON / XML feed;
* :mod:`.cache` -- ``data/calendar/`` (week files, coverage, import files);
* :mod:`.service` -- :class:`EconomicCalendar`: the internal API (``events``, ``upcoming``, ``next_event``,
  ``covered``, ``status``) and the background refresh thread;
* :mod:`.warnings` -- warnings ``warn_minutes`` before each high-impact event;
* :mod:`.pause` -- the news pause filters (live / backtest day / event file);
* :mod:`.settings` -- ``data/calendar/settings.json``.

MT5's own calendar is not reachable from Python (the ``MetaTrader5`` package has no calendar function), so this
package never talks to a terminal.
"""

from .events import CalendarEvent, IMPORTANCE_LEVELS
from .service import EconomicCalendar
from .settings import CalendarSettings, SettingsError
from .warnings import CalendarWarning, CalendarWatcher

__all__ = ["CalendarEvent", "CalendarSettings", "CalendarWarning", "CalendarWatcher", "EconomicCalendar",
           "IMPORTANCE_LEVELS", "SettingsError"]
