r"""Accounts of the signals page (P7) from the command line. Nothing here connects to MT5 or the network.

Usage (from ``engine/``)::

    .venv\Scripts\python.exe -m alpha_engine.tools.users create-admin --username admin
    .venv\Scripts\python.exe -m alpha_engine.tools.users create-user --username ali --plan pro --duration 3m
    .venv\Scripts\python.exe -m alpha_engine.tools.users list
    .venv\Scripts\python.exe -m alpha_engine.tools.users reset-password --username ali
    .venv\Scripts\python.exe -m alpha_engine.tools.users disable --username ali     (enable / unlock the same way)
    .venv\Scripts\python.exe -m alpha_engine.tools.users set-plan --username ali --plan ultra --duration 1y

The password is asked twice with ``getpass`` (not shown, not in the shell history). For scripts, ``--password-stdin``
reads ONE line from the standard input instead (``type pw.txt | ... --password-stdin``); there is deliberately no
``--password`` option. The database is ``ALPHA_USERS_DB`` or ``<data>/users/users.sqlite`` (:mod:`alpha_engine.config`).
"""

from __future__ import annotations

import argparse
import getpass
import sys
from collections.abc import Callable, Sequence
from typing import IO

from ..config import Settings, get_settings
from ..logging_setup import configure_logging
from ..users.db import PLANS, UserError, UserStore, now_utc
from ..users.passwords import PasswordError, check_policy, hash_password
from ..users.plans import DURATIONS, effective_plan, plan_expiry
from .run_system import _safe_out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m alpha_engine.tools.users",
                                     description="Accounts of the signals page (admin / user, plans).")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("create-admin", "create-user"):
        p = sub.add_parser(name)
        p.add_argument("--username", required=True)
        p.add_argument("--password-stdin", action="store_true", help="read the password from one stdin line")
        if name == "create-user":
            p.add_argument("--plan", choices=PLANS, default="free")
            p.add_argument("--duration", choices=DURATIONS, default="permanent")
    sub.add_parser("list")
    p = sub.add_parser("reset-password")
    p.add_argument("--username", required=True)
    p.add_argument("--password-stdin", action="store_true")
    for name in ("disable", "enable", "unlock"):
        sub.add_parser(name).add_argument("--username", required=True)
    p = sub.add_parser("set-plan")
    p.add_argument("--username", required=True)
    p.add_argument("--plan", choices=PLANS, required=True)
    p.add_argument("--duration", choices=DURATIONS, default="permanent")
    return parser


def _read_password(args: argparse.Namespace, stdin: IO[str], ask: Callable[[str], str]) -> str:
    if args.password_stdin:
        password = stdin.readline().rstrip("\r\n")
    else:
        password = ask("Password: ")
        if ask("Repeat password: ") != password:
            raise PasswordError("دو رمز یکی نیستند.")
    check_policy(password)
    return password


def run(argv: Sequence[str] | None = None, *, settings: Settings | None = None, stdin: IO[str] | None = None,
        out: IO[str] | None = None, ask: Callable[[str], str] = getpass.getpass) -> int:
    args = build_parser().parse_args(argv)
    settings = settings or get_settings()
    configure_logging(settings)
    stdin = stdin or sys.stdin
    out = out or _safe_out(sys.stdout)
    err = _safe_out(sys.stderr)
    store = UserStore(settings.users_db_path)
    try:
        if args.command in ("create-admin", "create-user"):
            password = _read_password(args, stdin, ask)
            role = "admin" if args.command == "create-admin" else "user"
            if role == "user" and not store.has_admin():
                raise UserError("اول یک ادمین بسازید: create-admin")
            plan = "ultra" if role == "admin" else args.plan
            expires = None if role == "admin" else plan_expiry(args.duration, now_utc())
            user = store.create(args.username, hash_password(password), role, plan=plan, plan_expires_utc=expires)
            store.audit("cli", "create", user.id, f"role={role} plan={plan}")
            print(f"ok: {role} «{user.username}» (id {user.id}) in {store.path}", file=out)
            return 0
        if args.command == "list":
            now = now_utc()
            for u in store.users():
                print(f"{u.id:>4} {u.username:<20} {u.role:<6} {'disabled' if u.disabled else 'active':<9} "
                      f"plan={effective_plan(u, now)} (given {u.plan}, until {u.plan_expires_utc or 'permanent'}) "
                      f"telegram={'yes' if u.telegram_chat_id else 'no'}", file=out)
            if not store.exists():
                print("no accounts yet (single-user page on 127.0.0.1)", file=out)
            return 0
        user = store.by_username(args.username)
        if user is None:
            raise UserError(f"کاربر «{args.username}» پیدا نشد.", 404)
        if args.command == "reset-password":
            store.set_password(user.id, hash_password(_read_password(args, stdin, ask)))
        elif args.command in ("disable", "enable"):
            if args.command == "disable" and user.role == "admin" and not any(
                    a.id != user.id and not a.disabled for a in store.users("admin")):
                raise UserError("آخرین ادمین فعال را نمی‌توان غیرفعال کرد.")
            store.update(user.id, disabled=args.command == "disable")
            if args.command == "disable":
                store.drop_sessions(user.id)
        elif args.command == "unlock":
            store.update(user.id, failed_count=0, locked_until_utc=None)
        elif args.command == "set-plan":
            store.update(user.id, plan=args.plan, plan_expires_utc=plan_expiry(args.duration, now_utc()))
        store.audit("cli", args.command, user.id)
        print(f"ok: {args.command} «{user.username}»", file=out)
        return 0
    except PasswordError as exc:
        print(exc.message_fa, file=err)
        return 2
    except UserError as exc:
        print("\n".join(exc.messages_fa), file=err)
        return 2


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
