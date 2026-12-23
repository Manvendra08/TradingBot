from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import pytz

if TYPE_CHECKING:
    from kiteconnect import KiteConnect

from config.runtime_config import load_runtime_config
from src.engine.direct_kite_safety import (
    DIRECT_KITE,
    broker_exit_product,
    direct_exit_enabled,
    effective_exit_limits,
    futures_exit_quote,
)
from config.settings import LOT_SIZES, MIN_ENTRY_QUALITY_CORE, REVERSAL_MIN_CONFIDENCE
from config.symbol_classes import get_kite_exchange, get_symbol_class, market_window
from src.engine.capital_allocator import calculate_trade_lots
from src.engine.entry_quality import calculate_entry_quality
from src.engine.paper_plan import (
    build_paper_trade_plan,
    is_bearish_verdict,
    is_bullish_verdict,
    mcx_option_liquidity_ok,
)

# Phase 0: ML feature snapshot builder (shared with paper_trading)
from src.engine.paper_trading import _build_ml_feature_snapshot
from src.engine.risk_engine import check_live_risk_limits
from src.engine.symbol_resolver import get_expiry_for_tradingsymbol, resolve_instrument
from src.engine.trade_decision import make_trade_decision
from src.engine.trend_analysis import get_trend_alignment_score
from src.engine.verdict_sets import is_bearish, is_bullish
from src.models.schema import (
    close_live_trade,
    get_broker_config,
    get_latest_snapshots_for_symbol,
    get_open_live_timeframe_trades,
    get_open_live_trade,
    insert_live_trade,
    update_live_trade_entry,
)

log = logging.getLogger("nsebot.live_trading")
IST = pytz.timezone("Asia/Kolkata")


def _is_market_open(symbol: str) -> bool:
    now = datetime.now(IST)
    open_t, close_t, days = market_window(symbol)
    if now.weekday() not in days:
        return False
    from config.holidays import is_market_holiday

    if is_market_holiday(symbol, now):
        return False
    t = now.strftime("%H:%M")
    return open_t <= t <= close_t


_get_exchange = get_kite_exchange

import threading

_cached_kite_client = None
_cached_access_token = None
_cached_user_name = None
_profile_failure_ts = 0.0
_PROFILE_FAILURE_COOLDOWN_SECONDS = 30.0
_kite_client_lock = threading.RLock()


def clear_kite_client_cache() -> None:
    global \
        _cached_kite_client, \
        _cached_access_token, \
        _cached_user_name, \
        _profile_failure_ts
    with _kite_client_lock:
        _cached_kite_client = None
        _cached_access_token = None
        _cached_user_name = None
        _profile_failure_ts = 0.0


def get_cached_user_name() -> str | None:
    global _cached_user_name, _cached_kite_client, _profile_failure_ts
    if _cached_user_name:
        return _cached_user_name
    now = datetime.now(timezone.utc).timestamp()
    if (
        _profile_failure_ts
        and (now - _profile_failure_ts) < _PROFILE_FAILURE_COOLDOWN_SECONDS
    ):
        return None
    client = _cached_kite_client or get_kite_client()
    if client:
        # Fetch profile asynchronously in background to avoid blocking server endpoints
        def _bg_fetch_profile(cl):
            global _cached_user_name, _profile_failure_ts
            try:
                prof = cl.profile()
                # BUG-H04 FIX: Use lock when writing to globals to prevent race conditions
                # when multiple threads call get_cached_user_name() simultaneously
                with _kite_client_lock:
                    _cached_user_name = prof.get("user_name")
                    _profile_failure_ts = 0.0
            except Exception as ex:
                with _kite_client_lock:
                    _profile_failure_ts = datetime.now(timezone.utc).timestamp()
                log.debug("Background Zerodha profile fetch failed: %s", ex)

        t = threading.Thread(target=_bg_fetch_profile, args=(client,), daemon=True)
        t.start()
    return _cached_user_name


def _get_public_ip() -> str:
    import urllib.request

    try:
        with urllib.request.urlopen("https://api.ipify.org", timeout=3) as response:
            return response.read().decode("utf-8").strip()
    except Exception:
        try:
            with urllib.request.urlopen(
                "https://ifconfig.me/ip", timeout=3
            ) as response:
                return response.read().decode("utf-8").strip()
        except Exception:
            return "unknown"


def _handle_kite_ip_error(e: Exception) -> None:
    msg = str(e)
    if any(
        keyword in msg
        for keyword in [
            "No IPs configured",
            "Add allowed IPs",
            "static-ip",
            "IP whitelist",
            "unauthorized IP",
        ]
    ):
        try:
            public_ip = _get_public_ip()
            log.error(
                "\n============================================================\n"
                "🚨 ZERODHA KITE IP ERROR DETECTED 🚨\n"
                "Your public IP: %s\n"
                "Zerodha requires you to whitelist this IP on the Kite developer console.\n"
                "To resolve this for FREE ($0 cost):\n"
                "1. Log in to your Zerodha Developer Console (https://developers.kite.trade)\n"
                "2. Go to Profile -> IP Whitelist (top right menu)\n"
                "3. Add your current public IP: %s\n"
                "4. Click 'Update' (usually allows 1 change per week)\n"
                "============================================================\n",
                public_ip,
                public_ip,
            )
        except Exception as err:
            log.warning(
                "Failed to auto-resolve public IP for Kite error helper: %s", err
            )


def _kite_host_reachable() -> bool:
    """Quick DNS check: can we resolve api.kite.trade?"""
    import socket

    try:
        socket.getaddrinfo("api.kite.trade", 443, socket.AF_INET, socket.SOCK_STREAM)
        return True
    except socket.gaierror:
        log.debug(
            "get_kite_client: api.kite.trade DNS resolution failed — network unreachable"
        )
        return False


def get_kite_client() -> KiteConnect | None:
    global _cached_kite_client, _cached_access_token
    with _kite_client_lock:
        if not _kite_host_reachable():
            _cached_kite_client = None
            _cached_access_token = None
            return None

        config = get_broker_config()
        if not config or not config.get("api_key") or not config.get("access_token"):
            _cached_kite_client = None
            _cached_access_token = None
            return None

        from src.services.zerodha_auth import is_token_valid, invalidate_token

        if not is_token_valid():
            _cached_kite_client = None
            _cached_access_token = None
            return None

        db_token = config.get("access_token")
        # Reuse cached client if access token matches active DB token and object state
        if (
            _cached_kite_client
            and _cached_access_token == db_token
            and getattr(_cached_kite_client, "access_token", None) == db_token
        ):
            return _cached_kite_client

        try:
            from kiteconnect import KiteConnect
            from kiteconnect.exceptions import TokenException

            kite = KiteConnect(api_key=config["api_key"])
            kite.set_access_token(config["access_token"])

            # Mount resilient TLS adapter with pool-eviction retry logic
            try:
                from src.utils.tls_adapter import mount_resilient_tls

                mount_resilient_tls(kite.reqsession)
            except Exception as e:
                log.warning("Failed to configure TLS adapter: %s", e)

            # Verify access_token validity against Zerodha API
            try:
                kite.profile()
            except Exception as e:
                log.warning("Kite session verification failed (%s)", type(e).__name__)
                if isinstance(e, TokenException) and (get_broker_config() or {}).get("access_token") == db_token:
                    invalidate_token()
                _cached_kite_client = None
                _cached_access_token = None
                return None

            _cached_kite_client = kite
            _cached_access_token = config["access_token"]

            return kite
        except Exception as e:
            _handle_kite_ip_error(e)
            log.exception("Failed to initialize Kite client")
            _cached_kite_client = None
            _cached_access_token = None
            return None


# Unified helpers imported from src.engine.trade_plan
from src.engine.trade_plan import (
    calculate_buy_sl_target,
    calculate_sell_sl_target,
    convert_underlying_sl_to_premium,
)
from src.engine.trade_plan import (
    get_option_premium as _get_option_premium,
)
from src.engine.trade_plan import (
    parse_verdict_and_confidence as _parse_verdict_and_confidence,
)


def _is_reversal_against_open_trade(
    open_trade: dict,
    verdict: str,
    confidence: int,
    symbol: str = "",
    option_type: str = "",
    strike: float = 0.0,
    ctx: dict | None = None,
) -> bool:
    """
    Return True only when a genuinely strong reversal signal contradicts the
    open trade direction.

    Aligned with paper_trading._is_reversal_against_open_trade (Fix C1):
      1. confidence >= REVERSAL_MIN_CONFIDENCE (default 75)
      2. entry_quality >= MIN_ENTRY_QUALITY_CORE (default 60)
      3. trend_alignment score <= 40 (trend no longer supports open direction)
    """
    # Guard 1: confidence threshold
    if confidence < REVERSAL_MIN_CONFIDENCE:
        log.debug(
            "%s: live reversal guard — confidence %d < REVERSAL_MIN_CONFIDENCE %d, ignoring.",
            symbol,
            confidence,
            REVERSAL_MIN_CONFIDENCE,
        )
        return False

    # Guard 2: entry quality (requires genuine setup, not noise)
    # BUG-M15 FIX: Add early None check for ctx before any usage
    if ctx is None:
        return False

    if ctx and option_type and strike:
        entry_quality, entry_reasons = calculate_entry_quality(
            symbol, option_type, strike, ctx
        )
        if entry_quality < MIN_ENTRY_QUALITY_CORE:
            log.debug(
                "%s: live reversal guard — entry_quality %d < MIN_ENTRY_QUALITY_CORE %d (%s), ignoring.",
                symbol,
                entry_quality,
                MIN_ENTRY_QUALITY_CORE,
                entry_reasons,
            )
            return False

    # Guard 3: trend alignment (ensure trend has actually shifted)
    trend_alignment = get_trend_alignment_score(symbol, verdict)
    if trend_alignment > 40:
        log.debug(
            "%s: live reversal guard — trend_alignment %d > 40, trend still supports open direction.",
            symbol,
            trend_alignment,
        )
        return False

    # Directional check: reversal must be against open trade
    ot = str(open_trade.get("option_type") or "").upper()
    side = str(open_trade.get("side") or "BUY").upper()

    is_open_bullish = (side == "BUY" and ot == "CE") or (side == "SELL" and ot == "PE")
    is_open_bearish = (side == "BUY" and ot == "PE") or (side == "SELL" and ot == "CE")

    new_is_bullish = is_bullish(verdict)
    new_is_bearish = is_bearish(verdict)

    if is_open_bullish and new_is_bearish:
        log.info(
            "%s: valid live reversal — closing bullish trade on bearish signal (conf=%d).",
            symbol,
            confidence,
        )
        return True
    if is_open_bearish and new_is_bullish:
        log.info(
            "%s: valid live reversal — closing bearish trade on bullish signal (conf=%d).",
            symbol,
            confidence,
        )
        return True

    return False


# _parse_verdict_and_confidence imported from trade_plan (see above)


def _trade_plan_from_verdict(verdict: str, confidence: int, ctx: dict) -> dict | None:
    plan = build_paper_trade_plan(verdict, confidence, ctx)
    if not plan:
        return None

    expiry = ctx.get("expiry", "")
    symbol = ctx.get("symbol", "")
    option_rows = ctx.get("option_rows") or []
    strike = float(plan["strike"])
    option_type = str(plan["option_type"])
    side = plan.get("side", "BUY")

    underlying = float(ctx.get("underlying") or plan.get("entry_underlying") or 0)

    if option_type == "FUT":
        entry_premium = underlying
    else:
        entry_premium = _get_option_premium(
            symbol, expiry, strike, option_type, option_rows
        )
        if entry_premium is None or entry_premium <= 0:
            log.warning(
                "%s: failed to resolve option premium for strike %g, type %s",
                symbol,
                strike,
                option_type,
            )
            return None

    # C4: Use ATR-based underlying SL/Target (unified via trade_plan.py)
    from config.symbol_classes import get_strike_step

    step = float(get_strike_step(symbol) or 50)
    option_type = str(plan.get("option_type", "CE")).upper()
    if side == "SELL":
        sl_ul, tgt_ul = calculate_sell_sl_target(
            entry_premium, underlying, ctx, step, option_type=option_type
        )
    else:
        sl_ul, tgt_ul = calculate_buy_sl_target(
            entry_premium, underlying, ctx, step, option_type=option_type
        )

    if sl_ul is None or tgt_ul is None:
        return None

    plan["sl_underlying"] = sl_ul
    plan["target_underlying"] = tgt_ul

    # Convert underlying distances to premium equivalents for GTT/polling
    sl_premium, target_premium = convert_underlying_sl_to_premium(
        underlying, sl_ul, tgt_ul, entry_premium, side, option_type, strike, option_rows
    )
    if side == "SELL" and option_type in ("CE", "PE") and sl_premium is not None:
        sl_premium = min(float(sl_premium), round(entry_premium * 1.35, 2))

    plan["entry_premium"] = entry_premium
    plan["sl_premium"] = sl_premium
    plan["target_premium"] = target_premium
    return plan


def _bg_pending_gtt_placer(
    kite,
    inserted_id: int,
    symbol: str,
    exchange: str,
    tradingsymbol: str,
    side: str,
    quantity: int,
    sl_trigger: float,
    target_trigger: float,
    sl_limit: float,
    target_limit: float,
    entry_premium: float,
    shadow_mode: bool,
) -> None:
    import time

    log.info(
        "%s: Spawned background GTT placer for pending order of trade id %d",
        symbol,
        inserted_id,
    )
    start_time = time.time()
    while time.time() - start_time < 300:
        time.sleep(5)
        try:
            trade = _latest_live_trade(inserted_id)
            if not trade or trade.get("status") != "OPEN":
                log.info(
                    "%s: Trade %d is no longer OPEN. Exiting background GTT thread.",
                    symbol,
                    inserted_id,
                )
                return

            if trade.get("broker_status") == "COMPLETE" and trade.get("gtt_order_id"):
                log.info(
                    "%s: Trade %d already has GTT. Exiting background GTT thread.",
                    symbol,
                    inserted_id,
                )
                return

            broker_order_id = trade.get("broker_order_id")
            if not broker_order_id:
                continue

            b_status, b_msg = confirm_order_fill(kite, broker_order_id, shadow_mode)
            if b_status == "COMPLETE":
                log.info(
                    "%s: Pending trade filled in background! Placing GTT...", symbol
                )
                # Atomic claim to prevent duplicate GTT placement race (Finding B22)
                claimed = False
                try:
                    with get_conn() as conn:
                        cur = conn.execute(
                            "UPDATE live_trades SET gtt_order_id='PLACING' WHERE id=? AND (gtt_order_id IS NULL OR gtt_order_id='')",
                            (inserted_id,),
                        )
                        claimed = cur.rowcount == 1
                except Exception as ce:
                    log.warning("%s: Failed to claim GTT lock for trade #%s: %s", symbol, inserted_id, ce)
                if not claimed:
                    log.info("%s: Trade %d GTT already claimed/placed. Exiting thread.", symbol, inserted_id)
                    return

                try:
                    gtt_order_id = place_kite_gtt(
                        kite,
                        symbol,
                        exchange,
                        tradingsymbol,
                        "SELL" if side == "BUY" else "BUY",
                        quantity,
                        [sl_trigger, target_trigger],
                        [sl_limit, target_limit],
                        entry_premium,
                        shadow_mode,
                    )
                    update_live_trade_entry(
                        inserted_id,
                        broker_status="COMPLETE",
                        broker_message="Filled and GTT placed in background",
                        gtt_order_id=gtt_order_id,
                        exit_mode="GTT",
                    )
                    from src.alerts.telegram_dispatcher import send_text

                    send_text(
                        f"🤖 **[LIVE]** Background GTT Placed for `{symbol}` after pending fill. GTT ID: `{gtt_order_id}`"
                    )
                    return
                except Exception as gtt_exc:
                    log.warning("%s: Background GTT placement failed for trade #%s: %s", symbol, inserted_id, gtt_exc)
                    try:
                        with get_conn() as conn:
                            conn.execute(
                                "UPDATE live_trades SET gtt_order_id=NULL WHERE id=? AND gtt_order_id='PLACING'",
                                (inserted_id,),
                            )
                    except Exception as revert_err:
                        log.warning("%s: Failed to revert GTT lock for trade #%s: %s", symbol, inserted_id, revert_err)
                    return
            elif b_status in ("REJECTED", "CANCELLED"):
                log.info(
                    "%s: Pending trade %s in background. Cleaning up...",
                    symbol,
                    b_status,
                )
                update_live_trade_entry(
                    inserted_id,
                    status="REJECTED",
                    broker_status=b_status,
                    broker_message=b_msg,
                    reason=f"Order {b_status.lower()} in background check",
                )
                return
        except Exception as ex:
            log.warning("%s: Error in background GTT placer: %s", symbol, ex)
    log.warning(
        "%s: Background GTT placer for trade %d timed out after 5 minutes.",
        symbol,
        inserted_id,
    )


def _resolve_trade_quantity(symbol: str, lots: int, resolved: dict | None) -> int:
    lot_multiplier = (resolved or {}).get("lot_size") or LOT_SIZES.get(symbol, 1)
    return int(lots * lot_multiplier)


def _reject_fallback_instrument(
    symbol: str, resolved: dict | None, shadow_mode: bool
) -> str | None:
    if shadow_mode:
        return None
    if not resolved or not resolved.get("tradingsymbol"):
        return "Failed to resolve Kite tradingsymbol"
    if not resolved.get("instrument_token"):
        return f"Kite instrument cache miss for {symbol}; refusing live broker order on fallback tradingsymbol"
    return None


def place_kite_order(
    kite,
    symbol: str = "",
    exchange: str = "NFO",
    tradingsymbol: str = "",
    transaction_type: str = "BUY",
    quantity: int = 1,
    shadow_mode: bool = False,
    expected_price: float = 0.0,
    tick_size: float = 0.05,
    is_hedge: bool = False,
    dte: int | None = None,
    marketable: bool = False,
    lot_size: int | None = None,
    product: str | None = None,
    **kwargs,
) -> str:
    # ── Fat-Finger & Quantity Sanity Pre-Flight Guard ─────────────────
    if not isinstance(quantity, (int, float)) or quantity <= 0:
        err_msg = f"Refusing order for {exchange}:{tradingsymbol}: invalid quantity={quantity} (must be > 0)"
        log.error(err_msg)
        raise ValueError(err_msg)

    quantity = int(quantity)
    try:
        from config.settings import LOT_SIZES
        from config.runtime_config import load_runtime_config
        base_sym = str(symbol or "").upper().split()[0]
        if not base_sym and tradingsymbol:
            ts_upper = tradingsymbol.upper()
            for s in ("BANKNIFTY", "NIFTY", "NATURALGAS", "CRUDEOIL", "GOLD", "SILVER", "SENSEX", "MIDCPNIFTY"):
                if ts_upper.startswith(s):
                    base_sym = s
                    break
        resolved_lot = int(lot_size) if lot_size and int(lot_size) > 0 else 0
        if resolved_lot <= 0:
            resolved_lot = int(LOT_SIZES.get(symbol, LOT_SIZES.get(base_sym, 0)) or 0)
        if resolved_lot <= 0 and exchange == "NFO" and tradingsymbol:
            try:
                from src.fetchers.kite_fetcher import get_kite_data_client
                ts_upper = tradingsymbol.upper()
                for inst in get_kite_data_client().get_instruments("NFO"):
                    if str(inst.get("tradingsymbol", "")).upper() == ts_upper:
                        resolved_lot = int(inst.get("lot_size") or 0)
                        break
            except Exception:
                pass
        effective_lot_size = resolved_lot if resolved_lot > 0 else 1
        cfg = load_runtime_config()
        max_lots = int(cfg.get("live_max_lots_per_order") or 25)
        max_allowed_qty = max_lots * effective_lot_size
        if quantity > max_allowed_qty:
            err_msg = (
                f"FAT-FINGER GUARD: Order quantity {quantity} for {exchange}:{tradingsymbol} "
                f"exceeds maximum allowed {max_allowed_qty} ({max_lots} lots of {effective_lot_size}). Order rejected."
            )
            log.critical(err_msg)
            raise ValueError(err_msg)
    except ValueError:
        raise
    except Exception as e:
        log.warning("Fat-finger quantity check encountered non-fatal error: %s", e)

    if shadow_mode:
        import uuid

        sh_id = f"sh-ord-{uuid.uuid4().hex[:8]}"
        log.info(
            "[SHADOW] Suppressed order placement for %s:%s Qty=%d, generated ID: %s",
            exchange,
            tradingsymbol,
            quantity,
            sh_id,
        )
        return sh_id
    try:
        # Kite API rejects bare MARKET orders on F&O options. Use LIMIT with a price buffer
        # to simulate market execution. Fetch quote/depth, apply slippage buffer.
        full_symbol = f"{exchange}:{tradingsymbol}"
        ltp = None
        best_bid = None
        best_ask = None
        preflight_limit = kwargs.get("stockfut_entry_limit")
        if preflight_limit is None:
            preflight_limit = kwargs.get("stockfut_exit_limit")
        if preflight_limit is not None:
            from math import isfinite

            limit_price = float(preflight_limit)
            if not isfinite(limit_price) or limit_price <= 0:
                raise ValueError(f"Invalid preflighted price for {full_symbol}")
            order_kwargs: dict[str, Any] = {}
            if kwargs.get("stockfut_order_tag"):
                order_kwargs["tag"] = kwargs["stockfut_order_tag"]
            return kite.place_order(
                variety=kite.VARIETY_REGULAR, exchange=exchange, tradingsymbol=tradingsymbol,
                transaction_type=transaction_type, quantity=quantity,
                product=product if product is not None else kite.PRODUCT_NRML,
                order_type=kite.ORDER_TYPE_LIMIT, price=limit_price,
                **order_kwargs,
            )

        # 1. First attempt full quote to retrieve order book depth (bid/ask)
        try:
            q_res = kite.quote(full_symbol)
            if isinstance(q_res, dict) and full_symbol in q_res:
                q_data = q_res[full_symbol]
                ltp = float(q_data.get("last_price") or 0.0) or None
                depth = q_data.get("depth") or {}
                buy_depth = depth.get("buy") or []
                sell_depth = depth.get("sell") or []
                if buy_depth and isinstance(buy_depth, list) and len(buy_depth) > 0:
                    top_buy = float(buy_depth[0].get("price") or 0.0)
                    if top_buy > 0:
                        best_bid = top_buy
                if sell_depth and isinstance(sell_depth, list) and len(sell_depth) > 0:
                    top_sell = float(sell_depth[0].get("price") or 0.0)
                    if top_sell > 0:
                        best_ask = top_sell
        except Exception as qe:
            log.debug("kite.quote failed for %s, falling back to kite.ltp: %s", full_symbol, qe)

        # 2. If LTP not found from quote, fallback to kite.ltp
        if ltp is None or ltp <= 0:
            try:
                quote = kite.ltp(full_symbol)
                if isinstance(quote, dict):
                    instr_dict = quote.get(full_symbol)
                    if isinstance(instr_dict, dict) and "last_price" in instr_dict:
                        ltp = float(instr_dict["last_price"])
            except Exception as ltp_err:
                err_msg = str(ltp_err)
                if "Insufficient permission" in err_msg:
                    log.info(
                        "Kite LTP subscription missing for %s (falling back to expected price: %s)",
                        full_symbol,
                        expected_price,
                    )
                else:
                    log.warning(
                        "Could not fetch LTP for %s before order: %s", full_symbol, ltp_err
                    )

        try:
            exp_p = float(expected_price or 0.0)
        except (ValueError, TypeError):
            exp_p = 0.0

        if ltp is None or ltp <= 0:
            ltp = exp_p

        if ltp and ltp > 0:
            is_future = "FUT" in tradingsymbol.upper()
            t_size = tick_size or 0.05
            if t_size <= 0:
                t_size = 0.05

            if is_future:
                # Futures: use 0.2% buffer (existing behavior, avoids circuit limits)
                buffer_pct = 0.002
                if transaction_type == "BUY":
                    limit_price = ltp * (1 + buffer_pct)
                else:
                    limit_price = ltp * (1 - buffer_pct)
            elif is_hedge or marketable or (dte == 0 and transaction_type == "BUY"):
                # Marketable Limit Order for Long Hedge Wings / 0 DTE:
                # On 0 DTE or long wings, placing static limit orders at LTP frequently misses fills
                # by ₹1–2 and triggers rollbacks. Marketable limits cross the spread slightly (ask + 0.5% or min ₹1.50)
                # guaranteeing immediate fills on Kite while the exchange fills at best counterparty price.
                if transaction_type == "BUY":
                    base_p = best_ask if (best_ask and best_ask > 0) else ltp
                    if base_p >= 5.0:
                        buffer = max(base_p * 0.005, 1.50, 10 * t_size)
                    else:
                        buffer = max(base_p * 0.05, 6 * t_size)
                    limit_price = base_p + buffer
                    log.info(
                        "[marketable-limit] BUY %s: base=₹%.2f (ask=%s, ltp=₹%.2f) buffer=+₹%.2f -> limit=₹%.2f (0DTE=%s, hedge=%s)",
                        full_symbol, base_p, best_ask, ltp, buffer, limit_price, (dte == 0), is_hedge,
                    )
                else:
                    base_p = best_bid if (best_bid and best_bid > 0) else ltp
                    if base_p >= 5.0:
                        buffer = max(base_p * 0.005, 1.50, 10 * t_size)
                    else:
                        buffer = max(base_p * 0.05, 6 * t_size)
                    limit_price = max(base_p - buffer, t_size)
                    log.info(
                        "[marketable-limit] SELL %s: base=₹%.2f (bid=%s, ltp=₹%.2f) buffer=-₹%.2f -> limit=₹%.2f (0DTE=%s, hedge=%s)",
                        full_symbol, base_p, best_bid, ltp, buffer, limit_price, (dte == 0), is_hedge,
                    )
            else:
                # Standard options limit order: tick-based buffer anchored to best depth / LTP
                TICKS_BUFFER = 5
                if transaction_type == "BUY":
                    base_p = best_ask if (best_ask and best_ask > 0) else ltp
                    limit_price = base_p + (TICKS_BUFFER * t_size)
                else:
                    base_p = best_bid if (best_bid and best_bid > 0) else ltp
                    limit_price = max(base_p - (TICKS_BUFFER * t_size), t_size)

            # Align to tick size
            decimals = 2 if t_size >= 0.01 else 4
            limit_price = round(round(limit_price / t_size) * t_size, decimals)
            # Ensure price is at least tick size
            limit_price = max(limit_price, t_size)

            order_id = kite.place_order(
                variety=kite.VARIETY_REGULAR,
                exchange=exchange,
                tradingsymbol=tradingsymbol,
                transaction_type=transaction_type,
                quantity=quantity,
                # BUG-H03 FIX: Use PRODUCT_NRML instead of PRODUCT_MIS for consistency with GTTs.
                # GTTs require NRML product type. Using MIS for entry but NRML for GTT causes
                # the GTT to fail because the position product type doesn't match.
                product=product if product is not None else kite.PRODUCT_NRML,
                order_type=kite.ORDER_TYPE_LIMIT,
                price=limit_price,
                **({"tag": kwargs["stockfut_order_tag"]} if kwargs.get("stockfut_order_tag") else {}),
            )
        else:
            err_msg = (
                f"Refusing to place {transaction_type} order for {full_symbol}: "
                f"no valid market price (LTP unavailable and expected_price={expected_price})"
            )
            log.error(err_msg)
            raise ValueError(err_msg)
        return order_id
    except Exception as e:
        _handle_kite_ip_error(e)
        log.error("Kite order placement failed: %s", e)
        raise e


def confirm_order_fill(kite, order_id: str, shadow_mode: bool) -> tuple[str, str]:
    """
    Poll Kite API to confirm if the order is filled, rejected, or still pending.
    Returns a tuple of (broker_status, broker_message).
    """
    if shadow_mode:
        return "SHADOW", "Shadow trade executed"
    if not order_id:
        return "REJECTED", "Missing or empty order ID"

    import time

    max_retries = 10
    delay_sec = 1.0

    for attempt in range(max_retries):
        try:
            history = kite.order_history(order_id)
            if history:
                latest = history[-1]
                status = latest.get("status")
                reason = latest.get("status_message") or "No status message"

                if status == "COMPLETE":
                    return "COMPLETE", "Executed and filled on Kite Connect"
                elif status in ("REJECTED", "CANCELLED"):
                    return status, f"Order {status.lower()}: {reason}"

                log.info(
                    "Order %s status is %s (attempt %d/%d)...",
                    order_id,
                    status,
                    attempt + 1,
                    max_retries,
                )
            else:
                log.warning("No order history found for %s", order_id)
        except Exception as e:
            log.warning("Failed to fetch order history for %s: %s", order_id, e)

        time.sleep(delay_sec)

    # If still not complete/rejected/cancelled, return PENDING
    try:
        history = kite.order_history(order_id)
        if history:
            latest = history[-1]
            status = latest.get("status") or "PENDING"
            reason = (
                latest.get("status_message") or "Order is active/pending at exchange"
            )
            return "PENDING", f"Status: {status} | {reason}"
    except Exception:
        pass

    return "PENDING", "Order placed but fill confirmation timed out"


def get_order_filled_quantity(kite, order_id: str) -> int:
    """Return filled_quantity from the latest Kite order_history entry (0 on error)."""
    try:
        history = kite.order_history(order_id) if order_id else None
        return int((history[-1].get("filled_quantity") or 0) if history else 0)
    except Exception as e:
        log.warning("Failed to read filled_quantity for %s: %s", order_id, e)
        return 0


def get_order_execution_details(kite, order_id: str) -> tuple[float, int]:
    """Return (average_price, filled_quantity) from Kite order_history."""
    if not kite or not order_id or str(order_id).startswith("sh-"):
        return 0.0, 0
    try:
        history = kite.order_history(order_id)
        if history:
            latest = history[-1]
            avg_p = float(latest.get("average_price") or 0.0)
            filled_q = int(latest.get("filled_quantity") or 0)
            return avg_p, filled_q
    except Exception as e:
        log.warning("Failed to get order execution details for %s: %s", order_id, e)
    return 0.0, 0


def place_kite_gtt(
    kite,
    symbol: str,
    exchange: str,
    tradingsymbol: str,
    transaction_type: str,
    quantity: int,
    trigger_values: list[float],
    limit_prices: list[float],
    last_price: float,
    shadow_mode: bool,
    tick_size: float = 0.05,
) -> str:
    if shadow_mode:
        import uuid

        sh_id = f"sh-gtt-{uuid.uuid4().hex[:8]}"
        log.info(
            "[SHADOW] Suppressed GTT placement for %s:%s Qty=%d, generated ID: %s",
            exchange,
            tradingsymbol,
            quantity,
            sh_id,
        )
        return sh_id
    try:
        def _round_tick(val: float, tick: float = 0.05) -> float:
            if not val or float(val) <= 0:
                return 0.0
            t = tick or 0.05
            return round(round(float(val) / t) * t, 2)

        rounded_triggers = [_round_tick(v, tick_size) for v in trigger_values]
        rounded_limits = [_round_tick(v, tick_size) for v in limit_prices]
        last_price_rounded = _round_tick(last_price, tick_size)

        # Sort trigger_values and limit_prices as pairs by trigger_value ascending (BUG-002)
        pairs = sorted(zip(rounded_triggers, rounded_limits), key=lambda x: x[0])
        sorted_triggers = [p[0] for p in pairs]
        sorted_limits = [p[1] for p in pairs]

        # Support both single-leg SL GTT (e.g. Timeframe without target_premium) and OCO 2-leg GTT
        if len(sorted_triggers) == 1:
            gtt_type = getattr(kite, "GTT_TYPE_SINGLE", "single")
            gtt_orders = [
                {
                    "transaction_type": transaction_type,
                    "quantity": quantity,
                    "product": kite.PRODUCT_NRML,
                    "order_type": kite.ORDER_TYPE_LIMIT,
                    "price": sorted_limits[0],
                }
            ]
        else:
            gtt_type = getattr(kite, "GTT_TYPE_OCO", "two-leg")
            gtt_orders = [
                {
                    "transaction_type": transaction_type,
                    "quantity": quantity,
                    "product": kite.PRODUCT_NRML,
                    "order_type": kite.ORDER_TYPE_LIMIT,
                    "price": sorted_limits[0],
                },
                {
                    "transaction_type": transaction_type,
                    "quantity": quantity,
                    "product": kite.PRODUCT_NRML,
                    "order_type": kite.ORDER_TYPE_LIMIT,
                    "price": sorted_limits[1],
                },
            ]

        res = kite.place_gtt(
            trigger_type=gtt_type,
            tradingsymbol=tradingsymbol,
            exchange=exchange,
            trigger_values=sorted_triggers,
            last_price=last_price_rounded,
            orders=gtt_orders,
        )
        if isinstance(res, dict):
            gtt_id = str(res.get("trigger_id") or res.get("id") or res)
        elif res is not None:
            gtt_id = str(res)
        else:
            gtt_id = None
        return gtt_id
    except Exception as e:
        _handle_kite_ip_error(e)
        log.error("Kite GTT placement failed: %s", e)
        raise e


def cancel_kite_gtt(kite, gtt_id: str, shadow_mode: bool) -> bool:
    if shadow_mode:
        log.info("[SHADOW] Suppressed GTT cancellation for ID: %s", gtt_id)
        return True
    try:
        gid = int(gtt_id) if str(gtt_id).isdigit() else gtt_id
        if hasattr(kite, "delete_gtt"):
            kite.delete_gtt(gid)
        elif hasattr(kite, "cancel_gtt"):
            kite.cancel_gtt(gid)
        return True
    except Exception as e:
        err_l = str(e).lower()
        if any(tok in err_l for tok in ("not found", "invalid gtt", "already", "cancelled", "inactive", "triggered")):
            log.info("Kite GTT %s already inactive/closed on broker: %s", gtt_id, e)
            return True
        if any(tok in err_l for tok in ("internal conversion", "does not exist")):
            try:
                if hasattr(kite, "get_gtts"):
                    all_gtts = kite.get_gtts() or []
                    gid_s = str(gtt_id).strip()
                    if not any(str(g.get("id", "")).strip() == gid_s for g in all_gtts):
                        log.info("Kite GTT %s confirmed absent on broker (%s) — treating as cancelled", gtt_id, e)
                        return True
            except Exception:
                pass
        log.warning("Kite GTT cancellation failed for ID %s: %s", gtt_id, e)
        return False


def _is_shadow_live_trade(trade: dict) -> bool:
    """Return True iff the trade row originated as a SHADOW trade (persisted origin)."""
    tm = str(trade.get("trade_mode") or "").upper()
    ts = str(trade.get("trade_status") or "").upper()
    bs = str(trade.get("broker_status") or "").upper()
    oid = str(trade.get("broker_order_id") or "")
    return tm == "SHADOW" or ts == "SHADOW" or bs == "SHADOW" or oid.startswith("sh-")


def is_valid_positions_snapshot(
    positions: Any,
    has_open_db_positions: bool = True,
    kite: Any = None,
    sleep_s: float = 1.0,
) -> tuple[bool, str]:
    """Validate a Kite positions() response before letting reconciliation close DB exposure.

    An empty, malformed, or incomplete broker snapshot must never independently
    establish that open broker positions are closed.
    """
    if not isinstance(positions, dict):
        return False, "positions_not_dict"
    net = positions.get("net")
    if not isinstance(net, list):
        return False, "positions_net_not_list"
    if not net and has_open_db_positions:
        if kite is not None:
            try:
                if sleep_s > 0:
                    time.sleep(sleep_s)
                retry_pos = kite.positions()
                if isinstance(retry_pos, dict) and isinstance(retry_pos.get("net"), list) and retry_pos["net"]:
                    positions["net"] = retry_pos["net"]
                    if "day" in retry_pos:
                        positions["day"] = retry_pos["day"]
                    net = positions["net"]
            except Exception as e:
                return False, f"positions_retry_failed:{e}"
        if not net:
            return False, "empty_net_positions_with_open_db_trades"
    for item in net:
        if not isinstance(item, dict) or not item.get("tradingsymbol"):
            return False, "malformed_position_row"
    return True, "OK"


_MISSING_RECONCILE_SEEN: dict[str, float] = {}
_RECONCILE_CONFIRM_MIN_AGE_SEC: float = 60.0


def _is_spec_active_same_month(
    spec: str,
    exp_str: str,
    active_kite_exp_specs: dict[str, int],
    active_kite_specs: dict[str, int],
) -> tuple[bool, int]:
    """Match spec when resolve_instrument failed, tolerating monthly expiry day diffs (e.g. 29th vs 31st)."""
    if exp_str and active_kite_exp_specs:
        exp_spec = f"{spec}:{exp_str}"
        if exp_spec in active_kite_exp_specs:
            return True, active_kite_exp_specs[exp_spec]
        ym_prefix = f"{spec}:{exp_str[:7]}"
        for k, qty in active_kite_exp_specs.items():
            if k.startswith(ym_prefix):
                return True, qty
        return False, 0
    if spec in active_kite_specs:
        return True, active_kite_specs[spec]
    return False, 0


def _confirm_reconcile_flat_on_kite(
    reconcile_key: str,
    label: str,
    exp_str: str,
    has_closing_order: bool,
) -> bool:
    """Require positive proof (closing order or expired contract) or 2 consecutive misses >=60s apart."""
    if has_closing_order:
        _MISSING_RECONCILE_SEEN.pop(reconcile_key, None)
        return True
    if exp_str:
        try:
            from datetime import datetime, timedelta, timezone
            now_ist_date = (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).date()
            if datetime.strptime(exp_str[:10], "%Y-%m-%d").date() < now_ist_date:
                _MISSING_RECONCILE_SEEN.pop(reconcile_key, None)
                return True
        except Exception:
            pass
    now_ts = time.time()
    first_seen = _MISSING_RECONCILE_SEEN.get(reconcile_key)
    if first_seen is None:
        _MISSING_RECONCILE_SEEN[reconcile_key] = now_ts
        log.warning(
            "[reconcile] %s missing from Kite positions without a closing order — deferring auto-close until next cycle",
            label,
        )
        return False
    if (now_ts - first_seen) < _RECONCILE_CONFIRM_MIN_AGE_SEC:
        return False
    _MISSING_RECONCILE_SEEN.pop(reconcile_key, None)
    return True


def _get_base_symbol(symbol: str) -> str:
    parts = str(symbol).upper().strip().split()
    if not parts:
        return ""
    if parts[0] == "MCX" and len(parts) > 1:
        return parts[1]
    if parts[0].startswith("MCX") and len(parts[0]) > 3:
        return parts[0][3:]
    if parts[0].startswith("NIFTY"):
        return "NIFTY"
    if parts[0].startswith("BANKNIFTY"):
        return "BANKNIFTY"
    if parts[0].startswith("CRUDEOIL"):
        return "CRUDEOIL"
    if parts[0].startswith("GOLD"):
        return "GOLD"
    if parts[0].startswith("MCX"):
        return "MCX"
    import re

    m = re.match(r"^[A-Z]+", parts[0])
    return m.group(0) if m else parts[0]


def _latest_live_trade(trade_id: int) -> dict | None:
    from src.models.schema import get_conn

    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM live_trades WHERE id=?", (trade_id,)
        ).fetchone()
        return dict(row) if row else None


def _exit_open_live_trade(
    *,
    kite,
    symbol: str,
    trade: dict,
    underlying: float,
    exit_premium: float | None,
    status: str,
    reason: str,
    shadow_mode: bool,
    now_iso: str,
) -> dict:
    # ── Persisted trade origin & fail-closed broker gate ───────────────────
    # Exit execution MUST follow the trade's persisted origin (SHADOW vs LIVE),
    # never the current global shadow toggle. A shadow trade must never place a
    # real order; a real trade denied broker access must stay OPEN with alert.
    effective_shadow = _is_shadow_live_trade(trade)
    if effective_shadow != shadow_mode:
        log.warning(
            "%s: Trade #%s origin (%s) overrides caller shadow_mode=%s",
            symbol,
            trade.get("id"),
            "SHADOW" if effective_shadow else "LIVE",
            shadow_mode,
        )
    shadow_mode = effective_shadow
    is_direct = trade.get("setup_type") == DIRECT_KITE
    if is_direct and (shadow_mode or not direct_exit_enabled(trade, load_runtime_config())):
        raise RuntimeError("Direct Kite position requires explicit standalone exit approval")

    if not shadow_mode:
        from src.engine.broker_gate import authorize_broker_execution
        exit_scan_ctx = (
            {"expiry": trade.get("expiry")} if trade.get("expiry") else {}
        )
        exit_auth = authorize_broker_execution(
            symbol, operation="EXIT", scan_context=exit_scan_ctx
        )
        if not exit_auth.is_authorized:
            try:
                from src.alerts.telegram_dispatcher import send_text
                send_text(
                    f"🚨 **[LIVE EXIT BLOCKED]** `{symbol}` trade #{trade.get('id')} needs exit ({reason}) "
                    f"but broker gate refused: {exit_auth.reason}. Real position kept OPEN."
                )
            except Exception:
                pass
            raise RuntimeError(
                f"Exit blocked by broker gate: {exit_auth.reason}"
            )
        if not kite:
            raise RuntimeError("Exit blocked: Kite client unavailable for real live trade")

    # ── Atomic exit claim (double-exit race guard) ───────────────────────────
    # Concurrent callers (scheduler CMP poll + main pipeline) must not both
    # place the same SELL/BUY square-off. Exactly one caller wins the
    # OPEN→EXIT_PENDING transition; losers raise, winners own the exit and
    # revert the claim if their order path fails (trade returns to OPEN so
    # the next poll can retry).
    from src.models.schema import get_conn
    trade_id = int(trade["id"])
    with get_conn() as conn:
        if is_direct and (
            conn.execute(
                "SELECT 1 FROM live_trades WHERE symbol=? AND id<>? AND trade_mode='LIVE' "
                "AND status IN ('OPEN', 'EXIT_PENDING') LIMIT 1", (symbol, trade_id),
            ).fetchone()
            or conn.execute(
                "SELECT 1 FROM multi_leg_trades WHERE symbol=? AND trade_mode='LIVE' "
                "AND status IN ('OPEN', 'EXIT_PENDING') LIMIT 1", (symbol,),
            ).fetchone()
        ):
            raise RuntimeError("Direct Kite exit blocked by other live trades or books on this underlying")
        cur = conn.execute(
            "UPDATE live_trades SET status='EXIT_PENDING', exit_claimed_at=? WHERE id=? AND status='OPEN'",
            (now_iso, trade_id),
        )
        if cur.rowcount != 1:
            raise RuntimeError(
                f"Exit race lost for live trade #{trade_id}: status no longer OPEN"
            )

    keep_exit_pending_on_error = False
    try:
        exit_side = "SELL" if trade.get("side") == "BUY" else "BUY"
        exchange = _get_exchange(symbol)
        resolved = resolve_instrument(
            symbol,
            trade.get("expiry") or "",
            trade.get("strike") or 0.0,
            trade.get("option_type") or "FUT",
        )
        reject_reason = _reject_fallback_instrument(symbol, resolved, shadow_mode)
        if reject_reason:
            raise RuntimeError(reject_reason)
        tradingsymbol = (
            resolved["tradingsymbol"]
            if resolved and resolved.get("tradingsymbol")
            else symbol
        )
        quantity = _resolve_trade_quantity(symbol, int(trade.get("lots") or 1), resolved)

        # Check if already flat on Kite (Finding B3) — only on explicit qty==0 match
        product = None
        if is_direct:
            if (trade.get("decision_reason") != f"Adopted {tradingsymbol} from Kite"
                    or get_expiry_for_tradingsymbol(tradingsymbol) != trade.get("expiry")):
                raise RuntimeError("Direct Kite contract no longer matches the adopted position")
            product = broker_exit_product(
                kite, symbol=symbol, exchange=exchange, tradingsymbol=tradingsymbol,
                side=trade["side"], quantity=quantity,
            )
        elif not shadow_mode and kite:
            try:
                pos_raw = kite.positions()
                valid_snap, _ = is_valid_positions_snapshot(
                    pos_raw, has_open_db_positions=True, kite=None, sleep_s=0.0
                )
                if valid_snap:
                    positions = pos_raw.get("net", [])
                    net_pos = next((p for p in positions if p.get("tradingsymbol") == tradingsymbol), None)
                    if net_pos and int(net_pos.get("quantity") or 0) == 0:
                        log.info("%s: Position %s already flat on Kite (qty=0). Closing in DB without new order.", symbol, tradingsymbol)
                        if trade.get("gtt_order_id"):
                            cancel_kite_gtt(kite, trade["gtt_order_id"], shadow_mode)
                        return close_live_trade(
                            trade["id"],
                            now_iso,
                            underlying,
                            exit_premium,
                            status="CLOSED_MANUAL",
                            reason="Position already flat on Kite",
                        )
            except Exception as pe:
                log.warning("%s: Failed checking Kite net positions before exit: %s", symbol, pe)

        # Cancel GTT before placing market exit to eliminate race condition (Finding B18)
        if trade.get("gtt_order_id"):
            gtt_id = trade["gtt_order_id"]
            if not shadow_mode and kite:
                try:
                    from src.engine.multileg_live_trading import _gtt_already_filled
                    if _gtt_already_filled(kite, gtt_id):
                        log.info("%s: GTT %s already filled. Booking trade from GTT fill.", symbol, gtt_id)
                        return close_live_trade(
                            trade["id"],
                            now_iso,
                            underlying,
                            exit_premium,
                            status="CLOSED_GTT",
                            reason="GTT stop/target triggered and filled",
                        )
                except Exception as gtt_chk_err:
                    raise RuntimeError(f"GTT {gtt_id} status check failed before exit: {gtt_chk_err}")
                gtt_cancelled = cancel_kite_gtt(kite, gtt_id, shadow_mode)
                if not gtt_cancelled:
                    raise RuntimeError(f"Failed to cancel active GTT {gtt_id} before manual exit")
            else:
                cancel_kite_gtt(kite, gtt_id, shadow_mode)

        order_id = place_kite_order(
            kite,
            symbol,
            exchange,
            tradingsymbol,
            exit_side,
            quantity,
            shadow_mode,
            expected_price=exit_premium or 0.0,
            tick_size=resolved.get("tick_size", 0.05) if resolved else 0.05,
            **({"product": product} if product is not None else {}),
        )
        # Persist exit_order_id immediately so crash recovery checks the exit order (not entry order)
        try:
            with get_conn() as conn:
                conn.execute("UPDATE live_trades SET exit_order_id=? WHERE id=?", (str(order_id), trade_id))
        except Exception as eoid_err:
            log.warning("%s: failed to persist exit_order_id %s on trade #%d: %s", symbol, order_id, trade_id, eoid_err)

        try:
            broker_status, broker_message = confirm_order_fill(kite, order_id, shadow_mode)
        except Exception as fill_err:
            # Uncertain fill state after placing exit order — stay EXIT_PENDING for recovery
            keep_exit_pending_on_error = True
            raise RuntimeError(f"Exit order {order_id} fill confirmation failed: {fill_err}") from fill_err

        # Reconcile partial fills across ALL non-COMPLETE terminal or working states
        if not shadow_mode and broker_status != "COMPLETE":
            from config.settings import LOT_SIZES
            from src.engine.multileg_live_trading import _filled_qty, _cancel_pending_order

            if broker_status not in ("REJECTED", "CANCELLED"):
                log.warning(
                    "%s: Exit order %s is %s (not COMPLETE). Cancelling and checking filled qty...",
                    symbol, order_id, broker_status,
                )
                try:
                    broker_status, filled_qty = _cancel_pending_order(kite, str(order_id))
                except Exception as ce:
                    keep_exit_pending_on_error = True
                    raise RuntimeError(f"Exit order {order_id} cancel/reconcile failed: {ce}") from ce
            else:
                try:
                    filled_qty = _filled_qty(kite, str(order_id))
                except Exception as fq_err:
                    keep_exit_pending_on_error = True
                    raise RuntimeError(f"Exit order {order_id} ({broker_status}) fill check failed: {fq_err}") from fq_err

            if broker_status == "COMPLETE" or filled_qty >= quantity:
                broker_status = "COMPLETE"
                broker_message = "Order filled"
            elif filled_qty > 0:
                lot_size_val = int(trade.get("lot_size") or 0) or LOT_SIZES.get(_get_base_symbol(symbol), 1)
                filled_lots = filled_qty // max(lot_size_val, 1)
                remaining_lots = max(0, int(trade.get("lots") or 1) - filled_lots)
                if remaining_lots == 0:
                    broker_status = "COMPLETE"
                    broker_message = "Order filled all lots"
                else:
                    if broker_status in ("REJECTED", "CANCELLED"):
                        with get_conn() as conn:
                            conn.execute(
                                "UPDATE live_trades SET lots=?, status='OPEN', exit_claimed_at=NULL, exit_order_id=NULL WHERE id=?",
                                (remaining_lots, trade_id),
                            )
                        raise RuntimeError(
                            f"Exit order {broker_status} with partial fill ({filled_qty}/{quantity}). Remaining {remaining_lots} lot(s) left OPEN."
                        )
                    else:
                        keep_exit_pending_on_error = True
                        with get_conn() as conn:
                            conn.execute("UPDATE live_trades SET lots=? WHERE id=?", (remaining_lots, trade_id))
                        raise RuntimeError(
                            f"Exit order {order_id} remains {broker_status} with partial fill ({filled_qty}/{quantity}); kept EXIT_PENDING."
                        )
            elif broker_status not in ("REJECTED", "CANCELLED"):
                keep_exit_pending_on_error = True
                raise RuntimeError(
                    f"Exit order {order_id} status uncertain ({broker_status}: {broker_message}); kept EXIT_PENDING for recovery."
                )
            else:
                raise RuntimeError(f"Exit order {broker_status.lower()}: {broker_message}")
    except Exception:
        # Only revert EXIT_PENDING -> OPEN when no exit order could still be live/unknown at Kite.
        if not keep_exit_pending_on_error:
            try:
                with get_conn() as conn:
                    conn.execute(
                        "UPDATE live_trades SET status='OPEN', exit_claimed_at=NULL, exit_order_id=NULL WHERE id=? AND status='EXIT_PENDING'",
                        (trade_id,),
                    )
            except Exception:
                log.critical(
                    "%s: failed to revert EXIT_PENDING claim for live trade #%s — "
                    "recover_stale_exit_pending() will reclaim it",
                    symbol, trade_id, exc_info=True,
                )
        raise

    close_live_trade(
        trade["id"],
        now_iso,
        underlying,
        exit_premium,
        status,
        reason,
    )
    return _latest_live_trade(trade["id"]) or trade


def _get_option_rows_for_expiry(current_ctx: dict, expiry: str | None, symbol: str = "") -> list[dict]:
    """Retrieve option chain rows strictly for the target expiry.
    Never falls back to a different expiry, preventing context divergence."""
    if not expiry:
        return current_ctx.get("current_expiry_option_rows") or current_ctx.get("option_rows") or []
    exp_str = str(expiry).strip()
    curr_exp = str(current_ctx.get("current_expiry") or "").strip()
    if curr_exp and exp_str == curr_exp:
        rows = current_ctx.get("current_expiry_option_rows") or current_ctx.get("option_rows") or []
        if rows:
            return rows
    target_exp = str(current_ctx.get("expiry") or "").strip()
    if target_exp and exp_str == target_exp:
        rows = current_ctx.get("option_rows") or []
        if rows:
            return rows

    # Query DB snapshot for exact (symbol, expiry) match
    sym = symbol or current_ctx.get("symbol") or ""
    if sym and exp_str:
        try:
            from src.models.schema import get_latest_snapshots_for_symbol
            db_rows = get_latest_snapshots_for_symbol(sym, exp_str)
            if db_rows:
                return db_rows
        except Exception:
            pass

    # Strictly fail-closed: never return rows from a different expiry
    return []

def run_live_trading(
    symbol: str, scan_context: dict, digest_id: str, intel: dict, ai_verdict=None
) -> dict | None:
    from src.engine.broker_gate import authorize_broker_execution

    config = load_runtime_config()
    current_open_trade = get_open_live_trade(symbol)
    op = "EXIT" if current_open_trade else "ENTRY"
    auth = authorize_broker_execution(symbol, operation=op, scan_context=scan_context)
    if not auth.is_authorized and not auth.is_shadow:
        log.debug(
            "%s: live broker execution unauthorized — %s",
            symbol,
            auth.reason,
        )
        return {
            "action": "BLOCKED_BROKER_DISABLED",
            "reason": auth.reason,
        }
    shadow_mode = auth.is_shadow
    kite = get_kite_client()
    if not kite and not shadow_mode:
        log.warning(
            "Live trading skipped: Zerodha credentials / access token invalid or not logged in."
        )
        check_token_expiry_with_open_positions(None)
        return {"action": "BLOCKED_AUTH", "reason": "Kite client not initialized"}

    now_iso = datetime.now(timezone.utc).isoformat()
    scan_context = scan_context or {}
    underlying = float(scan_context.get("underlying") or 0.0)
    expiry = scan_context.get("expiry", "")
    verdict, confidence = _parse_verdict_and_confidence(
        intel.get("telegram_text") or ""
    )

    current_open_trade = get_open_live_trade(symbol)
    trade_option_rows = _get_option_rows_for_expiry(scan_context, current_open_trade.get("expiry") if current_open_trade else None, symbol=symbol)
    option_rows = trade_option_rows if current_open_trade else (scan_context.get("option_rows") or [])

    if not current_open_trade:
        broker_conf = get_broker_config()
        if broker_conf and broker_conf.get("kill_switch_active"):
            log.warning("Live trading skipped: Kill Switch is active!")
            return {"action": "BLOCKED_KILL_SWITCH", "reason": "Kill Switch active"}

    if current_open_trade:
        if not direct_exit_enabled(current_open_trade, config):
            log.debug(
                "%s: Direct Kite position management is disabled. Skipping tracking.",
                symbol,
            )
            return {"action": "HELD_DIRECT_DISABLED", "trade": current_open_trade}

        # Auto-reconcile shadow live trade exits with closed paper trades
        if shadow_mode and current_open_trade:
            try:
                from src.models.schema import get_conn
                p_trade = None
                with get_conn(read_only=True) as conn:
                    p_row = conn.execute(
                        "SELECT * FROM paper_trades WHERE symbol=? AND option_type=? AND abs(strike - ?) < 0.1 AND status != 'OPEN' ORDER BY id DESC LIMIT 1",
                        (symbol, current_open_trade.get("option_type"), float(current_open_trade.get("strike") or 0))
                    ).fetchone()
                    if p_row:
                        p_trade = dict(p_row)

                if p_trade:
                    log.info(
                        "%s: Shadow live trade #%d auto-closing in sync with closed paper trade #%d (%s)",
                        symbol, current_open_trade["id"], p_trade["id"], p_trade["status"]
                    )
                    update_live_trade_entry(
                        current_open_trade["id"],
                        status=p_trade["status"],
                        broker_status="SHADOW",
                        closed_at=p_trade.get("closed_at") or now_iso,
                        exit_underlying=p_trade.get("exit_underlying"),
                        exit_premium=p_trade.get("exit_premium"),
                        pnl_points=p_trade.get("pnl_points"),
                        pnl_rupees=p_trade.get("pnl_rupees"),
                        exit_reason=p_trade.get("exit_reason") or p_trade.get("reason"),
                        broker_message=f"Shadow trade closed via paper {p_trade['status']} sync",
                    )
                    return {"action": "CLOSED", "trade": p_trade, "reason": f"shadow paper sync {p_trade['status']}"}
            except Exception as se:
                log.warning("%s: Failed to sync shadow live trade with paper exit: %s", symbol, se)

        # Check if the broker_status is PENDING. If so, reconcile/verify fill!
        if current_open_trade.get("broker_status") == "PENDING":
            log.info(
                "%s: Open trade is PENDING at broker. Checking for fill...", symbol
            )
            b_status, b_msg = confirm_order_fill(
                kite, current_open_trade.get("broker_order_id"), shadow_mode
            )
            if b_status in ("COMPLETE", "SHADOW"):
                log.info(
                    "%s: PENDING trade filled! Updating database status to %s.",
                    symbol,
                    "SHADOW" if shadow_mode else "COMPLETE",
                )
                # Try placing GTT now that the order is complete
                gtt_order_id = None
                exit_mode = current_open_trade.get("exit_mode")
                sl_prem_val = current_open_trade.get("sl_premium") or (current_open_trade.get("sl_underlying") if current_open_trade.get("option_type") == "FUT" else None)
                tgt_prem_val = current_open_trade.get("target_premium") or (current_open_trade.get("target_underlying") if current_open_trade.get("option_type") == "FUT" else None)
                if sl_prem_val is not None and tgt_prem_val is not None:
                    # Atomic claim to prevent double-GTT placement race (Finding B22)
                    claimed = False
                    try:
                        with get_conn() as conn:
                            cur = conn.execute(
                                "UPDATE live_trades SET gtt_order_id='PLACING' WHERE id=? AND (gtt_order_id IS NULL OR gtt_order_id='')",
                                (current_open_trade["id"],),
                            )
                            claimed = cur.rowcount == 1
                    except Exception as ce:
                        log.warning("%s: Failed claiming GTT lock on reconciliation for trade #%s: %s", symbol, current_open_trade["id"], ce)

                    if claimed:
                        try:
                            resolved = resolve_instrument(
                                symbol,
                                current_open_trade["expiry"],
                                current_open_trade["strike"],
                                current_open_trade["option_type"],
                            )
                            tradingsymbol = (
                                resolved["tradingsymbol"] if resolved else symbol
                            )
                            quantity = _resolve_trade_quantity(
                                symbol, int(current_open_trade.get("lots") or 1), resolved
                            )
                            sl_trigger = float(sl_prem_val)
                            target_trigger = float(tgt_prem_val)
                            sl_limit = (
                                round(sl_trigger * 0.95, 2)
                                if current_open_trade["side"] == "BUY"
                                else round(sl_trigger * 1.05, 2)
                            )
                            target_limit = (
                                round(target_trigger * 0.95, 2)
                                if current_open_trade["side"] == "BUY"
                                else round(target_trigger * 1.05, 2)
                            )
                            entry_val = current_open_trade["entry_premium"] if current_open_trade.get("option_type") != "FUT" else current_open_trade["entry_underlying"]
                            gtt_order_id = place_kite_gtt(
                                kite,
                                symbol,
                                _get_exchange(symbol),
                                tradingsymbol,
                                "SELL" if current_open_trade["side"] == "BUY" else "BUY",
                                quantity,
                                [sl_trigger, target_trigger],
                                [sl_limit, target_limit],
                                entry_val,
                                shadow_mode,
                            )
                            exit_mode = "GTT"
                        except Exception as ge:
                            log.warning(
                                "%s: GTT placement failed on fill reconciliation: %s",
                                symbol,
                                ge,
                            )
                            try:
                                with get_conn() as conn:
                                    conn.execute(
                                        "UPDATE live_trades SET gtt_order_id=NULL WHERE id=? AND gtt_order_id='PLACING'",
                                        (current_open_trade["id"],),
                                    )
                            except Exception as gtt_revert_err:
                                log.warning("%s: Failed to revert GTT lock on reconciliation for trade #%s: %s", symbol, current_open_trade["id"], gtt_revert_err)

                update_live_trade_entry(
                    current_open_trade["id"],
                    broker_status="SHADOW" if shadow_mode else "COMPLETE",
                    broker_message="Reconciled: shadow order executed" if shadow_mode else "Reconciled: order filled",
                    gtt_order_id=gtt_order_id,
                    exit_mode=exit_mode,
                )
                current_open_trade = _latest_live_trade(current_open_trade["id"])
            elif b_status in ("REJECTED", "CANCELLED"):
                log.warning(
                    "%s: PENDING trade was %s at broker! Cleaning up trade record.",
                    symbol,
                    b_status,
                )
                update_live_trade_entry(
                    current_open_trade["id"],
                    status="REJECTED",
                    broker_status=b_status,
                    broker_message=b_msg,
                    reason=f"Order {b_status.lower()} on reconciliation",
                )
                return {"action": "BLOCKED_ORDER_FAILED", "reason": b_msg}
            else:
                log.info(
                    "%s: PENDING trade still not filled. Status: %s. Holding...",
                    symbol,
                    b_msg,
                )
                return {"action": "HELD_PENDING", "trade": current_open_trade}

        # C1: aligned reversal guard with paper trading
        if current_open_trade.get("setup_type") != DIRECT_KITE and _is_reversal_against_open_trade(
            current_open_trade,
            verdict,
            confidence,
            symbol=symbol,
            option_type=current_open_trade.get("option_type", ""),
            strike=float(current_open_trade.get("strike") or 0),
            ctx=scan_context,
        ):
            exit_premium = None
            if current_open_trade["option_type"] != "FUT":
                exit_premium = _get_option_premium(
                    symbol,
                    current_open_trade["expiry"],
                    current_open_trade["strike"],
                    current_open_trade["option_type"],
                    option_rows,
                )
            try:
                closed = _exit_open_live_trade(
                    kite=kite,
                    symbol=symbol,
                    trade=current_open_trade,
                    underlying=underlying,
                    exit_premium=exit_premium,
                    status="CLOSED_REVERSAL",
                    reason=f"Trend reversed against position (verdict: {verdict})",
                    shadow_mode=shadow_mode,
                    now_iso=now_iso,
                )
                return {"action": "CLOSED", "trade": closed, "reason": "reversal"}
            except Exception as e:
                log.error("Failed to square-off reversed position: %s", e)
                return {"action": "ERROR", "reason": f"reversal square-off failed: {e}"}

        if (
            current_open_trade.get("exit_mode") == "POLL"
            or shadow_mode
            or current_open_trade.get("option_type") == "FUT"
        ):
            if current_open_trade["option_type"] == "FUT":
                exit_premium = (
                    futures_exit_quote(kite, current_open_trade)
                    if current_open_trade.get("setup_type") == DIRECT_KITE
                    else underlying
                )
            else:
                exit_premium = _get_option_premium(
                    symbol,
                    current_open_trade["expiry"],
                    current_open_trade["strike"],
                    current_open_trade["option_type"],
                    option_rows,
                )

            if exit_premium is not None and exit_premium > 0:
                sl_premium, target_premium = effective_exit_limits(current_open_trade)
                is_sell = current_open_trade.get("side") == "SELL"
                opt_type = str(current_open_trade.get("option_type") or "").upper()
                entry_prem = float(current_open_trade.get("entry_premium") or 0.0)

                # For SELL options: enforce hard cap of max 1.35x entry premium (+35% expansion)
                if is_sell and opt_type in ("CE", "PE") and entry_prem > 0:
                    max_sell_sl = round(entry_prem * 1.35, 2)
                    if sl_premium <= 0 or sl_premium > max_sell_sl:
                        sl_premium = max_sell_sl

                close_status = ""
                close_reason = ""

                # Delta Stop check: Force-exit if leg delta reaches >= 0.60
                if is_sell and opt_type in ("CE", "PE"):
                    from src.engine.trade_plan import get_leg_delta
                    delta_val = get_leg_delta(
                        current_open_trade.get("strike"),
                        opt_type,
                        option_rows,
                    )
                    if delta_val is not None and delta_val >= 0.60:
                        close_status = "CLOSED_DELTA_STOP"
                        close_reason = f"delta stop hit (delta {delta_val:.2f} >= 0.60)"

                if not close_status:
                    if is_sell and sl_premium > 0 and exit_premium >= sl_premium:
                        close_status, close_reason = "CLOSED_SL", "stop loss hit (1.35x premium cap)"
                    elif is_sell and target_premium > 0 and exit_premium <= target_premium:
                        close_status, close_reason = "CLOSED_TARGET", "target hit"
                    elif not is_sell and sl_premium > 0 and exit_premium <= sl_premium:
                        close_status, close_reason = "CLOSED_SL", "stop loss hit"
                    elif not is_sell and target_premium > 0 and exit_premium >= target_premium:
                        close_status, close_reason = "CLOSED_TARGET", "target hit"

                if close_status:
                    try:
                        closed = _exit_open_live_trade(
                            kite=kite,
                            symbol=symbol,
                            trade=current_open_trade,
                            underlying=(
                                exit_premium
                                if opt_type == "FUT" and current_open_trade.get("setup_type") == DIRECT_KITE
                                else underlying
                            ),
                            exit_premium=exit_premium,
                            status=close_status,
                            reason=close_reason,
                            shadow_mode=shadow_mode,
                            now_iso=now_iso,
                        )
                        return {
                            "action": "CLOSED",
                            "trade": closed,
                            "reason": close_reason,
                        }
                    except Exception as e:
                        log.error("Failed fallback exit square-off: %s", e)
                        return {
                            "action": "ERROR",
                            "reason": f"poll square-off failed: {e}",
                        }

        return {"action": "HELD", "trade": current_open_trade}

    # Kill switch checked at top of function

    base_sym = _get_base_symbol(symbol)
    enabled_symbols = (config or load_runtime_config()).get("live_enabled_broker_symbols")
    if enabled_symbols is not None and base_sym not in enabled_symbols:
        return {
            "action": "BLOCKED_DISABLED_SYMBOL",
            "reason": f"Live trading disabled for {base_sym}",
        }

    ctx = {
        **scan_context,
        "symbol": symbol,
        "expiry": expiry,
        "option_rows": option_rows,
    }
    # M1: Use intel fields first, fallback to telegram text parsing
    verdict = intel.get("verdict_label", "")
    confidence = int(intel.get("confidence") or 0)
    if not verdict:
        verdict, confidence = _parse_verdict_and_confidence(
            intel.get("telegram_text") or ""
        )

    # Pass LLM instrument so GO_LONG/GO_SHORT use the actual CE/PE from the LLM
    if ai_verdict is not None:
        ctx["instrument"] = getattr(ai_verdict, "instrument", None) or (
            ai_verdict.get("instrument") if isinstance(ai_verdict, dict) else None
        )
    parity_sig = intel.get("ng_parity_signal") if isinstance(intel, dict) else None
    if isinstance(parity_sig, dict) and parity_sig.get("setup_type") == "NG_PARITY":
        if str(parity_sig.get("action") or "").upper() not in ("EXECUTED", "ENTER"):
            return {"action": "BLOCKED_DECISION", "reason": parity_sig.get("reason") or "NG Parity hold/blocked"}
        decision = {
            "status": "TRIGGERED_CORE",
            "setup_type": "NG_PARITY",
            "reason": parity_sig.get("reason") or "NG Parity signal",
            "scores": {"confidence": 100, "entry_quality": 100, "trend_alignment_score": 100, "regime_score": 100},
        }
        risk_ok, risk_reason = check_live_risk_limits(symbol, scan_context=ctx)
        if not risk_ok:
            return {"action": "BLOCKED_RISK", "reason": risk_reason}
        plan = {
            "side": parity_sig["side"],
            "option_type": "FUT",
            "strike": None,
            "expiry": parity_sig.get("expiry") or expiry,
            "verdict_label": parity_sig.get("verdict_label") or ("NG Parity - Short" if parity_sig["side"] == "SELL" else "NG Parity - Long"),
            "entry_underlying": float(parity_sig["entry_underlying"]),
            "entry_premium": float(parity_sig["entry_premium"]),
            "sl_underlying": float(parity_sig["sl_underlying"]),
            "initial_sl_underlying": float(parity_sig["sl_underlying"]),
            "sl_premium": float(parity_sig["sl_premium"]),
            "target_underlying": float(parity_sig["target_underlying"]),
            "target_premium": float(parity_sig["target_premium"]),
            "pyramid_level": 1,
        }
    else:
        # Reuse existing decision if already computed in intel to ensure parity with paper_trading
        decision = None
        if isinstance(intel, dict) and intel.get("trade_decision"):
            decision = intel["trade_decision"]
            if (
                decision.get("status") == "BLOCKED"
                and "Missing AI verdict" in str(decision.get("reason", ""))
                and ai_verdict is not None
            ):
                decision = make_trade_decision(symbol, intel, ctx, ai_verdict=ai_verdict)
        else:
            decision = make_trade_decision(symbol, intel, ctx, ai_verdict=ai_verdict)

        # A14 FIX: Fail-closed on missing or failed trade decision
        if not decision or not isinstance(decision, dict) or decision.get("status") == "BLOCKED":
            rej_reason = decision.get("reason") if isinstance(decision, dict) else "Missing or failed trade decision"
            return {"action": "BLOCKED_DECISION", "reason": rej_reason}

        risk_ok, risk_reason = check_live_risk_limits(symbol, scan_context=ctx)
        if not risk_ok:
            return {"action": "BLOCKED_RISK", "reason": risk_reason}

        plan = _trade_plan_from_verdict(verdict, confidence, ctx)
        if not plan:
            return {"action": "BLOCKED_PLAN", "reason": "No valid trade plan"}

    entry_premium = plan["entry_premium"]
    lots = calculate_trade_lots(
        symbol,
        entry_premium,
        side=plan.get("side", "BUY"),
        is_paper=False,
        pyramid_level=plan.get("pyramid_level", 1),
        option_type=plan.get("option_type"),
        strike=plan.get("strike"),
        sl_premium=plan.get("sl_premium"),
    )
    if lots <= 0:
        return {"action": "BLOCKED_LOT_SIZE", "reason": "Risk sizing permits no lots"}
    today_date = datetime.now(IST).strftime("%Y%m%d")
    signal_key = f"{symbol}:{plan.get('option_type', '')}:{int(plan.get('strike') or 0)}:{today_date}:live"
    exit_mode = "POLL" if plan["option_type"] == "FUT" else "GTT"
    scores = decision.get("scores") or {}
    trade_data = {
        "opened_at": now_iso,
        "symbol": symbol,
        "expiry": expiry,
        "verdict_label": plan["verdict_label"],
        "side": plan.get("side", "BUY"),
        "option_type": plan["option_type"],
        "strike": plan["strike"],
        "entry_underlying": plan["entry_underlying"],
        "entry_premium": entry_premium,
        "sl_underlying": plan["sl_underlying"],
        "initial_sl_underlying": plan.get("initial_sl_underlying") or plan["sl_underlying"],
        "config_version": plan.get("config_version"),
        "sl_premium": plan["sl_premium"],
        "target_underlying": plan["target_underlying"],
        "target_premium": plan["target_premium"],
        "lots": lots,
        "status": "OPEN",
        "reason": f"auto-live | {decision['reason']}",
        "digest_id": digest_id,
        "trade_status": decision["status"] if not shadow_mode else "SHADOW",
        "trade_mode": "SHADOW" if shadow_mode else "LIVE",
        "setup_type": decision["setup_type"],
        "decision_reason": decision["reason"],
        "confidence_score": scores.get("confidence"),
        "entry_quality_score": scores.get("entry_quality"),
        "trend_alignment_score": scores.get("trend_alignment"),
        "regime_score": scores.get("regime_score"),
        "signal_key": signal_key,
        "broker_order_id": None,
        "gtt_order_id": None,
        "broker_status": "SHADOW" if shadow_mode else "PENDING",
        "broker_message": "Shadow trade pending"
        if shadow_mode
        else "Pending broker entry",
        "exit_mode": exit_mode,
        "snapshot_id": ctx.get("snapshot_id"),
        "ai_model_name": plan.get("ai_model_name") or ctx.get("ai_model_name") or (getattr(ai_verdict, "model_name", None) if ai_verdict else None),
        # Phase 0: ML feature columns (captured at trade open time)
        **_build_ml_feature_snapshot(ctx, ai_verdict),
    }

    inserted_id = insert_live_trade(trade_data)
    if not inserted_id:
        log.warning(
            "%s: live trade INSERT skipped - duplicate signal_key=%s",
            symbol,
            signal_key,
        )
        return {"action": "DEDUP_SKIPPED", "reason": "duplicate signal key"}

    exchange = _get_exchange(symbol)
    resolved = resolve_instrument(symbol, expiry, plan["strike"], plan["option_type"])
    reject_reason = _reject_fallback_instrument(symbol, resolved, shadow_mode)
    if reject_reason:
        update_live_trade_entry(
            inserted_id,
            status="REJECTED",
            broker_status="REJECTED",
            broker_message=reject_reason,
            reason=reject_reason,
        )
        return {"action": "BLOCKED_SYMBOL", "reason": reject_reason}

    tradingsymbol = resolved["tradingsymbol"]
    quantity = _resolve_trade_quantity(symbol, lots, resolved)
    try:
        order_id = place_kite_order(
            kite,
            symbol,
            exchange,
            tradingsymbol,
            plan["side"],
            quantity,
            shadow_mode,
            expected_price=entry_premium,
            tick_size=resolved.get("tick_size", 0.05) if resolved else 0.05,
        )
    except Exception as e:
        update_live_trade_entry(
            inserted_id,
            status="REJECTED",
            broker_status="REJECTED",
            broker_message=str(e),
            reason=f"Entry order failed: {e}",
        )
        return {"action": "BLOCKED_ORDER_FAILED", "reason": str(e)}

    # Verify order fill
    broker_status, broker_message = confirm_order_fill(kite, order_id, shadow_mode)
    if broker_status in ("REJECTED", "CANCELLED"):
        update_live_trade_entry(
            inserted_id,
            status="REJECTED",
            broker_status=broker_status,
            broker_message=broker_message,
            reason=f"Order not filled: {broker_message}",
        )
        return {"action": "BLOCKED_ORDER_FAILED", "reason": broker_message}

    gtt_order_id = None
    sl_prem_val = plan.get("sl_premium") or (plan.get("sl_underlying") if plan.get("option_type") == "FUT" else None)
    tgt_prem_val = plan.get("target_premium") or (plan.get("target_underlying") if plan.get("option_type") == "FUT" else None)
    if (
        broker_status == "COMPLETE"
        and sl_prem_val is not None
        and tgt_prem_val is not None
    ):
        # Only place GTT if order is complete/filled to avoid placing target/SL on unfilled orders
        try:
            sl_trigger = float(sl_prem_val)
            target_trigger = float(tgt_prem_val)
            sl_limit = (
                round(sl_trigger * 0.95, 2)
                if plan["side"] == "BUY"
                else round(sl_trigger * 1.05, 2)
            )
            target_limit = (
                round(target_trigger * 0.95, 2)
                if plan["side"] == "BUY"
                else round(target_trigger * 1.05, 2)
            )
            entry_val = entry_premium if plan.get("option_type") != "FUT" else underlying
            gtt_order_id = place_kite_gtt(
                kite,
                symbol,
                exchange,
                tradingsymbol,
                "SELL" if plan["side"] == "BUY" else "BUY",
                quantity,
                [sl_trigger, target_trigger],
                [sl_limit, target_limit],
                entry_val,
                shadow_mode,
            )
            if gtt_order_id:
                exit_mode = "GTT"
        except Exception as e:
            exit_mode = "POLL"
            from src.alerts.telegram_dispatcher import send_text

            send_text(
                f"[GTT FAILED] `{symbol}` - {e}; falling back to premium-poll exit."
            )
    elif (
        broker_status == "PENDING"
        and sl_prem_val is not None
        and tgt_prem_val is not None
    ):
        # Defer GTT and use POLL exit fallback for safety until resolved
        exit_mode = "POLL"
        # Spawn background thread to poll fill and place GTT (BUG-003)
        sl_trigger = float(sl_prem_val)
        target_trigger = float(tgt_prem_val)
        sl_limit = (
            round(sl_trigger * 0.95, 2)
            if plan["side"] == "BUY"
            else round(sl_trigger * 1.05, 2)
        )
        target_limit = (
            round(target_trigger * 0.95, 2)
            if plan["side"] == "BUY"
            else round(target_trigger * 1.05, 2)
        )
        t = threading.Thread(
            target=_bg_pending_gtt_placer,
            args=(
                kite,
                inserted_id,
                symbol,
                exchange,
                tradingsymbol,
                plan["side"],
                quantity,
                sl_trigger,
                target_trigger,
                sl_limit,
                target_limit,
                entry_premium,
                shadow_mode,
            ),
            daemon=True,
        )
        t.start()

    update_live_trade_entry(
        inserted_id,
        broker_order_id=order_id,
        gtt_order_id=gtt_order_id,
        broker_status=broker_status,
        broker_message=broker_message,
        exit_mode=exit_mode,
    )
    trade_data.update(
        {
            "broker_order_id": order_id,
            "gtt_order_id": gtt_order_id,
            "broker_status": broker_status,
            "broker_message": broker_message,
            "exit_mode": exit_mode,
        }
    )

    from src.alerts.telegram_dispatcher import send_text

    prefix = "[SHADOW]" if shadow_mode else "[LIVE]"
    send_text(
        f"{prefix} **Order Placed** | `{plan['side']}` `{symbol}` `{plan['option_type']}` "
        f"Strike `{plan['strike']}`. Entry `{entry_premium}`, SL `{plan['sl_premium']}`, "
        f"Target `{plan['target_premium']}`. Lots: `{lots}` (Qty: `{quantity}`). "
        f"Status: `{broker_status}`."
    )
    return {
        "action": "EXECUTED",
        "trade": trade_data,
        "setup_type": decision["setup_type"],
        "lots": lots,
    }


def run_live_timeframe_strategy(
    symbol: str, scan_context: dict, digest_id: str, intel: dict, ai_verdict=None
) -> dict | None:
    """
    Live timeframe breakout strategy (3H entry / 1H exit).
    C3 fix: Previously a stub returning None. Now mirrors paper_trading.run_timeframe_strategy
    but executes via Kite broker with GTT/poll exit management.
    """
    if not _is_market_open(symbol):
        return {"action": "SKIPPED_MARKET_CLOSED", "reason": "Outside market hours"}

    config = load_runtime_config()
    shadow_mode = config.get("live_shadow_mode", True)
    kite = get_kite_client()

    ctx = scan_context or {}
    underlying = float(ctx.get("underlying") or 0.0)
    if underlying <= 0:
        return {"action": "SKIPPED", "reason": "Underlying price is zero or negative"}

    # Gating checks for scan frequency
    from config.runtime_config import get_scan_frequency_mcx, get_scan_frequency_nse
    from src.models.schema import (
        get_scan_summary_at_least_1h_old,
        get_scan_summary_n_scans_ago,
        get_today_scan_count,
    )

    sym_class = get_symbol_class(symbol)
    if sym_class == "MCX_COMMODITY":
        scan_freq = get_scan_frequency_mcx()
    else:
        scan_freq = get_scan_frequency_nse()
    fetched_at = ctx.get("fetched_at") or datetime.now(timezone.utc).isoformat()
    is_hourly_boundary = True
    current_scan_idx = 0
    if scan_freq in (15, 30):
        scans_needed = 60 // scan_freq
        today_scans = get_today_scan_count(symbol, fetched_at)
        current_scan_idx = today_scans + 1
        if current_scan_idx % scans_needed != 0:
            is_hourly_boundary = False

    chart_indicators = ctx.get("chart_indicators") or {}
    tf_data = chart_indicators
    if not any(k in chart_indicators for k in ("1h", "3h")):
        tf_data = next(iter(chart_indicators.values()), {}) if chart_indicators else {}

    pay_3h = tf_data.get("3h")
    pay_1h = tf_data.get("1h")
    ohlc_3h = pay_3h.get("ohlc") if isinstance(pay_3h, dict) else None
    prev_3h = (pay_3h.get("prev_ohlc") or pay_3h.get("last_closed_ohlc")) if isinstance(pay_3h, dict) else None
    ohlc_1h = pay_1h.get("ohlc") if isinstance(pay_1h, dict) else None
    prev_1h = (pay_1h.get("prev_ohlc") or pay_1h.get("last_closed_ohlc")) if isinstance(pay_1h, dict) else None

    current_ce = ctx.get("total_ce_oi")
    current_pe = ctx.get("total_pe_oi")

    from config.settings import TIMEFRAME_OI_MIN_DIFF_PCT
    from src.engine.trade_plan import get_atr as _get_atr_live

    min_diff_pct = TIMEFRAME_OI_MIN_DIFF_PCT
    older = None
    if scan_freq in (15, 30):
        scans_needed = 60 // scan_freq
        older = get_scan_summary_n_scans_ago(symbol, scans_needed - 1)
    else:
        older = get_scan_summary_at_least_1h_old(symbol, fetched_at)

    long_oi_support = False
    short_oi_support = False
    has_oi_comparison = False
    if current_ce is not None and current_pe is not None and older:
        prev_ce = older["total_ce_oi"]
        prev_pe = older["total_pe_oi"]
        ce_diff = current_ce - prev_ce
        pe_diff = current_pe - prev_pe
        long_oi_support = (pe_diff - ce_diff) > (prev_pe * min_diff_pct)
        short_oi_support = (ce_diff - pe_diff) > (prev_ce * min_diff_pct)
        has_oi_comparison = True

    c_1h_close = 0.0
    p_1h_high = 0.0
    p_1h_low = 0.0
    bar_end_1h = pay_1h.get("bar_end_utc") if isinstance(pay_1h, dict) else None
    has_1h_bars = bool(ohlc_1h and prev_1h)
    if has_1h_bars:
        c_1h_close = float(ohlc_1h["close"])
        p_1h_high = float(prev_1h["high"])
        p_1h_low = float(prev_1h["low"])

    # M1 fix: ATR-based breakout buffer (0.5x ATR) with 0.3% minimum floor.
    atr_val = _get_atr_live(ctx)
    breakout_buffer = max((atr_val or 0) * 0.5, underlying * 0.003)
    now_iso = datetime.now(timezone.utc).isoformat()
    expiry = ctx.get("expiry", "")
    option_rows = ctx.get("option_rows") or []

    # ── 1. EXIT LOGIC (SL / Target / LLM Reversal / 1H Cross checked regardless of 3H staleness) ──
    open_tf_trades = get_open_live_timeframe_trades(symbol)
    closed_trade = None

    # Parse AI verdict for exit checks
    ai_bias = "NEUTRAL"
    ai_conf = 50.0
    ai_risk = "LOW"
    if ai_verdict is not None:
        if isinstance(ai_verdict, dict):
            action = ai_verdict.get("action")
            bias_val = ai_verdict.get("bias")
            ai_conf = float(ai_verdict.get("confidence", 50))
            ai_risk = str(ai_verdict.get("risk_rating") or "LOW").upper()
        else:
            action = getattr(ai_verdict, "action", None)
            bias_val = getattr(ai_verdict, "bias", None)
            ai_conf = float(getattr(ai_verdict, "confidence", 50))
            ai_risk = str(getattr(ai_verdict, "risk_rating", "LOW")).upper()

        if action == "GO_LONG":
            ai_bias = "BULLISH"
        elif action == "GO_SHORT":
            ai_bias = "BEARISH"
        elif bias_val:
            ai_bias = str(bias_val).upper()

    for trade in open_tf_trades:
        exit_premium = None
        if trade["option_type"] in ("CE", "PE"):
            exit_premium = _get_option_premium(
                symbol, expiry, trade["strike"], trade["option_type"], option_rows
            )
        elif trade["option_type"] == "FUT":
            exit_premium = underlying

        # LLM Reversal Exit
        if ai_verdict is not None:
            is_reversal = False
            if trade["verdict_label"] == "LONG" and ai_bias == "BEARISH":
                is_reversal = True
            elif trade["verdict_label"] == "SHORT" and ai_bias == "BULLISH":
                is_reversal = True

            if is_reversal and ai_conf >= 70:
                try:
                    closed = _exit_open_live_trade(
                        kite=kite,
                        symbol=symbol,
                        trade=trade,
                        underlying=underlying,
                        exit_premium=exit_premium,
                        status="CLOSED_REVERSAL",
                        reason=f"LLM Reversal: bias {ai_bias} (confidence {ai_conf}%)",
                        shadow_mode=shadow_mode,
                        now_iso=now_iso,
                    )
                    prefix = "[SHADOW]" if shadow_mode else "🚨 [LIVE]"
                    from src.alerts.telegram_dispatcher import send_text

                    send_text(
                        f"{prefix} **TF Crossover Exit** | Closed `{symbol}` `{trade.get('option_type')}` — `LLM Reversal` at underlying `{underlying}`."
                    )
                    closed_trade = closed
                    break
                except Exception as e:
                    log.error("Failed timeframe LLM reversal exit: %s", e)
                    continue

        # Premium-poll SL/Target check
        if exit_premium is not None:
            sl_prem = float(trade.get("sl_premium") or 0)
            tgt_prem = float(trade.get("target_premium") or 0)
            is_sell = trade.get("side") == "SELL"
            close_status = ""
            close_reason = ""

            if is_sell and sl_prem > 0 and exit_premium >= sl_prem:
                close_status, close_reason = "CLOSED_SL", "timeframe SL hit"
            elif is_sell and tgt_prem > 0 and exit_premium <= tgt_prem:
                close_status, close_reason = "CLOSED_TARGET", "timeframe target hit"
            elif not is_sell and sl_prem > 0 and exit_premium <= sl_prem:
                close_status, close_reason = "CLOSED_SL", "timeframe SL hit"
            elif not is_sell and tgt_prem > 0 and exit_premium >= tgt_prem:
                close_status, close_reason = "CLOSED_TARGET", "timeframe target hit"

            if close_status:
                try:
                    closed = _exit_open_live_trade(
                        kite=kite,
                        symbol=symbol,
                        trade=trade,
                        underlying=underlying,
                        exit_premium=exit_premium,
                        status=close_status,
                        reason=close_reason,
                        shadow_mode=shadow_mode,
                        now_iso=now_iso,
                    )
                    closed_trade = closed
                    break
                except Exception as e:
                    log.error("Failed timeframe exit square-off: %s", e)
                    continue

        # 1H crossover exit (checked on hourly boundary using 1H candles + OI flow)
        if is_hourly_boundary and has_1h_bars and has_oi_comparison and bar_end_1h and trade["opened_at"] < bar_end_1h:
            should_exit = False
            exit_reason = ""
            if (trade["verdict_label"] == "LONG" or is_bullish(trade["verdict_label"])) and c_1h_close < p_1h_low:
                crossover_size = p_1h_low - c_1h_close
                if crossover_size > 2 * breakout_buffer or short_oi_support:
                    should_exit = True
                    exit_reason = f"TF-1H-Cross: 1H close {c_1h_close:.2f} < p1H_low {p_1h_low:.2f}"
            elif (trade["verdict_label"] == "SHORT" or is_bearish(trade["verdict_label"])) and c_1h_close > p_1h_high:
                crossover_size = c_1h_close - p_1h_high
                if crossover_size > 2 * breakout_buffer or long_oi_support:
                    should_exit = True
                    exit_reason = f"TF-1H-Cross: 1H close {c_1h_close:.2f} > p1H_high {p_1h_high:.2f}"

            if should_exit:
                try:
                    closed = _exit_open_live_trade(
                        kite=kite,
                        symbol=symbol,
                        trade=trade,
                        underlying=underlying,
                        exit_premium=exit_premium,
                        status="CLOSED_TF_EXIT",
                        reason=exit_reason,
                        shadow_mode=shadow_mode,
                        now_iso=now_iso,
                    )
                    closed_trade = closed
                    break
                except Exception as e:
                    log.error("Failed timeframe crossover exit: %s", e)
                    continue

    if closed_trade:
        return {"action": "CLOSED", "trade": closed_trade, "reason": "timeframe exit"}

    # Explicit exit-only invocations (e.g. pipeline exit polling when entries are blocked) must stop here
    if isinstance(intel, dict) and intel.get("is_exit_poll"):
        return {"action": "HOLD", "reason": "EXIT_CHECK_ONLY"}

    # ── 2. ENTRY LOGIC (Strictly authorized via central broker_gate + 3H independent of 1H) ──
    from src.engine.broker_gate import authorize_broker_execution
    auth = authorize_broker_execution(symbol, operation="ENTRY", scan_context=ctx)
    if not auth.is_authorized and not auth.is_shadow:
        return {"action": "BLOCKED_BROKER_GATE", "reason": auth.reason}
    shadow_mode = auth.is_shadow
    if not kite and not shadow_mode:
        return {"action": "BLOCKED_AUTH", "reason": "Kite client not initialized"}

    from src.engine.paper_trading import _is_3h_bar_fresh

    has_fresh_3h_close = bool(
        isinstance(pay_3h, dict)
        and pay_3h.get("bar_end_utc")
        and _is_3h_bar_fresh(pay_3h, max_age_minutes=30)
    )
    if not is_hourly_boundary and not has_fresh_3h_close:
        return {
            "action": "SKIPPED_TIMEFRAME_BOUNDARY",
            "reason": f"Skipped scan {current_scan_idx}",
        }

    if not pay_3h:
        return {"action": "SKIPPED", "reason": "Missing 3h chart data"}
    if not ohlc_3h or not prev_3h:
        return {"action": "SKIPPED", "reason": "Incomplete 3h candle data"}
    if not _is_3h_bar_fresh(pay_3h, max_age_minutes=30):
        return {
            "action": "SKIPPED_STALE_3H",
            "reason": f"Stale 3H bar (bar_end_utc={pay_3h.get('bar_end_utc')})",
        }
    if current_ce is None or current_pe is None:
        return {"action": "SKIPPED", "reason": "Missing total OI data"}
    if not has_oi_comparison:
        return {
            "action": "SKIPPED",
            "reason": "Insufficient scan history for OI comparison",
        }

    c_3h_close = float(ohlc_3h["close"])
    bar_end_3h = pay_3h.get("bar_end_utc")
    if not bar_end_3h:
        return {"action": "SKIPPED", "reason": "Missing 3H bar end timestamp"}

    # Merge intel into scan_context so the pipeline can access verdict/confidence
    ctx_copy = dict(ctx)
    if intel:
        ctx_copy.setdefault("intel", {}).update(intel)
    ctx_copy["is_live"] = True

    from src.engine.decision_audit import log_decision, update_decision_audit
    from src.engine.decision_pipeline import PipelineContext, run_entry_pipeline

    # Initialise pipeline context
    pipeline_ctx = PipelineContext(
        engine="TIMEFRAME",
        symbol=symbol,
        direction=None,
        underlying=underlying,
        scan_context=ctx_copy,
        ai_verdict=ai_verdict,
        steps=[],
    )

    # Run entry pipeline
    run_entry_pipeline(pipeline_ctx)

    # Log to decision_audit SQLite table
    audit_row_id = log_decision(
        pipeline_ctx, action="TRADE" if pipeline_ctx.passed else "SKIP"
    )

    if not pipeline_ctx.passed:
        signal_step = next((s for s in pipeline_ctx.steps if s.name == "signal"), None)
        if (
            signal_step
            and not signal_step.passed
            and any(
                phrase in signal_step.reason
                for phrase in (
                    "No 3H reversal detected",
                    "No 3H breakout detected",
                    "No 3H reversal or breakout detected",
                )
            )
        ):
            return {
                "action": "SKIPPED",
                "reason": "No 3H reversal or breakout trigger detected",
            }
        if (
            signal_step
            and not signal_step.passed
            and "Missing or incomplete 3H candle data" in signal_step.reason
        ):
            return {
                "action": "SKIPPED",
                "reason": "Incomplete 3H/1h candle data",
            }

        block_act = "BLOCKED_PLAN"
        if pipeline_ctx.block_step == "risk":
            block_act = "BLOCKED_RISK"
        elif pipeline_ctx.block_step == "symbol":
            block_act = "BLOCKED_SYMBOL"

        return {
            "action": block_act,
            "reason": f"Timeframe entry skipped: {pipeline_ctx.block_reason}",
        }

    direction = pipeline_ctx.direction
    breakout_buffer = pipeline_ctx.scan_context.get("_breakout_buffer", breakout_buffer)
    signal_key = f"{symbol}:TIMEFRAME:3H:{direction}:{bar_end_3h}:live"

    from config.settings import DEFAULT_LOTS_PER_TRADE
    from config.symbol_classes import get_strike_step

    step = float(get_strike_step(symbol) or 1)
    atm = ctx.get("atm_strike") or round(underlying / step) * step
    is_mcx_commodity = "NATURALGAS" in symbol or "CRUDEOIL" in symbol
    use_mcx_options = is_mcx_commodity and mcx_option_liquidity_ok(symbol, atm, ctx)

    if direction == "LONG":
        if is_mcx_commodity and not use_mcx_options:
            opt_type = "FUT"
            strike = atm
            entry_premium = underlying
            sl_underlying = float(ohlc_3h["low"])
            if underlying - sl_underlying < underlying * 0.003:
                sl_underlying = underlying - underlying * 0.003
            tgt_underlying = underlying + 2 * (underlying - sl_underlying)
        else:
            opt_type = "CE"
            strike = atm if is_mcx_commodity else (atm - 4 * step)
            entry_premium = _get_option_premium(
                symbol, expiry, strike, "CE", option_rows
            )
            if not entry_premium or entry_premium <= 0:
                return {
                    "action": "BLOCKED_PLAN",
                    "reason": f"Option premium unavailable for CE {strike}",
                }
            sl_underlying = float(ohlc_3h["low"])
            tgt_underlying = underlying + 2 * (underlying - sl_underlying)
    else:
        if is_mcx_commodity and not use_mcx_options:
            opt_type = "FUT"
            strike = atm
            entry_premium = underlying
            sl_underlying = float(ohlc_3h["high"])
            if sl_underlying - underlying < underlying * 0.003:
                sl_underlying = underlying + underlying * 0.003
            tgt_underlying = underlying - 2 * (sl_underlying - underlying)
        else:
            opt_type = "PE"
            strike = atm if is_mcx_commodity else (atm + 4 * step)
            entry_premium = _get_option_premium(
                symbol, expiry, strike, "PE", option_rows
            )
            if not entry_premium or entry_premium <= 0:
                return {
                    "action": "BLOCKED_PLAN",
                    "reason": f"Option premium unavailable for PE {strike}",
                }
            sl_underlying = float(ohlc_3h["high"])
            tgt_underlying = underlying - 2 * (sl_underlying - underlying)

    # TIMEFRAME Strategy Role Separation (AGENTS.md):
    # Exits are driven by 1H candle breakdown/breakout triggers (TF-1H-Cross).
    # Static profit targets are set to None (unlimited upside run).
    # SL is set as an Emergency Safety Floor (50% max option value loss / 3x ATR underlying).
    from src.engine.trade_plan import get_atr
    atr_val = get_atr(ctx) or (underlying * 0.005)
    sl_underlying = underlying - (3.0 * atr_val) if direction == "LONG" else underlying + (3.0 * atr_val)
    tgt_underlying = None
    side = "BUY" if direction == "LONG" else ("SELL" if opt_type == "FUT" else "BUY")

    sl_premium: float | None = None
    target_premium: float | None = None
    if opt_type in ("CE", "PE"):
        sl_premium = round(entry_premium * 0.50, 2)
        target_premium = None
    elif opt_type == "FUT":
        sl_premium = round(sl_underlying, 2)
        target_premium = round(tgt_underlying, 2) if tgt_underlying is not None else None
    from src.engine.capital_allocator import calculate_trade_lots
    pyramid_level = ctx.get("_pyramid_level", 1)
    lots = calculate_trade_lots(
        symbol,
        entry_premium,
        side=side,
        is_paper=False,
        pyramid_level=pyramid_level,
        setup_type="TIMEFRAME",
        option_type=opt_type,
        strike=strike,
        sl_premium=sl_premium,
    )
    if lots <= 0:
        return {"action": "BLOCKED_LOT_SIZE", "reason": "Risk sizing permits no lots"}
    exchange = _get_exchange(symbol)
    resolved = resolve_instrument(symbol, expiry, strike, opt_type)
    reject_reason = _reject_fallback_instrument(symbol, resolved, shadow_mode)
    if reject_reason:
        return {"action": "BLOCKED_SYMBOL", "reason": reject_reason}

    tradingsymbol = resolved["tradingsymbol"]
    quantity = _resolve_trade_quantity(symbol, lots, resolved)

    entry_mode = pipeline_ctx.scan_context.get("_entry_mode", "REVERSAL")
    if entry_mode == "REVERSAL":
        p_3h_close = float(prev_3h.get("close", 0.0)) if prev_3h else 0.0
        tf_reason = (
            f"timeframe reversal entry | 3H close {c_3h_close:.2f} > p3H_close {p_3h_close:.2f} after downtrend | level 1"
            if direction == "LONG"
            else f"timeframe reversal entry | 3H close {c_3h_close:.2f} < p3H_close {p_3h_close:.2f} after uptrend | level 1"
        )
    else:
        tf_reason = f"timeframe entry | 3H {'close > high' if direction == 'LONG' else 'close < low'} | level 1"

    # Reserve canonical signal_key in DB BEFORE sending order to Kite (prevents duplicate fills)
    trade_data = {
        "opened_at": now_iso,
        "symbol": symbol,
        "expiry": expiry,
        "verdict_label": direction,
        "side": side,
        "option_type": opt_type,
        "strike": strike,
        "entry_underlying": underlying,
        "entry_premium": entry_premium,
        "sl_underlying": sl_underlying,
        "sl_premium": sl_premium,
        "target_underlying": tgt_underlying,
        "target_premium": target_premium,
        "lots": lots,
        "status": "OPEN",
        "reason": tf_reason,
        "digest_id": digest_id,
        "trade_status": "LIVE" if not shadow_mode else "SHADOW",
        "trade_mode": "SHADOW" if shadow_mode else "LIVE",
        "setup_type": "TIMEFRAME",
        "decision_reason": f"3H {entry_mode.lower()} + OI confirmation ({direction})",
        "signal_key": signal_key,
        "broker_order_id": None,
        "gtt_order_id": None,
        "broker_status": "SHADOW" if shadow_mode else "PENDING",
        "broker_message": "Shadow trade pending" if shadow_mode else "Pending broker entry",
        "exit_mode": "POLL",
        "snapshot_id": ctx.get("snapshot_id"),
        "ai_model_name": getattr(ai_verdict, "model_name", None) if ai_verdict else ctx.get("ai_model_name"),
        **_build_ml_feature_snapshot(ctx, ai_verdict),
    }

    inserted_id = insert_live_trade(trade_data)
    if not inserted_id:
        update_decision_audit(
            audit_row_id,
            action="SKIP",
            block_step="signal",
            block_reason="duplicate signal key",
        )
        return {"action": "DEDUP_SKIPPED", "reason": "duplicate signal key"}

    try:
        order_id = place_kite_order(
            kite,
            symbol,
            exchange,
            tradingsymbol,
            side,
            quantity,
            shadow_mode,
            expected_price=entry_premium,
            tick_size=resolved.get("tick_size", 0.05) if resolved else 0.05,
        )
    except Exception as e:
        log.error("%s: failed to place live timeframe order: %s", symbol, e)
        update_live_trade_entry(
            inserted_id,
            status="REJECTED",
            broker_status="REJECTED",
            broker_message=str(e),
            reason=f"Entry order failed: {e}",
        )
        return {"action": "BLOCKED_ORDER_FAILED", "reason": str(e)}

    # Verify order fill (BUG-004)
    broker_status, broker_message = confirm_order_fill(kite, order_id, shadow_mode)
    if broker_status in ("REJECTED", "CANCELLED"):
        update_live_trade_entry(
            inserted_id,
            broker_order_id=order_id,
            status="REJECTED",
            broker_status=broker_status,
            broker_message=broker_message,
            reason=f"Order not filled: {broker_message}",
        )
        update_decision_audit(
            audit_row_id,
            action="SKIP",
            block_step="broker",
            block_reason=f"Order not filled: {broker_message}",
        )
        return {"action": "BLOCKED_ORDER_FAILED", "reason": broker_message}

    gtt_order_id = None
    exit_mode = "POLL"  # Timeframe strategy uses scan-tick 1H candle exit triggers, not static GTT profit targets
    sl_prem_val = sl_premium or (sl_underlying if opt_type == "FUT" else None)
    tgt_prem_val = target_premium or (tgt_underlying if opt_type == "FUT" else None)
    if (
        broker_status == "COMPLETE"
        and sl_prem_val is not None
    ):
        # Only place GTT if order is complete
        try:
            sl_trigger = float(sl_prem_val)
            sl_buf = max(0.25, min(round(sl_trigger * 0.01, 2), 0.50))
            sl_limit = (
                round(sl_trigger - sl_buf, 2)
                if side == "BUY"
                else round(sl_trigger + sl_buf, 2)
            )
            if tgt_prem_val is not None:
                target_trigger = float(tgt_prem_val)
                tgt_buf = max(0.25, min(round(target_trigger * 0.01, 2), 0.50))
                target_limit = (
                    round(target_trigger - tgt_buf, 2)
                    if side == "BUY"
                    else round(target_trigger + tgt_buf, 2)
                )
                triggers = [sl_trigger, target_trigger]
                limits = [sl_limit, target_limit]
            else:
                triggers = [sl_trigger]
                limits = [sl_limit]

            entry_val = entry_premium if opt_type != "FUT" else underlying
            gtt_order_id = place_kite_gtt(
                kite,
                symbol,
                exchange,
                tradingsymbol,
                "SELL" if side == "BUY" else "BUY",
                quantity,
                triggers,
                limits,
                entry_val,
                shadow_mode,
            )
            if gtt_order_id:
                exit_mode = "GTT"
        except Exception as e:
            exit_mode = "POLL"
            from src.alerts.telegram_dispatcher import send_text

            send_text(
                f"⚠️ **[GTT FAILED]** `{symbol}` TF — {e}; falling back to premium-poll exit."
            )
    elif broker_status == "PENDING":
        exit_mode = "POLL"

    update_live_trade_entry(
        inserted_id,
        broker_order_id=order_id,
        gtt_order_id=gtt_order_id,
        broker_status=broker_status,
        broker_message=broker_message,
        exit_mode=exit_mode,
    )
    trade_data.update(
        {
            "broker_order_id": order_id,
            "gtt_order_id": gtt_order_id,
            "broker_status": broker_status,
            "broker_message": broker_message,
            "exit_mode": exit_mode,
        }
    )

    update_decision_audit(audit_row_id, action="TRADE", trade_id=inserted_id)

    if (
        opt_type != "FUT"
        and broker_status == "PENDING"
        and sl_premium is not None
        and target_premium is not None
    ):
        sl_trigger = float(sl_premium)
        target_trigger = float(target_premium)
        sl_limit = (
            round(sl_trigger * 0.95, 2)
            if side == "BUY"
            else round(sl_trigger * 1.05, 2)
        )
        target_limit = (
            round(target_trigger * 0.95, 2)
            if side == "BUY"
            else round(target_trigger * 1.05, 2)
        )
        t = threading.Thread(
            target=_bg_pending_gtt_placer,
            args=(
                kite,
                inserted_id,
                symbol,
                exchange,
                tradingsymbol,
                side,
                quantity,
                sl_trigger,
                target_trigger,
                sl_limit,
                target_limit,
                entry_premium,
                shadow_mode,
            ),
            daemon=True,
        )
        t.start()

    from src.alerts.telegram_dispatcher import send_text

    prefix = "[SHADOW]" if shadow_mode else "🟢 [LIVE]"
    send_text(
        f"{prefix} **TF Order** | `{side}` `{symbol}` `{opt_type}` Strike `{strike}`. Entry `{entry_premium}`, SL `{sl_premium}`, Target `{target_premium}`. Lots: `{lots}`."
    )

    return {
        "action": "EXECUTED",
        "trade": trade_data,
        "setup_type": "TIMEFRAME",
        "lots": lots,
    }


_last_token_expiry_alert_ts: float = 0.0
_token_expiry_alert_lock = threading.Lock()


def check_token_expiry_with_open_positions(kite_client=None) -> bool:
    """Check if Kite token is expired or unavailable while holding open live positions.

    If open positions exist but Kite cannot authenticate, dispatches an urgent Telegram alert.
    Returns True if healthy, False if token is invalid with open positions.
    Suppressed on weekends and when markets for held positions are closed.
    """
    global _last_token_expiry_alert_ts

    now_ist = datetime.now(IST)
    # 1. Never alert on weekends (Saturday & Sunday: all exchanges closed)
    if now_ist.weekday() >= 5:
        return True

    from src.models.schema import get_conn

    try:
        with get_conn(read_only=True) as conn:
            open_live_trades_rows = conn.execute(
                "SELECT symbol FROM live_trades WHERE status='OPEN' AND (trade_status IS NULL OR trade_status != 'SHADOW')"
            ).fetchall()
            open_live_books_rows = conn.execute(
                "SELECT symbol FROM multi_leg_trades WHERE status='OPEN' AND UPPER(trade_mode)='LIVE'"
            ).fetchall()
    except Exception as e:
        log.warning("Failed to check open live positions for token alert: %s", e)
        return True

    open_live_trades = len(open_live_trades_rows)
    open_live_books = len(open_live_books_rows)
    total_live_open = open_live_trades + open_live_books
    if total_live_open == 0:
        return True

    from config.runtime_config import is_broker_trade_enabled
    if not is_broker_trade_enabled():
        return True

    # 2. Only alert during market hours when exits/orders can actually execute
    from config.symbol_classes import is_market_open
    held_symbols = {r[0] for r in open_live_trades_rows if r[0]} | {r[0] for r in open_live_books_rows if r[0]}
    if not any(is_market_open(s, now_ist) for s in held_symbols):
        return True

    from src.services.zerodha_auth import is_token_valid

    is_valid = is_token_valid() and (kite_client is not None or get_kite_client() is not None)
    if not is_valid:
        should_alert = False
        with _token_expiry_alert_lock:
            now_ts = time.time()
            if now_ts - _last_token_expiry_alert_ts > 600:
                _last_token_expiry_alert_ts = now_ts
                should_alert = True
        if should_alert:
            import os
            dashboard_url = os.environ.get("DASHBOARD_URL", "http://localhost:8080").rstrip("/")
            msg = (
                f"🚨 **CRITICAL: Zerodha Kite Token Expired / Unavailable!**\n"
                f"You are currently holding **{total_live_open} open live position(s)** "
                f"({open_live_trades} single-leg, {open_live_books} multileg)!\n"
                f"⚠️ Automated SL/Target exits, GTT tracking, and risk management are **BLOCKED**.\n"
                f"👉 Please re-authenticate immediately at {dashboard_url}/settings"
            )
            log.critical(msg)
            try:
                from src.alerts.telegram_dispatcher import send_text

                send_text(msg)
            except Exception as e:
                log.error("Failed to send token expiry alert to Telegram: %s", e)
        return False
    return True


def reconcile_and_cancel_orphan_gtts(kite=None) -> int:
    """Find and cancel any active GTT triggers on monitored contracts that have no open position.

    A stale GTT on a closed position is a naked reverse entry.
    Returns the count of cancelled orphan GTTs.
    """
    from config.runtime_config import is_broker_trade_enabled, load_runtime_config

    if not is_broker_trade_enabled():
        return 0

    cfg = load_runtime_config()
    if cfg.get("live_shadow_mode", True):
        return 0

    kite = kite or get_kite_client()
    if not kite:
        return 0

    try:
        gtt_list = kite.get_gtts() or []
    except Exception as ge:
        log.warning("[orphan_gtt_reconcile] Failed to fetch GTTs from Kite: %s", ge)
        return 0

    if not gtt_list:
        return 0

    try:
        positions = kite.positions()
        net_pos = positions.get("net", [])
    except Exception as pe:
        log.warning("[orphan_gtt_reconcile] Failed to fetch positions from Kite: %s", pe)
        return 0

    active_kite_symbols: dict[str, int] = {}
    for p in net_pos:
        qty = int(p.get("quantity", 0) or 0)
        ts = p.get("tradingsymbol", "")
        if ts and qty != 0:
            active_kite_symbols[ts] = qty

    from src.models.schema import get_conn

    open_db_gtt_ids = set()
    manual_book_symbols = set()
    try:
        with get_conn(read_only=True) as conn:
            manual_book_symbols = {
                row["symbol"] for row in conn.execute(
                    "SELECT symbol FROM direct_kite_books WHERE status IN ('OPEN','EXIT_PENDING')"
                )
            }
            lt_gtts = conn.execute(
                "SELECT gtt_order_id FROM live_trades WHERE status='OPEN' AND gtt_order_id IS NOT NULL"
            ).fetchall()
            for r in lt_gtts:
                if r[0]:
                    open_db_gtt_ids.add(str(r[0]))

            mll_gtts = conn.execute(
                "SELECT l.gtt_order_id FROM multi_leg_legs l "
                "JOIN multi_leg_trades t ON l.trade_id = t.id "
                "WHERE t.status='OPEN' AND l.gtt_order_id IS NOT NULL"
            ).fetchall()
            for r in mll_gtts:
                if r[0]:
                    open_db_gtt_ids.add(str(r[0]))
    except Exception as dbe:
        log.warning("[orphan_gtt_reconcile] Failed to fetch DB GTT IDs: %s", dbe)
        return 0

    monitored_bases = ["NIFTY", "BANKNIFTY", "SENSEX", "NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"]
    cancelled_count = 0

    for gtt in gtt_list:
        if gtt.get("status") != "active":
            continue
        gtt_id = str(gtt.get("id"))
        cond = gtt.get("condition", {})
        tsym = cond.get("tradingsymbol", "")
        if not tsym:
            continue

        if not any(tsym.startswith(mb) for mb in monitored_bases):
            continue
        if any(tsym.startswith(symbol) for symbol in manual_book_symbols):
            continue

        pos_qty = active_kite_symbols.get(tsym, 0)
        is_in_db = gtt_id in open_db_gtt_ids

        # If zero net position exists on Kite, this GTT has no open position protecting/closing it
        if pos_qty == 0:
            log.warning(
                "[orphan_gtt_reconcile] Cancelling orphan GTT %s for %s (net position is 0 on Kite, db_tracked=%s)",
                gtt_id,
                tsym,
                is_in_db,
            )
            try:
                gid = int(gtt_id) if str(gtt_id).isdigit() else gtt_id
                if hasattr(kite, "delete_gtt"):
                    kite.delete_gtt(gid)
                elif hasattr(kite, "cancel_gtt"):
                    kite.cancel_gtt(gid)
                cancelled_count += 1
                try:
                    from src.alerts.telegram_dispatcher import send_text

                    send_text(
                        f"⚠️ **[RECONCILIATION]** Cancelled orphan GTT `{gtt_id}` on `{tsym}` — position on Kite is flat."
                    )
                except Exception:
                    pass
            except Exception as ce:
                log.error("[orphan_gtt_reconcile] Failed to cancel orphan GTT %s: %s", gtt_id, ce)

    if cancelled_count > 0:
        log.info("[orphan_gtt_reconcile] Cancelled %d orphan GTT trigger(s)", cancelled_count)
    return cancelled_count


def reconcile_pending_live_trades_on_restart(kite=None) -> dict:
    """On restart, re-derive state from broker positions rather than trusting DB PENDING rows.

    1. Cross-checks all DB trades with broker_status='PENDING' against broker order history.
    2. If order was filled, marks COMPLETE, updates prices, and places GTT if needed.
    3. If order was rejected/cancelled or missing, marks REJECTED/CANCELLED.
    4. Cross-checks all OPEN non-shadow live trades and books against Kite net positions.
       If no corresponding position exists on Kite, marks as CLOSED_MANUAL.
    5. Reconciles and cancels any orphan GTTs.
    """
    from config.runtime_config import is_broker_trade_enabled
    from src.models.schema import get_conn

    res = {"reconciled_pending": 0, "cancelled_orphan_gtts": 0}

    if not is_broker_trade_enabled():
        log.debug("[reconcile_on_restart] Broker trade is disabled (Broker OFF) — skipping restart reconciliation")
        return res

    kite = kite or get_kite_client()
    if not kite:
        check_token_expiry_with_open_positions(None)
        log.warning("[reconcile_on_restart] Kite client unavailable; cannot reconcile pending orders on restart")
        return res

    log.info("[reconcile_on_restart] Starting startup broker reconciliation...")

    # 1. Resolve PENDING orders in DB
    try:
        with get_conn() as conn:
            pending_trades = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM live_trades WHERE status='OPEN' AND broker_status='PENDING' AND (trade_status IS NULL OR trade_status != 'SHADOW')"
                ).fetchall()
            ]

        for pt in pending_trades:
            order_id = pt.get("broker_order_id")
            if not order_id or order_id in ("direct", "manual"):
                positions = kite.positions().get("net", [])
                match_found = False
                for p in positions:
                    if int(p.get("quantity", 0)) != 0 and pt.get("symbol") in p.get("tradingsymbol", ""):
                        match_found = True
                        break
                if match_found:
                    update_live_trade_entry(
                        pt["id"],
                        broker_status="COMPLETE",
                        broker_message="Reconciled on restart: position found on Kite",
                    )
                else:
                    update_live_trade_entry(
                        pt["id"],
                        status="REJECTED",
                        broker_status="REJECTED",
                        reason="Reconciled on restart: no matching position on Kite",
                        broker_message="Order was not found at broker on startup",
                    )
                res["reconciled_pending"] += 1
            else:
                b_status, b_msg = confirm_order_fill(kite, order_id, shadow_mode=False)
                if b_status == "COMPLETE":
                    update_live_trade_entry(
                        pt["id"],
                        broker_status="COMPLETE",
                        broker_message="Reconciled on restart: order filled",
                    )
                    log.info("[reconcile_on_restart] Trade #%s order %s filled at broker", pt["id"], order_id)
                elif b_status in ("REJECTED", "CANCELLED"):
                    update_live_trade_entry(
                        pt["id"],
                        status="REJECTED",
                        broker_status=b_status,
                        reason=f"Order {b_status} on restart",
                        broker_message=b_msg,
                    )
                    log.warning("[reconcile_on_restart] Trade #%s order %s was %s at broker", pt["id"], order_id, b_status)
                else:
                    log.info("[reconcile_on_restart] Trade #%s order %s still %s at broker", pt["id"], order_id, b_status)
                res["reconciled_pending"] += 1
    except Exception as pe:
        log.error("[reconcile_on_restart] Error resolving PENDING trades: %s", pe)

    # 2. Run sync_direct_kite_positions to auto-close any stale DB rows across all setup types
    try:
        sync_direct_kite_positions()
    except Exception as se:
        log.error("[reconcile_on_restart] Error running position sync on restart: %s", se)

    # 3. Cancel orphan GTTs
    try:
        cancelled = reconcile_and_cancel_orphan_gtts(kite)
        res["cancelled_orphan_gtts"] = cancelled
    except Exception as ge:
        log.error("[reconcile_on_restart] Error cancelling orphan GTTs on restart: %s", ge)

    log.info("[reconcile_on_restart] Startup broker reconciliation finished: %s", res)
    return res


def execute_panic_shutdown() -> str:
    """EMERGENCY PANIC: Instantly cancels all GTTs, market squares-off all open net positions on Kite,
    pauses trading, disables broker, and updates database records.
    """
    from datetime import datetime, timezone
    from config.runtime_config import update_runtime_config
    from src.models.schema import get_conn

    log.critical("🚨 [PANIC] Initiating Emergency Panic Shutdown!")

    update_runtime_config({
        "trading_paused": True,
        "live_broker_disabled": True,
    })

    cancelled_gtts = 0
    square_off_orders = []
    failed_orders = []
    confirmed_flat_symbols: set[str] = set()
    positions_verified = False

    kite = get_kite_client()
    if kite:
        try:
            gtt_list = kite.get_gtts() or []
            for gtt in gtt_list:
                if gtt.get("status") == "active":
                    gid = gtt.get("id")
                    try:
                        g_id = int(gid) if str(gid).isdigit() else gid
                        if hasattr(kite, "delete_gtt"):
                            kite.delete_gtt(g_id)
                        elif hasattr(kite, "cancel_gtt"):
                            kite.cancel_gtt(g_id)
                        cancelled_gtts += 1
                    except Exception as ce:
                        log.warning("[PANIC] Failed to cancel GTT %s: %s", gid, ce)
        except Exception as ge:
            log.warning("[PANIC] Failed to fetch GTTs: %s", ge)

        try:
            pos_raw = kite.positions()
            if not isinstance(pos_raw, dict) or not isinstance(pos_raw.get("net"), list):
                failed_orders.append("Kite positions() returned malformed payload")
            else:
                positions_verified = True
                positions = pos_raw.get("net", [])
                for p in positions:
                    qty = int(p.get("quantity", 0) or 0)
                    ts = p.get("tradingsymbol", "")
                    exch = p.get("exchange", "NFO")
                    prod = p.get("product", kite.PRODUCT_NRML)
                    if qty == 0 and ts:
                        confirmed_flat_symbols.add(ts)
                        continue
                    if qty != 0 and ts:
                        trans_type = kite.TRANSACTION_TYPE_SELL if qty > 0 else kite.TRANSACTION_TYPE_BUY
                        try:
                            order_id = kite.place_order(
                                variety=kite.VARIETY_REGULAR,
                                exchange=exch,
                                tradingsymbol=ts,
                                transaction_type=trans_type,
                                quantity=abs(qty),
                                product=prod,
                                order_type=kite.ORDER_TYPE_MARKET,
                            )
                            b_status, b_msg = confirm_order_fill(kite, str(order_id), shadow_mode=False)
                            if b_status == "COMPLETE":
                                confirmed_flat_symbols.add(ts)
                                square_off_orders.append(f"{ts} ({trans_type} {abs(qty)}) [order: {order_id}]")
                                log.critical("[PANIC] Confirmed square-off fill for %s: %s", ts, order_id)
                            else:
                                err_msg = f"{ts} ({trans_type} {abs(qty)}): order {order_id} {b_status} ({b_msg})"
                                failed_orders.append(err_msg)
                                log.critical("[PANIC] Square-off order NOT COMPLETE for %s: %s", ts, err_msg)
                        except Exception as oe:
                            err_msg = f"{ts} ({trans_type} {abs(qty)}): {oe}"
                            failed_orders.append(err_msg)
                            log.critical("[PANIC] Failed to square off %s: %s", ts, oe)
        except Exception as pe:
            err_msg = f"Failed to fetch Kite positions: {pe}"
            failed_orders.append(err_msg)
            log.error("[PANIC] %s", err_msg)
    else:
        failed_orders.append("Kite client unavailable — broker positions NOT squared off")
        log.warning("[PANIC] Kite client unavailable — unable to send market orders to broker directly")

    now_iso = datetime.now(timezone.utc).isoformat()
    closed_single = 0
    closed_books = 0

    if positions_verified and not failed_orders:
        # All active broker positions confirmed flat — close ONLY LIVE DB rows (never PAPER or SHADOW)
        with get_conn() as conn:
            closed_single = conn.execute(
                "UPDATE live_trades SET status='CLOSED_MANUAL', closed_at=?, reason='Panic emergency square-off', exit_claimed_at=NULL "
                "WHERE status IN ('OPEN','EXIT_PENDING') "
                "AND COALESCE(trade_mode,'LIVE')='LIVE' "
                "AND COALESCE(trade_status,'')!='SHADOW' "
                "AND COALESCE(broker_status,'')!='SHADOW' "
                "AND COALESCE(broker_order_id,'') NOT LIKE 'sh-%'",
                (now_iso,),
            ).rowcount
            live_book_ids = [
                r["id"]
                for r in conn.execute(
                    "SELECT id FROM multi_leg_trades WHERE status IN ('OPEN','EXIT_PENDING') AND COALESCE(trade_mode,'PAPER')='LIVE'"
                ).fetchall()
            ]
            if live_book_ids:
                placeholders = ",".join("?" for _ in live_book_ids)
                conn.execute(
                    f"UPDATE multi_leg_legs SET status='CLOSED', closed_at=?, exit_reason='Panic emergency square-off' "
                    f"WHERE trade_id IN ({placeholders}) AND status='OPEN'",
                    (now_iso, *live_book_ids),
                )
                closed_books = conn.execute(
                    f"UPDATE multi_leg_trades SET status='CLOSED', closed_at=?, exit_reason='Panic emergency square-off', reason='Panic emergency square-off' "
                    f"WHERE id IN ({placeholders})",
                    (now_iso, *live_book_ids),
                ).rowcount
    else:
        # Partial or unverified panic: only close per-instrument LIVE legs/trades explicitly confirmed flat; keep everything else OPEN
        if positions_verified and confirmed_flat_symbols:
            with get_conn() as conn:
                open_single = conn.execute(
                    "SELECT id, symbol, expiry, strike, option_type FROM live_trades "
                    "WHERE status IN ('OPEN','EXIT_PENDING') "
                    "AND COALESCE(trade_mode,'LIVE')='LIVE' "
                    "AND COALESCE(trade_status,'')!='SHADOW' "
                    "AND COALESCE(broker_status,'')!='SHADOW' "
                    "AND COALESCE(broker_order_id,'') NOT LIKE 'sh-%'"
                ).fetchall()
                for row in open_single:
                    try:
                        res = resolve_instrument(
                            str(row["symbol"] or ""),
                            str(row["expiry"] or ""),
                            float(row["strike"] or 0.0),
                            str(row["option_type"] or "FUT"),
                        )
                        ts_r = (res or {}).get("tradingsymbol")
                        if ts_r and ts_r in confirmed_flat_symbols:
                            closed_single += conn.execute(
                                "UPDATE live_trades SET status='CLOSED_MANUAL', closed_at=?, reason='Panic emergency square-off', exit_claimed_at=NULL WHERE id=?",
                                (now_iso, row["id"]),
                            ).rowcount
                    except Exception:
                        pass
        log.critical(
            "[PANIC] Square-off incomplete/unverified (%s) — left unresolved LIVE trades/books OPEN to avoid phantom-closing exposure.",
            failed_orders,
        )
        try:
            from src.alerts.telegram_dispatcher import send_text

            send_text(
                "🚨 **[PANIC] PARTIAL / UNVERIFIED SQUARE-OFF** — unresolved LIVE DB rows left OPEN. "
                "Reconcile manually in Kite.\n"
                f"Issues: {failed_orders}"
            )
        except Exception:
            pass

    header = "🚨 **PANIC SHUTDOWN COMPLETE** 🚨" if not failed_orders else "🚨 **PANIC SHUTDOWN PARTIAL — EXPOSURE REMAINS** 🚨"
    summary_lines = [
        header,
        "• **Trading Paused:** `TRUE`",
        "• **Broker Disabled:** `TRUE`",
        f"• **Cancelled GTTs:** {cancelled_gtts}",
        f"• **Confirmed Square-offs:** {len(square_off_orders)}",
    ]
    for s in square_off_orders:
        summary_lines.append(f"   ✓ {s}")
    if failed_orders:
        summary_lines.append(f"• **Failed Square-offs ({len(failed_orders)}):**")
        for f in failed_orders:
            summary_lines.append(f"   ⚠️ {f}")
    summary_lines.append(f"• **Database Rows Closed:** {closed_single} single-leg, {closed_books} multileg book(s)")

    summary = "\n".join(summary_lines)
    log.critical(summary)
    return summary


def sync_direct_kite_positions() -> None:
    from config.runtime_config import is_broker_trade_enabled, load_runtime_config
    from config.settings import LOT_SIZES
    from src.engine.direct_kite_books import BOOK_GROUP_PREFIX

    if not is_broker_trade_enabled():
        log.debug("[live_trading] Broker trade is disabled (Broker OFF) — skipping Kite position sync")
        return

    from config.symbol_classes import is_market_open
    from config.holidays import is_market_holiday
    from config.settings import _is_testing, WATCH_SYMBOLS
    if not _is_testing:
        now_ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
        if not any(is_market_open(s, now_ist) and not is_market_holiday(s, now_ist) for s in WATCH_SYMBOLS):
            log.debug("[live_trading] All markets closed or holiday — skipping direct Kite position sync")
            return

    config = load_runtime_config()

    kite = get_kite_client()
    if not kite:
        check_token_expiry_with_open_positions(None)
        return

    try:
        positions = kite.positions()
    except Exception as e:
        log.error("Failed to fetch Kite positions for direct sync: %s", e)
        clear_kite_client_cache()
        if "access_token" in str(e).lower() or "api_key" in str(e).lower() or "TokenException" in type(e).__name__:
            from src.services.zerodha_auth import invalidate_token

            invalidate_token()
        check_token_expiry_with_open_positions(None)
        log.warning("Cleared Kite client cache due to position sync failure.")
        return

    monitored_bases = ["NIFTY", "BANKNIFTY", "SENSEX", "NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"]

    import re

    from src.engine.symbol_resolver import parse_tradingsymbol
    from src.models.schema import get_conn, insert_live_trade

    with get_conn() as conn:
        db_trades = [
            dict(r)
            for r in conn.execute(
                "SELECT id, symbol, expiry, option_type, strike, side, lots, lot_size, setup_type, reason, gtt_order_id, trade_mode, trade_status, broker_status, broker_order_id, opened_at, leg_group_id, status FROM live_trades WHERE status IN ('OPEN','EXIT_PENDING')"
            ).fetchall()
        ]
        has_open_live_books = bool(
            conn.execute(
                "SELECT 1 FROM multi_leg_trades WHERE status='OPEN' AND COALESCE(trade_mode,'PAPER')='LIVE' LIMIT 1"
            ).fetchone()
        )
        has_open_real_single = any(
            not _is_shadow_live_trade(dt) and dt.get("broker_status") == "COMPLETE"
            for dt in db_trades
        )
        snap_ok, snap_reason = is_valid_positions_snapshot(
            positions,
            has_open_db_positions=(has_open_real_single or has_open_live_books),
            kite=kite,
        )
        net_positions = positions.get("net", []) if isinstance(positions, dict) and isinstance(positions.get("net"), list) else []
        if not snap_ok:
            log.warning(
                "[reconcile] Invalid/unreliable Kite positions snapshot (%s) — skipping DB auto-close reconciliation",
                snap_reason,
            )

        # Reserve net contracts across both ledgers. An unresolved expiry still
        # reserves the matching strike because ownership cannot be established.
        open_db_specs = {
            (dt["symbol"], str(dt["expiry"] or "")[:10], dt["option_type"], float(dt["strike"] or 0))
            for dt in db_trades if not _is_shadow_live_trade(dt)
        }
        open_db_specs.update(
            (ml["symbol"], str(ml["expiry"] or "")[:10], ml["option_type"], float(ml["strike"] or 0))
            for ml in conn.execute(
                "SELECT t.symbol, COALESCE(l.expiry,t.expiry) AS expiry,l.option_type,l.strike FROM multi_leg_legs l "
                "JOIN multi_leg_trades t ON l.trade_id=t.id "
                "WHERE t.status IN ('OPEN','EXIT_PENDING') AND l.status='OPEN' AND t.trade_mode='LIVE'"
            )
        )

        now_iso = datetime.now(timezone.utc).isoformat()
        active_kite_specs: dict[str, int] = {}
        active_kite_exp_specs: dict[str, int] = {}
        active_kite_symbols: dict[str, int] = {}

        for p in net_positions:
            net_qty = int(p.get("quantity", 0) or 0)
            if net_qty == 0:
                continue
            ts = p.get("tradingsymbol", "")
            base_sym = None
            for mb in monitored_bases:
                if ts.startswith(mb):
                    base_sym = mb
                    break
            if not base_sym:
                continue
            side = "BUY" if net_qty > 0 else "SELL"
            parsed = parse_tradingsymbol(ts)
            option_type = parsed.get("option_type") or "FUT"
            strike = float(parsed.get("strike") or 0.0)
            exp_str = str(parsed.get("expiry") or "")[:10]
            if parsed.get("symbol") in monitored_bases:
                base_sym = parsed["symbol"]
            abs_qty = abs(net_qty)
            active_kite_specs[f"{base_sym}:{option_type}:{int(strike)}:{side}"] = abs_qty
            if exp_str:
                active_kite_exp_specs[f"{base_sym}:{option_type}:{int(strike)}:{side}:{exp_str}"] = abs_qty
            active_kite_symbols[ts] = abs_qty

        # Safety guard: only allow auto-close reconciliation when positions snapshot is valid.
        allow_reconcile_close = bool(snap_ok and net_positions)

        # 1. Reconcile independent rows. Confirmed book legs have their own fill ledger.
        for dt in (db_trades if allow_reconcile_close else []):
            if dt["status"] != "OPEN" or str(dt.get("leg_group_id") or "").startswith(BOOK_GROUP_PREFIX):
                continue
            # Only reconcile trades that were actually sent to broker (not shadow trades)
            if _is_shadow_live_trade(dt):
                continue
            # Finding B10: Skip trades whose broker order has not completed, or opened < 2 minutes ago
            if dt.get("broker_status") != "COMPLETE":
                continue
            opened_at_str = dt.get("opened_at")
            if opened_at_str:
                try:
                    dt_opened = datetime.fromisoformat(opened_at_str.replace("Z", "+00:00"))
                    if (datetime.now(timezone.utc) - dt_opened).total_seconds() < 120:
                        continue
                except Exception:
                    pass

            sym = dt["symbol"]
            ot = dt["option_type"]
            stk = float(dt.get("strike") or 0.0)
            stk_int = int(stk)
            sd = dt["side"]
            dt_exp = str(dt.get("expiry") or "")[:10]
            spec = f"{sym}:{ot}:{stk_int}:{sd}"
            exp_spec = f"{sym}:{ot}:{stk_int}:{sd}:{dt_exp}" if dt_exp else ""
            trade_lots = int(dt.get("lots") or 1)
            trade_lot_size = int(dt.get("lot_size") or 0) or LOT_SIZES.get(sym, 1)
            trade_qty = trade_lots * trade_lot_size

            dt_ts = ""
            try:
                resolved_dt = resolve_instrument(sym, dt_exp, stk, str(ot or "FUT"))
                if resolved_dt and resolved_dt.get("tradingsymbol"):
                    dt_ts = resolved_dt["tradingsymbol"]
            except Exception as _res_err:
                log.warning("[reconcile] resolve_instrument failed for %s (%s %s): %s", sym, dt_exp, stk, _res_err)
                dt_ts = ""

            if dt_ts:
                is_active = dt_ts in active_kite_symbols
                active_qty = active_kite_symbols.get(dt_ts, 0)
            else:
                is_active, active_qty = _is_spec_active_same_month(
                    spec, dt_exp, active_kite_exp_specs, active_kite_specs
                )

            if not is_active:
                # Finding B4: Reconciled closes record true opposite-side fill price from order history if available
                exit_prem = None
                exit_txn_type = "SELL" if str(sd or "").upper() == "BUY" else "BUY"
                try:
                    orders = kite.orders() or []
                    for o in reversed(orders):
                        if o.get("status") == "COMPLETE":
                            o_txn = str(o.get("transaction_type") or "").upper()
                            if o_txn and o_txn != exit_txn_type:
                                continue
                            o_ts = o.get("tradingsymbol", "")
                            if (dt_ts and o_ts == dt_ts) or (
                                not dt_ts
                                and ((ot in ("CE", "PE") and str(stk_int) in o_ts and ot in o_ts) or (ot == "FUT" and sym in o_ts))
                            ):
                                avg_p = float(o.get("average_price") or 0.0)
                                if avg_p > 0:
                                    exit_prem = avg_p
                                    break
                except Exception as ord_err:
                    log.debug("Could not lookup fill price for reconciled trade #%s: %s", dt["id"], ord_err)

                if not _confirm_reconcile_flat_on_kite(
                    f"single:{dt['id']}",
                    f"{dt.get('setup_type')} trade #{dt['id']} ({dt_ts or exp_spec or spec})",
                    dt_exp,
                    has_closing_order=(exit_prem is not None and exit_prem > 0),
                ):
                    continue

                log.info(
                    "Auto-closing reconciled %s trade ID %s (%s %s) no longer active on Kite",
                    dt.get("setup_type"),
                    dt["id"],
                    dt_ts or exp_spec or spec,
                    dt_exp,
                )

                if exit_prem is not None and exit_prem > 0:
                    conn.execute(
                        "UPDATE live_trades SET status='CLOSED_MANUAL', closed_at=?, exit_premium=?, reason='Closed on Kite (reconciled)', broker_message='Auto-closed via Kite position reconciliation' WHERE id=?",
                        (now_iso, exit_prem, dt["id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE live_trades SET status='CLOSED_MANUAL', closed_at=?, reason='Closed on Kite (reconciled)', broker_message='Auto-closed via Kite position reconciliation' WHERE id=?",
                        (now_iso, dt["id"]),
                    )
                if dt.get("gtt_order_id"):
                    cancel_kite_gtt(kite, dt["gtt_order_id"], shadow_mode=False)
                try:
                    from src.alerts.telegram_dispatcher import send_text

                    send_text(
                        f"🔄 **[RECONCILIATION]** Trade #{dt['id']} ({sym} {ot} {stk_int} {sd}) closed on Kite. Auto-closed DB record & cancelled GTT."
                    )
                except Exception:
                    pass
            else:
                _MISSING_RECONCILE_SEEN.pop(f"single:{dt['id']}", None)
                # Position is active on Kite — verify quantity alignment
                kite_qty = active_qty
                if kite_qty != trade_qty:
                    new_lots = max(1, kite_qty // trade_lot_size)
                    log.info(
                        "Reconciliation: Updating lots for %s trade #%s (%s): DB had %d, Kite has %d. New lots: %d",
                        dt.get("setup_type"),
                        dt["id"],
                        dt_ts or exp_spec or spec,
                        trade_qty,
                        kite_qty,
                        new_lots,
                    )
                    matched_pos = next((p for p in net_positions if p.get("tradingsymbol") == dt_ts), None) if dt_ts else None
                    avg_px = float((matched_pos or {}).get("average_price") or 0.0)
                    if avg_px > 0:
                        price_col = "entry_underlying" if ot == "FUT" else "entry_premium"
                        conn.execute(f"UPDATE live_trades SET lots=?, {price_col}=? WHERE id=?", (new_lots, avg_px, dt["id"]))
                    else:
                        conn.execute("UPDATE live_trades SET lots=? WHERE id=?", (new_lots, dt["id"]))

        # 2. Auto-close stale LIVE multileg legs/books when flat on Kite (expiry-aware).
        # PAPER/SHADOW books never touch Kite, so they must never be reconciled here.
        open_books = (
            [
                dict(r)
                for r in conn.execute(
                    "SELECT id, book_id, symbol, structure, expiry, opened_at FROM multi_leg_trades "
                    "WHERE status='OPEN' AND COALESCE(trade_mode,'PAPER')='LIVE'"
                ).fetchall()
            ]
            if allow_reconcile_close
            else []
        )
        books_to_close: list[tuple[str, list[dict]]] = []
        orders_cache: list[dict] | None = None
        for book in open_books:
            opened_at_str = book.get("opened_at")
            if opened_at_str:
                try:
                    dt_opened = datetime.fromisoformat(str(opened_at_str).replace("Z", "+00:00"))
                    if (datetime.now(timezone.utc) - dt_opened).total_seconds() < 180:
                        continue
                except Exception:
                    pass
            legs = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, side, strike, option_type, lots, expiry, gtt_order_id, current_premium, entry_premium, broker_order_id "
                    "FROM multi_leg_legs WHERE trade_id=? AND status='OPEN' "
                    "AND broker_order_id IS NOT NULL AND broker_order_id != '' AND broker_order_id NOT LIKE 'sh-%'",
                    (book["id"],),
                ).fetchall()
            ]
            if not legs:
                continue

            closed_legs_in_book: list[dict] = []
            still_open_count = 0
            for leg in legs:
                leg_exp = str(leg.get("expiry") or book.get("expiry") or "")[:10]
                leg_ts = ""
                try:
                    resolved_leg = resolve_instrument(
                        book["symbol"],
                        leg_exp,
                        float(leg.get("strike") or 0.0),
                        str(leg.get("option_type") or ""),
                    )
                    if resolved_leg and resolved_leg.get("tradingsymbol"):
                        leg_ts = resolved_leg["tradingsymbol"]
                except Exception as _leg_res_err:
                    log.warning("[reconcile] resolve_instrument failed for multileg leg %s (%s %s): %s", book["symbol"], leg_exp, leg.get("strike"), _leg_res_err)
                    leg_ts = ""

                leg_spec = f"{book['symbol']}:{leg['option_type']}:{int(leg['strike'] or 0)}:{leg['side']}"
                if leg_ts:
                    is_open_on_kite = leg_ts in active_kite_symbols
                else:
                    is_open_on_kite, _ = _is_spec_active_same_month(
                        leg_spec, leg_exp, active_kite_exp_specs, active_kite_specs
                    )

                if is_open_on_kite:
                    _MISSING_RECONCILE_SEEN.pop(f"leg:{leg['id']}", None)
                    still_open_count += 1
                    continue

                # This individual leg is flat on Kite — lookup exit price and close leg in DB
                leg_exit_prem = None
                has_leg_closing_order = False
                exit_txn_type = "SELL" if str(leg.get("side") or "").upper() == "BUY" else "BUY"
                try:
                    if orders_cache is None:
                        orders_cache = kite.orders() or []
                    for o in reversed(orders_cache):
                        if o.get("status") == "COMPLETE":
                            o_txn = str(o.get("transaction_type") or "").upper()
                            if o_txn and o_txn != exit_txn_type:
                                continue
                            o_ts = o.get("tradingsymbol", "")
                            if (leg_ts and o_ts == leg_ts) or (
                                not leg_ts
                                and str(int(leg["strike"] or 0)) in o_ts
                                and str(leg["option_type"] or "") in o_ts
                            ):
                                avg_p = float(o.get("average_price") or 0.0)
                                if avg_p > 0:
                                    leg_exit_prem = avg_p
                                    has_leg_closing_order = True
                                    break
                except Exception:
                    pass
                if not _confirm_reconcile_flat_on_kite(
                    f"leg:{leg['id']}",
                    f"multileg book #{book['id']} leg #{leg['id']} ({leg_ts or leg_spec})",
                    leg_exp,
                    has_closing_order=has_leg_closing_order,
                ):
                    still_open_count += 1
                    continue
                if leg_exit_prem is None:
                    leg_exit_prem = float(leg.get("current_premium") or leg.get("entry_premium") or 0.0)
                leg["reconciled_exit_premium"] = leg_exit_prem
                closed_legs_in_book.append(leg)

            all_closed = still_open_count == 0 and len(closed_legs_in_book) == len(legs)
            if all_closed:
                log.info(
                    "Auto-closing reconciled multileg book #%s (%s %s) — all legs closed on Kite",
                    book["id"],
                    book["symbol"],
                    book["structure"],
                )
                # close_book opens its own write txn — defer until this one commits.
                if book.get("book_id"):
                    books_to_close.append((book["book_id"], closed_legs_in_book))
                else:  # legacy book without book_id — close_book cannot address it
                    conn.execute(
                        "UPDATE multi_leg_trades SET status='CLOSED', closed_at=?, reason='Closed on Kite (reconciled)' WHERE id=?",
                        (now_iso, book["id"]),
                    )
                    for leg in closed_legs_in_book:
                        conn.execute(
                            "UPDATE multi_leg_legs SET status='CLOSED', closed_at=?, exit_premium=?, exit_reason='Closed on Kite (reconciled)' WHERE id=?",
                            (now_iso, leg.get("reconciled_exit_premium"), leg["id"]),
                        )
                for leg in closed_legs_in_book:
                    if leg.get("gtt_order_id"):
                        cancel_kite_gtt(kite, leg["gtt_order_id"], shadow_mode=False)
                try:
                    from src.alerts.telegram_dispatcher import send_text

                    send_text(
                        f"🔄 **[RECONCILIATION]** Multileg book #{book['id']} ({book['symbol']} {book['structure']}) closed on Kite. Auto-closed DB book & cleaned up GTTs."
                    )
                except Exception:
                    pass
            elif closed_legs_in_book:
                # Partial close on Kite (e.g. GTT hit on one wing): close flat legs individually
                for leg in closed_legs_in_book:
                    conn.execute(
                        "UPDATE multi_leg_legs SET status='CLOSED', closed_at=?, exit_premium=?, exit_reason='Closed on Kite (reconciled)' WHERE id=?",
                        (now_iso, leg.get("reconciled_exit_premium"), leg["id"]),
                    )
                    if leg.get("gtt_order_id"):
                        cancel_kite_gtt(kite, leg["gtt_order_id"], shadow_mode=False)
                    log.info(
                        "Reconciliation: closed individual flat multileg leg #%s (%s %s %s) in book #%s",
                        leg["id"], book["symbol"], leg["option_type"], leg["strike"], book["id"],
                    )

        # 3. Adopt unmonitored direct Kite positions into DB (gated by manage_direct_kite_positions)
        if snap_ok and config.get("manage_direct_kite_positions", False):
            grouped_symbols = {row["symbol"] for row in conn.execute(
                "SELECT symbol FROM direct_kite_books WHERE status IN ('OPEN', 'EXIT_PENDING')"
            )}
            from collections import Counter
            matching_symbols = Counter(
                row.get("tradingsymbol") for row in net_positions if int(row.get("quantity") or 0)
            )
            for p in net_positions:
                net_qty = int(p.get("quantity", 0) or 0)
                if net_qty == 0:
                    continue

                avg_price = float(p.get("average_price") or 0.0)
                ts = p.get("tradingsymbol", "")
                if matching_symbols[ts] != 1:
                    continue
                base_sym = None
                for mb in monitored_bases:
                    if ts.startswith(mb):
                        base_sym = mb
                        break

                if not base_sym:
                    continue

                side = "BUY" if net_qty > 0 else "SELL"
                parsed = parse_tradingsymbol(ts)
                option_type = parsed.get("option_type") or "FUT"
                strike = float(parsed.get("strike") or 0.0)
                if parsed.get("symbol") in monitored_bases:
                    base_sym = parsed["symbol"]

                if base_sym in grouped_symbols:
                    continue
                abs_qty = abs(net_qty)
                expiry_val = get_expiry_for_tradingsymbol(ts)
                spec_key = (base_sym, expiry_val, option_type, strike)
                if (not expiry_val or spec_key in open_db_specs
                        or (base_sym, "", option_type, strike) in open_db_specs):
                    continue

                init_mode = config.get("direct_kite_initialization_mode", "fixed_pct")
                sl_premium = 0.0
                tgt_premium = 0.0
                sl_underlying = 0.0
                tgt_underlying = 0.0
                underlying_price = 0.0

                # Fetch latest underlying price (try live LTP first for indices, fallback to DB)
                underlying_price = 0.0
                live_resolved = False
                mapping = {
                    "NIFTY": "NSE:NIFTY 50",
                    "BANKNIFTY": "NSE:NIFTY BANK",
                    "SENSEX": "BSE:SENSEX",
                }
                symbol_key = mapping.get(base_sym)

                if not symbol_key and base_sym in ("NATURALGAS", "CRUDEOIL"):
                    try:
                        from config.symbol_classes import get_futures_expiry

                        fut_expiry = get_futures_expiry(base_sym)
                        if fut_expiry:
                            resolved_fut = resolve_instrument(
                                base_sym, fut_expiry, 0.0, "FUT"
                            )
                            if resolved_fut and resolved_fut.get("tradingsymbol"):
                                symbol_key = f"MCX:{resolved_fut['tradingsymbol']}"
                    except Exception as e:
                        log.warning(
                            "Failed to resolve futures symbol for %s: %s", base_sym, e
                        )

                if symbol_key:
                    try:
                        res = kite.ltp(symbol_key)
                        if res and symbol_key in res:
                            underlying_price = float(
                                res[symbol_key].get("last_price") or 0.0
                            )
                            if underlying_price > 0:
                                live_resolved = True
                    except Exception as ltp_err:
                        log.debug(
                            "Kite LTP fetch failed for %s: %s (falling back to router/stored price)",
                            symbol_key,
                            ltp_err,
                        )
                        try:
                            from src.fetchers.router import fetch_option_chain

                            oc_res = fetch_option_chain(base_sym)
                            if oc_res and float(oc_res.get("underlying_price") or 0.0) > 0:
                                underlying_price = float(oc_res["underlying_price"])
                                live_resolved = True
                        except Exception as router_err:
                            log.debug("Router option chain fallback failed for %s: %s", base_sym, router_err)

                if not live_resolved:
                    from src.models.schema import get_previous_underlying

                    prev_und = get_previous_underlying(base_sym)
                    if prev_und:
                        underlying_price = float(prev_und["price"] or 0.0)
                if avg_price <= 0 or (option_type in ("CE", "PE") and underlying_price <= 0):
                    log.warning("Skipped Direct Kite adoption for %s: no usable entry or underlying price", ts)
                    continue

                atr = None
                if init_mode == "dynamic" and underlying_price > 0:
                    try:
                        from src.fetchers.chart_fetcher import get_chart_fetcher

                        chart_data = get_chart_fetcher().fetch(
                            base_sym, reference_price=underlying_price
                        )
                        if chart_data and base_sym in chart_data:
                            tf_data = chart_data[base_sym]
                            pay_1h = tf_data.get("1h") or {}
                            atr = pay_1h.get("atr_14")
                    except Exception as chart_err:
                        log.warning(
                            "Failed to fetch chart indicators for direct dynamic SL: %s",
                            chart_err,
                        )

                if option_type == "FUT":
                    entry_val = avg_price
                    if init_mode == "dynamic" and atr and atr > 0:
                        base_ref = underlying_price if underlying_price > 0 else avg_price
                        if side == "BUY":
                            sl_underlying = round(base_ref - 1.5 * atr, 2)
                            tgt_underlying = round(base_ref + 2.0 * atr, 2)
                        else:
                            sl_underlying = round(base_ref + 1.5 * atr, 2)
                            tgt_underlying = round(base_ref - 2.0 * atr, 2)
                        log.info(
                            "Dynamic FUT SL/Tgt computed for manual trade of %s: atr=%s, SL=%s, Tgt=%s",
                            base_sym,
                            atr,
                            sl_underlying,
                            tgt_underlying,
                        )
                    else:
                        sl_pct = (
                            float(config.get("direct_kite_default_sl_pct", 75.0)) / 100.0
                        )
                        tgt_pct = (
                            float(config.get("direct_kite_default_tgt_pct", 60.0)) / 100.0
                        )
                        if side == "BUY":
                            sl_underlying = round(entry_val * (1 - sl_pct), 2)
                            tgt_underlying = round(entry_val * (1 + tgt_pct), 2)
                        else:
                            sl_underlying = round(entry_val * (1 + sl_pct), 2)
                            tgt_underlying = round(entry_val * (1 - tgt_pct), 2)
                    sl_premium = sl_underlying
                    tgt_premium = tgt_underlying
                else:
                    if init_mode == "dynamic" and atr and atr > 0 and underlying_price > 0:
                        vol_pct = atr / underlying_price
                        sl_pct = max(0.15, min(0.45, vol_pct * 40.0))
                        tgt_pct = max(0.25, min(0.75, vol_pct * 60.0))
                        log.info(
                            "Dynamic option SL/Tgt computed for manual trade of %s: vol_pct=%.4f, sl_pct=%.2f, tgt_pct=%.2f",
                            base_sym,
                            vol_pct,
                            sl_pct,
                            tgt_pct,
                        )
                    else:
                        sl_pct = (
                            float(config.get("direct_kite_default_sl_pct", 75.0)) / 100.0
                        )
                        tgt_pct = (
                            float(config.get("direct_kite_default_tgt_pct", 60.0)) / 100.0
                        )

                    if side == "BUY":
                        sl_premium = round(avg_price * (1 - sl_pct), 2)
                        tgt_premium = round(avg_price * (1 + tgt_pct), 2)
                    else:
                        sl_premium = round(avg_price * (1 + min(sl_pct, 0.35)), 2)
                        tgt_premium = round(avg_price * (1 - tgt_pct), 2)

                resolved = resolve_instrument(base_sym, expiry_val, strike, option_type) or {}
                lot_size_val = int(
                    (resolved.get("lot_size") if resolved.get("tradingsymbol") == ts else None)
                    or LOT_SIZES.get(base_sym, 1)
                )
                if lot_size_val <= 0 or abs_qty % lot_size_val:
                    log.warning("Skipped Direct Kite adoption for %s: unmatched lot size", ts)
                    continue
                lots = abs_qty // lot_size_val

                shadow_mode = config.get("live_shadow_mode", True)
                trade_data = {
                    "opened_at": now_iso,
                    "symbol": base_sym,
                    "expiry": expiry_val,
                    "verdict_label": "DIRECT KITE",
                    "side": side,
                    "option_type": option_type,
                    "strike": strike,
                    "entry_underlying": avg_price
                    if option_type == "FUT"
                    else underlying_price,
                    "entry_premium": avg_price if option_type != "FUT" else 0.0,
                    "sl_underlying": sl_underlying,
                    "sl_premium": sl_premium if option_type != "FUT" else 0.0,
                    "target_underlying": tgt_underlying,
                    "target_premium": tgt_premium if option_type != "FUT" else 0.0,
                    "lots": lots,
                    "lot_size": lot_size_val,
                    "status": "OPEN",
                    "reason": "Direct Kite Manual Entry",
                    "digest_id": "manual",
                    "trade_status": "LIVE",
                    "trade_mode": "LIVE",
                    "setup_type": "DIRECT_KITE",
                    "decision_reason": f"Adopted {ts} from Kite",
                    "signal_key": f"kite_direct_{ts}:{now_iso}",
                    "broker_order_id": "direct",
                    "broker_status": "COMPLETE",
                    "broker_message": "Adopted manually placed position",
                    "exit_mode": "POLL",
                    "ai_model_name": "DIRECT_KITE_MANUAL",
                }

                inserted_id = insert_live_trade(trade_data, conn=conn)
                if inserted_id:
                    open_db_specs.add(spec_key)
                    log.info("Adopted Kite direct position %s as trade %s", ts, inserted_id)
                    try:
                        from src.alerts.telegram_dispatcher import send_text

                        send_text(
                            f"🤖 **[KITE DIRECT]** Tracking manual position `{ts}` ({side} Qty: {abs_qty}) at `₹{avg_price}`. Automatic exit requires standalone approval."
                        )
                    except Exception:
                        pass

    if books_to_close:
        from src.models.schema import close_book

        for book_id, legs in books_to_close:
            leg_exits = [
                {"id": l["id"], "exit_premium": float(l.get("reconciled_exit_premium") or l.get("current_premium") or l.get("entry_premium") or 0.0)}
                for l in legs
            ]
            close_book(book_id, now_iso, "CLOSED", "Closed on Kite (reconciled)", leg_exits=leg_exits)

    # 4. Reconcile and cancel orphan GTT triggers on Kite
    reconcile_and_cancel_orphan_gtts(kite)


def check_all_live_exits_every_2_min() -> None:
    """Poll all open live positions and books every 15 minutes for stop-loss, target, or expiry exit.

    Runs as a periodic background job, decoupled from the 60-minute NSE scan interval.
    Suppressed on weekends when markets are closed.
    """
    now_ist = datetime.now(IST)
    if now_ist.weekday() >= 5:  # All exchanges closed on Saturday & Sunday
        return

    from src.models.schema import get_conn
    from src.fetchers.router import fetch_option_chain

    # Quick check if there are any open live single-leg trades or multi-leg books
    with get_conn(read_only=True) as conn:
        open_trades = [dict(r) for r in conn.execute(
            "SELECT * FROM live_trades WHERE status = 'OPEN' AND (trade_status IS NULL OR trade_status != 'SHADOW') AND COALESCE(setup_type, '') != 'TFSS'"
        ).fetchall()]
        open_books = [dict(r) for r in conn.execute(
            "SELECT * FROM multi_leg_trades WHERE status = 'OPEN' AND UPPER(trade_mode) = 'LIVE'"
        ).fetchall()]

    if not open_trades and not open_books:
        return

    # Check token validity and alert if expired with open positions
    check_token_expiry_with_open_positions()

    log.debug("[live-exit-poll] Found %d open live trade(s) and %d open multileg book(s)", len(open_trades), len(open_books))

    from config.symbol_classes import is_market_open

    # 1. Single-leg live trade polling
    for trade in open_trades:
        sym = trade.get("symbol", "")
        if not sym or not is_market_open(sym):
            continue
        try:
            oc = fetch_option_chain(sym, expiry=trade.get("expiry"))
            if not oc:
                continue
            scan_ctx = {
                "symbol": sym,
                "underlying": oc.get("underlying_price") or oc.get("underlying"),
                "expiry": trade.get("expiry"),
                "option_rows": oc.get("strikes") or oc.get("options") or [],
            }
            run_live_trading(
                symbol=sym,
                scan_context=scan_ctx,
                digest_id=f"poll_{int(datetime.now().timestamp())}",
                intel={"verdict_label": "Neutral", "confidence": 50, "is_exit_poll": True, "trade_decision": {"status": "BLOCKED", "reason": "POLL_EXIT_CHECK_ONLY"}},
            )
        except Exception as te:
            log.warning("[live-exit-poll] Error polling live trade #%s for %s: %s", trade.get("id"), sym, te)

    # 2. Multi-leg live book polling
    if open_books:
        books_by_sym_exp: dict[tuple[str, str | None], list[dict]] = {}
        for b in open_books:
            sym = b.get("symbol", "")
            if not sym or not is_market_open(sym):
                continue
            exp = b.get("expiry")
            books_by_sym_exp.setdefault((sym, exp), []).append(b)

        for (sym, exp), sym_books in books_by_sym_exp.items():
            try:
                from src.engine.multileg_live_trading import run_multileg_live_strategy
                oc = fetch_option_chain(sym, expiry=exp)
                if not oc:
                    continue
                scan_ctx = {
                    "symbol": sym,
                    "underlying": oc.get("underlying_price") or oc.get("underlying"),
                    "expiry": exp or oc.get("expiry"),
                    "option_rows": oc.get("strikes") or oc.get("options") or [],
                }
                run_multileg_live_strategy(
                    symbol=sym,
                    scan_context=scan_ctx,
                    digest_id=f"poll_ml_{int(datetime.now().timestamp())}",
                    intel={"verdict_label": "Neutral", "confidence": 50, "is_exit_poll": True},
                    exit_check=True,
                )
            except Exception as me:
                log.warning("[live-exit-poll] Error polling live multileg books for %s (expiry=%s): %s", sym, exp, me)
