"""Multi-Leg Strategy Pre-Flight & Engine Alignment Validator.

Prevents LLM direction flips and enforces multi-leg risk rules (margin cap, net delta cap, leg limits).
"""
from dataclasses import dataclass
from src.engine.execution_parser import ParsedExecution

@dataclass
class ValidationResult:
    is_valid: bool
    rejection_reason: str = ""
    warnings: list[str] = None

    def __post_init__(self):
        if self.warnings is None:
            self.warnings = []


def _estimate_margin(
    legs: list[dict],
    underlying: float,
    symbol: str = "NIFTY",
    strategy_type: str = "",
) -> float:
    """Accurate estimation of broker margin requirement based on structure and lot size."""
    try:
        from src.engine.multileg_strategy import calculate_combined_margin, compute_book_risk_profile
        norm_legs = []
        for leg in legs:
            l_copy = dict(leg)
            if "side" not in l_copy and "action" in l_copy:
                l_copy["side"] = l_copy["action"]
            if "lots" not in l_copy and "ratio" in l_copy:
                l_copy["lots"] = l_copy["ratio"]
            if "premium" not in l_copy and "entry_premium" in l_copy:
                l_copy["premium"] = l_copy["entry_premium"]
            norm_legs.append(l_copy)

        risk_profile = None
        strat_up = str(strategy_type or "").upper().strip()
        if strat_up in ("IRON_CONDOR", "BULL_PUT_SPREAD", "BEAR_CALL_SPREAD") and underlying > 0:
            sell_p = sum(float(l.get("premium") or 0.0) for l in norm_legs if str(l.get("side") or "").upper() == "SELL")
            buy_p = sum(float(l.get("premium") or 0.0) for l in norm_legs if str(l.get("side") or "").upper() == "BUY")
            net_p = max(0.0, sell_p - buy_p)
            risk_profile = compute_book_risk_profile(strat_up, norm_legs, net_p, underlying)

        margin = calculate_combined_margin(norm_legs, symbol, risk_profile=risk_profile, underlying=underlying)
        if margin > 0:
            return float(margin)
    except Exception:
        pass

    from config.settings import LOT_SIZES
    base = symbol.upper().split()[0] if symbol else "NIFTY"
    lot_size = LOT_SIZES.get(base, LOT_SIZES.get(symbol, 75))
    margin = 0.0
    for leg in legs:
        if str(leg.get("action") or leg.get("side") or "").upper() == "SELL":
            ratio = float(leg.get("ratio") or leg.get("lots") or 1)
            margin += (underlying * ratio * lot_size * 0.15)
    return margin


from src.engine.verdict_sets import is_bullish as _is_bullish_canonical, is_bearish as _is_bearish_canonical


def _check_engine_direction(engine_verdict: str) -> tuple[bool, bool]:
    """Return (is_bullish, is_bearish) tuple respecting canonical verdict sets."""
    v = str(engine_verdict or "").strip()
    if _is_bullish_canonical(v):
        return True, False
    if _is_bearish_canonical(v):
        return False, True
    v_upper = v.upper()
    if "SHORT COVERING" in v_upper or "PUT WRIT" in v_upper:
        return True, False
    if "LONG UNWINDING" in v_upper or "CALL WRIT" in v_upper:
        return False, True
    is_bull = "BULLISH" in v_upper or "LONG" in v_upper
    is_bear = "BEARISH" in v_upper or "SHORT" in v_upper
    return is_bull, is_bear


def validate_multileg_trade(
    proposal: ParsedExecution,
    engine_verdict: str,
    underlying: float,
    max_margin_inr: float = 600000.0,
    max_net_delta: float = 0.60,
    symbol: str = "NIFTY",
    market_regime: str = "",
    option_rows: list[dict] | None = None,
    ivp: float | None = None,
    dte: int | None = None,
    expiry: str = "",
) -> ValidationResult:
    """Validate multileg proposal against engine verdict and risk limits."""
    import logging as _logging
    _log = _logging.getLogger(__name__)

    if not proposal.is_valid:
        return ValidationResult(is_valid=False, rejection_reason=proposal.rejection_reason)

    is_bullish_engine, is_bearish_engine = _check_engine_direction(engine_verdict)
    strategy_type = (
        getattr(proposal, "strategy_type", None)
        or getattr(proposal, "strategy", None)
        or getattr(proposal, "structure", None)
        or ""
    )
    strat_upper = str(strategy_type).upper().strip()

    # Check direction conflict (action + directional strategy type)
    from config.multileg_strategies import is_bullish_strategy, is_bearish_strategy
    if is_bearish_engine and (proposal.action == "GO_LONG" or is_bullish_strategy(strat_upper)):
        return ValidationResult(
            is_valid=False,
            rejection_reason=f"Direction conflict: Engine is {engine_verdict}, but proposal is {strat_upper or proposal.action}."
        )
    if is_bullish_engine and (proposal.action == "GO_SHORT" or is_bearish_strategy(strat_upper)):
        return ValidationResult(
            is_valid=False,
            rejection_reason=f"Direction conflict: Engine is {engine_verdict}, but proposal is {strat_upper or proposal.action}."
        )

    # Heavyweights Confluence Veto (for NSE/BSE equity indices)
    base_sym = symbol.upper().strip().split()[0] if symbol else "NIFTY"
    hw_neutral_override = False
    if base_sym in ("NIFTY", "BANKNIFTY", "SENSEX"):
        try:
            from src.alerts.heavyweight_digest import get_heavyweights_confluence
            hw_conf = get_heavyweights_confluence() or {}
            if hw_conf:
                if hw_conf.get("veto_bear_calls"):
                    if is_bearish_engine:
                        hw_neutral_override = True
                    if strat_upper in ("BEAR_CALL_SPREAD", "BEAR_CALL") or (proposal.action == "GO_SHORT" and any(str(l.get("option_type") or "").upper() == "CE" and str(l.get("action") or l.get("side") or "").upper() == "SELL" for l in proposal.legs)):
                        return ValidationResult(
                            is_valid=False,
                            rejection_reason=f"Heavyweights Veto: Breadth is {hw_conf.get('breadth')} with upward velocity. Bear Call Spreads / short CE vetoed against institutional cash buying."
                        )
                if hw_conf.get("veto_bull_puts"):
                    if is_bullish_engine:
                        hw_neutral_override = True
                    if strat_upper in ("BULL_PUT_SPREAD", "BULL_PUT") or (proposal.action == "GO_LONG" and any(str(l.get("option_type") or "").upper() == "PE" and str(l.get("action") or l.get("side") or "").upper() == "SELL" for l in proposal.legs)):
                        return ValidationResult(
                            is_valid=False,
                            rejection_reason=f"Heavyweights Veto: Breadth is {hw_conf.get('breadth')} with downward velocity. Bull Put Spreads / short PE vetoed against institutional selling pressure."
                        )
        except Exception as hw_val_err:
            _log.debug("[multileg_validator] Heavyweights confluence veto check failed gracefully: %s", hw_val_err)

    # Check max legs limit
    if len(proposal.legs) > 6:
        return ValidationResult(
            is_valid=False,
            rejection_reason=f"Risk limit exceeded: Proposal has {len(proposal.legs)} legs (max 6)."
        )

    # C12 FIX: Block CUSTOM structures from execution
    if strat_upper == "CUSTOM":
        return ValidationResult(
            is_valid=False,
            rejection_reason="CUSTOM structures are not permitted for execution (undefined risk profile)."
        )

    # C11 FIX: Neutral structures (Iron Condors, Strangles, Straddles) require neutral/sideways engine regime
    if strat_upper in ("IRON_CONDOR", "SHORT_STRANGLE", "SHORT_STRADDLE"):
        if not hw_neutral_override and (is_bullish_engine or is_bearish_engine):
            from src.engine.verdict_sets import is_bullish, is_bearish
            if is_bullish(engine_verdict) or is_bearish(engine_verdict):
                return ValidationResult(
                    is_valid=False,
                    rejection_reason=f"Direction conflict: Neutral structure '{strategy_type}' cannot be entered against trending engine verdict '{engine_verdict}'."
                )
        regime_upper = str(market_regime or "").upper().strip()
        if regime_upper in ("TRENDING_UP", "TRENDING_DOWN"):
            return ValidationResult(
                is_valid=False,
                rejection_reason=(
                    f"Regime conflict: Neutral structure '{strategy_type}' cannot be entered "
                    f"in trending market regime '{regime_upper}'."
                ),
            )

    # Approximate margin check (defined-risk structures use hedged risk_profile)
    estimated_margin = _estimate_margin(proposal.legs, underlying, symbol=base_sym, strategy_type=strat_upper)
    if estimated_margin > max_margin_inr:
        return ValidationResult(
            is_valid=False,
            rejection_reason=f"Margin requirement exceeded: Estimated margin ₹{estimated_margin:.2f} > max ₹{max_margin_inr:.2f}."
        )

    # Enrich/verify leg deltas from authoritative option_rows (or Greeks calculator if missing/0)
    chain_delta_map: dict[tuple[float, str], float] = {}
    if option_rows:
        for row in option_rows:
            try:
                r_strike = float(row.get("strike") or 0.0)
                r_opt = str(row.get("option_type") or "").upper()
                r_delta = row.get("delta")
                if r_strike > 0 and r_opt in ("CE", "PE") and r_delta is not None and float(r_delta) != 0.0:
                    chain_delta_map[(r_strike, r_opt)] = float(r_delta)
            except (ValueError, TypeError):
                continue

    verified_deltas: list[float | None] = []
    for leg in proposal.legs:
        l_strike = float(leg.get("strike") or 0.0)
        l_opt = str(leg.get("option_type") or "").upper()
        l_delta = chain_delta_map.get((l_strike, l_opt))
        if l_delta is None:
            raw_d = leg.get("delta")
            if raw_d is not None and float(raw_d) != 0.0:
                l_delta = float(raw_d)
            else:
                leg_exp = str(leg.get("expiry") or expiry or "").strip()
                leg_prem = float(leg.get("entry_premium") or leg.get("premium") or 0.0)
                if leg_exp and leg_prem > 0 and underlying > 0 and l_strike > 0 and l_opt in ("CE", "PE"):
                    try:
                        from src.utils.greeks_calculator import get_greeks_calculator
                        calc_g = get_greeks_calculator().calculate_greeks(
                            underlying_price=underlying,
                            strike_price=l_strike,
                            option_price=leg_prem,
                            expiry_date=leg_exp,
                            option_type=l_opt,
                        )
                        if calc_g.get("delta", 0.0) != 0.0:
                            l_delta = float(calc_g["delta"])
                    except Exception:
                        pass
                if l_delta is None and raw_d is not None:
                    l_delta = float(raw_d)
        verified_deltas.append(l_delta)

    # Net delta cap check (evaluated on the normalized strategy structure)
    ratios = [float(l.get("ratio") or l.get("lots") or 1.0) for l in proposal.legs if float(l.get("ratio") or l.get("lots") or 1.0) > 0]
    min_ratio = min(ratios) if ratios else 1.0

    net_delta = 0.0
    has_delta = False
    for leg, v_delta in zip(proposal.legs, verified_deltas):
        if v_delta is not None:
            has_delta = True
            raw_delta = abs(float(v_delta))
            action = str(leg.get("action") or leg.get("side") or "SELL").upper()
            opt_type = str(leg.get("option_type") or "").upper()
            ratio = float(leg.get("ratio") or leg.get("lots") or 1.0)
            norm_ratio = ratio / min_ratio if min_ratio > 0 else 1.0

            # CE delta is positive (+), PE delta is negative (-)
            und_delta = -raw_delta if opt_type == "PE" else raw_delta
            # BUY takes underlying delta (+), SELL negates it (-)
            pos_delta = und_delta if action == "BUY" else -und_delta
            net_delta += pos_delta * norm_ratio

    if has_delta and abs(net_delta) > max_net_delta:
        return ValidationResult(
            is_valid=False,
            rejection_reason=f"Risk limit exceeded: Proposal net delta {net_delta:+.2f} exceeds cap ±{max_net_delta:.2f}."
        )

    # Leg composition & defined-risk wing width checks
    ce_sell = [float(l["strike"]) for l in proposal.legs if str(l.get("option_type") or "").upper() == "CE" and str(l.get("action") or l.get("side") or "").upper() == "SELL" and "strike" in l]
    ce_buy = [float(l["strike"]) for l in proposal.legs if str(l.get("option_type") or "").upper() == "CE" and str(l.get("action") or l.get("side") or "").upper() == "BUY" and "strike" in l]
    pe_sell = [float(l["strike"]) for l in proposal.legs if str(l.get("option_type") or "").upper() == "PE" and str(l.get("action") or l.get("side") or "").upper() == "SELL" and "strike" in l]
    pe_buy = [float(l["strike"]) for l in proposal.legs if str(l.get("option_type") or "").upper() == "PE" and str(l.get("action") or l.get("side") or "").upper() == "BUY" and "strike" in l]

    if strat_upper == "BULL_PUT_SPREAD" and (not pe_sell or not pe_buy or ce_sell or ce_buy):
        return ValidationResult(is_valid=False, rejection_reason="Invalid BULL_PUT_SPREAD composition: requires SELL PE + BUY PE only.")
    if strat_upper == "BEAR_CALL_SPREAD" and (not ce_sell or not ce_buy or pe_sell or pe_buy):
        return ValidationResult(is_valid=False, rejection_reason="Invalid BEAR_CALL_SPREAD composition: requires SELL CE + BUY CE only.")
    if strat_upper == "IRON_CONDOR" and (not ce_sell or not ce_buy or not pe_sell or not pe_buy):
        return ValidationResult(is_valid=False, rejection_reason="Invalid IRON_CONDOR composition: requires SELL/BUY on both CE and PE sides.")
    if strat_upper == "JADE_LIZARD" and (not pe_sell or not ce_sell or not ce_buy or pe_buy):
        return ValidationResult(is_valid=False, rejection_reason="Invalid JADE_LIZARD composition: requires SELL PE + SELL CE + BUY CE (no BUY PE).")
    if strat_upper in ("SHORT_STRANGLE", "SHORT_STRADDLE") and (not ce_sell or not pe_sell or ce_buy or pe_buy):
        return ValidationResult(is_valid=False, rejection_reason=f"Invalid {strat_upper} composition: requires SELL CE + SELL PE with no BUY wings.")
    if strat_upper == "SHORT_STRADDLE" and set(ce_sell) != set(pe_sell):
        return ValidationResult(is_valid=False, rejection_reason="Invalid SHORT_STRADDLE composition: CE and PE short strikes must match.")

    wing_widths: list[float] = []
    if strat_upper in ("IRON_CONDOR", "BEAR_CALL_SPREAD", "BULL_PUT_SPREAD", "JADE_LIZARD"):
        from config.multileg_strategies import MIN_WING_WIDTH_PCT, MIN_WING_WIDTH_POINTS
        min_width_pts = MIN_WING_WIDTH_POINTS.get(base_sym, MIN_WING_WIDTH_POINTS.get("DEFAULT", 50.0))
        min_width_pct = MIN_WING_WIDTH_PCT.get(base_sym, MIN_WING_WIDTH_PCT.get("DEFAULT", 0.005))
        effective_min_width = max(min_width_pts, underlying * min_width_pct) if underlying > 0 else min_width_pts

        if ce_sell and ce_buy:
            call_width = max(ce_buy) - min(ce_sell)
            wing_widths.append(call_width)
            if call_width < effective_min_width:
                return ValidationResult(
                    is_valid=False,
                    rejection_reason=f"Call wing width {call_width:.0f} pts is too narrow for {symbol} (min required: {effective_min_width:.0f} pts). Buy leg is too close."
                )

        if pe_sell and pe_buy:
            put_width = max(pe_sell) - min(pe_buy)
            wing_widths.append(put_width)
            if put_width < effective_min_width:
                return ValidationResult(
                    is_valid=False,
                    rejection_reason=f"Put wing width {put_width:.0f} pts is too narrow for {symbol} (min required: {effective_min_width:.0f} pts). Buy leg is too close."
                )

    # ── Phase 2: Decision Matrix Rules & Strike Danger Ceilings ─────────────────
    from config.decision_matrix_loader import load_decision_matrix, get_matrix_mode
    matrix_cfg = load_decision_matrix()
    matrix_mode = get_matrix_mode(matrix_cfg, symbol=base_sym)

    # 1. MCX Naked Ban (Always strictly enforced for capital safety — includes JADE_LIZARD naked PE)
    from src.engine.decision_matrix import MCX_SYMBOLS, delta_band, is_event_window_active, atm_iv_percentile
    is_mcx_sym = base_sym in MCX_SYMBOLS
    if is_mcx_sym and strat_upper in ("SHORT_STRANGLE", "SHORT_STRADDLE", "JADE_LIZARD", "CUSTOM"):
        return ValidationResult(
            is_valid=False,
            rejection_reason=f"Naked options structure '{strategy_type}' is prohibited on MCX (defined-risk only)."
        )

    # 2. Strike ITM and Delta Danger Ceiling Checks
    for leg, v_delta in zip(proposal.legs, verified_deltas):
        action = str(leg.get("action") or leg.get("side") or "").upper()
        opt_type = str(leg.get("option_type") or "").upper()
        strike = float(leg.get("strike") or 0.0)

        # Rejection: Sold leg must NOT be ITM
        if action == "SELL" and underlying > 0:
            if opt_type == "CE" and strike < underlying:
                return ValidationResult(
                    is_valid=False,
                    rejection_reason=f"ITM short leg rejected: CE strike {strike} is below spot {underlying}."
                )
            elif opt_type == "PE" and strike > underlying:
                return ValidationResult(
                    is_valid=False,
                    rejection_reason=f"ITM short leg rejected: PE strike {strike} is above spot {underlying}."
                )

        # Danger ceiling check: BUY hedges (protective wings) are EXEMPT.
        # They reduce risk, not increase it. Only check SHORT legs.
        if action == "BUY":
            continue  # Skip delta danger ceiling for protective BUY wings

        if v_delta is not None and strat_upper:
            abs_delta = abs(float(v_delta))
            leg_role = "SHORT" if action == "SELL" else "LONG"
            _, _, danger_ceiling = delta_band(strat_upper, leg_role, symbol=base_sym, cfg=matrix_cfg)
            if abs_delta > danger_ceiling:
                return ValidationResult(
                    is_valid=False,
                    rejection_reason=f"Delta danger ceiling breached: {action} {strike} {opt_type} delta {abs_delta:.2f} > max allowed {danger_ceiling:.2f}."
                )

    # 3. Credit-to-width rule (When in enforce mode)
    if matrix_mode == "enforce" and strat_upper in ("BULL_PUT_SPREAD", "BEAR_CALL_SPREAD", "IRON_CONDOR"):
        net_credit = float(getattr(proposal, "net_credit", 0.0) or 0.0)
        max_loss_val = float(getattr(proposal, "max_loss", None) or getattr(proposal, "max_risk", 0.0) or 0.0)
        if net_credit > 0:
            total_width = (net_credit + max_loss_val) if max_loss_val > 0 else (min(wing_widths) if wing_widths else 0.0)
            if total_width > 0:
                credit_ratio = net_credit / total_width
                reject_below = float(matrix_cfg.get("credit_rules", {}).get("reject_below_ratio", 0.22))
                if credit_ratio < reject_below:
                    return ValidationResult(
                        is_valid=False,
                        rejection_reason=f"Credit ratio {credit_ratio*100:.1f}% below minimum {reject_below*100:.0f}% of wing width."
                    )

    # 4. Regime-cell structure check (enforce mode only)
    # Rejects LLM proposals whose structure is outside the allowed set for current
    # direction × vol regime. select_structure returns (recommended, allowed_list, reason).
    if matrix_mode == "enforce":
        try:
            from src.engine.decision_matrix import select_structure, vol_bucket
            from datetime import datetime
            import pytz as _pytz
            _IST = _pytz.timezone("Asia/Kolkata")
            _now_ist = datetime.now(_IST)
            regime_upper = str(market_regime or "").upper().strip()

            # Resolve direction from engine verdict (or HW neutral override / trending regime)
            if hw_neutral_override:
                _direction = "NEUTRAL"
            elif is_bullish_engine:
                _direction = "BULLISH"
            elif is_bearish_engine:
                _direction = "BEARISH"
            elif regime_upper == "TRENDING_UP":
                _direction = "BULLISH"
            elif regime_upper == "TRENDING_DOWN":
                _direction = "BEARISH"
            else:
                _direction = "NEUTRAL"

            _dte_val = dte if dte is not None else getattr(proposal, "days_to_expiry", None)
            if _dte_val is None:
                _expiry_str = str(
                    expiry
                    or (proposal.legs[0].get("expiry", "") if proposal.legs else "")
                    or ""
                ).strip()
                if _expiry_str:
                    try:
                        from src.engine.multileg_paper_trading import _dte_from_expiry
                        _dte_val = _dte_from_expiry(_expiry_str)
                    except Exception:
                        _dte_val = None

            _is_event = is_event_window_active(base_sym, now_ist=_now_ist, cfg=matrix_cfg)
            _ivp_val = ivp if ivp is not None else atm_iv_percentile(base_sym)
            _vol = vol_bucket(base_sym, ivp=_ivp_val, cfg=matrix_cfg)
            _recommended, _allowed, _reason = select_structure(
                direction=_direction,
                vol=_vol,
                dte=_dte_val,
                is_event=_is_event,
                symbol=base_sym,
                now_ist=_now_ist,
                cfg=matrix_cfg,
            )
            if _recommended is None:
                return ValidationResult(
                    is_valid=False,
                    rejection_reason=f"Structure '{strategy_type}' rejected: regime matrix NO_TRADE ({_reason})."
                )
            if strat_upper not in [s.upper() for s in _allowed]:
                return ValidationResult(
                    is_valid=False,
                    rejection_reason=(
                        f"Structure '{strategy_type}' is above regime cell — allowed for {_direction}/{_vol}: "
                        f"{_allowed}. ({_reason})"
                    )
                )
        except Exception as _sel_exc:
            _log.error("[validator] select_structure check failed in enforce mode (failing closed): %s", _sel_exc)
            return ValidationResult(
                is_valid=False,
                rejection_reason=f"Decision matrix enforcement check failed (fail-closed): {_sel_exc}"
            )

    return ValidationResult(is_valid=True)
