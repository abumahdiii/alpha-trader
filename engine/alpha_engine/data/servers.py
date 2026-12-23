"""Market-data cache of each broker SERVER (one-console design, safety rule section 1.3, user 2026-12-23).

Prices, the server clock and the symbol names differ per broker, so every server has its own cache:

* the legacy cache ``<data>/cache/`` (written before 2026-12-23) belongs to :data:`LEGACY_SERVER` (SGB). It is
  only mapped, never moved, rewritten or renamed; its ``.env`` override ``MT5_SERVER_UTC_OFFSET`` stays its own;
* every other server gets ``<data>/cache/servers/<slug>/`` with the usual layout (``ohlcv/``, ``symbols/``,
  ``offset_fit.json``) plus ``server.json``::

      {"server": "xChief-Demo", "offset_hours": null, "symbols": {"XAUUSD.x": "XAUUSD"}}

  ``offset_hours`` (optional, user-editable) fixes the server's UTC offset instead of the fit; ``symbols`` maps the
  app's symbol name (the names of the legacy cache, e.g. ``XAUUSD.x``) to the name on that server. A mapping found
  in the terminal is written once; one the user edited is never overwritten.

Inside a server folder the files are named by the SERVER's symbol (``ohlcv/XAUUSD_M1.parquet``); readers translate
with :func:`broker_symbol`. Backtests pick the server with :func:`pick_backtest_server`: the wanted one, else an
xChief server with data, else the legacy (SGB) cache.

Worked example: the app asks for ``XAUUSD.x`` M15 on ``xChief-Demo`` -> slug ``xchief-demo`` -> map says ``XAUUSD``
-> file ``<data>/cache/servers/xchief-demo/ohlcv/XAUUSD_M15.parquet``. The same request on
``SarmayeGozareBartar-Real`` -> ``<data>/cache/ohlcv/XAUUSD.x_M15.parquet`` (legacy, unchanged).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

from ..logging_setup import get_logger, is_dev_mode
from .symbols import validate_symbol_name

logger = get_logger(__name__)

LEGACY_SERVER = "SarmayeGozareBartar-Real"  # owner of the cache written before the per-server layout
PREFERRED_PREFIX = "xchief"  # default console / backtest data (user decision 2026-12-23)
SERVERS_DIRNAME = "servers"
SERVER_FILE = "server.json"
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class ServerDataError(LookupError):
    """No usable cache for the wanted server; ``messages_fa`` are shown as-is."""

    def __init__(self, messages_fa: Sequence[str]) -> None:
        self.messages_fa = list(messages_fa)
        super().__init__("\n".join(self.messages_fa))


def server_slug(server: str | None) -> str:
    """Folder name of a server: ``"xChief-Demo"`` -> ``"xchief-demo"``; ``""`` for no server."""
    return _SLUG_RE.sub("-", str(server or "").strip().lower()).strip("-")


def is_legacy(server: str | None) -> bool:
    """No server (old callers) or the SGB server: the legacy cache."""
    slug = server_slug(server)
    return not slug or slug == server_slug(LEGACY_SERVER)


def is_preferred(server: str | None) -> bool:
    return server_slug(server).startswith(PREFERRED_PREFIX)


def cache_root(data_dir: Path | str, server: str | None) -> Path:
    base = Path(data_dir) / "cache"
    return base if is_legacy(server) else base / SERVERS_DIRNAME / server_slug(server)


# ------------------------------------------------------------------------------------------- server.json

def read_config(data_dir: Path | str, server: str | None) -> dict[str, Any]:
    """``server.json`` of a server ({} for the legacy cache, a missing or an unreadable file)."""
    if is_legacy(server):
        return {}
    path = cache_root(data_dir, server) / SERVER_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if is_dev_mode():
            logger.debug("server cache: unreadable %s", path, exc_info=True)
        return {}
    return data if isinstance(data, dict) else {}


def _write_config(data_dir: Path | str, server: str, data: dict[str, Any]) -> None:
    root = cache_root(data_dir, server)
    root.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{SERVER_FILE}.", suffix=".tmp", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, root / SERVER_FILE)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def register_server(data_dir: Path | str, server: str | None) -> None:
    """Create ``server.json`` the first time data of ``server`` is cached (nothing for the legacy cache)."""
    if is_legacy(server) or (cache_root(data_dir, server) / SERVER_FILE).is_file():
        return
    _write_config(data_dir, str(server), {"server": str(server), "offset_hours": None, "symbols": {}})
    if is_dev_mode():
        logger.debug("server cache: new folder for %s (%s)", server, server_slug(server))


def offset_override(data_dir: Path | str, server: str | None, legacy_override: float | None) -> float | None:
    """Fixed UTC offset (hours) of a server, None = fit it. The ``.env`` value belongs to the legacy server only."""
    if is_legacy(server):
        return legacy_override
    value = read_config(data_dir, server).get("offset_hours")
    try:
        hours = float(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    return hours if hours is not None and -14.0 <= hours <= 14.0 else None


# ------------------------------------------------------------------------------------------ symbol names

def broker_symbol(data_dir: Path | str, server: str | None, symbol: str) -> str:
    """The name of the app's ``symbol`` on ``server`` (itself when nothing is mapped)."""
    name = validate_symbol_name(symbol)
    if is_legacy(server):
        return name
    mapped = read_config(data_dir, server).get("symbols", {})
    value = mapped.get(name) if isinstance(mapped, dict) else None
    try:
        return validate_symbol_name(value) if value else name
    except ValueError:
        return name


def remember_symbol(data_dir: Path | str, server: str | None, symbol: str, broker: str) -> None:
    """Store a mapping found in the terminal, unless the server already has one for ``symbol`` (user edits win)."""
    if is_legacy(server):
        return
    register_server(data_dir, server)
    data = read_config(data_dir, server)
    symbols = data.get("symbols") if isinstance(data.get("symbols"), dict) else {}
    if symbols.get(symbol):
        return
    _write_config(data_dir, str(server), {**data, "symbols": {**symbols, symbol: broker}})
    if is_dev_mode():
        logger.debug("server cache %s: symbol %s -> %s", server_slug(server), symbol, broker)


def base_name(symbol: str) -> str:
    """``XAUUSD.x`` -> ``XAUUSD`` (brokers add suffixes after a dot or an underscore)."""
    return re.split(r"[._]", symbol, maxsplit=1)[0]


def find_broker_symbol(symbol: str, exists: Callable[[str], bool],
                       similar: Callable[[str], Iterable[str]]) -> str | None:
    """The terminal's name of ``symbol``: itself, its base name, else the ONLY symbol starting with the base name.

    ``exists(name)`` = the terminal knows ``name``; ``similar(prefix)`` = its symbols starting with ``prefix``.
    Example: ``XAUUSD.x`` on a broker with ``XAUUSD`` -> ``XAUUSD``; with only ``XAUUSDm`` -> ``XAUUSDm``; with
    ``XAUUSDm`` and ``XAUUSD.pro`` -> None (ambiguous: the user maps it in ``server.json``)."""
    base = base_name(symbol)
    for name in dict.fromkeys((symbol, base)):
        if exists(name):
            return name
    rows = sorted({str(s) for s in similar(base)})
    return rows[0] if len(rows) == 1 else None


# ----------------------------------------------------------------------------------------------- choose

def known_servers(data_dir: Path | str) -> list[dict[str, Any]]:
    """Servers with a cache folder: ``[{server, slug, legacy}]``, the legacy (SGB) cache first when present."""
    base = Path(data_dir) / "cache"
    out: list[dict[str, Any]] = []
    if (base / "ohlcv").is_dir():
        out.append({"server": LEGACY_SERVER, "slug": server_slug(LEGACY_SERVER), "legacy": True})
    root = base / SERVERS_DIRNAME
    if root.is_dir():
        for folder in sorted(p for p in root.iterdir() if p.is_dir()):
            name = str(read_config(data_dir, folder.name).get("server") or folder.name)
            if not is_legacy(name):
                out.append({"server": name, "slug": folder.name, "legacy": False})
    return out


def has_series(data_dir: Path | str, server: str | None, symbol: str, timeframes: Iterable[Any]) -> bool:
    from .cache import OhlcvCache

    cache = OhlcvCache(data_dir, server=server)
    name = broker_symbol(data_dir, server, symbol)
    return all(cache.series_path(name, tf).is_file() for tf in timeframes)


def pick_backtest_server(data_dir: Path | str, symbol: str, timeframes: Sequence[Any],
                         wanted: str | None = None) -> tuple[str, str]:
    """``(server, server symbol)`` whose cache a backtest reads. ``wanted`` None = an xChief server with data, else
    the legacy (SGB) cache. Raises :class:`ServerDataError` when the wanted server (or every server) lacks it."""
    servers = known_servers(data_dir)
    if wanted:
        if not any(server_slug(s["server"]) == server_slug(wanted) for s in servers) and not is_legacy(wanted):
            raise ServerDataError([f"برای سرور «{wanted}» داده‌ای در کش نیست."])
        name = LEGACY_SERVER if is_legacy(wanted) else wanted
        if not has_series(data_dir, name, symbol, timeframes):
            raise ServerDataError([f"داده {symbol} در کش سرور «{name}» کامل نیست."])
        return name, broker_symbol(data_dir, name, symbol)
    ordered = [s for s in servers if is_preferred(s["server"])] + [s for s in servers if s["legacy"]]
    for row in ordered:
        if has_series(data_dir, row["server"], symbol, timeframes):
            return row["server"], broker_symbol(data_dir, row["server"], symbol)
    return LEGACY_SERVER, symbol  # nothing cached anywhere: the legacy cache reports what is missing


__all__ = ["LEGACY_SERVER", "PREFERRED_PREFIX", "ServerDataError", "base_name", "broker_symbol", "cache_root",
           "find_broker_symbol", "has_series", "is_legacy", "is_preferred", "known_servers", "offset_override",
           "pick_backtest_server", "read_config", "register_server", "remember_symbol", "server_slug"]
