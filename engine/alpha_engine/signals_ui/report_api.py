"""HTTP side of the account report (P2): ``GET /api/report`` and ``GET /api/report.csv`` (:mod:`.report`).

Query (all optional): ``from`` / ``to`` (local days ``YYYY-MM-DD``; default the last 30 days), ``tz`` (IANA zone, or
``local``; default the settings page's zone), ``time_from`` / ``time_to`` (``HH:MM``; equal = the whole day; a range
that crosses midnight belongs to the day it starts), ``by`` (``entry`` | ``exit``), ``source`` (``virtual`` |
``real`` | ``both``), ``preset``, ``account`` (masked login ``****1234``), ``history`` (read the console's deal history
for the real column; default true), ``fresh`` (do not reuse the history read in the last 30 s).

The deal history is read READ-ONLY by a child process attached to THE console (:mod:`alpha_engine.account_history`),
only when that console is running; the source is injectable (tests never touch a terminal).
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from .. import account_history, consoles
from ..config import Settings
from . import report, store

DealsSource = Callable[[dt.datetime], dict[str, Any]]


class ReportMetrics(BaseModel):
    model_config = ConfigDict(extra="allow")

    trades: int
    wins: int
    losses: int
    win_rate: float | None
    net: float
    gross_profit: float
    gross_loss: float
    avg_win: float | None
    avg_loss: float | None
    avg_rr: float | None
    avg_r: float | None
    profit_factor: float | None
    expectancy: float | None
    max_dd_usd: float
    max_dd_pct: float
    commission: float | None
    swap: float | None
    fee: float | None
    best_day: dict[str, Any] | None
    worst_day: dict[str, Any] | None


class ReportColumn(BaseModel):
    model_config = ConfigDict(extra="allow")

    metrics: ReportMetrics
    days: list[dict[str, Any]]
    weeks: list[dict[str, Any]]
    months: list[dict[str, Any]]
    equity: list[dict[str, Any]]
    base_balance: float
    trades: list[dict[str, Any]]
    open: list[dict[str, Any]]
    excluded: dict[str, int]
    costs_split: bool


class ReportResponse(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    from_: str = Field(alias="from")
    to: str
    tz: str
    time_from: str
    time_to: str
    all_day: bool
    crosses_midnight: bool
    by: str
    source: str
    preset: str | None
    account: str | None
    presets: list[str]
    accounts: list[dict[str, Any]]
    history: dict[str, Any]
    virtual: ReportColumn | None
    real: ReportColumn | None
    notes_fa: list[str]


def default_deals_source(settings: Settings, data_dir: Path, system: str,
                         discover: Callable[[], list[consoles.Console]]) -> DealsSource:
    """History of THE console (settings page, else the default one); refused when it is not running."""

    def read(start_utc: dt.datetime) -> dict[str, Any]:
        saved = str(store.read_ui_settings(data_dir, system).get("console") or "")
        picked = consoles.pick_console(saved, discover(), settings.mt5_terminal_path)["console"]
        if picked is None:
            return {"ok": False, "error_fa": "کنسولی انتخاب یا پیدا نشد."}
        return account_history.fetch_deals(picked, start_utc)

    return read


def report_router(settings: Settings, data_dir: Path, system: str, deals: DealsSource) -> APIRouter:
    router = APIRouter()
    cached = account_history.CachedDeals(deals)

    def _bad(messages: list[str]) -> HTTPException:
        return HTTPException(status_code=400, detail={"messages_fa": messages})

    def build(from_: str | None, to: str | None, tz: str | None, time_from: str | None, time_to: str | None,
              by: str, source: str, preset: str | None, account: str | None, history: bool,
              fresh: bool) -> dict[str, Any]:
        ui = store.read_ui_settings(data_dir, system)
        try:
            end = store.parse_day(to, default=dt.datetime.now(dt.timezone.utc).date())
            start = store.parse_day(from_, default=end - dt.timedelta(days=30))
            window = report.Window.build(start, end, tz or str(ui.get("display_tz") or "Asia/Tehran"),
                                         time_from, time_to)
        except (store.StoreError, report.ReportError) as exc:
            raise _bad(exc.messages_fa) from None
        deals = None
        if history and source in ("real", "both"):
            deals = cached(window.utc_bounds()[0], fresh=fresh)
        return report.build_report(data_dir, system, window, source=source, by=by,  # type: ignore[arg-type]
                                   preset=preset or None, account=account or None, history=deals,
                                   legacy_offset=settings.mt5_server_utc_offset,
                                   base_balance=float(ui.get("initial_balance") or 1000.0))

    @router.get("/api/report", response_model=ReportResponse, response_model_by_alias=True)
    def get_report(from_: str | None = Query(default=None, alias="from"), to: str | None = None,
                   tz: str | None = Query(default=None, max_length=64),
                   time_from: str | None = Query(default=None, max_length=5),
                   time_to: str | None = Query(default=None, max_length=5),
                   by: Literal["entry", "exit"] = "entry", source: Literal["virtual", "real", "both"] = "both",
                   preset: str | None = Query(default=None, max_length=80),
                   account: str | None = Query(default=None, max_length=32),
                   history: bool = True, fresh: bool = False) -> dict[str, Any]:
        return build(from_, to, tz, time_from, time_to, by, source, preset, account, history, fresh)

    @router.get("/api/report.csv")
    def get_report_csv(from_: str | None = Query(default=None, alias="from"), to: str | None = None,
                       tz: str | None = Query(default=None, max_length=64),
                       time_from: str | None = Query(default=None, max_length=5),
                       time_to: str | None = Query(default=None, max_length=5),
                       by: Literal["entry", "exit"] = "entry", source: Literal["virtual", "real", "both"] = "both",
                       preset: str | None = Query(default=None, max_length=80),
                       account: str | None = Query(default=None, max_length=32),
                       history: bool = True, fresh: bool = False) -> Response:
        out = build(from_, to, tz, time_from, time_to, by, source, preset, account, history, fresh)
        name = f"report_{out['from']}_{out['to']}.csv"
        return Response(report.export_csv(out), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    return router


__all__ = ["DealsSource", "ReportResponse", "default_deals_source", "report_router"]
