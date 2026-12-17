"""Shared selection for the P09 and P10 watchdogs."""

import sqlite3

from src.engine.exit_evaluator import is_fully_hedged_limited_loss

INDEX_SYMBOLS = ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX")
MCX_SYMBOLS = ("NATURALGAS", "CRUDEOIL", "GOLD", "SILVER", "COPPER")


def live_risk_positions(
    conn: sqlite3.Connection, symbols: tuple[str, ...], *, friday: bool = False,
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
        singles = [
            trade for trade in singles
            if trade["status"] != "OPEN" or not is_fully_hedged_limited_loss(trade)
        ]
    return singles, books
