"""Stock Futures Setups & Watchlist Engine.
Implements Section 4.3:
- Step 1: Stock Bias scoring (-4 to +4) -> STRONG_BULL, BULL, NEUTRAL, BEAR, STRONG_BEAR
- Step 2: Bias x Regime matrix permission and minimum score
- Step 3: Daily Reversal Candle evaluation (touch + reversal close via upper 35% or prior close + 20d OI)
- Step 4: 09:30 Open Gate check (within 0.3x ATR, SL unbreached, spread ok)
- Watchlist builder capped at 20 names, frozen into scan snapshots.
"""

from __future__ import annotations

from copy import deepcopy
import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from config.stockfut_loader import (
    DEFAULT_STOCKFUT_SCORING_WEIGHTS,
    get_stockfut_risk_budget_fraction,
    load_stockfut_config,
)
from config.runtime_config import load_runtime_config
from src.engine.capital_allocator import calculate_future_lots
from src.engine.trade_plan import calculate_future_sl_target
from src.models.scan_snapshot import create_scan_snapshot
from src.models.schema import insert_stockfut_watchlist, log_stockfut_decision
from src.stockfut.levels import Zone, shift_zones
from src.stockfut.universe import Contract

log = logging.getLogger("stockfut.setups")


@dataclass
class WatchRow:
    scan_date: str
    scan_time: str
    symbol: str
    tradingsymbol: str
    expiry: str
    side: str  # "LONG" | "SHORT"
    bias: str
    score: int
    planned_entry: float
    sl: float
    t1: float
    t2: float
    lots: int
    lot_size: int
    r_multiple: float
    status: str = "ARMED"  # ARMED | RETRY | TRIGGERED | EXPIRED | CANCELLED | SKIPPED
    skip_reason: Optional[str] = None
    snapshot_id: Optional[str] = None
    atr: Optional[float] = None
    regime: str = "NEUTRAL"


_RETRYABLE_SKIP_PREFIXES = (
    "PRICE_DRIFT_EXCEEDED",
    "WIDE_SPREAD",
    "INVALID_DEPTH",
    "MISSING_OR_INVALID_DEPTH",
    "INSUFFICIENT_ENTRY_DEPTH",
    "INSUFFICIENT_EXIT_DEPTH",
    "STALE_OR_UNKNOWN_QUOTE_TIME",
    "MISSING_QUOTE",
    "MAX_POSITIONS_REACHED",
    "SECTOR_LIMIT_REACHED",
    "GROSS_NOTIONAL_BREACH",
    "NET_EXPOSURE_BREACH",
    "GAP_STRESS_BREACH",
    "MARGIN_HEADROOM_BREACH",
    "PROJECTED_MARGIN_HEADROOM_BREACH",
    "ROLLOVER_SPREAD_UNAVAILABLE",
)


def is_retryable_skip(reason: str) -> bool:
    """Return True if a 09:30 skip reason is transient and eligible for 12:20 RETRY."""
    upper = str(reason or "").upper().strip()
    return any(upper.startswith(p) for p in _RETRYABLE_SKIP_PREFIXES)


def stock_bias(f: Dict[str, Any]) -> int:
    """
    Score stock bias from 4 inputs (-4 to +4):
    1. Daily Trend: EMA20 > EMA50, both rising, ADX >= 20 (+1 / -1)
    2. Relative Strength: RS rank >= 70 vs NIFTY and sector (+1 / -1)
    3. 20-day OI flow: Long Buildup or Short Covering (+1 / -1)
    4. Sector: sector RS >= 66 (+1 / -1)
    """
    score = 0

    # 1. Daily trend
    c = float(f.get("close", 0.0))
    ema20 = float(f.get("ema20", 0.0))
    ema50 = float(f.get("ema50", 0.0))
    ema20_slope = float(f.get("ema20_slope", 0.0))
    ema50_slope = float(f.get("ema50_slope", 0.0))
    adx = float(f.get("adx14", 0.0))

    if ema20 > ema50 and ema20_slope > 0 and ema50_slope > 0 and adx >= 20:
        score += 1
    elif ema20 < ema50 and ema20_slope < 0 and ema50_slope < 0 and adx >= 20:
        score -= 1

    # 2. Relative strength
    rs_idx = float(f.get("rs_rank_index", 50.0))
    rs_sec = float(f.get("rs_rank_sector", 50.0))
    has_sector_rs = bool(f.get("has_sector_rs", True))
    if has_sector_rs:
        if rs_idx >= 70.0 and rs_sec >= 70.0:
            score += 1
        elif rs_idx <= 30.0 and rs_sec <= 30.0:
            score -= 1
    else:
        if rs_idx >= 70.0:
            score += 1
        elif rs_idx <= 30.0:
            score -= 1

    # 3. 20-day OI flow (Trend OI)
    oi_20d = str(f.get("oi_flow_20d", "NONE")).upper()
    if oi_20d in ("LONG_BUILDUP", "SHORT_COVERING"):
        score += 1
    elif oi_20d in ("SHORT_BUILDUP", "LONG_UNWINDING"):
        score -= 1

    # 4. Sector RS
    if rs_sec >= 66.0:
        score += 1
    elif rs_sec <= 33.0:
        score -= 1

    return score


def bias_label(score: int) -> str:
    """Map bias score (-4..+4) to discrete bias label."""
    if score >= 3:
        return "STRONG_BULL"
    elif score == 2:
        return "BULL"
    elif score in (-1, 0, 1):
        return "NEUTRAL"
    elif score == -2:
        return "BEAR"
    else:
        return "STRONG_BEAR"


def matrix_permission(bias: str, regime: str, cfg: Optional[Dict[str, Any]] = None) -> Optional[Tuple[str, int]]:
    """
    Evaluate bias x market regime permission matrix.
    Returns (side, min_score) if allowed, else None.
    """
    config = cfg or load_stockfut_config()
    perms = config.get("matrix_permissions", {})
    bias_row = perms.get(bias.upper(), {})
    cell = bias_row.get(regime.upper())
    if not cell or not isinstance(cell, dict):
        return None
    side = str(cell.get("side", "")).upper()
    min_score = int(cell.get("min_score", 70))
    return side, min_score


def countertrend_config(baseline: Dict[str, Any]) -> Dict[str, Any]:
    """Replay the 75/80-point proposal independently of production permissions."""
    trial = deepcopy(baseline)
    for bias, regime, side in (("BEAR", "RISK_ON", "SHORT"), ("BULL", "RISK_OFF", "LONG")):
        for label, minimum in ((bias, 80), ("STRONG_" + bias, 75)):
            trial["matrix_permissions"][label][regime] = {
                "side": side, "min_score": minimum, "regime_points": 12,
            }
    return trial


def scan_counts(
    features: Dict[str, Dict[str, Any]], drops: Dict[str, str], rows: List[WatchRow],
) -> Dict[str, Dict[str, int]]:
    """Count one terminal outcome per symbol, including pre-direction exclusions."""
    counts: Dict[str, Dict[str, int]] = {}

    def record(reason: str, side: str) -> None:
        group = counts.setdefault(reason, {"LONG": 0, "SHORT": 0, "UNCLASSIFIED": 0})
        group[side] += 1

    for sym, reason in drops.items():
        feat = features.get(sym)
        bias = stock_bias(feat) if feat else 0
        side = "UNCLASSIFIED"
        if abs(bias) >= 2:
            side = "LONG" if bias > 0 else "SHORT"
        record(reason.split("(", 1)[0].strip(), side)
    for row in rows:
        record("SELECTED", row.side)
    return counts


def _regime_fit_points(bias: str, regime: str, cfg: Dict[str, Any]) -> int:
    aligned = (bias in ("STRONG_BULL", "BULL") and regime == "RISK_ON") or (
        bias in ("STRONG_BEAR", "BEAR") and regime == "RISK_OFF"
    )
    if aligned:
        points = 20
    elif regime == "NEUTRAL":
        points = 12
    else:
        cell = cfg.get("matrix_permissions", {}).get(bias, {}).get(regime) or {}
        points = int(cell.get("regime_points", 5))
    weight = cfg.get("scoring_weights", DEFAULT_STOCKFUT_SCORING_WEIGHTS)["regime_fit"]
    return int(points * weight / 20)


def calculate_setup_score(
    f: Dict[str, Any], bias: str, regime: str, *, cfg: Optional[Dict[str, Any]] = None,
) -> int:
    """
    Calculate composite setup score 0-100:
    - Trend: 25
    - Relative Strength: 25
    - OI Flow: 30
    - Regime fit: 20
    """
    trend_score = 0
    adx = float(f.get("adx14", 20.0))
    adx_pts = min(15, int(adx * 0.5))
    slope_pts = 10 if abs(float(f.get("ema20_slope", 0.0))) > 0.1 else 5
    trend_score = min(25, adx_pts + slope_pts)

    rs_score = 0
    rs_idx = float(f.get("rs_rank_index", 50.0))
    rs_sec = float(f.get("rs_rank_sector", 50.0))
    if bias in ("STRONG_BEAR", "BEAR"):
        rs_score = int(min(25, ((100.0 - rs_idx) + (100.0 - rs_sec)) * 0.25))
    else:
        rs_score = int(min(25, (rs_idx + rs_sec) * 0.25))

    oi_score = 0
    is_bear = bias.upper() in ("BEAR", "STRONG_BEAR")
    oi_20d = str(f.get("oi_flow_20d", "NONE")).upper()
    oi_5d = str(f.get("oi_flow_5d", "NONE")).upper()
    primary_flow = "SHORT_BUILDUP" if is_bear else "LONG_BUILDUP"
    secondary_flow = "LONG_UNWINDING" if is_bear else "SHORT_COVERING"

    if oi_20d == primary_flow:
        oi_score += 20
    elif oi_20d == secondary_flow:
        oi_score += 10
    if oi_5d in (primary_flow, secondary_flow):
        oi_score += 5
    if float(f.get("vol_vs_avg", 1.0)) >= 1.2:
        oi_score += 10
    oi_score = min(30, oi_score)

    config = cfg or {}
    weights = config.get("scoring_weights", DEFAULT_STOCKFUT_SCORING_WEIGHTS)
    total = (
        int(trend_score * weights["trend"] / 25)
        + int(rs_score * weights["relative_strength"] / 25)
        + int(oi_score * weights["oi_flow"] / 30)
        + _regime_fit_points(bias, regime, config)
    )
    return max(0, min(100, total))


def is_daily_reversal(
    side: str,
    daily: List[Dict[str, Any]],
    zones: List[Zone],
    atr: float,
    oi_flow_20d: str,
) -> Optional[str]:
    """
    Evaluate whether the latest completed daily bar forms a valid reversal setup.
    Section 4.3 Step 3:
    1. Touch: Low touches/tests zone or EMA20 within 0.3 * ATR (mirror for Short).
    2. Reversal close:
       (a) Close in upper 35% of bar's range -> "UPPER_35"
       (b) Close above previous day's close AND 20d OI flow agrees -> "PRIOR_CLOSE_OI"
    """
    if not daily or len(daily) < 2 or atr <= 0:
        return None

    bar = daily[-1]
    prev_bar = daily[-2]

    high = float(bar["high"])
    low = float(bar["low"])
    close = float(bar["close"])
    raw_open = bar.get("open")
    bar_open = float(raw_open) if raw_open is not None else None
    prev_close = float(prev_bar["close"])
    bar_range = high - low

    side_upper = side.upper()
    is_long = side_upper in ("LONG", "BUY")

    if is_long:
        # 1. Touch: low within 0.3 * ATR of a support zone or EMA20
        touch_buffer = 0.3 * atr
        support_levels = [z.high for z in zones if z.kind == "SUPPORT"]
        closes_list = [float(b["close"]) for b in daily]
        if len(closes_list) >= 20:
            from src.stockfut.features import compute_ema
            ema20 = compute_ema(closes_list, 20)[-1]
            support_levels.append(ema20)

        touched = any(abs(low - lvl) <= touch_buffer or (low <= lvl <= high) for lvl in support_levels)
        if not touched:
            return None

        # 2. Reversal Close
        # Branch (a): Close in upper 35% of bar's own range (bullish body when open present)
        if bar_range > 0:
            pct_in_range = (close - low) / bar_range
            if pct_in_range >= 0.65 and (bar_open is None or close > bar_open):  # upper 35%
                return "UPPER_35"

        # Branch (b): Close above previous day's close AND 20-day OI flow is net Long Buildup
        if close > prev_close and oi_flow_20d == "LONG_BUILDUP":
            return "PRIOR_CLOSE_OI"

        return None
    else:
        # SHORT: Mirror image
        touch_buffer = 0.3 * atr
        resist_levels = [z.low for z in zones if z.kind == "RESISTANCE"]
        closes_list = [float(b["close"]) for b in daily]
        if len(closes_list) >= 20:
            from src.stockfut.features import compute_ema
            ema20 = compute_ema(closes_list, 20)[-1]
            resist_levels.append(ema20)

        touched = any(abs(high - lvl) <= touch_buffer or (low <= lvl <= high) for lvl in resist_levels)
        if not touched:
            return None

        # Branch (a): Close in lower 35% of bar's own range (bearish body when open present)
        if bar_range > 0:
            pct_in_range = (close - low) / bar_range
            if pct_in_range <= 0.35 and (bar_open is None or close < bar_open):  # lower 35%
                return "LOWER_35"

        # Branch (b): Close below previous day's close AND 20-day OI flow is Short Buildup
        if close < prev_close and oi_flow_20d == "SHORT_BUILDUP":
            return "PRIOR_CLOSE_OI"

        return None


def _check_spread_ok(
    bid: float,
    ask: float,
    ltp: float,
    sl: float,
    max_spread_pct: float = 0.10,
    hard_max_spread_pct: float = 0.20,
    max_spread_sl_ratio: float = 0.10,
) -> Tuple[bool, str]:
    """Validate spread against baseline %, or risk-adjusted (<= ratio of 1R SL) up to hard cap."""
    if not (math.isfinite(bid) and math.isfinite(ask) and math.isfinite(ltp)):
        return False, "INVALID_DEPTH (non-finite quote)"
    if bid <= 0 or ask <= 0 or ask < bid or ltp <= 0:
        return False, f"INVALID_DEPTH (bid={bid}, ask={ask}, ltp={ltp})"

    spread = ask - bid
    spread_pct = (spread / ltp) * 100.0
    if spread_pct <= max_spread_pct:
        return True, "OK"

    sl_dist = abs(ltp - sl)
    hard_cap = max(max_spread_pct, hard_max_spread_pct)
    if (
        max_spread_sl_ratio > 0
        and spread_pct <= hard_cap
        and sl_dist > 0
        and (spread / sl_dist) <= max_spread_sl_ratio
    ):
        return True, "OK"

    if spread_pct > hard_cap:
        return False, f"WIDE_SPREAD ({spread_pct:.3f}% > {hard_cap:.3f}%)"
    spread_r_pct = (spread / sl_dist) * 100.0 if sl_dist > 0 else 0.0
    return False, f"WIDE_SPREAD ({spread_pct:.3f}% > {max_spread_pct:.3f}%, {spread_r_pct:.1f}% of SL)"


def _depth_fill(
    levels: Any,
    quantity: int,
    *,
    best: float,
    opposite: float,
    buying: bool,
    spread_ok: Callable[[float, float], Tuple[bool, str]],
) -> Tuple[int, Optional[float]]:
    """Return the usable quantity and worst price needed to fill it."""
    filled = 0
    worst = None
    if not isinstance(levels, list):
        return filled, worst
    for level in levels:
        if not isinstance(level, dict):
            break
        size = level.get("quantity")
        price = level.get("price")
        if (
            type(size) is not int or size <= 0
            or type(price) not in (float, int) or not math.isfinite(price)
            or (worst is None and not math.isclose(price, best, rel_tol=0.0, abs_tol=1e-8))
            or (worst is not None and (price <= worst if buying else price >= worst))
        ):
            break
        bid, ask = (opposite, price) if buying else (price, opposite)
        if not spread_ok(bid, ask)[0]:
            break
        filled += size
        worst = float(price)
        if filled >= quantity:
            break
    return filled, worst


def prepare_entry_quote(
    row: WatchRow,
    quote: Dict[str, Any],
    *,
    max_spread_pct: float,
    hard_max_spread_pct: float,
    max_spread_sl_ratio: float,
) -> Tuple[Dict[str, Any], str]:
    """Qualify both sides of the book and price the order at its worst acceptable level."""
    if not quote:
        return {}, "MISSING_QUOTE"
    bid = float(quote.get("bid") or 0.0)
    ask = float(quote.get("ask") or 0.0)
    ltp = float(quote.get("price") or 0.0)
    quantity = row.lot_size * row.lots
    is_long = row.side.upper() in ("LONG", "BUY")

    def spread_ok(check_bid: float, check_ask: float) -> Tuple[bool, str]:
        # Walking either side consumes the same spread budget as an entry at the touch.
        return _check_spread_ok(
            check_bid, check_ask, ltp, row.sl,
            max_spread_pct, hard_max_spread_pct, max_spread_sl_ratio,
        )

    passed, reason = spread_ok(bid, ask)
    buy_qty = sell_qty = 0
    entry_limit = None
    if passed:
        depth = quote.get("depth")
        if not isinstance(depth, dict):
            reason = "MISSING_OR_INVALID_DEPTH"
        else:
            buy_qty, buy_limit = _depth_fill(
                depth.get("sell"), quantity, best=ask, opposite=bid, buying=True, spread_ok=spread_ok,
            )
            sell_qty, sell_limit = _depth_fill(
                depth.get("buy"), quantity, best=bid, opposite=ask, buying=False, spread_ok=spread_ok,
            )
            entry_qty, exit_qty = (buy_qty, sell_qty) if is_long else (sell_qty, buy_qty)
            if entry_qty == 0 or exit_qty == 0:
                reason = "MISSING_OR_INVALID_DEPTH"
            elif entry_qty < quantity:
                reason = "INSUFFICIENT_ENTRY_DEPTH"
            elif exit_qty < quantity:
                reason = "INSUFFICIENT_EXIT_DEPTH"
            else:
                entry_limit = buy_limit if is_long else sell_limit

    log.info(
        "[STOCKFUT DEPTH] %s %s timestamp=%s result=%s required_qty=%d "
        "bid=%s bid_qty=%s ask=%s ask_qty=%s eligible_sell_qty=%d eligible_buy_qty=%d entry_limit=%s "
        "spread_pct=%s hard_spread_pct=%s spread_sl_ratio=%s",
        row.tradingsymbol, row.side, quote.get("timestamp"), reason, quantity,
        bid, quote.get("bid_qty"), ask, quote.get("ask_qty"), sell_qty, buy_qty, entry_limit,
        max_spread_pct, hard_max_spread_pct, max_spread_sl_ratio,
    )
    if entry_limit is None:
        return {}, reason
    return {**quote, "entry_limit_price": entry_limit}, "OK"


def _check_hygiene_and_regime(
    row: WatchRow,
    ban_list: Optional[Set[str]] = None,
    events_dict: Optional[Dict[str, List[str]]] = None,
    current_regime: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
    mwpl_dict: Optional[Dict[str, float]] = None,
    mwpl_max: float = 80.0,
    asof: Optional[Any] = None,
    min_sessions_near: int = 1,
) -> Optional[str]:
    """Check ban list, events blackout, MWPL, near-expiry, and Bias x Regime permission."""
    sym_upper = row.symbol.upper()
    if ban_list and sym_upper in ban_list:
        return "IN_BAN_LIST"
    if events_dict and events_dict.get(sym_upper):
        return "EVENT_BLACKOUT"
    if mwpl_dict and float(mwpl_dict.get(sym_upper, 0.0) or 0.0) >= mwpl_max:
        return f"HIGH_MWPL ({mwpl_dict[sym_upper]:.1f}% >= {mwpl_max:.1f}%)"
    if asof is not None and row.expiry:
        from src.stockfut.universe import count_trading_sessions, parse_date
        try:
            sess = count_trading_sessions(asof, parse_date(row.expiry))
            if sess < min_sessions_near:
                return f"NEAR_EXPIRY ({sess} < {min_sessions_near})"
        except (ValueError, TypeError):
            return "INVALID_EXPIRY"
    elif asof is not None:
        return "INVALID_EXPIRY"
    if current_regime:
        config = cfg or load_stockfut_config()
        side_upper = row.side.upper()
        reg = current_regime.upper()
        perm = matrix_permission(row.bias, reg, cfg=config)
        score = row.score
        scan_regime = row.regime.upper()
        if scan_regime != reg:
            score += _regime_fit_points(row.bias, reg, config) - _regime_fit_points(row.bias, scan_regime, config)
        if not perm or perm[0] != side_upper or score < perm[1]:
            return f"REGIME_FLIPPED ({row.bias}x{reg})"
    return None


def estimated_trade_cost(row: WatchRow, entry: float, exit_price: float) -> float:
    from src.engine.accounting import calculate_transaction_costs

    return float(calculate_transaction_costs(
        option_type="FUT", side=row.side, entry_underlying=entry, exit_underlying=exit_price,
        entry_premium=0.0, exit_premium=0.0, lot_size=row.lot_size, lots=row.lots, symbol=row.symbol,
    ))


def _check_live_rr(row: WatchRow, ltp: float, min_r_multiple: float) -> Optional[str]:
    """Validate reward-to-risk net of estimated round-trip charges."""
    if min_r_multiple <= 0:
        return None
    is_long = row.side.upper() in ("LONG", "BUY")
    sl_dist = (ltp - row.sl) if is_long else (row.sl - ltp)
    if sl_dist <= 0:
        return f"SL_BREACHED_AT_OPEN ({ltp:.2f})"
    quantity = row.lot_size * row.lots
    reward = ((row.t1 - ltp) if is_long else (ltp - row.t1)) * quantity
    reward -= estimated_trade_cost(row, ltp, row.t1)
    risk = sl_dist * quantity + estimated_trade_cost(row, ltp, row.sl)
    live_r = reward / risk
    if reward <= 0 or live_r < min_r_multiple:
        return f"REWARD_RISK_INSUFFICIENT ({live_r:.2f}R < {min_r_multiple:.2f}R)"
    return None


def open_check(
    row: WatchRow,
    quote: Dict[str, Any],
    atr: float,
    max_drift_atr: float = 0.3,
    max_spread_pct: float = 0.05,
    hard_max_spread_pct: float = 0.20,
    max_spread_sl_ratio: float = 0.10,
    min_r_multiple: float = 0.0,
    ban_list: Optional[Set[str]] = None,
    events_dict: Optional[Dict[str, List[str]]] = None,
    current_regime: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
    require_depth: bool = False,
    mwpl_dict: Optional[Dict[str, float]] = None,
    mwpl_max: float = 80.0,
    asof: Optional[Any] = None,
    min_sessions_near: int = 1,
) -> Tuple[bool, str]:
    """
    09:30 Morning Gate Check.
    - Ban list, event blackout, and Bias x Regime matrix permission.
    - SL unbreached at live price, drift within ATR limit, live R:R >= min_r_multiple.
    - Risk-adjusted bid-ask spread within limit.
    """
    if not quote:
        return False, "MISSING_QUOTE"

    ltp = float(quote.get("price") or 0.0)
    raw_bid = quote.get("bid")
    raw_ask = quote.get("ask")
    bid = float(raw_bid) if raw_bid is not None else 0.0
    ask = float(raw_ask) if raw_ask is not None else 0.0

    if ltp <= 0:
        return False, "INVALID_LTP"
    if require_depth:
        quote, reason = prepare_entry_quote(
            row, quote, max_spread_pct=max_spread_pct,
            hard_max_spread_pct=hard_max_spread_pct, max_spread_sl_ratio=max_spread_sl_ratio,
        )
        if not quote:
            return False, reason

    hygiene_err = _check_hygiene_and_regime(
        row,
        ban_list=ban_list,
        events_dict=events_dict,
        current_regime=current_regime,
        cfg=cfg,
        mwpl_dict=mwpl_dict,
        mwpl_max=mwpl_max,
        asof=asof,
        min_sessions_near=min_sessions_near,
    )
    if hygiene_err:
        return False, hygiene_err

    # 1. SL breach check (checked first so a gap breaching SL is flagged as SL breach, not general drift)
    if row.side == "LONG" and ltp <= row.sl:
        return False, f"SL_BREACHED_AT_OPEN ({ltp:.2f} <= {row.sl:.2f})"
    elif row.side == "SHORT" and ltp >= row.sl:
        return False, f"SL_BREACHED_AT_OPEN ({ltp:.2f} >= {row.sl:.2f})"

    # 2. Price drift check
    executable = float(quote.get("entry_limit_price") or (ask if row.side.upper() in ("LONG", "BUY") else bid) or ltp)
    drift = abs(ltp - row.planned_entry)
    if "entry_limit_price" in quote:
        drift = max(drift, abs(executable - row.planned_entry))
    if drift > max_drift_atr * atr:
        return False, f"PRICE_DRIFT_EXCEEDED ({drift:.2f} > {max_drift_atr * atr:.2f})"

    # 3. Live Reward-to-Risk check
    rr_err = _check_live_rr(
        row, ltp=executable,
        min_r_multiple=min_r_multiple,
    )
    if rr_err:
        return False, rr_err

    # 4. Spread check
    return _check_spread_ok(
        bid=bid,
        ask=ask,
        ltp=ltp,
        sl=row.sl,
        max_spread_pct=max_spread_pct,
        hard_max_spread_pct=hard_max_spread_pct,
        max_spread_sl_ratio=max_spread_sl_ratio,
    )


def midday_recheck(
    row: WatchRow,
    quote: Dict[str, Any],
    atr: float,
    max_spread_pct: float = 0.10,
    min_r_multiple: float = 1.25,
    min_sl_atr: float = 0.4,
    ban_list: Optional[Set[str]] = None,
    events_dict: Optional[Dict[str, List[str]]] = None,
    current_regime: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
    hard_max_spread_pct: float = 0.20,
    max_spread_sl_ratio: float = 0.10,
    require_depth: bool = False,
    mwpl_dict: Optional[Dict[str, float]] = None,
    mwpl_max: float = 80.0,
    asof: Optional[Any] = None,
    min_sessions_near: int = 1,
) -> Tuple[bool, str]:
    """
    12:20 Midday RETRY gate check:
    - Re-checks ban list, event blackout, and Bias x Regime matrix permission.
    - Checks intraday high/low (`quote["ohlc"]`) to ensure SL was never touched.
    - Enforces minimum remaining SL cushion (`min_sl_atr * atr`) to avoid falling knives.
    - Enforces live reward-to-risk (`(T1 - LTP) / (LTP - SL) >= min_r_multiple`) to avoid chasing.
    - Checks live bid-ask spread.
    """
    if not quote:
        return False, "MISSING_QUOTE"

    ltp = float(quote.get("price") or 0.0)
    if ltp <= 0:
        return False, "INVALID_LTP"
    if require_depth:
        quote, reason = prepare_entry_quote(
            row, quote, max_spread_pct=max_spread_pct,
            hard_max_spread_pct=hard_max_spread_pct, max_spread_sl_ratio=max_spread_sl_ratio,
        )
        if not quote:
            return False, reason

    hygiene_err = _check_hygiene_and_regime(
        row,
        ban_list=ban_list,
        events_dict=events_dict,
        current_regime=current_regime,
        cfg=cfg,
        mwpl_dict=mwpl_dict,
        mwpl_max=mwpl_max,
        asof=asof,
        min_sessions_near=min_sessions_near,
    )
    if hygiene_err:
        return False, hygiene_err

    side_upper = row.side.upper()
    is_long = side_upper in ("LONG", "BUY")

    ohlc = quote.get("ohlc") or {}
    day_low = float(ohlc.get("low") or ltp)
    day_high = float(ohlc.get("high") or ltp)

    # 1. Intraday SL touch check (not just LTP)
    if is_long and (ltp <= row.sl or day_low <= row.sl):
        return False, f"SL_TOUCHED_INTRADAY (low={day_low:.2f} <= sl={row.sl:.2f})"
    if not is_long and (ltp >= row.sl or day_high >= row.sl):
        return False, f"SL_TOUCHED_INTRADAY (high={day_high:.2f} >= sl={row.sl:.2f})"

    # 2. Remaining SL cushion check
    sl_dist = (ltp - row.sl) if is_long else (row.sl - ltp)
    if sl_dist <= 0:
        return False, "SL_TOUCHED_INTRADAY"
    if atr > 0 and sl_dist < min_sl_atr * atr:
        return False, f"TOO_CLOSE_TO_SL ({sl_dist:.2f} < {min_sl_atr * atr:.2f})"

    # 3. Live Reward-to-Risk check against original SL and T1
    executable = float(quote.get("entry_limit_price") or quote.get("ask" if is_long else "bid") or ltp)
    rr_err = _check_live_rr(row, ltp=executable, min_r_multiple=min_r_multiple)
    if rr_err:
        return False, rr_err

    # 4. Spread check
    raw_bid = quote.get("bid")
    raw_ask = quote.get("ask")
    bid = float(raw_bid) if raw_bid is not None else 0.0
    ask = float(raw_ask) if raw_ask is not None else 0.0
    return _check_spread_ok(
        bid=bid,
        ask=ask,
        ltp=ltp,
        sl=row.sl,
        max_spread_pct=max_spread_pct,
        hard_max_spread_pct=hard_max_spread_pct,
        max_spread_sl_ratio=max_spread_sl_ratio,
    )


def build_watchlist(
    universe: List[Contract],
    features_map: Dict[str, Dict[str, Any]],
    zones_map: Dict[str, List[Zone]],
    regime: str,
    asof_date: str,
    asof_time: str = "19:30:00",
    cfg: Optional[Dict[str, Any]] = None,
    capital: float = 10000000.0,
    daily_candles_map: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    live_basis_map: Optional[Dict[str, float]] = None,
    exclude_symbols: Optional[Set[str]] = None,
    persist: bool = True,
    drop_reasons: Optional[Dict[str, str]] = None,
) -> List[WatchRow]:
    """
    Build the EOD ARMED watchlist (max 20 names, sorted by score descending).
    Freezes scan snapshot for each candidate (skipped when persist=False).
    """
    config = cfg or load_stockfut_config()
    budget_pct = get_stockfut_risk_budget_fraction(config) * 100.0
    target_r_ratio = float(config.get("target_r_ratio", 1.4))
    min_sl_atr = float(config.get("sl_atr_min", 0.55))
    max_sl_atr = float(config.get("sl_atr_max", 2.0))
    legacy_zone_buffer = config.get("opposing_zone_atr_buffer")
    max_risk_mult = float(config.get("max_risk_multiplier", 1.25))
    excluded = {s.upper() for s in (exclude_symbols or set())}

    candidates: List[WatchRow] = []

    for contract in universe:
        sym = contract.symbol
        sym_u = sym.upper()
        if sym_u in excluded:
            if drop_reasons is not None:
                drop_reasons[sym_u] = "EXCLUDED_OPEN_TRADE"
            continue
        feat = features_map.get(sym)
        if not feat:
            if drop_reasons is not None:
                drop_reasons[sym_u] = "MISSING_FEATURES"
            continue

        raw_zones = zones_map.get(sym, [])
        if not raw_zones:
            if drop_reasons is not None:
                drop_reasons[sym_u] = "MISSING_ZONES"
            continue

        # Shift zones by basis to match futures contract
        basis = (live_basis_map or {}).get(sym, 0.0)
        fut_zones = shift_zones(raw_zones, basis=basis)

        # 1. Bias
        b_score = stock_bias(feat)
        b_label = bias_label(b_score)
        if b_label == "NEUTRAL":
            if drop_reasons is not None:
                drop_reasons[sym_u] = f"BIAS_NEUTRAL({b_score})"
            continue

        # 2. Permission and minimum score
        perm = matrix_permission(b_label, regime, cfg=config)
        if not perm:
            if drop_reasons is not None:
                drop_reasons[sym_u] = f"MATRIX_DENIED({b_label}x{regime})"
            continue
        side, min_score = perm

        # 3. Composite score
        score = calculate_setup_score(feat, b_label, regime, cfg=config)
        if score < min_score:
            if drop_reasons is not None:
                drop_reasons[sym_u] = f"SCORE_BELOW_MIN({score}<{min_score})"
            continue

        # 4. Daily reversal check
        daily_bars = (daily_candles_map or {}).get(sym, [])
        atr = float(feat.get("atr14", 0.0))
        oi_20d = str(feat.get("oi_flow_20d", "NONE"))

        rev_kind = is_daily_reversal(side=side, daily=daily_bars, zones=raw_zones, atr=atr, oi_flow_20d=oi_20d)
        if not rev_kind:
            if drop_reasons is not None:
                drop_reasons[sym_u] = "NO_DAILY_REVERSAL"
            continue

        # 5. SL and Target geometry
        entry_price = float(feat.get("close", 0.0)) + basis
        plan = calculate_future_sl_target(
            entry=entry_price,
            side=side,
            zones=fut_zones,
            atr=atr,
            target_r_ratio=target_r_ratio,
            min_sl_atr=min_sl_atr,
            max_sl_atr=max_sl_atr,
            opposing_zone_atr_buffer=float(legacy_zone_buffer) if legacy_zone_buffer is not None else None,
        )
        if not plan:
            if drop_reasons is not None:
                drop_reasons[sym_u] = "GEOMETRY_FAILED"
            if persist:
                log_stockfut_decision(
                    kind="SKIP",
                    symbol=sym,
                    payload={"reason": "GEOMETRY_FAILED", "side": side, "entry": entry_price},
                )
            continue

        # 6. Size to stop risk within the configured lot bounds.
        min_lots = int(config.get("min_lots", 2))
        max_lots = int(config.get("max_lots", min_lots))
        risk_safe_lots, skip_reason = calculate_future_lots(
            sl_distance=plan["sl_distance"],
            lot_size=contract.lot_size,
            capital=capital,
            budget_pct=budget_pct,
            min_lots=min_lots,
            max_risk_mult=max_risk_mult,
        )
        if skip_reason:
            if drop_reasons is not None:
                drop_reasons[sym_u] = skip_reason
            if persist:
                log_stockfut_decision(
                    kind="SKIP",
                    symbol=sym,
                    payload={"reason": skip_reason, "lots": risk_safe_lots, "sl_dist": plan["sl_distance"]},
                )
            continue
        
        lots = min(max_lots, risk_safe_lots)

        snap_id: Optional[str] = None
        if persist:
            snapshot_payload = {
                "symbol": sym,
                "tradingsymbol": contract.tradingsymbol,
                "side": side,
                "bias": b_label,
                "score": score,
                "plan": plan,
                "features": feat,
                "regime": regime,
                "reversal_kind": rev_kind,
            }
            snap = create_scan_snapshot(
                symbol=sym,
                underlying=entry_price,
                expiry=contract.expiry,
                option_rows=[],
                engine_verdict=b_label,
                engine_confidence=score,
                intel=snapshot_payload,
            )
            snap_id = snap.snapshot_id

        row = WatchRow(
            scan_date=asof_date,
            scan_time=asof_time,
            symbol=sym,
            tradingsymbol=contract.tradingsymbol,
            expiry=contract.expiry,
            side=side,
            bias=b_label,
            score=score,
            planned_entry=round(entry_price, 2),
            sl=plan["sl"],
            t1=plan["t1"],
            t2=plan["t2"],
            lots=lots,
            lot_size=contract.lot_size,
            r_multiple=plan["r_t1"],
            status="ARMED",
            snapshot_id=snap_id,
            atr=round(atr, 2),
            regime=regime,
        )
        candidates.append(row)

    # Sort by score descending and cap at 20
    candidates.sort(key=lambda x: x.score, reverse=True)
    top_watchlist = candidates[:20]
    if drop_reasons is not None:
        for row in candidates[20:]:
            drop_reasons[row.symbol.upper()] = "RANK_CUTOFF"

    # Persist to database
    if persist:
        tokens = {(contract.tradingsymbol, contract.expiry): contract.token for contract in universe}
        for row in top_watchlist:
            try:
                insert_stockfut_watchlist({
                    "scan_date": row.scan_date,
                    "scan_time": row.scan_time,
                    "symbol": row.symbol,
                    "tradingsymbol": row.tradingsymbol,
                    "expiry": row.expiry,
                    "side": row.side,
                    "bias": row.bias,
                    "score": row.score,
                    "planned_entry": row.planned_entry,
                    "sl": row.sl,
                    "t1": row.t1,
                    "t2": row.t2,
                    "lots": row.lots,
                    "lot_size": row.lot_size,
                    "r_multiple": row.r_multiple,
                    "status": row.status,
                    "skip_reason": row.skip_reason,
                    "snapshot_id": row.snapshot_id,
                    "atr": row.atr,
                    "regime": row.regime,
                    "instrument_token": tokens.get((row.tradingsymbol, row.expiry)) or None,
                })
            except Exception as e:
                log.warning("Failed persisting watchlist row for %s: %s", row.symbol, e)

    return top_watchlist
