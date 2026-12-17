"""Gated exit evaluation and fill-verified short-first execution for manual books."""

from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict
from datetime import datetime, timezone
from uuid import uuid4

from config.decision_matrix_loader import get_decision_matrix_mode, load_decision_matrix
from config.runtime_config import load_runtime_config
from config.settings import IST
from src.engine.broker_gate import authorize_broker_execution
from src.engine.direct_kite_books import (
    BookSafetyError, account_id, broker_positions, check_inventory, check_working_orders,
    evaluate_book, get_book, leg_pnl, list_books,
)
from src.engine.exit_evaluator import order_legs_for_exit
from src.models.schema import get_conn

log = logging.getLogger(__name__)
_SPOT_KEYS = {"NIFTY": "NSE:NIFTY 50", "BANKNIFTY": "NSE:NIFTY BANK", "SENSEX": "BSE:SENSEX"}


def book_execution_enabled(book: dict, config: dict) -> bool:
    approval = book.get("live_approved_at")
    approved_today = bool(
        approval and datetime.fromisoformat(approval).astimezone(IST).date() == datetime.now(IST).date()
    )
    return (
        config.get("manage_direct_kite_positions") is True
        and config.get("direct_kite_books_live_enabled") is True
        and config.get("live_shadow_mode") is False
        and config.get("live_broker_disabled") is False
        and config.get("trading_paused") is False
        and book["auto_exit"] == 1
        and approved_today
        and get_decision_matrix_mode(book["symbol"]) == "enforce"
    )


def _authorized(book: dict) -> None:
    if not book_execution_enabled(book, load_runtime_config()):
        raise BookSafetyError("Direct Kite book execution is disabled")
    auth = authorize_broker_execution(
        book["symbol"], operation="EXIT", scan_context={"expiry": book["expiry"]},
        require_kill_switch_read=True,
    )
    if not auth.is_authorized or auth.is_shadow:
        raise BookSafetyError(f"Direct Kite book exit blocked by broker authorization: {auth.reason}")


def _fresh_quote(quote: dict, now: datetime) -> bool:
    stamp = quote.get("timestamp")
    if isinstance(stamp, str):
        stamp = datetime.fromisoformat(stamp)
    if not isinstance(stamp, datetime):
        return False
    stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=IST)
    return -5 <= (now - stamp).total_seconds() <= 60


def closing_prices(kite, legs: list[dict], now: datetime) -> dict[str, float]:
    """Price immediate exits at the worst quoted level needed for each full leg."""
    keys = [f'{leg["exchange"]}:{leg["tradingsymbol"]}' for leg in legs]
    if not keys:
        return {}
    quotes = kite.quote(keys)
    prices = {}
    for leg, key in zip(legs, keys):
        quote = quotes.get(key, {}) if isinstance(quotes, dict) else {}
        if not _fresh_quote(quote, now) or quote.get("instrument_token") != leg["instrument_token"]:
            raise BookSafetyError(f"Stale or mismatched Kite quote for {key}")
        levels = (quote.get("depth") or {}).get("sell" if leg["side"] == "SELL" else "buy") or []
        remaining = leg["quantity"] - leg["exit_filled"]
        usable = []
        for level in levels:
            price, quantity = float(level["price"]), int(level["quantity"])
            if math.isfinite(price) and price > 0 and quantity > 0:
                usable.append((price, quantity))
        for price, quantity in sorted(usable, reverse=leg["side"] == "BUY"):
            remaining -= quantity
            if remaining <= 0:
                prices[leg["tradingsymbol"]] = price
                break
        if remaining > 0:
            raise BookSafetyError(f"Insufficient displayed depth to close {key}")
    return prices


def evaluate_open_book(kite, book_id: int, market_state: dict | None = None) -> dict:
    book, legs = get_book(book_id)
    if book["status"] != "OPEN":
        return {"book_id": book_id, "status": book["status"], "should_exit": False}
    now = datetime.now(IST)
    check_inventory(kite, book, legs)
    prices = closing_prices(kite, legs, now)
    state = dict(market_state or {})
    spot_key = _SPOT_KEYS[book["symbol"]]
    spot_quote = kite.quote([spot_key]).get(spot_key) or {}
    spot = float(spot_quote.get("last_price") or 0)
    if _fresh_quote(spot_quote, now) and math.isfinite(spot) and spot > 0:
        state["underlying"] = spot
    else:
        # Run price-based P&L, event and session rules without an unverified strike-breach input.
        state.pop("candle_close_15m", None)
        state["underlying"] = 0
    option_rows = state.get("option_rows") or []
    delta_rows = [row for row in option_rows if row.get("expiry") == book["expiry"]]
    if state.get("expiry") == book["expiry"] and not delta_rows:
        delta_rows = [row for row in option_rows if not row.get("expiry")]
    if not state["underlying"]:
        delta_rows = []
    decision, pnl = evaluate_book(
        book, legs, prices, {**state, "option_rows": delta_rows}, load_decision_matrix(), now,
    )
    result = {**asdict(decision), "book_id": book_id, "pnl_rupees": round(pnl, 2),
              "evaluated_at": now.isoformat(), "spot_verified": bool(state["underlying"])}
    with get_conn() as conn:
        conn.execute(
            "UPDATE direct_kite_books SET last_evaluation=? WHERE id=? AND status='OPEN'",
            (json.dumps(result, allow_nan=False), book_id),
        )
    return result


def _read_fill(kite, leg: dict, order_id: str) -> float:
    history = kite.order_history(order_id)
    order = history[-1] if isinstance(history, list) and history else {}
    opposite = "BUY" if leg["side"] == "SELL" else "SELL"
    if (order.get("status") != "COMPLETE" or str(order.get("order_id")) != order_id
            or order.get("tag") != leg["exit_tag"]
            or order.get("tradingsymbol") != leg["tradingsymbol"] or order.get("exchange") != leg["exchange"]
            or order.get("product") != leg["product"] or order.get("transaction_type") != opposite
            or int(order.get("filled_quantity") or 0) != leg["quantity"]):
        raise BookSafetyError(f"Order {order_id} is not a verified full fill. Other legs are held")
    price = float(order.get("average_price") or 0.0)
    if not math.isfinite(price) or price <= 0:
        raise BookSafetyError(f"Order {order_id} has no verified fill price")
    return price


def _record_fill(book: dict, leg: dict, order_id: str, price: float) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        updated = conn.execute(
            "UPDATE direct_kite_book_legs SET exit_filled=quantity, exit_order_id=?, exit_premium=? "
            "WHERE trade_id=? AND exit_tag=? AND exit_filled=0",
            (order_id, price, leg["trade_id"], leg["exit_tag"]),
        )
        if updated.rowcount:
            source = conn.execute(
                "UPDATE live_trades SET status='CLOSED_DIRECT_BOOK', exit_order_id=?, exit_premium=?, "
                "pnl_rupees=?, closed_at=?, exit_reason=? WHERE id=? AND status='OPEN' AND leg_group_id=?",
                (order_id, price, leg_pnl(book["symbol"], leg, price), now, book["exit_reason"],
                 leg["trade_id"], f'direct-book:{book["id"]}'),
            )
            if source.rowcount != 1:
                raise BookSafetyError("Adopted trade record changed during exit")


def _place_leg_exit(kite, leg: dict, price: float) -> str:
    max_lots = int(load_runtime_config().get("live_max_lots_per_order") or 25)
    if not 0 < leg["quantity"] <= max_lots * leg["lot_size"]:
        raise BookSafetyError("Manual book exit exceeds the configured order size limit")
    order_id = kite.place_order(
        variety=kite.VARIETY_REGULAR, exchange=leg["exchange"], tradingsymbol=leg["tradingsymbol"],
        transaction_type="BUY" if leg["side"] == "SELL" else "SELL", quantity=leg["quantity"],
        product=leg["product"], order_type=kite.ORDER_TYPE_LIMIT, validity=kite.VALIDITY_IOC,
        price=price, tag=leg["exit_tag"],
    )
    if not order_id:
        raise BookSafetyError("Kite returned no order ID")
    return str(order_id)


def _verify_unchanged_order_history(orders: list[dict], book: dict, legs: list[dict]) -> None:
    own_tags = {leg["exit_tag"] for leg in legs if leg["exit_tag"]}
    confirmed = datetime.fromisoformat(book["live_approved_at"])
    for order in orders:
        if (not order["tradingsymbol"].startswith(book["symbol"]) or order.get("tag") in own_tags
                or not int(order.get("filled_quantity") or 0)):
            continue
        stamp = order.get("exchange_update_timestamp") or order.get("order_timestamp")
        if isinstance(stamp, str):
            stamp = datetime.fromisoformat(stamp)
        if not isinstance(stamp, datetime):
            raise BookSafetyError("Cannot date an external order on the book underlying")
        stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=IST)
        if stamp >= confirmed.replace(microsecond=0):
            raise BookSafetyError("External fills changed the confirmed Kite position lifecycle")


def unwind_book(kite, book_id: int, reason: str) -> bool:
    """Persist intent before submission. An uncertain or partial fill holds every later leg."""
    book, legs = get_book(book_id)
    if book["status"] == "CLOSED":
        return True
    _authorized(book)
    if book["status"] == "OPEN":
        check_inventory(kite, book, legs)
        orders = check_working_orders(kite, book["symbol"])
        _verify_unchanged_order_history(orders, book, legs)
        closing_prices(kite, legs, datetime.now(IST))
        with get_conn() as conn:
            conn.execute(
                "UPDATE direct_kite_books SET status='EXIT_PENDING', exit_reason=? WHERE id=? AND status='OPEN'",
                (reason, book_id),
            )
    book, legs = get_book(book_id)
    if book["status"] != "EXIT_PENDING":
        raise BookSafetyError("Book is not pending exit")
    for ordered in order_legs_for_exit(legs):
        book, legs = get_book(book_id)
        leg = next(row for row in legs if row["trade_id"] == ordered["trade_id"])
        if leg["exit_filled"] == leg["quantity"]:
            continue
        if leg["side"] == "BUY" and any(
            row["side"] == "SELL" and row["exit_filled"] != row["quantity"] for row in legs
        ):
            raise BookSafetyError("Short option fills must be verified before releasing hedges")
        _authorized(book)
        if leg["exit_tag"]:
            order_id = leg["exit_order_id"]
            if not order_id:
                orders = kite.orders()
                matches = [row for row in orders if row.get("tag") == leg["exit_tag"]] if isinstance(orders, list) else []
                if len(matches) != 1 or not matches[0].get("order_id"):
                    raise BookSafetyError("Exit submission uncertain. Verify the tagged order at Kite")
                order_id = str(matches[0]["order_id"])
        else:
            check_inventory(kite, book, legs)
            orders = check_working_orders(kite, book["symbol"])
            _verify_unchanged_order_history(orders, book, legs)
            price = closing_prices(kite, [leg], datetime.now(IST))[leg["tradingsymbol"]]
            max_lots = int(load_runtime_config().get("live_max_lots_per_order") or 25)
            if leg["quantity"] > max_lots * leg["lot_size"]:
                raise BookSafetyError("Manual book exit exceeds the configured order size limit")
            tag = "dkb" + uuid4().hex[:17]
            with get_conn() as conn:
                claimed = conn.execute(
                    "UPDATE direct_kite_book_legs SET exit_tag=? WHERE trade_id=? AND exit_tag IS NULL "
                    "AND EXISTS (SELECT 1 FROM direct_kite_books WHERE id=? AND status='EXIT_PENDING')",
                    (tag, leg["trade_id"], book_id),
                )
                if claimed.rowcount != 1:
                    raise BookSafetyError("Another worker owns this exit")
            leg["exit_tag"] = tag
            try:
                # Any gate change during broker checks blocks the actual submission.
                _authorized(book)
            except Exception:
                with get_conn() as conn:
                    conn.execute(
                        "UPDATE direct_kite_book_legs SET exit_tag=NULL WHERE trade_id=? AND exit_tag=? AND exit_order_id IS NULL",
                        (leg["trade_id"], tag),
                    )
                    _release_unsubmitted_claim(conn, book_id)
                raise
            order_id = _place_leg_exit(kite, leg, price)
            with get_conn() as conn:
                conn.execute(
                    "UPDATE direct_kite_book_legs SET exit_order_id=? WHERE trade_id=? AND exit_tag=?",
                    (order_id, leg["trade_id"], tag),
                )
            # An unfinished order is reconciled on a later poll. Keep all later legs held.
        price = _read_fill(kite, leg, order_id)
        _record_fill(book, leg, order_id, price)
    book, legs = get_book(book_id)
    check_inventory(kite, book, legs)
    with get_conn() as conn:
        conn.execute(
            "UPDATE direct_kite_books SET status='CLOSED', closed_at=? WHERE id=? AND status='EXIT_PENDING'",
            (datetime.now(timezone.utc).isoformat(), book_id),
        )
    return True


def _release_unsubmitted_claim(conn, book_id: int) -> None:
    conn.execute(
        "UPDATE direct_kite_books SET status='OPEN', exit_reason=NULL WHERE id=? AND status='EXIT_PENDING' "
        "AND NOT EXISTS (SELECT 1 FROM direct_kite_book_legs WHERE book_id=? AND exit_tag IS NOT NULL)",
        (book_id, book_id),
    )


def renew_live_approval(kite, book_id: int, operator: str) -> None:
    """Operator confirms today's broker lifecycle before any new submission."""
    book, legs = get_book(book_id)
    if (not operator.strip() or book["auto_exit"] != 1 or book["status"] not in {"OPEN", "EXIT_PENDING"}
            or any(leg["exit_tag"] and leg["exit_filled"] < leg["quantity"] for leg in legs)):
        raise BookSafetyError("Renewal requires prior live approval and verified state for every submitted order")
    checked_at = datetime.now(timezone.utc).isoformat()
    check_inventory(kite, book, legs)
    orders = check_working_orders(kite, book["symbol"])
    _verify_unchanged_order_history(orders, {**book, "live_approved_at": checked_at}, legs)
    with get_conn() as conn:
        changed = conn.execute(
            "UPDATE direct_kite_books SET live_approved_at=?, live_approved_by=? "
            "WHERE id=? AND status=? AND live_approved_at IS ? "
            "AND NOT EXISTS (SELECT 1 FROM direct_kite_book_legs WHERE book_id=? "
            "AND exit_tag IS NOT NULL AND exit_filled<quantity)",
            (checked_at, operator.strip(), book_id, book["status"], book["live_approved_at"], book_id),
        )
        if changed.rowcount != 1:
            raise BookSafetyError("Book changed during live approval renewal")


def reconcile_flat_book(kite, book_id: int) -> None:
    """Archive an operator-closed or settled book without inventing fill prices."""
    book, legs = get_book(book_id)
    if book["status"] == "CLOSED":
        return
    if account_id(kite) != book["broker_account"] or broker_positions(kite, book["symbol"], require_rows=True):
        raise BookSafetyError("Book underlying still has broker exposure or account differs")
    orders = check_working_orders(kite, book["symbol"])
    existing = {str(row["order_id"]): row for row in orders if row.get("order_id")}
    tags = {row["exit_tag"] for row in legs if row["exit_tag"] and not row["exit_filled"]}
    for tag in tags:
        matched = [row for row in existing.values() if row.get("tag") == tag]
        if len(matched) != 1:
            raise BookSafetyError("An exit intent has no terminal broker order. Review its tag at Kite")
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        unchanged = [tuple(row) for row in conn.execute(
            "SELECT trade_id, exit_tag, exit_order_id, exit_filled FROM direct_kite_book_legs "
            "WHERE book_id=? ORDER BY trade_id", (book_id,),
        )]
        if unchanged != [(leg["trade_id"], leg["exit_tag"], leg["exit_order_id"], leg["exit_filled"]) for leg in legs]:
            raise BookSafetyError("Exit state changed during reconciliation")
        updated = conn.execute(
            "UPDATE direct_kite_books SET status='CLOSED', exit_reason='BROKER_FLAT_RECONCILED', closed_at=? "
            "WHERE id=? AND status=?", (now, book_id, book["status"]),
        )
        if updated.rowcount != 1:
            raise BookSafetyError("Book changed during reconciliation")
        conn.execute(
            "UPDATE live_trades SET status='CLOSED_DIRECT_RECONCILED', closed_at=?, "
            "exit_reason='BROKER_FLAT_RECONCILED', pnl_rupees=NULL "
            "WHERE leg_group_id=? AND status='OPEN'", (now, f"direct-book:{book_id}"),
        )


def monitor_books(symbol: str, context: dict, intel: dict) -> bool:
    config = load_runtime_config()
    if config.get("manage_direct_kite_positions") is not True:
        return True
    books = list_books(symbol)
    if not books:
        return True
    from src.engine.live_trading import get_kite_client

    kite = get_kite_client()
    if not kite:
        log.warning("Direct Kite book evaluation unavailable for %s", symbol)
        return False
    complete = True
    market_state = {
        **context,
        "upcoming_event": intel.get("upcoming_event") or context.get("upcoming_event"),
        "new_verdict": intel.get("verdict_label"),
        "new_confidence": intel.get("confidence"),
    }
    for book in books:
        try:
            if book["status"] == "EXIT_PENDING":
                with get_conn() as conn:
                    _release_unsubmitted_claim(conn, book["id"])
                    status = conn.execute("SELECT status FROM direct_kite_books WHERE id=?", (book["id"],)).fetchone()
                if status and status["status"] == "EXIT_PENDING":
                    if book_execution_enabled(book, config):
                        unwind_book(kite, book["id"], book["exit_reason"] or "Resume pending exit")
                    continue
            decision = evaluate_open_book(kite, book["id"], market_state)
            if decision["should_exit"] and book_execution_enabled(book, config):
                unwind_book(kite, book["id"], decision["exit_reason"])
        except Exception as exc:
            complete = False
            log.warning("Direct Kite book %s held for review: %s", book["id"], exc)
            with get_conn() as conn:
                conn.execute(
                    "UPDATE direct_kite_books SET last_evaluation=NULL WHERE id=? AND status='OPEN'",
                    (book["id"],),
                )
    return complete
