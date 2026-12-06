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
    """Reclaim any multileg books left in EXIT_PENDING across a process restart."""
    from src.models.schema import get_conn

    try:
        with get_conn() as conn:
            if symbol:
                reclaimed = conn.execute(
                    "UPDATE multi_leg_trades SET status='OPEN' WHERE symbol=? AND status='EXIT_PENDING'",
                    (symbol,),
                ).rowcount
            else:
                reclaimed = conn.execute(
                    "UPDATE multi_leg_trades SET status='OPEN' WHERE status='EXIT_PENDING'"
                ).rowcount
            if reclaimed:
                log.warning(
                    "[multileg-startup] Reclaimed %d stale EXIT_PENDING multileg book(s) back to OPEN",
                    reclaimed,
                )
            return int(reclaimed or 0)
    except Exception as e:
        log.warning("[multileg-startup] Could not reset EXIT_PENDING books: %s", e)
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
            from src.engine.live_trading import get_kite_client
            kite = get_kite_client()
            if not kite:
                continue

            positions = (kite.positions() or {}).get("net", [])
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
