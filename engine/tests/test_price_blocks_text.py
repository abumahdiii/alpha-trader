"""Price blocks from the channel's plain-text post: parsing, day detection, the CLI tool and the .txt upload."""

from __future__ import annotations

import datetime as dt
import io

import pytest
from fastapi.testclient import TestClient

from alpha_engine.signals_ui.app import create_app
from alpha_engine.signals_ui.worker import SessionManager
from alpha_engine.systems.price_blocks.inputs import load_block_set
from alpha_engine.systems.price_blocks.text_blocks import (
    jalali_to_gregorian, looks_like_blocks_text, parse_blocks_text)
from alpha_engine.tools import blocks_from_text

POST = """مورخ ۲۰ آذر ۱۴۰۵ (جمعه ۱۱ دسامبر)

3819 - 3820  🔵
3814 - 3815
3798 - 3799  🔴
3768 - 3769  🔵🔴
3767 - 3768

💰 قیمت کلوز: 3683.34

3661 - 3663
3660 - 3661  🔵🔴
"""


def rows(data: bytes) -> list[list[str]]:
    return [ln.split(",") for ln in data.decode("utf-8").strip().splitlines()[1:]]


@pytest.mark.parametrize(("j", "g"), [((1405, 9, 20), dt.date(2026, 12, 11)), ((1403, 1, 1), dt.date(2024, 3, 20)),
                                      ((1403, 12, 30), dt.date(2025, 3, 20)), ((1404, 10, 11), dt.date(2026, 1, 1))])
def test_jalali_to_gregorian(j, g) -> None:
    assert jalali_to_gregorian(*j) == g


def test_channel_post_is_converted() -> None:
    res = parse_blocks_text(POST)
    assert res.day == dt.date(2026, 12, 11) and res.day_source == "jalali" and res.count == 7
    r = rows(res.csv_bytes)
    assert r[0] == ["20261211-00", "2026-12-11 00:00", "2026-12-11 23:59", "3661.00", "3660.00", "blue_red"]
    assert r[1] == ["20261211-01", "2026-12-11 00:00", "2026-12-11 23:59", "3663.00", "3661.00", "none"]
    assert [x[5] for x in r] == ["blue_red", "none", "none", "blue_red", "red", "none", "blue"]
    assert [float(x[4]) for x in r] == sorted(float(x[4]) for x in r)
    merged = load_block_set(res.csv_bytes)  # 3660-3661 + 3661-3663 and 3767-3768 + 3768-3769 merge
    assert len(merged.blocks) == 5


def test_persian_digits_reversed_range_and_words() -> None:
    res = parse_blocks_text("2026-12-11\n۳۸۲۰ - ۳۸۱۹ آبی\n3700.5 تا 3701.5 red\n")
    r = rows(res.csv_bytes)
    assert res.day_source == "iso"
    assert r == [["20261211-00", "2026-12-11 00:00", "2026-12-11 23:59", "3701.50", "3700.50", "red"],
                 ["20261211-01", "2026-12-11 00:00", "2026-12-11 23:59", "3820.00", "3819.00", "blue"]]


def test_day_sources() -> None:
    assert parse_blocks_text("3819 - 3820", day=dt.date(2026, 1, 2)).day_source == "argument"
    g = parse_blocks_text("جمعه 11 دسامبر\n3819 - 3820", fallback_day=dt.date(2026, 12, 10))
    assert (g.day, g.day_source) == (dt.date(2026, 12, 11), "gregorian")
    f = parse_blocks_text("3819 - 3820", fallback_day=dt.date(2026, 12, 10))
    assert (f.day, f.day_source) == (dt.date(2026, 12, 10), "fallback")
    with pytest.raises(ValueError, match="تاریخ در متن پیدا نشد"):
        parse_blocks_text("3819 - 3820")


@pytest.mark.parametrize(("text", "fragment"), [
    ("مورخ ۲۰ آذر ۱۴۰۵ (جمعه ۱۲ دسامبر)\n3819 - 3820", "نمی‌خواند"),
    ("2026-12-11\n3819 3820 🔵", "قابل خواندن نیست"),
    ("2026-12-11\n3819 - 3859", "اشتباه تایپی"),
    ("2026-12-11\n💰 قیمت کلوز: 3683.34", "هیچ بلوکی"),
])
def test_bad_text_is_refused(text: str, fragment: str) -> None:
    with pytest.raises(ValueError, match=fragment):
        parse_blocks_text(text)


def test_looks_like_text() -> None:
    assert looks_like_blocks_text(b"block_id,valid_from\n", "x.txt")
    assert not looks_like_blocks_text(b"\xef\xbb\xbfblock_id,valid_from\n", "x.csv")
    assert looks_like_blocks_text(POST.encode("utf-8"), None)


def test_cli_writes_csv_and_refuses_overwrite(tmp_path, make_settings) -> None:
    data_dir = tmp_path / "data"
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    src = tmp_path / "post.txt"
    src.write_text(POST, encoding="utf-8")
    out = io.StringIO()
    assert blocks_from_text.run([str(src)], settings=settings, out=out) == 0
    target = data_dir / "systems" / "price_blocks" / "blocks" / "blocks_2026-12-11_channel.csv"
    assert target.is_file() and "7 بلوک" in out.getvalue()
    assert blocks_from_text.run([str(src)], settings=settings, out=io.StringIO()) == 2
    assert blocks_from_text.run([str(src), "--force", "--date", "2026-12-12"], settings=settings,
                                out=io.StringIO()) == 0
    assert (target.parent / "blocks_2026-12-12_channel.csv").is_file()
    bad = tmp_path / "bad.txt"
    bad.write_text("2026-12-11\n3819 3820\n", encoding="utf-8")
    assert blocks_from_text.run([str(bad)], settings=settings, out=io.StringIO()) == 1


def test_txt_upload_is_converted_and_saved_as_csv(tmp_path, make_settings) -> None:
    data_dir = tmp_path / "data"
    settings = make_settings("", environ={"ALPHA_TRADER_DATA_DIR": str(data_dir)})
    mgr = SessionManager(settings, echo=io.StringIO())
    client = TestClient(create_app(settings, mgr))
    try:
        r = client.post("/api/blocks", files={"file": ("today.txt", POST.encode("utf-8"), "text/plain")})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["name"] == "blocks_2026-12-11_channel.csv" and body["blocks_total"] == 5
        assert any("تبدیل شد" in m for m in body["messages_fa"])
        folder = data_dir / "systems" / "price_blocks" / "blocks"
        assert sorted(p.name for p in folder.iterdir()) == ["blocks_2026-12-11_channel.csv"]
        bad = client.post("/api/blocks", files={"file": ("x.txt", "2026-12-11\n3819 3820\n".encode(), "text/plain")})
        assert bad.status_code == 400 and any("قابل خواندن نیست" in m for m in bad.json()["detail"]["messages_fa"])
    finally:
        mgr.stop(timeout=10)


def test_another_symbols_map_in_the_same_post_is_not_gold() -> None:
    """The channel's post of 2026-12-09 also carries a EURUSD map (user sample, 2026-12-24)."""
    post = POST + """
📌 خطوط نقشه گنج را فقط طبق قوانین معامله کنید.

یورو/دلار

نقشه گنج یورو/دلار، ۲۰ آذر ۱۴۰۵ (جمعه ۱۱ دسامبر)

1.09480 - 1.09500  🔵🔴
1.09210 - 1.09230  🔵🔴
"""
    assert parse_blocks_text(post).csv_bytes == parse_blocks_text(POST).csv_bytes
    assert parse_blocks_text(post + "\nادامه خطوط طلا\n3600 - 3601\n").count == parse_blocks_text(POST).count + 1
