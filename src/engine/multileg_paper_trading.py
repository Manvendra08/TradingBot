"""Multi-leg paper trading runner.

Implements the paper-trading entry point for multi-leg strategies
(iron condors, strangles, straddles, spreads, jade lizards, custom).

Flow:
    1. Market hours guard
    2. AI mode resolution from strategy_registry
    3. Open book monitoring (profit target, stop loss, time decay)
    4. New book entry via LLM verdict + validation + risk checks
    5. Advisory-only vs full execution based on ai_mode
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from config.settings import IST
from src.utils.text_sanitizer import sanitize_mojibake

log = logging.getLogger(__name__)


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


def _resolve_matrix_config_version() -> int:
    """Resolve integer decision matrix config major version cleanly."""
    try:
        from config.decision_matrix_loader import load_decision_matrix
        raw_ver = load_decision_matrix().get("version", 1)
        if isinstance(raw_ver, int):
            return raw_ver
        return int(str(raw_ver).split(".")[0])
    except Exception:
        return 1


_AI_CLOSE_PENDING_PAPER_BOOKS: dict[str, float] = {}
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
    total_lots = min((int(leg.get("lots") or 1) for leg in legs), default=1)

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


def run_multileg_paper_strategy(
    symbol: str,
    scan_context: dict,
    digest_id: str,
    intel: dict,
    ai_verdict=None,
    exit_check: bool = False,
) -> dict | None:
    """Multi-leg paper trading entry point.

    Monitors open books for exits and triggers new multi-leg entries.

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
        return _run_multileg_paper_strategy_inner(
            symbol, scan_context, digest_id, intel, ai_verdict, exit_check=exit_check
        )
    except Exception as e:
        log.error(
            "[multileg-paper] %s: Unhandled exception in paper strategy: %s",
            symbol,
            e,
            exc_info=True,
        )
        return None


def _run_multileg_paper_strategy_inner(
    symbol: str,
    scan_context: dict,
    digest_id: str,
    intel: dict,
    ai_verdict=None,
    exit_check: bool = False,
) -> dict | None:
    """Inner implementation — isolated so the outer wrapper can catch all errors."""
    # ── 1. Market hours guard ──────────────────────────────────────────
    from src.engine.paper_trading import _is_market_open

    if not _is_market_open(symbol):
        log.debug(
            "[multileg-paper] %s: skipped — outside market hours", symbol
        )
        return {"action": "SKIPPED_MARKET_CLOSED", "reason": "Outside market hours"}

    # ── 2. Basic validation ────────────────────────────────────────────
    from config.multileg_strategies import ALLOWED_SYMBOLS

    if symbol not in ALLOWED_SYMBOLS:
        log.debug(
            "[multileg-paper] %s: not in ALLOWED_SYMBOLS %s",
            symbol,
            ALLOWED_SYMBOLS,
        )
        return None

    underlying = float((scan_context or {}).get("underlying") or 0.0)
    if underlying <= 0:
        log.debug("[multileg-paper] %s: no underlying price", symbol)
        return None

    # ── 3. AI mode from strategy_registry ───────────────────────────────
    from src.engine.strategy_registry import get_ai_mode

    ai_mode = get_ai_mode("MULTILEG")
    log.debug("[multileg-paper] %s: ai_mode=%s", symbol, ai_mode)

    now_iso = datetime.now(timezone.utc).isoformat()

    # ── 4. Check open books ────────────────────────────────────────────
    from src.models.schema import (
        close_book,
        close_leg,
        get_open_book_legs,
        get_open_books_for_symbol,
        increment_adjustment_count,
        insert_multileg_trade_atomically,
    )

    open_books = get_open_books_for_symbol(symbol, trade_mode="PAPER")
    mon_res = None
    if open_books:
        mon_res = _monitor_open_books(
            symbol,
            scan_context,
            digest_id,
            intel,
            open_books,
            ai_mode,
            now_iso,
        )
        # Re-fetch open books in case monitoring closed a book
        open_books = get_open_books_for_symbol(symbol, trade_mode="PAPER")

    if exit_check:
        return mon_res

    # ── 5. Gate: Churn guards & max open books (from Decision Matrix config) ─
    from src.engine.decision_matrix import check_churn_guards
    churn_ok, churn_reason = check_churn_guards(symbol, open_books, trade_mode="PAPER")
    if not churn_ok:
        log.info(
            "[multileg-paper] %s: %s — skipping new entry",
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
    new_res = _attempt_new_entry(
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


def _monitor_open_books(
    symbol: str,
    scan_context: dict,
    digest_id: str,
    intel: dict,
    open_books: list[dict],
    ai_mode: str,
    now_iso: str,
) -> dict | None:
    """Monitor existing open books for exit conditions.

    Checks profit target, stop loss, and time decay exit for each open book.
    If ai_mode is "full", also calls LLM for exit/adjustment advice.
    """
    from config.symbol_classes import is_market_open
    from config.holidays import is_market_holiday
    from config.settings import _is_testing
    is_test = bool((scan_context or {}).get("is_test", False) or (scan_context or {}).get("force_monitor", False) or _is_testing)
    if not is_test:
        now_ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
        if is_market_holiday(symbol, now_ist) or not is_market_open(symbol, now_ist):
            log.debug("[multileg-paper] %s: Market closed or holiday — position tracking disabled", symbol)
            return {"action": "HOLD", "live_books": open_books, "closed": [], "reason": "Market closed or holiday — position tracking disabled"}

        # Guard against opening auction illiquidity / unformed order book noise (09:00-09:15 MCX, 09:15-09:20 NSE/BSE)
        hour = now_ist.hour
        minute = now_ist.minute
        is_mcx = any(m in symbol.upper() for m in ("NATURALGAS", "CRUDEOIL", "GOLD", "SILVER", "COPPER"))
        if (is_mcx and hour == 9 and minute < 15) or (not is_mcx and hour == 9 and minute < 20):
            log.info(
                "[multileg-paper] %s: Opening auction/liquidity formation window (%s) — deferring exit evaluations",
                symbol,
                "09:00–09:15 MCX" if is_mcx else "09:15–09:20 NSE/BSE",
            )
            return {"action": "HOLD", "live_books": open_books, "closed": [], "reason": "Opening auction liquidity formation window — exit evaluation deferred"}

    from config.multileg_strategies import (
        DEFAULT_PROFIT_TARGET_PCT,
        DEFAULT_STOP_LOSS_PCT,
        DEFAULT_TIME_DECAY_EXIT_DTE,
    )
    from src.models.schema import (
        close_book,
        close_leg,
        get_open_book_legs,
        increment_adjustment_count,
    )

    closed_actions = []
    live_books: list[dict] = []
    ai_advice_seen: dict | None = None

    for book in open_books:
        book_id = book.get("book_id", "")
        trade_id = book.get("id", 0)
        strategy_type = book.get("strategy_type", "")
        net_premium = float(book.get("net_premium") or 0.0)
        legs = book.get("legs") or get_open_book_legs(trade_id)
        total_pnl = _calc_multileg_pnl(book, legs, scan_context=scan_context)
        book["total_pnl"] = total_pnl
        profit_target_pct = float(
            book.get("profit_target_pct") or DEFAULT_PROFIT_TARGET_PCT
        )
        stop_loss_pct = float(
            book.get("stop_loss_pct") or DEFAULT_STOP_LOSS_PCT
        )
        time_decay_exit_dte = int(
            book.get("time_decay_exit_dte") or DEFAULT_TIME_DECAY_EXIT_DTE
        )
        expiry = book.get("expiry") or (legs[0].get("expiry") if legs else "") or ""
        entry_underlying = float(book.get("entry_underlying") or 0.0)
        adjustment_count = int(book.get("adjustment_count") or 0)

        if not legs:
            log.warning(
                "[multileg-paper] %s: book %s has no open legs — closing",
                symbol,
                book_id,
            )
            close_book(
                book_id, now_iso, "CLOSED", "NO_OPEN_LEGS", total_pnl
            )
            closed_actions.append({
                "action": "CLOSED",
                "book_id": book_id,
                "reason": "No open legs — auto-closed",
                "total_pnl": total_pnl,
            })
            continue

        # Refresh live leg delta from scan_context option_rows before TESTED_SIDE evaluation
        sc_rows = list((scan_context or {}).get("option_rows") or [])
        if sc_rows:
            for _leg in legs:
                _l_stk = float(_leg.get("strike") or 0.0)
                _l_opt = str(_leg.get("option_type") or "").upper().strip()
                _l_exp = str(_leg.get("expiry") or expiry or "").strip()
                _l_side = str(_leg.get("side") or "SELL").upper().strip()
                for _row in sc_rows:
                    _r_exp = str(_row.get("expiry") or "").strip()
                    if _l_exp and _r_exp and _r_exp != _l_exp:
                        continue
                    if abs(float(_row.get("strike") or 0.0) - _l_stk) < 0.01 and str(_row.get("option_type") or "").upper().strip() == _l_opt:
                        _raw_d = _row.get("delta")
                        if _raw_d is not None:
                            try:
                                _d_val = float(_raw_d)
                                _leg["delta"] = -_d_val if _l_side == "SELL" else _d_val
                            except (TypeError, ValueError):
                                pass
                        break

        # ── Decision Matrix Exit Priority Evaluation ─────────────────
        from config.decision_matrix_loader import get_decision_matrix_mode, load_decision_matrix
        from src.engine.exit_evaluator import evaluate_exit_priority, order_legs_for_exit

        from config.runtime_config import get_total_capital
        matrix_mode = get_decision_matrix_mode(symbol)
        dte = _dte_from_expiry(expiry)
        curr_und_val = float((scan_context or {}).get("underlying") or entry_underlying)
        _verdict_str = (
            (intel or {}).get("verdict_label")
            or (scan_context or {}).get("verdict_label")
            or (scan_context or {}).get("verdict")
            or (scan_context or {}).get("regime")
        )
        _verdict_conf = int((intel or {}).get("confidence") or (scan_context or {}).get("engine_confidence") or 0)
        market_state = {
            "symbol": symbol,
            "underlying": curr_und_val,
            "total_pnl": total_pnl,
            "expiry": expiry,
            "days_to_expiry": dte,
            "option_rows": sc_rows,
            "candle_close_15m": (scan_context or {}).get("candle_close_15m"),
            "upcoming_event": (intel or {}).get("upcoming_event") or (scan_context or {}).get("upcoming_event"),
            "verdict": _verdict_str,
            "new_verdict": _verdict_str,
            "confidence": _verdict_conf,
            "new_confidence": _verdict_conf,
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
                leg_exits = _build_real_leg_exits(symbol, expiry, matrix_exit_dec.ordered_legs or legs, scan_context, book)
                exit_reason_str = f"{matrix_exit_dec.exit_reason} ({matrix_exit_dec.details})" if matrix_exit_dec.details else matrix_exit_dec.exit_reason
                close_book(
                    book_id, now_iso, "CLOSED",
                    exit_reason_str,
                    total_pnl,
                    curr_und_val,
                    leg_exits=leg_exits,
                )
                closed_actions.append({
                    "action": "CLOSED",
                    "book_id": book_id,
                    "strategy_type": book.get("strategy_type") or book.get("structure"),
                    "reason": exit_reason_str,
                    "total_pnl": total_pnl,
                    "legs": matrix_exit_dec.ordered_legs or legs,
                })
                continue

        # ── Check legacy exit conditions (only when matrix is NOT in enforce mode) ──
        dte = _dte_from_expiry(expiry)
        now_ist = datetime.now(IST)
        base_sym_u = symbol.upper().split()[0] if symbol else ""
        is_mcx = base_sym_u in ("NATURALGAS", "CRUDEOIL", "GOLD", "SILVER")
        is_weekly_index = base_sym_u in ("NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY", "MIDCPNIFTY")

        if matrix_mode != "enforce":
            # 4a. Profit target
            if net_premium > 0:
                from config.settings import LOT_SIZES
                lot_size = LOT_SIZES.get(symbol, LOT_SIZES.get(base_sym_u, 1))
                total_lots = min((int(leg.get("lots") or 1) for leg in legs), default=1)
                max_profit = net_premium * lot_size * total_lots  # Total premium collected for strategy
                profit_pct = total_pnl / max_profit if max_profit > 0 else 0.0
                if profit_pct >= profit_target_pct:
                    log.info(
                        "[multileg-paper] %s: book %s hit profit target %.0f%% >= %.0f%%",
                        symbol,
                        book_id,
                        profit_pct * 100,
                        profit_target_pct * 100,
                    )
                    curr_und = float((scan_context or {}).get("underlying") or entry_underlying)
                    leg_exits = _build_real_leg_exits(symbol, expiry, legs, scan_context, book)
                    close_book(
                        book_id, now_iso, "CLOSED",
                        f"PROFIT_TARGET ({profit_pct*100:.0f}% of max)",
                        total_pnl,
                        curr_und,
                        leg_exits=leg_exits,
                    )
                    closed_actions.append({
                        "action": "CLOSED",
                        "book_id": book_id,
                        "strategy_type": book.get("strategy_type") or book.get("structure"),
                        "reason": f"Profit target hit: {profit_pct*100:.0f}%",
                        "total_pnl": total_pnl,
                        "legs": legs,
                    })
                    continue

            # 4b. Stop loss
            stop_loss_threshold_rupees = _get_stop_loss_threshold_rupees(book, legs, symbol)
            if total_pnl <= -stop_loss_threshold_rupees:
                log.info(
                    "[multileg-paper] %s: book %s hit stop loss — loss ₹%.1f exceeds cap ₹%.1f",
                    symbol,
                    book_id,
                    abs(total_pnl),
                    stop_loss_threshold_rupees,
                )
                curr_und = float((scan_context or {}).get("underlying") or entry_underlying)
                leg_exits = _build_real_leg_exits(symbol, expiry, legs, scan_context, book)
                close_book(
                    book_id, now_iso, "CLOSED",
                    f"STOP_LOSS (loss ₹{abs(total_pnl):.0f} > cap ₹{stop_loss_threshold_rupees:.0f})",
                    total_pnl,
                    curr_und,
                    leg_exits=leg_exits,
                )
                closed_actions.append({
                    "action": "CLOSED",
                    "book_id": book_id,
                    "strategy_type": book.get("strategy_type") or book.get("structure"),
                    "reason": f"Stop loss hit: ₹{abs(total_pnl):.0f} loss",
                    "total_pnl": total_pnl,
                    "legs": legs,
                })
                continue

            # 4c. Time decay exit (SEBI Dec 7, 2026 schedule-aware)
            is_dec7_plus = now_ist.date() >= date(2026, 12, 7)
            is_expiry_close = False
            if dte == 0:
                if is_mcx:
                    is_expiry_close = (now_ist.hour > 23 or (now_ist.hour == 23 and now_ist.minute >= 25))
                elif is_dec7_plus:
                    # Expiring index stops at 15:30 IST; exit at 15:20 IST ahead of settlement window
                    is_expiry_close = (now_ist.hour > 15 or (now_ist.hour == 15 and now_ist.minute >= 20))
                else:
                    is_expiry_close = (now_ist.hour > 15 or (now_ist.hour == 15 and now_ist.minute >= 15))

            if (time_decay_exit_dte > 0 and dte <= time_decay_exit_dte and dte > 0):
                should_exit_time_decay = True
                exit_reason_str = f"TIME_DECAY (DTE {dte} <= {time_decay_exit_dte})"
            elif (dte == 0 and is_expiry_close):
                should_exit_time_decay = True
                exp_cutoff_lbl = "23:25 IST" if is_mcx else ("15:20 IST" if is_dec7_plus else "15:15 IST")
                exit_reason_str = f"EXPIRY_SQUAREOFF ({exp_cutoff_lbl})"
            elif dte < 0:
                should_exit_time_decay = True
                exit_reason_str = f"EXPIRED (DTE {dte})"
            else:
                should_exit_time_decay = False

            if should_exit_time_decay:
                log.info(
                    "[multileg-paper] %s: book %s time decay exit — DTE %d (time_decay_exit_dte=%d)",
                    symbol,
                    book_id,
                    dte,
                    time_decay_exit_dte,
                )
                curr_und = float((scan_context or {}).get("underlying") or entry_underlying)
                leg_exits = _build_real_leg_exits(symbol, expiry, legs, scan_context, book)
                close_book(
                    book_id, now_iso, "CLOSED",
                    exit_reason_str,
                    total_pnl,
                    curr_und,
                    leg_exits=leg_exits,
                )
                closed_actions.append({
                    "action": "CLOSED",
                    "book_id": book_id,
                    "strategy_type": book.get("strategy_type") or book.get("structure"),
                    "reason": exit_reason_str,
                    "total_pnl": total_pnl,
                    "legs": legs,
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
                curr_und = float((scan_context or {}).get("underlying") or entry_underlying)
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
                        "[multileg-paper] %s: book %s hit structural invalidation — spot %.2f breached level %.2f",
                        symbol, book_id, curr_und, inval_spot,
                    )
                    leg_exits = _build_real_leg_exits(symbol, expiry, legs, scan_context, book)
                    close_book(
                        book_id, now_iso, "CLOSED",
                        f"STRUCTURAL_INVALIDATION (spot {curr_und:.1f} breached level {inval_spot:.1f})",
                        total_pnl,
                        curr_und,
                        leg_exits=leg_exits,
                    )
                    closed_actions.append({
                        "action": "CLOSED",
                        "book_id": book_id,
                        "strategy_type": book.get("strategy_type") or book.get("structure"),
                        "reason": f"Structural invalidation hit: spot {curr_und:.1f} breached {inval_spot:.1f}",
                        "total_pnl": total_pnl,
                        "legs": legs,
                    })
                    continue
            except Exception as _ie:
                log.debug("[multileg-paper] Invalidation check error: %s", _ie)

        # 4e. AI exit advice (full mode only)
        book_closed = False
        if ai_mode == "full":
            try:
                from src.engine.llm_enrichment import get_multileg_exit_advice

                advice = get_multileg_exit_advice(
                    symbol, book, legs, scan_context, intel
                )
                if advice and isinstance(advice, dict):
                    action = (advice.get("action") or "HOLD").upper()
                    reasoning = sanitize_mojibake(advice.get("reasoning", ""))
                    ai_advice_seen = {
                        "book_id": book_id,
                        "action": action,
                        "urgency": advice.get("urgency", "LOW"),
                        "reasoning": reasoning,
                    }

                    if action == "CLOSE":
                        from config.runtime_config import load_runtime_config
                        exit_advisor_enabled = load_runtime_config().get("live_ai_exit_advisor_enabled", True)
                        if exit_advisor_enabled:
                            # 0DTE Safety Guard: For weekly index options on expiry day (DTE 0) before 13:00 IST,
                            # do NOT autonomously close if P&L >= 0 (e.g. early morning time/pin-risk hallucinations).
                            suppressed_0dte = is_weekly_index and dte == 0 and now_ist.hour < 13 and total_pnl >= 0
                            lower_reason = reasoning.lower()
                            is_expiry_reason = any(term in lower_reason for term in (
                                "dte is 0", "dte 0", "0 dte", "0dte", "zero days to", "0 days to",
                                "expiry day", "past 13:00", "past the 13:00", "time decay",
                                "expiry-day", "expiration day", "time exit", "time-exit"
                            ))
                            suppressed_non_expiry = is_weekly_index and dte > 0 and is_expiry_reason

                            if suppressed_0dte:
                                log.info(
                                    "[multileg-paper] %s: book %s — Suppressed premature 0DTE morning AI close (%s IST, PnL=₹%.0f): %s",
                                    symbol, book_id, now_ist.strftime("%H:%M"), total_pnl, reasoning,
                                )
                            elif suppressed_non_expiry:
                                _AI_CLOSE_PENDING_PAPER_BOOKS.pop(book_id, None)
                                log.warning(
                                    "[multileg-paper] %s: book %s — Suppressed false AI expiry/time-decay close on non-expiry day (DTE=%d, expiry=%s): %s",
                                    symbol, book_id, dte, expiry, reasoning,
                                )
                            else:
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
                                        "[multileg-paper] %s: book %s — AI CLOSE rejected by ai_authority gate"
                                        " (PnL=₹%.0f not yet at 30%% profit or 50%% SL ratio): %s",
                                        symbol, book_id, total_pnl, reasoning,
                                    )
                                    _AI_CLOSE_PENDING_PAPER_BOOKS.pop(book_id, None)
                                else:
                                    _AI_CLOSE_EVENT_TIMESTAMPS[:] = [ts for ts in _AI_CLOSE_EVENT_TIMESTAMPS if (now_ts - ts) <= 900]
                                    if len(_AI_CLOSE_EVENT_TIMESTAMPS) >= MAX_AI_CLOSES_PER_15M_WINDOW:
                                        log.warning(
                                            "[multileg-paper] %s: book %s — AI CLOSE throttled by mass-close circuit breaker (%d closes in last 15m >= cap %d): %s",
                                            symbol, book_id, len(_AI_CLOSE_EVENT_TIMESTAMPS), MAX_AI_CLOSES_PER_15M_WINDOW, reasoning,
                                        )
                                    else:
                                        _AI_CLOSE_EVENT_TIMESTAMPS.append(now_ts)
                                        _AI_CLOSE_PENDING_PAPER_BOOKS.pop(book_id, None)
                                        log.info(
                                            "[multileg-paper] %s: book %s — AI executing CLOSE authorized by ai_authority gate"
                                            " (ai_tighten=%s, detail=%s): %s",
                                            symbol, book_id, ai_exit_dec.should_exit, ai_exit_dec.details, reasoning,
                                        )
                                        clean_reason = " ".join(reasoning.split()).strip()
                                        exit_reason_str = f"CLOSED_AI_EXIT ({clean_reason})" if clean_reason else "CLOSED_AI_EXIT"
                                        curr_und = float((scan_context or {}).get("underlying") or entry_underlying)
                                        leg_exits = _build_real_leg_exits(symbol, expiry, legs, scan_context, book)
                                        close_book(
                                            book_id, now_iso, "CLOSED",
                                            exit_reason_str,
                                            total_pnl,
                                            curr_und,
                                            leg_exits=leg_exits,
                                        )
                                        closed_actions.append({
                                            "action": "CLOSED",
                                            "book_id": book_id,
                                            "strategy_type": book.get("strategy_type") or book.get("structure"),
                                            "reason": exit_reason_str,
                                            "total_pnl": total_pnl,
                                            "legs": legs,
                                        })
                                        book_closed = True
                        else:
                            log.info(
                                "[multileg-paper] %s: book %s — AI recommends CLOSE (advisory only; AI Exit Advisor disabled): %s",
                                symbol, book_id, reasoning,
                            )
                    else:
                        _AI_CLOSE_PENDING_PAPER_BOOKS.pop(book_id, None)

                    if not book_closed and action == "ADJUST":
                        adjustment_details = advice.get("adjustment")
                        from config.runtime_config import load_runtime_config
                        exit_advisor_enabled = load_runtime_config().get("live_ai_exit_advisor_enabled", True)
                        if exit_advisor_enabled and adjustment_details and adjustment_count < 3:
                            # Gate ADJUST through AI_TIGHTEN authority check just like CLOSE
                            adj_auth_dec = evaluate_exit_priority(
                                book=book,
                                legs=legs,
                                market_state=market_state,
                                cfg=matrix_cfg,
                                now_ist=now_ist,
                                ai_verdict=advice,
                            )
                            if not (adj_auth_dec.should_exit and adj_auth_dec.exit_reason == "AI_TIGHTEN"):
                                log.info(
                                    "[multileg-paper] %s: book %s — AI ADJUST rejected by ai_authority gate (PnL=₹%.0f): %s",
                                    symbol, book_id, total_pnl, reasoning,
                                )
                            else:
                                close_strike = float(adjustment_details.get("close_strike") or 0.0)
                                close_opt = str(adjustment_details.get("close_option_type") or "").upper().strip()
                                new_strike = float(adjustment_details.get("new_strike") or 0.0)
                                new_opt = str(adjustment_details.get("new_option_type") or close_opt).upper().strip()
                                adj_rationale = str(adjustment_details.get("rationale") or reasoning)

                                target_leg = None
                                for l in legs:
                                    if abs(float(l.get("strike") or 0.0) - close_strike) < 0.01 and str(l.get("option_type") or "").upper().strip() == close_opt:
                                        target_leg = l
                                        break
                                if not target_leg and close_opt:
                                    same_opt_legs = [l for l in legs if str(l.get("option_type") or "").upper().strip() == close_opt]
                                    if len(same_opt_legs) == 1:
                                        target_leg = same_opt_legs[0]

                                roll_valid = bool(target_leg and new_strike > 0 and new_opt in ("CE", "PE"))
                                if roll_valid and target_leg is not None:
                                    target_side = str(target_leg.get("side") or "SELL").upper()
                                    target_stk = float(target_leg.get("strike") or 0.0)
                                    if target_side == "SELL":
                                        if new_opt == "PE":
                                            if new_strike >= target_stk:
                                                log.warning("[multileg-paper] %s: AI roll rejected — Put roll must move further OTM (new strike %.1f >= current %.1f)", symbol, new_strike, target_stk)
                                                roll_valid = False
                                            pe_wings = [float(l.get("strike") or 0.0) for l in legs if str(l.get("option_type") or "").upper().strip() == "PE" and str(l.get("side") or "").upper().strip() == "BUY"]
                                            if roll_valid and pe_wings and new_strike <= max(pe_wings):
                                                log.warning("[multileg-paper] %s: AI roll rejected — Put roll would breach/invert long wing (new strike %.1f <= wing %.1f)", symbol, new_strike, max(pe_wings))
                                                roll_valid = False
                                        elif new_opt == "CE":
                                            if new_strike <= target_stk:
                                                log.warning("[multileg-paper] %s: AI roll rejected — Call roll must move further OTM (new strike %.1f <= current %.1f)", symbol, new_strike, target_stk)
                                                roll_valid = False
                                            ce_wings = [float(l.get("strike") or 0.0) for l in legs if str(l.get("option_type") or "").upper().strip() == "CE" and str(l.get("side") or "").upper().strip() == "BUY"]
                                            if roll_valid and ce_wings and new_strike >= min(ce_wings):
                                                log.warning("[multileg-paper] %s: AI roll rejected — Call roll would breach/invert long wing (new strike %.1f >= wing %.1f)", symbol, new_strike, min(ce_wings))
                                                roll_valid = False

                                if roll_valid and target_leg is not None:
                                    from src.engine.multileg_pnl import _resolve_leg_current_premium
                                    from src.engine.trade_plan import get_option_premium
                                    close_exit_prem = _resolve_leg_current_premium(symbol, target_leg, scan_context, book)
                                    curr_und = float((scan_context or {}).get("underlying") or entry_underlying)
                                    opt_rows = (scan_context or {}).get("option_rows") or []
                                    new_prem = get_option_premium(
                                        symbol=symbol,
                                        expiry=expiry,
                                        strike=new_strike,
                                        option_type=new_opt,
                                        option_rows=opt_rows,
                                        underlying_price=curr_und,
                                    ) or 0.0
                                    if new_prem <= 0:
                                        for row in opt_rows:
                                            r_exp = str(row.get("expiry") or "").strip()
                                            if expiry and r_exp and r_exp != expiry:
                                                continue
                                            if abs(float(row.get("strike") or 0.0) - new_strike) < 0.01 and str(row.get("option_type") or "").upper().strip() == new_opt:
                                                new_prem = float(row.get("ltp") or 0.0)
                                                break

                                    if new_prem > 0:
                                        new_delta_val = 0.20 if new_opt == "CE" else -0.20
                                        for row in opt_rows:
                                            r_exp = str(row.get("expiry") or "").strip()
                                            if expiry and r_exp and r_exp != expiry:
                                                continue
                                            if abs(float(row.get("strike") or 0.0) - new_strike) < 0.01 and str(row.get("option_type") or "").upper().strip() == new_opt:
                                                if row.get("delta") is not None:
                                                    _rd = float(row.get("delta"))
                                                    new_delta_val = -_rd if str(target_leg.get("side") or "SELL").upper() == "SELL" else _rd
                                                break

                                        target_lots = int(target_leg.get("lots") or 1)
                                        from src.models.schema import execute_multi_leg_adjustment
                                        new_leg_dict = {
                                            "book_id": book_id,
                                            "expiry": expiry,
                                            "trade_mode": str(book.get("trade_mode") or "PAPER").upper(),
                                            "side": target_leg.get("side", "SELL"),
                                            "lots": target_lots,
                                            "strike": new_strike,
                                            "option_type": new_opt,
                                            "entry_premium": new_prem,
                                            "current_premium": new_prem,
                                            "exit_premium": 0.0,
                                            "delta": new_delta_val,
                                            "theta": 0.0,
                                            "vega": 0.0,
                                            "iv": 0.0,
                                            "rationale": adj_rationale,
                                            "status": "OPEN",
                                            "closed_at": None,
                                            "exit_reason": None,
                                            "broker_order_id": None,
                                        }
                                        # Recompute updated book net_premium from remaining open legs + new replacement leg
                                        rem_legs = [l for l in legs if l.get("id") != target_leg.get("id")] + [new_leg_dict]
                                        new_net_prem = round(
                                            sum(float(l.get("entry_premium") or 0.0) for l in rem_legs if str(l.get("side") or "SELL").upper() == "SELL")
                                            - sum(float(l.get("entry_premium") or 0.0) for l in rem_legs if str(l.get("side") or "SELL").upper() == "BUY"),
                                            2,
                                        )
                                        roll_ok = execute_multi_leg_adjustment(
                                            book_id=book_id,
                                            close_leg_id=int(target_leg["id"]),
                                            exit_premium=close_exit_prem,
                                            new_leg=new_leg_dict,
                                            new_net_premium=new_net_prem,
                                        )
                                        if roll_ok:
                                            log.info(
                                                "[multileg-paper] %s: book %s — AI executed autonomous ADJUST: rolled %s %.1f @ %.2f -> %s %.1f @ %.2f (adj #%d): %s",
                                                symbol, book_id, close_opt, close_strike, close_exit_prem,
                                                new_opt, new_strike, new_prem, adjustment_count + 1, reasoning,
                                            )
                                            ai_advice_seen["action"] = "ADJUSTED"
                                            legs = rem_legs
                                            net_premium = new_net_prem
                                            adjustment_count += 1
                                        else:
                                            log.warning("[multileg-paper] %s: book %s — AI ADJUST failed DB roll; adjustment_count unchanged", symbol, book_id)
                                    else:
                                        log.warning("[multileg-paper] %s: book %s — AI ADJUST aborted (new strike %.1f %s has no valid premium); adjustment_count unchanged", symbol, book_id, new_strike, new_opt)
                                else:
                                    log.warning("[multileg-paper] %s: book %s — AI ADJUST aborted (invalid/unmatched target leg); adjustment_count unchanged", symbol, book_id)
                        elif not exit_advisor_enabled and adjustment_details and adjustment_count < 3:
                            log.info(
                                "[multileg-paper] %s: book %s — AI recommends ADJUST (advisory only; AI Exit Advisor disabled): %s",
                                symbol, book_id, reasoning,
                            )
                        else:
                            log.info(
                                "[multileg-paper] %s: book %s — ADJUST advisory ignored; max adjustments (%d) reached or no details",
                                symbol, book_id, adjustment_count,
                            )
            except Exception as e:
                log.warning(
                    "[multileg-paper] %s: AI exit advice failed: %s",
                    symbol,
                    e,
                )

        if book_closed:
            continue

        max_profit_rupees = 0.0
        try:
            from config.settings import LOT_SIZES
            _base = symbol.upper().split()[0] if symbol else ""
            _lot = LOT_SIZES.get(symbol, LOT_SIZES.get(_base, 1))
            _lots = min((int(l.get("lots") or 1) for l in legs), default=1)
            max_profit_rupees = net_premium * _lot * _lots
        except Exception:
            pass

        live_books.append({
            "book_id": book_id,
            "strategy_type": strategy_type,
            "legs": legs,
            "net_premium": net_premium,
            "total_pnl": total_pnl,
            "max_profit_rupees": max_profit_rupees,
            "pnl_pct_of_max": (total_pnl / max_profit_rupees) if max_profit_rupees > 0 else 0.0,
            "net_delta": float(book.get("net_delta") or 0.0),
            "net_theta": float(book.get("net_theta") or 0.0),
            "breakeven_lower": float(book.get("breakeven_lower") or 0.0),
            "breakeven_upper": float(book.get("breakeven_upper") or 0.0),
            "profit_target_pct": profit_target_pct,
            "stop_loss_pct": stop_loss_pct,
            "stop_loss_rupees": _get_stop_loss_threshold_rupees(book, legs, symbol),
            "time_decay_exit_dte": time_decay_exit_dte,
            "dte": _dte_from_expiry(expiry),
            "adjustment_count": adjustment_count,
            "opened_at": book.get("opened_at"),
        })

    if closed_actions:
        try:
            from src.engine.trade_audit import audit_session_level_multileg_closes
            audit_session_level_multileg_closes()
        except Exception as _ae:
            log.debug("[multileg-paper] Session audit check failed: %s", _ae)

        return {
            "action": "MONITORED",
            "decision_stage": "BOOK_MONITOR",
            "closed": closed_actions,
            "live_books": live_books,
            "ai_exit_advice": ai_advice_seen,
            "open_books_remaining": len(open_books) - len(
                [a for a in closed_actions if a.get("action") == "CLOSED"]
            ),
        }

    # No exits triggered — report status
    log.debug(
        "[multileg-paper] %s: %d open book(s) — all within thresholds",
        symbol,
        len(open_books),
    )
    return {
        "action": "HOLD",
        "decision_stage": "BOOK_MONITOR",
        "open_books": len(open_books),
        "live_books": live_books,
        "ai_exit_advice": ai_advice_seen,
        "reason": "No exit conditions met",
    }


_NEUTRAL_STRUCTURES = ("IRON_CONDOR", "SHORT_STRANGLE", "SHORT_STRADDLE")


def _try_directional_spread_fallback(
    symbol: str,
    scan_context: dict,
    engine_verdict_str: str,
    market_regime_str: str,
    dashboard_lots: int,
    max_book_margin: float,
    max_net_delta: float,
    validate_legs_fn=None,
) -> tuple[str, str, list[dict]] | None:
    """Build a Bull Put Spread (TRENDING_UP) or Bear Call Spread (TRENDING_DOWN)
    when a neutral structure is blocked on hedge cost or the regime gate.

    Authoritative OI engine direction is preserved: no fallback is built if
    the engine verdict opposes the regime direction.
    """
    regime_upper = str(market_regime_str or "").upper().strip()
    if regime_upper == "TRENDING_UP":
        target_strategy, opt_type, cand_dir, action = "BULL_PUT_SPREAD", "PE", "BULLISH", "GO_LONG"
    elif regime_upper == "TRENDING_DOWN":
        target_strategy, opt_type, cand_dir, action = "BEAR_CALL_SPREAD", "CE", "BEARISH", "GO_SHORT"
    else:
        return None

    from src.engine.multileg_validator import _check_engine_direction, validate_multileg_trade
    from src.engine.multileg_strategy import get_candidate_strikes
    from src.engine.execution_parser import parse_llm_execution
    from src.engine.trade_plan import get_option_premium
    from config.multileg_strategies import MIN_WING_WIDTH_PCT, MIN_WING_WIDTH_POINTS

    is_bullish_eng, is_bearish_eng = _check_engine_direction(engine_verdict_str)
    if target_strategy == "BULL_PUT_SPREAD" and is_bearish_eng:
        log.info(
            "[multileg-paper] %s: fallback BULL_PUT_SPREAD skipped — engine verdict '%s' is bearish",
            symbol, engine_verdict_str,
        )
        return None
    if target_strategy == "BEAR_CALL_SPREAD" and is_bullish_eng:
        log.info(
            "[multileg-paper] %s: fallback BEAR_CALL_SPREAD skipped — engine verdict '%s' is bullish",
            symbol, engine_verdict_str,
        )
        return None

    underlying = float((scan_context or {}).get("underlying") or 0.0)
    option_rows = list((scan_context or {}).get("option_rows") or [])
    expiry = (scan_context or {}).get("expiry", "")
    atm_strike = float((scan_context or {}).get("atm_strike") or round(underlying))
    if underlying <= 0 or not option_rows:
        return None

    sym_key = symbol.upper().split()[0] if symbol else "DEFAULT"
    min_width_pts = MIN_WING_WIDTH_POINTS.get(sym_key, MIN_WING_WIDTH_POINTS.get("DEFAULT", 50.0))
    min_width_pct = MIN_WING_WIDTH_PCT.get(sym_key, MIN_WING_WIDTH_PCT.get("DEFAULT", 0.005))
    eff_min_width = max(min_width_pts, underlying * min_width_pct)

    cands = get_candidate_strikes(
        option_rows=option_rows,
        symbol=symbol,
        underlying=underlying,
        atm_strike=atm_strike,
        direction=cand_dir,
        top_k=max(24, len(option_rows)),
    )
    pool = [c for c in (cands.get(opt_type) or []) if c.get("is_otm")]
    if not pool:
        return None

    lots = max(1, int(dashboard_lots or 1))
    for short_c in pool[:6]:
        short_strike = float(short_c["strike"])
        if opt_type == "PE" and short_strike >= underlying:
            continue
        if opt_type == "CE" and short_strike <= underlying:
            continue

        short_prem = get_option_premium(
            symbol=symbol,
            expiry=expiry,
            strike=short_strike,
            option_type=opt_type,
            option_rows=option_rows,
            underlying_price=underlying,
        )
        if short_prem is None or short_prem <= 0:
            continue

        if opt_type == "PE":
            wing_cands = [w for w in pool if float(w["strike"]) <= short_strike - eff_min_width]
        else:
            wing_cands = [w for w in pool if float(w["strike"]) >= short_strike + eff_min_width]
        wing_cands.sort(key=lambda w: abs(float(w["strike"]) - short_strike))

        for wing_c in wing_cands[:6]:
            wing_strike = float(wing_c["strike"])
            buy_prem = get_option_premium(
                symbol=symbol,
                expiry=expiry,
                strike=wing_strike,
                option_type=opt_type,
                option_rows=option_rows,
                underlying_price=underlying,
            )
            if buy_prem is None or buy_prem <= 0 or buy_prem >= short_prem:
                continue

            cand_legs = [
                {
                    "strike": short_strike,
                    "option_type": opt_type,
                    "side": "SELL",
                    "action": "SELL",
                    "premium": float(short_prem),
                    "entry_premium": float(short_prem),
                    "delta": float(short_c.get("delta") or 0.0),
                    "expiry": expiry,
                    "ratio": 1,
                    "lots": lots,
                },
                {
                    "strike": wing_strike,
                    "option_type": opt_type,
                    "side": "BUY",
                    "action": "BUY",
                    "premium": float(buy_prem),
                    "entry_premium": float(buy_prem),
                    "delta": float(wing_c.get("delta") or 0.0),
                    "expiry": expiry,
                    "ratio": 1,
                    "lots": lots,
                },
            ]

            if validate_legs_fn is not None:
                legs_ok, _ = validate_legs_fn(target_strategy, cand_legs, option_rows, underlying, symbol)
                if not legs_ok:
                    continue

            net_credit = round(float(short_prem) - float(buy_prem), 2)
            width = abs(short_strike - wing_strike)
            proposal = parse_llm_execution(
                {
                    "strategy": target_strategy,
                    "action": action,
                    "legs": cand_legs,
                    "net_credit": net_credit,
                    "max_risk": round(max(0.0, width - net_credit), 2),
                },
                underlying=underlying,
            )
            _fb_raw_dte = (scan_context or {}).get("days_to_expiry")
            if _fb_raw_dte is None:
                _fb_raw_dte = (scan_context or {}).get("dte")
            if _fb_raw_dte is not None:
                try:
                    _fb_dte = int(_fb_raw_dte)
                except (TypeError, ValueError):
                    _fb_dte = None
            elif expiry:
                _d_tmp = _dte_from_expiry(expiry)
                _fb_dte = _d_tmp if _d_tmp != 999 else None
            else:
                _fb_dte = None
            val_res = validate_multileg_trade(
                proposal=proposal,
                engine_verdict=engine_verdict_str,
                underlying=underlying,
                max_margin_inr=max_book_margin,
                max_net_delta=max_net_delta,
                symbol=symbol,
                market_regime=regime_upper,
                option_rows=option_rows,
                dte=_fb_dte,
                expiry=expiry,
            )
            if val_res.is_valid:
                log.info(
                    "[multileg-paper] %s: regime fallback switched neutral proposal to %s "
                    "(SELL %.1f / BUY %.1f %s, net_credit=%.2f, regime=%s)",
                    symbol, target_strategy, short_strike, wing_strike, opt_type, net_credit, regime_upper,
                )
                return target_strategy, action, cand_legs

    return None


def _attempt_new_entry(
    symbol: str,
    scan_context: dict,
    digest_id: str,
    intel: dict,
    ai_verdict,
    ai_mode: str,
    now_iso: str,
    open_books: list[dict],
) -> dict | None:
    """Attempt to enter a new multi-leg book."""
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
                log.debug("[multileg-paper] %s: weekly next-expiry condor check failed: %s", symbol, _werr)
        if _is_0dte_cut:
            log.info("[multileg-paper] %s: 0DTE entry cutoff reached — new entries prohibited", symbol)
            return {"action": "BLOCKED_0DTE_CUTOFF", "reason": "0DTE entry cutoff reached — new entries prohibited"}

    # ── Safety Switch: Kill Switch and Trading Paused ───────────────────
    from config.runtime_config import load_runtime_config
    r_cfg = load_runtime_config()
    kill_switch_active = bool(r_cfg.get("kill_switch_active", False))
    if kill_switch_active:
        log.info("[multileg-paper] %s: kill switch active — entry blocked", symbol)
        return {"action": "BLOCKED_KILL_SWITCH", "reason": "Kill switch active"}

    # ── Gate: Max open books per symbol (cap = 5) ─────────────────────
    MAX_OPEN_BOOKS_PER_SYMBOL = 5
    if open_books and len(open_books) >= MAX_OPEN_BOOKS_PER_SYMBOL:
        log.info(
            "[multileg-paper] %s: open books cap reached (%d >= %d) — new entries prohibited",
            symbol,
            len(open_books),
            MAX_OPEN_BOOKS_PER_SYMBOL,
        )
        return {
            "action": "BLOCKED_MAX_BOOKS",
            "decision_stage": "OPEN_BOOKS_CAP",
            "reason": f"Max open books cap reached ({len(open_books)} >= {MAX_OPEN_BOOKS_PER_SYMBOL})",
            "open_books": len(open_books),
        }

    # C10 FIX: Cross-book net-delta cap per symbol (net signed delta across all open books, max ±0.60)
    if open_books:
        total_open_net_delta = abs(sum(float(b.get("net_delta") or 0.0) for b in open_books))
        if total_open_net_delta >= 0.60:
            log.warning(
                "[multileg-paper] %s: cross-book net delta cap reached (%.2f >= 0.60) — new entries prohibited",
                symbol,
                total_open_net_delta,
            )
            return {
                "action": "BLOCKED_DELTA_CAP",
                "decision_stage": "CROSS_BOOK_DELTA_CAP",
                "reason": f"Cross-book net delta cap reached ({total_open_net_delta:.2f} >= 0.60)",
            }

    from config.multileg_strategies import (
        ALLOWED_SYMBOLS,
        CONFLICTING_STRATEGIES,
        MAX_BOOK_MARGIN,
        MAX_SYMBOL_MARGIN,
        MAX_LEGS_PER_BOOK,
        MAX_NET_DELTA,
    )
    from src.models.schema import get_open_books_for_symbol, insert_multileg_trade_atomically

    # ── 5a. LLM verdict ───────────────────────────────────────────────
    from src.engine.llm_enrichment import get_multileg_verdict

    verdict = _weekly_preselected or (ai_verdict if (ai_verdict is not None and getattr(ai_verdict, "strategy_type", None)) else None)
    if verdict is None and isinstance(intel, dict) and intel.get("multileg_verdict"):
        verdict = intel.get("multileg_verdict")

    if verdict is None:
        try:
            verdict = get_multileg_verdict(
                symbol=symbol,
                intel=intel,
                scan_context=scan_context,
                alerts=intel.get("alerts") if isinstance(intel, dict) else None,
                news_data=intel.get("news_data") if isinstance(intel, dict) else None,
                open_books=open_books or get_open_books_for_symbol(symbol, trade_mode="PAPER"),
            )
            if isinstance(intel, dict) and verdict is not None:
                intel["multileg_verdict"] = verdict
        except Exception as e:
            log.error("[multileg-paper] %s: LLM verdict call failed: %s", symbol, e)
            return None

    if verdict is None:
        log.debug("[multileg-paper] %s: LLM returned no verdict", symbol)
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
                log.debug("[multileg-paper] %s: weekly income condor fallback error: %s", symbol, _werr)

    if st_upper in ("NONE", "NO_TRADE", "NO_SIGNAL", "SKIP", "N/A", "") or not getattr(verdict, "legs", None) or has_no_trade_flag:
        reason_msg = "LLM explicitly indicated no trade / data integrity issue" if has_no_trade_flag else f"LLM multileg verdict: {getattr(verdict, 'strategy_type', 'NO_TRADE')}"
        log.info("[multileg-paper] %s: LLM returned no-trade verdict (%s, flag=%s)", symbol, st_upper or "NO_LEGS", has_no_trade_flag)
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
            "[multileg-paper] %s: Effective confidence %d%% (LLM %d%%, Engine %d%%) below floor %d%% — rejecting trade",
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

    # ── Jev Thesis Verification Gate (verify_thesis_claims) ───────────
    # Prevents hallucinations from opening paper trades by verifying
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
                    "[multileg-paper] %s: Jev System-1 flagged thesis contradiction (conf=%.2f): '%s' vs facts '%s'",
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
            log.debug("[multileg-paper] %s: Thesis verification skipped due to error: %s", symbol, v_err)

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
            "[multileg-paper] %s: multileg_strategy module not available — "
            "inserting without engine validation",
            symbol,
        )
        # Fall back to basic validation only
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
    # Convert Pydantic legs to mutable dicts and apply dashboard paper lot sizing.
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
                "[multileg-paper] %s: Authoritative premium for %s %s resolved from option chain api = %.2f",
                symbol, leg_strike, leg_opt, live_prem
            )
        else:
            msg = f"DATA_INTEGRITY_FAILURE: Unable to resolve valid authoritative market premium for leg [{leg_strike} {leg_opt}]."
            log.error("[multileg-paper] %s: %s", symbol, msg)
            return {
                "action": "REJECTED",
                "reason": msg,
                "strategy_type": strategy_type,
                "confidence": getattr(verdict, "confidence", 0),
                "thesis": getattr(verdict, "thesis", ""),
            }

    dashboard_lots = 1
    try:
        from src.engine.capital_allocator import calculate_trade_lots
        sizing_premium = max((float(l.get("premium") or 0) for l in legs), default=0.0)
        dashboard_lots = calculate_trade_lots(
            symbol,
            sizing_premium,
            side="SELL",
            is_paper=True,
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
            # Preserve multi-leg relative ratios (e.g. 1:2 ratio spread or asymmetric structures)
            orig_ratio = max(1, int(leg.get("lots") or 1) // max(1, min_lot))
            leg["ratio"] = orig_ratio
            leg["lots"] = dashboard_lots * orig_ratio
    except Exception as exc:
        log.error("[multileg-paper] %s: lot sizing failed — rejecting entry: %s", symbol, exc)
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
        "GO_LONG" if ("BULL" in strategy_type or strategy_type == "JADE_LIZARD") else "GO_SHORT" if "BEAR" in strategy_type else "NEUTRAL"
    )
    fallback_used = False

    if validate_legs is not None:
        underlying = float((scan_context or {}).get("underlying") or 0.0)
        option_rows = list((scan_context or {}).get("option_rows") or [])

        is_valid, validation_msg = validate_legs(
            strategy_type, legs, option_rows, underlying, symbol
        )
        if not is_valid:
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
            if not fallback_used:
                log.info(
                    "[multileg-paper] %s: legs validation failed — %s",
                    symbol,
                    validation_msg,
                )
                return {
                    "action": "REJECTED",
                    "decision_stage": "LEG_VALIDATION",
                    "strategy_type": strategy_type,
                    "confidence": getattr(verdict, "confidence", 0),
                    "thesis": getattr(verdict, "thesis", ""),
                    "ai_model_name": getattr(verdict, "model_name", None),
                    "reason": f"Legs validation: {validation_msg}",
                }

    # ── Strict Multi-Leg Proposal Validation (validate_multileg_trade) ─
    try:
        from src.engine.execution_parser import parse_llm_execution
        from src.engine.multileg_validator import validate_multileg_trade
        _pre_sell = sum(
            float(l.get("entry_premium") or l.get("premium") or 0.0) * max(1, int(l.get("ratio") or 1))
            for l in legs if str(l.get("side") or "SELL").upper() == "SELL"
        )
        _pre_buy = sum(
            float(l.get("entry_premium") or l.get("premium") or 0.0) * max(1, int(l.get("ratio") or 1))
            for l in legs if str(l.get("side") or "SELL").upper() == "BUY"
        )
        _pre_net_credit = round(_pre_sell - _pre_buy, 2)
        _pre_max_risk = 0.0
        if compute_book_risk_profile is not None:
            try:
                _pre_rp = compute_book_risk_profile(strategy_type, legs, _pre_net_credit, underlying)
                _pre_max_risk = float(_pre_rp.get("max_loss") or 0.0)
            except Exception:
                _pre_max_risk = 0.0
        _proposal_legs = [
            {**l, **({"expiry": expiry} if expiry and not l.get("expiry") else {})}
            for l in legs
        ]
        raw_proposal = {
            "strategy": strategy_type,
            "action": proposal_action,
            "legs": _proposal_legs,
            "net_credit": _pre_net_credit,
            "max_risk": _pre_max_risk,
            "max_loss": _pre_max_risk,
        }
        _raw_dte = (scan_context or {}).get("days_to_expiry")
        if _raw_dte is None:
            _raw_dte = (scan_context or {}).get("dte")
        if _raw_dte is not None:
            try:
                _dte_val = int(_raw_dte)
            except (TypeError, ValueError):
                _dte_val = None
        elif expiry:
            _d_tmp = _dte_from_expiry(expiry)
            _dte_val = _d_tmp if _d_tmp != 999 else None
        else:
            _dte_val = None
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
            dte=_dte_val,
            expiry=expiry,
        )
        if not val_res.is_valid and not fallback_used:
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
        if not val_res.is_valid:
            log.info("[multileg-paper] %s: validate_multileg_trade rejected entry: %s", symbol, val_res.rejection_reason)
            return {
                "action": "REJECTED",
                "decision_stage": "MULTILEG_VALIDATOR",
                "strategy_type": strategy_type,
                "confidence": getattr(verdict, "confidence", 0),
                "thesis": getattr(verdict, "thesis", ""),
                "ai_model_name": getattr(verdict, "model_name", None),
                "reason": f"Multileg proposal validation failed: {val_res.rejection_reason}",
            }
    except Exception as e:
        # C13 FIX: Fail closed on validator exception
        log.error("[multileg-paper] %s: validate_multileg_trade crashed: %s", symbol, e)
        return {
            "action": "REJECTED",
            "decision_stage": "MULTILEG_VALIDATOR_ERROR",
            "strategy_type": strategy_type,
            "reason": f"Validator execution error: {e} (fail-closed guard)",
        }

    # ── Strict Binary Pre-Flight Validation for All Entry Legs (Flaw #5) ──
    from src.engine.data_validator import validate_trade_leg_data
    underlying = float((scan_context or {}).get("underlying") or 0.0)
    oc_data_payload = {"symbol": symbol, "strikes": list((scan_context or {}).get("option_rows") or [])}
    is_binary_valid, binary_issues = validate_trade_leg_data(legs, oc_data_payload, underlying, symbol=symbol)
    if not is_binary_valid:
        log.warning(
            "[multileg-paper] %s: atomic leg data validation failed — %s",
            symbol,
            binary_issues,
        )
        return {
            "action": "REJECTED",
            "decision_stage": "LEG_DATA_INTEGRITY",
            "strategy_type": strategy_type,
            "confidence": getattr(verdict, "confidence", 0),
            "thesis": getattr(verdict, "thesis", ""),
            "ai_model_name": getattr(verdict, "model_name", None),
            "reason": f"Leg data integrity rejected: {', '.join(binary_issues)}",
        }

    # ── 5c. Compute Greeks and risk profile ────────────────────────────
    expiry = (scan_context or {}).get("expiry", "")
    underlying = float((scan_context or {}).get("underlying") or 0.0)
    option_rows = list((scan_context or {}).get("option_rows") or [])

    # Calculate net_premium from legs (ratio-weighted) to protect against LLM returning 0.0
    sell_prem_sum = sum(
        float(l.get("entry_premium") or l.get("premium") or 0.0) * max(1, int(l.get("ratio") or 1))
        for l in legs if (l.get("side") or "SELL").upper() == "SELL"
    )
    buy_prem_sum = sum(
        float(l.get("entry_premium") or l.get("premium") or 0.0) * max(1, int(l.get("ratio") or 1))
        for l in legs if (l.get("side") or "SELL").upper() == "BUY"
    )
    calc_net_prem = round(sell_prem_sum - buy_prem_sum, 2)
    net_premium = calc_net_prem if calc_net_prem > 0 else (verdict.net_premium or 0.0)

    book_greeks = {}
    risk_profile = {}
    combined_margin = 0.0

    if compute_book_greeks is not None:
        try:
            book_greeks = compute_book_greeks(
                legs, option_rows, underlying, expiry
            ) or {}
        except Exception as e:
            log.warning("[multileg-paper] %s: Greeks computation failed: %s", symbol, e)

    sl_pct_verdict = float(getattr(verdict, "stop_loss_pct", 1.5) or 1.5)
    if compute_book_risk_profile is not None:
        try:
            risk_profile = compute_book_risk_profile(
                strategy_type, legs, net_premium, underlying, stop_loss_pct=sl_pct_verdict
            ) or {}
        except Exception as e:
            log.warning(
                "[multileg-paper] %s: Risk profile computation failed: %s",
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
                "[multileg-paper] %s: Margin computation failed — failing closed: %s", symbol, e
            )
            return {
                "action": "REJECTED",
                "decision_stage": "RISK_GATE_MARGIN",
                "strategy_type": strategy_type,
                "reason": f"Margin computation failed (fail-closed): {e}",
            }
        if combined_margin <= 0 and any((l.get("side") or "SELL").upper() == "SELL" for l in legs):
            log.error(
                "[multileg-paper] %s: Margin computation returned invalid non-positive value %.2f — failing closed",
                symbol,
                combined_margin,
            )
            return {
                "action": "REJECTED",
                "decision_stage": "RISK_GATE_MARGIN",
                "strategy_type": strategy_type,
                "reason": "Margin computation returned invalid zero/negative margin for short options book",
            }

    # ── 5d. Book conflict check (Paper-Live Synchronization) ───────────
    if check_book_conflicts is not None:
        try:
            from src.models.schema import get_open_books_for_symbol
            live_books = [b for m in ("LIVE", "SHADOW") for b in get_open_books_for_symbol(symbol, trade_mode=m)]
            prior_live_books = [
                b for b in live_books
                if b.get("status") == "OPEN" and str(b.get("digest_id") or "") != str(digest_id or "")
            ]
            paper_books = open_books or get_open_books_for_symbol(symbol, trade_mode="PAPER")
            books_to_check = paper_books + prior_live_books
            has_conflict, conflict_msg = check_book_conflicts(
                symbol, strategy_type, books_to_check
            )
            if has_conflict:
                log.info(
                    "[multileg-paper] %s: book conflict (synced with live/paper) — %s",
                    symbol,
                    conflict_msg,
                )
                return {
                    "action": "CONFLICT",
                    "decision_stage": "BOOK_CONFLICT",
                    "strategy_type": strategy_type,
                    "confidence": getattr(verdict, "confidence", 0),
                    "thesis": getattr(verdict, "thesis", ""),
                    "ai_model_name": getattr(verdict, "model_name", None),
                    "reason": conflict_msg,
                }
        except Exception as e:
            log.warning(
                "[multileg-paper] %s: Conflict check failed: %s", symbol, e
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
                "[multileg-paper] %s: Entry quality scoring failed: %s",
                symbol,
                e,
            )

    # ── 5f. Margin cap check (book-level and combined open symbol margin) ──
    open_books_symbol = open_books or get_open_books_for_symbol(symbol, trade_mode="PAPER")
    existing_symbol_margin = sum(float(b.get("margin_req") or 0.0) for b in open_books_symbol if b.get("status") == "OPEN")
    total_margin_symbol = existing_symbol_margin + combined_margin

    if combined_margin > MAX_BOOK_MARGIN or total_margin_symbol > MAX_SYMBOL_MARGIN:
        cap_val = MAX_BOOK_MARGIN if combined_margin > MAX_BOOK_MARGIN else MAX_SYMBOL_MARGIN
        exceeded_val = combined_margin if combined_margin > MAX_BOOK_MARGIN else total_margin_symbol
        log.info(
            "[multileg-paper] %s: margin ₹%.0f exceeds cap ₹%.0f (existing: ₹%.0f)",
            symbol,
            exceeded_val,
            cap_val,
            existing_symbol_margin,
        )
        return {
            "action": "REJECTED",
            "decision_stage": "RISK_GATE_MARGIN",
            "strategy_type": strategy_type,
            "legs": legs,
            "net_premium": net_premium,
            "confidence": verdict.confidence,
            "entry_quality": entry_quality,
            "quality_reasons": quality_reasons,
            "book_greeks": book_greeks,
            "risk_profile": risk_profile,
            "margin": combined_margin,
            "total_symbol_margin": total_margin_symbol,
            "margin_cap": cap_val,
            "thesis": getattr(verdict, "thesis", ""),
            "ai_model_name": getattr(verdict, "model_name", None),
            "reason": f"Combined symbol margin ₹{total_margin_symbol:,.0f} exceeds cap ₹{cap_val:,.0f}",
        }

    # ── 5g. Net delta cap check ───────────────────────────────────────
    if "net_delta" not in book_greeks or book_greeks.get("net_delta") is None:
        log.error("[multileg-paper] %s: Verified Greeks net_delta missing — failing closed", symbol)
        return {
            "action": "REJECTED",
            "decision_stage": "RISK_GATE_DELTA",
            "strategy_type": strategy_type,
            "reason": "Verified Greeks calculation unavailable — cannot validate net delta cap",
        }
    net_delta = float(book_greeks["net_delta"])
    if abs(net_delta) > MAX_NET_DELTA:
        log.info(
            "[multileg-paper] %s: net delta %.2f exceeds cap %.2f",
            symbol,
            net_delta,
            MAX_NET_DELTA,
        )
        return {
            "action": "REJECTED",
            "decision_stage": "RISK_GATE_DELTA",
            "strategy_type": strategy_type,
            "legs": legs,
            "net_premium": net_premium,
            "confidence": verdict.confidence,
            "entry_quality": entry_quality,
            "quality_reasons": quality_reasons,
            "book_greeks": book_greeks,
            "risk_profile": risk_profile,
            "margin": combined_margin,
            "net_delta": net_delta,
            "delta_cap": MAX_NET_DELTA,
            "thesis": getattr(verdict, "thesis", ""),
            "ai_model_name": getattr(verdict, "model_name", None),
            "reason": f"Net delta {net_delta:.2f} exceeds cap {MAX_NET_DELTA}",
        }

    # ── 5g2. Entry quality score gate ──────────────────────────────────
    MIN_MULTILEG_ENTRY_QUALITY = 25
    if entry_quality < MIN_MULTILEG_ENTRY_QUALITY:
        log.info(
            "[multileg-paper] %s: entry quality %d/100 below minimum %d — rejecting trade (%s)",
            symbol, entry_quality, MIN_MULTILEG_ENTRY_QUALITY, "; ".join(quality_reasons)
        )
        return {
            "action": "REJECTED",
            "decision_stage": "ENTRY_QUALITY_GATE",
            "strategy_type": strategy_type,
            "legs": legs,
            "net_premium": net_premium,
            "confidence": verdict.confidence,
            "entry_quality": entry_quality,
            "quality_reasons": quality_reasons,
            "book_greeks": book_greeks,
            "risk_profile": risk_profile,
            "margin": combined_margin,
            "net_delta": net_delta,
            "reason": f"Entry quality score {entry_quality}/100 below threshold {MIN_MULTILEG_ENTRY_QUALITY} ({'; '.join(quality_reasons)})",
            "thesis": getattr(verdict, "thesis", ""),
            "ai_model_name": getattr(verdict, "model_name", None),
        }

    # ── 5h. Log verdict summary ────────────────────────────────────────
    log.info(
        "[multileg-paper] %s: %s with %d legs, net premium ₹%.1f, "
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
            "[multileg-paper]   leg %d: SELL %s %s @ ₹%.1f (delta=%.2f, lots=%s)",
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
            "[multileg-paper] %s: advisory mode — logging verdict only, no trade",
            symbol,
        )
        return {
            "action": "ADVISORY",
            "decision_stage": "AI_MODE_ADVISORY",
            "strategy_type": strategy_type,
            "legs_count": len(legs),
            "legs": legs,
            "net_premium": net_premium,
            "confidence": verdict.confidence,
            "entry_quality": entry_quality,
            "quality_reasons": quality_reasons,
            "book_greeks": book_greeks,
            "risk_profile": risk_profile,
            "margin": combined_margin,
            "entry_rationale": getattr(verdict, "entry_rationale", ""),
            "thesis": getattr(verdict, "thesis", ""),
            "exit_plan": {
                "profit_target_pct": verdict.profit_target_pct,
                "stop_loss_pct": verdict.stop_loss_pct,
                "time_decay_exit_dte": verdict.time_decay_exit_dte,
            },
            "adjustment_plan": getattr(verdict, "adjustment_plan", ""),
            "ai_model_name": getattr(verdict, "model_name", None),
            "reason": "Advisory mode — no trade inserted",
        }

    # ── 5j. Full mode — insert trade atomically ───────────────────────
    book_id = f"ML-{symbol[:3]}-{uuid.uuid4().hex[:8]}"
    trade_id = int(uuid.uuid4().int % 999999999)  # Fallback; DB generates real ID

    if fallback_used:
        entry_reason = f"{strategy_type} (regime fallback from {getattr(verdict, 'strategy_type', 'NEUTRAL')}; net prem ₹{net_premium:.2f})"
    else:
        entry_reason = (
            getattr(verdict, "entry_rationale", None)
            or getattr(verdict, "thesis", None)
            or f"{strategy_type} setup for {symbol} ({len(legs)} legs, net prem ₹{net_premium:.2f})"
        )
    if getattr(verdict, "structural_invalidation_spot", None):
        entry_reason = f"{entry_reason} | Invalidation: Spot {verdict.structural_invalidation_spot}"
    if not entry_reason:
        leg_rats = [l.get("rationale") for l in legs if l.get("rationale")]
        entry_reason = "; ".join(leg_rats) if leg_rats else f"{strategy_type} entry"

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
        "trade_ref": 0,  # Will be set by DB if needed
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
        "trade_mode": "PAPER",
        "structural_invalidation_spot": None if fallback_used else (float(getattr(verdict, "structural_invalidation_spot", 0.0) or 0.0) or None),
        "initial_sl_underlying": underlying,
        "config_version": _resolve_matrix_config_version(),
    }

    per_leg_greeks = book_greeks.get("per_leg_greeks") or []
    leg_dicts = []
    for leg in legs:
        l_strike = float(leg.get("strike") or 0.0)
        l_opt = str(leg.get("option_type") or "").upper().strip()
        matched_greek = next(
            (g for g in per_leg_greeks if abs(float(g.get("strike") or 0.0) - l_strike) < 0.01 and str(g.get("type") or "").upper().strip() == l_opt),
            {}
        )
        leg_dicts.append({
            "trade_id": 0,  # Set by insert_multileg_trade_atomically
            "side": leg.get("side", "SELL"),
            "lots": int(leg.get("lots") or 1),
            "strike": l_strike,
            "option_type": l_opt,
            "entry_premium": float(leg.get("entry_premium") or leg.get("premium") or 0.0),
            "exit_premium": 0.0,
            "delta": float(matched_greek.get("delta") or leg.get("delta") or 0.0),
            "theta": float(matched_greek.get("theta") or 0.0),
            "vega": float(matched_greek.get("vega") or 0.0),
            "iv": float(leg.get("iv") or 0.0),
            "rationale": leg.get("rationale", ""),
            "status": "OPEN",
            "closed_at": None,
            "exit_reason": None,
            "broker_order_id": None,
            "trade_mode": "PAPER",
        })

    try:
        inserted_id = insert_multileg_trade_atomically(trade_dict, leg_dicts)
        if inserted_id:
            log.info(
                "[multileg-paper] %s: inserted book %s (trade_id=%d) — %s, %d legs, net premium ₹%.1f",
                symbol,
                book_id,
                inserted_id,
                strategy_type,
                len(leg_dicts),
                net_premium,
            )
            return {
                "action": "ENTERED",
                "decision_stage": "EXECUTED",
                "trade_id": inserted_id,
                "book_id": book_id,
                "strategy_type": strategy_type,
                "legs_count": len(leg_dicts),
                "legs": leg_dicts,
                "net_premium": net_premium,
                "confidence": effective_confidence,
                "entry_quality": entry_quality,
                "quality_reasons": quality_reasons,
                "book_greeks": book_greeks,
                "risk_profile": risk_profile,
                "margin": combined_margin,
                "entry_rationale": entry_reason,
                "thesis": verdict.thesis,
                "exit_plan": {
                    "profit_target_pct": verdict.profit_target_pct,
                    "stop_loss_pct": verdict.stop_loss_pct,
                    "time_decay_exit_dte": verdict.time_decay_exit_dte,
                },
                "adjustment_plan": getattr(verdict, "adjustment_plan", ""),
                "ai_model_name": verdict.model_name,
            }
        else:
            log.error(
                "[multileg-paper] %s: insert_multileg_trade_atomically returned 0",
                symbol,
            )
            return None
    except Exception as e:
        log.error(
            "[multileg-paper] %s: Failed to insert trade: %s", symbol, e, exc_info=True
        )
        return None


def _calc_multileg_pnl(book: dict, legs: list[dict], scan_context: dict | None = None) -> float:
    """Calculate total PnL for a multi-leg options book.

    For short options (SELL): PnL = (entry_premium - current_premium) * lots * lot_size
    summed across all open legs + realized PnL of previously closed legs in this book.
    """
    from src.engine.multileg_pnl import calc_leg_pnl, _resolve_leg_current_premium
    from src.models.schema import get_read_conn, update_multi_leg_trade_pnl
    from config.settings import LOT_SIZES

    sc = scan_context or book.get("scan_context") or {}
    symbol = book.get("symbol", "")
    base_sym = symbol.upper().split()[0] if symbol else ""
    lot_size = LOT_SIZES.get(symbol, LOT_SIZES.get(base_sym, 1))
    underlying = float((sc or {}).get("underlying") or book.get("entry_underlying") or 0.0)

    total_pnl = 0.0
    for leg in legs:
        strike = float(leg.get("strike") or 0.0)
        option_type = (leg.get("option_type") or "").upper()
        entry_premium = float(leg.get("entry_premium") or leg.get("premium") or 0.0)
        lots = int(leg.get("lots") or 1)
        side = (leg.get("side") or "SELL").upper()

        current_premium = _resolve_leg_current_premium(symbol, leg, sc, book)
        leg["current_premium"] = current_premium

        # Persist MTM to DB so digest reads (via get_open_books_for_symbol)
        # can show live current_premium for open legs. Only when this leg came
        # from DB (has an id) — synthetic in-memory legs have no row to update.
        leg_id = leg.get("id")
        if leg_id:
            try:
                from src.models.schema import update_multi_leg_leg_current_premium
                update_multi_leg_leg_current_premium(int(leg_id), float(current_premium))
            except Exception as e:
                log.debug("[multileg-paper] %s: MTM persist failed for leg %s: %s", symbol, leg_id, e)

        from src.engine.accounting import calculate_leg_pnl
        total_pnl += calculate_leg_pnl(
            entry_premium=entry_premium,
            current_or_exit_premium=current_premium,
            side=side,
            lots=lots,
            lot_size=lot_size,
        )

    # Include realized PnL of any closed/rolled legs for this book
    trade_id = book.get("id")
    if trade_id:
        try:
            with get_read_conn() as conn:
                closed_legs = conn.execute(
                    "SELECT * FROM multi_leg_legs WHERE trade_id=? AND status='CLOSED'",
                    (trade_id,)
                ).fetchall()
                for cl in closed_legs:
                    cl_side = (cl["side"] or "SELL").upper()
                    cl_entry = float(cl["entry_premium"] or 0.0)
                    cl_exit = float(cl["exit_premium"] or 0.0)
                    cl_lots = int(cl["lots"] or 1)
                    cl_pnl = calculate_leg_pnl(
                        entry_premium=cl_entry,
                        current_or_exit_premium=cl_exit,
                        side=cl_side,
                        lots=cl_lots,
                        lot_size=lot_size,
                    )
                    total_pnl += cl_pnl
        except Exception as e:
            log.debug("[multileg-paper] %s: Error reading closed legs for trade %s: %s", symbol, trade_id, e)

    # Persist live book MTM PnL to multi_leg_trades
    book_id = book.get("book_id")
    if book_id:
        try:
            update_multi_leg_trade_pnl(book_id, round(total_pnl, 2))
        except Exception:
            pass

    return total_pnl


def _build_real_leg_exits(
    symbol: str,
    expiry: str,
    legs: list[dict],
    scan_context: dict | None = None,
    book: dict | None = None,
) -> list[dict]:
    """Build leg exits from real prices only.

    C1 FIX - Preference order:
    1) Live decision price: leg["current_premium"] resolved during this scan cycle
       (exact price that drove the exit decision)
    2) Fresh live option chain from scan_context or get_option_premium (max 15m DB staleness)
    3) Fresh DB snapshot (max 15 min old)
    4) Delta-approximation fallback from underlying move with correct sign (C3 FIX)
    5) Entry premium fallback

    If no valid price is available, that leg is skipped instead of inventing
    a synthetic exit premium.
    """
    from src.models.schema import get_latest_option_snapshot
    from src.engine.trade_plan import is_valid_option_premium, get_option_premium

    sc = scan_context or (book.get("scan_context") if book else None) or {}
    option_rows = list((sc or {}).get("option_rows") or [])
    current_underlying = float((sc or {}).get("underlying") or (book.get("entry_underlying") if book else 0.0) or 0.0)
    leg_exits: list[dict] = []

    def _safe_quote_exit(base_prem: float, leg_side: str, q_bid: float, q_ask: float, slip: float) -> float:
        """Filter illiquid bid/ask outlier quotes to prevent artificial execution fills."""
        if leg_side == "SELL":
            # Buy back short leg: only accept ask if within 25% or 1 pt of LTP
            ask_ceiling = max(base_prem * 1.25, base_prem + 1.0)
            if 0 < q_ask <= ask_ceiling:
                return q_ask
            return round(base_prem + slip, 2)
        else:
            # Sell long leg: only accept bid if within 25% or 1 pt of LTP
            bid_floor = min(base_prem * 0.75, max(0.05, base_prem - 1.0))
            if q_bid >= bid_floor and q_bid > 0:
                return q_bid
            return max(0.05, round(base_prem - slip, 2))

    for leg in legs:
        leg_id = leg.get("id")
        if not leg_id:
            continue
        leg_strike = float(leg.get("strike") or 0.0)
        leg_opt = str(leg.get("option_type", "CE")).upper()
        side = str(leg.get("side") or "SELL").upper()
        entry_prem = float(leg.get("entry_premium") or 0.0)
        curr_prem = float(leg.get("current_premium") or 0.0)

        # Check in-memory option rows for bid/ask depth (expiry-aware when row specifies expiry)
        leg_exp = str(leg.get("expiry") or expiry or "").strip()
        matching_row = next(
            (
                r for r in option_rows
                if not (leg_exp and str(r.get("expiry") or "").strip() and str(r.get("expiry") or "").strip() != leg_exp)
                and abs(float(r.get("strike") or 0.0) - leg_strike) < 0.01
                and str(r.get("option_type") or "").upper() == leg_opt
            ),
            None,
        )
        row_bid = float((matching_row or {}).get("bid") or (matching_row or {}).get("best_bid") or 0.0)
        row_ask = float((matching_row or {}).get("ask") or (matching_row or {}).get("best_ask") or 0.0)

        # C1 FIX: Priority #1: Live decision price from this cycle
        if curr_prem > 0 and (current_underlying <= 0 or is_valid_option_premium(leg_strike, leg_opt, curr_prem, current_underlying)):
            slippage = max(0.05, round(curr_prem * 0.005, 2))
            exit_premium = _safe_quote_exit(curr_prem, side, row_bid, row_ask, slippage)

        # Priority #2: Fresh option premium lookup (checks live rows + max 15m DB snapshots)
        else:
            fresh_prem = get_option_premium(
                symbol=symbol,
                expiry=expiry,
                strike=leg_strike,
                option_type=leg_opt,
                option_rows=option_rows,
                underlying_price=current_underlying,
            )
            if fresh_prem is not None and fresh_prem > 0:
                slippage = max(0.05, round(fresh_prem * 0.005, 2))
                exit_premium = _safe_quote_exit(fresh_prem, side, row_bid, row_ask, slippage)

            # Priority #3: Fresh DB snapshot (guarded by max_age_minutes=15)
            else:
                snap = get_latest_option_snapshot(symbol, expiry, leg_strike, leg_opt, max_age_minutes=15)
                snap_ltp = float(snap.get("ltp") or 0.0) if snap else 0.0
                if snap_ltp > 0 and (current_underlying <= 0 or is_valid_option_premium(leg_strike, leg_opt, snap_ltp, current_underlying)):
                    snap_bid = float(snap.get("bid") or 0.0) if snap else 0.0
                    snap_ask = float(snap.get("ask") or 0.0) if snap else 0.0
                    slippage = max(0.05, round(snap_ltp * 0.005, 2))
                    exit_premium = _safe_quote_exit(snap_ltp, side, snap_bid, snap_ask, slippage)

                # Priority #4: Delta-approximation fallback with C3 FIX sign
                elif current_underlying > 0 and book and book.get("entry_underlying"):
                    entry_und = float(book.get("entry_underlying") or current_underlying)
                    und_move = current_underlying - entry_und
                    raw_d = leg.get("delta")
                    delta = float(raw_d) if raw_d is not None else 0.25
                    # C3 FIX: CE moves with spot, PE moves inversely
                    delta_sign = abs(delta) if leg_opt == "CE" else -abs(delta)
                    est = max(0.05, round(entry_prem + delta_sign * und_move, 2))
                    slippage = max(0.05, round(est * 0.005, 2))
                    if side == "SELL":
                        exit_premium = round(est + slippage, 2)
                    else:
                        exit_premium = max(0.05, round(est - slippage, 2))

                # Priority #5: Last resort entry premium fallback
                elif entry_prem > 0:
                    exit_premium = entry_prem
                else:
                    continue

        leg_exits.append({"id": leg_id, "exit_premium": exit_premium})
    return leg_exits
