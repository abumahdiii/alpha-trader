r"""Local web UI of the price-blocks live suggestions (signal-only: it never places, modifies or checks an order).

Usage (from ``engine/``)::

    .venv\Scripts\python.exe -m alpha_engine.tools.signals_ui [--port 8765] [--host 127.0.0.1] [--no-browser]
        [--no-toast] [--insecure-http]

Binds to 127.0.0.1 by default and opens the default browser at ``http://127.0.0.1:<port>/``. As a server (P7):
``--host`` (or ``SIGNALS_UI_HOST``) other than a loopback address is refused while no admin account exists
(``python -m alpha_engine.tools.users create-admin``) and without HTTPS (``SIGNALS_UI_SSL_CERTFILE`` +
``SIGNALS_UI_SSL_KEYFILE``) unless ``--insecure-http`` is given on purpose; the browser is not opened then.
The live session attaches to the running, logged-in MT5 terminal read-only, exactly as
:mod:`alpha_engine.tools.live_system`; Ctrl+C in this window stops the server (and the session, with its summary).
"""

from __future__ import annotations

import argparse
import sys
import threading
import webbrowser
from collections.abc import Callable, Sequence
from typing import Any

from ..config import Settings, get_settings
from ..logging_setup import configure_logging, get_logger
from ..signals_ui.app import create_app
from ..signals_ui.worker import SessionManager
from ..users import build_auth
from ..users.auth import is_loopback
from ..users.texts import T
from .run_system import _safe_out

logger = get_logger(__name__)

HOST = "127.0.0.1"
DEFAULT_PORT = 8765


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m alpha_engine.tools.signals_ui",
                                     description="Local web UI of the price-blocks live suggestions (signal-only).")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--host", default=None, help=f"bind address (default SIGNALS_UI_HOST or {HOST})")
    parser.add_argument("--insecure-http", action="store_true",
                        help="allow a non-loopback host without HTTPS (not recommended)")
    parser.add_argument("--no-browser", action="store_true", help="do not open the browser")
    parser.add_argument("--no-toast", action="store_true", help="no Windows toast (console + beep + page only)")
    return parser


def _serve(app: Any, host: str, port: int, **tls: str) -> None:
    import uvicorn

    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False, **tls)


def run(argv: Sequence[str] | None = None, *, settings: Settings | None = None,
        serve: Callable[..., None] = _serve,
        open_browser: Callable[[str], Any] = webbrowser.open) -> int:
    args = build_parser().parse_args(argv)
    if not (1024 <= args.port <= 65535):
        print("--port must be between 1024 and 65535.", file=sys.stderr)
        return 2
    out = _safe_out(sys.stdout)
    err = _safe_out(sys.stderr)
    settings = settings or get_settings()
    configure_logging(settings)
    host = (args.host or settings.signals_ui_host or HOST).strip()
    cert, key = settings.ssl_certfile, settings.ssl_keyfile
    if (cert is None) != (key is None) or (cert is not None and not (cert.is_file() and key is not None
                                                                     and key.is_file())):
        print(T["server_tls_pair"], file=err)
        return 2
    tls = {"ssl_certfile": str(cert), "ssl_keyfile": str(key)} if cert is not None and key is not None else {}
    auth = build_auth(settings, bind_host=host)
    local = is_loopback(host)
    if not local and not auth.store.has_admin():
        print(T["server_no_admin"], file=err)
        return 2
    if not local and not tls and not args.insecure_http:
        print(T["server_no_tls"], file=err)
        return 2
    manager = SessionManager(settings, no_toast=args.no_toast, echo=out)
    app = create_app(settings, manager, auth=auth)
    shown_host = HOST if local else host
    url = f"{'https' if tls else 'http'}://{shown_host}:{args.port}/"
    print(f"Signals UI: {url}  (signal-only: no order is ever sent. Stop: Ctrl+C)", file=out)
    print("Accounts: " + ("login required" if auth.store.has_admin() else "none (single-user page, 127.0.0.1)"),
          file=out)
    print("Telegram bot: " + ("on (TELEGRAM_CHAT_ID only)" if getattr(app.state, "telegram", None) is not None
                              else "off (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set)"), file=out)
    if not args.no_browser and local:
        threading.Timer(1.2, lambda: open_browser(url)).start()
    try:
        serve(app, host, args.port, **tls)
    except KeyboardInterrupt:
        pass
    finally:
        manager.stop(timeout=10.0)
    return 0


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
