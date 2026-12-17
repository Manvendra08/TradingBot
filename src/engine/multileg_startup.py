"""
Startup validation for multileg runtime state (F5/F16/F17).

Call after init_db() and before the first pipeline run.
"""
from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)


# ── Schema Validation ──────────────────────────────────────────────

def validate_multileg_schema() -> None:
    """Ensure multi_leg_trades and multi_leg_legs have required columns.

    Raises RuntimeError if trade_mode or snapshot_id columns are missing
    (i.e. migrations M113/M139 have not been applied).
    """
    from src.models.schema import get_conn

    required_columns = {
        "multi_leg_trades": {"trade_mode", "snapshot_id"},
        "multi_leg_legs": {"trade_mode", "snapshot_id"},
    }

    with get_conn() as conn:
        for table, columns in required_columns.items():
            existing = {
                row["name"]
                for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            missing = columns - existing
            if missing:
                raise RuntimeError(
                    f"Multileg schema incomplete: {table} missing columns {missing}. "
                    f"Run DB migrations first."
                )

    log.info("[multileg-startup] Schema validation passed — trade_mode and snapshot_id columns present")


# ── Runtime Config Validation ──────────────────────────────────────

def validate_runtime_config_for_multileg() -> list[str]:
    """Validate runtime_config.json has required keys for multileg operation.

    Returns a list of warning strings for missing/invalid values.
    """
    import json
    from pathlib import Path

    warnings: list[str] = []
    config_path = Path(__file__).resolve().parents[2] / "data" / "runtime_config.json"

    if not config_path.exists():
        return ["runtime_config.json not found — using defaults"]

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            config: dict[str, Any] = json.load(f)
    except Exception as e:
        return [f"Failed to read runtime_config.json: {e}"]

    required_bool_keys = [
        "live_ai_exit_advisor_enabled",
        "live_shadow_mode",
    ]
    required_list_keys = [
        "live_enabled_broker_symbols",
    ]
    required_str_keys = [
        "live_ai_decision_mode",
    ]

    for key in required_bool_keys:
        if key not in config:
            warnings.append(f"Missing bool key: {key} (defaulting to false)")
        elif not isinstance(config[key], bool):
            warnings.append(f"Invalid type for {key}: expected bool, got {type(config[key]).__name__}")

    for key in required_list_keys:
        if key not in config:
            warnings.append(f"Missing list key: {key} (defaulting to [])")
        elif not isinstance(config[key], list):
            warnings.append(f"Invalid type for {key}: expected list, got {type(config[key]).__name__}")

    for key in required_str_keys:
        if key not in config:
            warnings.append(f"Missing str key: {key} (defaulting to 'advisory')")
        elif not isinstance(config[key], str):
            warnings.append(f"Invalid type for {key}: expected str, got {type(config[key]).__name__}")

    if warnings:
        for w in warnings:
            log.warning("[multileg-startup] Config validation: %s", w)
    else:
        log.info("[multileg-startup] Config validation passed")

    return warnings


# ── Position Reconciliation ────────────────────────────────────────

def reclaim_stale_exit_pending(symbol: str | None = None) -> int:
    """Reconcile any multileg books left in EXIT_PENDING across a process restart.

    - PAPER/SHADOW books can be safely reset to OPEN.
    - LIVE books verify each open leg's ``exit_order_id`` (or valid Kite positions
      snapshot if the crash occurred before exit_order_id was saved) before reopening.
      Uncertain or still-working exit orders keep the book in EXIT_PENDING so a
      duplicate square-off cannot be placed.
    """
    from datetime import datetime, timezone
    from config.settings import LOT_SIZES
    from src.models.schema import close_book, close_leg, get_conn
    from src.engine.symbol_resolver import resolve_instrument

    reclaimed = 0
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        with get_conn(read_only=True) as conn:
            if symbol:
                pending_books = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id, book_id, symbol, trade_mode, entry_underlying, total_pnl "
                        "FROM multi_leg_trades WHERE symbol=? AND status='EXIT_PENDING'",
                        (symbol,),
                    ).fetchall()
                ]
            else:
                pending_books = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id, book_id, symbol, trade_mode, entry_underlying, total_pnl "
                        "FROM multi_leg_trades WHERE status='EXIT_PENDING'"
                    ).fetchall()
                ]

        if not pending_books:
            return 0

        for book in pending_books:
            trade_id = int(book["id"])
            book_id = book.get("book_id") or ""
            book_symbol = str(book.get("symbol") or "")
            trade_mode = str(book.get("trade_mode") or "PAPER").upper()

            if trade_mode != "LIVE":
                with get_conn() as wconn:
                    cur = wconn.execute(
                        "UPDATE multi_leg_trades SET status='OPEN' WHERE id=? AND status='EXIT_PENDING'",
                        (trade_id,),
                    )
                    reclaimed += int(cur.rowcount or 0)
                continue

            with get_conn(read_only=True) as conn:
                open_legs = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM multi_leg_legs WHERE trade_id=? AND status='OPEN'",
                        (trade_id,),
                    ).fetchall()
                ]

            try:
                from src.engine.live_trading import get_kite_client, is_valid_positions_snapshot
                kite = get_kite_client()
            except Exception as ke:
                log.warning("[multileg-startup] Cannot load Kite client for EXIT_PENDING book %s: %s", book_id or trade_id, ke)
                continue

            if not kite:
                log.warning(
                    "[multileg-startup] Kite client unavailable for LIVE EXIT_PENDING book %s — keeping EXIT_PENDING",
                    book_id or trade_id,
                )
                continue

            base_sym = book_symbol.upper().split()[0] if book_symbol else ""
            lot_size = int(LOT_SIZES.get(book_symbol, LOT_SIZES.get(base_sym, 1)) or 1)
            has_uncertain_leg = False
            closed_leg_exits: list[dict[str, Any]] = []
            pos_cache: Any = None
            pos_checked = False

            for leg in open_legs:
                leg_id = int(leg["id"])
                oid = str(leg.get("broker_order_id") or "")
                if not oid or oid.startswith("sh-"):
                    continue

                exit_oid = str(leg.get("exit_order_id") or "").strip()
                if exit_oid and not exit_oid.startswith("sh-"):
                    try:
                        hist = kite.order_history(exit_oid)
                    except Exception as oe:
                        log.warning(
                            "[multileg-startup] Failed verifying exit_order_id %s for leg %d: %s — keeping EXIT_PENDING",
                            exit_oid, leg_id, oe,
                        )
                        has_uncertain_leg = True
                        continue
                    if not hist or not isinstance(hist, list):
                        has_uncertain_leg = True
                        continue
                    last_state = hist[-1] or {}
                    o_status = str(last_state.get("status") or "").upper()
                    filled_qty = int(last_state.get("filled_quantity") or 0)
                    avg_px = float(last_state.get("average_price") or 0.0)
                    cur_lots = int(leg.get("lots") or 1)
                    if o_status == "COMPLETE":
                        exit_p = avg_px or float(leg.get("current_premium") or leg.get("entry_premium") or 0.0)
                        close_leg(leg_id, now_iso, exit_p, "RECONCILED_EXIT_PENDING", exit_order_id=exit_oid)
                        closed_leg_exits.append({"id": leg_id, "exit_premium": exit_p})
                    elif o_status in ("REJECTED", "CANCELLED"):
                        filled_lots = filled_qty // max(lot_size, 1) if filled_qty > 0 else 0
                        rem_lots = max(0, cur_lots - filled_lots)
                        if filled_lots > 0 and rem_lots == 0:
                            exit_p = avg_px or float(leg.get("current_premium") or leg.get("entry_premium") or 0.0)
                            close_leg(leg_id, now_iso, exit_p, "RECONCILED_EXIT_PENDING", exit_order_id=exit_oid)
                            closed_leg_exits.append({"id": leg_id, "exit_premium": exit_p})
                        else:
                            with get_conn() as wconn:
                                if filled_lots > 0:
                                    wconn.execute(
                                        "UPDATE multi_leg_legs SET lots=?, exit_order_id=NULL WHERE id=?",
                                        (rem_lots, leg_id),
                                    )
                                else:
                                    wconn.execute("UPDATE multi_leg_legs SET exit_order_id=NULL WHERE id=?", (leg_id,))
                    else:
                        log.info(
                            "[multileg-startup] Leg %d exit order %s still %s at broker — keeping book EXIT_PENDING",
                            leg_id, exit_oid, o_status,
                        )
                        has_uncertain_leg = True
                else:
                    # No exit_order_id persisted: inspect validated broker positions snapshot
                    if not pos_checked:
                        pos_checked = True
                        try:
                            pos_cache = kite.positions()
                        except Exception as pe:
                            log.warning("[multileg-startup] positions() failed during EXIT_PENDING check: %s", pe)
                            pos_cache = None
                    valid_snap, snap_reason = is_valid_positions_snapshot(
                        pos_cache, has_open_db_positions=True, kite=kite, sleep_s=0.0
                    )
                    if not valid_snap:
                        log.warning(
                            "[multileg-startup] Invalid positions snapshot (%s) for EXIT_PENDING book %s — keeping EXIT_PENDING",
                            snap_reason, book_id or trade_id,
                        )
                        has_uncertain_leg = True
                        continue
                    resolved = resolve_instrument(
                        symbol=book_symbol,
                        expiry=leg.get("expiry") or "",
                        strike=float(leg.get("strike") or 0.0),
                        option_type=str(leg.get("option_type") or ""),
                    )
                    ts = (resolved or {}).get("tradingsymbol") or leg.get("tradingsymbol") or ""
                    if ts:
                        matched = next((p for p in pos_cache.get("net", []) if p.get("tradingsymbol") == ts), None)
                        if matched and int(matched.get("quantity") or 0) == 0:
                            exit_p = float(leg.get("current_premium") or leg.get("entry_premium") or 0.0)
                            close_leg(leg_id, now_iso, exit_p, "RECONCILED_EXIT_PENDING")
                            closed_leg_exits.append({"id": leg_id, "exit_premium": exit_p})

            with get_conn(read_only=True) as conn:
                rem_open = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM multi_leg_legs WHERE trade_id=? AND status='OPEN'",
                    (trade_id,),
                ).fetchone()
            if rem_open and int(rem_open["cnt"] or 0) == 0 and book_id:
                close_book(
                    book_id,
                    now_iso,
                    "CLOSED",
                    "RECONCILED_EXIT_PENDING",
                    total_pnl=float(book.get("total_pnl") or 0.0),
                    exit_underlying=float(book.get("entry_underlying") or 0.0) or None,
                    leg_exits=closed_leg_exits or None,
                    expected_status="EXIT_PENDING",
                )
            elif not has_uncertain_leg:
                with get_conn() as wconn:
                    cur = wconn.execute(
                        "UPDATE multi_leg_trades SET status='OPEN' WHERE id=? AND status='EXIT_PENDING'",
                        (trade_id,),
                    )
                    reclaimed += int(cur.rowcount or 0)

        if reclaimed:
            log.warning(
                "[multileg-startup] Reclaimed %d verified EXIT_PENDING multileg book(s) back to OPEN",
                reclaimed,
            )
        return reclaimed
    except Exception as e:
        log.warning("[multileg-startup] Could not reconcile EXIT_PENDING books: %s", e)
        return 0


def reconcile_multileg_books_at_startup(symbol: str | None = None) -> list[dict[str, Any]]:
    """Reconcile DB-open live multileg books against broker positions.

    For each DB-open live book, fetch Kite positions and compare.
    - Resets any stale EXIT_PENDING books left from a prior crash back to OPEN.
    - If broker shows 0 qty for a real broker leg, auto-close leg with reason EXTERNAL_CLOSE.
    - If all legs of a book are closed after reconciliation, close the book via close_book().
    - If broker shows open qty for a CLOSED leg, flag for operator review.

    Returns a list of reconciliation actions taken.
    """
    from datetime import datetime, timezone
    from config.settings import LOT_SIZES
    from src.models.schema import get_conn, close_leg, close_book
    from src.engine.broker_gate import authorize_broker_execution
    from src.engine.symbol_resolver import resolve_instrument

    actions: list[dict[str, Any]] = []

    reclaim_stale_exit_pending(symbol)

    with get_conn() as conn:
        if symbol:
            open_books = conn.execute(
                "SELECT * FROM multi_leg_trades WHERE symbol=? AND status='OPEN' AND trade_mode IN ('LIVE', 'SHADOW')",
                (symbol,)
            ).fetchall()
        else:
            open_books = conn.execute(
                "SELECT * FROM multi_leg_trades WHERE status='OPEN' AND trade_mode IN ('LIVE', 'SHADOW')"
            ).fetchall()

    if not open_books:
        log.info("[multileg-startup] No open live multileg books to reconcile")
        return actions

    now_iso = datetime.now(timezone.utc).isoformat()

    for book_row in open_books:
        book = dict(book_row)
        trade_id = book["id"]
        book_id = book.get("book_id") or ""
        book_symbol = book["symbol"]
        trade_mode = str(book.get("trade_mode") or "PAPER").upper()

        if trade_mode == "SHADOW":
            continue

        auth = authorize_broker_execution(book_symbol, operation="RECONCILE")
        if not auth.is_authorized:
            log.warning(
                "[multileg-startup] Skipping reconciliation for %s book %s: %s",
                book_symbol, book_id or trade_id, auth.reason,
            )
            continue

        try:
            from src.engine.live_trading import get_kite_client, is_valid_positions_snapshot
            kite = get_kite_client()
            if not kite:
                continue

            raw_positions = kite.positions()
            snap_ok, snap_reason = is_valid_positions_snapshot(
                raw_positions, has_open_db_positions=True, kite=kite, sleep_s=0.0
            )
            if not snap_ok:
                log.warning(
                    "[multileg-startup] Skipping startup reconciliation for %s book %s — invalid/empty positions snapshot (%s)",
                    book_symbol, book_id or trade_id, snap_reason,
                )
                continue

            positions = raw_positions.get("net", [])
            broker_qty_map = {
                p["tradingsymbol"]: int(p.get("quantity", 0) or 0)
                for p in positions
                if p.get("tradingsymbol")
            }

            base_sym = book_symbol.upper().split()[0] if book_symbol else ""
            lot_size = int(LOT_SIZES.get(book_symbol, LOT_SIZES.get(base_sym, 1)) or 1)

            with get_conn() as conn:
                all_legs = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM multi_leg_legs WHERE trade_id=?",
                        (trade_id,)
                    ).fetchall()
                ]

            closed_leg_count = 0
            leg_exits: list[dict[str, Any]] = []

            for leg in all_legs:
                leg_status = str(leg.get("status") or "OPEN").upper()
                oid = str(leg.get("broker_order_id") or "")
                # Skip legs never sent to Kite (shadow / missing order id)
                if not oid or oid.startswith("sh-"):
                    continue

                leg_expiry = leg.get("expiry") or book.get("expiry") or ""
                resolved = resolve_instrument(
                    symbol=book_symbol,
                    expiry=leg_expiry,
                    strike=float(leg.get("strike") or 0.0),
                    option_type=str(leg.get("option_type") or ""),
                )
                tradingsymbol = (resolved or {}).get("tradingsymbol") or leg.get("tradingsymbol") or ""
                if not tradingsymbol:
                    log.warning(
                        "[multileg-startup] Could not resolve tradingsymbol for %s leg %s (expiry=%s strike=%s %s) — skipping",
                        book_symbol, leg["id"], leg_expiry, leg.get("strike"), leg.get("option_type"),
                    )
                    continue

                broker_qty = abs(int(broker_qty_map.get(tradingsymbol, 0)))
                db_qty = int(leg.get("lots") or 0) * lot_size

                if leg_status == "OPEN" and broker_qty == 0 and db_qty > 0:
                    exit_prem = float(leg.get("current_premium") or leg.get("entry_premium") or 0.0)
                    close_leg(
                        int(leg["id"]),
                        now_iso,
                        exit_prem,
                        "EXTERNAL_CLOSE",
                    )
                    closed_leg_count += 1
                    leg_exits.append({"id": int(leg["id"]), "exit_premium": exit_prem})
                    actions.append({
                        "book_id": book_id or trade_id,
                        "symbol": book_symbol,
                        "leg_id": leg["id"],
                        "action": "AUTO_CLOSED",
                        "reason": "EXTERNAL_CLOSE",
                    })
                    log.info(
                        "[multileg-startup] Auto-closed leg %s (%s) for %s (broker shows 0 qty)",
                        leg["id"], tradingsymbol, book_symbol,
                    )
                elif leg_status != "OPEN" and broker_qty > 0:
                    actions.append({
                        "book_id": book_id or trade_id,
                        "symbol": book_symbol,
                        "leg_id": leg["id"],
                        "action": "FLAG_FOR_OPERATOR",
                        "reason": "DB_CLOSED_BUT_BROKER_OPEN",
                    })
                    log.warning(
                        "[multileg-startup] Leg %s (%s) for %s is CLOSED in DB but OPEN at broker (qty=%d)",
                        leg["id"], tradingsymbol, book_symbol, broker_qty,
                    )

            if closed_leg_count > 0:
                with get_conn() as conn:
                    rem_open = conn.execute(
                        "SELECT COUNT(*) AS cnt FROM multi_leg_legs WHERE trade_id=? AND status='OPEN'",
                        (trade_id,),
                    ).fetchone()
                if rem_open and int(rem_open["cnt"] or 0) == 0 and book_id:
                    close_book(
                        book_id,
                        now_iso,
                        "CLOSED",
                        "EXTERNAL_CLOSE",
                        total_pnl=float(book.get("total_pnl") or 0.0),
                        exit_underlying=float(book.get("entry_underlying") or 0.0) or None,
                        leg_exits=leg_exits or None,
                    )
                    log.info(
                        "[multileg-startup] Auto-closed parent book %s (%s) — all legs reconciled flat",
                        book_id, book_symbol,
                    )

        except Exception as e:
            log.error(
                "[multileg-startup] Reconciliation failed for %s book %s: %s",
                book_symbol, book_id or trade_id, e,
            )

    return actions
