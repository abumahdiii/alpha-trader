"""Price-blocks system for XAUUSD (S1 block bounce + S2 breakout pullback), variants Base and A-F.

Source of the rules: the user's document "مشخصات سیستم معاملاتی بلوک‌های قیمتی XAUUSD برای بک‌تست" plus the
decisions of the approved phase-9 plan. Decisions are taken on CLOSED M15 bars, fills/exits run on the M1
path in :mod:`alpha_engine.systems.execution`.

Per block (merged blocks of one validity window, see :mod:`.inputs`):

* side: ``above`` if the last M15 close > upper, ``below`` if < lower, a close inside leaves it unchanged;
  a block whose first closes are inside stays inactive until the first close outside;
* breakout: an M15 close on the other side than the previous known side (a close inside is not one);
* S1 (normal + armed + no open trade): above -> buy limit at ``upper``, below -> sell limit at ``lower``,
  live once price came within ``near_distance``; SL/TP ``sl_pips``/``tp_pips`` x ``pip_size`` from the fill;
  after the trade closes the block is disarmed until an M15 close at least ``rearm_distance`` away from the
  near edge on the current side;
* S2: a breakout cancels any working order on the block and puts the block in "broken" state; from the next
  bar one limit at the edge in the breakout direction (up -> buy limit at upper, down -> sell limit at lower),
  tagged S2. A fill returns the block to normal (new side). A reverse breakout cancels it and registers the
  new breakout. With a trade open on the block the breakout is recorded and the S2 order is placed only after
  that trade closed (one open trade per block);
* a limit is only placed while the last close is strictly on the correct side of its price (never a buy
  limit above the market or a sell limit below it).

Variants (one change each vs Base, F = B + C + E): A take-profit at +``manual_tp_distance`` (exit reason
MANUAL), B one S1 trade per block, C trend filter, D structural take-profit, E daily loss cap.

Session filter (version 3, param ``session_filter``, default ``all`` = no filter): NEW S1/S2 orders are only issued
when the decision bar's CLOSE time of day (UTC) is allowed -- ``asia``: 00:00 <= close < 07:00, ``no_ny``: NOT
12:00 <= close < 21:00. Working orders and open positions are handled exactly as without the filter (they are not
cancelled when the session ends); a refused bar is counted in ``skipped_orders["session_filter"]``.

Live presets (:attr:`TradingSystem.live_presets`): only ``XAU-Blocks-Live1`` may be run by the live suggestion
runner (:mod:`alpha_engine.systems.live`). Its params are ONE dict entry in :data:`VARIANTS`.

Version 5 (Live 3, user 2026-12-11), all opt-in (defaults keep every older variant unchanged):

* ``sizing="risk"``: volume = floor(closed balance x ``risk_pct`` % x leg share / (estimated |entry - SL| x
  contract), ``lot_step``); below ``min_lot`` -> ``min_lot`` with ``meta.risk_warning`` (the real risk is higher);
* ``entry_ladder`` (confirmed entries only): ``edge2`` = MARKET 50 % + LIMIT at the near edge 50 %; ``edge_mid3`` =
  MARKET 40 % + edge 30 % + block middle 30 %; ``pyramid`` = MARKET 100 %, then one MARKET add-on (``pyramid_share``)
  when the first leg reached ``pyramid_at_r`` and its SL is at/beyond the entry, with the first leg's current SL.
  Every leg shares the structural SL (the add-on: the first leg's current SL) and has its own ``rr`` TP. Working
  extra legs are cancelled when the first leg closes, on a breakout and at block expiry. The daily loss count (E)
  counts ONE result per signal (net of all its legs, when the last leg closed);
* ``trail``: R-step SL/TP of every leg (:class:`~alpha_engine.systems.orders.RTrail`, run by the core).

Version 8 (no-confirmation entry, user 2026-12-11), ``entry_mode="pending"`` -- the manual entry delay does not
touch a limit that is already in the terminal:

* S1 only (S2 is not used in this mode: after a breakout the block is normal again with its new side);
* when a decision close is on the block's side and at most ``pending_arm`` from the near edge (and the block is
  armed and idle), TWO limits are suggested together: leg 1 at the near edge (risk share ``pending_near_share``),
  leg 2 at the far edge (the rest). Both have the structural SL ``sl_buffer`` beyond the far edge; each leg is sized
  on its own distance to that SL; ``min_risk``/``max_risk`` are checked on leg 1;
* while no leg is filled, a decision close more than ``pending_arm + pending_withdraw_extra`` from the near edge
  withdraws both (reason ``moved_away``); a breakout, block expiry and the daily guards cancel them as before; leg 2
  is withdrawn when a filled leg 1 closes (same rule as the edge2 ladder);
* after a fill everything is the Live 3 management (trail, invalidation exit, one result per signal).

Version 16 (P12, user 2026-12-23: "fully automatic"), all off by default and in every preset:

* ``ladder_split`` (risk-based volume only): ``equal_risk`` / ``equal_lots`` / ``custom`` (lot weights ``ladder_w1..3``)
  share the signal's ``risk_pct`` over the legs that are actually placed (edge2, edge_mid3, step2, pending) so the total
  planned risk stays the configured risk (:mod:`alpha_engine.systems.ladder_split`); ``preset`` = the old shares;
* automatic break-even with a locked profit (``be_trigger`` r / tp / r_or_tp, ``be_lock`` in $ / pips / R, ``be_scope``
  single / group), partial close (``partial_close`` r / price, ``partial_share``) and a price or ATR trail
  (``trail_kind``) -- executed by the core (:class:`~alpha_engine.systems.orders.Management`) and in live trading through
  the same events (``Modified``, ``PartialClosed``) under the one session permission.

Worked example (balance 2500, risk 2 % = 50 USD, share 0.4, block 3801/3800, sl_buffer 2.5): close 3803.20 (2.20
<= 3.00 from 3801) -> buy limit 3801.00, SL 3797.50, 20 USD / (3.50 x 100) = 0.057 -> 0.05 lot; buy limit 3800.00,
SL 3797.50, 30 USD / (2.50 x 100) = 0.12 lot. A later close 3806.10 (5.10 > 5.00) with nothing filled withdraws both.

Worked example of the sizing (balance 1000, risk 2 %, edge2, buy confirmed at close 3803.20, block 3801/3800,
SL 3797.50): leg 1 risk 10.00 USD / (5.70 x 100) = 0.0175 -> 0.01 lot; leg 2 buy limit 3801.00, 10.00 / (3.50 x
100) = 0.0286 -> 0.02 lot.

Worked example (Base, block 3800/3799, near 1.00): M15 closes 3803.20 -> side above, buy limit 3800.00 armed
and working. An M1 bar with low 3800.80 activates it (0.80 < 1.00); a later M1 low 3799.90 fills at 3800.00,
SL 3793.00, TP 3807.00. TP hit later -> gross 7.00, spread 0.30, commission 0.04 -> net 6.66. The block is
then disarmed until an M15 close >= 3801.00 (above) or <= 3798.00 (below).
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Mapping
from typing import Any, ClassVar

import pandas as pd

from ...data.schema import Timeframe
from ...data.symbols import SymbolSpec
from ...logging_setup import get_logger, is_dev_mode
from ...strategy.params import ParamSchema, ParamSpec
from ..account import ACCOUNT_PARAM_SPECS, CANCEL_ACCOUNT_GUARD, CANCEL_DAY_RISK, CANCEL_RISK_BUDGET, pct_to_price_distance
from ..base import BarContext, InputSpec, LoadedInput, RunSpec, TradingSystem
from ..orders import (
    EXIT_DAY_CLOSE,
    EXIT_MANUAL,
    EXIT_SL,
    EXIT_TP,
    Action,
    CancelOrder,
    Cancelled,
    ClosePosition,
    Event,
    ExecutionCosts,
    Exited,
    Expired,
    Filled,
    Management,
    Modified,
    ModifyPosition,
    PartialClosed,
    PlaceOrder,
    RTrail,
)
from ..ladder_split import SPLIT_MODES, split_volumes
from .inputs import BlockSet, PriceBlock, combine_block_sets, load_block_set
from .state import BlockState, ExitPart, BreakDir, PriceBlocksState

logger = get_logger(__name__)

EPS = 1e-9
CANCEL_BREAKOUT = "breakout"
CANCEL_TREND = "trend_filter"
CANCEL_DAILY_LOSS = "daily_loss_limit"
CANCEL_DAY_CLOSE = "day_close"  # v17: working orders withdrawn at the daily closing time
CANCEL_FIRST_LEG = "first_leg_done"  # extra ladder legs withdrawn: the signal's first leg closed / never filled

# Session filter (v3): window of the decision-bar CLOSE time of day (UTC, minutes, half-open [lo, hi)).
SESSION_FILTERS = ("all", "asia", "no_ny", "london_ny")
# london_ny (Shahin v0.1, 2026-12-18): new orders only in 07:00-10:00 and 13:00-16:30 UTC (10:30-13:30 / 16:30-20:00 Tehran)
EXIT_PLANS: dict[str, tuple[float, ...]] = {"off": (), "1": (1.0,), "1.5": (1.5,), "2": (2.0,), "3": (3.0,),
                                           "1_2": (1.0, 2.0), "1_3": (1.0, 3.0), "1.5_3": (1.5, 3.0),
                                           "1_2_3": (1.0, 2.0, 3.0), "1_2_4": (1.0, 2.0, 4.0),
                                           "1_2_3_4": (1.0, 2.0, 3.0, 4.0),
                                           # v17, the user's six take-profits (2026-12-24)
                                           "2_3.5_5_6.5_8_9.5": (2.0, 3.5, 5.0, 6.5, 8.0, 9.5)}
WEIGHTS_40_20_10 = (0.4, 0.2, 0.1, 0.1, 0.1, 0.1)  # exit_weights "40_20_10": share of TP1..TP6
EXIT_PLAN_CHOICES = tuple(EXIT_PLANS)
SESSION_LONDON_NY = ((7 * 60, 10 * 60), (13 * 60, 16 * 60 + 30))
SESSION_ASIA = (0, 7 * 60)  # new orders ONLY when the close is in 00:00 <= t < 07:00
SESSION_NY = (12 * 60, 21 * 60)  # no_ny: NO new orders when the close is in 12:00 <= t < 21:00
SKIP_SESSION = "session_filter"

# v5 entry ladders: (risk share, where) per leg; the first leg is always the confirmed MARKET entry
ENTRY_LADDERS = ("single", "edge2", "edge_mid3", "pyramid", "step2")
LADDER_LEGS: dict[str, tuple[tuple[float, str], ...]] = {
    "single": ((1.0, "market"),),
    "edge2": ((0.5, "market"), (0.5, "edge")),
    "edge_mid3": ((0.4, "market"), (0.3, "edge"), (0.3, "mid")),
    "pyramid": ((1.0, "market"),),
    # v7 (user 2026-12-11): MARKET + a LIMIT ``ladder_step`` deeper with its own SL ``ladder_sl_step`` beyond the
    # first leg's structural SL; volumes 1 : ``ladder_ratio`` (sized together, see ``_step2_volume``)
    "step2": ((1.0, "market"), (0.0, "step")),
}
CANCEL_MOVED_AWAY = "moved_away"  # pending mode: the market left the block before any leg filled
CANCEL_SCENARIO = "scenario_invalid"  # step2: an M15 close beyond the deepest leg's SL ends the whole signal


def session_allows(session_filter: str, close_time: pd.Timestamp) -> bool:
    """May a NEW order be issued at a decision bar that closed at ``close_time`` (UTC)?

    Worked example: the 06:45-07:00 bar closes at 07:00 -> asia: 420 is not < 420 -> refused; the 06:30-06:45 bar
    (close 06:45 = 405) -> allowed. no_ny: close 12:00 (720) -> refused, close 21:00 (1260) -> allowed again.
    """
    if session_filter == "all":
        return True
    minute = close_time.hour * 60 + close_time.minute
    if session_filter == "asia":
        return SESSION_ASIA[0] <= minute < SESSION_ASIA[1]
    if session_filter == "no_ny":
        return not (SESSION_NY[0] <= minute < SESSION_NY[1])
    if session_filter == "london_ny":
        return any(a <= minute < b for a, b in SESSION_LONDON_NY)
    raise ValueError(f"unknown session_filter {session_filter!r}")


SCHEMA = ParamSchema([
    ParamSpec(name="lot", type="float", default=0.01, min=0.01, max=100.0, step=0.01, label_fa="حجم (لات)"),
    ParamSpec(name="pip_size", type="float", default=0.10, min=0.0001, max=100.0, label_fa="اندازه پیپ (دلار)"),
    ParamSpec(name="sl_pips", type="float", default=70.0, min=1.0, max=100000.0, label_fa="حد ضرر (پیپ)"),
    ParamSpec(name="tp_pips", type="float", default=70.0, min=1.0, max=100000.0, label_fa="حد سود (پیپ)"),
    ParamSpec(name="near_distance", type="float", default=1.0, min=0.01, max=1000.0,
              label_fa="فاصله نزدیک شدن (دلار)", description_fa="سفارش S1 وقتی فعال می‌شود که قیمت کمتر از این فاصله به لبه برسد."),
    ParamSpec(name="rearm_distance", type="float", default=1.0, min=0.0, max=1000.0,
              label_fa="فاصله مسلح شدن دوباره (دلار)"),
    ParamSpec(name="fallback_spread", type="float", default=0.30, min=0.0, max=100.0,
              label_fa="اسپرد جایگزین (دلار)", description_fa="وقتی ستون spread کندل ورود صفر است."),
    ParamSpec(name="commission_per_trade", type="float", default=0.04, min=0.0, max=100.0,
              label_fa="کمیسیون رفت‌وبرگشت برای ۰٫۰۱ لات (دلار)"),
    ParamSpec(name="contract_size", type="float", default=100.0, min=0.0001, max=1e9,
              label_fa="اندازه قرارداد", description_fa="سود و زیان = تفاوت قیمت × اندازه قرارداد × لات."),
    ParamSpec(name="manual_tp_distance", type="float", default=0.0, min=0.0, max=1000.0,
              label_fa="بستن دستی در سود (دلار، ۰ = خاموش)", description_fa="نسخه A"),
    ParamSpec(name="first_touch_only", type="bool", default=False, label_fa="S1 فقط یک بار در هر بلوک (نسخه B)"),
    ParamSpec(name="trend_filter", type="bool", default=False, label_fa="فیلتر روند (نسخه C)"),
    ParamSpec(name="structural_tp", type="bool", default=False, label_fa="حد سود ساختاری (نسخه D)"),
    ParamSpec(name="structural_tp_offset", type="float", default=0.5, min=0.0, max=1000.0,
              label_fa="فاصله حد سود ساختاری قبل از بلوک بعدی (دلار)"),
    ParamSpec(name="daily_loss_limit", type="bool", default=False, label_fa="سقف ضرر روزانه (نسخه E)"),
    ParamSpec(name="max_consecutive_losses", type="int", default=2, min=0, max=100, label_fa="ضرر پشت‌سرهم مجاز",
              description_fa="۰ = این قانون خاموش"),
    ParamSpec(name="max_daily_losses", type="int", default=3, min=0, max=100, label_fa="ضرر مجاز در روز",
              description_fa="۰ = این قانون خاموش"),
    ParamSpec(name="sanity_tolerance", type="float", default=50.0, min=0.0, max=1e6,
              label_fa="تحمل چک سلامت قیمت (دلار)"),
    # --- v2: confirmation entries (entry_mode = confirm)
    ParamSpec(name="entry_mode", type="choice", default="limit", choices=("limit", "confirm", "pending"),
              label_fa="نوع ورود", description_fa="limit = سفارش Limit در لبه (سند)؛ confirm = ورود Market بعد از کندل تایید؛ "
                                                 "pending = دو Limit بدون تایید روی لبه نزدیک و لبه دور"),
    ParamSpec(name="confirm_distance", type="float", default=1.0, min=0.0, max=1000.0,
              label_fa="فاصله close تایید از لبه (دلار)"),
    ParamSpec(name="sl_buffer", type="float", default=1.5, min=0.0, max=1000.0,
              label_fa="فاصله حد ضرر ساختاری از لبه دور بلوک (دلار)"),
    ParamSpec(name="min_risk", type="float", default=0.5, min=0.0, max=1000.0, label_fa="کمترین ریسک مجاز (دلار قیمت)"),
    ParamSpec(name="max_risk", type="float", default=12.0, min=0.0, max=1000.0, label_fa="بیشترین ریسک مجاز (دلار قیمت)"),
    ParamSpec(name="rr", type="float", default=2.0, min=0.1, max=100.0, label_fa="نسبت سود به ریسک (R)"),
    ParamSpec(name="s1_enabled", type="bool", default=True, label_fa="استراتژی ۱ فعال"),
    ParamSpec(name="s2_enabled", type="bool", default=True, label_fa="استراتژی ۲ فعال"),
    # --- v3: session filter on NEW orders (decision-bar close time, UTC)
    ParamSpec(name="session_filter", type="choice", default="all", choices=SESSION_FILTERS,
              label_fa="فیلتر سشن برای سفارش جدید",
              description_fa="all = همه ساعت‌ها؛ asia = فقط close کندل تصمیم در ۰۰:۰۰ تا ۰۷:۰۰ UTC؛ "
                             "no_ny = بدون سفارش جدید وقتی close در ۱۲:۰۰ تا ۲۱:۰۰ UTC است"),
    # --- v4: leave early when the scenario fails
    ParamSpec(name="invalidation_exit", type="bool", default=False, label_fa="خروج زودتر با باطل شدن سناریو",
              description_fa="اگر کندل M15 برخلاف جهت پوزیشن آن طرف بلوک بسته شود، پوزیشن در open کندل M1 بعد بسته می‌شود."),
    # --- v5: risk-based volume, entry ladder, R-step trail (Live 3)
    ParamSpec(name="sizing", type="choice", default="fixed", choices=("fixed", "risk"), label_fa="روش حجم",
              description_fa="fixed = همان lot؛ risk = حجم از درصد ریسک موجودی و فاصله ورود تا حد ضرر"),
    ParamSpec(name="risk_pct", type="float", default=2.0, min=0.01, max=50.0,
              label_fa="ریسک هر سیگنال (درصد موجودی، برای حجم ریسکی)"),
    ParamSpec(name="min_lot", type="float", default=0.01, min=0.01, max=100.0, label_fa="حداقل حجم (لات)"),
    ParamSpec(name="lot_step", type="float", default=0.01, min=0.01, max=100.0, label_fa="گام حجم (لات)"),
    ParamSpec(name="entry_ladder", type="choice", default="single", choices=ENTRY_LADDERS,
              label_fa="ورود پله‌ای",
              description_fa="single = یک ورود؛ edge2 = Market + Limit لبه؛ edge_mid3 = Market + لبه + وسط بلوک؛ "
                             "pyramid = افزودن در سود"),
    ParamSpec(name="ladder_step", type="float", default=3.0, min=0.01, max=1000.0,
              label_fa="فاصله پله دوم از پله اول (دلار قیمت، ورود پله‌ای ثابت)"),
    ParamSpec(name="ladder_sl_step", type="float", default=3.0, min=0.0, max=1000.0,
              label_fa="فاصله حد ضرر پله دوم از حد ضرر پله اول (دلار قیمت)"),
    ParamSpec(name="ladder_ratio", type="float", default=2.0, min=0.1, max=20.0,
              label_fa="نسبت حجم پله دوم به پله اول"),
    ParamSpec(name="ladder_min_gap", type="float", default=0.0, min=0.0, max=1000.0,
              label_fa="کمترین فاصله بازار تا لبه برای پله لبه (دلار قیمت، ۰ = خاموش)",
              description_fa="اگر close کندل تایید کمتر از این مقدار از لبه نزدیک فاصله داشته باشد، پله لبه به "
                             "ladder_near_to (وسط یا لبه دور بلوک) می‌رود تا دو پله روی یک قیمت نیفتند"),
    ParamSpec(name="ladder_near_to", type="choice", default="mid", choices=("mid", "far"),
              label_fa="جای پله لبه وقتی بازار نزدیک لبه است", description_fa="mid = وسط بلوک؛ far = لبه دور بلوک"),
    ParamSpec(name="pyramid_at_r", type="float", default=1.0, min=0.1, max=100.0, label_fa="افزودن هرمی در (R)"),
    ParamSpec(name="pyramid_share", type="float", default=0.5, min=0.01, max=10.0,
              label_fa="ریسک پله هرمی (ضریب ریسک سیگنال)"),
    ParamSpec(name="trail", type="bool", default=False, label_fa="حد ضرر و سود پله‌ای (R)"),
    ParamSpec(name="trail_step_r", type="float", default=0.5, min=0.05, max=100.0, label_fa="گام پله (R)"),
    ParamSpec(name="trail_lock_lag_r", type="float", default=0.5, min=0.0, max=100.0,
              label_fa="فاصله حد ضرر از آخرین پله (R)"),
    ParamSpec(name="trail_tp_extend", type="bool", default=True, label_fa="بالا بردن حد سود"),
    ParamSpec(name="trail_tp_from_r", type="float", default=1.0, min=0.05, max=100.0,
              label_fa="بالا بردن حد سود از (R)"),
    ParamSpec(name="use_tp", type="bool", default=True, label_fa="حد سود دارد",
              description_fa="خاموش = بدون حد سود؛ خروج فقط با حد ضرر (پله‌ای) یا باطل شدن سناریو"),
    ParamSpec(name="trail_tp_ahead_r", type="float", default=1.0, min=0.05, max=100.0,
              label_fa="حد سود جلوتر از آخرین پله (R)"),
    # --- v8: no-confirmation two-limit entry (entry_mode = pending)
    ParamSpec(name="pending_arm", type="float", default=3.0, min=0.1, max=100.0,
              label_fa="فاصله گذاشتن Limit (دلار قیمت)",
              description_fa="Limitها وقتی پیشنهاد می‌شوند که close کندل M15 حداکثر این‌قدر از لبه نزدیک بلوک فاصله داشته باشد"),
    ParamSpec(name="pending_withdraw_extra", type="float", default=2.0, min=0.0, max=100.0,
              label_fa="فاصله اضافه برای برداشتن Limit (دلار قیمت)",
              description_fa="اگر هیچ پله‌ای پر نشده و close بیشتر از «فاصله گذاشتن + این مقدار» از لبه نزدیک دور شد، "
                             "هر دو Limit برداشته می‌شوند"),
    ParamSpec(name="pending_near_share", type="float", default=0.4, min=0.05, max=0.95,
              label_fa="سهم ریسک Limit لبه نزدیک", description_fa="بقیه ریسک سیگنال برای Limit لبه دور است"),
    # --- v10 (Shahin v0.1, 2026-12-18): entry filters, all off by default; decided on CLOSED M15 bars only
    ParamSpec(name="regime_filter", type="bool", default=False, label_fa="فیلتر رژیم",
              description_fa="سیگنال جدید داده نمی‌شود وقتی ATR دوساعته کمتر از حد و دامنه ۴ ساعته بیشتر از حد است "
                             "(آرام شدن بعد از حرکت بزرگ)"),
    ParamSpec(name="regime_atr_min", type="float", default=9.2, min=0.0, max=1000.0,
              label_fa="فیلتر رژیم: حداقل ATR دوساعته (دلار)"),
    ParamSpec(name="regime_range_max", type="float", default=45.0, min=0.0, max=10000.0,
              label_fa="فیلتر رژیم: حداکثر دامنه ۴ ساعته (دلار)"),
    ParamSpec(name="sweep_filter", type="bool", default=False, label_fa="فیلتر جارو",
              description_fa="خرید فقط بعد از شکستن کف رنج آسیا (۰۰:۰۰ تا ۰۷:۰۰ UTC) و برگشت close بالای آن در همان روز؛ "
                             "فروش برعکس با سقف آسیا"),
    ParamSpec(name="max_signals_per_day", type="int", default=0, min=0, max=100,
              label_fa="حداکثر سیگنال در روز (۰ = بدون سقف)"),
    # --- v15 (Shahin v0.2, 2026-12-22): round-number filter, off by default. Osler (2003, NY Fed SR 125/150): take-
    # profit orders cluster AT round numbers, stop-loss orders just BEYOND them, so a break through a round number
    # tends to run. W47-W51: entries whose edge was < $2 from a $10 level lost in 4-5 of 5 weeks on every preset.
    ParamSpec(name="round_filter", type="bool", default=False, label_fa="فیلتر عدد رند",
              description_fa="سیگنال جدید داده نمی‌شود وقتی لبه ورود بلوک کمتر از «فاصله» با مضرب «گام» (مثلا ۱۰ دلار) "
                             "فاصله دارد؛ پشت عدد رند حد ضررها جمع‌اند و شکست آن معمولا ادامه می‌یابد"),
    ParamSpec(name="round_step", type="float", default=10.0, min=0.5, max=1000.0,
              label_fa="فیلتر عدد رند: گام (دلار)"),
    ParamSpec(name="round_min_dist", type="float", default=2.0, min=0.0, max=500.0,
              label_fa="فیلتر عدد رند: حداقل فاصله لبه از عدد رند (دلار)"),
    # --- v11 mixed style (user 2026-12-18, ideas_backlog I6): split every order into a quick part with a fixed TP
    # (``split_quick_rr`` R) and the rest with the strategy's own management (R-step trail, no TP)
    ParamSpec(name="split_enabled", type="bool", default=False, label_fa="سبک ترکیبی (تقسیم حجم)",
              description_fa="هر سفارش دو بخش می‌شود: بخش سریع با حد سود ثابت و بخش متحرک با مدیریت خود استراتژی"),
    ParamSpec(name="split_quick_share", type="float", default=0.5, min=0.05, max=0.95,
              label_fa="سبک ترکیبی: سهم حجم بخش سریع"),
    ParamSpec(name="split_quick_rr", type="float", default=1.0, min=0.1, max=10.0,
              label_fa="سبک ترکیبی: حد سود بخش سریع (R)"),
    # v12 (2026-12-18, W50 analysis): the quick part follows the same R-step SL; the block is free for a new signal
    # while only quick parts are open
    ParamSpec(name="split_quick_trail", type="bool", default=False,
              label_fa="سبک ترکیبی: بخش سریع هم حد ضرر پله‌ای دارد"),
    ParamSpec(name="split_free_block", type="bool", default=False,
              label_fa="سبک ترکیبی: بلوک با باز بودن فقط بخش سریع آزاد است"),
    # v13 multi-part exits (2026-12-19, ideas_backlog I7/I8): every order is split into parts that each close at their
    # own R level with the SAME entry and SL; overrides ``split_enabled`` when on
    ParamSpec(name="exit_plan", type="choice", default="off", choices=EXIT_PLAN_CHOICES,
              label_fa="خروج چندبخشی: پله‌های حد سود (R)",
              description_fa="off = خاموش؛ مثلا 1_2_3 = یک بخش در 1R، یکی در 2R و یکی در 3R"),
    ParamSpec(name="exit_weights", type="choice", default="equal", choices=("equal", "front", "back", "40_20_10"),
              label_fa="خروج چندبخشی: سهم بخش‌ها",
              description_fa="equal = مساوی؛ front = بیشتر برای پله‌های اول؛ back = بیشتر برای پله‌های آخر؛ "
                             "40_20_10 = ۴۰٪ و ۲۰٪ و بعد هر پله ۱۰٪، حجم کم اول به پله‌های پایین می‌رسد"),
    ParamSpec(name="exit_runner", type="bool", default=False, label_fa="خروج چندبخشی: یک بخش اضافه بدون حد سود"),
    ParamSpec(name="exit_fixed_sl", type="bool", default=False,
              label_fa="خروج چندبخشی: حد ضرر ثابت (بدون حد ضرر پله‌ای)"),
    # v14 (2026-12-19, roadmap E2): SL steps driven by the TP of the parts. With the default R-step trail the SL is
    # already past these levels, so they only matter with a fixed SL (or a slower trail)
    ParamSpec(name="split_be_after_quick", type="bool", default=False,
              label_fa="سبک ترکیبی: سربه‌سر شدن بخش دوم بعد از حد سود بخش سریع"),
    ParamSpec(name="exit_be_steps", type="bool", default=False,
              label_fa="خروج چندبخشی: بالا رفتن حد ضرر با هر حد سود",
              description_fa="بعد از حد سود بخش اول، حد ضرر بقیه به نقطه ورود می‌رود؛ بعد از هر بخش بعدی، به حد سود "
                             "بخش قبلی"),
    # v17 (user 2026-12-24): six take-profits; the SL waits for TP1 and then stays at the entry
    ParamSpec(name="exit_be_first", type="bool", default=False,
              label_fa="خروج چندبخشی: سربه‌سر فقط بعد از حد سود اول",
              description_fa="بعد از حد سود اول هر ورود، حد ضرر بقیه بخش‌های همان ورود به نقطه ورود خودش می‌رود و همان‌جا "
                             "می‌ماند؛ پله لیمیت پرنشده هم همان موقع لغو می‌شود"),
    ParamSpec(name="day_close_min", type="int", default=0, min=0, max=1439,
              label_fa="بستن شبانه (دقیقه روز UTC، ۰ = خاموش)",
              description_fa="از این دقیقه روز (مثلا ۱۳۰۵ = ۲۱:۴۵ UTC) ورود جدید داده نمی‌شود، سفارش‌های در انتظار لغو و "
                             "پوزیشن‌های باز بسته می‌شوند"),
    # v16 (P12, 2026-12-23): automatic management + how a multi-leg entry shares the signal's risk; all off by default
    ParamSpec(name="ladder_split", type="choice", default="preset", choices=SPLIT_MODES,
              label_fa="تقسیم حجم ورود پله‌ای",
              description_fa="preset = سهم‌های خود هر روش (مثلا ۵۰/۵۰ یا ۴۰/۶۰)؛ equal_risk = ریسک برابر؛ equal_lots = "
                             "لات برابر؛ custom = نسبت لات با وزن‌ها. ریسک کل سیگنال همان ریسک تنظیم‌شده می‌ماند"),
    ParamSpec(name="ladder_w1", type="float", default=1.0, min=0.0, max=100.0, label_fa="وزن لات پله ۱ (custom)"),
    ParamSpec(name="ladder_w2", type="float", default=1.0, min=0.0, max=100.0, label_fa="وزن لات پله ۲ (custom)"),
    ParamSpec(name="ladder_w3", type="float", default=1.0, min=0.0, max=100.0, label_fa="وزن لات پله ۳ (custom)"),
    ParamSpec(name="be_trigger", type="choice", default="off", choices=("off", "r", "tp", "r_or_tp"),
              label_fa="ریسک‌فری خودکار",
              description_fa="off = خاموش؛ r = وقتی قیمت به «ریسک‌فری در (R)» رسید؛ tp = وقتی بخش دیگری از همان سیگنال "
                             "به حد سود خورد؛ r_or_tp = هر کدام زودتر"),
    ParamSpec(name="be_at_r", type="float", default=1.0, min=0.05, max=100.0, label_fa="ریسک‌فری در (R)"),
    ParamSpec(name="be_lock", type="float", default=0.0, min=0.0, max=1000.0, label_fa="سود قفل‌شده در ریسک‌فری"),
    ParamSpec(name="be_lock_unit", type="choice", default="price", choices=("price", "pips", "r"),
              label_fa="واحد سود قفل‌شده", description_fa="price = دلار قیمت؛ pips = پیپ (× اندازه پیپ)؛ r = ضریب R"),
    ParamSpec(name="be_scope", type="choice", default="single", choices=("single", "group"),
              label_fa="ریسک‌فری تکی یا گروهی",
              description_fa="single = هر پوزیشن از ورود خودش؛ group = همه پوزیشن‌های باز سیگنال از میانگین وزنی ورود"),
    ParamSpec(name="partial_close", type="choice", default="off", choices=("off", "r", "price"),
              label_fa="بستن بخشی خودکار", description_fa="off = خاموش؛ r = در «بستن بخشی در» R؛ price = در همین فاصله دلاری"),
    ParamSpec(name="partial_at", type="float", default=1.0, min=0.05, max=1000.0, label_fa="بستن بخشی در (R یا دلار)"),
    ParamSpec(name="partial_share", type="float", default=0.5, min=0.05, max=0.95, label_fa="سهم بستن بخشی"),
    ParamSpec(name="trail_kind", type="choice", default="off", choices=("off", "atr", "price"),
              label_fa="حد ضرر متحرک با فاصله",
              description_fa="off = خاموش؛ atr = شروع و فاصله ضریب ATR کندل‌های بسته M15 در لحظه سیگنال؛ price = دلار قیمت"),
    ParamSpec(name="trail_start", type="float", default=1.0, min=0.0, max=1000.0,
              label_fa="شروع حد ضرر متحرک (ضریب ATR یا دلار سود)"),
    ParamSpec(name="trail_distance", type="float", default=1.0, min=0.01, max=1000.0,
              label_fa="فاصله حد ضرر متحرک (ضریب ATR یا دلار)"),
    ParamSpec(name="trail_atr_period", type="int", default=14, min=2, max=500, label_fa="دوره ATR (کندل M15)"),
    ParamSpec(name="trail_min_move", type="float", default=0.10, min=0.0, max=100.0,
              label_fa="کمترین جابه‌جایی حد ضرر متحرک (دلار)"),
    *ACCOUNT_PARAM_SPECS,
])

LIVE_PRESET_1 = "XAU-Blocks-Live1"
LIVE_PRESET_2 = "XAU-Blocks-Live2"
# Live 3 presets (user 2026-12-11): R-step SL without a TP (the user only moves the SL) and the two-leg entry
LIVE_PRESET_3R = "XAU-Blocks-Live3-R"
LIVE_PRESET_3E2 = "XAU-Blocks-Live3-E2"
# Live 3 fixed-step ladder (user 2026-12-11): leg 2 $3 deeper with its SL $3 beyond the structural SL, volume 1 : 2
LIVE_PRESET_3S = "XAU-Blocks-Live3-S2"
# Live 3 no-confirmation (user 2026-12-11): two limits (near edge 40 % + far edge 60 %), placed within $3 of the edge
LIVE_PRESET_3NC = "XAU-Blocks-Live3-NC"
# Shahin v0.1 (2026-12-18, .claude/wiki/knowledge/shahin-strategy.md): E2 + Asian-range sweep filter + 2 signals/day
LIVE_PRESET_SHAHIN = "XAU-Blocks-Shahin"
# Mixed style (user 2026-12-18, ideas_backlog I6): Live3-R with half of every order closed at a fixed 1.5R TP
LIVE_PRESET_MIX = "XAU-Blocks-Mix"
# Shahin v0.1 (2026-12-18) kept as a comparison variant (not live) after v0.2 replaced the live preset
SHAHIN_V01 = "XAU-Blocks-Shahin-0.1"
# Mix before the round-number filter (2026-12-18 to 2026-12-22), kept as a comparison variant (not live)
MIX_V1 = "XAU-Blocks-Mix-1"
# Six take-profits (user 2026-12-24, price-blocks-system.md): 40/20/10/10/10/10 % at 2R..9.5R, SL to the entry after
# TP1 only. SIX2 = market (2/3 of the lots) + limit at the block edge (1/3); SIX1 = the market entry alone
LIVE_PRESET_SIX2 = "XAU-Blocks-Six-E2"
LIVE_PRESET_SIX1 = "XAU-Blocks-Six"
LIVE_PRESETS: tuple[str, ...] = (LIVE_PRESET_1, LIVE_PRESET_2, LIVE_PRESET_3R, LIVE_PRESET_3E2, LIVE_PRESET_3S,
                                 LIVE_PRESET_3NC, LIVE_PRESET_SHAHIN, LIVE_PRESET_MIX, LIVE_PRESET_SIX2,
                                 LIVE_PRESET_SIX1)

# v9 (user 2026-12-18): the LIVE presets carry NO stop rule / daily guard -- a session (live or backtest) stops only
# by the settings page's rules (``signals_ui.store.session_stop_params``); none ticked = no stop at all. The guard
# below (2 consecutive / 3 losses a day) stays only in the older comparison variants, so their recorded results
# keep their meaning.
_NO_GUARD: dict[str, Any] = {"daily_loss_limit": False, "max_consecutive_losses": 0, "max_daily_losses": 0}
_GUARD_2_3: dict[str, Any] = {"daily_loss_limit": True, "max_consecutive_losses": 2, "max_daily_losses": 3}
_LIVE2: dict[str, Any] = {"entry_mode": "confirm", "confirm_distance": 0.5, "sl_buffer": 2.5, "rr": 1.5,
                          "s2_enabled": False, **_NO_GUARD, "invalidation_exit": True, "max_open_risk_pct": 10.0}
# Live 3 family (user 2026-12-11): Live 2 + risk-based volume 2 % per signal (min 0.01 with a warning) + the R-step
# trail; open-risk budget 15 % (the trail lowers the risk counted for a position once its SL moved).
_LIVE3: dict[str, Any] = {**_LIVE2, "sizing": "risk", "risk_pct": 2.0, "max_open_risk_pct": 15.0, "trail": True}
_SIX: dict[str, Any] = {**_LIVE3, "trail": False, "use_tp": False, "trail_tp_extend": False,
                        "exit_plan": "2_3.5_5_6.5_8_9.5", "exit_weights": "40_20_10", "exit_fixed_sl": True,
                        "exit_be_first": True, "day_close_min": 21 * 60 + 45,
                        "round_filter": True, "round_step": 10.0, "round_min_dist": 2.0}
# the same families WITH the old guard, for the comparison variants (results up to v8 were made with it)
_LIVE3G: dict[str, Any] = {**_LIVE3, **_GUARD_2_3}

VARIANTS: dict[str, dict[str, Any]] = {
    "Base": {},
    "A": {"manual_tp_distance": 2.5},
    "B": {"first_touch_only": True},
    "C": {"trend_filter": True},
    "D": {"structural_tp": True},
    "E": {"daily_loss_limit": True},
    "F": {"first_touch_only": True, "trend_filter": True, "daily_loss_limit": True},
    "U": {"sl_pct": 0.2, "manual_tp_pct": 0.1, "daily_loss_stop_pct": 3.0, "daily_profit_stop_pct": 6.0},
    "U0": {"sl_pct": 0.2, "manual_tp_pct": 0.1},
    "V2-Base": {"entry_mode": "confirm"},
    "V2-3R": {"entry_mode": "confirm", "rr": 3.0},
    "V2-S2only": {"entry_mode": "confirm", "s1_enabled": False},
    "V2-E": {"entry_mode": "confirm", "daily_loss_limit": True},
    "V2-U": {"entry_mode": "confirm", "daily_loss_stop_pct": 3.0, "daily_profit_stop_pct": 6.0},
    # Live preset 1 = best all-session, non-sharp combination of optimize run 20261208T154637Z_122d7f99
    # (user 2026-12-08: must work at any hour, so no session filter): S1 only, confirmation close >= $0.5 beyond
    # the edge, SL $2.5 beyond the far edge, TP 1.5R, daily guard 2 consecutive / 3 losses.
    LIVE_PRESET_1: {"entry_mode": "confirm", "confirm_distance": 0.5, "sl_buffer": 2.5, "rr": 1.5,
                    "s2_enabled": False, **_NO_GUARD},
    # Live preset 2 (user 2026-12-09): Live 1 + early exit when an M15 bar closes beyond the block against the
    # position + open-risk budget 10 % of the balance (the live settings may change balance and budget).
    LIVE_PRESET_2: {"entry_mode": "confirm", "confirm_distance": 0.5, "sl_buffer": 2.5, "rr": 1.5,
                    "s2_enabled": False, **_NO_GUARD, "invalidation_exit": True, "max_open_risk_pct": 10.0},
    "Live1-X": {"entry_mode": "confirm", "confirm_distance": 0.5, "sl_buffer": 2.5, "rr": 1.5,
                "s2_enabled": False, "daily_loss_limit": True, "max_consecutive_losses": 2,
                "max_daily_losses": 3, "invalidation_exit": True},
    # v5 comparison set (backtest 2026-12-11)
    "Live2-R2": {**_LIVE3G, "trail": False},
    "Live3-T": {**_LIVE3G},
    "Live3-T-noTP": {**_LIVE3G, "use_tp": False, "trail_tp_extend": False},
    "Live3-E2": {**_LIVE3G, "entry_ladder": "edge2"},
    "Live3-E2-noTP": {**_LIVE3G, "entry_ladder": "edge2", "use_tp": False, "trail_tp_extend": False},
    "Live3-E3": {**_LIVE3G, "entry_ladder": "edge_mid3"},
    "Live3-P": {**_LIVE3G, "entry_ladder": "pyramid"},
    LIVE_PRESET_3R: {**_LIVE3, "use_tp": False, "trail_tp_extend": False},
    LIVE_PRESET_3E2: {**_LIVE3, "entry_ladder": "edge2", "use_tp": False, "trail_tp_extend": False},
    LIVE_PRESET_3S: {**_LIVE3, "entry_ladder": "step2", "use_tp": False, "trail_tp_extend": False},
    # v6 comparison set (user 2026-12-11): the edge leg moves deeper when the market is already near the edge
    **{f"Live3-E2-g{g:g}{w[0]}": {**_LIVE3G, "entry_ladder": "edge2", "use_tp": False, "trail_tp_extend": False,
                                   "ladder_min_gap": g, "ladder_near_to": w}
       for g in (0.5, 1.0, 1.5) for w in ("mid", "far")},
    # v8 (user 2026-12-11): no-confirmation two-limit entry with the Live3-R management
    LIVE_PRESET_3NC: {**_LIVE3, "entry_mode": "pending", "use_tp": False, "trail_tp_extend": False},
    **{f"NC-a{a:g}": {**_LIVE3G, "entry_mode": "pending", "use_tp": False, "trail_tp_extend": False, "pending_arm": a}
       for a in (2.0, 4.0, 5.0)},
    "NC-s50": {**_LIVE3G, "entry_mode": "pending", "use_tp": False, "trail_tp_extend": False,
               "pending_near_share": 0.5},
    # Shahin v0.2 (2026-12-22, three rounds on W47-W52, .claude/wiki/knowledge/shahin-strategy.md): the mixed style
    # (one confirmed market entry, half at a 1.5R TP, half on the R-step trail) + the round-number filter ($10 levels,
    # edge at least $2 away). v0.1's sweep + 2-signal cap left too few signals and stays as SHAHIN_V01 below.
    LIVE_PRESET_SHAHIN: {**_LIVE3, "use_tp": False, "trail_tp_extend": False, "split_enabled": True,
                         "split_quick_share": 0.5, "split_quick_rr": 1.5,
                         "round_filter": True, "round_step": 10.0, "round_min_dist": 2.0},
    # Mix v2 (user 2026-12-22): + the round-number filter, which took W47-W52 Mon from +213 / DD 308 to +918 / DD 126.
    # Same settings as Shahin v0.2 for now; Shahin moves on by its own weekly change. The old Mix stays as MIX_V1.
    LIVE_PRESET_MIX: {**_LIVE3, "use_tp": False, "trail_tp_extend": False, "split_enabled": True,
                      "split_quick_share": 0.5, "split_quick_rr": 1.5,
                      "round_filter": True, "round_step": 10.0, "round_min_dist": 2.0},
    SHAHIN_V01: {**_LIVE3, "entry_ladder": "edge2", "use_tp": False, "trail_tp_extend": False,
                 "sweep_filter": True, "max_signals_per_day": 2},
    MIX_V1: {**_LIVE3, "use_tp": False, "trail_tp_extend": False, "split_enabled": True,
             "split_quick_share": 0.5, "split_quick_rr": 1.5},
    LIVE_PRESET_SIX2: {**_SIX, "entry_ladder": "edge2", "ladder_split": "custom", "ladder_w1": 2.0, "ladder_w2": 1.0},
    LIVE_PRESET_SIX1: {**_SIX},
}

VARIANT_TITLES_FA = {
    "Base": "پایه (بدون تغییر)",
    "A": "بستن دستی در ۲٫۵ دلار سود",
    "B": "S1 فقط یک بار در هر بلوک",
    "C": "فیلتر روند",
    "D": "حد سود ساختاری",
    "E": "سقف ضرر روزانه",
    "F": "ترکیبی B + C + E",
    "U": "سناریوی کاربر: حد ضرر ۰٫۲٪، خروج دستی ۰٫۱٪، توقف روزانه ‎-۳٪/+۶٪",
    "U0": "فقط بخش هر معامله U (حد ضرر ۰٫۲٪، خروج ۰٫۱٪)",
    "V2-Base": "ورود با کندل تایید، حد ضرر ساختاری، حد سود ۲R",
    "V2-3R": "V2 با حد سود ۳R",
    "V2-S2only": "V2 فقط پولبک (S2)",
    "V2-E": "V2 + سقف ضرر روزانه E",
    "V2-U": "V2 + توقف روزانه کاربر ‎-۳٪/+۶٪",
    LIVE_PRESET_1: "بلوک تاییدی طلا، فقط S1، حد سود ۱٫۵R — لایو ۱",
    LIVE_PRESET_2: "لایو ۱ + خروج با باطل شدن سناریو + سقف ریسک باز ۱۰٪ — لایو ۲",
    "Live1-X": "لایو ۱ + خروج با باطل شدن سناریو (بدون سقف ریسک)",
    "Live2-R2": "لایو ۲ با حجم ریسکی ۲٪ (بدون مدیریت پله‌ای)",
    "Live3-T": "لایو ۲ + حجم ریسکی ۲٪ + حد ضرر و سود پله‌ای",
    "Live3-T-noTP": "لایو ۲ + حجم ریسکی ۲٪ + فقط حد ضرر پله‌ای (بدون حد سود)",
    "Live3-E2": "Live3-T + ورود دوپله‌ای (Market + Limit لبه)",
    "Live3-E2-noTP": "ورود دوپله‌ای + فقط حد ضرر پله‌ای (بدون حد سود)",
    "Live3-E3": "Live3-T + ورود سه‌پله‌ای (Market + لبه + وسط بلوک)",
    "Live3-P": "Live3-T + افزودن هرمی در +1R",
    LIVE_PRESET_3R: "حجم ریسکی ۲٪ + حد ضرر پله‌ای R، بدون حد سود — لایو ۳ R",
    **{f"Live3-E2-g{g:g}{w[0]}": f"دوپله‌ای بدون حد سود؛ بازار کمتر از {g:g}$ تا لبه → پله ۲ در "
                                  f"{'وسط' if w == 'mid' else 'لبه دور'} بلوک" for g in (0.5, 1.0, 1.5) for w in ("mid", "far")},
    LIVE_PRESET_3S: "حجم ریسکی ۲٪ + دوپله‌ای ثابت (پله ۲: ۳$ عمیق‌تر، حد ضرر ۳$ عقب‌تر، حجم ۱:۲) + حد ضرر پله‌ای از "
                    "میانگین ورود، بدون حد سود — لایو ۳ پله ثابت",
    LIVE_PRESET_3E2: "حجم ریسکی ۲٪ + ورود دوپله‌ای + حد ضرر پله‌ای R، بدون حد سود — لایو ۳ دوپله‌ای",
    LIVE_PRESET_3NC: "بدون تایید: Limit لبه نزدیک ۴۰٪ + Limit لبه دور ۶۰٪ (در فاصله ۳$) + حد ضرر پله‌ای R، بدون حد سود "
                     "— لایو ۳ بدون تایید",
    **{f"NC-a{a:g}": f"بدون تایید، فاصله گذاشتن {a:g}$" for a in (2.0, 4.0, 5.0)},
    "NC-s50": "بدون تایید، سهم ۵۰/۵۰",
    LIVE_PRESET_MIX: "سبک ترکیبی: پرریسک با نیمی از حجم با حد سود ثابت 1.5R و نیم دیگر با حد ضرر پله‌ای بدون حد سود "
                     "+ فیلتر عدد رند (لبه ورود دست‌کم ۲ دلار دور از مضرب ۱۰)",
    MIX_V1: "ترکیبی نسخه ۱: بدون فیلتر عدد رند",
    LIVE_PRESET_SHAHIN: "شاهین ۰.۲: سبک ترکیبی + فیلتر عدد رند (لبه ورود دست‌کم ۲ دلار دور از مضرب ۱۰)",
    LIVE_PRESET_SIX2: "دو ورود (Market دوسوم + Limit لبه یک‌سوم حجم) + شش حد سود 2R تا 9.5R با سهم ۴۰/۲۰/۱۰/۱۰/۱۰/۱۰ + "
                      "سربه‌سر بعد از حد سود اول + فیلتر عدد رند + بستن شبانه ۲۱:۴۵ UTC",
    LIVE_PRESET_SIX1: "یک ورود Market + شش حد سود 2R تا 9.5R با سهم ۴۰/۲۰/۱۰/۱۰/۱۰/۱۰ + سربه‌سر بعد از حد سود اول + "
                      "فیلتر عدد رند + بستن شبانه ۲۱:۴۵ UTC",
    SHAHIN_V01: "شاهین ۰.۱: دوپله‌ای حرفه‌ای + فقط بعد از جاروی رنج آسیا و برگشت + حداکثر ۲ سیگنال در روز",
}

# Short Persian names of the live presets for the signals page (user 2026-12-11: nickname style); the technical id
# stays in the journals and the details dialog. ``PRESET_HINTS_FA`` = plain-language guidance shown under the list.
PRESET_NAMES_FA: dict[str, str] = {
    LIVE_PRESET_1: "مبتدی",
    LIVE_PRESET_2: "محتاط",
    LIVE_PRESET_3R: "پرریسک",
    LIVE_PRESET_3E2: "حرفه‌ای",
    LIVE_PRESET_3S: "صبور",
    LIVE_PRESET_3NC: "کمین",
    LIVE_PRESET_SHAHIN: "شاهین",
    LIVE_PRESET_MIX: "ترکیبی",
    LIVE_PRESET_SIX2: "کوهنورد",
    LIVE_PRESET_SIX1: "فاتح",
}
PRESET_HINTS_FA: dict[str, str] = {
    LIVE_PRESET_1: "ورود Market بعد از کندل تایید، حجم ثابت ۰٫۰۱ لات، حد سود ۱٫۵R. کم‌ریسک‌ترین؛ برای شروع و آشنایی.",
    LIVE_PRESET_2: "مثل مبتدی، به‌اضافه خروج زودتر وقتی سناریو باطل شود.",
    LIVE_PRESET_3R: "یک ورود Market تاییدی با ریسک درصدی و حد ضرر متحرک، بدون حد سود. نوسان نتیجه زیاد است و ورود سریع لازم دارد.",
    LIVE_PRESET_3E2: "دوپله‌ای با تایید: Market + Limit روی لبه، حد ضرر متحرک. ورود سریع لازم دارد "
                     "(تاخیر کمتر از حدود ۰٫۵ دلار).",
    LIVE_PRESET_3S: "دوپله‌ای با تایید: یک‌سوم حجم Market و دوسوم Limit، ۳ دلار عمیق‌تر؛ حد ضرر متحرک از میانگین ورود. "
                    "در روزهای خوب سود بالا، ولی افت حساب هم می‌تواند زیاد باشد. فاصله و نسبت در تنظیمات قابل تغییرند.",
    LIVE_PRESET_3NC: "دو Limit از قبل روی لبه نزدیک و لبه دور، بدون تایید؛ حد ضرر متحرک. تاخیر ورود روی آن اثری ندارد؛ "
                     "وقتی ورود Market شما کند است.",
    LIVE_PRESET_SHAHIN: "مثل ترکیبی (نیمی با حد سود 1.5R، نیمی با حد ضرر پله‌ای)، ولی روی بلوکی که لبه ورودش کمتر از "
                        "۲ دلار با عدد رند ۱۰ دلاری فاصله دارد سیگنال نمی‌دهد؛ پشت عدد رند حد ضررها جمع‌اند و شکست آن "
                        "معمولا ادامه می‌یابد. هر هفته به‌روز می‌شود.",
    LIVE_PRESET_MIX: "مثل پرریسک، ولی هر سیگنال دو پوزیشن هم‌حجم دارد: یکی با حد سود 1.5R (سود سریع در نوسان) و "
                     "یکی با حد ضرر پله‌ای بدون حد سود (حرکت‌های بزرگ). روی بلوکی که لبه ورودش کمتر از ۲ دلار با عدد رند "
                     "۱۰ دلاری فاصله دارد سیگنال نمی‌دهد. افت حساب کمتر از پرریسک؛ حجم کل حداقل ۰٫۰۲ لات.",
    LIVE_PRESET_SIX2: "دو ورود بعد از تایید: دوسوم حجم درجا و یک‌سوم با Limit روی لبه بلوک. سود پله‌پله در شش حد سود "
                      "(2R تا 9.5R) ذخیره می‌شود و حد ضرر هر ورود فقط بعد از حد سود اول خودش به نقطه ورود می‌رود. "
                      "پوزیشن‌ها ۲۱:۴۵ UTC بسته می‌شوند. برای موجودی حدود ۵۰۰۰ دلار به بالا؛ در حساب کوچک حجم به پله‌های "
                      "بالا نمی‌رسد. آزمایشی: فقط روی ۶ هفته سنجیده شده است.",
    LIVE_PRESET_SIX1: "مثل کوهنورد، ولی همه حجم با یک ورود درجا بعد از تایید. در بک‌تست ۶ هفته‌ای سود بیشتری از کوهنورد "
                      "داشت. ورود سریع لازم دارد. برای موجودی حدود ۵۰۰۰ دلار به بالا. آزمایشی.",
}


class PriceBlocksSystem(TradingSystem):
    name: ClassVar[str] = "price_blocks"
    version: ClassVar[int] = 18
    title_fa: ClassVar[str] = "بلوک‌های قیمتی طلا"
    description_fa: ClassVar[str] = (
        "برگشت از بلوک با Limit (S1) و پولبک بعد از شکست با close کندل M15 (S2). حد ضرر و حد سود ثابت، "
        "اجرای درون‌کندلی با M1.")
    symbols: ClassVar[tuple[str, ...] | None] = None
    timeframes: ClassVar[tuple[Timeframe, ...]] = (Timeframe.M1, Timeframe.M15)
    decision_timeframe: ClassVar[Timeframe] = Timeframe.M15
    fill_timeframe: ClassVar[Timeframe] = Timeframe.M1
    param_schema: ClassVar[ParamSchema] = SCHEMA
    inputs: ClassVar[tuple[InputSpec, ...]] = (
        InputSpec(name="blocks", title_fa="فایل بلوک‌ها", format="csv",
                  columns=("block_id", "valid_from", "valid_to", "upper", "lower", "importance"),
                  description_fa="هر ردیف یک بلوک؛ زمان‌ها به وقت سرور بروکر (= UTC)."),
    )
    variants: ClassVar[Mapping[str, Mapping[str, Any]]] = VARIANTS
    variant_titles_fa: ClassVar[Mapping[str, str]] = VARIANT_TITLES_FA
    live_presets: ClassVar[tuple[str, ...]] = LIVE_PRESETS
    preset_names_fa: ClassVar[Mapping[str, str]] = PRESET_NAMES_FA
    preset_hints_fa: ClassVar[Mapping[str, str]] = PRESET_HINTS_FA

    # ------------------------------------------------------------------------------------- inputs
    def load_input(self, name: str, data: bytes, source: str) -> Any:
        if name != "blocks":
            return super().load_input(name, data, source)
        return load_block_set(data)

    def combine_inputs(self, name: str, values: Any) -> Any:
        if name != "blocks":
            return super().combine_inputs(name, values)
        return combine_block_sets(list(values))

    def input_notes(self, inputs: Mapping[str, LoadedInput]) -> dict[str, Any]:
        blocks = _block_set(inputs)
        return {"raw_blocks": len(blocks.raw), "merged_blocks_count": len(blocks.blocks),
                "merged_blocks": blocks.merges}

    def default_costs(self, params: Mapping[str, Any], spec: SymbolSpec | None) -> ExecutionCosts:
        per_side = float(params["commission_per_trade"]) / (0.01 * 2.0)
        return ExecutionCosts(contract_size=float(params["contract_size"]),
                              point=spec.point if spec is not None else 0.01,
                              digits=spec.digits if spec is not None else 2,
                              fallback_spread=float(params["fallback_spread"]),
                              commission_per_lot_per_side=per_side)

    def preflight(self, params: Mapping[str, Any], inputs: Mapping[str, LoadedInput],
                  frames: Mapping[Timeframe, pd.DataFrame], run: RunSpec) -> list[str]:
        """Each validity window's blocks must lie near that window's price range (wrong symbol/file guard)."""
        blocks = _block_set(inputs)
        tol = float(params["sanity_tolerance"])
        frame = frames[self.decision_timeframe]
        errors: list[str] = []
        in_range = [w for w in blocks.windows() if w[0] < run.end and w[1] >= run.start]
        if not in_range:
            return [f"هیچ بلوکی در بازه {run.start:%Y-%m-%d} تا {run.end:%Y-%m-%d} معتبر نیست."]
        for valid_from, valid_to in in_range:
            members = [b for b in blocks.blocks if b.window == (valid_from, valid_to)]
            lo, hi = min(b.lower for b in members), max(b.upper for b in members)
            expires = members[0].expires_at
            mask = (frame["time"] >= max(valid_from, run.start)) & (frame["time"] < min(expires, run.end))
            bars = frame.loc[mask]
            if bars.empty:
                continue  # the coverage preflight reports missing data
            p_lo, p_hi = float(bars["low"].min()), float(bars["high"].max())
            if hi < p_lo - tol or lo > p_hi + tol:
                errors.append(
                    f"روز {valid_from:%Y-%m-%d}: بلوک‌ها بین {lo:.2f} و {hi:.2f} هستند ولی قیمت در همان بازه بین "
                    f"{p_lo:.2f} و {p_hi:.2f} بوده است (فاصله بیش از {tol:g} دلار). احتمالا فایل بلوک‌ها یا داده "
                    f"قیمت مربوط به نماد یا دوره دیگری است؛ اجرا متوقف شد.")
        return errors

    def live_readiness(self, params: Mapping[str, Any], inputs: Mapping[str, LoadedInput], start: pd.Timestamp,
                       end: pd.Timestamp) -> list[str]:
        """Live needs at least one block that is still valid somewhere in ``[start, end)``."""
        blocks = _block_set(inputs)
        valid = [b for b in blocks.blocks if b.valid_from < end and b.expires_at > start]
        if is_dev_mode():
            logger.debug("live readiness %s..%s: %d of %d merged block(s) valid", start, end, len(valid),
                         len(blocks.blocks))
        if valid:
            return []
        days = sorted({b.day for b in blocks.blocks})
        span = f"{days[0]} تا {days[-1]}" if days else "-"
        return [f"در فایل بلوک‌ها هیچ بلوکی برای {start:%Y-%m-%d} (از {start:%H:%M} UTC تا پایان روز) معتبر نیست "
                f"(بلوک‌های فایل برای {span} هستند). اول فایل بلوک‌های امروز را بدهید؛ اجرای لایو انجام نشد."]

    def assumptions_fa(self, params: Mapping[str, Any]) -> list[str]:
        sl = float(params["sl_pips"]) * float(params["pip_size"])
        tp = float(params["tp_pips"]) * float(params["pip_size"])
        out = [
            "زمان فایل بلوک‌ها و داده قیمت، زمان سرور بروکر و برابر UTC فرض شده است.",
            "تصمیم‌ها (طرف قیمت، شکست، مسلح شدن، گذاشتن سفارش) فقط در close کندل بسته‌شده M15 گرفته می‌شوند؛ "
            "اجرا و خروج روی مسیر کندل‌های M1 شبیه‌سازی می‌شود.",
            "اگر داخل یک کندل M15 هیچ کندل M1 نبود، خود کندل M15 به‌عنوان کندل اجرا به کار می‌رود (با قانون کندل مبهم).",
            "قیمت‌ها Bid هستند؛ از هر معامله یک اسپرد کم می‌شود: ستون spread کندل M1 ورود × point، و اگر صفر بود "
            f"{float(params['fallback_spread']):.2f} دلار. کمیسیون {float(params['commission_per_trade']):.2f} دلار "
            "برای هر ۰٫۰۱ لات (خطی با حجم).",
            f"حد ضرر {sl:.2f} و حد سود {tp:.2f} دلار از قیمت واقعی ورود (پس از گپ) حساب می‌شوند.",
            "کندل ورود: فقط حد ضرر بررسی می‌شود و حد سود از کندل بعد؛ حد ضرر در کندل ورود «مبهم» علامت می‌خورد.",
            "کندل مبهم (لمس حد ضرر و حد سود در یک کندل M1): اول حد ضرر.",
            "گپ: اگر کندل آن طرف قیمت سفارش یا حد ضرر/سود باز شود، اجرا در قیمت open است.",
            "Limit فقط وقتی گذاشته می‌شود که آخرین close در طرف درست قیمت سفارش باشد (Buy Limit زیر بازار، "
            "Sell Limit بالای بازار).",
            "فاصله فعال‌شدن S1 (near_distance) روی مسیر M1 بررسی می‌شود؛ چون هر لمس لبه یعنی نزدیک شدن، این قاعده "
            "در شبیه‌سازی نتیجه را تغییر نمی‌دهد و فقط زمان فعال‌شدن ثبت می‌شود.",
            "سفارش S2 فاصله فعال‌شدن ندارد و از کندل بعد از شکست در لبه گذاشته می‌شود.",
            "بلوک‌های هم‌پوشان یا چسبیده با بازه اعتبار یکسان یکی شده‌اند (بالاترین upper و پایین‌ترین lower).",
            "valid_to شامل همان دقیقه است (23:59 یعنی تا 24:00)؛ سفارش‌های اجرانشده آنجا لغو می‌شوند و معاملات باز "
            "ادامه می‌یابند. معاملات باز در پایان داده با آخرین close بسته می‌شوند (END_OF_DATA).",
            "بلوکی که اول اعتبارش قیمت داخلش است تا اولین close بیرون غیرفعال است.",
            "اگر بلوک معامله باز دارد و شکست رخ دهد، شکست ثبت می‌شود ولی سفارش S2 بعد از بسته شدن آن معامله گذاشته می‌شود.",
            "شکست هر سفارش در انتظار همان بلوک (S1 یا S2 قبلی) را لغو می‌کند.",
        ]
        if float(params["manual_tp_distance"]) > 0:
            out.append(f"نسخه A: خروج دستی وقتی قیمت {float(params['manual_tp_distance']):.2f} دلار به سود رفت "
                       "(فاصله قیمتی، قبل از هزینه)؛ دلیل خروج MANUAL.")
        if params["first_touch_only"]:
            out.append("نسخه B: روی هر بلوک فقط یک معامله S1 (بلوک‌ها روزانه‌اند، پس یعنی یک بار در روز)؛ S2 همچنان مجاز است.")
        if params["trend_filter"]:
            out.append("نسخه C: دو شکست پشت‌سرهم هم‌جهت (روی هر بلوکی، به ترتیب زمان) روند می‌سازد؛ S1 خلاف روند گذاشته "
                       "نمی‌شود و S1 در انتظارِ خلاف روند لغو می‌شود تا یک شکست در جهت مخالف. روند از روزی به روز بعد ادامه دارد.")
        if params["structural_tp"]:
            out.append(f"نسخه D: حد سود = {float(params['structural_tp_offset']):.2f} دلار قبل از لبه نزدیک نزدیک‌ترین "
                       "بلوک بعدی همان روز در جهت معامله، برای S1 و S2. اگر بلوکی نبود یا فاصله کمتر از حد ضرر بود، سفارش "
                       "گذاشته نمی‌شود (در S2 بلوک به حالت عادی برمی‌گردد).")
        out.append(f"حساب: موجودی اولیه {float(params['initial_balance']):,.2f} دلار؛ موجودی = اولیه + سود خالص "
                   "معاملات بسته‌شده (پوزیشن باز ارزش‌گذاری نمی‌شود). درصد بازده و افت نسبت به موجودی اولیه است. "
                   "R = سود خالص ÷ ریسک اولیه (|ورود − حد ضرر| × اندازه قرارداد × لات، بدون هزینه).")
        if params["entry_mode"] == "confirm":
            out.append(
                f"نسخه‌های V2 (ورود تاییدی): S1′ وقتی بلوک عادی و مسلح است و یک کندل M15 لبه نزدیک را لمس کند و دست‌کم "
                f"{float(params['confirm_distance']):.2f} دلار آن طرف لبه بسته شود؛ S2′ اولین کندل بعد از کندل شکست که لبه "
                "شکسته را لمس کند و همین مقدار در جهت شکست بسته شود (یک بار برای هر شکست). ورود Market در open اولین "
                "کندل M1 کندل بعدی.")
            out.append(
                f"V2: حد ضرر ساختاری {float(params['sl_buffer']):.2f} دلار آن طرف لبه دور بلوک؛ حد سود "
                f"{float(params['rr']):g}R از قیمت واقعی ورود. ریسک با close کندل تایید تخمین زده می‌شود و اگر کمتر از "
                f"{float(params['min_risk']):.2f} یا بیشتر از {float(params['max_risk']):.2f} دلار باشد سیگنال رد می‌شود؛ "
                "در لحظه ورود دوباره بررسی نمی‌شود. سیگنال ردشده فرصت S2 را مصرف نمی‌کند. اگر ورود (با گپ) آن طرف حد ضرر "
                "باشد، معامله در همان قیمت ورود بسته می‌شود (SL). حد سود ساختاری (D) در V2 به کار نمی‌رود.")
        if params.get("session_filter", "all") == "asia":
            out.append("فیلتر سشن asia: سفارش جدید فقط وقتی صادر می‌شود که close کندل تصمیم M15 بین ۰۰:۰۰ و پیش از "
                       "۰۷:۰۰ UTC باشد؛ سفارش‌های در انتظار و پوزیشن‌های باز مثل قبل ادامه می‌یابند.")
        elif params.get("session_filter", "all") == "no_ny":
            out.append("فیلتر سشن no_ny: وقتی close کندل تصمیم M15 بین ۱۲:۰۰ و پیش از ۲۱:۰۰ UTC است سفارش جدیدی صادر "
                       "نمی‌شود؛ سفارش‌های در انتظار و پوزیشن‌های باز مثل قبل ادامه می‌یابند.")
        if not params["s1_enabled"]:
            out.append("استراتژی ۱ در این نسخه خاموش است.")
        if not params["s2_enabled"]:
            out.append("استراتژی ۲ در این نسخه خاموش است؛ بعد از شکست، بلوک مستقیم با طرف جدید عادی می‌شود.")
        if float(params["sl_pct"]) > 0 or float(params["manual_tp_pct"]) > 0:
            out.append(
                f"حد ضرر {float(params['sl_pct']):g}٪ و خروج دستی {float(params['manual_tp_pct']):g}٪ از موجودی بسته‌شده "
                "در لحظه گذاشتن سفارش، با «اندازه قرارداد × لات» به فاصله قیمتی تبدیل می‌شوند (۰٫۰۱ لات طلا: ۱ دلار به ازای "
                "۱٫۰۰ قیمت) و ناخالص‌اند؛ اسپرد و کمیسیون روی آن‌ها اضافه می‌شود. خروج دستی با برچسب MANUAL.")
        if float(params["daily_loss_stop_pct"]) > 0 or float(params["daily_profit_stop_pct"]) > 0:
            out.append(
                f"توقف روزانه حساب: وقتی سود و زیان خالص معاملات بسته‌شده روز UTC به ‎-{float(params['daily_loss_stop_pct']):g}٪ "
                f"یا ‎+{float(params['daily_profit_stop_pct']):g}٪ موجودی ابتدای همان روز برسد، همه سفارش‌های در انتظار لغو و "
                "تا پایان روز ورود جدیدی پذیرفته نمی‌شود. پوزیشن‌های باز بسته نمی‌شوند و تا خروج خودشان ادامه می‌دهند "
                "(پس نتیجه روز ممکن است از حد عبور کند). روز بعد از نو شروع می‌شود.")
        if params.get("invalidation_exit"):
            out.append("خروج با باطل شدن سناریو: اگر کندل M15 برخلاف جهت پوزیشن باز آن طرف بلوک همان پوزیشن بسته شود "
                       "(شکست برخلاف پوزیشن)، پوزیشن در open اولین کندل M1 بعد بسته می‌شود (دلیل INVALIDATED)؛ اگر پیش "
                       "از آن حد ضرر یا حد سود خورده باشد همان حساب می‌شود.")
        if float(params.get("max_open_risk_pct", 0.0)) > 0:
            out.append(f"سقف ریسک باز {float(params['max_open_risk_pct']):g}٪ موجودی بسته‌شده: جمع ریسک پوزیشن‌های باز و "
                       "سفارش‌های در انتظار (|ورود − حد ضرر| × اندازه قرارداد × لات) از آن بیشتر نمی‌شود؛ سفارش اضافی رد "
                       "می‌شود (risk_budget). ورود Market با close کندل تایید تخمین زده می‌شود.")
        if params.get("sizing") == "risk":
            out.append(f"حجم ریسکی: ریسک هر سیگنال {float(params['risk_pct']):g}٪ موجودی بسته‌شده؛ حجم هر پله = ریسک سهم آن "
                       "پله ÷ (فاصله تخمینی ورود تا حد ضرر × اندازه قرارداد)، رو به پایین به گام "
                       f"{float(params['lot_step']):g}. کمتر از {float(params['min_lot']):g} لات → همان حداقل با هشدار "
                       "(ریسک واقعی بیشتر است). ورود Market با close کندل تایید تخمین زده می‌شود.")
        ladder = params.get("entry_ladder", "single")
        if ladder != "single" and params["entry_mode"] == "confirm":
            text = {"edge2": "پله ۱ Market ۵۰٪ ریسک + پله ۲ Limit روی لبه نزدیک بلوک ۵۰٪",
                    "step2": (f"پله ۱ Market با حد ضرر ساختاری + پله ۲ Limit {float(params['ladder_step']):g}$ عمیق‌تر با حد ضرر "
                              f"{float(params['ladder_sl_step']):g}$ عقب‌تر از حد ضرر پله ۱؛ حجم ۱ به "
                              f"{float(params['ladder_ratio']):g} و ریسک کل (هر دو پله تا حد ضرر خودشان) = ریسک هر سیگنال. "
                              "پله ۲ با حد ضرر خوردن پله ۱ و با شکست بلوک لغو نمی‌شود؛ با بسته شدن پله ۱ در سود یا "
                              "حد ضرر جابه‌جاشده، انقضای بلوک، یا بسته شدن کندل M15 آن طرف حد ضرر پله ۲ (باطل شدن "
                              "سناریو؛ پله‌های باز هم بسته می‌شوند) لغو می‌شود. حد ضرر پله‌ای از میانگین وزنی ورود "
                              "پله‌های پرشده حساب می‌شود و برای همه پله‌ها یکی است"),
                    "edge_mid3": "پله ۱ Market ۴۰٪ + Limit لبه نزدیک ۳۰٪ + Limit وسط بلوک ۳۰٪",
                    "pyramid": f"پله ۱ Market؛ وقتی به {float(params['pyramid_at_r']):g}R رسید و حد ضررش به نقطه ورود یا "
                               f"جلوتر رفت، یک Market با {float(params['pyramid_share']):g}× ریسک و حد ضرر فعلی پله ۱"}[ladder]
            if float(params.get("ladder_min_gap", 0.0)) > 0 and ladder in ("edge2", "edge_mid3"):
                text += (f"؛ اگر close کندل تایید کمتر از {float(params['ladder_min_gap']):g}$ از لبه نزدیک فاصله داشته باشد، "
                         f"پله لبه در {'وسط' if params.get('ladder_near_to') == 'mid' else 'لبه دور'} بلوک گذاشته می‌شود "
                         "(اگر فاصله‌اش تا حد ضرر از کمترین ریسک کمتر شود، همان لبه نزدیک)")
            out.append(f"ورود پله‌ای: {text}. همه پله‌ها حد ضرر ساختاری مشترک دارند و حد سود {float(params['rr']):g}R "
                       "از ورود خودشان. پله‌های پرنشده با بسته شدن پله ۱، شکست بلوک یا انقضای بلوک لغو می‌شوند. در شمارش "
                       "ضرر روزانه هر سیگنال (جمع همه پله‌ها) یک نتیجه حساب می‌شود.")
        if params["entry_mode"] == "pending":
            arm, extra = float(params["pending_arm"]), float(params["pending_withdraw_extra"])
            near = float(params["pending_near_share"])
            out.append(
                f"ورود بدون تایید (pending): وقتی close کندل M15 طرف بلوک و حداکثر {arm:g}$ از لبه نزدیک است، دو Limit "
                f"پیشنهاد می‌شود: لبه نزدیک با {near * 100:.0f}٪ ریسک و لبه دور با {(1 - near) * 100:.0f}٪، هر دو با حد ضرر "
                f"ساختاری {float(params['sl_buffer']):.2f}$ پشت لبه دور؛ حجم هر پله از فاصله خودش تا حد ضرر. اگر هیچ پله‌ای "
                f"پر نشده و close بیشتر از {arm + extra:g}$ از لبه نزدیک دور شود، هر دو برداشته می‌شوند. شکست، انقضا و "
                "محافظ‌های روزانه هم آن‌ها را لغو می‌کنند؛ با بسته شدن پله ۱، پله ۲ پرنشده لغو می‌شود. S2 در این حالت "
                "به کار نمی‌رود. Buy Limit روی قیمت Bid پر می‌شود (در واقعیت Ask؛ حدود یک اسپرد خوش‌بینانه).")
        if params.get("trail"):
            tp = (f"از {float(params['trail_tp_from_r']):g}R حد سود همیشه {float(params['trail_tp_ahead_r']):g}R جلوتر از "
                  "آخرین پله" if params.get("trail_tp_extend") else "حد سود جابه‌جا نمی‌شود")
            out.append(f"حد ضرر و سود پله‌ای: با هر {float(params['trail_step_r']):g}R حرکت به سود، حد ضرر به آخرین پله منهای "
                       f"{float(params['trail_lock_lag_r']):g}R می‌رود (در 0.5R = نقطه ورود)؛ {tp}. سطح جدید از کندل M1 بعد "
                       "فعال است (ترتیب high/low داخل کندل معلوم نیست). خروج با حد ضرر جابه‌جاشده: TRAIL.")
        if params.get("exit_plan", "off") != "off":
            weights = {"equal": "مساوی", "front": "بیشتر برای پله‌های اول", "back": "بیشتر برای پله‌های آخر",
                       "40_20_10": "۴۰/۲۰/۱۰/۱۰/۱۰/۱۰ درصد (حجم کم: اول پله‌های پایین)"}[str(params["exit_weights"])]
            out.append("خروج چندبخشی: حجم هر ورود بین حد سودهای "
                       + "، ".join(f"{x:g}R" for x in EXIT_PLANS[str(params["exit_plan"])])
                       + f" از ورود خودش تقسیم می‌شود؛ سهم‌ها: {weights}.")
        if params.get("exit_be_first"):
            out.append("سربه‌سر بعد از حد سود اول: حد ضرر بقیه بخش‌های همان ورود از کندل M1 بعد به نقطه ورود خودش می‌رود و "
                       "دیگر جابه‌جا نمی‌شود. اگر ورود اول به حد سود اول برسد، Limit پرنشده لغو می‌شود.")
        if int(params.get("day_close_min", 0) or 0) > 0:
            m = int(params["day_close_min"])
            out.append(f"بستن شبانه: از close کندل M15 ساعت {m // 60:02d}:{m % 60:02d} UTC ورود جدیدی نیست، سفارش‌های در "
                       "انتظار لغو و پوزیشن‌ها در open کندل M1 بعد بسته می‌شوند (DAY_CLOSE).")
        if _split_on(params) and (ladder != "single" or params["entry_mode"] == "pending"):
            out.append({"equal_risk": "تقسیم حجم پله‌ها: ریسک برابر برای هر پله",
                        "equal_lots": "تقسیم حجم پله‌ها: لات برابر برای همه پله‌ها",
                        "custom": f"تقسیم حجم پله‌ها: نسبت لات {float(params['ladder_w1']):g} : "
                                  f"{float(params['ladder_w2']):g} : {float(params['ladder_w3']):g}"}[params["ladder_split"]]
                       + f"؛ جمع ریسک همه پله‌ها (تا حد ضرر هر پله، با ورود تخمینی) = {float(params['risk_pct']):g}٪ "
                         "موجودی، و فقط با گرد شدن حجم به پایین کمتر می‌شود. پله‌ای که گذاشته نمی‌شود از تقسیم کنار می‌رود.")
        if _manage_on(params):
            out.append("مدیریت خودکار (نسخه ۱۶): فقط بعد از کندل ورود و بعد از بررسی حد ضرر و سود همان کندل M1؛ اگر یک کندل "
                       "هم حد ضرر و هم شرط را لمس کند، اول حد ضرر. جابه‌جایی حد ضرر از کندل بعد فعال است و هرگز عقب نمی‌رود.")
            if params.get("be_trigger", "off") != "off":
                unit = {"price": "دلار", "pips": "پیپ", "r": "R"}[str(params["be_lock_unit"])]
                when = {"r": f"وقتی قیمت به {float(params['be_at_r']):g}R رسید",
                        "tp": "وقتی بخش دیگری از همان سیگنال به حد سود خورد",
                        "r_or_tp": f"در {float(params['be_at_r']):g}R یا بعد از حد سود بخش دیگر، هر کدام زودتر"}[
                    str(params["be_trigger"])]
                out.append(f"ریسک‌فری خودکار: {when}، حد ضرر به ورود + {float(params['be_lock']):g} {unit} می‌رود "
                           + ("(گروهی: از میانگین وزنی ورود پوزیشن‌های باز سیگنال، برای همه یکی). " if params["be_scope"] ==
                              "group" else "(از ورود خود هر پوزیشن). ")
                           + "اگر close کندل هنوز آن طرف این سطح نباشد، در کندل‌های بعد دوباره امتحان می‌شود.")
            if params.get("partial_close", "off") != "off":
                at = (f"{float(params['partial_at']):g}R" if params["partial_close"] == "r"
                      else f"{float(params['partial_at']):g} دلار سود قیمتی")
                out.append(f"بستن بخشی خودکار: وقتی مسیر قیمت به {at} رسید، {float(params['partial_share']) * 100:.0f}٪ حجم "
                           "باز در close همان کندل M1 بسته می‌شود (همان قیمتی که اجرای لایو بعد از بسته شدن کندل می‌بیند)؛ "
                           "یک بار برای هر پوزیشن، و اگر بخش یا باقی‌مانده کمتر از حداقل حجم شود انجام نمی‌شود. سود قطعی "
                           "همان بخش در نتیجه یک سیگنال حساب می‌شود.")
            if params.get("trail_kind", "off") != "off":
                if params["trail_kind"] == "atr":
                    what = (f"{float(params['trail_start']):g}× و {float(params['trail_distance']):g}× ATR "
                            f"({int(params['trail_atr_period'])} کندل بسته M15 در لحظه سیگنال، برای همان پوزیشن ثابت)")
                else:
                    what = f"{float(params['trail_start']):g} و {float(params['trail_distance']):g} دلار"
                out.append(f"حد ضرر متحرک با فاصله: شروع و فاصله {what}؛ بعد از رسیدن سود به «شروع»، حد ضرر پشت بهترین "
                           f"قیمت با «فاصله» حرکت می‌کند، با کمترین گام {float(params['trail_min_move']):g} دلار.")
        if params["daily_loss_limit"]:
            rules = [f"{int(params[k])} {label}" for k, label in
                     (("max_consecutive_losses", "ضرر پشت‌سرهم"), ("max_daily_losses", "ضرر در یک روز UTC"))
                     if int(params[k]) > 0]
            if rules:
                out.append(f"نسخه E: بعد از {' یا '.join(rules)} (بر اساس زمان خروج)، سفارش‌های در انتظار "
                           "لغو و تا پایان روز ورود جدیدی گذاشته نمی‌شود. شمارنده‌ها هر روز صفر می‌شوند.")
        return out

    def state_notes(self, state: PriceBlocksState) -> dict[str, Any]:
        return {
            "skipped_orders": dict(sorted(state.skipped.items())),
            "breakouts": len(state.breakout_log),
            "breakouts_up": sum(1 for b in state.breakout_log if b["direction"] == "up"),
            "breakouts_down": sum(1 for b in state.breakout_log if b["direction"] == "down"),
            "halted_days": [d.isoformat() for d in state.halted_days],
            "blocks_activated": sum(1 for b in state.blocks if b.side is not None),
            "blocks_never_outside": sum(1 for b in state.blocks if b.active and b.side is None),
        }

    # -------------------------------------------------------------------------------------- state
    def new_state(self, params: Mapping[str, Any], inputs: Mapping[str, LoadedInput], run: RunSpec) -> PriceBlocksState:
        blocks = _block_set(inputs)
        states = [BlockState(block=b) for b in blocks.blocks
                  if b.valid_from < run.end and b.expires_at > run.start]
        return PriceBlocksState(params=dict(params), variant=run.variant, blocks=states,
                                contract_size=run.costs.contract_size, digits=run.costs.digits)

    # ----------------------------------------------------------------------------------- decision
    @staticmethod
    def _close_day(ctx: BarContext, actions: list[Action]) -> list[Action]:
        """v17 ``day_close_min``: withdraw every working order and close every open position that this decision has
        not already withdrawn / closed (example 21:45 UTC = 1305: decided at the 21:45 close, filled 21:45 open)."""
        gone = {a.order_id for a in actions if isinstance(a, CancelOrder)}
        closed = {a.position_id for a in actions if isinstance(a, ClosePosition)}
        out: list[Action] = [ClosePosition(x.position_id, EXIT_DAY_CLOSE) for x in ctx.positions
                             if x.position_id not in closed]
        out.extend(CancelOrder(o.order_id, CANCEL_DAY_CLOSE) for o in ctx.pending if o.order_id not in gone)
        if out and is_dev_mode():
            logger.debug("%s day close: %d action(s)", ctx.now, len(out))
        return out

    def on_bar_close(self, state: PriceBlocksState, ctx: BarContext) -> list[Action]:
        p = state.params
        dev = is_dev_mode()
        bar_open: pd.Timestamp = ctx.bar["time"]
        close = float(ctx.bar["close"])
        now = ctx.now
        actions: list[Action] = []
        state.last_balance = ctx.balance
        if p.get("trail_kind", "off") == "atr":
            state.last_atr = _closed_atr(ctx, int(p["trail_atr_period"]))

        live: list[BlockState] = []
        broke_now: set[str] = set()
        step2 = p["entry_mode"] == "confirm" and p.get("entry_ladder") == "step2"
        if step2:
            actions.extend(self._step2_scenario(state, ctx, close))
        # pass 1: side / breakout of every valid block
        for bs in state.blocks:
            b = bs.block
            if bar_open < b.valid_from:
                continue
            if now >= b.expires_at:
                if not bs.expired:
                    bs.expired = True
                    if dev:
                        logger.debug("[%s] block %s expired at %s", state.variant, b.block_id, b.expires_at)
                continue
            bs.active = True
            live.append(bs)
            new_side = "above" if close > b.upper + EPS else "below" if close < b.lower - EPS else None
            if new_side is None:
                continue
            if bs.side is not None and new_side != bs.side:
                direction: BreakDir = "up" if new_side == "above" else "down"
                bs.breakouts += 1
                broke_now.add(b.block_id)
                if bs.pending_order is not None:
                    actions.append(CancelOrder(bs.pending_order, CANCEL_BREAKOUT))
                if not step2:
                    actions.extend(CancelOrder(oid, CANCEL_BREAKOUT) for oid in bs.ladder_orders)
                reverse = bs.broken_dir is not None and bs.broken_dir != direction
                bs.broken_dir = direction
                bs.s2_placed = False
                self._register_breakout(state, now, b, direction)
                held = (([bs.open_position] if bs.open_position is not None else []) + list(bs.ladder_positions)
                        + list(bs.quick_positions))
                for pos in (x for x in ctx.positions
                            if p.get("invalidation_exit") and not step2 and x.position_id in held):
                    if (pos.side == "buy") != (direction == "up"):
                        actions.append(ClosePosition(pos.position_id))
                        state.skip("invalidation_exit")
                        if dev:
                            logger.debug("[%s] %s position %d (%s %s) invalidated by the %s breakout of %s: close at "
                                         "market", state.variant, now, pos.position_id, pos.side, pos.tag, direction,
                                         b.block_id)
                if dev:
                    logger.debug("[%s] %s breakout %s of %s (%.2f/%.2f) close=%.2f%s open_trade=%s", state.variant, now,
                                 direction, b.block_id, b.upper, b.lower, close, " (reverse)" if reverse else "",
                                 bs.open_position)
            elif bs.side is None and dev:
                logger.debug("[%s] %s block %s first side %s (close=%.2f)", state.variant, now, b.block_id, new_side,
                             close)
            bs.side = new_side  # type: ignore[assignment]

        # trend filter: cancel working S1 orders against an established trend
        trend = state.trend if p["trend_filter"] else None
        if trend is not None:
            for bs in live:
                if bs.pending_order is not None and bs.pending_tag == "S1" and _against(bs, trend):
                    actions.append(CancelOrder(bs.pending_order, CANCEL_TREND))
                    actions.extend(CancelOrder(oid, CANCEL_TREND) for oid in bs.ladder_orders)
                    bs.pending_order, bs.pending_tag = None, None  # cleared now; the event confirms it

        halted = p["daily_loss_limit"] and bar_open.date() in state.halted_days
        day_close = int(p.get("day_close_min", 0) or 0)
        late = day_close > 0 and now.hour * 60 + now.minute >= day_close
        if late:
            actions.extend(self._close_day(ctx, actions))
        in_session = not late and session_allows(str(p.get("session_filter", "all")), now)
        regime_ok, sweep = _shahin_context(p, ctx)
        day_key = now.floor("D").date()
        cap = int(p.get("max_signals_per_day", 0) or 0)
        used = state.day_signals.get(day_key, 0)
        n_before = len(actions)
        confirm = p["entry_mode"] == "confirm"
        pending = p["entry_mode"] == "pending"
        confirm_distance = float(p["confirm_distance"])
        if pending:
            actions.extend(self._withdraw_far(state, live, close, now,
                                              {a.order_id for a in actions if isinstance(a, CancelOrder)}))
        cancelled = {a.order_id for a in actions if isinstance(a, CancelOrder)}

        # pass 2: rearm and new orders
        for bs in live:
            b = bs.block
            if bs.pending_order in cancelled:
                bs.pending_order, bs.pending_tag = None, None
            if bs.ladder_orders:
                bs.ladder_orders = [oid for oid in bs.ladder_orders if oid not in cancelled]
            if bs.side is None:
                continue
            if not bs.armed and bs.open_position is None and not bs.ladder_positions:
                distance = close - b.upper if bs.side == "above" else b.lower - close
                if distance >= float(p["rearm_distance"]) - EPS:
                    bs.armed = True
                    if dev:
                        logger.debug("[%s] %s block %s re-armed (close=%.2f, %.2f from edge)", state.variant, now,
                                     b.block_id, close, distance)
            if bs.busy:
                continue
            if halted or ctx.entries_blocked:
                state.skip("daily_loss_limit" if halted else "account_guard")
                continue
            if bs.broken_dir is not None:
                if not p["s2_enabled"] or pending:
                    bs.broken_dir, bs.s2_placed = None, False  # no pullback trade: the block is normal again
                    continue
                if bs.s2_placed:
                    continue
                if not regime_ok or (cap > 0 and used + _new_signals(actions[n_before:]) >= cap) or not sweep.get(bs.broken_dir == "up", True):
                    state.skip("shahin_filter")
                    continue
                if _near_round(p, b, bs.broken_dir == "up"):
                    state.skip("round_filter")
                    continue
                if confirm:
                    up = bs.broken_dir == "up"
                    if b.block_id in broke_now or not _confirmed(b, up, ctx.bar, confirm_distance):
                        continue  # S2' needs a LATER bar that touches the broken edge and closes beyond it
                    if not in_session:
                        _session_skip(state, now, b.block_id, "S2")
                        continue  # the confirmation is not acted on; a later confirmation in session may be
                    order = self._make_market(state, bs, "S2", up, close, now, ctx.balance)
                    if order is None:
                        continue
                    actions.extend(self._ladder_legs(state, bs, order, close, now, ctx.balance))
                else:
                    if not in_session:
                        _session_skip(state, now, b.block_id, "S2")
                        continue  # the pullback limit waits for the session (the breakout stays registered)
                    order = self._make_order(state, bs, "S2", bs.broken_dir, close, now, ctx.balance)
                    if order is None:
                        continue
                    if order == "reject":
                        # structural TP refused the pullback: the S2 chance is consumed, the block is normal again
                        bs.broken_dir, bs.s2_placed = None, False
                        continue
                bs.s2_placed = True
                actions.append(order)
            else:
                if not p["s1_enabled"] or not bs.armed:
                    continue
                if p["first_touch_only"] and bs.s1_fills >= 1:
                    state.skip("first_touch_only")
                    continue
                direction = "up" if bs.side == "above" else "down"  # S1 buys from above, sells from below
                if trend is not None and _against(bs, trend):
                    state.skip("trend_filter")
                    continue
                if not regime_ok or (cap > 0 and used + _new_signals(actions[n_before:]) >= cap) or not sweep.get(direction == "up", True):
                    state.skip("shahin_filter")
                    continue
                if _near_round(p, b, direction == "up"):
                    state.skip("round_filter")
                    continue
                if confirm:
                    if not _confirmed(b, direction == "up", ctx.bar, confirm_distance):
                        continue
                    if not in_session:
                        _session_skip(state, now, b.block_id, "S1")
                        continue
                    order = self._make_market(state, bs, "S1", direction == "up", close, now, ctx.balance)
                    if order is not None:
                        actions.extend(self._ladder_legs(state, bs, order, close, now, ctx.balance))
                elif pending:
                    if not in_session:
                        _session_skip(state, now, b.block_id, "S1")
                        continue
                    actions.extend(self._make_pending(state, bs, direction == "up", close, now, ctx.balance))
                    continue
                else:
                    if not in_session:
                        _session_skip(state, now, b.block_id, "S1")
                        continue
                    order = self._make_order(state, bs, "S1", direction, close, now, ctx.balance)
                if order is None or order == "reject":
                    continue
                actions.append(order)
        if p.get("exit_plan", "off") != "off" or p.get("exit_runner"):
            actions = actions[:n_before] + _exit_parts(state, actions[n_before:])
        elif p.get("split_enabled"):
            actions = actions[:n_before] + _split_orders(state, actions[n_before:])
        if _manage_on(p):
            actions = actions[:n_before] + _attach_manage(state, actions[n_before:], now)
        if cap > 0:
            state.day_signals[day_key] = used + _new_signals(actions[n_before:])
        if dev:
            logger.debug("[%s] decision %s close=%.2f live_blocks=%d trend=%s halted=%s -> %d action(s)", state.variant,
                         now, close, len(live), state.trend, halted, len(actions))
        return actions

    def _make_order(self, state: PriceBlocksState, bs: BlockState, tag: str, direction: str, close: float,
                    now: pd.Timestamp, balance: float) -> PlaceOrder | str | None:
        """Build the S1/S2 limit for ``direction`` (up = buy limit at upper, down = sell limit at lower).

        Returns ``None`` when the market is not on the correct side of the limit yet (try again next bar) and
        ``"reject"`` when the structural take-profit (variant D) refuses the trade.
        """
        p = state.params
        b = bs.block
        buy = direction == "up"
        price = b.upper if buy else b.lower
        if (close <= price + EPS) if buy else (close >= price - EPS):
            return None
        sl_distance = round(float(p["sl_pips"]) * float(p["pip_size"]), 10)
        if float(p["sl_pct"]) > 0:
            sl_distance = _pct_distance(state, balance, float(p["sl_pct"]))
            if sl_distance <= 0:
                state.skip(f"sl_pct_zero_{tag}")
                return None
        tp_distance, tp_r, tp_reason = _take_profit(state, balance, round(float(p["tp_pips"]) * float(p["pip_size"]), 10),
                                                    None)
        tp_abs: float | None = None
        if p["structural_tp"]:
            target = _structural_tp(state, b, buy, float(p["structural_tp_offset"]))
            distance = None if target is None else (target - price if buy else price - target)
            if distance is None or distance < sl_distance - EPS:
                state.skip(f"structural_tp_{tag}")
                if is_dev_mode():
                    logger.debug("[%s] %s %s on %s refused by structural TP (target=%s distance=%s < SL %.2f)",
                                 state.variant, now, tag, b.block_id, target, distance, sl_distance)
                return "reject"
            tp_abs, tp_distance = target, None
        reason = (f"{tag}: {'Buy' if buy else 'Sell'} Limit در {price:.2f} روی بلوک {b.block_id} "
                  + ("(برگشت از بلوک)" if tag == "S1" else f"(پولبک بعد از شکست به {'بالا' if buy else 'پایین'})"))
        order_id = state.next_order_id(tag, b.block_id)
        bs.pending_order, bs.pending_tag = order_id, tag
        return PlaceOrder(
            order_id=order_id, kind="LIMIT", side="buy" if buy else "sell", volume=float(p["lot"]), price=price,
            sl_distance=sl_distance, tp_distance=tp_distance, tp=tp_abs, tp_r_multiple=tp_r, tp_reason=tp_reason,
            activate_within=float(p["near_distance"]) if tag == "S1" else None, expires_at=b.expires_at, tag=tag,
            ref=b.block_id, meta=_meta(state, b, "limit"), reason_fa=reason)

    def _make_pending(self, state: PriceBlocksState, bs: BlockState, buy: bool, close: float, now: pd.Timestamp,
                      balance: float) -> list[Action]:
        """No-confirmation signal (v8): buy/sell LIMIT at the near edge + one at the far edge, structural SL.

        Empty when the close is not within ``pending_arm`` of the near edge (try again next bar) or the risk of
        leg 1 is outside ``min_risk``/``max_risk``.
        """
        p = state.params
        b = bs.block
        near_px, far_px = (b.upper, b.lower) if buy else (b.lower, b.upper)
        gap = close - near_px if buy else near_px - close
        if gap <= EPS or gap > float(p["pending_arm"]) + EPS:
            return []
        sl = round(b.lower - float(p["sl_buffer"]), state.digits) if buy else \
            round(b.upper + float(p["sl_buffer"]), state.digits)
        risk = near_px - sl if buy else sl - near_px
        if risk < float(p["min_risk"]) - EPS or risk > float(p["max_risk"]) + EPS:
            state.skip("risk_out_of_range_S1")
            if is_dev_mode():
                logger.debug("[%s] %s pending S1 on %s skipped: risk %.2f outside [%.2f, %.2f]", state.variant, now,
                             b.block_id, risk, float(p["min_risk"]), float(p["max_risk"]))
            return []
        share = float(p["pending_near_share"])
        tp_r = float(p["rr"]) if p["use_tp"] else None
        side = "buy" if buy else "sell"
        word = "Buy" if buy else "Sell"
        orders: list[PlaceOrder] = []
        signal_id: str | None = None
        split = None
        if _split_on(p):
            split = _split_sizes(state, balance, [near_px - sl if buy else sl - near_px, far_px - sl if buy else sl - far_px],
                                 [1, 2])
        for leg, (price, leg_share, where) in enumerate(((near_px, share, "لبه نزدیک"),
                                                          (far_px, 1.0 - share, "لبه دور")), 1):
            distance = price - sl if buy else sl - price
            if split is not None:
                volume, size_meta = split[leg - 1]
                size_meta = {**size_meta, "ladder_split": p["ladder_split"]}
            else:
                volume, size_meta = _size(state, balance, leg_share, distance)
            order_id = state.next_order_id("S1", b.block_id)
            signal_id = signal_id or order_id
            orders.append(PlaceOrder(
                order_id=order_id, kind="LIMIT", side=side, volume=volume, price=round(price, state.digits), sl=sl,
                tp_r_multiple=tp_r, tp_reason=EXIT_TP, expires_at=b.expires_at, tag="S1", ref=b.block_id,
                trail=_trail(state),
                meta={**_meta(state, b, "pending"), **size_meta, "signal_id": signal_id, "leg": leg, "legs": 2,
                      "leg_at": "near" if leg == 1 else "far"},
                reason_fa=f"S1 بدون تایید: {word} Limit روی {where} بلوک {b.block_id} (قیمت {gap:.2f}$ تا لبه نزدیک)"))
        bs.pending_order, bs.pending_tag = orders[0].order_id, "S1"
        bs.signal_id, bs.group_net, bs.pyramided = signal_id, 0.0, False
        bs.ladder_orders, bs.ladder_positions = [o.order_id for o in orders[1:]], []
        bs.pending_buy = buy
        if is_dev_mode():
            logger.debug("[%s] %s pending S1 on %s (%.2f/%.2f) close=%.2f gap=%.2f -> %s limits %.2f (%s) + %.2f (%s) "
                         "sl=%.2f", state.variant, now, b.block_id, b.upper, b.lower, close, gap, side,
                         orders[0].price, orders[0].volume, orders[1].price, orders[1].volume, sl)
        return list(orders)

    @staticmethod
    def _withdraw_far(state: PriceBlocksState, live: list[BlockState], close: float, now: pd.Timestamp,
                      already: set[str]) -> list[Action]:
        """Pending mode: withdraw an unfilled signal once the close left the block by more than arm + extra."""
        p = state.params
        limit = float(p["pending_arm"]) + float(p["pending_withdraw_extra"])
        out: list[Action] = []
        for bs in live:
            if (bs.pending_order is None or bs.pending_order in already or bs.pending_buy is None
                    or bs.open_position is not None or bs.ladder_positions):
                continue
            b = bs.block
            gap = close - b.upper if bs.pending_buy else b.lower - close
            if gap <= limit + EPS:
                continue
            out.append(CancelOrder(bs.pending_order, CANCEL_MOVED_AWAY))
            out.extend(CancelOrder(oid, CANCEL_MOVED_AWAY) for oid in bs.ladder_orders if oid not in already)
            state.skip("pending_moved_away")
            if is_dev_mode():
                logger.debug("[%s] %s pending S1 on %s withdrawn: close %.2f is %.2f from the near edge (> %.2f)",
                             state.variant, now, b.block_id, close, gap, limit)
        return out

    def _make_market(self, state: PriceBlocksState, bs: BlockState, tag: str, buy: bool, close: float,
                     now: pd.Timestamp, balance: float) -> PlaceOrder | None:
        """Confirmed entry (S1'/S2'): MARKET at the next bar open, structural SL beyond the FAR edge.

        The risk bounds are checked at placement on the signal close (an estimate of the fill); the actual SL is
        the absolute structural level and the R-multiple TP is measured from the actual fill.
        """
        p = state.params
        b = bs.block
        sl: float | None = round(b.lower - float(p["sl_buffer"]), state.digits) if buy else \
            round(b.upper + float(p["sl_buffer"]), state.digits)
        sl_distance: float | None = None
        if float(p["sl_pct"]) > 0:
            sl, sl_distance = None, _pct_distance(state, balance, float(p["sl_pct"]))
            if sl_distance <= 0:
                state.skip(f"sl_pct_zero_{tag}")
                return None
        else:
            assert sl is not None
            risk = close - sl if buy else sl - close
            if risk < float(p["min_risk"]) - EPS or risk > float(p["max_risk"]) + EPS:
                state.skip(f"risk_out_of_range_{tag}")
                if is_dev_mode():
                    logger.debug("[%s] %s %s' on %s skipped: risk %.2f outside [%.2f, %.2f] (close %.2f, SL %.2f)",
                                 state.variant, now, tag, b.block_id, risk, float(p["min_risk"]), float(p["max_risk"]),
                                 close, sl)
                return None
        tp_distance, tp_r, tp_reason = _take_profit(state, balance, None, float(p["rr"]))
        if not p["use_tp"]:
            tp_distance = tp_r = None
        est_distance = (close - sl if buy else sl - close) if sl is not None else float(sl_distance or 0.0)
        legs = _legs(state)
        if p["entry_ladder"] == "step2" and len(legs) > 1:
            # v1 x (d1 + ratio x d2) = the signal's risk; d2 = d1 - step + sl_step
            d2 = est_distance - float(p["ladder_step"]) + float(p["ladder_sl_step"])
            volume, size_meta = _size(state, balance, 1.0, est_distance + float(p["ladder_ratio"]) * max(d2, 0.0))
            size_meta["risk_usd"] = round(est_distance * state.contract_size * volume, 2)
        else:
            volume, size_meta = _size(state, balance, legs[0][0], est_distance)
        bs.split_vols = []
        if _split_on(p) and len(legs) > 1 and sl is not None:
            # v16 ladder_split: the legs that WILL be placed are known now, so the signal's risk is shared over them
            if p["entry_ladder"] == "step2":
                dists = [est_distance, est_distance - float(p["ladder_step"]) + float(p["ladder_sl_step"])]
                legs_n = [1, 2]
            else:
                cands = self._ladder_candidates(state, bs, buy, close, sl, now, count=False)
                dists = [est_distance] + [c[3] for c in cands]
                legs_n = [1] + [c[0] for c in cands]
            vols = _split_sizes(state, balance, dists, legs_n)
            volume, size_meta = vols[0]
            bs.split_vols = [v for v, _ in vols[1:]]
            size_meta = {**size_meta, "ladder_split": p["ladder_split"]}
        order_id = state.next_order_id(tag, b.block_id)
        bs.pending_order, bs.pending_tag = order_id, tag
        bs.signal_id, bs.group_net, bs.pyramided, bs.ladder_orders, bs.ladder_positions = order_id, 0.0, False, [], []
        bs.final_sl, bs.final_side = None, None
        meta = {**_meta(state, b, "confirm"), **size_meta, "signal_id": order_id}
        if len(legs) > 1 or p["entry_ladder"] == "pyramid":
            meta.update({"leg": 1, "legs": len(legs) + (1 if p["entry_ladder"] == "pyramid" else 0)})
        what = "برگشت تاییدشده از بلوک" if tag == "S1" else f"پولبک تاییدشده بعد از شکست به {'بالا' if buy else 'پایین'}"
        if is_dev_mode():
            logger.debug("[%s] %s %s' confirmed on %s (%.2f/%.2f) close=%.2f -> market %s sl=%s/%s tp_r=%s tp_d=%s",
                         state.variant, now, tag, b.block_id, b.upper, b.lower, close, "buy" if buy else "sell", sl,
                         sl_distance, tp_r, tp_distance)
        return PlaceOrder(
            order_id=order_id, kind="MARKET", side="buy" if buy else "sell", volume=volume, sl=sl,
            sl_distance=sl_distance, tp_distance=tp_distance, tp_r_multiple=tp_r, tp_reason=tp_reason,
            expires_at=b.expires_at, tag=tag, ref=b.block_id, meta=meta, trail=_trail(state),
            trail_group=order_id if p["entry_ladder"] == "step2" and len(legs) > 1 else None,
            reason_fa=f"{tag}′: {'Buy' if buy else 'Sell'} Market در open کندل بعد، {what} {b.block_id}")

    def _ladder_legs(self, state: PriceBlocksState, bs: BlockState, first: PlaceOrder, close: float,
                     now: pd.Timestamp, balance: float) -> list[Action]:
        """Extra LIMIT legs of a confirmed signal (edge / middle of the block), same SL as the first leg.

        Returned BEFORE the first leg in the action list: if the core refuses the first leg, its ``Cancelled``
        event cancels these (already working) legs."""
        p = state.params
        legs = _legs(state)
        if len(legs) == 1 or first.sl is None:
            return []
        b = bs.block
        buy = first.side == "buy"
        out: list[Action] = []
        if p["entry_ladder"] == "step2":
            return self._step2_leg(state, bs, first, close, now)
        split = list(bs.split_vols) if _split_on(p) else None
        bs.split_vols = []
        for k, (n, share, price, distance, where) in enumerate(
                self._ladder_candidates(state, bs, buy, close, first.sl, now, count=True)):
            if split is not None and k < len(split):
                volume, size_meta = _fixed_size(state, balance, split[k], distance)
                size_meta["ladder_split"] = p["ladder_split"]
            else:
                volume, size_meta = _size(state, balance, share, distance)
            order_id = state.next_order_id(f"{first.tag}L{n}", b.block_id)
            bs.ladder_orders.append(order_id)
            if is_dev_mode():
                logger.debug("[%s] %s ladder leg %d/%d of %s: %s limit %.2f vol %s sl %.2f (risk %.2f)", state.variant,
                             now, n, len(legs), first.order_id, first.side, price, volume, first.sl, distance)
            out.append(PlaceOrder(
                order_id=order_id, kind="LIMIT", side=first.side, volume=volume, price=price, sl=first.sl,
                tp_r_multiple=first.tp_r_multiple, tp_distance=first.tp_distance, tp_reason=first.tp_reason,
                expires_at=b.expires_at, tag=first.tag, ref=b.block_id,
                meta={**_meta(state, b, "confirm"), **size_meta, "signal_id": first.order_id, "leg": n,
                      "legs": len(legs), "leg_at": where},
                trail=first.trail,
                reason_fa=f"پله {n} سیگنال {first.order_id}: {first.side.capitalize()} Limit در {price:.2f} "
                          f"({ {'edge': 'لبه نزدیک', 'mid': 'وسط', 'far': 'لبه دور'}[where]} بلوک {b.block_id})"))
        return out

    def _ladder_candidates(self, state: PriceBlocksState, bs: BlockState, buy: bool, close: float, sl: float,
                           now: pd.Timestamp, *, count: bool) -> list[tuple[int, float, float, float, str]]:
        """Extra LIMIT legs (edge / middle) that pass the placement rules: ``(leg n, risk share, price, distance to
        the SL, where)``. ``count`` = record the skip reasons (only on the call that really places the legs)."""
        p = state.params
        b = bs.block
        out: list[tuple[int, float, float, float, str]] = []
        mid = round((b.upper + b.lower) / 2, state.digits)
        for n, (share, where) in enumerate(_legs(state)[1:], start=2):
            price = (b.upper if buy else b.lower) if where == "edge" else mid
            gap = float(p.get("ladder_min_gap", 0.0))
            if where == "edge" and gap > 0 and abs(close - price) < gap - EPS:
                # the market is already at the edge: both legs would be one entry -> put this leg deeper (v6)
                deeper = mid if p.get("ladder_near_to", "mid") == "mid" else (b.lower if buy else b.upper)
                room = deeper - sl if buy else sl - deeper
                if room >= float(p["min_risk"]) - EPS:
                    if is_dev_mode() and count:
                        logger.debug("[%s] %s ladder leg %d: close %.2f within %.2f of edge %.2f -> %s %.2f",
                                     state.variant, now, n, close, gap, price, p.get("ladder_near_to"), deeper)
                    price, where = deeper, ("mid" if p.get("ladder_near_to", "mid") == "mid" else "far")
                    if count:
                        state.skip("ladder_moved_deeper")
            if (close <= price + EPS) if buy else (close >= price - EPS):
                if count:
                    state.skip("ladder_wrong_side")
                continue
            distance = price - sl if buy else sl - price
            if distance < float(p["min_risk"]) - EPS:
                if count:
                    state.skip("ladder_risk_out_of_range")
                continue
            out.append((n, share, price, distance, where))
        return out

    def _step2_leg(self, state: PriceBlocksState, bs: BlockState, first: PlaceOrder, close: float,
                   now: pd.Timestamp) -> list[Action]:
        """Fixed-step leg 2: LIMIT ``ladder_step`` beyond the first leg's (estimated) entry, its own SL
        ``ladder_sl_step`` beyond the first leg's SL, volume = leg 1 x ``ladder_ratio`` (floored to the lot step)."""
        p = state.params
        assert first.sl is not None
        buy = first.side == "buy"
        sign = 1 if buy else -1
        price = round(close - sign * float(p["ladder_step"]), state.digits)
        sl = round(first.sl - sign * float(p["ladder_sl_step"]), state.digits)
        distance = price - sl if buy else sl - price
        if distance < float(p["min_risk"]) - EPS:
            state.skip("ladder_risk_out_of_range")
            return []
        step = float(p["lot_step"])
        volume = round(max(math.floor(first.volume * float(p["ladder_ratio"]) / step + 1e-9) * step, step), 2)
        split = _split_on(p) and bool(bs.split_vols)
        if split:
            volume = _fixed_size(state, state.last_balance, bs.split_vols[0], distance)[0]
        bs.split_vols = []
        risk_usd = distance * state.contract_size * volume
        order_id = state.next_order_id(f"{first.tag}L2", bs.block.block_id)
        bs.ladder_orders.append(order_id)
        bs.final_sl, bs.final_side = sl, first.side
        if is_dev_mode():
            logger.debug("[%s] %s step2 leg of %s: %s limit %.2f vol %s sl %.2f (leg 1 est %.2f sl %.2f vol %s)",
                         state.variant, now, first.order_id, first.side, price, volume, sl, close, first.sl,
                         first.volume)
        return [PlaceOrder(
            order_id=order_id, kind="LIMIT", side=first.side, volume=volume, price=price, sl=sl,
            tp_r_multiple=first.tp_r_multiple, tp_distance=first.tp_distance, tp_reason=first.tp_reason,
            expires_at=bs.block.expires_at, tag=first.tag, ref=bs.block.block_id,
            meta={**_meta(state, bs.block, "confirm"), "risk_usd": round(risk_usd, 2),
                  "risk_pct_actual": round(risk_usd / state.last_balance * 100.0, 3) if state.last_balance else None,
                  "risk_warning": bool(first.meta.get("risk_warning")), "signal_id": first.order_id, "leg": 2,
                  "legs": 2, "leg_at": "step", **({"ladder_split": p["ladder_split"]} if split else {})},
            trail=first.trail, trail_group=first.trail_group,
            reason_fa=f"پله ۲ سیگنال {first.order_id}: {first.side.capitalize()} Limit در {price:.2f} "
                      f"({float(p['ladder_step']):g}$ عمیق‌تر از پله ۱)، حد ضرر {sl:.2f}")]

    @staticmethod
    def _step2_scenario(state: PriceBlocksState, ctx: BarContext, close: float) -> list[Action]:
        """step2: a decision close beyond the deepest leg's SL invalidates the whole signal (cancel + close)."""
        out: list[Action] = []
        for bs in state.blocks:
            if bs.final_sl is None or not bs.busy:
                continue
            legs = ([bs.open_position] if bs.open_position is not None else []) + list(bs.ladder_positions)
            side = bs.final_side
            if side is None or not ((close < bs.final_sl - EPS) if side == "buy" else (close > bs.final_sl + EPS)):
                continue
            out.extend(CancelOrder(oid, CANCEL_SCENARIO) for oid in bs.ladder_orders)
            out.extend(ClosePosition(x.position_id) for x in ctx.positions if x.position_id in legs)
            state.skip(CANCEL_SCENARIO)
            if is_dev_mode():
                logger.debug("[%s] %s step2 scenario of %s invalid: close %.2f beyond %.2f", state.variant, ctx.now,
                             bs.signal_id, close, bs.final_sl)
            bs.final_sl, bs.final_side = None, None
        return out

    @staticmethod
    def _register_breakout(state: PriceBlocksState, now: pd.Timestamp, block: PriceBlock, direction: BreakDir) -> None:
        if state.streak_dir == direction:
            state.streak += 1
        else:
            state.streak_dir, state.streak = direction, 1
        state.breakout_log.append({"time": now, "block_id": block.block_id, "direction": direction,
                                   "streak": state.streak})

    # -------------------------------------------------------------------------------------- events
    def on_event(self, state: PriceBlocksState, event: Event) -> list[Action]:
        return _part_sl_moves(state, event) + self._block_event(state, event)

    def _block_event(self, state: PriceBlocksState, event: Event) -> list[Action]:
        bs = state.by_id.get(event.ref)
        if bs is None:
            return []
        if isinstance(event, Filled):
            if bs.pending_order == event.order_id:
                bs.pending_order, bs.pending_tag = None, None
                bs.open_position, bs.open_tag = event.position_id, event.tag
                if event.tag == "S1":
                    bs.s1_fills += 1
                elif event.tag == "S2":
                    bs.broken_dir, bs.s2_placed = None, False  # back to normal with the new side
            elif event.order_id in bs.ladder_orders:
                bs.ladder_orders.remove(event.order_id)
                if event.order_id in state.quick_ids and state.params.get("split_free_block"):
                    bs.quick_positions.append(event.position_id)  # does not keep the block busy
                else:
                    bs.ladder_positions.append(event.position_id)
            else:  # a fill the block does not know (should not happen): track it like the old single-leg code
                bs.open_position, bs.open_tag = event.position_id, event.tag
            return []
        if isinstance(event, Modified):
            return self._pyramid(state, bs, event)
        if isinstance(event, PartialClosed):
            bs.group_net += event.net_pnl  # locked profit: part of the signal's one result; the block stays busy
            return []
        if isinstance(event, (Cancelled, Expired)):
            out: list[Action] = []
            primary = bs.pending_order == event.order_id
            if primary:
                bs.pending_order, bs.pending_tag = None, None
                # the first leg never filled: its extra legs go with it
                out = [CancelOrder(oid, event.reason if isinstance(event, Cancelled) else CANCEL_FIRST_LEG)
                       for oid in bs.ladder_orders]
                bs.ladder_orders = []
            elif event.order_id in bs.ladder_orders:
                bs.ladder_orders.remove(event.order_id)
            if (isinstance(event, Cancelled)
                    and event.reason in (CANCEL_DAILY_LOSS, CANCEL_ACCOUNT_GUARD, CANCEL_RISK_BUDGET,
                                     CANCEL_DAY_RISK)
                    and event.tag == "S2" and primary):
                bs.s2_placed = False  # the pullback may be re-placed once the daily stop is over
            return out
        if isinstance(event, Exited):
            out = []
            if event.position_id in bs.quick_positions:
                bs.quick_positions.remove(event.position_id)
                if bs.busy:  # the rest of its signal is still open: one result per signal
                    bs.group_net += event.net_pnl
                    return []
                # its signal is finished (the block may already carry a new one): a result of its own
                return self._daily_loss(state, event.time.date(), event.net_pnl, event.time)
            if bs.open_position == event.position_id:
                bs.open_position, bs.open_tag = None, None
                # the first leg is out: unfilled extra legs of the signal are withdrawn -- except step2 after a plain
                # stop-loss: the deeper leg is the second, deeper entry (user 2026-12-11) -- and pending mode: its SL
                # lies beyond the far-edge leg, so price passed that limit (an M1 bar can hold both; exits are
                # processed before fills, which would otherwise drop the far leg's loss)
                # (same for the edge2/edge_mid3 ladders: their limits sit between the entry and the structural SL)
                keeps_deeper = (state.params.get("entry_ladder") in ("step2", "edge2", "edge_mid3")
                                or state.params.get("entry_mode") == "pending"
                                # v18: the parts of one entry (mixed style, multi-part exits) fill one after the other on
                                # the same bar; a stop on that bar must not withdraw the parts still to be filled: their
                                # loss is real (up to v17 it was missing, except with exit_be_first)
                                or bool(state.params.get("split_enabled")) or bool(state.params.get("exit_runner"))
                                or state.params.get("exit_plan", "off") != "off")
                if not (keeps_deeper and event.reason == EXIT_SL):
                    out = [CancelOrder(oid, CANCEL_FIRST_LEG) for oid in bs.ladder_orders]
                    bs.ladder_orders = []
            elif event.position_id in bs.ladder_positions:
                bs.ladder_positions.remove(event.position_id)
            bs.armed = False
            bs.group_net += event.net_pnl
            if bs.busy:
                return out  # the signal is not finished yet: one result per signal for the loss count
            net, bs.group_net = bs.group_net, 0.0
            return out + self._daily_loss(state, event.time.date(), net, event.time)
        return []

    def _pyramid(self, state: PriceBlocksState, bs: BlockState, event: Modified) -> list[Action]:
        """Pyramid add-on: one MARKET leg once the first leg reached ``pyramid_at_r`` with its SL at/beyond entry."""
        p = state.params
        if (p["entry_ladder"] != "pyramid" or bs.pyramided or event.position_id != bs.open_position
                or event.reached_r < float(p["pyramid_at_r"]) - EPS or event.sl is None):
            return []
        day = event.time.date()
        if p["daily_loss_limit"] and day in state.halted_days:
            state.skip("pyramid_halted")
            return []
        buy = event.side == "buy"
        distance = event.level - event.sl if buy else event.sl - event.level
        if distance < float(p["min_risk"]) - EPS:
            state.skip("pyramid_risk_out_of_range")
            return []
        bs.pyramided = True
        volume, size_meta = _size(state, state.last_balance, float(p["pyramid_share"]), distance)
        order_id = state.next_order_id(f"{event.tag}P", bs.block.block_id)
        bs.ladder_orders.append(order_id)
        if is_dev_mode():
            logger.debug("[%s] %s pyramid add-on of %s at %.2fR (level %.2f): %s market vol %s sl %.2f", state.variant,
                         event.time, event.order_id, event.reached_r, event.level, event.side, volume, event.sl)
        _, tp_r, tp_reason = _take_profit(state, state.last_balance, None, float(p["rr"]))
        order = PlaceOrder(
            order_id=order_id, kind="MARKET", side=event.side, volume=volume, sl=event.sl,
            tp_r_multiple=(tp_r if tp_r is not None else float(p["rr"])) if p["use_tp"] else None, tp_reason=tp_reason,
            tag=event.tag,
            ref=bs.block.block_id, trail=_trail(state),
            meta={**_meta(state, bs.block, "confirm"), **size_meta, "signal_id": bs.signal_id or event.order_id,
                  "leg": 2, "legs": 2, "leg_at": "pyramid"},
            reason_fa=f"افزودن هرمی به سیگنال {event.order_id}: قیمت به {event.reached_r:g}R رسید، حد ضرر پله ۱ "
                      f"در {event.sl:.2f} (بدون ریسک)")
        return _attach_manage(state, [order], event.time) if _manage_on(p) else [order]  # type: ignore[return-value]

    def _daily_loss(self, state: PriceBlocksState, day: Any, net_pnl: float, time: pd.Timestamp) -> list[Action]:
        """Count one finished signal (all its legs) in the daily loss cap (variant E)."""
        p = state.params
        if state.loss_day != day:
            state.loss_day, state.day_losses, state.day_consecutive_losses = day, 0, 0
        if net_pnl < 0:
            state.day_losses += 1
            state.day_consecutive_losses += 1
        else:
            state.day_consecutive_losses = 0
        if not p["daily_loss_limit"] or day in state.halted_days:
            return []
        max_consec, max_losses = int(p["max_consecutive_losses"]), int(p["max_daily_losses"])  # 0 = rule off
        if ((max_consec > 0 and state.day_consecutive_losses >= max_consec)
                or (max_losses > 0 and state.day_losses >= max_losses)):
            state.halted_days.append(day)
            cancels: list[Action] = [CancelOrder(oid, CANCEL_DAILY_LOSS) for bs in state.blocks
                                     for oid in ([bs.pending_order] if bs.pending_order is not None else [])
                                     + list(bs.ladder_orders)]
            if is_dev_mode():
                logger.debug("[%s] %s daily loss cap hit (losses=%d consecutive=%d): %d order(s) cancelled",
                             state.variant, time, state.day_losses, state.day_consecutive_losses, len(cancels))
            return cancels
        return []


def _shahin_context(p: Mapping[str, Any], ctx: BarContext) -> tuple[bool, dict[bool, bool]]:
    """Regime and sweep filters on the CLOSED M15 bars (no look-ahead).

    * regime: refuse new signals when the 2-hour ATR (8 bars) < ``regime_atr_min`` AND the 4-hour range (16 bars)
      > ``regime_range_max`` -- the market calming down after a big move (worst group of W47-W50: 11 trades, -28.5).
    * sweep: {True (buy): allowed, False (sell): allowed}. A buy needs today's low after 07:00 UTC below the Asian
      range low (00:00-07:00 UTC) and the last close back above it; a sell the mirror with the Asian high. Before
      07:00 UTC (no complete Asian range) both are refused.
    """
    regime_ok, sweep = True, {}
    if not (p.get("regime_filter") or p.get("sweep_filter")):
        return regime_ok, sweep
    bars = ctx.bars(Timeframe.M15)
    if p.get("regime_filter") and len(bars) >= 16:
        last = bars.iloc[-16:]
        hi, lo, cl = last["high"].to_numpy(), last["low"].to_numpy(), last["close"].to_numpy()
        tr = [hi[i] - lo[i] if i == 0 else max(hi[i] - lo[i], abs(hi[i] - cl[i - 1]), abs(lo[i] - cl[i - 1]))
              for i in range(len(hi))]
        atr2h = float(sum(tr[-8:]) / 8.0)
        range4h = float(hi.max() - lo.min())
        regime_ok = not (atr2h < float(p["regime_atr_min"]) and range4h > float(p["regime_range_max"]))
        if is_dev_mode():
            logger.debug("shahin regime %s atr2h=%.2f range4h=%.2f -> %s", ctx.now, atr2h, range4h, regime_ok)
    if p.get("sweep_filter"):
        day0 = ctx.now.floor("D")
        if ctx.now.hour * 60 + ctx.now.minute == 0:
            day0 = day0 - pd.Timedelta(days=1)  # the 23:45 bar closes at 00:00: it belongs to the previous day
        t = pd.to_datetime(bars["time"], utc=True) if len(bars) else None
        asia = bars[(t >= day0) & (t < day0 + pd.Timedelta(hours=7))] if t is not None else bars
        after = bars[t >= day0 + pd.Timedelta(hours=7)] if t is not None else bars
        if len(asia) < 20 or after.empty:
            sweep = {True: False, False: False}
        else:
            a_hi, a_lo = float(asia["high"].max()), float(asia["low"].min())
            last_close = float(bars["close"].iloc[-1])
            sweep = {True: float(after["low"].min()) < a_lo and last_close > a_lo,
                     False: float(after["high"].max()) > a_hi and last_close < a_hi}
        if is_dev_mode():
            logger.debug("shahin sweep %s -> buy=%s sell=%s", ctx.now, sweep.get(True), sweep.get(False))
    return regime_ok, sweep


def _split_orders(state: PriceBlocksState, actions: list[Action]) -> list[Action]:
    """Mixed style: each new order gets a "quick" twin with ``split_quick_share`` of its volume and a fixed TP at
    ``split_quick_rr`` R (no trail); the original keeps the rest and its own management. The twin is registered as an
    extra leg of the same signal (``ladder_orders``), so it is cancelled with the first leg, counts in the signal's
    one result and keeps the block busy while open. Both parts need at least 0.01 lot, otherwise no split."""
    p = state.params
    share, rr = float(p["split_quick_share"]), float(p["split_quick_rr"])
    out: list[Action] = []
    for a in actions:
        if not isinstance(a, PlaceOrder) or a.ref not in state.by_id:
            out.append(a)
            continue
        quick = math.floor(a.volume * share / 0.01 + 1e-9) * 0.01
        rest = round(a.volume - quick, 2)
        quick = round(quick, 2)
        if quick < 0.01 - EPS or rest < 0.01 - EPS:
            state.skip("split_min_volume")
            out.append(a)
            continue
        trail = None
        if p.get("split_quick_trail") and a.trail is not None:
            trail = dataclasses.replace(a.trail, tp_extend=False)  # same SL steps, the 1.5R TP stays fixed
        twin = dataclasses.replace(a, order_id=state.next_order_id(a.tag, a.ref), volume=quick, tp=None,
                                   tp_distance=None, tp_r_multiple=rr, trail=trail, trail_group=None,
                                   meta={**dict(a.meta), "split": "quick"})
        state.quick_ids.add(twin.order_id)
        main = dataclasses.replace(a, volume=rest, meta={**dict(a.meta), "split": "trail"})
        state.by_id[a.ref].ladder_orders.append(twin.order_id)
        if p.get("split_be_after_quick"):
            _register_parts(state, [(main, None), (twin, rr)])
        out.extend((main, twin))
    return out


def _part_units(total_units: int, weights: list[float]) -> list[int]:
    """Whole 0.01-lot units per part (largest remainder); parts that get 0 units are dropped by the caller."""
    w = sum(weights)
    raw = [total_units * x / w for x in weights]
    units = [int(math.floor(r + 1e-9)) for r in raw]
    for i in sorted(range(len(raw)), key=lambda i: -(raw[i] - units[i]))[:total_units - sum(units)]:
        units[i] += 1
    return units


def _low_first_units(total_units: int, weights: list[float]) -> list[int]:
    """v17 ``40_20_10``: 0.01-lot units per TP, the LOW TPs first (user 2026-12-24: a small volume leaves completely at
    the lower TPs). Each TP takes max(1, its rounded share) while units last; a left-over unit goes to the TP furthest
    below its share. Examples (40/20/10/10/10/10 %): 10 -> 4,2,1,1,1,1; 3 -> 1,1,1,0,0,0; 1 -> 1,0,0,0,0,0."""
    out: list[int] = []
    left = total_units
    for w in weights:
        u = min(left, max(1, math.floor(total_units * w + 0.5))) if left > 0 else 0
        out.append(u)
        left -= u
    while left > 0:
        i = max(range(len(out)), key=lambda k: (round(total_units * weights[k] - out[k], 9), -k))
        out[i] += 1
        left -= 1
    return out


def _exit_parts(state: PriceBlocksState, actions: list[Action]) -> list[Action]:
    """Multi-part exits (v13): each new order becomes parts with the same entry/SL; part i closes at ``levels[i]`` R,
    an optional runner part has no TP. The ORIGINAL order id stays on the last part (runner, else the highest level),
    so the block's tracking is unchanged; the other parts are extra legs of the same signal (``ladder_orders``).
    ``exit_fixed_sl`` drops the R-step trail on every part. Too small a volume drops parts (fewest units first).
    With ``exit_be_first`` (v17) the original id is on the FIRST TP instead: when it is hit, the unfilled edge limit is
    withdrawn (the first leg's normal exit rule) and the other parts of that entry move their SL to the entry."""
    p = state.params
    levels = list(EXIT_PLANS.get(str(p.get("exit_plan", "off")), ()))
    runner = bool(p.get("exit_runner"))
    n = len(levels) + (1 if runner else 0)
    mode = str(p.get("exit_weights", "equal"))
    weights = list((WEIGHTS_40_20_10 + (0.1,) * n)[:n]) if mode == "40_20_10" else [1.0] * n if mode == "equal" else [float(n - i) if mode == "front" else float(i + 1) for i in range(n)]
    fixed = bool(p.get("exit_fixed_sl"))
    be_first = bool(p.get("exit_be_first"))
    low_first = mode == "40_20_10"
    out: list[Action] = []
    for a in actions:
        if not isinstance(a, PlaceOrder) or a.ref not in state.by_id or n == 0:
            out.append(a)
            continue
        total = int(round(a.volume / 0.01))
        units = _low_first_units(total, weights) if low_first else _part_units(total, weights)
        parts = [(lv, u) for lv, u in zip(levels + ([None] if runner else []), units) if u > 0]
        if len(parts) < n:
            state.skip("exit_parts_min_volume")
        runner_trail = None if fixed else a.trail
        tp_trail = None if runner_trail is None else dataclasses.replace(runner_trail, tp_extend=False)  # TP stays
        if be_first:
            parts = parts[1:] + parts[:1]
        *extra, (last_lv, last_u) = parts
        # ``part_root``: the parts of one entry are announced together by the live runner
        base_meta = {**dict(a.meta), **({"part_root": a.order_id} if be_first else {})}
        meta_last = {**base_meta, "split": "runner" if last_lv is None else f"tp{last_lv:g}"}
        out.append(dataclasses.replace(a, volume=round(last_u * 0.01, 2), tp=None, tp_distance=None,
                                       tp_r_multiple=last_lv, trail=runner_trail if last_lv is None else tp_trail,
                                       meta=meta_last))
        placed: list[tuple[PlaceOrder, float | None]] = [(out[-1], last_lv)]  # type: ignore[list-item]
        for lv, u in extra:
            twin = dataclasses.replace(a, order_id=state.next_order_id(a.tag, a.ref), volume=round(u * 0.01, 2),
                                       tp=None, tp_distance=None, tp_r_multiple=lv, trail=tp_trail, trail_group=None,
                                       meta={**base_meta, "split": f"tp{lv:g}"})
            state.by_id[a.ref].ladder_orders.append(twin.order_id)
            out.append(twin)
            placed.append((twin, lv))
        if be_first or p.get("exit_be_steps"):
            _register_parts(state, placed, first_only=be_first)
    return out


def _register_parts(state: PriceBlocksState, parts: list[tuple[PlaceOrder, float | None]],
                    first_only: bool = False) -> None:
    """Remember the parts of one entry (the first is the original order) for :func:`_part_sl_moves`.
    ``first_only``: only the first TP moves the SL (to the entry), the later ones do not."""
    levels = sorted(lv for _, lv in parts if lv is not None)
    for order, lv in parts:
        below = [x for x in levels if lv is not None and x < lv - EPS]
        state.exit_parts[order.order_id] = ExitPart(root=parts[0][0].order_id, level=lv,
                                                    sl_after_r=below[-1] if below and not first_only else 0.0, tp_reason=order.tp_reason)


def _part_sl_moves(state: PriceBlocksState, event: Event) -> list[Action]:
    """v14 SL steps: when a part closes at its TP, the open parts of the same entry get their SL one step up.

    The first TP moves it to the entry, each later TP to the previous part's TP level. Worked example (buy 3800, SL
    3795, plan 1_2_3): TP 3805 hit -> SL of the others 3800; TP 3810 hit -> SL of the last part 3805."""
    part = state.exit_parts.get(event.order_id)
    if part is None:
        return []
    if isinstance(event, Filled):
        part.position_id, part.entry, part.sl = event.position_id, event.price, event.sl
        part.sign = 1 if event.side == "buy" else -1
        return []
    if not isinstance(event, (Exited, Cancelled, Expired)):
        return []
    del state.exit_parts[event.order_id]
    if not isinstance(event, Exited) or event.reason != part.tp_reason or part.level is None:
        return []
    out: list[Action] = []
    for x in state.exit_parts.values():
        if x.root != part.root or x.position_id is None or x.sl is None:
            continue
        r = abs(x.entry - x.sl)
        out.append(ModifyPosition(x.position_id, round(x.entry + x.sign * part.sl_after_r * r, state.digits),
                                  reached_r=part.level, level=round(x.entry + x.sign * part.level * r, state.digits)))
    return out


def _new_signals(actions: list[Action]) -> int:
    """Number of signals among new actions: one per block that got new orders (ladder legs share the block id)."""
    return len({a.order_id.split("-", 1)[1].rsplit("-", 1)[0] for a in actions
                if isinstance(a, PlaceOrder) and a.order_id.count("-") >= 2})


def _session_skip(state: PriceBlocksState, now: pd.Timestamp, block_id: str, tag: str) -> None:
    state.skip(SKIP_SESSION)
    if is_dev_mode():
        logger.debug("[%s] %s %s on %s not issued: outside session %s", state.variant, now, tag, block_id,
                     state.params.get("session_filter"))


def _confirmed(block: PriceBlock, buy: bool, bar: Mapping[str, Any], distance: float) -> bool:
    """Rejection bar: buy = low touched ``upper`` and close >= upper + distance; sell mirrored on ``lower``."""
    if buy:
        return bar["low"] <= block.upper + EPS and bar["close"] >= block.upper + distance - EPS
    return bar["high"] >= block.lower - EPS and bar["close"] <= block.lower - distance + EPS


def _legs(state: PriceBlocksState) -> tuple[tuple[float, str], ...]:
    p = state.params
    if p["entry_mode"] != "confirm":
        return LADDER_LEGS["single"]
    return LADDER_LEGS[str(p["entry_ladder"])]


def _size(state: PriceBlocksState, balance: float, share: float, distance: float) -> tuple[float, dict[str, Any]]:
    """Volume of one leg and its sizing facts: ``fixed`` -> ``lot``; ``risk`` -> see the module docstring."""
    p = state.params
    state.last_balance = balance
    if p["sizing"] != "risk":
        return float(p["lot"]), {}
    step, min_lot = float(p["lot_step"]), float(p["min_lot"])
    budget = balance * float(p["risk_pct"]) / 100.0 * share
    raw = budget / (distance * state.contract_size) if distance > EPS else 0.0
    volume = round(math.floor(raw / step + 1e-9) * step, 8)
    warning = volume < min_lot - EPS
    if warning:
        volume = min_lot
        state.skip("min_lot_warning")
    volume = round(volume, 2)
    risk_usd = distance * state.contract_size * volume
    return volume, {"risk_usd": round(risk_usd, 2), "risk_pct_actual": round(risk_usd / balance * 100.0, 3)
                    if balance > 0 else None, "risk_share": share, "risk_warning": warning}


def _split_on(p: Mapping[str, Any]) -> bool:
    """v16 ladder_split applies to risk-based volumes only (a fixed ``lot`` has no risk budget to share)."""
    return p.get("ladder_split", "preset") != "preset" and p.get("sizing") == "risk"


def _split_sizes(state: PriceBlocksState, balance: float, distances: list[float],
                 legs: list[int]) -> list[tuple[float, dict[str, Any]]]:
    """Volumes (floored to the lot step, min lot with a warning) of the legs ``legs`` (1-based numbers) of one
    signal, sharing ``risk_pct`` % of ``balance`` by ``ladder_split`` (:mod:`alpha_engine.systems.ladder_split`)."""
    p = state.params
    weights = [float(p[f"ladder_w{min(n, 3)}"]) for n in legs]
    budget = balance * float(p["risk_pct"]) / 100.0
    raw = split_volumes(budget, distances, str(p["ladder_split"]), weights, state.contract_size)
    if is_dev_mode():
        logger.debug("[%s] ladder split %s budget %.2f distances %s weights %s -> raw %s", state.variant,
                     p["ladder_split"], budget, [round(d, 2) for d in distances], weights,
                     [round(v, 4) for v in raw])
    return [_fixed_size(state, balance, v, d) for v, d in zip(raw, distances, strict=True)]


def _fixed_size(state: PriceBlocksState, balance: float, raw_volume: float, distance: float) -> tuple[float, dict[str, Any]]:
    """A raw volume floored to the lot step (below the minimum lot -> the minimum with ``risk_warning``)."""
    p = state.params
    step, min_lot = float(p["lot_step"]), float(p["min_lot"])
    volume = round(math.floor(raw_volume / step + 1e-9) * step, 8)
    warning = volume < min_lot - EPS
    if warning:
        volume = min_lot
        state.skip("min_lot_warning")
    volume = round(volume, 2)
    risk_usd = distance * state.contract_size * volume
    return volume, {"risk_usd": round(risk_usd, 2), "risk_pct_actual": round(risk_usd / balance * 100.0, 3)
                    if balance > 0 else None, "risk_warning": warning}


def _manage_on(p: Mapping[str, Any]) -> bool:
    return (p.get("be_trigger", "off") != "off" or p.get("partial_close", "off") != "off"
            or p.get("trail_kind", "off") != "off")


def _management(state: PriceBlocksState) -> Management | None:
    """The v16 automatic management rules of new orders (see :class:`~alpha_engine.systems.orders.Management`).

    Units: ``be_lock`` in price $, pips (x ``pip_size``) or R; ``partial_at`` in R or price $; ``trail_start`` /
    ``trail_distance`` in price $ or in multiples of the ATR (SMA of the true range over ``trail_atr_period`` CLOSED
    M15 bars, measured at the signal's decision close and frozen for the position). Without an ATR yet (too few bars)
    the ATR trail is left out of that signal (``skipped_orders["trail_atr_missing"]``)."""
    p = state.params
    kw: dict[str, Any] = {"lot_step": float(p["lot_step"]), "min_lot": float(p["min_lot"]),
                          "trail_min_move": float(p["trail_min_move"])}
    be = str(p.get("be_trigger", "off"))
    if be != "off":
        unit = str(p["be_lock_unit"])
        lock = float(p["be_lock"]) * (float(p["pip_size"]) if unit == "pips" else 1.0)
        trigger = float(p["be_at_r"]) if be in ("r", "r_or_tp") else None
        if unit == "r" and trigger is not None and lock >= trigger - EPS:
            state.skip("be_lock_not_below_trigger")  # would put the SL at/above the trigger price: rule left out
        else:
            kw.update(be_trigger_r=trigger, be_after_tp=be in ("tp", "r_or_tp"), be_lock=lock,
                      be_lock_in_r=unit == "r", be_group=p["be_scope"] == "group")
    pc = str(p.get("partial_close", "off"))
    if pc != "off":
        kw["partial_share"] = float(p["partial_share"])
        kw["partial_at_r" if pc == "r" else "partial_at_price"] = float(p["partial_at"])
    tk = str(p.get("trail_kind", "off"))
    if tk == "price":
        kw.update(trail_start=float(p["trail_start"]), trail_distance=float(p["trail_distance"]))
    elif tk == "atr":
        atr = state.last_atr
        if atr is None or not (atr > 0):
            state.skip("trail_atr_missing")
        else:
            kw.update(trail_start=round(float(p["trail_start"]) * atr, 6),
                      trail_distance=round(float(p["trail_distance"]) * atr, 6))
    m = Management(**kw)
    return m if m.active else None


def _attach_manage(state: PriceBlocksState, actions: list[Action], now: pd.Timestamp) -> list[Action]:
    """Give every new order the management rules and its signal group (the legs/parts of one signal on one block at
    one decision share the group: ``meta.signal_id``, else block + decision time)."""
    out: list[Action] = []
    for a in actions:
        if not isinstance(a, PlaceOrder) or a.ref not in state.by_id:
            out.append(a)
            continue
        m = _management(state)
        group = str((a.meta or {}).get("signal_id") or f"{a.ref}@{now.isoformat()}")
        out.append(dataclasses.replace(a, manage=m, manage_group=group) if m is not None else a)
    return out


def _closed_atr(ctx: BarContext, period: int) -> float | None:
    """SMA of the true range over the last ``period`` CLOSED decision bars (no look-ahead); None if too few bars."""
    bars = ctx.bars(Timeframe.M15)
    if len(bars) < period + 1:
        return None
    last = bars.iloc[-(period + 1):]
    hi, lo, cl = last["high"].to_numpy(), last["low"].to_numpy(), last["close"].to_numpy()
    tr = [max(hi[i] - lo[i], abs(hi[i] - cl[i - 1]), abs(lo[i] - cl[i - 1])) for i in range(1, len(hi))]
    return float(sum(tr) / len(tr))


def _trail(state: PriceBlocksState) -> RTrail | None:
    p = state.params
    if not p["trail"]:
        return None
    return RTrail(step_r=float(p["trail_step_r"]), lock_lag_r=float(p["trail_lock_lag_r"]),
                  tp_extend=bool(p["trail_tp_extend"]), tp_extend_from_r=float(p["trail_tp_from_r"]),
                  tp_ahead_r=float(p["trail_tp_ahead_r"]))


def _pct_distance(state: PriceBlocksState, balance: float, pct: float) -> float:
    return pct_to_price_distance(balance, pct, state.contract_size, float(state.params["lot"]), state.digits)


def _take_profit(state: PriceBlocksState, balance: float, default_distance: float | None,
                 default_r: float | None) -> tuple[float | None, float | None, str]:
    """``(tp_distance, tp_r_multiple, exit label)``: manual % exit, manual distance (A) or the default."""
    p = state.params
    if float(p["manual_tp_pct"]) > 0:
        distance = _pct_distance(state, balance, float(p["manual_tp_pct"]))
        if distance > 0:
            return distance, None, EXIT_MANUAL
    if float(p["manual_tp_distance"]) > 0:
        return float(p["manual_tp_distance"]), None, EXIT_MANUAL
    return default_distance, default_r, EXIT_TP


def _meta(state: PriceBlocksState, b: PriceBlock, entry_mode: str) -> dict[str, Any]:
    return {"importance": b.importance, "merged": b.merged, "source_ids": "+".join(b.source_ids),
            "block_upper": b.upper, "block_lower": b.lower, "variant": state.variant, "entry_mode": entry_mode}


def _near_round(p: Mapping[str, Any], b: PriceBlock, up: bool) -> bool:
    """Round-number filter (v15): True = refuse. The entry edge of a buy is the block's upper edge (S1 buys from
    above, S2 buys the pullback to the broken upper edge), of a sell the lower edge. Example: step 10, min distance
    2 -> a buy at upper 3511.00 (1.00 from 3510) is refused, at 3513.00 (3.00 from 3510) allowed."""
    if not p.get("round_filter"):
        return False
    step = float(p["round_step"])
    edge = b.upper if up else b.lower
    dist = abs(edge - round(edge / step) * step)
    refuse = dist < float(p["round_min_dist"]) - EPS
    if is_dev_mode():
        logger.debug("round filter %s edge=%.2f dist=%.2f -> %s", "buy" if up else "sell", edge, dist,
                     "refuse" if refuse else "allow")
    return refuse


def _against(bs: BlockState, trend: BreakDir) -> bool:
    """S1 from above is a buy (against a down trend); from below a sell (against an up trend)."""
    return (bs.side == "above" and trend == "down") or (bs.side == "below" and trend == "up")


def _structural_tp(state: PriceBlocksState, block: PriceBlock, buy: bool, offset: float) -> float | None:
    same_day = [s.block for s in state.blocks if s.block.window == block.window and s.block is not block]
    if buy:
        above = [b.lower for b in same_day if b.lower > block.upper + EPS]
        return round(min(above) - offset, 10) if above else None
    below = [b.upper for b in same_day if b.upper < block.lower - EPS]
    return round(max(below) + offset, 10) if below else None


def _block_set(inputs: Mapping[str, LoadedInput]) -> BlockSet:
    loaded = inputs.get("blocks")
    if loaded is None:
        raise ValueError("ورودی «blocks» (فایل بلوک‌ها) داده نشده است.")
    value = loaded.value
    if not isinstance(value, BlockSet):
        raise TypeError("input 'blocks' must be a parsed BlockSet")
    return value


__all__ = ["LIVE_PRESETS", "LIVE_PRESET_1", "PriceBlocksSystem", "SCHEMA", "SESSION_FILTERS", "VARIANTS",
           "VARIANT_TITLES_FA", "session_allows"]
