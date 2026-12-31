"""
Multi-Leg Strategy Engine — core computation for short-options books.

Phase 3 of the multi-leg strategy system. Provides:
  - Leg validation against option chain and strategy constraints
  - Book-level Greeks aggregation
  - Risk profile calculation per strategy type
  - Margin estimation with static SELL multiplier
  - Entry quality scoring for multi-leg books
  - Conflict detection against existing open books
  - Combined execution plan builder

Config source: config/multileg_strategies.py
Greeks engine: src/utils/greeks_calculator.py
"""
from __future__ import annotations

import logging
import math
from typing import Any

from config.multileg_strategies import (
    ALLOWED_SYMBOLS,
    CONFLICTING_STRATEGIES,
    MAX_BOOK_MARGIN,
    MAX_LEGS_PER_BOOK,
    MAX_NET_DELTA,
    MAX_NET_VEGA,
    STRATEGY_CONSTRAINTS,
    STRATEGY_TYPES,
)
from src.utils.greeks_calculator import get_greeks_calculator

try:
    from config.settings import LOT_SIZES
except ImportError:
    LOT_SIZES: dict[str, int] = {}  # pragma: no cover

log = logging.getLogger(__name__)


# ── Leg Validation ────────────────────────────────────────────────

def _normalize_option_chain(chain_or_rows: dict | list | None) -> dict[float, dict]:
    """
    Normalize option chain inputs (dict or list of rows/contracts) into a
    dict keyed by float(strike) -> {"CE": {...}, "PE": {...}}.
    """
    if not chain_or_rows:
        return {}

    normalized: dict[float, dict] = {}

    if isinstance(chain_or_rows, dict):
        for k, v in chain_or_rows.items():
            try:
                s_float = float(k)
            except (ValueError, TypeError):
                continue
            if isinstance(v, dict):
                normalized[s_float] = v

    elif isinstance(chain_or_rows, list):
        for item in chain_or_rows:
            if not isinstance(item, dict):
                continue
            strike = item.get("strike")
            if strike is None:
                continue
            try:
                s_float = float(strike)
            except (ValueError, TypeError):
                continue

            if s_float not in normalized:
                normalized[s_float] = {}

            if "CE" in item and isinstance(item["CE"], dict):
                normalized[s_float]["CE"] = item["CE"]
            if "PE" in item and isinstance(item["PE"], dict):
                normalized[s_float]["PE"] = item["PE"]

            opt_type = (item.get("option_type") or "").upper()
            if opt_type in ("CE", "PE"):
                normalized[s_float][opt_type] = item

    return normalized


def validate_legs(
    strategy_type: str,
    legs: list[dict],
    option_chain: dict | list | None,
    underlying: float,
    symbol: str = "",
) -> tuple[bool, str]:
    """
    Validate proposed legs against strategy constraints and option chain.

    Parameters
    ----------
    strategy_type : str
        One of the keys in STRATEGY_CONSTRAINTS (e.g. "IRON_CONDOR").
    legs : list[dict]
        Each leg must have at least: strike, option_type, side, premium.
    option_chain : dict | list
        Option chain keyed by strike price or list of option rows/contracts.
    underlying : float
        Current underlying spot / futures price.
    symbol : str
        Symbol name (e.g., "NIFTY", "NATURALGAS") for MCX strategy restrictions.

    Returns
    -------
    (is_valid, error_message) — error_message is empty string on success.
    """


    if not legs:
        return False, "No legs provided"

    strat_upper = str(strategy_type or "").upper().strip()
    constraints = STRATEGY_CONSTRAINTS.get(strat_upper)
    if constraints is None:
        return False, f"Unsupported strategy_type '{strategy_type}'"
    min_legs = constraints["min_legs"]
    max_legs = constraints["max_legs"]

    # 2. Leg count check
    if len(legs) < min_legs:
        return False, (
            f"{strat_upper} requires at least {min_legs} legs, got {len(legs)}"
        )
    if len(legs) > max_legs:
        return False, (
            f"{strat_upper} allows at most {max_legs} legs, got {len(legs)}"
        )

    # 3. Check leg side constraints (all_sell check if required)
    all_sell_required = constraints.get("all_sell", False)
    for i, leg in enumerate(legs):
        side = (leg.get("side") or leg.get("action") or "").upper()
        if side not in ("BUY", "SELL"):
            return False, f"Leg {i} has invalid side '{leg.get('side') or leg.get('action')}' — must be BUY or SELL"
        if all_sell_required and side != "SELL":
            return False, f"Leg {i} has side '{side}' — all legs must be SELL for {strat_upper}"

    chain = _normalize_option_chain(option_chain)

    # 4. Each leg must exist in the option chain
    for i, leg in enumerate(legs):
        strike = leg.get("strike")
        opt_type = (leg.get("option_type") or "").upper()
        if strike is None:
            return False, f"Leg {i} missing 'strike'"
        if not opt_type:
            return False, f"Leg {i} missing 'option_type'"

        try:
            s_float = float(strike)
        except (ValueError, TypeError):
            return False, f"Leg {i} strike {strike} invalid"

        strike_chain = chain.get(s_float)
        if strike_chain is None:
            return False, f"Leg {i} strike {strike} not found in option chain"

        opt_data = strike_chain.get(opt_type)
        if opt_data is None:
            return False, f"Leg {i} {opt_type} at strike {strike} not found in option chain"

    # 4b. Liquidity Gate: Bid-Ask Spread (<= 5%) and Empty Order Book Check
    # Prior to firing NG / MCX option orders:
    # 1. Protective wing (BUY leg) must have an active order book (non-zero bid & ask).
    # 2. Bid-ask spread must be <= 5% of reference price to prevent severe slippage.
    is_mcx_sym = any(s in symbol.upper() for s in ("NATURALGAS", "CRUDEOIL", "GOLD", "SILVER", "COPPER"))
    for i, leg in enumerate(legs):
        strike = float(leg.get("strike") or 0.0)
        opt_type = (leg.get("option_type") or "").upper()
        side = (leg.get("side") or leg.get("action") or "").upper()

        strike_chain = chain.get(strike, {})
        opt_data = strike_chain.get(opt_type, {})

        bid = float(opt_data.get("bid") or opt_data.get("best_bid") or opt_data.get("bid_price") or 0.0)
        ask = float(opt_data.get("ask") or opt_data.get("best_ask") or opt_data.get("ask_price") or 0.0)
        ltp = float(opt_data.get("ltp") or leg.get("premium") or leg.get("entry_premium") or 0.0)

        # Fallback to option_chain_snapshots if bid/ask unpopulated in memory row
        if (bid <= 0 or ask <= 0) and strike > 0:
            try:
                from src.models.schema import get_conn
                leg_expiry = str(leg.get("expiry") or "").strip()
                with get_conn(read_only=True) as conn:
                    if leg_expiry:
                        row = conn.execute(
                            "SELECT bid, ask, ltp FROM option_chain_snapshots WHERE symbol=? AND expiry=? AND strike=? AND option_type=? ORDER BY fetched_at DESC LIMIT 1",
                            (symbol, leg_expiry, strike, opt_type),
                        ).fetchone()
                    else:
                        row = conn.execute(
                            "SELECT bid, ask, ltp FROM option_chain_snapshots WHERE symbol=? AND strike=? AND option_type=? ORDER BY fetched_at DESC LIMIT 1",
                            (symbol, strike, opt_type),
                        ).fetchone()
                    if row:
                        bid = float(row["bid"] or bid)
                        ask = float(row["ask"] or ask)
                        ltp = float(row["ltp"] or ltp)
            except Exception:
                pass

        # Check protective wing (BUY leg) for empty order book
        if side == "BUY" and is_mcx_sym:
            if bid <= 0 or ask <= 0:
                log.error(
                    "[liquidity_gate] %s: REJECTED_EMPTY_ORDER_BOOK for protective wing %s %.1f %s (Bid: %.2f, Ask: %.2f). Aborting to prevent unhedged short leg.",
                    symbol, side, strike, opt_type, bid, ask,
                )
                return False, (
                    f"REJECTED_EMPTY_ORDER_BOOK: Protective wing {symbol} {strike:.1f} {opt_type} has empty order book "
                    f"(Bid: {bid:.2f}, Ask: {ask:.2f}). Aborted to prevent unhedged short exposure."
                )

        # Check bid-ask spread (<= 5%) for all legs on MCX / Natural Gas
        if is_mcx_sym:
            if bid > 0 and ask > 0:
                ref_px = ltp if ltp > 0 else ((bid + ask) / 2.0)
                if ref_px > 0:
                    spread_pct = (ask - bid) / ref_px
                    if spread_pct > 0.05:
                        log.error(
                            "[liquidity_gate] %s: REJECTED_ILLIQUID_WING for leg %s %.1f %s — spread %.1f%% exceeds 5.0%% limit (Bid: %.2f, Ask: %.2f, Ref: %.2f).",
                            symbol, side, strike, opt_type, spread_pct * 100, bid, ask, ref_px,
                        )
                        return False, (
                            f"REJECTED_ILLIQUID_WING: {symbol} leg {strike:.1f} {opt_type} bid-ask spread "
                            f"{spread_pct*100:.1f}% exceeds 5.0% threshold (Bid: {bid:.2f}, Ask: {ask:.2f}, Ref: {ref_px:.2f})."
                        )
            elif side == "SELL" and (bid <= 0 and ask <= 0):
                return False, (
                    f"REJECTED_EMPTY_ORDER_BOOK: {symbol} short leg {strike:.1f} {opt_type} has no bid/ask quotes."
                )

    # 5. Premium sanity check
    for i, leg in enumerate(legs):
        premium = leg.get("premium", 0)
        if premium <= 0:
            return False, f"Leg {i} premium {premium} must be > 0"
        if premium > underlying * 0.5:
            return False, (
                f"Leg {i} premium {premium:.2f} exceeds 50% of underlying ({underlying:.2f})"
            )

    # 6. Defined-risk wing width, leg composition, credit-to-width, and insurance cost validation
    if strat_upper in ("IRON_CONDOR", "BEAR_CALL_SPREAD", "BULL_PUT_SPREAD", "JADE_LIZARD"):
        from config.multileg_strategies import (
            MIN_WING_WIDTH_PCT,
            MIN_WING_WIDTH_POINTS,
            get_max_hedge_cost_ratio,
        )

        sym_key = symbol.upper().split()[0] if symbol else "DEFAULT"
        min_width_pts = MIN_WING_WIDTH_POINTS.get(sym_key, MIN_WING_WIDTH_POINTS.get("DEFAULT", 50.0))
        min_width_pct = MIN_WING_WIDTH_PCT.get(sym_key, MIN_WING_WIDTH_PCT.get("DEFAULT", 0.005))
        effective_min_width = max(min_width_pts, underlying * min_width_pct) if underlying > 0 else min_width_pts

        ce_sell = [float(l["strike"]) for l in legs if (l.get("option_type") or "").upper() == "CE" and (l.get("side") or l.get("action") or "").upper() == "SELL"]
        ce_buy = [float(l["strike"]) for l in legs if (l.get("option_type") or "").upper() == "CE" and (l.get("side") or l.get("action") or "").upper() == "BUY"]
        pe_sell = [float(l["strike"]) for l in legs if (l.get("option_type") or "").upper() == "PE" and (l.get("side") or l.get("action") or "").upper() == "SELL"]
        pe_buy = [float(l["strike"]) for l in legs if (l.get("option_type") or "").upper() == "PE" and (l.get("side") or l.get("action") or "").upper() == "BUY"]

        # Structural leg-composition check (prevents naked strangles masquerading as spreads)
        if strat_upper == "BULL_PUT_SPREAD" and (not pe_sell or not pe_buy or ce_sell or ce_buy):
            return False, "BULL_PUT_SPREAD requires at least one SELL PE and one BUY PE (and no CE legs)"
        if strat_upper == "BEAR_CALL_SPREAD" and (not ce_sell or not ce_buy or pe_sell or pe_buy):
            return False, "BEAR_CALL_SPREAD requires at least one SELL CE and one BUY CE (and no PE legs)"
        if strat_upper == "JADE_LIZARD" and (not pe_sell or not ce_sell or not ce_buy or pe_buy):
            return False, "JADE_LIZARD requires SELL PE, SELL CE, and BUY CE legs (and no BUY PE)"
        if strat_upper == "IRON_CONDOR" and symbol and (not ce_sell or not ce_buy or not pe_sell or not pe_buy):
            return False, "IRON_CONDOR requires SELL/BUY legs on both CE and PE sides"

        # Check call wing width
        if ce_sell and ce_buy:
            call_width = max(ce_buy) - min(ce_sell)
            if call_width < effective_min_width:
                return False, (
                    f"Call wing width {call_width:.0f} pts is too narrow for {symbol} "
                    f"(minimum required: {effective_min_width:.0f} pts). Buy wing is too close to sell leg."
                )

        # Check put wing width
        if pe_sell and pe_buy:
            put_width = max(pe_sell) - min(pe_buy)
            if put_width < effective_min_width:
                return False, (
                    f"Put wing width {put_width:.0f} pts is too narrow for {symbol} "
                    f"(minimum required: {effective_min_width:.0f} pts). Buy wing is too close to sell leg."
                )

        # Check hedge cost drag & minimum credit-to-width ratio
        gross_credit = sum(float(l.get("premium") or 0.0) for l in legs if (l.get("side") or l.get("action") or "").upper() == "SELL")
        hedge_debit = sum(float(l.get("premium") or 0.0) for l in legs if (l.get("side") or l.get("action") or "").upper() == "BUY")
        if gross_credit > 0 and hedge_debit > 0:
            hedge_ratio = hedge_debit / gross_credit
            max_hedge_ratio = get_max_hedge_cost_ratio(sym_key)
            net_credit = gross_credit - hedge_debit
            wing_widths = []
            if ce_sell and ce_buy:
                wing_widths.append(max(ce_buy) - min(ce_sell))
            if pe_sell and pe_buy:
                wing_widths.append(max(pe_sell) - min(pe_buy))
            min_width = min(wing_widths) if wing_widths else 0.0
            credit_width_ratio = (net_credit / min_width) if min_width > 0 else 0.0

            if strat_upper in ("IRON_CONDOR", "BEAR_CALL_SPREAD", "BULL_PUT_SPREAD") and min_width > 0:
                try:
                    from config.decision_matrix_loader import load_decision_matrix, get_matrix_mode
                    dm_cfg = load_decision_matrix()
                    if get_matrix_mode(dm_cfg, symbol=sym_key) == "enforce":
                        reject_below = float(dm_cfg.get("credit_rules", {}).get("reject_below_ratio", 0.22))
                        if credit_width_ratio < reject_below:
                            return False, (
                                f"Credit ratio {credit_width_ratio*100:.1f}% below minimum "
                                f"{reject_below*100:.0f}% of wing width ({min_width:.0f} pts)."
                            )
                except Exception:
                    pass

            if sym_key == "NATURALGAS":
                if credit_width_ratio >= 0.35:
                    max_hedge_ratio = max(max_hedge_ratio, 0.60)
            else:
                if credit_width_ratio >= 0.35:
                    max_hedge_ratio = max(max_hedge_ratio, 0.70)
                elif credit_width_ratio >= 0.25:
                    max_hedge_ratio = max(max_hedge_ratio, 0.65)

            if hedge_ratio > max_hedge_ratio:
                return False, (
                    f"Insurance drag too high: Hedge wings cost ₹{hedge_debit:.2f} ({hedge_ratio*100:.1f}% of gross credit ₹{gross_credit:.2f}), "
                    f"exceeding max {max_hedge_ratio*100:.0f}%. Move buy wings further OTM for viable profit."
                )

    return True, ""


# ── Book Greeks ───────────────────────────────────────────────────

def compute_book_greeks(
    legs: list[dict],
    option_chain: dict,
    underlying: float,
    expiry: str,
) -> dict:
    """
    Compute aggregated Greeks for the entire book.

    SELL legs have their deltas negated (selling a call has negative
    contribution to net delta, selling a put has positive, but since
    the calculator returns +delta for calls and -delta for puts, we
    negate all to get the position delta).

    Returns
    -------
    dict with keys: net_delta, net_theta, net_vega, per_leg_greeks.
    """
    calc = get_greeks_calculator()
    norm_chain = _normalize_option_chain(option_chain)
    raw_weights = [float(l.get("lots") or l.get("ratio") or 1.0) for l in legs if float(l.get("lots") or l.get("ratio") or 1.0) > 0]
    min_weight = min(raw_weights) if raw_weights else 1.0
    per_leg: list[dict] = []
    net_delta = 0.0
    net_theta = 0.0
    net_vega = 0.0

    for leg in legs:
        strike = float(leg["strike"])
        opt_type = leg.get("option_type", "").upper()
        premium = float(leg.get("premium") or leg.get("entry_premium") or 0)
        chain_iv = norm_chain.get(strike, {}).get(opt_type, {}).get("iv") if norm_chain else None
        leg_iv = leg.get("iv") or chain_iv

        greeks = calc.calculate_greeks(
            underlying_price=underlying,
            strike_price=strike,
            option_price=premium,
            expiry_date=expiry,
            option_type=opt_type,
            iv=float(leg_iv) if leg_iv and float(leg_iv) > 0 else None,
        )

        side = (leg.get("side") or leg.get("action") or "SELL").upper()
        raw_w = float(leg.get("lots") or leg.get("ratio") or 1.0)
        ratio_w = (raw_w / min_weight) if min_weight > 0 else 1.0
        if side == "BUY":
            leg_delta = greeks["delta"] * ratio_w
            leg_theta = -abs(greeks["theta"]) * ratio_w
            leg_vega = greeks["vega"] * ratio_w
        else:
            # SELL legs: negate delta (short position), theta is earned (+)
            leg_delta = -greeks["delta"] * ratio_w   # short delta
            leg_theta = abs(greeks["theta"]) * ratio_w # theta earned (+)
            leg_vega = -greeks["vega"] * ratio_w     # short vega

        net_delta += leg_delta
        net_theta += leg_theta
        net_vega += leg_vega

        per_leg.append({
            "strike": float(strike),
            "type": opt_type,
            "delta": float(round(leg_delta, 4)),
            "theta": float(round(leg_theta, 4)),
            "vega": float(round(leg_vega, 4)),
        })

    return {
        "net_delta": float(round(net_delta, 4)),
        "net_theta": float(round(net_theta, 4)),
        "net_vega": float(round(net_vega, 4)),
        "per_leg_greeks": per_leg,
    }


# ── Risk Profile ──────────────────────────────────────────────────

def compute_book_risk_profile(
    strategy_type: str,
    legs: list[dict],
    net_premium: float,
    underlying: float,
    stop_loss_pct: float = 1.5,
) -> dict:
    """
    Compute max profit, max loss, planned max loss, and breakevens for a multi-leg book.

    Breakevens are derived from the short strikes (the strikes we are
    selling).  For credit books the upper breakeven is short CE strike + net premium;
    the lower is short PE strike - net premium.

    Note: max_loss represents theoretical/tail crash risk (used for SPAN margin classification).
    planned_max_loss represents operational risk governed by the strategy's mechanical stop loss.

    Returns
    -------
    dict with max_profit, max_loss, planned_max_loss, breakeven_upper, breakeven_lower.
    """
    # Separate PE and CE legs by option type
    pe_legs = [l for l in legs if (l.get("option_type") or "").upper() == "PE"]
    ce_legs = [l for l in legs if (l.get("option_type") or "").upper() == "CE"]

    # Find the short strikes (legs with side=SELL)
    short_pe_strike = max((float(l["strike"]) for l in pe_legs if (l.get("side") or l.get("action") or "SELL").upper() == "SELL"), default=0)
    short_ce_strike = min((float(l["strike"]) for l in ce_legs if (l.get("side") or l.get("action") or "SELL").upper() == "SELL"), default=0)

    def _side_unbalanced(side_legs: list[dict]) -> bool:
        sell_qty = sum(float(l.get("lots") or l.get("ratio") or 1.0) for l in side_legs if (l.get("side") or l.get("action") or "SELL").upper() == "SELL")
        buy_qty = sum(float(l.get("lots") or l.get("ratio") or 1.0) for l in side_legs if (l.get("side") or l.get("action") or "SELL").upper() == "BUY")
        return sell_qty > buy_qty

    max_profit = max(0.0, net_premium)
    max_loss = 0.0
    planned_max_loss = 0.0
    breakeven_upper = None
    breakeven_lower = None

    sl_mult = min(max(float(stop_loss_pct or 1.5), 0.5), 3.0)

    if strategy_type == "IRON_CONDOR":
        # For iron condor: max loss = wider spread width - net premium
        # Worst case is the side that gets breached (max of PE spread vs CE spread)
        pe_strikes = sorted(float(l["strike"]) for l in pe_legs)
        ce_strikes = sorted(float(l["strike"]) for l in ce_legs)
        pe_width = (pe_strikes[-1] - pe_strikes[0]) if len(pe_strikes) > 1 else 0
        ce_width = (ce_strikes[-1] - ce_strikes[0]) if len(ce_strikes) > 1 else 0
        if (pe_legs and _side_unbalanced(pe_legs)) or (ce_legs and _side_unbalanced(ce_legs)):
            max_loss = underlying * 0.5
        else:
            spread_width = max(pe_width, ce_width)
            max_loss = max(0.0, spread_width - net_premium)
        planned_max_loss = min(max_loss, net_premium * sl_mult) if max_loss > 0 else (net_premium * sl_mult)
        breakeven_upper = short_ce_strike + net_premium if short_ce_strike else None
        breakeven_lower = short_pe_strike - net_premium if short_pe_strike else None

    elif strategy_type == "SHORT_STRANGLE":
        max_loss = underlying * 0.5  # practical cap (unlimited in theory) for SPAN margin / tail risk
        planned_max_loss = net_premium * sl_mult  # planned operational risk governed by SL
        breakeven_upper = short_ce_strike + net_premium if short_ce_strike else None
        breakeven_lower = short_pe_strike - net_premium if short_pe_strike else None

    elif strategy_type == "SHORT_STRADDLE":
        max_loss = underlying * 0.5
        planned_max_loss = net_premium * sl_mult
        # Straddle: same strike for both; use CE strike as reference
        ref_strike = short_ce_strike or short_pe_strike
        breakeven_upper = ref_strike + net_premium if ref_strike else None
        breakeven_lower = ref_strike - net_premium if ref_strike else None

    elif strategy_type in ("BEAR_CALL_SPREAD", "BULL_PUT_SPREAD"):
        ce_strikes = sorted(float(l["strike"]) for l in ce_legs)
        pe_strikes = sorted(float(l["strike"]) for l in pe_legs)
        if strategy_type == "BEAR_CALL_SPREAD" and len(ce_strikes) >= 2:
            if _side_unbalanced(ce_legs):
                max_loss = underlying * 0.5
            else:
                spread_width = ce_strikes[-1] - ce_strikes[0]
                max_loss = max(0.0, spread_width - net_premium)
            planned_max_loss = min(max_loss, net_premium * sl_mult) if max_loss > 0 else (net_premium * sl_mult)
            short_strike = min(ce_strikes)
            breakeven_upper = short_strike + net_premium
            breakeven_lower = None
        elif strategy_type == "BULL_PUT_SPREAD" and len(pe_strikes) >= 2:
            if _side_unbalanced(pe_legs):
                max_loss = underlying * 0.5
            else:
                spread_width = pe_strikes[-1] - pe_strikes[0]
                max_loss = max(0.0, spread_width - net_premium)
            planned_max_loss = min(max_loss, net_premium * sl_mult) if max_loss > 0 else (net_premium * sl_mult)
            short_strike = max(pe_strikes)
            breakeven_upper = None
            breakeven_lower = short_strike - net_premium
        else:
            max_loss = underlying * 0.5
            planned_max_loss = net_premium * sl_mult

    elif strategy_type == "JADE_LIZARD":
        # Jade Lizard: no upside risk if total credit >= call spread width.
        # PE side unlimited if market drops below short PE strike.
        ce_strikes = sorted(float(l["strike"]) for l in ce_legs)
        call_width = (ce_strikes[-1] - ce_strikes[0]) if len(ce_strikes) >= 2 else 0.0
        max_loss = underlying * 0.5  # practical cap on PE-side risk
        planned_max_loss = net_premium * sl_mult
        if call_width > 0 and net_premium >= call_width:
            breakeven_upper = None
        else:
            breakeven_upper = short_ce_strike + net_premium if short_ce_strike else None
        breakeven_lower = short_pe_strike - net_premium if short_pe_strike else None

    elif strategy_type == "CUSTOM":
        all_strikes = [float(l["strike"]) for l in legs]
        if all_strikes:
            max_distance = max(all_strikes) - min(all_strikes)
            max_loss = max(max_distance, underlying * 0.5)
        else:
            max_loss = underlying * 0.5
        planned_max_loss = net_premium * sl_mult
        breakeven_upper = short_ce_strike + net_premium if short_ce_strike else None
        breakeven_lower = short_pe_strike - net_premium if short_pe_strike else None

    else:
        # Fallback for unknown types
        max_loss = underlying * 0.5
        planned_max_loss = net_premium * sl_mult

    if breakeven_upper is not None and breakeven_lower is not None:
        if breakeven_upper < breakeven_lower:
            breakeven_upper, breakeven_lower = breakeven_lower, breakeven_upper

    return {
        "max_profit": float(round(max(0.0, max_profit), 2)),
        "max_loss": float(round(max(0.0, max_loss), 2)),
        "planned_max_loss": float(round(max(0.0, planned_max_loss), 2)),
        "breakeven_upper": float(round(breakeven_upper, 2)) if breakeven_upper is not None else None,
        "breakeven_lower": float(round(breakeven_lower, 2)) if breakeven_lower is not None else None,
    }


# ── Margin Calculation ────────────────────────────────────────────

def calculate_combined_margin(
    legs: list[dict],
    symbol: str,
    risk_profile: dict | None = None,
    underlying: float = 0.0,
) -> float:
    """
    Estimate combined margin for all legs.

    For hedged/defined-risk structures (where risk_profile defines a valid bounded
    max_loss < underlying * 0.45), margin is approximated via SPAN-like protection:
      margin = max_loss * lot_size * total_lots * 1.25

    For unhedged/naked short legs or fallback, static 12x SELL margin multiplier is used.
    Result is returned UNCLAMPED — the MAX_BOOK_MARGIN cap is enforced by the
    risk gates (paper/live entry + multileg_validator), not by this estimator.
    """
    sym_key = str(symbol or "").upper().strip().split()[0] if symbol else ""
    lot_size = LOT_SIZES.get(sym_key, LOT_SIZES.get(symbol, 1))
    SELL_MARGIN_MULTIPLIER = 12

    # Risk 5 fix: Validate that all legs have uniform lot counts.
    # The capital allocator enforces this upstream, but we add a defensive check
    # here to prevent silent miscalculation if leg data is inconsistent.
    # If lots are non-uniform, the risk profile's max_loss (which assumes 1:1 spread)
    # is fundamentally invalid. Return margin > MAX_BOOK_MARGIN to force rejection.
    lot_counts = [int(leg.get("lots", 1)) for leg in legs]
    if lot_counts and len(set(lot_counts)) > 1:
        log.error(
            "calculate_combined_margin: legs have non-uniform lot counts %s for %s. "
            "Cannot accurately estimate hedged margin. Returning margin above cap to reject trade.",
            lot_counts,
            symbol,
        )
        return float(MAX_BOOK_MARGIN + 1.0)

    # C9 FIX: Notional-based margin for short legs (approx 12% of underlying notional per lot)
    # Long legs do NOT add to margin; they cap risk or provide wings.
    naked_margin = 0.0
    total_lots = 1
    short_legs = [l for l in legs if str(l.get("side") or l.get("action") or "SELL").upper() == "SELL"]
    for leg in legs:
        lots = int(leg.get("lots", 1))
        total_lots = max(total_lots, lots)

    if short_legs:
        ce_short_lots = sum(int(l.get("lots", 1)) for l in short_legs if str(l.get("option_type") or "").upper() == "CE")
        pe_short_lots = sum(int(l.get("lots", 1)) for l in short_legs if str(l.get("option_type") or "").upper() == "PE")
        other_short_lots = sum(int(l.get("lots", 1)) for l in short_legs if str(l.get("option_type") or "").upper() not in ("CE", "PE"))
        eff_short_lots = max(ce_short_lots, pe_short_lots, other_short_lots, total_lots)
        # Two-sided straddle/strangle adds a modest SPAN opposite-side buffer (1.15x)
        two_sided_mult = 1.15 if (ce_short_lots > 0 and pe_short_lots > 0) else 1.0
        base_notional = (float(underlying) * lot_size * 0.12) if underlying > 0 else 50000.0
        naked_margin = base_notional * eff_short_lots * two_sided_mult
    else:
        naked_margin = sum(float(l.get("premium", 0)) * lot_size * int(l.get("lots", 1)) for l in legs)

    # NOTE: the raw estimate is returned UNCLAMPED on purpose — the book-level
    # cap (MAX_BOOK_MARGIN) is enforced by the risk gates that compare
    # `combined_margin > MAX_BOOK_MARGIN` (paper/live entry + validator).
    # Clamping the estimate here previously made those comparisons no-ops for
    # oversized books (a ₹7.6M book reported exactly ₹75L and passed).
    if risk_profile and underlying > 0:
        max_loss = risk_profile.get("max_loss", 0.0)
        if 0.0 < max_loss < (underlying * 0.45):
            hedged_margin = max_loss * lot_size * total_lots * 1.25
            return float(min(hedged_margin, naked_margin))

    return float(naked_margin)


# ── Entry Quality Scoring ─────────────────────────────────────────

def score_entry_quality(
    strategy_type: str,
    legs: list[dict],
    scan_context: dict,
    book_greeks: dict,
    risk_profile: dict,
    *,
    net_premium: float | None = None,
    margin: float | None = None,
    underlying: float | None = None,
    stop_loss_pct: float | None = None,
    **kwargs,
) -> tuple[int, list[str]]:
    """
    Score multi-leg book entry quality 0-100.

    Scoring breakdown:
      +15  High IV environment (good for selling premium)
      +15  Net delta near 0 (market neutral)
      +10  Risk/reward ratio > 0.3
      +10  Premium yield on margin > 2%
      +10  Strategy-regime alignment
      +10  Wide breakeven width (> 3% of underlying)
      -20  Net delta > 0.4 (directional risk)
      -15  Max loss > 5x max profit

    Parameters
    ----------
    strategy_type : str
    legs : list[dict]
    scan_context : dict
        Expected keys: iv_rank (0-100), regime (rangebound/trending),
        underlying, net_premium, margin.
    book_greeks : dict
        From compute_book_greeks().
    risk_profile : dict
        From compute_book_risk_profile().
    net_premium : float, optional
        Explicit net premium for the book. Falls back to scan_context["net_premium"].
    margin : float, optional
        Explicit margin requirement. Falls back to scan_context["margin"].
    underlying : float, optional
        Explicit underlying price. Falls back to scan_context["underlying"].
    stop_loss_pct : float, optional
        Mechanical stop-loss percentage. Falls back to kwargs/scan_context.

    Returns
    -------
    (score, reasons) — score clamped to [0, 100].
    """
    score = 0
    reasons: list[str] = []

    iv_rank = float(scan_context.get("iv_rank") or 0)
    regime = (
        str(scan_context.get("regime") or scan_context.get("market_regime") or kwargs.get("regime") or "")
    ).lower()
    if not regime:
        engine_v = str(scan_context.get("verdict_label") or scan_context.get("verdict") or "").lower()
        if any(w in engine_v for w in ("buildup", "trending", "bullish", "bearish")):
            regime = "trending"
        elif any(w in engine_v for w in ("range", "rangebound", "sideways", "consolidation")):
            regime = "range"
    underlying = float(underlying or scan_context.get("underlying") or 0)
    net_premium = float(net_premium or scan_context.get("net_premium") or 0)
    margin = float(margin or scan_context.get("margin") or 0)

    # Fallback IV estimation if iv_rank is unpopulated
    option_rows = list(scan_context.get("option_rows") or [])
    if iv_rank <= 0 and option_rows and underlying > 0:
        atm_row = min(option_rows, key=lambda r: abs(float(r.get("strike") or 0) - underlying), default={})
        atm_iv = float(atm_row.get("iv") or 0.0)
        raw_sym_fb = str(kwargs.get("symbol") or scan_context.get("symbol") or (legs[0].get("symbol") if legs else "") or "").upper().split()
        sym_fb = raw_sym_fb[0] if raw_sym_fb else ""
        is_mcx_fb = sym_fb in ("NATURALGAS", "CRUDEOIL", "GOLD", "SILVER", "COPPER")
        if atm_iv > 0:
            if is_mcx_fb:
                iv_rank = 65.0 if atm_iv >= 45.0 else (40.0 if atm_iv >= 25.0 else 20.0)
            else:
                iv_rank = 65.0 if atm_iv >= 18.0 else (40.0 if atm_iv >= 12.0 else 20.0)

    net_delta = abs(book_greeks.get("net_delta", 0))
    max_profit = risk_profile.get("max_profit", 0)
    max_loss = risk_profile.get("max_loss", 0)

    # Resolve planned operational loss governed by mechanical stop loss
    raw_sl_pct = stop_loss_pct or scan_context.get("stop_loss_pct") or kwargs.get("stop_loss_pct") or 1.5
    try:
        stop_loss_pct = float(raw_sl_pct)
    except (ValueError, TypeError):
        stop_loss_pct = 1.5
    stop_loss_pct = min(max(stop_loss_pct, 0.5), 3.0)

    is_undefined_risk = strategy_type in ("SHORT_STRANGLE", "SHORT_STRADDLE", "CUSTOM")

    planned_loss = float(risk_profile.get("planned_max_loss") or 0.0)
    if planned_loss <= 0.0:
        planned_loss = (net_premium * stop_loss_pct) if is_undefined_risk else (
            min(max_loss, net_premium * stop_loss_pct) if max_loss > 0 else (net_premium * stop_loss_pct)
        )

    # ── Positives ──────────────────────────────────────────────────

    # 1. IV rank — high IV provides fat premium; moderate/low IV in calm markets provides safe decay
    if iv_rank >= 60:
        score += 15
        reasons.append(f"High IV rank {iv_rank:.0f} — good premium environment")
    elif iv_rank >= 30:
        score += 10
        reasons.append(f"Moderate IV rank {iv_rank:.0f} — balanced decay")
    elif iv_rank >= 10 and (regime or "").lower() in ("range", "rangebound", "sideways"):
        score += 8
        reasons.append(f"Calm/range regime ({iv_rank:.0f} IV rank) — safe theta decay")
    elif iv_rank >= 10 and (regime or "").lower() in ("trending", "trending_up", "trending_down"):
        score += 8
        reasons.append(f"Trending regime ({iv_rank:.0f} IV rank) — low-vol directional trend")

    # Structural safety: defined-risk structures have mathematically capped max loss
    if not is_undefined_risk:
        score += 10
        reasons.append("Defined-risk structure (capped max loss)")

    # 2. Net delta near 0 — market neutral is ideal for non-directional
    if net_delta <= 0.15:
        score += 15
        reasons.append(f"Delta neutral ({book_greeks.get('net_delta', 0):+.2f})")
    elif net_delta <= 0.30:
        score += 8
        reasons.append(f"Near-delta-neutral ({book_greeks.get('net_delta', 0):+.2f})")

    # 3. Risk/reward ratio — evaluate against planned operational risk (not 50% catastrophic tail crash)
    eval_risk = planned_loss if planned_loss > 0 else max_loss
    if eval_risk > 0 and max_profit > 0:
        rr = max_profit / eval_risk
        if rr >= 0.5:
            score += 10
            reasons.append(f"Strong planned R:R {rr:.2f}")
        elif rr >= 0.25:
            score += 5
            reasons.append(f"Moderate planned R:R {rr:.2f}")
        elif rr > 0.15:
            score += 3
            reasons.append(f"Acceptable planned R:R {rr:.2f}")

    # 4. Premium yield on margin (convert per-share points to total contract INR)
    if margin > 0 and net_premium > 0:
        from config.settings import LOT_SIZES
        raw_sym = str(kwargs.get("symbol") or scan_context.get("symbol") or (legs[0].get("symbol") if legs else "") or "").upper().split()
        sym_key = raw_sym[0] if raw_sym else ""
        lot_size = LOT_SIZES.get(sym_key, 1)
        total_lots = max((int(l.get("lots") or 1) for l in legs), default=1)
        total_premium_inr = net_premium * lot_size * total_lots
        yield_pct = (total_premium_inr / margin) * 100
        if yield_pct > 2.0:
            score += 10
            reasons.append(f"Good yield {yield_pct:.1f}% on margin")
        elif yield_pct > 1.0:
            score += 5
            reasons.append(f"Moderate yield {yield_pct:.1f}% on margin")

    # 5. Strategy-regime alignment
    rangebound_types = {"IRON_CONDOR", "SHORT_STRANGLE", "SHORT_STRADDLE", "JADE_LIZARD"}
    directional_types = {"BEAR_CALL_SPREAD", "BULL_PUT_SPREAD"}
    regime_lower = (regime or "").lower()
    if regime_lower in ("range", "rangebound", "sideways") and strategy_type in rangebound_types:
        score += 15
        reasons.append(f"{strategy_type} suits calm/rangebound regime")
    elif regime_lower in ("trending", "trending_up", "trending_down") and strategy_type in directional_types:
        score += 10
        reasons.append(f"{strategy_type} suits trending regime")
    elif regime:
        score += 3
        reasons.append(f"Neutral regime alignment ({regime})")

    # 6. Breakeven width / cushion (C14 FIX: tolerantly handle None on directional spreads)
    bu = float(risk_profile.get("breakeven_upper") or 0.0)
    bl = float(risk_profile.get("breakeven_lower") or 0.0)
    if underlying > 0 and bu > 0 and bl > 0:
        width_pct = ((bu - bl) / underlying) * 100
        if width_pct > 3.0:
            score += 10
            reasons.append(f"Wide breakeven range {width_pct:.1f}%")
        elif width_pct > 1.5:
            score += 5
            reasons.append(f"Moderate breakeven range {width_pct:.1f}%")
    elif underlying > 0 and (bu > 0 or bl > 0):
        # Single-sided breakeven cushion for vertical credit spreads (Bull Put / Bear Call)
        cushion_pct = ((bu - underlying) / underlying * 100) if bu > 0 else ((underlying - bl) / underlying * 100)
        if cushion_pct > 2.0:
            score += 10
            reasons.append(f"Safe breakeven cushion {cushion_pct:.1f}%")
        elif cushion_pct > 1.0:
            score += 5
            reasons.append(f"Moderate breakeven cushion {cushion_pct:.1f}%")
        elif cushion_pct > 0.15:
            score += 3
            reasons.append(f"Positive breakeven cushion {cushion_pct:.1f}%")

    # ── Deductions ─────────────────────────────────────────────────

    if net_delta > 0.4:
        deduction = 20
        score -= deduction
        reasons.append(f"HIGH directional risk — net delta {book_greeks.get('net_delta', 0):+.2f}")

    if is_undefined_risk:
        # Undefined risk: only penalize if the planned stop loss is excessively wide (> 2.5x credit)
        if planned_loss > 2.5 * max_profit and max_profit > 0:
            deduction = 15
            score -= deduction
            reasons.append(f"Unfavorable stop loss — planned loss {planned_loss:.1f} > 2.5x max profit {max_profit:.1f}")
    else:
        # Defined-risk: penalize only if physical spread max loss is severely skewed (> 10x max profit, i.e. < 9% credit collected).
        # Standard high-POP (80-85%) wings operate around 4x to 8x max loss to max profit.
        if max_loss > 10 * max_profit and max_profit > 0:
            deduction = 15
            score -= deduction
            reasons.append(f"Unfavorable loss profile — max loss {max_loss:.0f} > 10x max profit {max_profit:.0f}")

    # 7. Deduct for high insurance drag on defined risk spreads
    gross_cred = sum(float(l.get("premium") or 0.0) for l in legs if (l.get("side") or "").upper() == "SELL")
    hedge_deb = sum(float(l.get("premium") or 0.0) for l in legs if (l.get("side") or "").upper() == "BUY")
    if gross_cred > 0 and hedge_deb > 0:
        h_ratio = hedge_deb / gross_cred
        if h_ratio > 0.50:
            deduction = int(round((h_ratio - 0.50) * 40))
            score -= deduction
            reasons.append(f"High insurance drag ({h_ratio*100:.0f}% of gross credit paid for wings, -{deduction} pts)")

    score = max(0, min(100, score))

    if score < 50:
        log.info(
            "multileg entry quality LOW %d/100 for %s — %s",
            score, strategy_type, "; ".join(reasons),
        )

    return score, reasons


# ── Conflict Detection ────────────────────────────────────────────

def _score_entry_quality(proposal: dict, market_data: dict, risk_profile: dict) -> tuple[int, list[str]]:
    """Convenience adapter for proposal dicts."""
    return score_entry_quality(
        strategy_type=proposal.get("structure", ""),
        legs=proposal.get("legs", []),
        scan_context=market_data,
        book_greeks={},
        risk_profile=risk_profile,
        net_premium=proposal.get("net_credit", 0.0),
        underlying=market_data.get("underlying"),
    )


def _normalize_structure_type(strategy_name: str) -> str:
    """Normalize strategy/structure type strings to canonical keys."""
    s = str(strategy_name or "").upper().strip()
    if s in ("TFSS_LEGACY", "TFSS_STRANGLE", "STRANGLE"):
        return "SHORT_STRANGLE"
    if s in ("STRADDLE",):
        return "SHORT_STRADDLE"
    if s in ("CONDOR",):
        return "IRON_CONDOR"
    return s


def check_book_conflicts(
    symbol: str,
    proposed_strategy: str,
    existing_books: list[dict],
) -> tuple[bool, str]:
    """
    Check if a proposed strategy conflicts with any existing open books.

    Invariants:
    1. Structure Exclusivity: Only ONE position of a particular structure type
       can be open at any time for the given symbol. A new position of the same
       structure type is allowed only if there is no open position for that type.
       Different structure types (e.g. Iron Condor + Short Strangle) can be open
       concurrently.
    2. Mutually Conflicting Strategies: Strategies defined in CONFLICTING_STRATEGIES
       (e.g. BULL_PUT_SPREAD vs BEAR_CALL_SPREAD) cannot be open concurrently.

    Parameters
    ----------
    symbol : str
    proposed_strategy : str
        Strategy type key (e.g. "IRON_CONDOR", "BULL_PUT_SPREAD").
    existing_books : list[dict]
        Each book must have at least: strategy_type (or structure), status.
        Only books with status == "OPEN" are checked.

    Returns
    -------
    (conflict_found, reason) — reason is empty string if no conflict.
    """
    norm_proposed = _normalize_structure_type(proposed_strategy)
    conflict_map = CONFLICTING_STRATEGIES.get(norm_proposed, {})
    conflicts_with = {
        _normalize_structure_type(s)
        for s in conflict_map.get("conflicts_with", [])
    }

    sym_norm = str(symbol or "").upper().strip()
    for book in existing_books:
        if book.get("status") != "OPEN":
            continue
        if str(book.get("symbol") or "").upper().strip() != sym_norm:
            continue

        existing_raw = str(book.get("strategy_type") or book.get("structure") or "").strip()
        norm_existing = _normalize_structure_type(existing_raw)

        # 1. Structure Exclusivity Rule: Disallow multiple positions of the exact same structure type
        if norm_existing == norm_proposed:
            reason = (
                f"Structure exclusivity: A {existing_raw or norm_existing} position is already open on {symbol} "
                f"(book_id={book.get('book_id', 'unknown')}). "
                f"Only one open position per structure type is permitted."
            )
            log.info("multileg conflict: %s", reason)
            return True, reason

        # 2. Conflicting directional strategies (e.g. Bull Put Spread vs Bear Call Spread)
        if norm_existing in conflicts_with:
            reason = (
                f"Conflicts with existing {existing_raw} book on {symbol} "
                f"(book_id={book.get('book_id', 'unknown')})"
            )
            log.warning("multileg conflict: %s", reason)
            return True, reason

    return False, ""


# ── Execution Plan Builder ────────────────────────────────────────

def build_execution_plan(
    symbol: str,
    strategy_type: str,
    legs: list[dict],
    book_id: str,
    scan_context: dict,
) -> dict:
    """
    Build a complete execution plan by running all validation and
    computation steps.

    Parameters
    ----------
    symbol : str
        Trading symbol (e.g. "NIFTY").
    strategy_type : str
        Key from STRATEGY_CONSTRAINTS.
    legs : list[dict]
        Proposed legs (strike, option_type, side, premium, lots).
    book_id : str
        Unique book identifier.
    scan_context : dict
        Must contain: option_chain, underlying, expiry, iv_rank,
        regime, net_premium, margin.
        Optionally: existing_books (list of open books for conflict check).

    Returns
    -------
    dict with the full execution plan, or an error-dict with
    ``"error"`` key if validation fails.
    """
    option_chain = scan_context.get("option_chain") or scan_context.get("option_rows") or {}
    underlying = float(scan_context.get("underlying") or 0)
    expiry = scan_context.get("expiry", "")

    # ── Step 1: Validate legs ──────────────────────────────────────
    # NOTE: symbol is REQUIRED here — validate_legs() resolves per-symbol
    # wing-width floors (MIN_WING_WIDTH_POINTS/PCT) and MCX strategy bans
    # from it. Omitting it silently falls back to the DEFAULT 50-pt floor.
    is_valid, err = validate_legs(
        strategy_type, legs, option_chain, underlying, symbol
    )
    if not is_valid:
        log.warning("multileg validation failed for %s/%s: %s", symbol, strategy_type, err)
        return {"error": err, "symbol": symbol, "strategy_type": strategy_type, "book_id": book_id}

    # ── Step 2: Conflict check ─────────────────────────────────────
    existing_books = scan_context.get("existing_books", [])
    conflict, conflict_reason = check_book_conflicts(symbol, strategy_type, existing_books)
    if conflict:
        return {
            "error": conflict_reason,
            "symbol": symbol,
            "strategy_type": strategy_type,
            "book_id": book_id,
        }

    # ── Step 3: Compute Greeks ─────────────────────────────────────
    book_greeks = compute_book_greeks(legs, option_chain, underlying, expiry)

    # ── Step 4: Compute net premium ────────────────────────────────
    raw_weights = [float(l.get("lots") or l.get("ratio") or 1.0) for l in legs if float(l.get("lots") or l.get("ratio") or 1.0) > 0]
    min_w = min(raw_weights) if raw_weights else 1.0
    net_premium = sum(
        (float(l.get("premium", 0)) * (float(l.get("lots") or l.get("ratio") or 1.0) / min_w))
        if (l.get("side") or l.get("action") or "SELL").upper() == "SELL"
        else -(float(l.get("premium", 0)) * (float(l.get("lots") or l.get("ratio") or 1.0) / min_w))
        for l in legs
    )

    # ── Step 5: Risk profile ───────────────────────────────────────
    stop_loss_pct = float(scan_context.get("stop_loss_pct") or 1.5)
    risk_profile = compute_book_risk_profile(strategy_type, legs, net_premium, underlying, stop_loss_pct=stop_loss_pct)

    # ── Step 6: Margin ─────────────────────────────────────────────
    margin = calculate_combined_margin(legs, symbol, risk_profile=risk_profile, underlying=underlying)

    # ── Step 7: Entry quality score ────────────────────────────────
    quality_context = {
        **scan_context,
        "net_premium": net_premium,
        "margin": margin,
        "stop_loss_pct": stop_loss_pct,
    }
    quality_score, quality_reasons = score_entry_quality(
        strategy_type, legs, quality_context, book_greeks, risk_profile, stop_loss_pct=stop_loss_pct,
    )

    plan = {
        "symbol": symbol,
        "strategy_type": strategy_type,
        "book_id": book_id,
        "legs": legs,
        "book_greeks": book_greeks,
        "risk_profile": risk_profile,
        "margin": float(round(margin, 2)),
        "net_premium": float(round(net_premium, 2)),
        "entry_quality_score": quality_score,
        "entry_quality_reasons": quality_reasons,
        "underlying": underlying,
        "expiry": expiry,
    }

    log.info(
        "multileg plan built: %s %s — %d legs, margin=₹%.0f, quality=%d/100",
        symbol, strategy_type, len(legs), margin, quality_score,
    )

    return plan


def get_candidate_strikes(
    option_rows: list[dict],
    symbol: str,
    underlying: float,
    atm_strike: float,
    direction: str = "NEUTRAL",
    top_k: int = 12,
) -> dict[str, list[dict]]:
    """Deterministic multi-factor ranking of candidate strikes for options selling.

    Pre-filters and scores strikes based on:
    1. Liquidity (OI > 0 and LTP > 0; non-zero volume prioritized).
    2. Bid-Ask Spread: tighter spread is heavily rewarded; wide spread (> 5%) penalized.
    3. Distance from ATM / Delta Sweet Spot:
       - Selling legs: target Delta ~ 0.15 - 0.25 (or distance ~ 0.8% - 3.0% OTM).
       - Wings: distance >= min_wing_width_points.
    4. Wing Width Clearance: ensures candidate strikes have valid wing clearance for defined-risk strategies.

    Returns:
        {
            "CE": [ranked list of top CE candidate dicts],
            "PE": [ranked list of top PE candidate dicts],
        }
    """
    if not option_rows or underlying <= 0:
        return {"CE": [], "PE": []}

    from config.multileg_strategies import MIN_WING_WIDTH_PCT, MIN_WING_WIDTH_POINTS

    sym_key = symbol.upper().split()[0] if symbol else "DEFAULT"
    min_width_pts = MIN_WING_WIDTH_POINTS.get(sym_key, MIN_WING_WIDTH_POINTS.get("DEFAULT", 50.0))
    min_width_pct = MIN_WING_WIDTH_PCT.get(sym_key, MIN_WING_WIDTH_PCT.get("DEFAULT", 0.005))
    required_wing_width = max(min_width_pts, underlying * min_width_pct)

    target_short_delta = 0.25
    danger_ceiling_short = 0.35
    norm_dir = "NEUTRAL"
    try:
        from src.engine.verdict_sets import is_bullish, is_bearish
        raw_dir = str(direction or "").strip()
        dir_up = raw_dir.upper()
        if is_bullish(raw_dir) or "BULL" in dir_up or "LONG BUILD" in dir_up or "PUT WRIT" in dir_up or "SHORT COVER" in dir_up:
            norm_dir = "BULLISH"
        elif is_bearish(raw_dir) or "BEAR" in dir_up or "SHORT BUILD" in dir_up or "CALL WRIT" in dir_up or "LONG UNWIND" in dir_up:
            norm_dir = "BEARISH"
        else:
            norm_dir = "NEUTRAL"
    except Exception:
        dir_up = str(direction or "").upper()
        norm_dir = "BULLISH" if "BULL" in dir_up else ("BEARISH" if "BEAR" in dir_up else "NEUTRAL")

    try:
        from config.decision_matrix_loader import load_decision_matrix
        from src.engine.decision_matrix import delta_band
        dm_cfg = load_decision_matrix()
        struct_for_delta = "IRON_CONDOR" if norm_dir == "NEUTRAL" else ("BULL_PUT_SPREAD" if norm_dir == "BULLISH" else "BEAR_CALL_SPREAD")
        mn_d, mx_d, danger_ceiling_short = delta_band(struct_for_delta, "SHORT", symbol=symbol, cfg=dm_cfg)
        target_short_delta = (mn_d + mx_d) / 2.0
    except Exception:
        target_short_delta = 0.25
        danger_ceiling_short = 0.35

    ce_candidates: list[dict] = []
    pe_candidates: list[dict] = []

    # Find max OI for normalization
    max_ce_oi = max([int(r.get("oi") or 0) for r in option_rows if str(r.get("option_type", "")).upper() == "CE"] or [1])
    max_pe_oi = max([int(r.get("oi") or 0) for r in option_rows if str(r.get("option_type", "")).upper() == "PE"] or [1])

    for row in option_rows:
        try:
            strike = float(row.get("strike") or 0.0)
            ltp = float(row.get("ltp") or 0.0)
            oi = int(row.get("oi") or 0)
            opt_type = str(row.get("option_type") or "").upper().strip()

            if strike <= 0 or ltp <= 0 or oi <= 0 or opt_type not in ("CE", "PE"):
                continue

            if sym_key in ("NATURALGAS", "CRUDEOIL", "GOLD", "SILVER", "COPPER"):
                try:
                    from src.engine.decision_matrix import is_mcx_strike_liquid
                    liq_ok, _ = is_mcx_strike_liquid(row)
                    if not liq_ok:
                        continue
                except Exception:
                    pass

            # Premium sanity check: discard absurd deep-ITM quotes
            if ltp > underlying * 0.50:
                continue

            bid = float(row.get("bid") or 0.0)
            ask = float(row.get("ask") or 0.0)
            vol = int(row.get("volume") or 0)
            delta = float(row.get("delta") or 0.0)
            abs_delta = abs(delta)

            # Exclude ITM strikes before scoring (prevents ITM leaks when delta == 0.0)
            is_otm = (opt_type == "CE" and strike >= underlying) or (opt_type == "PE" and strike <= underlying)
            if not is_otm:
                continue

            # Pre-filter: Discard candidate strikes whose delta breaches the danger ceiling for selling
            if abs_delta > danger_ceiling_short:
                continue

            # ── 1. Liquidity Score (0 - 35 pts) ───────────────────────
            max_oi = max_ce_oi if opt_type == "CE" else max_pe_oi
            oi_ratio = min(1.0, oi / max(1, max_oi))
            oi_score = oi_ratio * 30.0
            if vol > 100:
                oi_score += 5.0

            # ── 2. Bid-Ask Spread Quality (0 - 30 pts) ────────────────
            spread_pct = 0.0
            if bid > 0 and ask > 0 and ask >= bid:
                spread_pct = (ask - bid) / ltp
                if spread_pct <= 0.01:
                    spread_score = 30.0
                elif spread_pct <= 0.025:
                    spread_score = 22.0
                elif spread_pct <= 0.05:
                    spread_score = 12.0
                else:
                    spread_score = 2.0  # Wide spread penalty
            else:
                spread_score = 15.0  # Neutral fallback when bid/ask unavailable

            # ── 3. Distance from ATM / Delta Target (0 - 25 pts) ──────
            # Optimal sweet spot for options sellers: Delta ~ 0.15 - 0.25
            dist_pts = strike - underlying
            dist_pct = abs(dist_pts) / underlying * 100.0

            if abs_delta > 0.01:
                # Delta-based scoring: peak score at active profile target delta
                delta_gap = abs(abs_delta - target_short_delta)
                delta_score = max(0.0, 25.0 - (delta_gap * 90.0))
            else:
                # Distance-based fallback: peak score at 1.0% - 2.5% OTM
                if 0.8 <= dist_pct <= 3.0:
                    delta_score = 25.0
                elif dist_pct < 0.8:
                    delta_score = 10.0  # too close to ATM
                else:
                    delta_score = max(0.0, 25.0 - ((dist_pct - 3.0) * 5.0))

            # ── 4. Wing Clearance Bonus (0 - 10 pts) ──────────────────
            dist_from_atm = abs(strike - atm_strike)
            wing_score = 10.0 if dist_from_atm >= required_wing_width else 5.0

            # ── 5. Regime / Direction Alignment Bonus (0 - 10 pts) ────
            dir_bonus = 0.0
            if norm_dir == "BULLISH" and opt_type == "PE" and strike < underlying:
                dir_bonus = 10.0  # Bullish favors selling OTM PE (Bull Put Spread)
            elif norm_dir == "BEARISH" and opt_type == "CE" and strike > underlying:
                dir_bonus = 10.0  # Bearish favors selling OTM CE (Bear Call Spread)
            elif norm_dir == "NEUTRAL":
                dir_bonus = 5.0   # Balanced two-sided credit selling

            composite_score = oi_score + spread_score + delta_score + wing_score + dir_bonus

            candidate_obj = {
                "strike": strike,
                "option_type": opt_type,
                "ltp": round(ltp, 2),
                "oi": oi,
                "volume": vol,
                "delta": round(delta, 2),
                "spread_pct": round(spread_pct * 100, 2) if spread_pct > 0 else 0.0,
                "dist_pts": round(dist_pts, 1),
                "dist_pct": round(dist_pct, 2),
                "is_otm": is_otm,
                "score": round(composite_score, 1),
            }

            if opt_type == "CE":
                ce_candidates.append(candidate_obj)
            else:
                pe_candidates.append(candidate_obj)
        except Exception:
            continue

    ce_candidates.sort(key=lambda x: x["score"], reverse=True)
    pe_candidates.sort(key=lambda x: x["score"], reverse=True)

    return {
        "CE": ce_candidates[:top_k],
        "PE": pe_candidates[:top_k],
    }


def build_weekly_income_condor_verdict(
    symbol: str,
    scan_context: dict,
    open_books: list[dict] | None = None,
    *,
    matrix_cfg: dict | None = None,
) -> tuple[object | None, str | None]:
    """Build a deterministic defined-risk weekly IRON_CONDOR verdict for NIFTY/SENSEX.

    Acts strictly as a weekly-expiry income fallback when the LLM returns NO_TRADE / None.
    Returns (LLMMultiLegVerdict | None, target_expiry | None).
    All returned verdicts still flow through full validation, margin, risk, and broker gates.
    """
    from datetime import datetime
    from config.decision_matrix_loader import load_decision_matrix
    from config.multileg_strategies import MIN_WING_WIDTH_PCT, MIN_WING_WIDTH_POINTS
    from config.settings import IST
    from src.engine.multileg_llm_schema import LLMLeg, LLMMultiLegVerdict
    from src.engine.trade_plan import get_option_premium

    base_sym = str(symbol or "").upper().strip().split()[0]
    if matrix_cfg is None:
        matrix_cfg = load_decision_matrix()

    weekly_cfg = (matrix_cfg.get("overrides") or {}).get("weekly_income_condor") or {}
    if not weekly_cfg.get("enabled", False):
        return None, None

    allowed_syms = {str(s).upper().strip() for s in (weekly_cfg.get("symbols") or ["NIFTY", "SENSEX"])}
    if base_sym not in allowed_syms:
        return None, None

    min_dte = int(weekly_cfg.get("min_dte", 2))
    max_dte = int(weekly_cfg.get("max_dte", 7))
    min_credit_ratio = float(weekly_cfg.get("min_credit_ratio", 0.18))
    d_min = float(weekly_cfg.get("target_short_delta_min", 0.15))
    d_max = float(weekly_cfg.get("target_short_delta_max", 0.25))
    allow_next_on_0dte = bool(weekly_cfg.get("allow_next_expiry_on_0dte", True))

    def _calc_dte(exp_str: str) -> int | None:
        if not exp_str:
            return None
        try:
            exp_dt = datetime.strptime(str(exp_str).strip()[:10], "%Y-%m-%d").date()
            return (exp_dt - datetime.now(IST).date()).days
        except ValueError:
            return None

    underlying = float((scan_context or {}).get("underlying") or 0.0)
    if underlying <= 0:
        return None, None

    # Prefer current chain if within [min_dte, max_dte]; otherwise use pre-fetched next weekly expiry on 0-1 DTE.
    candidates: list[tuple[str, list[dict], int]] = []
    cur_exp = str((scan_context or {}).get("expiry") or "").strip()
    cur_rows = list((scan_context or {}).get("option_rows") or [])
    cur_dte = _calc_dte(cur_exp)
    if cur_exp and cur_rows and cur_dte is not None and min_dte <= cur_dte <= max_dte:
        candidates.append((cur_exp, cur_rows, cur_dte))

    if allow_next_on_0dte:
        nxt_exp = str((scan_context or {}).get("next_expiry") or "").strip()
        nxt_rows = list((scan_context or {}).get("next_expiry_option_rows") or [])
        nxt_dte = _calc_dte(nxt_exp)
        if nxt_exp and nxt_rows and nxt_dte is not None and min_dte <= nxt_dte <= max_dte:
            candidates.append((nxt_exp, nxt_rows, nxt_dte))

    if not candidates:
        return None, None

    target_expiry, opt_rows, target_dte = candidates[0]

    # Avoid duplicating an already open IRON_CONDOR on the same symbol and expiry.
    for b in (open_books or []):
        if str(b.get("status") or "OPEN").upper() != "OPEN":
            continue
        b_type = str(b.get("strategy_type") or b.get("structure") or "").upper().strip()
        b_exp = str(b.get("expiry") or "").strip()[:10]
        if b_type == "IRON_CONDOR" and (not b_exp or b_exp == target_expiry[:10]):
            return None, None

    # Derive ATM strike from chain if not aligned to target expiry.
    atm_strike = float((scan_context or {}).get("atm_strike") or underlying)
    strikes_available = sorted({float(r.get("strike") or 0.0) for r in opt_rows if float(r.get("strike") or 0.0) > 0})
    if strikes_available:
        atm_strike = min(strikes_available, key=lambda s: abs(s - underlying))

    cands = get_candidate_strikes(
        option_rows=opt_rows,
        symbol=base_sym,
        underlying=underlying,
        atm_strike=atm_strike,
        direction="NEUTRAL",
        top_k=max(24, len(opt_rows)),
    )

    wings_cfg = matrix_cfg.get("wings") or {}
    cfg_wing = float(wings_cfg.get(base_sym, 0.0) or 0.0)
    min_w_pts = float(MIN_WING_WIDTH_POINTS.get(base_sym, MIN_WING_WIDTH_POINTS.get("DEFAULT", 50.0)))
    min_w_pct = float(MIN_WING_WIDTH_PCT.get(base_sym, MIN_WING_WIDTH_PCT.get("DEFAULT", 0.005)))
    target_wing = max(cfg_wing, min_w_pts, underlying * min_w_pct)

    def _pick_short_and_wing(opt_type: str) -> tuple[dict, dict, float, float] | None:
        pool = [c for c in (cands.get(opt_type) or []) if c.get("is_otm")]
        if not pool:
            return None
        # Strict target delta band first; fallback to any liquid OTM strike <= 0.28 delta.
        in_band = [c for c in pool if d_min <= abs(float(c.get("delta") or 0.0)) <= d_max]
        target_mid = (d_min + d_max) / 2.0
        if in_band:
            short_pool = sorted(in_band, key=lambda c: (abs(abs(float(c.get("delta") or 0.0)) - target_mid), -float(c.get("score") or 0.0)))
        else:
            short_pool = [c for c in pool if 0.05 <= abs(float(c.get("delta") or 0.0)) <= 0.28]
            short_pool.sort(key=lambda c: (abs(abs(float(c.get("delta") or 0.0)) - target_mid), -float(c.get("score") or 0.0)))

        # Build wing lookup across ALL rows for this option type (not just candidate-filtered shorts,
        # since far-OTM cheap wings may have low OI rank score).
        all_side_rows = [
            r for r in opt_rows
            if str(r.get("option_type") or "").upper().strip() == opt_type
            and float(r.get("strike") or 0.0) > 0
            and float(r.get("ltp") or 0.0) > 0
        ]

        for short_c in short_pool[:5]:
            s_strike = float(short_c["strike"])
            s_prem = get_option_premium(
                symbol=base_sym,
                expiry=target_expiry,
                strike=s_strike,
                option_type=opt_type,
                option_rows=opt_rows,
                underlying_price=underlying,
            )
            if s_prem is None or s_prem <= 0:
                continue

            if opt_type == "CE":
                wing_rows = [r for r in all_side_rows if float(r["strike"]) >= s_strike + target_wing]
            else:
                wing_rows = [r for r in all_side_rows if float(r["strike"]) <= s_strike - target_wing]

            if not wing_rows:
                # Allow slightly narrower wing down to eff_min_width if exact wing isn't listed
                eff_min = max(min_w_pts, underlying * min_w_pct)
                if opt_type == "CE":
                    wing_rows = [r for r in all_side_rows if float(r["strike"]) >= s_strike + eff_min]
                else:
                    wing_rows = [r for r in all_side_rows if float(r["strike"]) <= s_strike - eff_min]

            wing_rows.sort(key=lambda r: abs(abs(float(r["strike"]) - s_strike) - target_wing))
            for w_row in wing_rows[:4]:
                w_strike = float(w_row["strike"])
                w_prem = get_option_premium(
                    symbol=base_sym,
                    expiry=target_expiry,
                    strike=w_strike,
                    option_type=opt_type,
                    option_rows=opt_rows,
                    underlying_price=underlying,
                )
                if w_prem is None or w_prem <= 0 or w_prem >= s_prem:
                    continue
                return short_c, w_row, float(s_prem), float(w_prem)
        return None

    ce_pair = _pick_short_and_wing("CE")
    pe_pair = _pick_short_and_wing("PE")
    if not ce_pair or not pe_pair:
        log.info("[weekly-condor] %s (%s, DTE=%d): could not find valid CE/PE wing pair", base_sym, target_expiry, target_dte)
        return None, None

    ce_s, ce_w, ce_s_prem, ce_w_prem = ce_pair
    pe_s, pe_w, pe_s_prem, pe_w_prem = pe_pair

    ce_width = abs(float(ce_w["strike"]) - float(ce_s["strike"]))
    pe_width = abs(float(pe_s["strike"]) - float(pe_w["strike"]))
    max_width = max(ce_width, pe_width)
    net_credit = round((ce_s_prem + pe_s_prem) - (ce_w_prem + pe_w_prem), 2)

    if net_credit <= 0 or max_width <= 0:
        return None, None

    credit_ratio = net_credit / max_width
    if credit_ratio < min_credit_ratio:
        log.info(
            "[weekly-condor] %s (%s, DTE=%d): credit ratio %.1f%% < min %.1f%% (credit=%.2f, width=%.0f) — skipping",
            base_sym, target_expiry, target_dte, credit_ratio * 100.0, min_credit_ratio * 100.0, net_credit, max_width,
        )
        return None, None

    legs = [
        LLMLeg(side="SELL", option_type="CE", strike=float(ce_s["strike"]), premium=ce_s_prem, delta=-abs(float(ce_s.get("delta") or 0.20)), rationale=f"Weekly IC short CE ({target_dte} DTE)"),
        LLMLeg(side="BUY", option_type="CE", strike=float(ce_w["strike"]), premium=ce_w_prem, delta=abs(float(ce_w.get("delta") or 0.08)), rationale=f"Weekly IC long CE wing ({ce_width:.0f} pts)"),
        LLMLeg(side="SELL", option_type="PE", strike=float(pe_s["strike"]), premium=pe_s_prem, delta=abs(float(pe_s.get("delta") or 0.20)), rationale=f"Weekly IC short PE ({target_dte} DTE)"),
        LLMLeg(side="BUY", option_type="PE", strike=float(pe_w["strike"]), premium=pe_w_prem, delta=-abs(float(pe_w.get("delta") or 0.08)), rationale=f"Weekly IC long PE wing ({pe_width:.0f} pts)"),
    ]
    net_delta = round(sum(l.delta for l in legs), 3)
    max_loss = round(max(0.0, max_width - net_credit), 2)

    verdict = LLMMultiLegVerdict(
        strategy_type="IRON_CONDOR",
        legs=legs,
        net_premium=net_credit,
        net_delta=net_delta,
        net_theta=0.0,
        net_vega=0.0,
        max_profit=net_credit,
        max_loss=max_loss,
        breakeven_upper=round(float(ce_s["strike"]) + net_credit, 2),
        breakeven_lower=round(float(pe_s["strike"]) - net_credit, 2),
        entry_rationale=(
            f"Deterministic weekly income IRON_CONDOR for {base_sym} {target_expiry} (DTE={target_dte}, "
            f"credit=₹{net_credit:.2f}, ratio={credit_ratio*100:.1f}%)"
        ),
        confidence=75,
        thesis=(
            f"Weekly expiry income condor triggered on {base_sym} ({target_expiry}, {target_dte} DTE): "
            f"short {float(pe_s['strike']):.0f} PE / {float(ce_s['strike']):.0f} CE hedged with "
            f"{float(pe_w['strike']):.0f} PE / {float(ce_w['strike']):.0f} CE wings "
            f"(net credit ₹{net_credit:.2f}, {credit_ratio*100:.1f}% of {max_width:.0f}-pt width)."
        ),
        profit_target_pct=0.40,
        stop_loss_pct=1.0,
        time_decay_exit_dte=0,
        per_leg_exit_triggers="Defensive roll further OTM when |Δ| >= 0.32; exit book at |Δ| >= 0.48 or spot breach.",
        book_level_exit_triggers="Target 40% credit (60% on expiry); hard stop at configured loss cap.",
        adjustment_plan="Roll tested short leg further OTM inside long wing if |Δ| >= 0.32.",
        model_name="weekly_income_deterministic",
    )
    log.info(
        "[weekly-condor] %s (%s, DTE=%d): built IRON_CONDOR %s/%s PE & %s/%s CE (credit=₹%.2f, ratio=%.1f%%)",
        base_sym, target_expiry, target_dte,
        f"{float(pe_w['strike']):.0f}", f"{float(pe_s['strike']):.0f}",
        f"{float(ce_s['strike']):.0f}", f"{float(ce_w['strike']):.0f}",
        net_credit, credit_ratio * 100.0,
    )
    return verdict, target_expiry

