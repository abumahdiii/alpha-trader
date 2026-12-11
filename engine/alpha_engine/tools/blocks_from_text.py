r"""Convert the channel's daily price-blocks post (a plain ``.txt`` file) into the blocks CSV the app reads.

Usage (from ``engine/``)::

    .venv\Scripts\python.exe -m alpha_engine.tools.blocks_from_text <post.txt> [--date 2026-12-11]
        [--out data/systems/price_blocks/blocks/blocks_<day>_channel.csv] [--force]

or drag the ``.txt`` onto ``scripts\blocks_from_text.bat``. The text format and the day detection are documented in
:mod:`alpha_engine.systems.price_blocks.text_blocks` (the signals page accepts the same ``.txt`` directly).
Pure file tool: no MT5 connection. An existing output file is not overwritten without ``--force``.
Exit code 0 = written, 1 = the text could not be converted, 2 = invalid arguments / output exists.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from ..config import Settings, get_settings
from ..logging_setup import configure_logging, get_logger, is_dev_mode
from ..systems.price_blocks.text_blocks import parse_blocks_text, text_blocks_filename
from .run_system import _safe_out

logger = get_logger(__name__)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m alpha_engine.tools.blocks_from_text",
                                description="Daily price-blocks text (channel post) -> blocks CSV.")
    p.add_argument("text", help="the .txt file (UTF-8)")
    p.add_argument("--date", default=None, help="block day YYYY-MM-DD (default: read from the text)")
    p.add_argument("--out", default=None, help="blocks CSV path")
    p.add_argument("--force", action="store_true", help="overwrite an existing output file")
    return p


def run(argv: Sequence[str] | None = None, *, settings: Settings | None = None, out: TextIO | None = None,
        today: dt.date | None = None) -> int:
    out = _safe_out(out or sys.stdout)
    args = build_parser().parse_args(argv)
    settings = settings or get_settings()
    configure_logging(settings)

    day = None
    if args.date:
        try:
            day = dt.date.fromisoformat(args.date)
        except ValueError:
            print(f"تاریخ نامعتبر: {args.date} (قالب: 2026-12-11)", file=out)
            return 2
    src = Path(args.text)
    if not src.is_file():
        print(f"فایل متن پیدا نشد: {src}", file=out)
        return 2
    try:
        text = src.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError:
        print("فایل متن باید با کدگذاری UTF-8 ذخیره شده باشد (در Notepad: Save As → Encoding: UTF-8).", file=out)
        return 1
    try:
        result = parse_blocks_text(text, day=day, fallback_day=today or dt.datetime.now(dt.UTC).date())
    except ValueError as exc:
        print(f"تبدیل انجام نشد: {exc}", file=out)
        return 1

    out_path = Path(args.out) if args.out else (Path(settings.data_dir) / "systems" / "price_blocks" / "blocks"
                                                / text_blocks_filename(result.day))
    if out_path.exists() and not args.force:
        print(f"فایل خروجی از قبل هست (برای بازنویسی --force): {out_path}", file=out)
        return 2
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(result.csv_bytes)
    if is_dev_mode():
        logger.debug("blocks_from_text: %s -> %s (%d blocks, day %s from %s)", src, out_path, result.count,
                     result.day, result.day_source)
    note = " (تاریخ در متن نبود؛ امروز UTC در نظر گرفته شد)" if result.day_source == "fallback" else ""
    print(f"{result.count} بلوک برای روز {result.day.isoformat()}{note}", file=out)
    print(f"فایل بلوک‌ها: {out_path}", file=out)
    return 0


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
