def estimate_short_option_margin(
    underlying: float,
    lot_size: int,
    lots: int = 1,
    premium: float = 0.0,
) -> float:
    """A16 & C9 FIX: Calculate realistic exchange SPAN + exposure margin for short options.

    Naked short options on NSE/BSE/MCX require approximately 10-14% of notional underlying value
    per lot (underlying * lot_size * 0.12). Premium-multiplier sizing (12 * premium) severely
    under-margined cheap OTM options by up to 50x.
    """
    notional_margin = float(underlying or 0.0) * int(lot_size or 1) * int(lots or 1) * 0.12
    min_premium_margin = float(premium or 0.0) * int(lot_size or 1) * int(lots or 1) * 2.0
    return max(notional_margin, min_premium_margin, 1000.0)


import concurrent.futures
import logging
from config.settings import LOT_SIZES
from config.runtime_config import load_runtime_config

log = logging.getLogger("nsebot.capital_allocator")

_MARGIN_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="margin_calc")

# Safety ceiling: auto-calculated lots will never exceed this value.
# Prevents runaway sizing on deep-OTM / very-low-premium options where
# (capital / premium) blows up to absurd lot counts.
_DEFAULT_MAX_AUTO_LOTS = 10

# M5 fix: SPAN+exposure margin multiplier for SELL legs.
# Actual SPAN+exposure margin for index/commodity options is typically 12-15x
# the premium collected.  Previous 10x caused over-allocation where the broker
# would reject orders due to insufficient margin.
# Increased to 12x as a safer baseline.  If broker margin API is available,
# the live margin requirement is preferred over this static estimate.
_SELL_MARGIN_PREMIUM_MULTIPLIER = 12.0

# Broker margin API timeout (seconds). If the call takes longer, fall back
# to the static multiplier above.
_BROKER_MARGIN_API_TIMEOUT = 3.0


def _base_symbol(symbol: str) -> str:
    return str(symbol or "").upper().strip().split()[0]


def _broker_mode_enabled(config: dict) -> bool:
    """Broker mode is on only when live broker trading is active (not shadow, not disabled, not paused)."""
    if config.get("live_shadow_mode", True):
        return False
    if config.get("live_broker_disabled", False):
        return False
    if config.get("trading_paused", False):
        return False
    return True



def _fetch_broker_margin_requirement(
    symbol: str,
    tradingsymbol: str,
    exchange: str,
    transaction_type: str,
    quantity: int,
    premium: float,
) -> float | None:
    """
    Try to fetch actual SPAN+exposure margin from Zerodha broker API.

    M5 fix: Uses the Kite margin calculator API when available to get the
    real margin requirement for SELL legs. Returns None if the API is
    unavailable, times out, or returns an error — callers should fall back
    to the static _SELL_MARGIN_PREMIUM_MULTIPLIER.

    Returns:
        Margin requirement in INR, or None on failure.
    """
    if transaction_type.upper() != "SELL":
        log.debug("%s: BUY leg — skipping broker margin API", symbol)
        return None

    from config.runtime_config import is_broker_trade_enabled
    if not is_broker_trade_enabled():
        return None

    try:
        from src.engine.live_trading import get_kite_client
        kite = get_kite_client()
        if not kite:
            return None

        # KiteConnect margin API: POST /margins/orders
        orders = [{
            "exchange": exchange,
            "tradingsymbol": tradingsymbol,
            "transaction_type": transaction_type,
            "variety": kite.VARIETY_REGULAR,
            "product": kite.PRODUCT_NRML,
            "order_type": kite.ORDER_TYPE_LIMIT,
            "quantity": quantity,
            "price": premium,
            "trigger_price": 0,
        }]

        future = _MARGIN_EXECUTOR.submit(kite.order_margins, orders)
        result = future.result(timeout=_BROKER_MARGIN_API_TIMEOUT)

        if result and isinstance(result, list) and len(result) > 0:
            margin_data = result[0]
            # Total margin = SPAN + exposure + option premium
            total = float(
                (margin_data.get("span") or 0)
                + (margin_data.get("exposure") or 0)
                + (margin_data.get("option_premium") or 0)
            )
            if total > 0:
                log.debug(
                    "%s: broker margin API returned ₹%.2f for %s %s (SPAN=%.0f + Exp=%.0f + Prem=%.0f)",
                    symbol, total, tradingsymbol, transaction_type,
                    margin_data.get("span", 0),
                    margin_data.get("exposure", 0),
                    margin_data.get("option_premium", 0),
                )
                return total
    except Exception as e:
        log.debug(
            "%s: broker margin API unavailable (%s), falling back to static multiplier",
            symbol, str(e)[:80],
        )

    return None


def _calculate_live_lots(
    symbol: str,
    entry_premium: float,
    side: str,
    config: dict,
    option_type: str | None = None,
    strike: float | None = None,
    sl_premium: float | None = None,
    sl_distance: float | None = None,
) -> int:
    """Live/broker lot sizing: per-symbol Setting Cockpit override, else risk-based auto-calc."""
    base = _base_symbol(symbol)

    symbol_lots = config.get("live_symbol_lots") or {}
    if base in symbol_lots and symbol_lots[base] is not None:
        lots = max(0, int(symbol_lots[base]))
        log.info("%s: using configured live_symbol_lots = %d lots", base, lots)
        return lots

    if not config.get("live_capital_per_trade_inr"):
        log.warning("%s: live_capital_per_trade_inr not set in runtime config, defaulting to ₹50,000", base)
    capital_per_trade = float(config.get("live_capital_per_trade_inr") or 50000.0)
    instrument_lot_size = LOT_SIZES.get(base, 1)

    if entry_premium <= 0:
        log.warning("%s: entry_premium <= 0, defaulting to 1 lot", base)
        return 1

    max_auto_lots = int(config.get("live_max_auto_lots") or _DEFAULT_MAX_AUTO_LOTS)

    if side.upper() == "SELL":
        # Try broker margin API first for actual SPAN+exposure margin only if broker trading is active.
        # Falls back to static multiplier if broker mode is off, unavailable, or times out.
        broker_margin = None
        if _broker_mode_enabled(config):
            try:
                from src.engine.symbol_resolver import resolve_instrument
                expiry = config.get("_current_expiry")  # Set by caller if available
                if expiry:
                    resolved_type = option_type if option_type in ("CE", "PE") else "FUT"
                    resolved_strike = float(strike or 0.0)
                    resolved = resolve_instrument(base, expiry, resolved_strike, resolved_type)
                    if resolved and resolved.get("tradingsymbol"):
                        broker_margin = _fetch_broker_margin_requirement(
                            symbol=base,
                            tradingsymbol=resolved["tradingsymbol"],
                            exchange=resolved.get("exchange", "NFO"),
                            transaction_type="SELL",
                            quantity=instrument_lot_size,
                            premium=entry_premium,
                        )
            except Exception as e:
                log.debug("%s: broker margin lookup failed: %s", base, e)

        if broker_margin and broker_margin > 0:
            effective_cost_per_lot = broker_margin
            log.debug(
                "%s: SELL leg — using broker margin API: ₹%.2f per lot",
                base, effective_cost_per_lot,
            )
        else:
            # A16 FIX: Notional-based margin (12% of underlying) instead of 12 * premium
            underlying_val = float(config.get("underlying") or strike or entry_premium * 100.0)
            effective_cost_per_lot = estimate_short_option_margin(
                underlying=underlying_val,
                lot_size=instrument_lot_size,
                lots=1,
                premium=entry_premium,
            )
            log.debug(
                "%s: SELL leg — notional-based margin cost/lot: ₹%.2f "
                "(underlying=%.2f, lot_size=%d, premium=%.2f)",
                base, effective_cost_per_lot, underlying_val, instrument_lot_size, entry_premium,
            )
    else:
        effective_cost_per_lot = entry_premium * instrument_lot_size

    calculated_margin_lots = int(capital_per_trade // effective_cost_per_lot)

    # Risk-based sizing: lots = floor(max_loss_per_trade / (SL_distance_premium × lot_size))
    # Capped strictly by capital/margin logic
    max_loss_per_trade = float(
        config.get("live_max_loss_per_trade_inr") or min(capital_per_trade * 0.20, 25000.0)
    )
    if sl_distance is None and sl_premium is not None and entry_premium > 0:
        sl_distance = abs(entry_premium - sl_premium)

    if sl_distance and sl_distance > 0:
        risk_lots = int(max_loss_per_trade // (sl_distance * instrument_lot_size))
        calculated = min(calculated_margin_lots, risk_lots)
        log.info(
            "%s: risk-based sizing: risk_lots=%d (max_loss=₹%.0f, sl_dist=%.2f, lot_size=%d) vs margin_lots=%d -> allowed %d lots",
            base, risk_lots, max_loss_per_trade, sl_distance, instrument_lot_size, calculated_margin_lots, calculated
        )
    else:
        calculated = calculated_margin_lots

    # A15 FIX: Return 0 when calculated is 0 (do not force 1 lot on capital/risk breach)
    if calculated <= 0:
        log.warning("%s: calculated lots is 0 — capital or risk allowance exhausted", base)
        return 0

    lots = min(calculated, max_auto_lots)

    if calculated > max_auto_lots:
        log.warning(
            "%s: auto-calc lots=%d exceeds cap=%d — clamped. "
            "Set live_max_auto_lots in runtime config to raise the ceiling intentionally.",
            base, calculated, max_auto_lots,
        )

    log.info(
        "%s: auto-calculated %d lots (capital: %g, premium: %g, lot_size: %d, "
        "side: %s, effective_cost/lot: %g, cap: %d)",
        base, lots, capital_per_trade, entry_premium, instrument_lot_size,
        side, effective_cost_per_lot, max_auto_lots,
    )
    return lots


def calculate_trade_lots(
    symbol: str,
    entry_premium: float,
    side: str = "BUY",
    is_paper: bool = False,
    pyramid_level: int = 1,
    setup_type: str | None = None,
    tranche_index: int = 0,
    option_type: str | None = None,
    strike: float | None = None,
    sl_premium: float | None = None,
    sl_distance: float | None = None,
) -> int:
    """
    Calculate the number of lots to trade for a symbol based on settings, risk limits, and premium.

    Paper trades (is_paper=True):
      - Broker mode ON (live_broker_disabled=False): mirror live_symbol_lots / live auto-calc.
      - Broker mode OFF: paper_symbol_lots per symbol, else global paper_lots (default 10).

    Live trades:
      - live_symbol_lots override, else risk-based auto-calc capped by capital.
      
    Pyramiding (pyramid_level > 1):
      - Scale down lots for subsequent entries (50% for level 2, 25% for level 3+).

    TFSS Tranche Sizing (setup_type="TFSS"):
      - Scale down lots per tranche index using TRANCHE_SEQUENCE (50%, 30%, 20%).
    """
    config = load_runtime_config()
    base = _base_symbol(symbol)

    if is_paper:
        broker_mode = _broker_mode_enabled(config)
        if broker_mode:
            # Broker mode ON: mirror live settings for paper trading
            lots = _calculate_live_lots(base, entry_premium, side, config, option_type, strike, sl_premium=sl_premium, sl_distance=sl_distance)
            log.debug("%s: paper trade (broker mode ON) — mirroring live lots=%d", base, lots)
        else:
            # Broker mode OFF: use paper-specific settings
            paper_symbol_lots = config.get("paper_symbol_lots") or {}
            if base in paper_symbol_lots:
                lots = max(0, int(paper_symbol_lots[base]))
                log.debug("%s: paper trade — using paper_symbol_lots=%d", base, lots)
            else:
                lots = max(1, int(config.get("paper_lots") or 10))
                log.debug("%s: paper trade — using global paper_lots=%d", base, lots)
    else:
        lots = _calculate_live_lots(base, entry_premium, side, config, option_type, strike, sl_premium=sl_premium, sl_distance=sl_distance)

    # Pyramiding Sizing (Flaw #10): Reduce size on scaling in
    original_lots = lots
    base_lots = lots
    if setup_type and "TFSS" in str(setup_type).upper():
        try:
            from config.trend_following_short_strangle import (
                TRANCHE_SEQUENCE,
                ENABLE_TFSS_TRANCHE_SCALING,
            )
            
            if not ENABLE_TFSS_TRANCHE_SCALING:
                log.info("%s: TFSS tranche scaling disabled — using 100%% base lot size %d", base, lots)
            else:
                # Settings Cockpit lot controls are authoritative for TFSS.  Preserve
                # risk-based sizing only when no configured quantity exists (legacy
                # or incomplete configs), then apply the configured tranche sequence.
                configured_lots = None
                if is_paper:
                    if _broker_mode_enabled(config):
                        configured_lots = (config.get("live_symbol_lots") or {}).get(base)
                    else:
                        configured_lots = (config.get("paper_symbol_lots") or {}).get(base)
                        if configured_lots is None:
                            configured_lots = config.get("paper_lots")
                else:
                    configured_lots = (config.get("live_symbol_lots") or {}).get(base)

                if configured_lots is not None:
                    base_lots = max(0, int(configured_lots))
                    log.info("%s: TFSS using configured Settings Cockpit base size=%d lots", base, base_lots)
                elif tranche_index > 0:
                    # Legacy fallback for configs without a symbol override: anchor
                    # later tranches to the already-open first tranche size.
                    from src.models.schema import get_read_conn
                    from datetime import datetime
                    from config.settings import IST

                    today_str = datetime.now(IST).strftime("%Y-%m-%d")
                    leg_group_id = f"{base}:{datetime.now(IST).strftime('%Y%m%d')}:TFSS"
                    table_name = "paper_trades" if is_paper else "live_trades"
                    with get_read_conn() as conn:
                        row = conn.execute(
                            f"SELECT lots FROM {table_name} WHERE leg_group_id=? AND tranche_index=0 ORDER BY id ASC LIMIT 1",
                            (leg_group_id,),
                        ).fetchone()
                        if not row:
                            row = conn.execute(
                                f"SELECT lots FROM {table_name} WHERE symbol LIKE ? AND setup_type LIKE '%TFSS%' AND (opened_at >= ? OR opened_at >= ?) ORDER BY id ASC LIMIT 1",
                                (f"{base}%", f"{today_str} 00:00:00", f"{today_str}T00:00:00"),
                            ).fetchone()
                        if row:
                            base_lots = int(row["lots"]) / TRANCHE_SEQUENCE[0]
                            log.debug(
                                "%s: tranche_index %d anchored to first TFSS tranche base %.2f lots",
                                base,
                                tranche_index,
                                base_lots,
                            )

                idx = min(max(0, tranche_index), len(TRANCHE_SEQUENCE) - 1)
                scale = TRANCHE_SEQUENCE[idx]
                lots = 0 if base_lots <= 0 else max(1, int(base_lots * scale + 0.5))

                if lots == original_lots:
                    log.warning("%s: TFSS tranche index %d scale-down (%.0f%%) had no effect because lot count is %d", base, tranche_index, scale * 100, lots)
                else:
                    log.info("%s: TFSS tranche index %d — scaling configured base to %d lots (%.0f%%)", base, tranche_index, lots, scale * 100)
        except Exception as exc:
            log.warning("%s: TFSS tranche lot scaling failed: %s", base, exc)
    elif pyramid_level == 2:
        lots = 0 if lots <= 0 else max(1, int(lots * 0.5))
        if lots == original_lots:
            log.warning("%s: Pyramiding level 2 scale-down to 50%% had no effect because lot count is %d", base, lots)
        else:
            log.info("%s: Pyramiding level 2 — scaling lot size to %d (50%%)", base, lots)
    elif pyramid_level >= 3:
        lots = 0 if lots <= 0 else max(1, int(lots * 0.25))
        if lots == original_lots:
            log.warning("%s: Pyramiding level %d scale-down to 25%% had no effect because lot count is %d", base, pyramid_level, lots)
        else:
            log.info("%s: Pyramiding level %d — scaling lot size to %d (25%%)", base, pyramid_level, lots)
 
    return lots

def calculate_multileg_lots(
    symbol: str,
    strategy_type: str,
    max_loss_per_lot: float,
    underlying: float,
    capital: float | None = None,
    daily_atr: float = 0.0,
    config: dict | None = None,
) -> int:
    """
    Sizing from max loss per Decision Matrix specification:
    lots = floor(min(capital_cap, gap_stress_cap) / max_loss_per_lot)
    0 lots -> NO_TRADE
    """
    from config.decision_matrix_loader import load_decision_matrix
    dm_cfg = load_decision_matrix(symbol)
    stops_targets = dm_cfg.get("stops_targets", {})
    from config.runtime_config import get_capital_cap_pct, get_total_capital
    cap_val = stops_targets.get("capital_cap_pct")
    if cap_val is not None:
        cap_pct = float(cap_val)
        if cap_pct > 1.0:
            cap_pct /= 100.0
    else:
        cap_pct = get_capital_cap_pct()

    gap_val = stops_targets.get("gap_stress_pct") or stops_targets.get("gap_stress_cap_pct")
    if gap_val is not None:
        gap_stress_pct = float(gap_val)
        if gap_stress_pct > 1.0:
            gap_stress_pct /= 100.0
    else:
        gap_stress_pct = cap_pct

    if capital is None or capital <= 0:
        if config is None:
            config = load_runtime_config()
        capital = float(config.get("total_capital") or get_total_capital())

    capital_cap = capital * cap_pct
    gap_stress_cap = capital * gap_stress_pct

    base = _base_symbol(symbol)
    lot_size = LOT_SIZES.get(base, 1)

    # For undefined risk (strangle/straddle), compute potential loss on a 2x daily ATR gap
    is_undefined_risk = strategy_type in ("SHORT_STRANGLE", "SHORT_STRADDLE", "CUSTOM")
    if is_undefined_risk and daily_atr > 0:
        gap_loss_per_lot = (2.0 * daily_atr) * lot_size
        effective_loss_per_lot = max(max_loss_per_lot, gap_loss_per_lot)
    else:
        effective_loss_per_lot = max_loss_per_lot

    if effective_loss_per_lot <= 0:
        return 0

    allowed_loss = min(capital_cap, gap_stress_cap)
    lots = int(allowed_loss // effective_loss_per_lot)
    return max(0, lots)


def calculate_future_lots(
    sl_distance: float,
    lot_size: int,
    capital: float,
    budget_pct: float = 0.75,
    min_lots: int = 2,
    max_risk_mult: float = 1.25,
) -> tuple[int, str | None]:
    """
    Calculate position size in lots for stock futures swing trades.
    Enforces Section 5:
    - lots = max(min_lots, floor(risk_budget / (sl_distance * lot_size)))
    - risk_budget = capital * (budget_pct / 100)
    - If total risk(lots) > max_risk_mult * risk_budget: skips with MIN_LOTS_BREACH.
    """
    if sl_distance <= 0 or lot_size <= 0 or capital <= 0:
        return 0, "INVALID_INPUTS"

    risk_budget = capital * (budget_pct / 100.0)
    hard_risk_cap = risk_budget * max_risk_mult
    risk_per_lot = sl_distance * lot_size

    if risk_per_lot <= 0:
        return 0, "INVALID_RISK"

    calculated_lots = int(risk_budget // risk_per_lot)
    lots = max(min_lots, calculated_lots)

    total_risk = lots * risk_per_lot
    if total_risk > hard_risk_cap:
        return 0, "MIN_LOTS_BREACH"

    return lots, None


def split_lots(n: int) -> tuple[int, int]:
    """
    Split lots for two-tier profit target (T1 and T2).
    - T1 leg = floor(n / 2)
    - T2 leg = n - floor(n / 2)
    With n >= 2, both legs are guaranteed non-empty.
    """
    if n <= 1:
        return 1, max(0, n - 1)
    t1_lots = n // 2
    t2_lots = n - t1_lots
    return t1_lots, t2_lots

