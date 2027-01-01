"""Multi-leg live trading runner.

Implements the live-trading entry point for multi-leg strategies
(iron condors, strangles, straddles, spreads, jade lizards, custom).

Mirrors the paper trading flow but places real Kite orders with
sequential leg execution, rollback on partial fills, and broker
order tracking.

Flow:
    1. Market hours guard
    2. AI mode resolution from strategy_registry
    3. Open book monitoring (profit target, stop loss, time decay + broker polling)
    4. New book entry via LLM verdict + validation + risk checks
    5. Sequential Kite order placement with rollback on failure
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from config.settings import IST
from src.engine.live_trading import confirm_order_fill
from src.engine.symbol_resolver import resolve_instrument

# Backwards compatibility alias for reconciler tests
resolve_option_contract = resolve_instrument

log = logging.getLogger(__name__)

# Live runner owns both real (LIVE) and simulated (SHADOW) books.
_LIVE_MODES = ("LIVE", "SHADOW")


def _open_live_books(symbol: str) -> list[dict]:
    from src.models.schema import get_open_books_for_symbol
    return [b for m in _LIVE_MODES for b in get_open_books_for_symbol(symbol, trade_mode=m)]


def _is_real_broker_leg(leg: dict) -> bool:
    """True when the leg was actually placed at Kite (shadow ids start with 'sh-')."""
    oid = str(leg.get("broker_order_id") or "")
    return bool(oid) and not oid.startswith("sh-")


_ALERT_LAST_SENT: dict[str, float] = {}


def _alert(key: str, text: str, every_s: float = 900.0) -> None:
    """Telegram alert, throttled per key (monitor loops retry every cycle)."""
    now = time.monotonic()
    if now - _ALERT_LAST_SENT.get(key, -1e9) < every_s:
        return
    _ALERT_LAST_SENT[key] = now
    try:
        from src.alerts.telegram_dispatcher import send_text
        send_text(text)
    except Exception:
        log.warning("[multileg-live] alert send failed for %s", key)


def _filled_qty(kite, order_id: str) -> int:
    try:
        hist = kite.order_history(order_id) or []
        return int((hist[-1] or {}).get("filled_quantity") or 0) if hist else 0
    except Exception:
        return 0


def _cancel_pending_order(kite, order_id: str) -> tuple[str, int]:
    """Cancel a still-working order; return (final_status, filled_qty).

    A LIMIT order left working can fill later, and the next cycle would then
    send a duplicate order (e.g. a second BUY-to-close → net long).
    """
    try:
        kite.cancel_order(variety=kite.VARIETY_REGULAR, order_id=order_id)
    except Exception as e:
        log.warning("[multileg-live] cancel_order %s failed: %s", order_id, e)
    status, _ = confirm_order_fill(kite, order_id, shadow_mode=False)
    return status, _filled_qty(kite, order_id)


def _check_gtt_state(kite, gtt_id: str) -> tuple[str, float]:
    """Inspect a Kite GTT and return (state, fill_price) without failing silently.

    state is one of: 'FILLED', 'ACTIVE', 'INACTIVE'. Raises on API/network errors,
    unless the GTT is confirmed absent from kite.get_gtts() (expired/purged).
    """
    try:
        g = kite.get_gtt(gtt_id) or {}
    except Exception as exc:
        err_l = str(exc).lower()
        if any(tok in err_l for tok in ("internal conversion", "not found", "invalid trigger", "does not exist")):
            try:
                all_gtts = kite.get_gtts() or []
                gtt_id_str = str(gtt_id).strip()
                if not any(str(item.get("id", "")).strip() == gtt_id_str for item in all_gtts):
                    log.warning(
                        "[multileg-live] GTT %s no longer exists on Kite (%s) — treating as INACTIVE",
                        gtt_id,
                        exc,
                    )
                    return "INACTIVE", 0.0
            except Exception:
                pass
        raise
    st = str(g.get("status") or "").lower()
    if st == "triggered":
        for o in g.get("orders") or []:
            oid = (((o or {}).get("result") or {}).get("order_result") or {}).get("order_id")
            if oid and confirm_order_fill(kite, oid, shadow_mode=False)[0] == "COMPLETE":
                avg_p, _ = get_order_execution_details(kite, oid)
                return "FILLED", avg_p
        return "ACTIVE", 0.0
    if st in ("active", ""):
        return "ACTIVE", 0.0
    return "INACTIVE", 0.0


def _gtt_already_filled(kite, gtt_id: str) -> bool:
    """True when the leg's SL/target GTT fired and its order filled (position flat)."""
    try:
        state, _ = _check_gtt_state(kite, gtt_id)
        return state == "FILLED"
    except Exception as e:
        log.warning("[multileg-live] GTT %s status check failed: %s", gtt_id, e)
    return False


def _broker_position_is_flat(kite, tradingsymbol: str) -> bool:
    """True if broker reports 0 net quantity for tradingsymbol."""
    try:
        net_positions = (kite.positions() or {}).get("net", [])
        for pos in net_positions:
            if pos.get("tradingsymbol") == tradingsymbol:
                return int(pos.get("quantity") or 0) == 0
    except Exception as e:
        log.warning("[multileg-live] Failed to check broker position for %s: %s", tradingsymbol, e)
    return False


def _compute_net_premium_from_legs(legs: list[dict]) -> float:
    """Compute ratio-weighted net credit/debit from placed legs using actual fill prices."""
    lots_vals = [int(l.get("lots") or 0) for l in legs if int(l.get("lots") or 0) > 0]
    min_lots = min(lots_vals) if lots_vals else 1
    sell_sum = 0.0
    buy_sum = 0.0
    for l in legs:
        ep = float(l.get("entry_premium") or l.get("premium") or 0.0)
        lots = int(l.get("lots") or 0)
        ratio = max(1, lots // max(1, min_lots)) if lots > 0 else 1
        side_up = str(l.get("side") or "SELL").upper()
        if side_up == "SELL":
            sell_sum += ep * ratio
        elif side_up == "BUY":
            buy_sum += ep * ratio
    return round(sell_sum - buy_sum, 2)


def get_order_execution_details(kite, order_id: str) -> tuple[float, int]:
    """Return (average_price, filled_quantity) from Kite order history."""
    try:
        hist = kite.order_history(order_id) or []
        if hist:
            latest = hist[-1] or {}
            avg = float(latest.get("average_price") or 0.0)
            qty = int(latest.get("filled_quantity") or 0)
            return avg, qty
    except Exception:
        pass
    return 0.0, 0


def _dte_from_expiry(expiry: str) -> int:
    """Calculate days to expiry from date string using IST timezone date."""
    if not expiry:
        return 999
    try:
        from config.settings import IST

        cleaned = str(expiry).strip().split("T")[0].split()[0]
        for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y"):
            try:
                exp_date = datetime.strptime(cleaned, fmt).date()
                today = datetime.now(IST).date()
                return (exp_date - today).days
            except Exception:
                continue
        return 999
    except Exception:
        return 999


_AI_CLOSE_PENDING_BOOKS: dict[str, float] = {}
_AI_CLOSE_EVENT_TIMESTAMPS: list[float] = []
MAX_AI_CLOSES_PER_15M_WINDOW: int = 3


def _get_stop_loss_threshold_rupees(book: dict, legs: list[dict], symbol: str) -> float:
    """Calculate the exact Stop Loss threshold in Rupees for a multi-leg book.

    Hard-enforced by decision matrix config:
    - Defined-risk credit spreads: stop at 50% of max loss (wing_width - net_credit)
    - Undefined-risk / IC / Strangle: 1.0x credit (1.5x monthly if dte > 20)
    - Frozen parameter invariant: if book already recorded a stop_loss_rupees, it can only be tightened, never loosened.
    """
    from config.settings import LOT_SIZES
    from src.engine.trade_plan import calculate_option_book_stop_target

    base_symbol = symbol.upper().split()[0] if symbol else symbol.upper()
    lot_size = LOT_SIZES.get(symbol, LOT_SIZES.get(base_symbol, 1))
    total_lots = max((int(leg.get("lots") or 1) for leg in legs), default=1)

    strategy_type = (book.get("strategy_type") or book.get("structure") or "").upper()
    net_premium = float(book.get("net_premium") or 0.0)
    max_loss_val = float(book.get("max_loss") or 0.0)

    is_defined_risk = strategy_type in ("IRON_CONDOR", "BEAR_CALL_SPREAD", "BULL_PUT_SPREAD")
    wing_width = max_loss_val + net_premium if is_defined_risk else 0.0
    dte = int(book.get("time_decay_exit_dte") or 0)

    st_res = calculate_option_book_stop_target(
        strategy_type=strategy_type,
        net_credit=net_premium,
        wing_width=wing_width,
        dte=dte,
        symbol=symbol,
        lot_size=lot_size,
        total_lots=total_lots,
    )
    total_max_loss_rupees = st_res["stop_loss_rupees"]

    # Defined-risk physical max loss backstop
    if is_defined_risk and max_loss_val > 0:
        physical_max = max_loss_val * lot_size * total_lots
        total_max_loss_rupees = min(total_max_loss_rupees, physical_max)
    else:
        # Undefined-risk: bounded by broker margin / hard ceiling
        hard_rupee_ceiling = 50000.0 * total_lots
        total_max_loss_rupees = min(max(total_max_loss_rupees, 2000.0 * total_lots), hard_rupee_ceiling)

    # Invariant: Frozen stop loss can only be tightened, never loosened
    frozen_sl = book.get("stop_loss_rupees")
    if frozen_sl is not None and float(frozen_sl) > 0:
        total_max_loss_rupees = min(total_max_loss_rupees, float(frozen_sl))

    return max(total_max_loss_rupees, 1.0)



def run_multileg_live_strategy(
    symbol: str,
    scan_context: dict,
    digest_id: str,
    intel: dict,
    ai_verdict=None,
    exit_check: bool = False,
) -> dict | None:
    """Multi-leg live trading entry point.

    Monitors open books for exits and triggers new multi-leg entries
    via real Kite broker orders.

    Args:
        symbol: Trading symbol (e.g. "NIFTY", "BANKNIFTY")
        scan_context: Current scan snapshot (underlying, expiry, option_rows, etc.)
        digest_id: Digest identifier for traceability
        intel: Intelligence dict with verdict_label, confidence, news, etc.
        ai_verdict: Optional AI verdict from the LLM pipeline
        exit_check: When True, only evaluate exits on open books and skip new entries.

    Returns:
        dict with action key, or None if nothing to do.
    """
    try:
        return _run_multileg_live_strategy_inner(
            symbol, scan_context, digest_id, intel, ai_verdict, exit_check=exit_check
        )
    except Exception as e:
        log.error(
            "[multileg-live] %s: Unhandled exception in live strategy: %s",
            symbol,
            e,
            exc_info=True,
        )
        return None


def _run_multileg_live_strategy_inner(
    symbol: str,
    scan_context: dict,
    digest_id: str,
    intel: dict,
    ai_verdict=None,
    exit_check: bool = False,
) -> dict | None:
    """Inner implementation — isolated so the outer wrapper can catch all errors."""
    # ── 1. Basic validation & Market hours guard ───────────────────────
    from config.symbol_classes import is_market_open
    if not exit_check and not is_market_open(symbol):
        log.debug(
            "[multileg-live] %s: skipped — outside market hours", symbol
        )
        return {"action": "SKIPPED_MARKET_CLOSED", "reason": "Outside market hours"}

    from config.multileg_strategies import ALLOWED_SYMBOLS

    if symbol not in ALLOWED_SYMBOLS:
        log.debug(
            "[multileg-live] %s: not in ALLOWED_SYMBOLS %s",
            symbol,
            ALLOWED_SYMBOLS,
        )
        return None

    underlying = float((scan_context or {}).get("underlying") or 0.0)
    if underlying <= 0:
        log.debug("[multileg-live] %s: no underlying price", symbol)
        return None

    # ── 3. AI mode from strategy_registry ───────────────────────────────
    from src.engine.strategy_registry import get_ai_mode

    ai_mode = get_ai_mode("MULTILEG")
    log.debug("[multileg-live] %s: ai_mode=%s", symbol, ai_mode)

    now_iso = datetime.now(timezone.utc).isoformat()

    # ── 4. Check open books ────────────────────────────────────────────
    from src.models.schema import (
        close_book,
        close_leg,
        get_open_book_legs,
        increment_adjustment_count,
        insert_multileg_trade_atomically,
    )

    open_books = _open_live_books(symbol)
    mon_res = None
    if open_books:
        mon_res = _monitor_open_books_live(
            symbol,
            scan_context,
            digest_id,
            intel,
            open_books,
            ai_mode,
            now_iso,
            exit_check=exit_check,
        )
        # Re-fetch open books in case monitoring closed a book
        open_books = _open_live_books(symbol)

    if exit_check:
        return mon_res

    # ── 5. Gate: Churn guards & max open books (from Decision Matrix config) ─
    from src.engine.decision_matrix import check_churn_guards
    churn_ok, churn_reason = check_churn_guards(symbol, open_books, trade_mode="LIVE")
    if not churn_ok:
        log.info(
            "[multileg-live] %s: %s — skipping new entry",
            symbol,
            churn_reason,
        )
        if isinstance(mon_res, dict):
            mon_res["new_entry_skipped"] = churn_reason
            return mon_res
        return {
            "action": "HOLD",
            "decision_stage": "CHURN_GUARD",
            "reason": churn_reason,
            "open_books": len(open_books),
        }

    # ── 6. Attempt new entry ─────────────────────────────────────────────
    new_res = _attempt_new_live_entry(
        symbol,
        scan_context,
        digest_id,
        intel,
        ai_verdict,
        ai_mode,
        now_iso,
        open_books=open_books,
    )
    if new_res and isinstance(mon_res, dict):
        # Preserve open-book state so the digest can show both the live book
        # and this scan's new-entry decision.
        new_res.setdefault("live_books", mon_res.get("live_books") or [])
        new_res.setdefault("closed", mon_res.get("closed") or [])
        new_res.setdefault("ai_exit_advice", mon_res.get("ai_exit_advice"))
    return new_res if new_res else mon_res


# ── Open Book Monitoring (Live) ──────────────────────────────────────────────


def _monitor_open_books_live(
    symbol: str,
    scan_context: dict,
    digest_id: str,
    intel: dict,
    open_books: list[dict],
    ai_mode: str,
    now_iso: str,
    exit_check: bool = False,
) -> dict | None:
    """Monitor existing open books for exit conditions (live mode).

    Same exit logic as paper but includes broker order polling for
    GTT status and premium monitoring via live quotes.
    """
    from config.symbol_classes import is_market_open
    from config.holidays import is_market_holiday
    from config.settings import _is_testing
    is_test = bool((scan_context or {}).get("is_test", False) or (scan_context or {}).get("force_monitor", False) or _is_testing)
    if not is_test:
        from datetime import timedelta
        now_ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
        if is_market_holiday(symbol, now_ist) or (not exit_check and not is_market_open(symbol, now_ist)):
            log.debug("[multileg-live] %s: Market closed or holiday — position tracking disabled", symbol)
            return {"action": "HOLD", "live_books": open_books, "closed": [], "reason": "Market closed or holiday — position tracking disabled"}

        # Guard against opening auction illiquidity / unformed order book noise (09:00-09:15 MCX, 09:15-09:20 NSE/BSE)
        hour = now_ist.hour
        minute = now_ist.minute
        is_mcx = any(m in symbol.upper() for m in ("NATURALGAS", "CRUDEOIL", "GOLD", "SILVER", "COPPER"))
        if not exit_check and ((is_mcx and hour == 9 and minute < 15) or (not is_mcx and hour == 9 and minute < 20)):
            log.info(
                "[multileg-live] %s: Opening auction/liquidity formation window (%s) — deferring exit evaluations",
                symbol,
                "09:00–09:15 MCX" if is_mcx else "09:15–09:20 NSE/BSE",
            )
            return {"action": "HOLD", "live_books": open_books, "closed": [], "reason": "Opening auction liquidity formation window — exit evaluation deferred"}

    from config.multileg_strategies import (
        DEFAULT_PROFIT_TARGET_PCT,
        DEFAULT_STOP_LOSS_PCT,
        DEFAULT_TIME_DECAY_EXIT_DTE,
    )
    # Function-level import: used by the AI CLOSE co-sign even when net_premium <= 0.
    from config.settings import LOT_SIZES
    from src.models.schema import (
        close_book,
        close_leg,
        get_open_book_legs,
        increment_adjustment_count,
    )

    closed_actions = []

    for book in open_books:
        _ok = True  # False when a broker exit failed and the book stays OPEN for retry
        book_id = book.get("book_id", "")
        trade_id = book.get("id", 0)
        strategy_type = book.get("strategy_type", "")
        net_premium = float(book.get("net_premium") or 0.0)
        total_pnl = float(book.get("total_pnl") or 0.0)
        profit_target_pct = float(
            book.get("profit_target_pct") or DEFAULT_PROFIT_TARGET_PCT
        )
        stop_loss_pct = float(
            book.get("stop_loss_pct") or DEFAULT_STOP_LOSS_PCT
        )
        time_decay_exit_dte = int(
            book.get("time_decay_exit_dte") or DEFAULT_TIME_DECAY_EXIT_DTE
        )
        legs = book.get("legs") or get_open_book_legs(trade_id)
        expiry = book.get("expiry") or (legs[0].get("expiry") if legs else "") or ""
        entry_underlying = float(book.get("entry_underlying") or 0.0)
        curr_und = float((scan_context or {}).get("underlying") or entry_underlying)
        max_loss = float(book.get("max_loss") or 0.0)
        adjustment_count = int(book.get("adjustment_count") or 0)

        # ── Update live PnL from current premiums ──────────────────────
        prev_pnl = float(book.get("total_pnl") or 0.0)
        total_pnl = _update_live_book_pnl(symbol, book, legs, scan_context)
        book["total_pnl"] = total_pnl
        if total_pnl != prev_pnl:
            log.debug(
                "[multileg-live] %s: book %s PnL updated to ₹%.1f",
                symbol,
                book_id,
                total_pnl,
            )

        # Refresh live leg deltas from option_rows so TESTED_SIDE checks live delta, not entry delta
        opt_rows = list((scan_context or {}).get("option_rows") or [])
        if opt_rows:
            for leg in legs:
                l_strike = float(leg.get("strike") or 0.0)
                l_type = str(leg.get("option_type") or "").upper()
                l_exp = str(leg.get("expiry") or expiry or "").strip()
                matched_delta = None
                for row in opt_rows:
                    r_exp = str(row.get("expiry") or "").strip()
                    if l_exp and r_exp and r_exp != l_exp:
                        continue
                    try:
                        r_stk = float(row.get("strike") or row.get("strike_price") or 0.0)
                    except (TypeError, ValueError):
                        continue
                    if abs(r_stk - l_strike) < 0.1 and str(row.get("option_type") or "").upper() == l_type:
                        if row.get("delta") is not None:
                            matched_delta = abs(float(row["delta"]))
                            break
                if matched_delta is not None:
                    leg["delta"] = matched_delta

        if not legs:
            log.warning(
                "[multileg-live] %s: book %s has no open legs — closing",
                symbol,
                book_id,
            )
            _ok = close_book(
                book_id, now_iso, "CLOSED", "NO_OPEN_LEGS", total_pnl, curr_und
            )
            closed_actions.append({
                "action": "CLOSED" if _ok else "CLOSE_PENDING",
                "book_id": book_id,
                "reason": "No open legs — auto-closed" if _ok else "No open legs — close write unconfirmed",
                "total_pnl": total_pnl,
            })
            continue

        # ── Decision Matrix Exit Priority Evaluation ─────────────────
        from config.decision_matrix_loader import get_decision_matrix_mode, load_decision_matrix
        from src.engine.exit_evaluator import evaluate_exit_priority, order_legs_for_exit

        from config.runtime_config import get_total_capital
        matrix_mode = get_decision_matrix_mode(symbol)
        dte = _dte_from_expiry(expiry)
        market_state = {
            "symbol": symbol,
            "underlying": curr_und,
            "total_pnl": total_pnl,
            "expiry": expiry,
            "days_to_expiry": dte,
            "option_rows": opt_rows,
            "candle_close_15m": (scan_context or {}).get("candle_close_15m"),
            "upcoming_event": (intel or {}).get("upcoming_event") or (scan_context or {}).get("upcoming_event"),
            "new_verdict": (intel or {}).get("verdict_label") or (scan_context or {}).get("verdict") or (scan_context or {}).get("regime"),
            "new_confidence": int((intel or {}).get("confidence") or (scan_context or {}).get("engine_confidence") or 0),
            "nymex_direction": (scan_context or {}).get("nymex_direction") or (intel or {}).get("nymex_direction"),
            "total_capital": get_total_capital(),
        }

        matrix_cfg = load_decision_matrix()
        matrix_exit_dec = evaluate_exit_priority(
            book=book,
            legs=legs,
            market_state=market_state,
            cfg=matrix_cfg,
            now_ist=datetime.now(IST),
        )

        if matrix_mode == "shadow":
            if matrix_exit_dec.should_exit:
                log.info(
                    "[exit_evaluator][SHADOW] %s book %s would exit: reason=%s (%s), priority=%s",
                    symbol,
                    book_id,
                    matrix_exit_dec.exit_reason,
                    matrix_exit_dec.details,
                    matrix_exit_dec.priority,
                )
        elif matrix_mode == "enforce":
            if matrix_exit_dec.should_exit:
                log.info(
                    "[exit_evaluator][ENFORCE] %s book %s exiting via priority %s (%s): %s",
                    symbol,
                    book_id,
                    matrix_exit_dec.exit_reason,
                    matrix_exit_dec.priority,
                    matrix_exit_dec.details,
                )
                exit_reason_str = f"{matrix_exit_dec.exit_reason} ({matrix_exit_dec.details})" if matrix_exit_dec.details else matrix_exit_dec.exit_reason
                _ok = _close_live_book(
                    symbol, book_id, matrix_exit_dec.ordered_legs or legs, now_iso,
                    "CLOSED",
                    exit_reason_str,
                    total_pnl,
                    exit_underlying=curr_und,
                )
                closed_actions.append({
                    "action": "CLOSED" if _ok else "CLOSE_PENDING",
                    "book_id": book_id,
                    "reason": exit_reason_str,
                    "total_pnl": total_pnl,
                })
                continue

        # ── Check exit conditions ──────────────────────────────────────
        # In matrix enforce mode, HARD_RISK/TARGET/EXPIRY are authoritative in evaluate_exit_priority.
        # Legacy 4a-4c only run when matrix_mode != "enforce" (plus dte < 0 expired safety net).
        if matrix_mode != "enforce":
            # 4a. Profit target
            if net_premium > 0:
                from config.settings import LOT_SIZES
                base_symbol = symbol.upper().split()[0] if symbol else symbol.upper()
                lot_size = LOT_SIZES.get(symbol, LOT_SIZES.get(base_symbol, 1))
                total_lots = max((int(leg.get("lots") or 1) for leg in legs), default=1)
                max_profit_rupees = net_premium * lot_size * total_lots
                profit_pct = total_pnl / max_profit_rupees if max_profit_rupees > 0 else 0.0
                if profit_pct >= profit_target_pct:
                    log.info(
                        "[multileg-live] %s: book %s hit profit target %.0f%% >= %.0f%%",
                        symbol,
                        book_id,
                        profit_pct * 100,
                        profit_target_pct * 100,
                    )
                    _ok = _close_live_book(
                        symbol, book_id, legs, now_iso,
                        "CLOSED",
                        f"PROFIT_TARGET ({profit_pct*100:.0f}% of max)",
                        total_pnl,
                        exit_underlying=curr_und,
                    )
                    closed_actions.append({
                        "action": "CLOSED" if _ok else "CLOSE_PENDING",
                        "book_id": book_id,
                        "reason": f"Profit target hit: {profit_pct*100:.0f}%",
                        "total_pnl": total_pnl,
                    })
                    continue

            # 4b. Stop loss
            stop_loss_threshold_rupees = _get_stop_loss_threshold_rupees(book, legs, symbol)
            if total_pnl <= -stop_loss_threshold_rupees:
                log.info(
                    "[multileg-live] %s: book %s hit stop loss — loss ₹%.1f exceeds cap ₹%.1f",
                    symbol,
                    book_id,
                    abs(total_pnl),
                    stop_loss_threshold_rupees,
                )
                _ok = _close_live_book(
                    symbol, book_id, legs, now_iso,
                    "CLOSED",
                    f"STOP_LOSS (loss ₹{abs(total_pnl):.0f} > cap ₹{stop_loss_threshold_rupees:.0f})",
                    total_pnl,
                    exit_underlying=curr_und,
                )
                closed_actions.append({
                    "action": "CLOSED" if _ok else "CLOSE_PENDING",
                    "book_id": book_id,
                    "reason": f"Stop loss hit: ₹{abs(total_pnl):.0f} loss",
                    "total_pnl": total_pnl,
                })
                continue

        # 4c. Time decay / expired contract exit
        dte = _dte_from_expiry(expiry)
        now_ist = datetime.now(IST)
        is_mcx = symbol in ("NATURALGAS", "CRUDEOIL", "GOLD", "SILVER")
        is_weekly_index = symbol in ("NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY", "MIDCPNIFTY")
        is_expiry_close = False
        if dte == 0:
            if is_mcx:
                from src.engine.time_guards import get_mcx_close_time
                mcx_h, mcx_m = get_mcx_close_time(now_ist)
                cut_m = max(0, mcx_m - 5)
                is_expiry_close = (now_ist.hour > mcx_h or (now_ist.hour == mcx_h and now_ist.minute >= cut_m))
            else:
                # Expiry day mandatory exit at 15:15 IST (precedes both 15:30 Dec 7+ index halt and 15:40 legacy)
                is_expiry_close = (now_ist.hour > 15 or (now_ist.hour == 15 and now_ist.minute >= 15))

        if matrix_mode == "enforce":
            should_exit_time_decay = (dte < 0)
            exit_reason_str = f"EXPIRED (DTE {dte})"
        elif is_weekly_index:
            should_exit_time_decay = (
                (dte == 0 and is_expiry_close) or
                (dte < 0)
            )
            exit_reason_str = "EXPIRY_SQUAREOFF (15:15 IST)" if (dte == 0 and is_expiry_close) else f"EXPIRED (DTE {dte})"
        else:
            should_exit_time_decay = (
                (time_decay_exit_dte > 0 and dte < time_decay_exit_dte and dte > 0) or
                (dte == 0 and is_expiry_close) or
                (dte < 0)
            )
            exit_reason_str = f"EXPIRY_SQUAREOFF ({'MCX close' if is_mcx else '15:15 IST'})" if (dte == 0 and is_expiry_close) else f"TIME_DECAY (DTE {dte} < {time_decay_exit_dte})"

        if should_exit_time_decay:
            log.info(
                "[multileg-live] %s: book %s time decay exit — DTE %d (time_decay_exit_dte=%d)",
                symbol,
                book_id,
                dte,
                time_decay_exit_dte,
            )
            _ok = _close_live_book(
                symbol, book_id, legs, now_iso,
                "CLOSED",
                exit_reason_str,
                total_pnl,
                exit_underlying=curr_und,
            )
            closed_actions.append({
                "action": "CLOSED" if _ok else "CLOSE_PENDING",
                "book_id": book_id,
                "reason": exit_reason_str,
                "total_pnl": total_pnl,
            })
            continue

        # 4d. Structural Invalidation exit (spot breached thesis invalidation level)
        inval_spot = None
        raw_inval = book.get("structural_invalidation_spot")
        if raw_inval is not None and float(raw_inval or 0.0) > 0:
            inval_spot = float(raw_inval)
        else:
            inval_match = re.search(r"Invalidation:\s*(?:Spot\s*)?([0-9.]+)", str(book.get("entry_reason") or book.get("reason") or ""))
            if inval_match:
                try:
                    inval_spot = float(inval_match.group(1))
                except (ValueError, TypeError):
                    inval_spot = None

        if inval_spot is not None and inval_spot > 0:
            try:
                strat_upper = str(strategy_type or "").upper()
                is_bull_strat = "BULL" in strat_upper or strat_upper in ("LONG_CALL", "SHORT_PUT")
                is_bear_strat = "BEAR" in strat_upper or strat_upper in ("LONG_PUT", "SHORT_CALL")

                is_invalidated = False
                if is_bull_strat and curr_und < inval_spot:
                    is_invalidated = True
                elif is_bear_strat and curr_und > inval_spot:
                    is_invalidated = True
                elif not is_bull_strat and not is_bear_strat and entry_underlying > 0:
                    if inval_spot < entry_underlying and curr_und < inval_spot:
                        is_invalidated = True
                    elif inval_spot > entry_underlying and curr_und > inval_spot:
                        is_invalidated = True

                if is_invalidated:
                    log.info(
                        "[multileg-live] %s: book %s hit structural invalidation — spot %.2f breached level %.2f",
                        symbol, book_id, curr_und, inval_spot,
                    )
                    _ok = _close_live_book(
                        symbol, book_id, legs, now_iso,
                        "CLOSED",
                        f"STRUCTURAL_INVALIDATION (spot {curr_und:.1f} breached level {inval_spot:.1f})",
                        total_pnl,
                        exit_underlying=curr_und,
                    )
                    closed_actions.append({
                        "action": "CLOSED" if _ok else "CLOSE_PENDING",
                        "book_id": book_id,
                        "reason": f"Structural invalidation hit: spot {curr_und:.1f} breached {inval_spot:.1f}",
                        "total_pnl": total_pnl,
                    })
                    continue
            except Exception as _ie:
                log.debug("[multileg-live] Invalidation check error: %s", _ie)

        # 4e. AI exit advice (full and boost_only; skip during mechanical exit polls, Finding C22)
        is_poll = exit_check or str(digest_id).startswith("poll_") or (intel or {}).get("is_exit_poll", False)
        if ai_mode in ("full", "boost_only") and not is_poll:
            try:
                from src.engine.llm_enrichment import get_multileg_exit_advice

                advice = get_multileg_exit_advice(
                    symbol, book, legs, scan_context, intel
                )
                if advice and isinstance(advice, dict):
                    action = (advice.get("action") or "HOLD").upper()
                    reasoning = advice.get("reasoning", "")
                    if action != "CLOSE":
                        # "Consecutive" CLOSE confirmation means back-to-back cycles.
                        _AI_CLOSE_PENDING_BOOKS.pop(book_id, None)

                    if action == "CLOSE":
                        from config.runtime_config import load_runtime_config
                        exit_advisor_enabled = load_runtime_config().get("live_ai_exit_advisor_enabled", True)
                        if exit_advisor_enabled:
                            # 0DTE Safety Guard: For weekly index options on expiry day (DTE 0) before 13:00 IST,
                            # do NOT autonomously close if P&L >= 0 (e.g. early morning time/pin-risk hallucinations).
                            if is_weekly_index and dte == 0 and now_ist.hour < 13 and total_pnl >= 0:
                                log.info(
                                    "[multileg-live] %s: book %s — Suppressed premature 0DTE morning AI close (%s IST, PnL=₹%.0f): %s",
                                    symbol,
                                    book_id,
                                    now_ist.strftime("%H:%M"),
                                    total_pnl,
                                    reasoning,
                                )
                                continue

                            # Non-Expiry Guard: For weekly index options on non-expiry days (DTE > 0),
                            # strictly suppress AI closes that cite expiry day, 0DTE, or time decay triggers.
                            lower_reason = reasoning.lower()
                            is_expiry_reason = any(term in lower_reason for term in (
                                "dte is 0", "dte 0", "0 dte", "0dte", "zero days to", "0 days to",
                                "expiry day", "past 13:00", "past the 13:00", "time decay",
                                "expiry-day", "expiration day", "time exit", "time-exit"
                            ))
                            if is_weekly_index and dte > 0 and is_expiry_reason:
                                _AI_CLOSE_PENDING_BOOKS.pop(book_id, None)
                                log.warning(
                                    "[multileg-live] %s: book %s — Suppressed false AI expiry/time-decay close on non-expiry day (DTE=%d, expiry=%s): %s",
                                    symbol,
                                    book_id,
                                    dte,
                                    expiry,
                                    reasoning,
                                )
                                continue

                            # AI-Authority Gate (replaces legacy is_consecutive/pnl_co_sign heuristics).
                            # evaluate_exit_priority with ai_verdict checks close_allowed_min_profit_credit_pct (30%)
                            # and close_allowed_min_loss_stop_ratio (50%) from ai_authority config block.
                            import time as _time
                            now_ts = _time.time()
                            ai_exit_dec = evaluate_exit_priority(
                                book=book,
                                legs=legs,
                                market_state=market_state,
                                cfg=matrix_cfg,
                                now_ist=now_ist,
                                ai_verdict=advice,
                            )
                            if not (ai_exit_dec.should_exit and ai_exit_dec.exit_reason == "AI_TIGHTEN"):
                                log.info(
                                    "[multileg-live] %s: book %s — AI CLOSE rejected by ai_authority gate"
                                    " (PnL=₹%.0f not yet at 30%% profit or 50%% SL ratio): %s",
                                    symbol,
                                    book_id,
                                    total_pnl,
                                    reasoning,
                                )
                                _AI_CLOSE_PENDING_BOOKS.pop(book_id, None)
                                continue

                            # Cluster / Mass-Exit Breaker: Throttle if more than 3 AI closes trigger within 15 minutes
                            _AI_CLOSE_EVENT_TIMESTAMPS[:] = [ts for ts in _AI_CLOSE_EVENT_TIMESTAMPS if (now_ts - ts) <= 900]
                            if len(_AI_CLOSE_EVENT_TIMESTAMPS) >= MAX_AI_CLOSES_PER_15M_WINDOW:
                                log.warning(
                                    "[multileg-live] %s: book %s — AI CLOSE throttled by mass-close circuit breaker (%d closes in last 15m >= cap %d): %s",
                                    symbol,
                                    book_id,
                                    len(_AI_CLOSE_EVENT_TIMESTAMPS),
                                    MAX_AI_CLOSES_PER_15M_WINDOW,
                                    reasoning,
                                )
                                continue

                            # Authorized — record timestamp, clear pending flag and proceed to close
                            _AI_CLOSE_EVENT_TIMESTAMPS.append(now_ts)
                            _AI_CLOSE_PENDING_BOOKS.pop(book_id, None)

                            log.info(
                                "[multileg-live] %s: book %s — AI executing CLOSE authorized by ai_authority gate"
                                " (ai_tighten=%s, detail=%s): %s",
                                symbol,
                                book_id,
                                ai_exit_dec.should_exit,
                                ai_exit_dec.details,
                                reasoning,
                            )
                            clean_reason = " ".join(reasoning.split()).strip()
                            exit_reason_str = f"CLOSED_AI_EXIT ({clean_reason})" if clean_reason else "CLOSED_AI_EXIT"
                            _ok = _close_live_book(
                                symbol, book_id, legs, now_iso,
                                "CLOSED",
                                exit_reason_str,
                                total_pnl,
                                exit_underlying=curr_und,
                            )
                            closed_actions.append({
                                "action": "CLOSED" if _ok else "CLOSE_PENDING",
                                "book_id": book_id,
                                "reason": exit_reason_str,
                                "total_pnl": total_pnl,
                            })
                            continue
                        else:
                            log.info(
                                "[multileg-live] %s: book %s — AI recommends CLOSE (advisory only; AI Exit Advisor disabled): %s",
                                symbol,
                                book_id,
                                reasoning,
                            )
                    elif action == "ADJUST":
                        adjustment_details = advice.get("adjustment")
                        from config.runtime_config import load_runtime_config
                        exit_advisor_enabled = load_runtime_config().get("live_ai_exit_advisor_enabled", True)
                        if exit_advisor_enabled and adjustment_details and adjustment_count < 3:
                            # Gate ADJUST through AI_TIGHTEN authority check (parity with paper)
                            adj_auth_dec = evaluate_exit_priority(
                                book=book,
                                legs=legs,
                                market_state=market_state,
                                cfg=matrix_cfg,
                                now_ist=datetime.now(IST),
                                ai_verdict=advice,
                            )
                            if not (adj_auth_dec.should_exit and adj_auth_dec.exit_reason == "AI_TIGHTEN"):
                                log.info(
                                    "[multileg-live] %s: book %s — AI ADJUST rejected by ai_authority gate (PnL=₹%.0f): %s",
                                    symbol, book_id, total_pnl, reasoning,
                                )
                            else:
                                from src.engine.risk_engine import check_live_risk_limits
                                risk_ok, risk_reason = check_live_risk_limits(symbol, scan_context=scan_context)
                                if not risk_ok:
                                    log.warning(
                                        "[multileg-live] %s: book %s — AI ADJUST blocked by risk limits: %s",
                                        symbol, book_id, risk_reason,
                                    )
                                else:
                                    roll_res = _execute_live_leg_roll(
                                        symbol=symbol,
                                        book=book,
                                        legs=legs,
                                        adjustment_details=adjustment_details,
                                        scan_context=scan_context,
                                        reasoning=reasoning,
                                        now_iso=now_iso,
                                        stop_loss_pct=stop_loss_pct,
                                    )
                                    if roll_res.get("rolled"):
                                        ai_advice_seen["action"] = "ADJUSTED"
                                        legs = roll_res["legs"]
                                        net_premium = roll_res["net_premium"]
                                        adjustment_count += 1
                                        book["adjustment_count"] = adjustment_count
                                        book["net_premium"] = net_premium
                        elif not exit_advisor_enabled and adjustment_details and adjustment_count < 3:
                            log.info(
                                "[multileg-live] %s: book %s — AI recommends ADJUST (advisory only; AI Exit Advisor disabled): %s",
                                symbol,
                                book_id,
                                reasoning,
                            )
                        else:
                            log.info(
                                "[multileg-live] %s: book %s — ADJUST advisory ignored; max adjustments (%d) reached or no details",
                                symbol,
                                book_id,
                                adjustment_count,
                            )
            except Exception as e:
                log.warning(
                    "[multileg-live] %s: AI exit advice failed: %s",
                    symbol,
                    e,
                )

    if closed_actions:
        try:
            from src.engine.trade_audit import audit_session_level_multileg_closes
            audit_session_level_multileg_closes()
        except Exception as _ae:
            log.debug("[multileg-live] Session audit check failed: %s", _ae)

        return {
            "action": "MONITORED",
            "closed": closed_actions,
            "open_books_remaining": len(open_books) - len(
                [a for a in closed_actions if a.get("action") == "CLOSED"]
            ),
        }

    log.debug(
        "[multileg-live] %s: %d open book(s) — all within thresholds",
        symbol,
        len(open_books),
    )
    return {
        "action": "HOLD",
        "open_books": len(open_books),
        "reason": "No exit conditions met",
    }


def _update_live_book_pnl(
    symbol: str, book: dict, legs: list[dict], scan_context: dict
) -> float:
    """Calculate and return updated total PnL for a live multi-leg book."""
    from config.settings import LOT_SIZES
    from src.engine.multileg_pnl import calc_leg_pnl, _resolve_leg_current_premium
    from src.models.schema import get_read_conn, update_multi_leg_leg_current_premium, update_multi_leg_trade_pnl

    base_sym = symbol.upper().split()[0] if symbol else ""
    lot_size = LOT_SIZES.get(symbol, LOT_SIZES.get(base_sym, 1))

    total_pnl = 0.0
    for leg in legs:
        strike = float(leg.get("strike") or 0.0)
        option_type = (leg.get("option_type") or "").upper()
        entry_premium = float(
            leg.get("entry_premium") or leg.get("premium") or 0.0
        )
        lots = int(leg.get("lots") or 1)
        side = (leg.get("side") or "SELL").upper()

        current_premium = _resolve_leg_current_premium(symbol, leg, scan_context, book)
        leg["current_premium"] = current_premium

        # Persist MTM premium to DB for dashboard/digest visibility (F15)
        leg_id = leg.get("id")
        if leg_id:
            try:
                update_multi_leg_leg_current_premium(int(leg_id), float(current_premium))
            except Exception as e:
                log.debug("[multileg-live] %s: MTM persist failed for leg %s: %s", symbol, leg_id, e)

        total_pnl += calc_leg_pnl(entry_premium, current_premium, side, lots, lot_size)

    # Persist total MTM PnL to DB for dashboard/digest visibility (F15)
    book_id = book.get("book_id")
    if book_id:
        try:
            update_multi_leg_trade_pnl(book_id, round(total_pnl, 2))
        except Exception:
            pass

    return total_pnl


def _execute_live_leg_roll(
    *,
    symbol: str,
    book: dict,
    legs: list[dict],
    adjustment_details: dict,
    scan_context: dict | None,
    reasoning: str,
    now_iso: str,
    stop_loss_pct: float,
) -> dict:
    """Execute a safe close-first 2-order defensive roll for a short live/shadow leg.

    Invariants:
    - Never creates naked short exposure (old SELL leg must confirm COMPLETE before new SELL leg).
    - Never rolls closer ITM, inverts a long wing, or duplicates an open strike in the book.
    - Respects broker_gate (operation='ADJUSTMENT') and book leg origin (_is_real_broker_leg).
    - Cancels old active GTT before closing; attaches SL-only single-trigger GTT to replacement leg.
    - Persists gtt_order_id + exit_order_id atomically via execute_multi_leg_adjustment().
    """
    import uuid
    from config.settings import LOT_SIZES
    from config.symbol_classes import get_kite_exchange
    from src.engine.broker_gate import authorize_broker_execution
    from src.engine.multileg_pnl import _resolve_leg_current_premium
    from src.engine.symbol_resolver import resolve_instrument
    from src.engine.trade_plan import get_option_premium
    from src.models.schema import close_leg, execute_multi_leg_adjustment, get_conn

    book_id = str(book.get("book_id") or "")
    expiry = str(book.get("expiry") or (legs[0].get("expiry") if legs else "") or "").strip()
    entry_underlying = float(book.get("entry_underlying") or 0.0)
    curr_und = float((scan_context or {}).get("underlying") or entry_underlying)
    opt_rows = list((scan_context or {}).get("option_rows") or [])
    base_sym = symbol.upper().split()[0] if symbol else ""
    lot_size = LOT_SIZES.get(symbol, LOT_SIZES.get(base_sym, 1))
    adjustment_count = int(book.get("adjustment_count") or 0)

    close_strike = float(adjustment_details.get("close_strike") or 0.0)
    close_opt = str(adjustment_details.get("close_option_type") or "").upper().strip()
    new_strike = float(adjustment_details.get("new_strike") or 0.0)
    new_opt = str(adjustment_details.get("new_option_type") or close_opt).upper().strip()
    adj_rationale = str(adjustment_details.get("rationale") or reasoning)

    # 1. Match target leg strictly among OPEN legs
    target_leg = None
    for l in legs:
        if abs(float(l.get("strike") or 0.0) - close_strike) < 0.01 and str(l.get("option_type") or "").upper().strip() == close_opt:
            target_leg = l
            break
    if not target_leg and close_opt:
        same_opt_legs = [l for l in legs if str(l.get("option_type") or "").upper().strip() == close_opt and str(l.get("side") or "").upper().strip() == "SELL"]
        if len(same_opt_legs) == 1:
            target_leg = same_opt_legs[0]

    if not target_leg or not target_leg.get("id"):
        log.warning("[multileg-live] %s: book %s — AI roll aborted (target leg %.1f %s not found)", symbol, book_id, close_strike, close_opt)
        return {"rolled": False, "reason": "TARGET_LEG_NOT_FOUND"}

    target_side = str(target_leg.get("side") or "SELL").upper().strip()
    target_stk = float(target_leg.get("strike") or 0.0)
    target_opt = str(target_leg.get("option_type") or close_opt).upper().strip()
    target_lots = int(target_leg.get("lots") or 1)
    leg_expiry = str(target_leg.get("expiry") or expiry).strip()
    target_leg_id = int(target_leg["id"])

    # Only allow rolling short option legs on the same option type
    if target_side != "SELL" or new_opt not in ("CE", "PE") or new_opt != target_opt or new_strike <= 0:
        log.warning(
            "[multileg-live] %s: book %s — AI roll rejected (only same-type short leg rolls allowed: %s %.1f %s -> %.1f %s)",
            symbol, book_id, target_side, target_stk, target_opt, new_strike, new_opt,
        )
        return {"rolled": False, "reason": "INVALID_ROLL_TYPE"}

    # Reject duplicate open strike on the same side/option_type
    for l in legs:
        if l.get("id") != target_leg.get("id") and str(l.get("option_type") or "").upper().strip() == new_opt and abs(float(l.get("strike") or 0.0) - new_strike) < 0.01:
            log.warning("[multileg-live] %s: book %s — AI roll rejected (strike %.1f %s already open in book)", symbol, book_id, new_strike, new_opt)
            return {"rolled": False, "reason": "DUPLICATE_STRIKE"}

    # Strict OTM direction + no long-wing inversion
    if new_opt == "PE":
        if new_strike >= target_stk:
            log.warning("[multileg-live] %s: book %s — AI roll rejected (Put roll must move further OTM: %.1f >= %.1f)", symbol, book_id, new_strike, target_stk)
            return {"rolled": False, "reason": "NOT_FURTHER_OTM"}
        pe_wings = [float(l.get("strike") or 0.0) for l in legs if str(l.get("option_type") or "").upper().strip() == "PE" and str(l.get("side") or "").upper().strip() == "BUY"]
        if pe_wings and new_strike <= max(pe_wings):
            log.warning("[multileg-live] %s: book %s — AI roll rejected (Put roll would breach/invert wing: %.1f <= %.1f)", symbol, book_id, new_strike, max(pe_wings))
            return {"rolled": False, "reason": "WING_INVERSION"}
    else:
        if new_strike <= target_stk:
            log.warning("[multileg-live] %s: book %s — AI roll rejected (Call roll must move further OTM: %.1f <= %.1f)", symbol, book_id, new_strike, target_stk)
            return {"rolled": False, "reason": "NOT_FURTHER_OTM"}
        ce_wings = [float(l.get("strike") or 0.0) for l in legs if str(l.get("option_type") or "").upper().strip() == "CE" and str(l.get("side") or "").upper().strip() == "BUY"]
        if ce_wings and new_strike >= min(ce_wings):
            log.warning("[multileg-live] %s: book %s — AI roll rejected (Call roll would breach/invert wing: %.1f >= %.1f)", symbol, book_id, new_strike, min(ce_wings))
            return {"rolled": False, "reason": "WING_INVERSION"}

    # 2. Resolve live premiums & delta for replacement leg
    new_prem = get_option_premium(
        symbol=symbol, expiry=leg_expiry, strike=new_strike, option_type=new_opt,
        option_rows=opt_rows, underlying_price=curr_und,
    ) or 0.0
    if new_prem <= 0:
        for row in opt_rows:
            r_exp = str(row.get("expiry") or "").strip()
            if leg_expiry and r_exp and r_exp != leg_expiry:
                continue
            if abs(float(row.get("strike") or 0.0) - new_strike) < 0.01 and str(row.get("option_type") or "").upper().strip() == new_opt:
                new_prem = float(row.get("ltp") or 0.0)
                break
    if new_prem <= 0:
        log.warning("[multileg-live] %s: book %s — AI roll aborted (no valid premium for %.1f %s)", symbol, book_id, new_strike, new_opt)
        return {"rolled": False, "reason": "NO_NEW_PREMIUM"}

    new_delta_val = 0.20 if new_opt == "CE" else -0.20
    for row in opt_rows:
        r_exp = str(row.get("expiry") or "").strip()
        if leg_expiry and r_exp and r_exp != leg_expiry:
            continue
        if abs(float(row.get("strike") or 0.0) - new_strike) < 0.01 and str(row.get("option_type") or "").upper().strip() == new_opt:
            if row.get("delta") is not None:
                _rd = abs(float(row["delta"]))
                new_delta_val = -_rd if new_opt == "CE" else _rd
            break

    close_est_prem = _resolve_leg_current_premium(symbol, target_leg, scan_context, book)
    is_real_leg = _is_real_broker_leg(target_leg)

    # 3. Broker Gate check (fail-closed)
    auth = authorize_broker_execution(symbol, operation="ADJUSTMENT", scan_context=scan_context)
    if is_real_leg and (not auth.is_authorized or auth.is_shadow):
        log.warning(
            "[multileg-live] %s: book %s — AI ADJUST blocked by broker gate (%s, is_shadow=%s)",
            symbol, book_id, auth.reason, auth.is_shadow,
        )
        _alert(
            f"adjust-blocked:{book_id}",
            f"⚠️ **[MULTILEG LIVE]** `{symbol}` book `{book_id}` — AI ADJUST `{target_stk:.0f}->{new_strike:.0f} {new_opt}` "
            f"blocked by broker gate: {auth.reason}",
            every_s=3600,
        )
        return {"rolled": False, "reason": f"BROKER_GATE:{auth.reason}"}

    # ── Shadow leg path (DB-only atomic roll) ─────────────────────────
    if not is_real_leg:
        new_leg_dict = {
            "book_id": book_id,
            "expiry": leg_expiry,
            "trade_mode": str(book.get("trade_mode") or "SHADOW").upper(),
            "side": "SELL",
            "lots": target_lots,
            "strike": new_strike,
            "option_type": new_opt,
            "entry_premium": float(new_prem),
            "current_premium": float(new_prem),
            "exit_premium": 0.0,
            "delta": new_delta_val,
            "theta": 0.0,
            "vega": 0.0,
            "iv": 0.0,
            "rationale": adj_rationale,
            "status": "OPEN",
            "closed_at": None,
            "exit_reason": None,
            "broker_order_id": f"sh-roll-{uuid.uuid4().hex[:8]}",
            "gtt_order_id": None,
        }
        rem_legs = [l for l in legs if l.get("id") != target_leg.get("id")] + [new_leg_dict]
        new_net_prem = round(
            sum(float(l.get("entry_premium") or 0.0) for l in rem_legs if str(l.get("side") or "SELL").upper() == "SELL")
            - sum(float(l.get("entry_premium") or 0.0) for l in rem_legs if str(l.get("side") or "SELL").upper() == "BUY"),
            2,
        )
        ok = execute_multi_leg_adjustment(
            book_id=book_id,
            close_leg_id=target_leg_id,
            exit_premium=close_est_prem,
            new_leg=new_leg_dict,
            new_net_premium=new_net_prem,
        )
        if not ok:
            return {"rolled": False, "reason": "DB_ROLL_FAILED"}
        log.info(
            "[multileg-live] %s: SHADOW book %s — rolled %s %.1f @ %.2f -> %.1f @ %.2f (adj #%d)",
            symbol, book_id, new_opt, target_stk, close_est_prem, new_strike, new_prem, adjustment_count + 1,
        )
        return {"rolled": True, "legs": rem_legs, "net_premium": new_net_prem}

    # ── Real Kite broker path (pre-flight -> cancel GTT -> BUY close -> SELL open -> SL-only GTT -> DB) ──
    from src.engine.live_trading import (
        cancel_kite_gtt,
        confirm_order_fill,
        get_kite_client,
        get_order_execution_details,
        place_kite_gtt,
        place_kite_order,
    )

    try:
        kite = get_kite_client()
    except Exception as k_err:
        log.error("[multileg-live] %s: could not get Kite client for live roll: %s", symbol, k_err)
        kite = None
    if kite is None:
        return {"rolled": False, "reason": "NO_KITE_CLIENT"}

    # Pre-resolve BOTH legs before mutating anything at broker
    old_resolved = resolve_instrument(symbol=symbol, expiry=leg_expiry, strike=target_stk, option_type=target_opt)
    new_resolved = resolve_instrument(symbol=symbol, expiry=leg_expiry, strike=new_strike, option_type=new_opt)
    if not old_resolved or not old_resolved.get("tradingsymbol") or not new_resolved or not new_resolved.get("tradingsymbol"):
        log.warning(
            "[multileg-live] %s: book %s — AI roll aborted (instrument resolve failed: old=%s new=%s)",
            symbol, book_id, bool(old_resolved), bool(new_resolved),
        )
        return {"rolled": False, "reason": "INSTRUMENT_RESOLVE_FAILED"}

    exchange = get_kite_exchange(symbol)
    quantity = target_lots * lot_size
    old_gtt_id = target_leg.get("gtt_order_id")
    old_gtt_state = "INACTIVE"

    if old_gtt_id:
        try:
            old_gtt_state, gtt_fill_price = _check_gtt_state(kite, old_gtt_id)
        except Exception as gtt_err:
            log.error("[multileg-live] %s: roll aborted — cannot verify GTT %s state: %s", symbol, old_gtt_id, gtt_err)
            return {"rolled": False, "reason": "GTT_CHECK_FAILED"}
        if old_gtt_state == "FILLED":
            px = gtt_fill_price if gtt_fill_price > 0 else close_est_prem
            close_leg(target_leg_id, now_iso, px, f"AI_ADJUST_ABORTED_GTT_{old_gtt_id}_FILLED")
            log.warning("[multileg-live] %s: roll aborted — old GTT %s already filled @ ₹%.2f; leg closed in DB", symbol, old_gtt_id, px)
            return {"rolled": False, "reason": "OLD_GTT_ALREADY_FILLED"}

    if _broker_position_is_flat(kite, old_resolved["tradingsymbol"]):
        close_leg(target_leg_id, now_iso, close_est_prem, f"AI_ADJUST_ABORTED_ALREADY_FLAT")
        log.warning("[multileg-live] %s: roll aborted — %s already flat at broker; leg closed in DB", symbol, old_resolved["tradingsymbol"])
        return {"rolled": False, "reason": "OLD_LEG_ALREADY_FLAT"}

    # Pre-flight post-roll basket margin check (BUY old + SELL new)
    try:
        margin_params = [
            {"exchange": exchange, "tradingsymbol": old_resolved["tradingsymbol"], "transaction_type": "BUY", "variety": "regular", "product": "NRML", "order_type": "MARKET", "quantity": quantity, "price": 0},
            {"exchange": exchange, "tradingsymbol": new_resolved["tradingsymbol"], "transaction_type": "SELL", "variety": "regular", "product": "NRML", "order_type": "MARKET", "quantity": quantity, "price": 0},
        ]
        bm = kite.basket_order_margins(margin_params, consider_positions=True)
        req_margin = float(((bm or {}).get("initial") or {}).get("total") or 0.0)
        margins = kite.margins() or {}
        eq = margins.get("equity") or margins.get("commodity") or {}
        avail = float((eq.get("available") or {}).get("live_balance") or eq.get("net") or 0.0)
        if req_margin > 0 and avail > 0 and req_margin > avail:
            log.warning(
                "[multileg-live] %s: book %s — AI roll blocked by pre-flight margin (required ₹%.0f > available ₹%.0f)",
                symbol, book_id, req_margin, avail,
            )
            return {"rolled": False, "reason": "BLOCKED_MARGIN"}
    except Exception as m_err:
        log.warning("[multileg-live] %s: pre-flight roll margin check unavailable (%s) — aborting roll fail-closed", symbol, m_err)
        return {"rolled": False, "reason": "MARGIN_CHECK_FAILED"}

    # Step A: Cancel old protective GTT BEFORE closing old short leg (prevents double-fill race)
    if old_gtt_id and old_gtt_state == "ACTIVE":
        if not cancel_kite_gtt(kite, old_gtt_id, shadow_mode=False):
            log.error("[multileg-live] %s: failed to cancel old GTT %s — aborting roll", symbol, old_gtt_id)
            return {"rolled": False, "reason": "OLD_GTT_CANCEL_FAILED"}

    def _restore_old_sl_gtt() -> None:
        if not old_gtt_id or old_gtt_state != "ACTIVE":
            return
        try:
            old_entry = float(target_leg.get("entry_premium") or close_est_prem or 0.0)
            if old_entry <= 0:
                return
            sl_p = min(max(float(stop_loss_pct or 1.0), 0.4), 1.5)
            sl_trig = round(old_entry * (1.0 + sl_p), 2)
            sl_lim = round(sl_trig * 1.05, 2)
            restored_id = place_kite_gtt(
                kite=kite, symbol=symbol, exchange=exchange,
                tradingsymbol=old_resolved["tradingsymbol"], transaction_type="BUY",
                quantity=quantity, trigger_values=[sl_trig], limit_prices=[sl_lim],
                last_price=close_est_prem or old_entry, shadow_mode=False,
                tick_size=float(old_resolved.get("tick_size") or 0.05),
            )
            if restored_id:
                with get_conn() as _c:
                    _c.execute("UPDATE multi_leg_legs SET gtt_order_id=? WHERE id=?", (str(restored_id), target_leg_id))
        except Exception as re_err:
            log.error("[multileg-live] %s: failed restoring old SL GTT after aborted roll: %s", symbol, re_err)

    # Step B: Close old short leg (BUY) and verify COMPLETE
    try:
        close_oid = place_kite_order(
            kite, symbol, exchange, old_resolved["tradingsymbol"], "BUY", quantity,
            shadow_mode=False, expected_price=close_est_prem,
            tick_size=float(old_resolved.get("tick_size") or 0.05),
            dte=_dte_from_expiry(leg_expiry), marketable=True,
        )
    except Exception as c_err:
        log.error("[multileg-live] %s: roll close order FAILED for leg %d: %s", symbol, target_leg_id, c_err)
        _restore_old_sl_gtt()
        return {"rolled": False, "reason": "CLOSE_ORDER_FAILED"}

    try:
        with get_conn() as _c:
            _c.execute("UPDATE multi_leg_legs SET exit_order_id=? WHERE id=?", (str(close_oid), target_leg_id))
    except Exception:
        log.warning("[multileg-live] %s: failed persisting exit_order_id %s on leg %d", symbol, close_oid, target_leg_id)

    c_status, c_msg = confirm_order_fill(kite, close_oid, shadow_mode=False)
    if c_status != "COMPLETE":
        if c_status not in ("REJECTED", "CANCELLED"):
            c_status, c_filled = _cancel_pending_order(kite, close_oid)
        else:
            c_filled = _filled_qty(kite, close_oid)
        if c_status != "COMPLETE" and c_filled < quantity:
            if c_status in ("REJECTED", "CANCELLED") and c_filled == 0:
                try:
                    with get_conn() as _c:
                        _c.execute("UPDATE multi_leg_legs SET exit_order_id=NULL WHERE id=?", (target_leg_id,))
                except Exception:
                    pass
                _restore_old_sl_gtt()
                log.warning("[multileg-live] %s: roll close order %s cleanly %s — roll aborted", symbol, close_oid, c_status)
                return {"rolled": False, "reason": f"CLOSE_{c_status}"}
            _alert(
                f"roll-close-uncertain:{book_id}",
                f"🚨 **[MULTILEG LIVE CRITICAL]** `{symbol}` book `{book_id}` roll close order `{close_oid}` "
                f"is `{c_status}` (filled {c_filled}/{quantity}). Replacement leg NOT placed — verify Kite manually!",
            )
            return {"rolled": False, "reason": "CLOSE_FILL_UNCERTAIN"}

    close_avg, _ = get_order_execution_details(kite, close_oid)
    close_fill_prem = float(close_avg) if close_avg > 0 else float(close_est_prem)

    # Step C: Open replacement short leg (SELL) and verify COMPLETE
    try:
        new_oid = place_kite_order(
            kite, symbol, exchange, new_resolved["tradingsymbol"], "SELL", quantity,
            shadow_mode=False, expected_price=float(new_prem),
            tick_size=float(new_resolved.get("tick_size") or 0.05),
            dte=_dte_from_expiry(leg_expiry), marketable=True,
        )
    except Exception as n_err:
        # Safe flat-hedged state: old short leg closed, long wing remains open!
        close_leg(target_leg_id, now_iso, close_fill_prem, "AI_ADJUST_CLOSE_ONLY_NEW_LEG_FAILED", exit_order_id=str(close_oid))
        log.critical("[multileg-live] %s: book %s — old leg closed (%s @ ₹%.2f) but new SELL %.1f %s FAILED (%s); DB synced flat-hedged", symbol, book_id, close_oid, close_fill_prem, new_strike, new_opt, n_err)
        _alert(
            f"roll-new-failed:{book_id}",
            f"🚨 **[MULTILEG LIVE CRITICAL]** `{symbol}` book `{book_id}` rolled leg closed (`{target_stk:.0f} {new_opt}` @ ₹{close_fill_prem:.2f}, OID `{close_oid}`), "
            f"but opening `{new_strike:.0f} {new_opt}` FAILED: `{n_err}`. Old leg marked CLOSED in DB; long wing remains open (no naked short).",
        )
        return {"rolled": False, "reason": "NEW_LEG_ORDER_FAILED"}

    n_status, n_msg = confirm_order_fill(kite, new_oid, shadow_mode=False)
    n_filled = quantity if n_status == "COMPLETE" else 0
    if n_status != "COMPLETE":
        if n_status not in ("REJECTED", "CANCELLED"):
            n_status, n_filled = _cancel_pending_order(kite, new_oid)
        else:
            n_filled = _filled_qty(kite, new_oid)
        if n_status == "COMPLETE" or n_filled >= quantity:
            n_status = "COMPLETE"
            n_filled = quantity
        elif n_filled == 0:
            close_leg(target_leg_id, now_iso, close_fill_prem, "AI_ADJUST_CLOSE_ONLY_NEW_LEG_UNFILLED", exit_order_id=str(close_oid))
            log.critical("[multileg-live] %s: book %s — new leg order %s ended %s (0 filled); old leg marked CLOSED in DB (no naked short)", symbol, book_id, new_oid, n_status)
            _alert(
                f"roll-new-unfilled:{book_id}",
                f"🚨 **[MULTILEG LIVE CRITICAL]** `{symbol}` book `{book_id}` closed `{target_stk:.0f} {new_opt}` @ ₹{close_fill_prem:.2f}, "
                f"new `{new_strike:.0f} {new_opt}` order `{new_oid}` ended `{n_status}` (0 filled). DB updated to flat-hedged.",
            )
            return {"rolled": False, "reason": f"NEW_LEG_{n_status}"}

    new_lots = max(1, n_filled // max(lot_size, 1)) if n_filled >= lot_size else target_lots
    if n_status != "COMPLETE":
        _alert(
            f"roll-new-partial:{book_id}",
            f"🚨 **[MULTILEG LIVE CRITICAL]** `{symbol}` book `{book_id}` roll new leg `{new_oid}` PARTIAL/UNCERTAIN "
            f"({n_filled}/{quantity} filled, status `{n_status}`). Verify Kite immediately!",
        )

    new_avg, _ = get_order_execution_details(kite, new_oid)
    new_fill_prem = float(new_avg) if new_avg > 0 else float(new_prem)

    # Step D: Place SL-only single-trigger GTT on replacement short leg
    new_gtt_id = None
    try:
        leg_sl_pct = min(max(float(stop_loss_pct or 1.0), 0.4), 1.5)
        sl_trigger = round(new_fill_prem * (1.0 + leg_sl_pct), 2)
        sl_limit = round(sl_trigger * 1.05, 2)
        new_gtt_id = place_kite_gtt(
            kite=kite, symbol=symbol, exchange=exchange,
            tradingsymbol=new_resolved["tradingsymbol"], transaction_type="BUY",
            quantity=new_lots * lot_size, trigger_values=[sl_trigger], limit_prices=[sl_limit],
            last_price=new_fill_prem, shadow_mode=False,
            tick_size=float(new_resolved.get("tick_size") or 0.05),
        )
        log.info("[multileg-live] %s: book %s — roll replacement leg SL-only GTT placed: %s (SL: ₹%.2f)", symbol, book_id, new_gtt_id, sl_trigger)
    except Exception as ng_err:
        log.error("[multileg-live] %s: book %s — roll replacement leg SL GTT FAILED: %s", symbol, book_id, ng_err)
        _alert(
            f"roll-gtt-failed:{book_id}",
            f"⚠️ **[MULTILEG LIVE]** `{symbol}` book `{book_id}` rolled to `{new_strike:.0f} {new_opt}` @ ₹{new_fill_prem:.2f}, "
            f"but SL GTT placement failed: `{ng_err}`.",
        )

    # Step E: Atomic DB commit
    new_leg_dict = {
        "book_id": book_id,
        "expiry": leg_expiry,
        "trade_mode": str(book.get("trade_mode") or "LIVE").upper(),
        "side": "SELL",
        "lots": new_lots,
        "strike": new_strike,
        "option_type": new_opt,
        "entry_premium": new_fill_prem,
        "current_premium": new_fill_prem,
        "exit_premium": 0.0,
        "delta": new_delta_val,
        "theta": 0.0,
        "vega": 0.0,
        "iv": 0.0,
        "rationale": adj_rationale,
        "status": "OPEN",
        "closed_at": None,
        "exit_reason": None,
        "broker_order_id": str(new_oid),
        "gtt_order_id": str(new_gtt_id) if new_gtt_id else None,
    }
    rem_legs = [l for l in legs if l.get("id") != target_leg.get("id")] + [new_leg_dict]
    new_net_prem = round(
        sum(float(l.get("entry_premium") or 0.0) for l in rem_legs if str(l.get("side") or "SELL").upper() == "SELL")
        - sum(float(l.get("entry_premium") or 0.0) for l in rem_legs if str(l.get("side") or "SELL").upper() == "BUY"),
        2,
    )
    try:
        db_ok = execute_multi_leg_adjustment(
            book_id=book_id,
            close_leg_id=target_leg_id,
            exit_premium=close_fill_prem,
            new_leg=new_leg_dict,
            new_net_premium=new_net_prem,
            close_exit_order_id=str(close_oid),
        )
    except Exception as db_err:
        db_ok = False
        log.critical("[multileg-live] %s: book %s — DB roll commit EXCEPTION after broker fills (close=%s, new=%s, gtt=%s): %s", symbol, book_id, close_oid, new_oid, new_gtt_id, db_err)

    if not db_ok:
        _alert(
            f"roll-db-failed:{book_id}",
            f"🚨 **[MULTILEG LIVE CRITICAL]** `{symbol}` book `{book_id}` broker roll FILLED "
            f"(`{target_stk:.0f}`→`{new_strike:.0f} {new_opt}`, close OID `{close_oid}`, new OID `{new_oid}`, GTT `{new_gtt_id}`), "
            f"but DB commit FAILED! Reconcile immediately.",
        )
        return {"rolled": False, "reason": "DB_ROLL_FAILED_AFTER_FILL"}

    log.info(
        "[multileg-live] %s: book %s — LIVE roll executed: %s %.1f @ ₹%.2f (OID %s) -> %.1f @ ₹%.2f (OID %s, GTT %s, adj #%d)",
        symbol, book_id, new_opt, target_stk, close_fill_prem, close_oid, new_strike, new_fill_prem, new_oid, new_gtt_id, adjustment_count + 1,
    )
    _alert(
        f"roll-done:{book_id}:{adjustment_count + 1}",
        f"🔄 **[MULTILEG LIVE ROLL]** `{symbol}` book `{book_id}` rolled `{target_stk:.0f} {new_opt}` @ ₹{close_fill_prem:.2f} "
        f"→ `{new_strike:.0f} {new_opt}` @ ₹{new_fill_prem:.2f}\n"
        f"• Close OID: `{close_oid}` | New OID: `{new_oid}` | SL GTT: `{new_gtt_id}`\n"
        f"• Reason: {reasoning}",
    )
    return {"rolled": True, "legs": rem_legs, "net_premium": new_net_prem}


def _close_live_book(
    symbol: str,
    book_id: str,
    legs: list[dict],
    closed_at: str,
    status: str,
    reason: str,
    total_pnl: float,
    exit_underlying: float | None = None,
) -> bool:
    """Close a live book — squaring off all open legs via Kite orders.

    C1 FIX: Every exit order is verified with confirm_order_fill() before the
    leg is closed in DB. A REJECTED/PENDING/FAILED exit order leaves the leg
    OPEN in DB (and the book OPEN) so the next monitoring cycle retries the
    square-off — previously a failed order still DB-closed the leg while the
    broker position remained live and untracked.

    Returns True only when the book is fully closed in DB (all legs verified
    squared off, or an intentional DB-only close in shadow/broker-disabled
    mode). Returns False when the book must stay OPEN for retry.
    """
    from src.models.schema import close_book, close_leg, get_conn

    # ── Atomic Exit Claim (double-exit race guard) ────────────────────────
    # Concurrent callers (fast-exits-check, expiry-exit-watchdog, pipeline)
    # must not both fire square-off orders on Kite for the same book.
    claimed_exit = False
    try:
        with get_conn() as _claim_conn:
            cur = _claim_conn.execute(
                "UPDATE multi_leg_trades SET status='EXIT_PENDING' WHERE book_id=? AND status='OPEN'",
                (book_id,),
            )
            claimed_exit = cur.rowcount == 1
    except Exception as claim_err:
        log.warning("[multileg-live] %s: exit claim check failed for %s: %s", symbol, book_id, claim_err)
        return False

    if not claimed_exit:
        log.info("[multileg-live] %s: book %s already EXIT_PENDING or not OPEN — skipping duplicate exit", symbol, book_id)
        return False

    def _revert_exit_claim() -> None:
        try:
            with get_conn() as _rev_conn:
                _rev_conn.execute(
                    "UPDATE multi_leg_trades SET status='OPEN' WHERE book_id=? AND status='EXIT_PENDING'",
                    (book_id,),
                )
        except Exception:
            log.critical("[multileg-live] %s: failed to revert EXIT_PENDING claim for book %s", symbol, book_id, exc_info=True)

    # ── Centralized Broker Authorization Gate ──────────────────────
    from src.engine.broker_gate import authorize_broker_execution
    auth = authorize_broker_execution(symbol, operation="EXIT")
    # DB-only close is decided by the book's ORIGIN, not the gate: shadow legs
    # never existed at Kite, real legs always do. A gate denial (paused, shadow
    # toggled on, symbol delisted, auction window) must never DB-close real
    # positions — that would leave naked shorts at the broker, unmonitored.
    has_real_legs = any(_is_real_broker_leg(l) for l in legs)
    db_only_close = not has_real_legs
    if has_real_legs and not auth.is_authorized:
        _revert_exit_claim()
        log.error(
            "[multileg-live] %s: CRITICAL — exit of real book %s refused by broker gate (%s); kept OPEN",
            symbol, book_id, auth.reason,
        )
        _alert(
            f"exit-refused:{book_id}",
            f"🚨 **[MULTILEG LIVE]** `{symbol}` book `{book_id}` needs exit ({reason}) but the broker "
            f"gate refused: {auth.reason}. Real positions are still OPEN at Kite — resume trading "
            f"or square off manually.",
        )
        return False

    from config.settings import LOT_SIZES
    from config.symbol_classes import get_kite_exchange
    from src.engine.symbol_resolver import resolve_instrument

    exchange = get_kite_exchange(symbol)
    book_expiry = ""
    try:
        from src.models.schema import get_read_conn
        with get_read_conn() as _c:
            _r = _c.execute("SELECT expiry FROM multi_leg_trades WHERE book_id=?", (book_id,)).fetchone()
            book_expiry = (_r["expiry"] if _r else "") or ""
    except Exception:
        pass

    # ── Attempt broker square-off for each leg ─────────────────────────
    kite = None
    if has_real_legs:
        try:
            from src.engine.live_trading import get_kite_client
            kite = get_kite_client()
        except Exception as e:
            log.warning(
                "[multileg-live] %s: could not get Kite client for book close: %s",
                symbol,
                e,
            )
        if kite is None:
            _revert_exit_claim()
            # C1 FIX: broker authorized but Kite client unavailable (expired
            # token / network). DB-closing here would phantom-close REAL broker
            # positions. Keep the book OPEN; the token watchdog alerts the
            # operator and the next cycle retries.
            log.error(
                "[multileg-live] %s: CRITICAL — broker authorized but Kite client unavailable; "
                "book %s kept OPEN (no DB-only close with live positions)",
                symbol,
                book_id,
            )
            try:
                from src.alerts.telegram_dispatcher import send_text

                send_text(
                    f"🚨 **[MULTILEG LIVE]** `{symbol}` book `{book_id}` exit blocked — "
                    f"Kite client unavailable (token/network). Book kept OPEN; will retry."
                )
            except Exception:
                pass
            return False
    else:
        log.info(
            "[multileg-live] %s: book %s has no broker legs (shadow) — closing in DB only",
            symbol,
            book_id,
        )

    base_sym = symbol.upper().split()[0] if symbol else ""

    exit_results = []
    leg_exits = []
    unfilled_leg_ids: list[int] = []
    keep_exit_pending = False
    # Finding C4: Close existing SELL (short) legs first to flatten short liability before closing BUY (hedge) wings.
    # If any SELL leg fails to close, abort before touching BUY hedge wings so we never create naked short risk.
    from src.engine.exit_evaluator import order_legs_for_exit
    sorted_legs = order_legs_for_exit(legs)
    short_legs = [l for l in sorted_legs if str(l.get("side") or "SELL").upper() == "SELL"]
    long_legs = [l for l in sorted_legs if str(l.get("side") or "SELL").upper() != "SELL"]
    orders_cache: list[dict] | None = None

    for leg_phase in (short_legs, long_legs):
        if leg_phase is long_legs and unfilled_leg_ids and not db_only_close:
            log.error(
                "[multileg-live] %s: CRITICAL — short leg(s) %s failed to close for book %s; "
                "preserving BUY hedge wings to prevent naked short exposure!",
                symbol, unfilled_leg_ids, book_id,
            )
            for bl in long_legs:
                if bl.get("id"):
                    unfilled_leg_ids.append(int(bl["id"]))
            break

        for leg in leg_phase:
            leg_id = leg.get("id")
            strike = float(leg.get("strike") or 0.0)
            option_type = (leg.get("option_type") or "").upper()
            lots = int(leg.get("lots") or 1)
            side = (leg.get("side") or "SELL").upper()
            leg_expiry = leg.get("expiry") or book_expiry

            if not leg_id:
                continue

            # Determine exit transaction type (opposite of entry)
            exit_transaction = "BUY" if side == "SELL" else "SELL"

            if not _is_real_broker_leg(leg):
                # Shadow leg — never placed at Kite, so never square it off there.
                close_leg(leg_id, closed_at, leg.get("current_premium") or leg.get("entry_premium"), reason)
                leg_exits.append({"id": leg_id, "exit_premium": leg.get("current_premium") or leg.get("entry_premium")})
                exit_results.append({"leg_id": leg_id, "status": "NO_BROKER"})
                continue

            # Resolve instrument for this leg (needed for both broker orders and premium lookup)
            resolved = None
            if kite:
                try:
                    resolved = resolve_instrument(
                        symbol=symbol, expiry=leg_expiry, strike=strike, option_type=option_type
                    )
                    if not resolved or not resolved.get("tradingsymbol"):
                        log.warning(
                            "[multileg-live] %s: could not resolve instrument for leg %d (strike=%s %s)",
                            symbol,
                            leg_id,
                            strike,
                            option_type,
                        )
                        exit_results.append({"leg_id": leg_id, "status": "UNRESOLVED"})
                        unfilled_leg_ids.append(leg_id)
                        continue
                except Exception as resolve_err:
                    log.warning(
                        "[multileg-live] %s: resolve_instrument failed for leg %d: %s",
                        symbol, leg_id, resolve_err
                    )

            # If the broker-side SL/target GTT already fired and filled, or broker position is already flat,
            # sending an exit order now would open a new unintended position.
            gtt_id = leg.get("gtt_order_id")
            already_flat = False
            flat_reason = "GTT filled"
            gtt_fill_price = 0.0
            gtt_state = "INACTIVE"
            if kite:
                if gtt_id:
                    try:
                        gtt_state, gtt_fill_price = _check_gtt_state(kite, gtt_id)
                    except Exception as gtt_err:
                        log.error(
                            "[multileg-live] %s: cannot verify GTT %s state for leg %d (%s) — keeping leg OPEN for safety",
                            symbol, gtt_id, leg_id, gtt_err,
                        )
                        exit_results.append({"leg_id": leg_id, "status": "GTT_CHECK_FAILED", "error": str(gtt_err)})
                        unfilled_leg_ids.append(leg_id)
                        continue
                    if gtt_state == "FILLED":
                        already_flat = True
                        flat_reason = f"GTT {gtt_id} filled"

                if not already_flat and resolved and _broker_position_is_flat(kite, resolved["tradingsymbol"]):
                    already_flat = True
                    flat_reason = f"Position flat at broker ({resolved['tradingsymbol']})"

            if already_flat:
                if gtt_fill_price <= 0 and kite and resolved:
                    try:
                        if orders_cache is None:
                            orders_cache = kite.orders() or []
                        ts_target = resolved["tradingsymbol"]
                        for o in reversed(orders_cache):
                            if o.get("status") == "COMPLETE" and o.get("tradingsymbol") == ts_target:
                                o_txn = str(o.get("transaction_type") or "").upper()
                                if o_txn and o_txn != exit_transaction:
                                    continue
                                avg_p = float(o.get("average_price") or 0.0)
                                if avg_p > 0:
                                    gtt_fill_price = avg_p
                                    break
                    except Exception:
                        pass
                leg_exit_prem = gtt_fill_price if gtt_fill_price > 0 else (leg.get("current_premium") or leg.get("entry_premium"))
                log.info("[multileg-live] %s: leg %d already flat at broker (%s) — DB close at ₹%.2f", symbol, leg_id, flat_reason, float(leg_exit_prem or 0.0))
                close_leg(leg_id, closed_at, leg_exit_prem, f"{reason} [{flat_reason}]")
                leg_exits.append({"id": leg_id, "exit_premium": leg_exit_prem})
                exit_results.append({"leg_id": leg_id, "status": "ALREADY_FLAT"})
                continue

            order_id = None
            leg_fill_verified = False
            if kite and resolved:
                try:
                    # Cancel active protective GTT BEFORE placing exit order to prevent GTT/exit double-fill race
                    if gtt_id and gtt_state == "ACTIVE":
                        from src.engine.live_trading import cancel_kite_gtt
                        if not cancel_kite_gtt(kite, gtt_id, shadow_mode=False):
                            log.error(
                                "[multileg-live] %s: failed to cancel active GTT %s for leg %d — aborting leg exit to prevent double-fill",
                                symbol, gtt_id, leg_id,
                            )
                            exit_results.append({"leg_id": leg_id, "status": "GTT_CANCEL_FAILED"})
                            unfilled_leg_ids.append(leg_id)
                            continue

                    lot_size = LOT_SIZES.get(symbol, LOT_SIZES.get(base_sym, 1))
                    quantity = lots * lot_size

                    from src.engine.live_trading import place_kite_order, confirm_order_fill

                    order_id = place_kite_order(
                        kite,
                        symbol,
                        exchange,
                        resolved["tradingsymbol"],
                        exit_transaction,
                        quantity,
                        shadow_mode=False,
                        # Fallback when kite.ltp is unavailable (missing quote permission).
                        expected_price=float(leg.get("current_premium") or leg.get("entry_premium") or 0.0),
                        tick_size=float(resolved.get("tick_size") or 0.05),
                        dte=_dte_from_expiry(leg_expiry or book_expiry),
                        marketable=True,
                    )
                    # Persist exit_order_id immediately so startup recovery checks the exit order
                    try:
                        with get_conn() as _eoid_conn:
                            _eoid_conn.execute(
                                "UPDATE multi_leg_legs SET exit_order_id=? WHERE id=?",
                                (str(order_id), leg_id),
                            )
                    except Exception:
                        log.warning("[multileg-live] %s: failed persisting exit_order_id %s for leg %d", symbol, order_id, leg_id)

                    try:
                        broker_status, broker_message = confirm_order_fill(
                            kite, order_id, shadow_mode=False
                        )
                    except Exception as fill_err:
                        keep_exit_pending = True
                        log.error("[multileg-live] %s: confirm_order_fill failed for leg %d order %s: %s — keeping EXIT_PENDING", symbol, leg_id, order_id, fill_err)
                        exit_results.append({"leg_id": leg_id, "status": "FILL_UNCERTAIN", "order_id": order_id, "error": str(fill_err)})
                        unfilled_leg_ids.append(leg_id)
                        continue

                    if broker_status != "COMPLETE":
                        if broker_status not in ("REJECTED", "CANCELLED"):
                            # Never leave a working exit order behind: cancel, then re-check.
                            broker_status, filled = _cancel_pending_order(kite, order_id)
                        else:
                            filled = _filled_qty(kite, order_id)

                        if broker_status == "COMPLETE" or filled >= quantity:
                            broker_status = "COMPLETE"
                            broker_message = "Order filled"
                        elif filled > 0:
                            remaining_lots = max(lots - filled // max(lot_size, 1), 0)
                            if remaining_lots <= 0:
                                broker_status = "COMPLETE"
                                broker_message = "Order filled all lots"
                            else:
                                leg["lots"] = remaining_lots  # Finding C5: update in-memory leg dict
                                try:
                                    with get_conn() as _c:
                                        if broker_status in ("REJECTED", "CANCELLED"):
                                            _c.execute("UPDATE multi_leg_legs SET lots=?, exit_order_id=NULL WHERE id=?", (remaining_lots, leg_id))
                                        else:
                                            _c.execute("UPDATE multi_leg_legs SET lots=? WHERE id=?", (remaining_lots, leg_id))
                                except Exception:
                                    log.exception("[multileg-live] %s: could not record partial exit for leg %d", symbol, leg_id)
                                if broker_status not in ("REJECTED", "CANCELLED"):
                                    keep_exit_pending = True
                                _alert(
                                    f"partial-exit:{leg_id}",
                                    f"⚠️ **[MULTILEG LIVE]** `{symbol}` leg {leg_id} exit partially filled "
                                    f"({filled}/{quantity}); {remaining_lots} lot(s) remain ({broker_status}).",
                                )
                        elif broker_status in ("REJECTED", "CANCELLED"):
                            try:
                                with get_conn() as _c:
                                    _c.execute("UPDATE multi_leg_legs SET exit_order_id=NULL WHERE id=?", (leg_id,))
                            except Exception:
                                pass
                        else:
                            keep_exit_pending = True

                    if broker_status == "COMPLETE":
                        leg_fill_verified = True
                        log.info(
                            "[multileg-live] %s: square-off order filled for leg %d — %s %s %s Qty=%d, order_id=%s",
                            symbol,
                            leg_id,
                            exit_transaction,
                            resolved["tradingsymbol"],
                            option_type,
                            quantity,
                            order_id,
                        )
                        exit_results.append({
                            "leg_id": leg_id,
                            "status": "ORDER_PLACED",
                            "order_id": order_id,
                        })
                    else:
                        log.error(
                            "[multileg-live] %s: CRITICAL — exit order for leg %d is %s (not COMPLETE): %s — leg kept OPEN in DB for retry",
                            symbol,
                            leg_id,
                            broker_status,
                            broker_message,
                        )
                        exit_results.append({
                            "leg_id": leg_id,
                            "status": broker_status,
                            "order_id": order_id,
                            "error": broker_message,
                        })
                        unfilled_leg_ids.append(leg_id)
                        continue
                except Exception as e:
                    log.error(
                        "[multileg-live] %s: failed to square off leg %d: %s",
                        symbol,
                        leg_id,
                        e,
                    )
                    exit_results.append({"leg_id": leg_id, "status": "FAILED", "error": str(e)})
                    unfilled_leg_ids.append(leg_id)
                    continue
            elif db_only_close:
                log.debug(
                    "[multileg-live] %s: broker disabled/shadow — leg %d closed in DB only (no broker interaction)",
                    symbol,
                    leg_id,
                )
                exit_results.append({"leg_id": leg_id, "status": "NO_BROKER"})
                leg_fill_verified = True  # intentional DB-only close
            else:
                # Authorized broker but no client/instrument — do NOT DB-close
                log.error(
                    "[multileg-live] %s: CRITICAL — leg %d cannot be squared off (no broker client/instrument); leg kept OPEN in DB",
                    symbol,
                    leg_id,
                )
                exit_results.append({"leg_id": leg_id, "status": "NO_BROKER_AUTHORIZED"})
                unfilled_leg_ids.append(leg_id)
                continue

            # Close leg in DB only after verified fill (or intentional DB-only close)
            if leg_fill_verified:
                try:
                    avg_price = 0.0
                    if kite and order_id and not str(order_id).startswith("sh-"):
                        avg_price, _ = get_order_execution_details(kite, order_id)
                    leg_exit_premium = avg_price if avg_price > 0 else (leg.get("current_premium") or leg.get("entry_premium"))
                    close_leg(
                        leg_id,
                        closed_at,
                        leg_exit_premium,
                        reason,
                        exit_order_id=str(order_id) if order_id else None,
                    )
                    leg_exits.append({"id": leg_id, "exit_premium": leg_exit_premium})
                except Exception as e:
                    log.error(
                        "[multileg-live] %s: failed to close leg %d in DB: %s",
                        symbol,
                        leg_id,
                        e,
                    )
                    unfilled_leg_ids.append(leg_id)

    # ── Close the book record ──────────────────────────────────────────
    if unfilled_leg_ids and not db_only_close:
        if not keep_exit_pending:
            _revert_exit_claim()
            log.error(
                "[multileg-live] %s: CRITICAL — book %s NOT closed: %d/%d leg(s) unverified at broker %s. Will retry next cycle.",
                symbol,
                book_id,
                len(unfilled_leg_ids),
                len(legs),
                unfilled_leg_ids,
            )
        else:
            log.error(
                "[multileg-live] %s: CRITICAL — book %s kept in EXIT_PENDING due to uncertain/working exit order(s) on legs %s.",
                symbol,
                book_id,
                unfilled_leg_ids,
            )
        try:
            from src.alerts.telegram_dispatcher import send_text

            send_text(
                f"🚨 **[MULTILEG LIVE]** `{symbol}` book `{book_id}` square-off incomplete — "
                f"{len(unfilled_leg_ids)}/{len(legs)} leg(s) unverified. Book kept OPEN for retry."
            )
        except Exception:
            pass
        return False

    try:
        if not close_book(
            book_id, closed_at, status, reason, total_pnl,
            exit_underlying=exit_underlying,
            leg_exits=leg_exits,
            expected_status="EXIT_PENDING",
        ):
            log.error("[multileg-live] %s: could not finalize claimed book %s", symbol, book_id)
            return False
        log.info(
            "[multileg-live] %s: book %s closed — %s, PnL ₹%.1f, %d legs exited via broker",
            symbol,
            book_id,
            reason,
            total_pnl,
            len([r for r in exit_results if r.get("status") == "ORDER_PLACED"]),
        )
    except Exception as e:
        log.error(
            "[multileg-live] %s: failed to close book %s in DB: %s",
            symbol,
            book_id,
            e,
        )
        return False
    return True


# ── New Book Entry (Live) ────────────────────────────────────────────────────


def _attempt_new_live_entry(
    symbol: str,
    scan_context: dict,
    digest_id: str,
    intel: dict,
    ai_verdict,
    ai_mode: str,
    now_iso: str,
    open_books: list[dict],
) -> dict | None:
    """Attempt to enter a new multi-leg book via live Kite orders."""
    legit = (scan_context or {}).get("data_legitimacy") or {}
    _is_0dte_cut = (isinstance(legit, dict) and legit.get("is_0dte_cutoff")) or (scan_context or {}).get("is_0dte_cutoff")
    _weekly_preselected = None
    if _is_0dte_cut:
        # On 0DTE cutoff, never enter expiring contracts — only allow deterministic weekly roll
        # into pre-fetched next weekly expiry for NIFTY/SENSEX.
        _nxt_exp = str((scan_context or {}).get("next_expiry") or "").strip()
        _nxt_rows = list((scan_context or {}).get("next_expiry_option_rows") or [])
        if _nxt_exp and _nxt_rows:
            try:
                from src.engine.multileg_strategy import build_weekly_income_condor_verdict
                _nxt_ctx = {
                    **(scan_context or {}),
                    "expiry": _nxt_exp,
                    "option_rows": _nxt_rows,
                    "is_0dte_cutoff": False,
                    "data_legitimacy": {**(legit if isinstance(legit, dict) else {}), "is_0dte_cutoff": False},
                }
                _wv, _we = build_weekly_income_condor_verdict(symbol, _nxt_ctx, open_books=open_books)
                if _wv is not None and _we:
                    _d = _dte_from_expiry(_we)
                    _nxt_ctx["days_to_expiry"] = _d
                    _nxt_ctx["dte"] = _d
                    scan_context = _nxt_ctx
                    _weekly_preselected = _wv
                    _is_0dte_cut = False
            except Exception as _werr:
                log.debug("[multileg-live] %s: weekly next-expiry condor check failed: %s", symbol, _werr)
        if _is_0dte_cut:
            log.info("[multileg-live] %s: 0DTE entry cutoff reached — new entries prohibited", symbol)
            return {"action": "BLOCKED_0DTE_CUTOFF", "reason": "0DTE entry cutoff reached — new entries prohibited"}

    # ── Safety Switch: Kill Switch and Trading Paused ───────────────────
    from config.runtime_config import load_runtime_config
    r_cfg = load_runtime_config()
    kill_switch_active = bool(r_cfg.get("kill_switch_active", False))
    trading_paused = bool(r_cfg.get("trading_paused", True))
    if kill_switch_active:
        log.info("[multileg-live] %s: kill switch active — entry blocked", symbol)
        return {"action": "BLOCKED_KILL_SWITCH", "reason": "Kill switch active"}
    if trading_paused:
        log.info("[multileg-live] %s: trading paused — entry blocked", symbol)
        return {"action": "BLOCKED_TRADING_PAUSED", "reason": "Trading paused"}

    # ── Cap: Max Open Books Per Symbol ──────────────────────────────────
    MAX_OPEN_BOOKS_PER_SYMBOL = 5
    if open_books and len(open_books) >= MAX_OPEN_BOOKS_PER_SYMBOL:
        log.info(
            "[multileg-live] %s: open books cap reached (%d >= %d) — skipping new entry",
            symbol,
            len(open_books),
            MAX_OPEN_BOOKS_PER_SYMBOL,
        )
        return {
            "action": "SKIPPED_MAX_BOOKS",
            "reason": f"Max open books cap reached ({len(open_books)} >= {MAX_OPEN_BOOKS_PER_SYMBOL})",
        }

    # Cross-book net-delta cap per symbol (max 0.60 net delta across all open books)
    if open_books:
        total_open_net_delta = sum(abs(float(b.get("net_delta") or 0.0)) for b in open_books)
        if total_open_net_delta >= 0.60:
            log.warning(
                "[multileg-live] %s: cross-book net delta cap reached (%.2f >= 0.60) — new entries prohibited",
                symbol,
                total_open_net_delta,
            )
            return {
                "action": "BLOCKED_DELTA_CAP",
                "decision_stage": "CROSS_BOOK_DELTA_CAP",
                "reason": f"Cross-book net delta cap reached ({total_open_net_delta:.2f} >= 0.60)",
            }

    from config.multileg_strategies import (
        MAX_BOOK_MARGIN,
        MAX_SYMBOL_MARGIN,
        MAX_NET_DELTA,
    )
    from src.models.schema import get_open_books_for_symbol, insert_multileg_trade_atomically

    # ── Broker Authorization Gate ──────────────────────────────────────
    from src.engine.broker_gate import authorize_broker_execution
    auth = authorize_broker_execution(symbol, operation="ENTRY", scan_context=scan_context)
    is_shadow = getattr(auth, "is_shadow", False)
    if not auth.is_authorized and not is_shadow:
        log.info("[multileg-live] %s: broker authorization gate failed for new entry — %s", symbol, auth.reason)
        return {
            "action": "SKIPPED_BROKER_DISABLED",
            "reason": auth.reason,
        }
    shadow_mode = is_shadow
    trade_mode = "SHADOW" if is_shadow else "LIVE"

    # ── 5a. LLM verdict ───────────────────────────────────────────────
    verdict = _weekly_preselected or (ai_verdict if (ai_verdict is not None and getattr(ai_verdict, "strategy_type", None)) else None)
    if verdict is None and isinstance(intel, dict) and intel.get("multileg_verdict"):
        verdict = intel.get("multileg_verdict")

    if verdict is None:
        from src.engine.llm_enrichment import get_multileg_verdict
        try:
            verdict = get_multileg_verdict(
                symbol=symbol,
                intel=intel,
                scan_context=scan_context,
                alerts=intel.get("alerts") if isinstance(intel, dict) else None,
                news_data=intel.get("news_data") if isinstance(intel, dict) else None,
                open_books=open_books or _open_live_books(symbol),
            )
            if isinstance(intel, dict) and verdict is not None:
                intel["multileg_verdict"] = verdict
        except Exception as e:
            log.error("[multileg-live] %s: LLM verdict call failed: %s", symbol, e)
            return None

    if verdict is None:
        log.debug("[multileg-live] %s: LLM returned no verdict", symbol)
        return None

    st_upper = str(getattr(verdict, "strategy_type", "")).upper().strip()
    entry_rationale = str(getattr(verdict, "entry_rationale", "") or "")
    thesis = str(getattr(verdict, "thesis", "") or "")
    engine_conf = int((intel or {}).get("confidence") or (scan_context or {}).get("engine_confidence") or 0)
    llm_conf = int(getattr(verdict, "confidence", 0) or 0)
    is_mcx = symbol in ("NATURALGAS", "CRUDEOIL", "GOLD", "SILVER")
    if is_mcx:
        from src.engine.confidence_threshold import get_effective_mcx_confidence_floor
        conf_floor = get_effective_mcx_confidence_floor(symbol)
    else:
        conf_floor = 70

    # For non-directional strategies (IRON_CONDOR, SHORT_STRANGLE, SHORT_STRADDLE),
    # LLM's assessment of IV, chain quality, and expected move safety is authoritative
    # because low directional engine conviction is expected in rangebound weeks.
    # For directional spreads, blend when engine conviction >= 60% and LLM >= conf_floor;
    # otherwise require min(llm_conf, engine_conf).
    is_nondirectional = st_upper in ("IRON_CONDOR", "SHORT_STRANGLE", "SHORT_STRADDLE")
    if is_nondirectional:
        effective_confidence = llm_conf
    elif engine_conf >= 60 and llm_conf >= conf_floor:
        effective_confidence = int(round(0.35 * engine_conf + 0.65 * llm_conf))
    elif engine_conf > 0 and llm_conf > 0:
        effective_confidence = min(llm_conf, engine_conf)
    else:
        effective_confidence = llm_conf

    combined_text = f"{entry_rationale} {thesis}".lower()
    no_trade_phrases = (
        "no trade should be taken",
        "no valid edge to act on",
        "data integrity failure",
        "abandoned rather than forced",
        "broken/stale pe chain",
        "broken/stale ce chain",
    )
    has_no_trade_flag = any(phrase in combined_text for phrase in no_trade_phrases)

    if st_upper in ("NONE", "NO_TRADE", "NO_SIGNAL", "SKIP", "N/A", "") or not getattr(verdict, "legs", None) or has_no_trade_flag:
        # Weekly NIFTY/SENSEX income condor fallback when LLM sits idle (never override data-integrity flags)
        if not has_no_trade_flag and _weekly_preselected is None:
            try:
                from src.engine.multileg_strategy import build_weekly_income_condor_verdict
                _wv, _we = build_weekly_income_condor_verdict(symbol, scan_context, open_books=open_books)
                if _wv is not None and _we:
                    verdict = _wv
                    st_upper = "IRON_CONDOR"
                    entry_rationale = str(verdict.entry_rationale or "")
                    thesis = str(verdict.thesis or "")
                    llm_conf = int(verdict.confidence or 75)
                    effective_confidence = llm_conf
                    if _we != str((scan_context or {}).get("expiry") or "").strip() and (scan_context or {}).get("next_expiry_option_rows"):
                        _d = _dte_from_expiry(_we)
                        scan_context = {
                            **(scan_context or {}),
                            "expiry": _we,
                            "option_rows": list((scan_context or {}).get("next_expiry_option_rows") or []),
                            "days_to_expiry": _d,
                            "dte": _d,
                        }
            except Exception as _werr:
                log.debug("[multileg-live] %s: weekly income condor fallback error: %s", symbol, _werr)

    if st_upper in ("NONE", "NO_TRADE", "NO_SIGNAL", "SKIP", "N/A", "") or not getattr(verdict, "legs", None) or has_no_trade_flag:
        reason_msg = "LLM explicitly indicated no trade / data integrity issue" if has_no_trade_flag else f"LLM multileg verdict: {getattr(verdict, 'strategy_type', 'NO_TRADE')}"
        log.info("[multileg-live] %s: LLM returned no-trade verdict (%s, flag=%s)", symbol, st_upper or "NO_LEGS", has_no_trade_flag)
        return {
            "action": "NO_TRADE",
            "decision_stage": "LLM_STRUCTURE_SELECTION",
            "strategy_type": getattr(verdict, "strategy_type", "NO_TRADE"),
            "reason": reason_msg,
            "entry_rationale": entry_rationale,
            "thesis": thesis,
            "confidence": effective_confidence,
            "ai_model_name": getattr(verdict, "model_name", None),
        }

    if effective_confidence < conf_floor:
        log.info(
            "[multileg-live] %s: Effective confidence %d%% (LLM %d%%, Engine %d%%) below floor %d%% — rejecting trade",
            symbol, effective_confidence, llm_conf, engine_conf, conf_floor
        )
        return {
            "action": "REJECTED",
            "decision_stage": "LLM_CONFIDENCE_GATE",
            "strategy_type": st_upper,
            "confidence": effective_confidence,
            "thesis": thesis,
            "reason": f"Effective confidence {effective_confidence}% below minimum {conf_floor}% floor (LLM={llm_conf}%, Engine={engine_conf}%)",
        }

    # ── Live Risk Engine Limits Check ─────────────────────────────────
    from src.engine.risk_engine import check_live_risk_limits
    risk_ok, risk_reason = check_live_risk_limits(symbol, setup_type=st_upper, scan_context=scan_context)
    if not risk_ok:
        log.info("[multileg-live] %s: live risk limits blocked entry: %s", symbol, risk_reason)
        return {
            "action": "BLOCKED_RISK_LIMITS",
            "decision_stage": "RISK_ENGINE_GATE",
            "strategy_type": st_upper,
            "reason": risk_reason,
            "confidence": effective_confidence,
        }

    # ── Jev Thesis Verification Gate (verify_thesis_claims) ───────────
    # Prevents hallucinations from placing real capital at risk by verifying
    # that the written thesis does not factually contradict live market data.
    thesis_text = str(getattr(verdict, "thesis", "") or getattr(verdict, "entry_rationale", "") or "").strip()
    if thesis_text and len(thesis_text) > 20:
        try:
            from src.services.typesafe_client import verify_thesis_claims
            spot = scan_context.get("underlying") or scan_context.get("underlying_price")
            pcr = scan_context.get("pcr") or scan_context.get("put_call_ratio")
            v_label = (intel or {}).get("verdict_label") or (scan_context or {}).get("verdict_label") or "Neutral"
            summary_facts = (
                f"Asset: {symbol}, Spot: {spot}, PCR: {pcr}, "
                f"Engine Verdict: {v_label}, Strategy: {st_upper}"
            )
            v_res = verify_thesis_claims(thesis_text, summary_facts)
            if v_res.get("is_contradicted"):
                log.warning(
                    "[multileg-live] %s: Jev System-1 flagged thesis contradiction (conf=%.2f): '%s' vs facts '%s'",
                    symbol, v_res.get("confidence", 0), thesis_text[:120], summary_facts,
                )
                return {
                    "action": "REJECTED_THESIS_CONTRADICTION",
                    "decision_stage": "JEV_THESIS_VERIFICATION",
                    "strategy_type": st_upper,
                    "confidence": effective_confidence,
                    "thesis": thesis_text,
                    "reason": f"Jev System-1 flagged thesis logical contradiction with market data (conf={v_res.get('confidence', 0):.2f})",
                }
        except Exception as v_err:
            log.debug("[multileg-live] %s: Thesis verification skipped due to error: %s", symbol, v_err)

    # ── 5b. Validate legs ─────────────────────────────────────────────
    try:
        from src.engine.multileg_strategy import (
            validate_legs,
            compute_book_greeks,
            compute_book_risk_profile,
            calculate_combined_margin,
            score_entry_quality,
            check_book_conflicts,
        )
    except ImportError:
        log.warning(
            "[multileg-live] %s: multileg_strategy module not available — "
            "inserting without engine validation",
            symbol,
        )
        validate_legs = None
        compute_book_greeks = None
        compute_book_risk_profile = None
        calculate_combined_margin = None
        score_entry_quality = None
        check_book_conflicts = None

    strategy_type = verdict.strategy_type
    from config.runtime_config import load_runtime_config
    from src.engine.strategy_registry import focused_entry_allowed
    if not focused_entry_allowed("MULTILEG", symbol, load_runtime_config(), strategy_type):
        return {"action": "BLOCKED_STRATEGY_FOCUS", "reason": "Structure outside focused credit strategies"}
    # Convert Pydantic legs to mutable dicts and apply dashboard live lot sizing.
    legs = [
        leg.model_dump() if hasattr(leg, "model_dump") else (leg.dict() if hasattr(leg, "dict") else dict(leg))
        for leg in (verdict.legs or [])
    ]

    # Resolve REAL live market premiums from option chain snapshots (never trust LLM estimated premiums)
    from src.engine.trade_plan import get_option_premium
    expiry = (scan_context or {}).get("expiry", "")
    underlying = float((scan_context or {}).get("underlying") or 0.0)
    option_rows = list((scan_context or {}).get("option_rows") or [])

    for leg in legs:
        leg_strike = float(leg.get("strike") or 0.0)
        leg_opt = str(leg.get("option_type") or "").upper()
        live_prem = get_option_premium(
            symbol=symbol,
            expiry=expiry,
            strike=leg_strike,
            option_type=leg_opt,
            option_rows=option_rows,
            underlying_price=underlying,
        )
        if live_prem is not None and live_prem > 0:
            leg["premium"] = float(live_prem)
            leg["entry_premium"] = float(live_prem)
            log.info(
                "[multileg-live] %s: Authoritative premium for %s %s resolved from option chain api = %.2f",
                symbol, leg_strike, leg_opt, live_prem
            )
        else:
            msg = f"DATA_INTEGRITY_FAILURE: Unable to resolve valid authoritative market premium for leg [{leg_strike} {leg_opt}]."
            log.error("[multileg-live] %s: %s", symbol, msg)
            return {
                "action": "REJECTED",
                "reason": msg,
                "strategy_type": strategy_type,
                "confidence": getattr(verdict, "confidence", 0),
                "thesis": getattr(verdict, "thesis", ""),
            }

    try:
        from src.engine.capital_allocator import calculate_trade_lots
        sizing_premium = max((float(l.get("premium") or 0) for l in legs), default=0.0)
        dashboard_lots = calculate_trade_lots(
            symbol,
            sizing_premium,
            side="SELL",
            is_paper=False,
            setup_type="MULTILEG",
        )
        if dashboard_lots <= 0:
            return {
                "action": "REJECTED",
                "decision_stage": "LOT_SIZING",
                "strategy_type": strategy_type,
                "reason": "Settings Cockpit lot size is 0 or risk sizing permits no lots",
            }
        base_lots = [int(l.get("lots") or 1) for l in legs]
        min_lot = min(base_lots) if base_lots else 1
        for leg in legs:
            orig_ratio = max(1, int(leg.get("lots") or 1) // max(1, min_lot))
            leg["ratio"] = orig_ratio
            leg["lots"] = dashboard_lots * orig_ratio
    except Exception as exc:
        log.error("[multileg-live] %s: lot sizing failed — rejecting entry: %s", symbol, exc)
        return {
            "action": "REJECTED",
            "decision_stage": "LOT_SIZING",
            "strategy_type": strategy_type,
            "reason": f"Lot sizing failed (fail-closed): {exc}",
        }

    market_regime_str = str(
        (scan_context or {}).get("market_regime")
        or (scan_context or {}).get("regime")
        or ""
    ).upper().strip()
    engine_verdict_str = str(
        (intel or {}).get("verdict_label")
        or (intel or {}).get("verdict")
        or (scan_context or {}).get("verdict_label")
        or (scan_context or {}).get("verdict")
        or ""
    )
    proposal_action = getattr(verdict, "action", "") or (
        "GO_LONG" if "BULL" in strategy_type else "GO_SHORT" if "BEAR" in strategy_type else "NEUTRAL"
    )
    fallback_used = False

    if validate_legs is not None:
        underlying = float((scan_context or {}).get("underlying") or 0.0)
        option_rows = list((scan_context or {}).get("option_rows") or [])

        is_valid, validation_msg = validate_legs(
            strategy_type, legs, option_rows, underlying, symbol
        )
        if not is_valid:
            from src.engine.multileg_paper_trading import (
                _NEUTRAL_STRUCTURES,
                _try_directional_spread_fallback,
            )
            if (
                str(strategy_type).upper() in _NEUTRAL_STRUCTURES
                and market_regime_str in ("TRENDING_UP", "TRENDING_DOWN")
                and "insurance drag" in str(validation_msg).lower()
            ):
                fb = _try_directional_spread_fallback(
                    symbol=symbol,
                    scan_context=scan_context,
                    engine_verdict_str=engine_verdict_str,
                    market_regime_str=market_regime_str,
                    dashboard_lots=dashboard_lots,
                    max_book_margin=MAX_BOOK_MARGIN,
                    max_net_delta=MAX_NET_DELTA,
                    validate_legs_fn=validate_legs,
                )
                if fb is not None:
                    strategy_type, proposal_action, legs = fb
                    fallback_used = True
                    log.info(
                        "[multileg-live] %s: regime fallback switched neutral proposal to %s (%s)",
                        symbol, strategy_type, market_regime_str,
                    )
            if not fallback_used:
                log.info(
                    "[multileg-live] %s: legs validation failed — %s",
                    symbol,
                    validation_msg,
                )
                return {
                    "action": "REJECTED",
                    "reason": f"Legs validation: {validation_msg}",
                }

    # ── Strict Multi-Leg Proposal Validation (validate_multileg_trade) ─
    # Compute ratio-weighted net_credit & max_risk BEFORE validator so credit-to-width gates are enforced.
    pre_sell_prem = sum(
        float(l.get("premium") or l.get("entry_premium") or 0.0) * max(1, int(l.get("ratio") or 1))
        for l in legs if (l.get("side") or "").upper() == "SELL"
    )
    pre_buy_prem = sum(
        float(l.get("premium") or l.get("entry_premium") or 0.0) * max(1, int(l.get("ratio") or 1))
        for l in legs if (l.get("side") or "").upper() == "BUY"
    )
    pre_net_credit = round(pre_sell_prem - pre_buy_prem, 2)
    pre_max_risk = float(getattr(verdict, "max_loss", 0.0) or 0.0)
    if compute_book_risk_profile is not None:
        try:
            pre_rp = compute_book_risk_profile(
                strategy_type, legs, pre_net_credit, underlying,
                stop_loss_pct=float(getattr(verdict, "stop_loss_pct", 1.5) or 1.5),
            ) or {}
            if float(pre_rp.get("max_loss") or 0.0) > 0:
                pre_max_risk = float(pre_rp["max_loss"])
        except Exception:
            pass

    try:
        from src.engine.execution_parser import parse_llm_execution
        from src.engine.multileg_validator import validate_multileg_trade
        _val_expiry = expiry or ""
        _val_dte = _dte_from_expiry(_val_expiry) if _val_expiry else (scan_context or {}).get("days_to_expiry")
        for _leg in legs:
            if _val_expiry and not _leg.get("expiry"):
                _leg["expiry"] = _val_expiry
        raw_proposal = {
            "strategy": strategy_type,
            "action": proposal_action,
            "legs": legs,
            "net_credit": pre_net_credit,
            "max_risk": pre_max_risk,
            "max_loss": pre_max_risk,
        }
        proposal = parse_llm_execution(raw_proposal, underlying=underlying)
        val_res = validate_multileg_trade(
            proposal=proposal,
            engine_verdict=engine_verdict_str,
            underlying=underlying,
            max_margin_inr=MAX_BOOK_MARGIN,
            max_net_delta=MAX_NET_DELTA,
            symbol=symbol,
            market_regime=market_regime_str,
            option_rows=option_rows,
            dte=int(_val_dte) if _val_dte is not None else None,
            expiry=_val_expiry,
        )
        if not val_res.is_valid and not fallback_used:
            from src.engine.multileg_paper_trading import (
                _NEUTRAL_STRUCTURES,
                _try_directional_spread_fallback,
            )
            if (
                str(strategy_type).upper() in _NEUTRAL_STRUCTURES
                and market_regime_str in ("TRENDING_UP", "TRENDING_DOWN")
                and "regime conflict" in str(val_res.rejection_reason).lower()
            ):
                fb = _try_directional_spread_fallback(
                    symbol=symbol,
                    scan_context=scan_context,
                    engine_verdict_str=engine_verdict_str,
                    market_regime_str=market_regime_str,
                    dashboard_lots=dashboard_lots,
                    max_book_margin=MAX_BOOK_MARGIN,
                    max_net_delta=MAX_NET_DELTA,
                    validate_legs_fn=validate_legs,
                )
                if fb is not None:
                    strategy_type, proposal_action, legs = fb
                    fallback_used = True
                    val_res.is_valid = True
                    log.info(
                        "[multileg-live] %s: regime fallback switched neutral proposal to %s (%s)",
                        symbol, strategy_type, market_regime_str,
                    )
        if not val_res.is_valid:
            log.info("[multileg-live] %s: validate_multileg_trade rejected entry: %s", symbol, val_res.rejection_reason)
            return {
                "action": "REJECTED",
                "decision_stage": "MULTILEG_VALIDATOR",
                "strategy_type": strategy_type,
                "reason": f"Multileg proposal validation failed: {val_res.rejection_reason}",
            }
    except Exception as e:
        log.error("[multileg-live] %s: validate_multileg_trade check failed (fail-closed): %s", symbol, e)
        return {
            "action": "REJECTED",
            "decision_stage": "MULTILEG_VALIDATOR",
            "strategy_type": strategy_type,
            "reason": f"Multileg proposal validation error (fail-closed): {e}",
        }

    # ── Strict Binary Pre-Flight Validation for All Entry Legs (Safety Gate) ──
    # Mirrors the paper-trading safety check to ensure atomic leg data integrity
    # before risking real capital with the broker.
    from src.engine.data_validator import validate_trade_leg_data
    underlying_for_binary = float((scan_context or {}).get("underlying") or 0.0)
    oc_data_payload = {"symbol": symbol, "strikes": list((scan_context or {}).get("option_rows") or [])}
    is_binary_valid, binary_issues = validate_trade_leg_data(legs, oc_data_payload, underlying_for_binary, symbol=symbol)
    if not is_binary_valid:
        log.warning(
            "[multileg-live] %s: atomic leg data validation failed — %s",
            symbol,
            binary_issues,
        )
        return {
            "action": "REJECTED",
            "reason": f"Leg data integrity rejected: {', '.join(binary_issues)}",
        }

    # ── 5c. Compute Greeks and risk profile ────────────────────────────
    expiry = (scan_context or {}).get("expiry", "")
    underlying = float((scan_context or {}).get("underlying") or 0.0)
    option_rows = list((scan_context or {}).get("option_rows") or [])
    # Bug 13 fix: Compute real net_premium from authoritative leg market prices (ratio-weighted),
    # rather than trusting verdict.net_premium hallucinated by the LLM.
    sell_prem = sum(
        float(l.get("premium") or l.get("entry_premium") or 0.0) * max(1, int(l.get("ratio") or 1))
        for l in legs if (l.get("side") or "").upper() == "SELL"
    )
    buy_prem = sum(
        float(l.get("premium") or l.get("entry_premium") or 0.0) * max(1, int(l.get("ratio") or 1))
        for l in legs if (l.get("side") or "").upper() == "BUY"
    )
    net_premium = round(sell_prem - buy_prem, 2)
    if net_premium <= 0.0 and getattr(verdict, "net_premium", 0.0) > 0.0:
        net_premium = float(verdict.net_premium)

    book_greeks = {}
    risk_profile = {}
    combined_margin = 0.0

    if compute_book_greeks is not None:
        try:
            book_greeks = compute_book_greeks(
                legs, option_rows, underlying, expiry
            ) or {}
        except Exception as e:
            log.warning("[multileg-live] %s: Greeks computation failed: %s", symbol, e)

    sl_pct_verdict = float(getattr(verdict, "stop_loss_pct", 1.5) or 1.5)
    if compute_book_risk_profile is not None:
        try:
            risk_profile = compute_book_risk_profile(
                strategy_type, legs, net_premium, underlying, stop_loss_pct=sl_pct_verdict
            ) or {}
        except Exception as e:
            log.warning(
                "[multileg-live] %s: Risk profile computation failed: %s",
                symbol,
                e,
            )

    if calculate_combined_margin is not None:
        try:
            combined_margin = calculate_combined_margin(
                legs, symbol, risk_profile=risk_profile, underlying=underlying
            )
        except Exception as e:
            log.error(
                "[multileg-live] %s: Margin computation failed — failing closed: %s", symbol, e
            )
            return {
                "action": "REJECTED",
                "decision_stage": "RISK_GATE_MARGIN",
                "reason": f"Margin computation failed (fail-closed): {e}",
            }
        if combined_margin <= 0 and any((l.get("side") or "SELL").upper() == "SELL" for l in legs):
            log.error(
                "[multileg-live] %s: Margin computation returned invalid non-positive value %.2f — failing closed",
                symbol,
                combined_margin,
            )
            return {
                "action": "REJECTED",
                "decision_stage": "RISK_GATE_MARGIN",
                "reason": "Margin computation returned invalid zero/negative margin for short options book",
            }

    # ── 5d. Book conflict check (Paper-Live Synchronization) ───────────
    if check_book_conflicts is not None:
        try:
            # Synchronize with paper engine:
            # An active paper position from an earlier cycle must block new live entries for that structure.
            from src.models.schema import get_open_books_for_symbol
            paper_books = get_open_books_for_symbol(symbol, trade_mode="PAPER")
            live_books = open_books or _open_live_books(symbol)

            # Prior paper books from earlier scan cycles (distinct digest_id)
            prior_paper_books = [
                b for b in paper_books
                if b.get("status") == "OPEN" and str(b.get("digest_id") or "") != str(digest_id or "")
            ]

            # Check conflicts against live books AND prior paper books
            books_to_check = live_books + prior_paper_books
            has_conflict, conflict_msg = check_book_conflicts(
                symbol, strategy_type, books_to_check
            )
            if has_conflict:
                log.info(
                    "[multileg-live] %s: book conflict (synced with paper/live) — %s",
                    symbol,
                    conflict_msg,
                )
                return {
                    "action": "CONFLICT",
                    "reason": conflict_msg,
                }
        except Exception as e:
            log.warning(
                "[multileg-live] %s: Conflict check failed: %s", symbol, e
            )

    # ── 5e. Entry quality score ────────────────────────────────────────
    entry_quality = 0
    quality_reasons: list[str] = []
    if score_entry_quality is not None:
        try:
            entry_quality, quality_reasons = score_entry_quality(
                strategy_type=strategy_type,
                legs=legs,
                scan_context=scan_context,
                book_greeks=book_greeks,
                risk_profile=risk_profile,
                net_premium=net_premium,
                margin=combined_margin,
                underlying=underlying,
                stop_loss_pct=sl_pct_verdict,
            )
        except Exception as e:
            log.warning(
                "[multileg-live] %s: Entry quality scoring failed: %s",
                symbol,
                e,
            )

    # ── 5f. Margin cap check (book-level and combined open symbol margin) ──
    open_books_symbol = open_books or _open_live_books(symbol)
    existing_symbol_margin = sum(float(b.get("margin_req") or 0.0) for b in open_books_symbol if b.get("status") == "OPEN")
    total_margin_symbol = existing_symbol_margin + combined_margin

    if combined_margin > MAX_BOOK_MARGIN or total_margin_symbol > MAX_SYMBOL_MARGIN:
        cap_val = MAX_BOOK_MARGIN if combined_margin > MAX_BOOK_MARGIN else MAX_SYMBOL_MARGIN
        exceeded_val = combined_margin if combined_margin > MAX_BOOK_MARGIN else total_margin_symbol
        log.info(
            "[multileg-live] %s: margin ₹%.0f exceeds cap ₹%.0f (existing: ₹%.0f)",
            symbol,
            exceeded_val,
            cap_val,
            existing_symbol_margin,
        )
        return {
            "action": "REJECTED",
            "decision_stage": "RISK_GATE_MARGIN",
            "reason": f"Combined symbol margin ₹{total_margin_symbol:,.0f} exceeds cap ₹{cap_val:,.0f}",
        }

    # ── 5g. Net delta cap check ───────────────────────────────────────
    if "net_delta" not in book_greeks or book_greeks.get("net_delta") is None:
        log.error("[multileg-live] %s: Verified Greeks net_delta missing — failing closed", symbol)
        return {
            "action": "REJECTED",
            "decision_stage": "RISK_GATE_DELTA",
            "reason": "Verified Greeks calculation unavailable — cannot validate net delta cap",
        }
    net_delta = float(book_greeks["net_delta"])
    if abs(net_delta) > MAX_NET_DELTA:
        log.info(
            "[multileg-live] %s: net delta %.2f exceeds cap %.2f",
            symbol,
            net_delta,
            MAX_NET_DELTA,
        )
        return {
            "action": "REJECTED",
            "decision_stage": "RISK_GATE_DELTA",
            "reason": f"Net delta {net_delta:.2f} exceeds cap {MAX_NET_DELTA}",
        }

    # ── 5g2. Entry quality score gate ──────────────────────────────────
    MIN_MULTILEG_ENTRY_QUALITY = 25
    if entry_quality < MIN_MULTILEG_ENTRY_QUALITY:
        log.info(
            "[multileg-live] %s: entry quality %d/100 below minimum %d — rejecting trade (%s)",
            symbol, entry_quality, MIN_MULTILEG_ENTRY_QUALITY, "; ".join(quality_reasons)
        )
        return {
            "action": "REJECTED",
            "decision_stage": "ENTRY_QUALITY_GATE",
            "strategy_type": strategy_type,
            "reason": f"Entry quality score {entry_quality}/100 below threshold {MIN_MULTILEG_ENTRY_QUALITY} ({'; '.join(quality_reasons)})",
        }

    # ── 5h. Log verdict summary ────────────────────────────────────────
    log.info(
        "[multileg-live] %s: %s with %d legs, net premium ₹%.1f, "
        "margin ₹%.0f, entry_quality=%d, confidence=%d%% (mode=%s)",
        symbol,
        strategy_type,
        len(legs),
        net_premium,
        combined_margin,
        entry_quality,
        verdict.confidence,
        ai_mode,
    )
    for i, leg in enumerate(legs):
        log.debug(
            "[multileg-live]   leg %d: SELL %s %s @ ₹%.1f (delta=%.2f, lots=%s)",
            i + 1,
            leg.get("option_type", "?"),
            leg.get("strike", "?"),
            float(leg.get("premium") or 0.0),
            float(leg.get("delta") or 0.0),
            leg.get("lots", 1),
        )

    # ── 5i. Advisory mode — log only, no trade insertion ───────────────
    if ai_mode == "advisory":
        log.info(
            "[multileg-live] %s: advisory mode — logging verdict only, no live trade",
            symbol,
        )
        return {
            "action": "ADVISORY",
            "strategy_type": strategy_type,
            "legs_count": len(legs),
            "net_premium": net_premium,
            "confidence": verdict.confidence,
            "entry_quality": entry_quality,
            "quality_reasons": quality_reasons,
            "reason": "Advisory mode — no live trade placed",
        }

    # ── 5j. Full mode — place sequential Kite orders + insert trade ────
    book_id = f"ML-{symbol[:3]}-{uuid.uuid4().hex[:8]}"

    # ── Place Kite orders sequentially ──────────────────────────────────
    placed_legs: list[dict] = []
    failed = False

    kite = None
    try:
        from src.engine.live_trading import get_kite_client
        kite = get_kite_client()
    except Exception as e:
        log.warning("[multileg-live] %s: could not get Kite client: %s", symbol, e)

    if not kite and not shadow_mode:
        log.error(
            "[multileg-live] %s: no Kite client available — cannot place live orders",
            symbol,
        )
        return {
            "action": "BLOCKED",
            "reason": "No Kite client available",
        }

    from config.settings import LOT_SIZES
    from config.symbol_classes import get_kite_exchange
    from src.engine.live_trading import place_kite_order
    from src.engine.symbol_resolver import resolve_instrument

    base_sym = symbol.upper().split()[0] if symbol else ""
    lot_size = LOT_SIZES.get(symbol, LOT_SIZES.get(base_sym, 1))
    exchange = get_kite_exchange(symbol)

    # TWO-PHASE INVARIANT: Always sort BUY (hedge) legs before SELL (short) legs.
    # Placing long wings first gives margin relief and ensures naked short risk
    # cannot occur if the broker rejects subsequent legs.
    sorted_legs = sorted(legs, key=lambda l: 0 if str(l.get("side") or "").upper() == "BUY" else 1)
    cur_dte = _dte_from_expiry(expiry) if expiry else int((scan_context or {}).get("dte") or 99)

    # Pre-flight instrument resolution + Kite basket margin check BEFORE placing Leg 1
    # Prevents buying hedge legs only to get rejected on short legs due to insufficient margin.
    resolved_map: dict[int, dict] = {}
    for i, leg in enumerate(sorted_legs):
        strike = float(leg.get("strike") or 0.0)
        option_type = leg.get("option_type", "")
        resolved = resolve_instrument(
            symbol=symbol, expiry=expiry, strike=strike, option_type=option_type
        )
        if not resolved or not resolved.get("tradingsymbol"):
            log.error(
                "[multileg-live] %s: pre-flight instrument resolution failed for leg %d — %s %s",
                symbol,
                i + 1,
                strike,
                option_type,
            )
            return {
                "action": "ENTRY_FAILED",
                "reason": f"Pre-flight instrument resolution failed for leg {i + 1} ({strike} {option_type})",
            }
        resolved_map[i] = resolved

    if not shadow_mode and kite:
        try:
            seg = "commodity" if exchange == "MCX" else "equity"
            m_info = kite.margins(seg) or {}
            net_avail = float(m_info.get("net") or 0.0)
            margin_orders = [
                {
                    "exchange": exchange,
                    "tradingsymbol": resolved_map[i]["tradingsymbol"],
                    "transaction_type": str(leg.get("side") or "SELL").upper(),
                    "variety": getattr(kite, "VARIETY_REGULAR", "regular"),
                    "product": getattr(kite, "PRODUCT_NRML", "NRML"),
                    "order_type": getattr(kite, "ORDER_TYPE_LIMIT", "LIMIT"),
                    "quantity": int(leg["lots"]) * lot_size,
                    "price": float(leg.get("premium") or 0.0),
                    "trigger_price": 0,
                }
                for i, leg in enumerate(sorted_legs)
            ]
            basket = kite.basket_order_margins(margin_orders, consider_positions=True) or {}
            reported_totals = [(basket.get(phase) or {}).get("total") for phase in ("initial", "final")]
            requirements = [float(total) for total in reported_totals if total is not None]
            req_margin = max(requirements, default=0.0)
            valid_requirements = all(0 <= amount < float("inf") for amount in requirements)
            if not valid_requirements or not 0 < req_margin <= net_avail < float("inf"):
                reason = (
                    f"Insufficient/invalid Kite basket margin (required ₹{req_margin:,.2f}, "
                    f"available ₹{net_avail:,.2f})"
                )
                log.warning("[multileg-live] %s: %s; aborting before Leg 1", symbol, reason)
                _alert(
                    f"margin-blocked:{symbol}",
                    f"⚠️ **[MULTILEG LIVE]** `{symbol}` {strategy_type} blocked before Leg 1: {reason}.",
                )
                return {"action": "BLOCKED_MARGIN", "reason": reason}
        except Exception as m_err:
            log.error("[multileg-live] %s: pre-flight Kite basket margin check failed (fail-closed): %s", symbol, m_err)
            return {
                "action": "BLOCKED_MARGIN",
                "reason": f"Pre-flight Kite basket margin check failed (fail-closed): {m_err}",
            }

    for i, leg in enumerate(sorted_legs):
        strike = float(leg.get("strike") or 0.0)
        option_type = leg.get("option_type", "")
        lots = int(leg.get("lots") or 1)
        premium = float(leg.get("premium") or 0.0)
        side = leg.get("side", "SELL")
        quantity = lots * lot_size
        is_buy_hedge = (str(side).upper() == "BUY")

        try:
            resolved = resolved_map[i]

            order_id = place_kite_order(
                kite,
                symbol,
                exchange,
                resolved["tradingsymbol"],
                side,
                quantity,
                shadow_mode=shadow_mode,
                expected_price=premium,
                tick_size=float(resolved.get("tick_size") or 0.05),
                is_hedge=is_buy_hedge,
                dte=cur_dte,
                marketable=is_buy_hedge,
            )

            # Verify order status before proceeding to next leg (Risk 4 fix)
            from src.engine.live_trading import confirm_order_fill
            broker_status, broker_message = confirm_order_fill(kite, order_id, shadow_mode=shadow_mode)

            if broker_status in ("REJECTED", "CANCELLED"):
                log.error(
                    "[multileg-live] %s: leg %d order %s by exchange — %s %s: %s",
                    symbol,
                    i + 1,
                    broker_status,
                    side,
                    option_type,
                    broker_message,
                )
                filled_qty = _filled_qty(kite, order_id) if not shadow_mode and kite else 0
                if filled_qty > 0:
                    placed_legs.append({
                        "trade_id": 0,
                        "side": side,
                        "lots": lots,
                        "strike": strike,
                        "option_type": option_type,
                        "expiry": expiry,
                        "entry_premium": premium,
                        "exit_premium": 0.0,
                        "delta": float(leg.get("delta") or 0.0),
                        "theta": 0.0,
                        "vega": 0.0,
                        "iv": 0.0,
                        "rationale": leg.get("rationale", ""),
                        "status": "OPEN",
                        "closed_at": None,
                        "exit_reason": None,
                        "broker_order_id": order_id,
                        "gtt_order_id": None,
                        "trade_mode": trade_mode,
                        "filled_quantity": filled_qty,
                    })
                failed = True
                break

            if broker_status not in ("COMPLETE", "SHADOW"):
                log.error(
                    "[multileg-live] %s: leg %d order status is %s (not COMPLETE) — attempting cancel to prevent unhedged exposure",
                    symbol,
                    i + 1,
                    broker_status,
                )
                cancelled_ok = False
                filled_qty = 0
                fill_verified = False
                if not shadow_mode and kite:
                    try:
                        c_status, filled_qty = _cancel_pending_order(kite, order_id)
                        if c_status in ("CANCELLED", "REJECTED") and filled_qty == 0:
                            cancelled_ok = True
                    except Exception as cancel_err:
                        log.error(
                            "[multileg-live] %s: cancel order %s failed: %s",
                            symbol, order_id, cancel_err
                        )

                if not cancelled_ok:
                    # Verify the REAL filled quantity from broker order history.
                    # The rollback squares off exactly what traded — assuming a
                    # full fill when the order actually never traded would fire
                    # an offsetting order and mint a naked position.
                    if not shadow_mode and kite:
                        try:
                            _, verified_filled = get_order_execution_details(kite, order_id)
                            if verified_filled and verified_filled > 0:
                                filled_qty = max(filled_qty, int(verified_filled))
                                fill_verified = True
                        except Exception as verify_err:
                            log.error(
                                "[multileg-live] %s: fill verification for %s failed: %s",
                                symbol, order_id, verify_err
                            )
                    if not fill_verified:
                        log.error(
                            "[multileg-live] %s: leg %d fill quantity UNKNOWN for order %s "
                            "— recording 0 filled; reconciliation sync must confirm actual position",
                            symbol, i + 1, order_id,
                        )

                if not cancelled_ok:
                    # Cancel failed or order filled/partially filled during cancel attempt;
                    # add to placed_legs so rollback squares it off (or flags unknown fill as critical).
                    placed_legs.append({
                        "trade_id": 0,
                        "side": side,
                        "lots": lots,
                        "strike": strike,
                        "option_type": option_type,
                        "expiry": expiry,
                        "entry_premium": premium,
                        "exit_premium": 0.0,
                        "delta": float(leg.get("delta") or 0.0),
                        "theta": 0.0,
                        "vega": 0.0,
                        "iv": 0.0,
                        "rationale": leg.get("rationale", ""),
                        "status": "OPEN",
                        "closed_at": None,
                        "exit_reason": None,
                        "broker_order_id": order_id,
                        "gtt_order_id": None,
                        "trade_mode": trade_mode,
                        "filled_quantity": filled_qty,
                        "fill_unknown": not fill_verified and filled_qty == 0,
                    })
                failed = True
                break

            log.info(
                "[multileg-live] %s: leg %d order placed and verified — %s %s %s Qty=%d, order_id=%s, status=%s",
                symbol,
                i + 1,
                side,
                resolved["tradingsymbol"],
                option_type,
                quantity,
                order_id,
                broker_status,
            )

            # ── Place Broker-Side GTT Stop Loss on Short Legs ─────────────
            # Finding C7: Use actual fill price from broker execution details
            real_entry_premium = premium
            if not shadow_mode and kite:
                try:
                    from src.engine.live_trading import get_order_execution_details
                    avg_p, _ = get_order_execution_details(kite, order_id)
                    if avg_p and avg_p > 0:
                        real_entry_premium = float(avg_p)
                except Exception as ef_err:
                    log.warning("[multileg-live] %s: could not get execution details for %s: %s", symbol, order_id, ef_err)

            gtt_order_id = None
            if side.upper() == "SELL":
                try:
                    from src.engine.live_trading import place_kite_gtt
                    leg_sl_pct = min(max(float(getattr(verdict, "stop_loss_pct", 1.0) or 1.0), 0.4), 1.5)
                    sl_trigger = round(real_entry_premium * (1.0 + leg_sl_pct), 2)
                    sl_limit = round(sl_trigger * 1.05, 2)

                    t_size = float(resolved.get("tick_size") or 0.05)

                    # SL-only single-trigger GTT on multi-leg short legs: never place per-leg
                    # profit-target OCO GTTs that leg out of one side of an Iron Condor / spread.
                    # Book-level profit target is closed together by exit_evaluator.
                    gtt_order_id = place_kite_gtt(
                        kite=kite,
                        symbol=symbol,
                        exchange=exchange,
                        tradingsymbol=resolved["tradingsymbol"],
                        transaction_type="BUY",
                        quantity=quantity,
                        trigger_values=[sl_trigger],
                        limit_prices=[sl_limit],
                        last_price=real_entry_premium,
                        shadow_mode=shadow_mode,
                        tick_size=t_size,
                    )
                    log.info(
                        "[multileg-live] %s: leg %d SL-only GTT placed — GTT ID: %s (SL: ₹%.2f; target managed at book level)",
                        symbol,
                        i + 1,
                        gtt_order_id,
                        sl_trigger,
                    )
                except Exception as gtt_exc:
                    log.error(
                        "[multileg-live] %s: leg %d GTT placement FAILED: %s — continuing without broker-side GTT; "
                        "monitoring loop will manage SL/target via code-side checks",
                        symbol,
                        i + 1,
                        gtt_exc,
                    )
                    _alert(
                        f"gtt-failed:{symbol}",
                        f"⚠️ **[MULTILEG LIVE]** `{symbol}` leg {i + 1} ({option_type} {strike}) broker-side GTT "
                        f"failed to place: {gtt_exc}. Position remains OPEN without GTT hedge. "
                        f"Monitoring loop will manage SL/target via code-side checks.",
                    )
                    gtt_order_id = None

            placed_legs.append({
                "trade_id": 0,
                "side": side,
                "lots": lots,
                "strike": strike,
                "option_type": option_type,
                "expiry": expiry,
                "entry_premium": real_entry_premium,
                "exit_premium": 0.0,
                "delta": float(leg.get("delta") or 0.0),
                "theta": 0.0,
                "vega": 0.0,
                "iv": 0.0,
                "rationale": leg.get("rationale", ""),
                "status": "OPEN",
                "closed_at": None,
                "exit_reason": None,
                "broker_order_id": order_id,
                "gtt_order_id": gtt_order_id,
                "trade_mode": trade_mode,
                "filled_quantity": quantity,
            })

        except Exception as e:
            log.error(
                "[multileg-live] %s: leg %d order failed — %s %s: %s",
                symbol,
                i + 1,
                side,
                option_type,
                e,
            )
            failed = True
            break

    # ── Rollback on partial fill ────────────────────────────────────────
    if failed and placed_legs:
        log.warning(
            "[multileg-live] %s: %d/%d legs placed before failure — rolling back",
            symbol,
            len(placed_legs),
            len(legs),
        )
        rb_summary = _rollback_placed_legs(symbol, kite, placed_legs, shadow_mode=shadow_mode)

        if rb_summary.get("failed", 0) > 0 or rb_summary.get("pending", 0) > 0:
            from src.alerts.telegram_dispatcher import send_text
            try:
                send_text(
                    f"🚨 **[MULTILEG CRITICAL]** Rollback failed for `{symbol}` ({rb_summary.get('failed')} failed, {rb_summary.get('pending')} pending)!\n"
                    f"Orphan positions may remain open at Kite! Manual inspection required immediately."
                )
            except Exception:
                pass
            # Insert a record so manual reconciler / operator sees it
            try:
                orphaned_net_prem = _compute_net_premium_from_legs(placed_legs)
                orphaned_trade = {
                    "trade_ref": 0,
                    "symbol": symbol,
                    "structure": strategy_type,
                    "net_premium": orphaned_net_prem,
                    "margin_req": combined_margin,
                    "total_pnl": 0.0,
                    "opened_at": now_iso,
                    "closed_at": None,
                    "status": "ROLLBACK_FAILED",
                    "reason": f"Partial fill rollback failed: {rb_summary}",
                    "entry_reason": f"Partial fill rollback failed: {rb_summary}",
                    "exit_reason": "MANUAL_HANDLING_REQUIRED",
                    "book_id": book_id,
                    "strategy_type": strategy_type,
                    "expiry": expiry,
                    "trade_mode": trade_mode,
                    "snapshot_id": (scan_context or {}).get("snapshot_id"),
                }
                insert_multileg_trade_atomically(orphaned_trade, placed_legs)
            except Exception as ins_err:
                log.critical("[multileg-live] %s: failed to persist ROLLBACK_FAILED book: %s", symbol, ins_err)

        return {
            "action": "PARTIAL_FILL_ROLLBACK",
            "reason": f"Leg {len(placed_legs) + 1}/{len(legs)} failed — rolled back {len(placed_legs)} orders (summary: {rb_summary})",
            "placed_count": len(placed_legs),
            "rollback_summary": rb_summary,
        }

    if failed and not placed_legs:
        log.error("[multileg-live] %s: no legs placed — entry aborted", symbol)
        return {
            "action": "ENTRY_FAILED",
            "reason": "First leg order failed — no positions opened",
        }

    # ── All legs placed — recompute net_premium & risk_profile from actual fills ──
    if placed_legs:
        filled_net = _compute_net_premium_from_legs(placed_legs)
        if abs(filled_net - net_premium) > 0.001:
            log.info(
                "[multileg-live] %s: adjusted net_premium from pre-fill ₹%.2f to actual Kite fill ₹%.2f",
                symbol,
                net_premium,
                filled_net,
            )
            net_premium = filled_net
            if compute_book_risk_profile is not None:
                try:
                    risk_profile = compute_book_risk_profile(
                        strategy_type, placed_legs, net_premium, underlying, stop_loss_pct=sl_pct_verdict
                    ) or risk_profile
                except Exception as _rp_err:
                    log.debug("[multileg-live] %s: post-fill risk_profile recompute skipped: %s", symbol, _rp_err)

    # ── All legs placed — insert trade atomically ──────────────────────
    entry_reason = (
        getattr(verdict, "entry_rationale", None)
        or getattr(verdict, "thesis", None)
        or f"{strategy_type} setup for {symbol} ({len(placed_legs)} legs, net prem ₹{net_premium:.2f})"
    )
    if getattr(verdict, "structural_invalidation_spot", None):
        entry_reason = f"{entry_reason} | Invalidation: Spot {verdict.structural_invalidation_spot}"
    if not entry_reason:
        leg_rats = [l.get("rationale") for l in placed_legs if l.get("rationale")]
        entry_reason = "; ".join(leg_rats) if leg_rats else f"{strategy_type} entry"

    # Finding C6: Use risk_profile for breakevens and risk metrics
    be_upper = risk_profile.get("breakeven_upper")
    if be_upper is None:
        be_upper = getattr(verdict, "breakeven_upper", None)
    if be_upper is not None and float(be_upper) <= 0:
        be_upper = None

    be_lower = risk_profile.get("breakeven_lower")
    if be_lower is None:
        be_lower = getattr(verdict, "breakeven_lower", None)
    if be_lower is not None and float(be_lower) <= 0:
        be_lower = None
    if be_upper is not None and be_lower is not None and float(be_upper) < float(be_lower):
        st_upper = str(strategy_type).upper()
        if "PUT" in st_upper:
            be_upper = None
        elif "CALL" in st_upper:
            be_lower = None
        else:
            be_upper, be_lower = max(float(be_upper), float(be_lower)), min(float(be_upper), float(be_lower))

    trade_dict = {
        "trade_ref": 0,
        "symbol": symbol,
        "structure": strategy_type,
        "net_premium": net_premium,
        "margin_req": combined_margin,
        "total_pnl": 0.0,
        "opened_at": now_iso,
        "closed_at": None,
        "status": "OPEN",
        "reason": entry_reason,
        "entry_reason": entry_reason,
        "exit_reason": None,
        "profit_factor": 0.0,
        "book_id": book_id,
        "strategy_type": strategy_type,
        "expiry": expiry,
        "entry_underlying": underlying,
        "exit_underlying": None,
        "net_delta": book_greeks.get("net_delta", verdict.net_delta),
        "net_theta": book_greeks.get("net_theta", verdict.net_theta),
        "net_vega": book_greeks.get("net_vega", verdict.net_vega),
        "max_profit": risk_profile.get("max_profit") if risk_profile.get("max_profit") is not None else getattr(verdict, "max_profit", 0.0),
        "max_loss": risk_profile.get("max_loss") if risk_profile.get("max_loss") is not None else getattr(verdict, "max_loss", 0.0),
        "breakeven_upper": be_upper,
        "breakeven_lower": be_lower,
        "profit_target_pct": verdict.profit_target_pct,
        "stop_loss_pct": verdict.stop_loss_pct,
        "time_decay_exit_dte": verdict.time_decay_exit_dte,
        "adjustment_count": 0,
        "confidence_score": effective_confidence,
        "entry_quality_score": entry_quality,
        "digest_id": digest_id,
        "ai_model_name": verdict.model_name,
        "snapshot_id": (scan_context or {}).get("snapshot_id"),
        "trade_mode": trade_mode,
        "structural_invalidation_spot": float(getattr(verdict, "structural_invalidation_spot", 0.0) or 0.0) or None,
        "initial_sl_underlying": underlying,
        "config_version": __import__("config.decision_matrix_loader", fromlist=["load_decision_matrix"]).load_decision_matrix().get("version", 1),
    }

    try:
        inserted_id = insert_multileg_trade_atomically(trade_dict, placed_legs)
        if inserted_id:
            log.info(
                "[multileg-live] %s: %s book %s inserted (trade_id=%d) — %s, %d legs, net premium ₹%.1f",
                symbol,
                trade_mode,
                book_id,
                inserted_id,
                strategy_type,
                len(placed_legs),
                net_premium,
            )

            # Notify via Telegram
            try:
                from src.alerts.telegram_dispatcher import send_text

                legs_summary = ", ".join(
                    f"{l.get('side','')} {l.get('option_type','')} {l.get('strike','')} @ ₹{l.get('entry_premium',0):.1f}"
                    for l in placed_legs
                )
                send_text(
                    f"🤖 **[MULTILEG {trade_mode}]** `{symbol}` {strategy_type}\n"
                    f"Legs: {legs_summary}\n"
                    f"Net Premium: ₹{net_premium:.1f} | Confidence: {effective_confidence}%\n"
                    f"Book: `{book_id}`"
                )
            except Exception as e:
                log.warning(
                    "[multileg-live] %s: Telegram notification failed: %s",
                    symbol,
                    e,
                )

            return {
                "action": "ENTERED_SHADOW" if is_shadow else "ENTERED_LIVE",
                "trade_id": inserted_id,
                "book_id": book_id,
                "strategy_type": strategy_type,
                "legs_count": len(placed_legs),
                "net_premium": net_premium,
                "confidence": effective_confidence,
                "entry_quality": entry_quality,
                "quality_reasons": quality_reasons,
                "thesis": verdict.thesis,
            }
        else:
            log.error(
                "[multileg-live] %s: insert_multileg_trade_atomically returned 0",
                symbol,
            )
            # Trade placed with broker but DB insert failed — attempt rollback
            log.warning(
                "[multileg-live] %s: DB insert failed after broker orders — rolling back",
                symbol,
            )
            rb_summary = _rollback_placed_legs(symbol, kite, placed_legs, shadow_mode=shadow_mode)
            if rb_summary.get("failed", 0) > 0 or rb_summary.get("pending", 0) > 0:
                try:
                    from src.alerts.telegram_dispatcher import send_text
                    send_text(
                        f"🚨 **[MULTILEG CRITICAL]** DB insert & rollback BOTH failed for `{symbol}` "
                        f"({rb_summary.get('failed')} failed, {rb_summary.get('pending')} pending)! Manual square-off required!"
                    )
                except Exception:
                    pass
                return {
                    "action": "DB_INSERT_FAILED_ROLLBACK_FAILED",
                    "reason": f"DB insert failed and rollback incomplete: {rb_summary}",
                    "rollback_summary": rb_summary,
                }
            return {
                "action": "DB_INSERT_FAILED_ROLLBACK",
                "reason": "DB insert failed after broker orders placed — rolled back",
                "rollback_summary": rb_summary,
            }
    except Exception as e:
        log.error(
            "[multileg-live] %s: Failed to insert trade: %s",
            symbol,
            e,
            exc_info=True,
        )
        rb_summary = _rollback_placed_legs(symbol, kite, placed_legs, shadow_mode=shadow_mode)
        if rb_summary.get("failed", 0) > 0 or rb_summary.get("pending", 0) > 0:
            try:
                from src.alerts.telegram_dispatcher import send_text
                send_text(
                    f"🚨 **[MULTILEG CRITICAL]** DB insert exception & rollback failed for `{symbol}` "
                    f"({rb_summary.get('failed')} failed, {rb_summary.get('pending')} pending)! Manual square-off required!"
                )
            except Exception:
                pass
            return {
                "action": "DB_INSERT_FAILED_ROLLBACK_FAILED",
                "reason": f"DB error ({e}) and rollback incomplete: {rb_summary}",
                "rollback_summary": rb_summary,
            }
        return {
            "action": "DB_INSERT_FAILED_ROLLBACK",
            "reason": f"DB error: {e}",
            "rollback_summary": rb_summary,
        }


def _rollback_placed_legs(
    symbol: str, kite, placed_legs: list[dict], shadow_mode: bool = False
) -> dict:
    """Square off all already-placed legs on a failed multi-leg entry.

    Executes and verifies SELL (short) legs FIRST before rolling back BUY
    (hedge) wings, so a failed short rollback never leaves naked short exposure.
    Verifies rollback order fills and returns status summary.

    Returns:
        dict with rollback status: {"total": N, "filled": N, "failed": N, "pending": N}
    """
    if not placed_legs:
        return {"total": 0, "filled": 0, "failed": 0, "pending": 0}

    from config.settings import LOT_SIZES
    from config.symbol_classes import get_kite_exchange
    from src.engine.live_trading import place_kite_order
    from src.engine.symbol_resolver import resolve_instrument

    base_sym = symbol.upper().split()[0] if symbol else ""
    lot_size = LOT_SIZES.get(symbol, LOT_SIZES.get(base_sym, 1))
    exchange = get_kite_exchange(symbol)

    if not kite and not shadow_mode:
        log.error(
            "[multileg-live] %s: CRITICAL — rollback skipped for %d legs, no Kite client!",
            symbol,
            len(placed_legs),
        )
        return {"total": len(placed_legs), "filled": 0, "failed": len(placed_legs), "pending": 0}

    rollback_results = []
    rollback_order_ids = []
    filled_count = 0
    failed_count = 0
    pending_count = 0

    def _rollback_phase(phase_legs: list[dict]) -> tuple[int, int, int]:
        nonlocal filled_count, failed_count, pending_count
        phase_orders: list[dict] = []
        p_filled = 0
        p_failed = 0
        p_pending = 0

        for leg in phase_legs:
            side = (leg.get("side") or "SELL").upper()
            exit_transaction = "BUY" if side == "SELL" else "SELL"
            strike = leg.get("strike", 0.0)
            option_type = leg.get("option_type", "")
            lots = leg.get("lots", 1)
            leg_expiry = leg.get("expiry", "")

            if "filled_quantity" in leg:
                quantity = int(leg.get("filled_quantity") or 0)
            else:
                quantity = int(lots * lot_size)

            # If cancel failed AND fill_history failed (fill_unknown=True), check Kite net positions before skipping.
            if quantity <= 0 and leg.get("fill_unknown") and kite and not shadow_mode:
                try:
                    resolved_u = resolve_option_contract(
                        symbol=symbol, expiry=leg_expiry, strike=strike, option_type=option_type
                    )
                    ts_u = (resolved_u or {}).get("tradingsymbol")
                    if ts_u:
                        for pos in (kite.positions() or {}).get("net", []):
                            if pos.get("tradingsymbol") == ts_u:
                                pos_qty = abs(int(pos.get("quantity") or 0))
                                if pos_qty > 0:
                                    quantity = min(pos_qty, int(lots * lot_size))
                                break
                except Exception as pos_err:
                    log.error("[multileg-live] %s: unknown-fill position check failed for %s %s: %s", symbol, option_type, strike, pos_err)

            if quantity <= 0:
                if leg.get("fill_unknown"):
                    # Cancel & fill status could not be verified — never mark clean!
                    log.error(
                        "[multileg-live] %s: CRITICAL — %s %s cancel/fill unverified at broker (order=%s)",
                        symbol, option_type, strike, leg.get("broker_order_id"),
                    )
                    p_pending += 1
                    pending_count += 1
                    rollback_results.append({
                        "strike": strike, "option_type": option_type, "status": "FILL_UNKNOWN"
                    })
                else:
                    log.error(
                        "[multileg-live] %s: nothing to square off — %s %s had filled_quantity=0 at broker",
                        symbol, option_type, strike,
                    )
                    rollback_results.append({
                        "strike": strike, "option_type": option_type, "status": "NOT_FILLED"
                    })
                continue

            # Cancel broker-side GTT if active on this placed leg
            gtt_id = leg.get("gtt_order_id")
            if kite and gtt_id and not shadow_mode:
                try:
                    from src.engine.live_trading import cancel_kite_gtt
                    cancel_kite_gtt(kite, gtt_id, shadow_mode=False)
                    log.info("[multileg-live] %s: cancelled GTT %s during rollback", symbol, gtt_id)
                except Exception as gtt_cancel_err:
                    log.warning("[multileg-live] %s: error cancelling GTT %s during rollback: %s", symbol, gtt_id, gtt_cancel_err)

            try:
                resolved = resolve_option_contract(
                    symbol=symbol, expiry=leg_expiry, strike=strike, option_type=option_type
                )
                if not resolved or not resolved.get("tradingsymbol"):
                    log.error("[multileg-live] %s: CRITICAL — rollback failed, could not resolve %s %s", symbol, strike, option_type)
                    rollback_results.append({"strike": strike, "option_type": option_type, "status": "RESOLVE_FAILED"})
                    p_failed += 1
                    failed_count += 1
                    continue

                order_id = place_kite_order(
                    kite,
                    symbol,
                    exchange,
                    resolved["tradingsymbol"],
                    exit_transaction,
                    quantity,
                    shadow_mode=shadow_mode,
                    expected_price=float(leg.get("entry_premium") or leg.get("current_premium") or 0.0),
                    tick_size=float(resolved.get("tick_size") or 0.05),
                    is_hedge=True,
                    dte=_dte_from_expiry(leg_expiry),
                    marketable=True,
                )
                log.info(
                    "[multileg-live] %s: rollback order placed — %s %s %s Qty=%d, order_id=%s",
                    symbol, exit_transaction, resolved["tradingsymbol"], option_type, quantity, order_id,
                )
                rb_rec = {
                    "order_id": order_id,
                    "strike": strike,
                    "option_type": option_type,
                    "quantity": quantity,
                    "_leg": leg,
                }
                phase_orders.append(rb_rec)
                rollback_order_ids.append(rb_rec)
            except Exception as e:
                log.error("[multileg-live] %s: CRITICAL — rollback order FAILED for %s %s — %s", symbol, strike, option_type, e)
                rollback_results.append({"strike": strike, "option_type": option_type, "status": "ORDER_FAILED", "error": str(e)})
                p_failed += 1
                failed_count += 1

        # Verify fills for this phase BEFORE proceeding to the next phase
        for rb_order in phase_orders:
            oid = rb_order["order_id"]
            src_leg = rb_order.get("_leg")
            if shadow_mode or str(oid).startswith("sh-"):
                rb_order["filled"] = True
                if src_leg is not None:
                    src_leg["status"] = "CLOSED"
                p_filled += 1
                filled_count += 1
                continue

            try:
                status, msg = confirm_order_fill(kite, oid, shadow_mode=False)
                if status == "COMPLETE":
                    rb_order["filled"] = True
                    if src_leg is not None:
                        src_leg["status"] = "CLOSED"
                    p_filled += 1
                    filled_count += 1
                elif status in ("REJECTED", "CANCELLED"):
                    rb_order["filled"] = False
                    p_failed += 1
                    failed_count += 1
                    log.error(
                        "[multileg-live] %s: CRITICAL — rollback order %s was %s for %s %s: %s",
                        symbol, oid, status, rb_order["strike"], rb_order["option_type"], msg,
                    )
                else:
                    c_status, c_filled = _cancel_pending_order(kite, oid)
                    if c_status == "COMPLETE" or c_filled >= rb_order["quantity"]:
                        rb_order["filled"] = True
                        if src_leg is not None:
                            src_leg["status"] = "CLOSED"
                        p_filled += 1
                        filled_count += 1
                    else:
                        p_pending += 1
                        pending_count += 1
                        remaining_qty = rb_order["quantity"] - c_filled
                        rb_order["remaining_qty"] = remaining_qty
                        log.error(
                            "[multileg-live] %s: CRITICAL — rollback order %s stayed pending/unfilled (%d/%d filled), remaining qty=%d",
                            symbol, oid, c_filled, rb_order["quantity"], remaining_qty,
                        )
            except Exception as e:
                log.error("[multileg-live] %s: could not verify rollback order fills: %s", symbol, e)
                p_failed += 1
                failed_count += 1

        return p_filled, p_failed, p_pending

    # Phase 1: Roll back short SELL legs first (buy back) and verify fills BEFORE touching BUY wings
    sorted_placed = sorted(reversed(placed_legs), key=lambda l: 0 if (l.get("side") or "").upper() == "SELL" else 1)
    sell_phase = [l for l in sorted_placed if (l.get("side") or "SELL").upper() == "SELL"]
    buy_phase = [l for l in sorted_placed if (l.get("side") or "SELL").upper() != "SELL"]

    _, sell_failed, sell_pending = _rollback_phase(sell_phase)
    if sell_failed > 0 or sell_pending > 0:
        if buy_phase:
            log.error(
                "[multileg-live] %s: CRITICAL — short leg rollback incomplete (failed=%d, pending=%d); "
                "preserving %d BUY hedge wing(s) instead of creating naked short exposure!",
                symbol, sell_failed, sell_pending, len(buy_phase),
            )
            pending_count += len(buy_phase)
    else:
        _rollback_phase(buy_phase)

    partial_fills = [
                {
                    "order_id": rb.get("order_id"),
                    "strike": rb.get("strike"),
                    "option_type": rb.get("option_type"),
                    "quantity": rb.get("quantity"),
                    "remaining_qty": rb.get("remaining_qty", 0),
                }
                for rb in rollback_order_ids
                if not rb.get("filled") and rb.get("remaining_qty", 0) > 0
            ]

    summary = {
        "total": len(placed_legs),
        "filled": filled_count,
        "failed": failed_count,
        "pending": pending_count,
        "partial_fills": partial_fills,
    }

    if summary["failed"] > 0 or summary["pending"] > 0:
        partial_details = ""
        if partial_fills:
            partial_details = "\nPartial fills remaining:\n" + "\n".join(
                f"- {pf['option_type']} {pf['strike']}: {pf['remaining_qty']}/{pf['quantity']} lots remaining"
                for pf in partial_fills
            )
        log.error(
            "[multileg-live] %s: CRITICAL ROLLBACK SUMMARY — Total=%d, Filled=%d, Failed=%d, Pending=%d%s",
            symbol, summary["total"], summary["filled"], summary["failed"], summary["pending"], partial_details
        )
        if not shadow_mode:
            _alert(
                f"rollback-failed:{symbol}",
                f"🚨 **[MULTILEG CRITICAL]** Rollback for `{symbol}` has {summary['failed']} failed, {summary['pending']} pending orders!{partial_details}\n"
                f"Unhedged positions may remain open at broker. Immediate manual square-off required!",
                every_s=60.0,
            )
    else:
        log.info(
            "[multileg-live] %s: rollback complete — all %d legs squared off",
            symbol, summary["total"]
        )

    return summary


