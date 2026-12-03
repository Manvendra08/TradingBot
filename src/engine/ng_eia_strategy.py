"""
Natural Gas EVENT Strategy (Thursday EIA surprise play).
"""

import logging
from datetime import datetime, timezone, timedelta
import pytz
import yfinance as yf
from src.models.schema import get_conn, get_open_paper_trade, insert_paper_trade, close_paper_trade
from src.engine.ng_risk_manager import check_ng_position_limit, check_ng_daily_loss_cap
from src.fetchers.eia_consensus_fetcher import (
    fetch_eia_weekly_data,
    store_eia_weekly_data,
    parse_bcf_value,
    fetch_complete_eia_dataset,
)
from config.settings import LOT_SIZES

log = logging.getLogger(__name__)
IST = pytz.timezone("Asia/Kolkata")

def force_close_eia_pre_print() -> None:
    """Closes all open Natural Gas trades ahead of scheduled EIA print."""
    open_trade = get_open_paper_trade("NATURALGAS")
    if not open_trade:
        return
        
    log.info("EIA pre-print flat protection: Force closing NATURALGAS trade #%s", open_trade["id"])
    
    # Get current price
    from src.fetchers.router import fetch_option_chain
    trade_expiry = open_trade.get("expiry")
    oc = fetch_option_chain("NATURALGAS", expiry=trade_expiry)
    underlying = oc.get("underlying_price") if oc else open_trade["entry_underlying"]
    
    exit_premium = None
    if open_trade.get("option_type") != "FUT":
        from src.engine.trade_plan import get_option_premium
        exit_premium = get_option_premium(
            "NATURALGAS",
            trade_expiry,
            float(open_trade.get("strike") or 0.0),
            open_trade.get("option_type") or "PE",
            option_rows=oc.get("options") if oc else None,
            underlying_price=underlying,
        )
    else:
        exit_premium = underlying

    close_paper_trade(
        open_trade["id"],
        datetime.now(timezone.utc).isoformat(),
        underlying,
        exit_premium,
        "CLOSED_MANUAL",
        "EIA Pre-print flat protection"
    )
    
    try:
        from src.alerts.telegram_dispatcher import send_text
        send_text(f"⚠️ **NG Pre-Print Force Close**\n"
                  f"• Closed trade #{open_trade['id']} at ₹{underlying:.2f} to protect against Thursday print volatility.")
    except Exception:
        pass

def fetch_eia_actual_fallback(expected_report_date: str | None = None) -> float | None:
    """Fallback: Scrape actual net change from official EIA page if release date matches."""
    try:
        import requests
        from bs4 import BeautifulSoup
        import re
        url = "https://ir.eia.gov/ngs/ngs.html"
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        r = requests.get(url, headers=headers, timeout=10)
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "html.parser")
            if expected_report_date:
                page_text = soup.get_text(" ", strip=True)
                rel_match = re.search(r"Released:\s*([A-Za-z]+\s+\d{1,2},\s+\d{4})", page_text)
                if not rel_match:
                    log.warning("EIA fallback scrape missing release date header — skipping.")
                    return None
                try:
                    parsed_rel = datetime.strptime(rel_match.group(1), "%B %d, %Y").strftime("%Y-%m-%d")
                except ValueError:
                    log.warning("EIA fallback scrape unparseable release date '%s' — skipping.", rel_match.group(1))
                    return None
                if parsed_rel != expected_report_date:
                    log.info(
                        "EIA fallback scrape date %s != expected %s — not yet published.",
                        parsed_rel, expected_report_date,
                    )
                    return None
            for tr in soup.find_all("tr"):
                cells = [td.get_text(strip=True) for td in tr.find_all(["td", "th"])]
                if cells and cells[0] == "Total":
                    numbers = []
                    for cell in cells[1:]:
                        cleaned = re.sub(r"[^\d.\-]", "", cell)
                        if cleaned:
                            try:
                                numbers.append(float(cleaned))
                            except ValueError:
                                pass
                    if len(numbers) >= 3:
                        return numbers[2]
    except Exception as e:
        log.warning("EIA fallback scrape failed: %s", e)
    return None

def get_pre_release_price() -> float | None:
    """Finds NATURALGAS price logged in database starting 20 minutes prior to EIA release IST today.
    
    Falls back to the most recent prior price if no pre-release snapshot exists,
    so the reaction-override gate can still evaluate post-EIA price moves.
    """
    now_ist = datetime.now(IST)
    from src.engine.time_guards import get_eia_schedule
    eia_sched = get_eia_schedule(now_ist)
    eia_h, eia_m = eia_sched["release_hour"], eia_sched["release_minute"]
    start_ist = now_ist.replace(hour=eia_h, minute=eia_m, second=0, microsecond=0) - timedelta(minutes=20)
    start_utc = start_ist.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT price FROM underlying_price 
            WHERE symbol = 'NATURALGAS' 
              AND fetched_at >= ? 
            ORDER BY fetched_at ASC 
            LIMIT 1
            """,
            (start_utc,)
        ).fetchone()
        if row:
            return float(row["price"])
        
        row = conn.execute(
            """
            SELECT price FROM underlying_price 
            WHERE symbol = 'NATURALGAS' 
            ORDER BY fetched_at DESC 
            LIMIT 1
            """
        ).fetchone()
        if row:
            return float(row["price"])
    return None

def calculate_nymex_5m_atr(period_days: int = 1) -> float:
    """Calculate 14-period ATR for NYMEX NG=F using 5-min candles."""
    try:
        df = yf.download("NG=F", period="1d", interval="5m", progress=False)
        if len(df) < 15:
            return 0.05 # safe fallback
        # Compute True Range
        df['H-L'] = df['High'] - df['Low']
        df['H-PC'] = abs(df['High'] - df['Close'].shift(1))
        df['L-PC'] = abs(df['Low'] - df['Close'].shift(1))
        df['TR'] = df[['H-L', 'H-PC', 'L-PC']].max(axis=1)
        # Compute ATR (Rolling mean of TR)
        df['ATR'] = df['TR'].rolling(14).mean()
        atr = df['ATR'].iloc[-1]
        if not atr or atr <= 0:
            return 0.05
        return float(atr)
    except Exception as e:
        log.warning("Failed to calculate ATR from yfinance: %s", e)
        return 0.05

def run_ng_eia_strategy(
    symbol: str,
    scan_context: dict,
    digest_id: str,
    intel: dict,
    ai_verdict=None,
) -> dict | None:
    """ Thursday EIA storage surprise play. """
    from config.settings import NG_STRATEGY_ENABLED, EIA_MIN_SURPRISE_BCF, EIA_NO_TRADE_BAND_BCF

    # A post-print price reaction is actionable even when the inventory surprise
    # is small, because the market can reprice on expectations, revisions, or
    # positioning that the headline storage delta does not capture.
    event_reaction_min_pct = 1.5
    
    if not NG_STRATEGY_ENABLED:
        return None
        
    now_ist = datetime.now(IST)
    from src.engine.time_guards import get_eia_schedule
    eia_sched = get_eia_schedule(now_ist)
    if not eia_sched["is_today"] or not eia_sched["is_post_release"]:
        return None

    from src.engine.ng_session_router import get_ng_regime
    regime, reason = get_ng_regime(now_ist)
    if regime != "EVENT":
        return None
        
    underlying = float((scan_context or {}).get("underlying") or 0.0)
    if underlying <= 0:
        return None
        
    # Get consensus from DB for scheduled report_date
    report_date = eia_sched["report_date"]
    consensus = None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT consensus_bcf FROM eia_consensus WHERE report_date = ?",
            (report_date,)
        ).fetchone()
        if row and row["consensus_bcf"] is not None:
            consensus = float(row["consensus_bcf"])
            
    # Try fetching consensus fresh if not found
    if consensus is None:
        log.info("EIA consensus not found in DB. Trying fresh fetch...")
        ff_data = fetch_eia_weekly_data()
        if ff_data:
            store_eia_weekly_data(ff_data)
            consensus = ff_data.get("consensus_bcf")
            
    if consensus is None:
        log.warning("EVENT Strategy skipped: No consensus storage estimate available.")
        return {"action": "HOLD", "reason": "EIA_NO_CONSENSUS"}
        
    # 1. Fetch complete official EIA dataset + consensus
    actual = None
    eia_full = fetch_complete_eia_dataset()
    if eia_full and eia_full.get("actual_bcf") is not None:
        actual = eia_full["actual_bcf"]
        if eia_full.get("consensus_bcf") is not None:
            consensus = eia_full["consensus_bcf"]
        store_eia_weekly_data(eia_full)
        
    # 2. Try date-verified fallback scrape from EIA site only post-release
    if actual is None and eia_sched.get("is_post_release"):
        actual = fetch_eia_actual_fallback(expected_report_date=report_date)
        
    if actual is None:
        log.info("EIA actual release not yet available. Retrying on next scan.")
        return {"action": "HOLD", "reason": "EIA actual release not yet available"}

    surprise = (actual - consensus) if consensus is not None else 0.0
    abs_surprise = abs(surprise)

    pre_price = get_pre_release_price()
    reaction_pct = (
        ((underlying - pre_price) / pre_price) * 100.0
        if pre_price and pre_price > 0
        else None
    )
    reaction_override = reaction_pct is not None and abs(reaction_pct) >= event_reaction_min_pct

    # Ensure DB is updated with latest actual & surprise
    with get_conn() as conn:
        conn.execute(
            "UPDATE eia_consensus SET actual_bcf=?, surprise_bcf=? WHERE report_date=?",
            (actual, surprise, report_date)
        )

    # Position check
    if not check_ng_position_limit():
        return {"action": "BLOCKED_RISK", "reason": "NG position limit hit"}
    if check_ng_daily_loss_cap():
        return {"action": "BLOCKED_RISK", "reason": "NG daily loss cap hit"}

    # Determine fundamental side using complete seasonal and 5-year average context
    macro_stance = eia_full.get("macro_stance", "NEUTRAL_BALANCED") if eia_full else "NEUTRAL_BALANCED"
    five_yr_avg = eia_full.get("five_year_avg_bcf") if eia_full else None
    five_yr_delta = (actual - five_yr_avg) if (five_yr_avg is not None and actual is not None) else surprise

    if reaction_override:
        # Strong confirmed market absorption overrides initial metrics
        side = "BUY" if reaction_pct > 0 else "SELL"
        log.info("EVENT Strategy: Market reaction override (%.2f%%) triggered -> %s", reaction_pct, side)
    elif macro_stance == "BULLISH_TIGHTENING":
        side = "BUY"
        log.info("EVENT Strategy: Fundamental stance BULLISH_TIGHTENING (Actual=%+.1f vs 5YrAvg=%+.1f, delta=%+.1f) -> BUY",
                 actual, five_yr_avg or 0, five_yr_delta)
    elif macro_stance == "BEARISH_LOOSENING":
        side = "SELL"
        log.info("EVENT Strategy: Fundamental stance BEARISH_LOOSENING (Actual=%+.1f vs 5YrAvg=%+.1f, delta=%+.1f) -> SELL",
                 actual, five_yr_avg or 0, five_yr_delta)
    elif macro_stance == "DIVERGENT_TACTICAL_RELIEF":
        # Immediate tactical relief bid on consensus beat; trade with surprise direction
        side = "BUY" if surprise < 0 else "SELL"
        log.info("EVENT Strategy: Fundamental stance DIVERGENT_TACTICAL_RELIEF (Surprise=%+.1f Bcf) -> %s", surprise, side)
    elif macro_stance == "DIVERGENT_MACRO_TIGHTENING":
        # Pullback on headline miss into underlying macro deficit
        side = "SELL" if surprise > 0 else "BUY"
        log.info("EVENT Strategy: Fundamental stance DIVERGENT_MACRO_TIGHTENING (Surprise=%+.1f Bcf) -> %s", surprise, side)
    else:
        # Neutral / balanced: respect consensus surprise if significant
        if abs_surprise < EIA_NO_TRADE_BAND_BCF and not reaction_override:
            log.info("EIA surprise (%+d Bcf) is within no-trade band (%d Bcf).", surprise, EIA_NO_TRADE_BAND_BCF)
            return {"action": "HOLD", "reason": f"EIA_NO_TRADE_BAND: surprise={surprise}"}

        if abs_surprise < EIA_MIN_SURPRISE_BCF and not reaction_override:
            log.info("EIA surprise (%+d Bcf) is below minimum threshold (%d Bcf).", surprise, EIA_MIN_SURPRISE_BCF)
            return {"action": "HOLD", "reason": f"EIA_BELOW_MIN_SURPRISE: surprise={surprise}"}

        side = "SELL" if surprise > 0 else "BUY"

    verdict = "SHORT" if side == "SELL" else "LONG"

    # Check confirmation: price must have moved in surprise direction vs pre-release
    if not pre_price:
        pre_price = underlying  # default

    price_confirmed = False
    if side == "BUY" and underlying > pre_price:
        price_confirmed = True
    elif side == "SELL" and underlying < pre_price:
        price_confirmed = True

    if not price_confirmed:
        log.info("EVENT entry blocked: No price confirmation. Price has not moved in surprise direction yet "
                 "(current=%g, pre-release=%g, side=%s)", underlying, pre_price, side)
        return {"action": "HOLD", "reason": f"No surprise direction confirmation (pre={pre_price:.2f}, current={underlying:.2f})"}
        
    # Sizing / Risk Stop
    # Stop distance = 0.6 * ATR(5m, 14) * USDINR
    from src.engine.parity_engine import _get_shoonya_usdinr, _get_yf_quote
    usdinr, _, _ = _get_shoonya_usdinr()
    if usdinr == 0:
        usdinr, _ = _get_yf_quote("INR=X")
    if usdinr == 0:
        usdinr = 83.5
        
    atr_usd = calculate_nymex_5m_atr()
    stop_distance_points = 0.6 * atr_usd * usdinr
    if stop_distance_points <= 1.0:
        stop_distance_points = 2.0  # minimum stop
        
    sl_underlying = underlying + stop_distance_points if side == "SELL" else underlying - stop_distance_points
    # Target = 2R reward target
    target_underlying = underlying - 2.0 * stop_distance_points if side == "SELL" else underlying + 2.0 * stop_distance_points
    
    from src.engine.capital_allocator import calculate_trade_lots

    lots = calculate_trade_lots(
        "NATURALGAS",
        underlying,
        side=side,
        is_paper=True,
        setup_type="NG_EVENT",
        option_type="FUT",
        sl_distance=stop_distance_points,
    )
    if lots <= 0:
        return {
            "action": "BLOCKED_RISK",
            "reason": "NG event entry blocked: Settings Cockpit lot size is 0 or risk sizing permits no lots",
        }
    
    opened_at = datetime.now(timezone.utc).isoformat()
    signal_key = f"NG_EVENT_{opened_at}_{side}"
    
    trade_data = {
        "opened_at": opened_at,
        "symbol": "NATURALGAS",
        "expiry": scan_context.get("futures_expiry"),
        "verdict_label": verdict,
        "side": side,
        "option_type": "FUT",
        "strike": None,
        "entry_underlying": underlying,
        "entry_premium": underlying,
        "sl_underlying": sl_underlying,
        "target_underlying": target_underlying,
        "lots": lots,
        "status": "OPEN",
        "reason": (
            f"NG EVENT {'price reaction' if reaction_override else 'surprise'} play | "
            f"actual={actual} (consensus={consensus}, surprise={surprise:+.1f} Bcf)"
        ),
        "digest_id": digest_id,
        "trade_status": "TRIGGERED_CORE",
        "setup_type": "NG_EVENT",
        "decision_reason": f"EIA surprise %+d Bcf triggers {side}",
        "confidence_score": 100,
        "entry_quality_score": 100,
        "trend_alignment_score": 100,
        "regime_score": 100,
        "signal_key": signal_key,
        "regime": "EVENT",
        "underlying": underlying
    }
    
    trade_id = insert_paper_trade(trade_data)
    if trade_id:
        log.info("Opened NG EVENT paper trade #%d | %s FUT %d lots at %g | SL %g, Tgt %g",
                 trade_id, side, lots, underlying, sl_underlying, target_underlying)
        try:
            from src.alerts.telegram_dispatcher import send_text
            send_text(f"🔥 **NG EVENT EIA Paper Trade OPENED**\n"
                      f"• Side: {side} FUT\n"
                      f"• Actual: {actual} | Consensus: {consensus}\n"
                      f"• Surprise: {surprise:+.1f} Bcf\n"
                      f"• Entry Price: ₹{underlying:.2f}\n"
                      f"• SL: ₹{sl_underlying:.2f} | Tgt: ₹{target_underlying:.2f}")
        except Exception:
            pass
        return {"action": "EXECUTED", "trade_id": trade_id, "reason": "EVENT trade opened"}
        
    return None

def check_ng_eia_exits_every_2_min() -> None:
    """Check exits for open EIA EVENT trades."""
    from config.symbol_classes import is_market_open
    from config.holidays import is_market_holiday
    from datetime import datetime, timezone, timedelta
    now_ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    if not is_market_open("NATURALGAS", now_ist) or is_market_holiday("NATURALGAS", now_ist):
        return

    open_trade = get_open_paper_trade("NATURALGAS")
    if not open_trade or open_trade.get("setup_type") != "NG_EVENT":
        return
        
    from src.fetchers.router import fetch_option_chain
    trade_expiry = open_trade.get("expiry")
    oc = fetch_option_chain("NATURALGAS", expiry=trade_expiry)
    underlying = oc.get("underlying_price") if oc else None
    if not underlying or underlying <= 0:
        return
        
    sl_ul = float(open_trade.get("sl_underlying") or 0)
    tgt_ul = float(open_trade.get("target_underlying") or 0)
    side = open_trade["side"]
    entry_und = float(open_trade["entry_underlying"])
    
    # ATR Stop loss & trailing SL logic
    # Trail to BE after +1R
    hit_sl = side == "BUY" and underlying <= sl_ul
    hit_sl = hit_sl or (side == "SELL" and underlying >= sl_ul)
    
    # Target check
    hit_target = side == "BUY" and underlying >= tgt_ul
    hit_target = hit_target or (side == "SELL" and underlying <= tgt_ul)
    
    # Trailing stop: check if we reached +1R and trail to breakeven
    r_dist = abs(entry_und - sl_ul)
    if r_dist > 0:
        r_current = (entry_und - underlying) / r_dist if side == "SELL" else (underlying - entry_und) / r_dist
        if r_current >= 1.0:
            # Trailed stop is breakeven
            if side == "BUY" and underlying <= entry_und:
                hit_sl = True
            elif side == "SELL" and underlying >= entry_und:
                hit_sl = True
                
    # Hard stop 90 min post-announcement (21:30 summer, 22:30 winter)
    now_ist = datetime.now(IST)
    from src.engine.time_guards import get_eia_announcement_time
    eia_h, eia_m = get_eia_announcement_time(now_ist)
    time_stop_dt = now_ist.replace(hour=eia_h, minute=eia_m, second=0, microsecond=0) + timedelta(minutes=90)
    is_time_stop = now_ist >= time_stop_dt
    
    exit_hit = hit_target or hit_sl or is_time_stop
    if exit_hit:
        status = "CLOSED"
        reason = ""
        if hit_target:
            status = "CLOSED_TARGET"
            reason = "EIA target hit (+2R)"
        elif hit_sl:
            status = "CLOSED_SL"
            reason = "EIA stop loss hit / breakeven trail hit"
        elif is_time_stop:
            reason = f"EIA hard time-stop {time_stop_dt.strftime('%H:%M')} IST"
            
        exit_premium = None
        if open_trade.get("option_type") != "FUT":
            from src.engine.trade_plan import get_option_premium
            exit_premium = get_option_premium(
                "NATURALGAS",
                trade_expiry,
                float(open_trade.get("strike") or 0.0),
                open_trade.get("option_type") or "PE",
                option_rows=oc.get("options") if oc else None,
                underlying_price=underlying,
            )
        else:
            exit_premium = underlying

        close_paper_trade(
            open_trade["id"],
            datetime.now(timezone.utc).isoformat(),
            underlying,
            exit_premium,
            status,
            reason
        )
        log.info("Closed NG EVENT paper trade #%d | reason: %s at price %g",
                 open_trade["id"], reason, underlying)
        try:
            from src.alerts.telegram_dispatcher import send_text
            send_text(f"🛑 **NG EVENT Paper Trade CLOSED**\n"
                      f"• Trade ID: #{open_trade['id']}\n"
                      f"• Reason: {reason}\n"
                      f"• Price: ₹{underlying:.2f}")
        except Exception:
            pass
