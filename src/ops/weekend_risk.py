"""Shared selection for the P09 and P10 watchdogs."""

import json
import sqlite3
from datetime import datetime

from config.settings import IST

from src.engine.exit_evaluator import is_fully_hedged_limited_loss

INDEX_SYMBOLS = ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX")
MCX_SYMBOLS = ("NATURALGAS", "CRUDEOIL", "GOLD", "SILVER", "COPPER")


def live_risk_positions(
    conn: sqlite3.Connection, symbols: tuple[str, ...], *, friday: bool = False, now: datetime | None = None,
) -> tuple[list[dict], list[tuple[dict, list[dict]]]]:
    conn.row_factory = sqlite3.Row
    placeholders = ", ".join("?" for _ in symbols)
    where = f"symbol IN ({placeholders}) AND status IN ('OPEN', 'EXIT_PENDING') AND trade_mode='LIVE'"
    singles = [
        dict(row) for row in conn.execute(f"SELECT * FROM live_trades WHERE {where}", symbols)
    ]
    books = []
    for row in conn.execute(f"SELECT * FROM multi_leg_trades WHERE {where}", symbols):
        book = dict(row)
        legs = [
            dict(leg) for leg in conn.execute(
                "SELECT * FROM multi_leg_legs WHERE trade_id=? AND status='OPEN'", (book["id"],),
            )
        ]
        if not friday or book["status"] != "OPEN" or not is_fully_hedged_limited_loss(book, legs):
            books.append((book, legs))
    if friday:
        now = now or datetime.now(IST)
        kept_groups = set()
        for group in {str(trade.get("leg_group_id") or "") for trade in singles}:
            if not group.startswith("direct-book:"):
                continue
            book_id = group.removeprefix("direct-book:")
            manual = conn.execute(
                "SELECT status, expiry, last_evaluation FROM direct_kite_books WHERE id=?", (book_id,),
            ).fetchone()
            if manual is None or manual["status"] != "OPEN":
                continue
            try:
                evidence = json.loads(manual["last_evaluation"] or "{}")
                checked_at = datetime.fromisoformat(evidence["evaluated_at"])
                if not 0 <= (now - checked_at).total_seconds() <= 20 * 60 or evidence.get("should_exit") is not False:
                    continue
            except (KeyError, TypeError, ValueError):
                continue
            manual_legs = [
                {**dict(row), "lots": row["quantity"], "expiry": manual["expiry"]}
                for row in conn.execute(
                    "SELECT * FROM direct_kite_book_legs WHERE book_id=? AND exit_filled=0", (book_id,),
                )
            ]
            if len(manual_legs) == sum(trade.get("leg_group_id") == group for trade in singles) and (
                is_fully_hedged_limited_loss(dict(manual), manual_legs)
            ):
                kept_groups.add(group)
        singles = [
            trade for trade in singles
            if trade["status"] != "OPEN" or (
                trade.get("leg_group_id") not in kept_groups and not is_fully_hedged_limited_loss(trade)
            )
        ]
    return singles, books
