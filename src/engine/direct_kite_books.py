"""Operator-confirmed Direct Kite index option books and their combined risk."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone

from config.settings import IST
from config.symbol_classes import get_kite_exchange
from src.engine.direct_kite_safety import DIRECT_KITE
from src.engine.exit_evaluator import BookExitRisk, ExitDecision, evaluate_exit_priority
from src.models.schema import _calc_transaction_costs, get_conn

SUPPORTED_SYMBOLS = {"NIFTY", "BANKNIFTY", "SENSEX"}
BOOK_GROUP_PREFIX = "direct-book:"
_WORKING_ORDER_TERMINAL = {"COMPLETE", "CANCELLED", "REJECTED"}


class BookSafetyError(RuntimeError):
    """Book ownership, execution state, or market data could not be verified."""


@dataclass(frozen=True)
class Payoff:
    net_credit: float
    max_loss: float | None
    max_profit: float | None
    covered: bool
    knots: tuple[tuple[float, float], ...]


def payoff(legs: list[dict]) -> Payoff:
    """Gross expiry payoff in rupees at zero, each strike and the upper tail."""
    signed = [int(leg["quantity"]) * (1 if leg["side"] == "BUY" else -1) for leg in legs]
    credit = -sum(quantity * leg["entry_premium"] for quantity, leg in zip(signed, legs))
    strikes = sorted({0.0, *(float(leg["strike"]) for leg in legs)})
    values = tuple(
        (spot, credit + sum(
            quantity * (max(spot - leg["strike"], 0) if leg["option_type"] == "CE"
                        else max(leg["strike"] - spot, 0))
            for quantity, leg in zip(signed, legs)
        ))
        for spot in strikes
    )
    tail = sum(qty for qty, leg in zip(signed, legs) if leg["option_type"] == "CE")
    covered = all(
        sum(qty for qty, leg in zip(signed, legs) if leg["option_type"] == kind) >= 0
        for kind in ("CE", "PE")
    )
    return Payoff(
        net_credit=credit,
        max_loss=max(0.0, -min(value for _, value in values)) if tail >= 0 else None,
        max_profit=max(0.0, max(value for _, value in values)) if tail <= 0 else None,
        covered=covered,
        knots=values,
    )


def _matches_underlying(tradingsymbol: str, symbol: str) -> bool:
    # Exact base prefix followed by a contract code. Also block mini contracts
    # and cash instruments sharing the base rather than ignoring possible hedges.
    return tradingsymbol.startswith(symbol)


def account_id(kite) -> str:
    data = kite.profile()
    account = data.get("user_id") if isinstance(data, dict) else None
    if not isinstance(account, str) or not account.strip():
        raise BookSafetyError("Kite account identity unavailable")
    return account


def broker_positions(kite, symbol: str, *, require_rows: bool = False) -> dict[tuple[str, str, str], dict]:
    data = kite.positions()
    rows = data.get("net") if isinstance(data, dict) else None
    if not isinstance(rows, list) or (require_rows and not rows):
        raise BookSafetyError("Kite net positions unavailable")
    inventory = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("tradingsymbol"), str):
            raise BookSafetyError("Invalid Kite position snapshot")
        if not _matches_underlying(row["tradingsymbol"], symbol) or not int(row["quantity"]):
            continue
        key = (row["exchange"], row["tradingsymbol"], row["product"])
        if key in inventory:
            raise BookSafetyError("Duplicate broker position")
        inventory[key] = row
    return inventory


def position_key(leg: dict) -> tuple[str, str, str]:
    return leg["exchange"], leg["tradingsymbol"], leg["product"]


def check_inventory(kite, book: dict, legs: list[dict]) -> None:
    if account_id(kite) != book["broker_account"]:
        raise BookSafetyError("Kite account differs from the confirmed book")
    current = broker_positions(kite, book["symbol"])
    expected = {}
    for leg in legs:
        remaining = leg["quantity"] - leg.get("exit_filled", 0)
        if remaining:
            expected[position_key(leg)] = (
                remaining if leg["side"] == "BUY" else -remaining,
                leg["instrument_token"],
            )
    actual = {key: (int(row["quantity"]), int(row["instrument_token"])) for key, row in current.items()}
    if actual != expected:
        raise BookSafetyError("Kite quantities, contracts or products differ from the confirmed book")
    if any(
        not math.isclose(
            float(current[position_key(leg)]["average_price"]), leg["entry_premium"],
            rel_tol=0, abs_tol=leg["tick_size"] / 2,
        )
        for leg in legs if position_key(leg) in current
    ):
        raise BookSafetyError("Kite entry price differs from the confirmed book cost basis")


def check_working_orders(kite, symbol: str) -> list[dict]:
    orders = kite.orders()
    if not isinstance(orders, list):
        raise BookSafetyError("Kite order book unavailable")
    if any(
        _matches_underlying(order["tradingsymbol"], symbol)
        and order.get("status") not in _WORKING_ORDER_TERMINAL
        for order in orders
    ):
        raise BookSafetyError("Working order on the book underlying")
    triggers = kite.get_gtts()
    if not isinstance(triggers, list) or any(
        _matches_underlying(str((trigger.get("condition") or {}).get("tradingsymbol") or ""), symbol)
        and trigger.get("status") == "active"
        for trigger in triggers
    ):
        raise BookSafetyError("Active GTT or unavailable trigger list")
    return orders


def _load_candidates(ids: list[int], conn) -> list[dict]:
    if not 2 <= len(ids) <= 6 or len(set(ids)) != len(ids) or any(type(i) is not int or i <= 0 for i in ids):
        raise BookSafetyError("Select 2 to 6 distinct Direct Kite trade IDs")
    rows = conn.execute(
        f"SELECT * FROM live_trades WHERE id IN ({','.join('?' for _ in ids)}) ORDER BY id", ids
    ).fetchall()
    if len(rows) != len(ids) or any(
        row["setup_type"] != DIRECT_KITE or row["status"] != "OPEN" or row["trade_mode"] != "LIVE"
        or row["leg_group_id"] or row["exit_order_id"] or row["gtt_order_id"] for row in rows
    ):
        raise BookSafetyError("Select unassigned, open Direct Kite rows without broker exit orders or GTTs")
    symbol, expiry = rows[0]["symbol"], rows[0]["expiry"]
    if symbol not in SUPPORTED_SYMBOLS or not expiry or date.fromisoformat(expiry) < datetime.now(IST).date():
        raise BookSafetyError("Only unexpired NIFTY, BANKNIFTY and SENSEX options are supported")
    if any(
        row["symbol"] != symbol or row["expiry"] != expiry or row["option_type"] not in {"CE", "PE"}
        or row["side"] not in {"BUY", "SELL"} for row in rows
    ):
        raise BookSafetyError("Book must use one underlying and one expiry, with CE/PE legs only")
    peers = conn.execute(
        "SELECT id FROM live_trades WHERE symbol=? AND trade_mode='LIVE' AND status IN ('OPEN','EXIT_PENDING')",
        (symbol,),
    ).fetchall()
    if {row["id"] for row in peers} != set(ids) or conn.execute(
        "SELECT 1 FROM multi_leg_trades WHERE symbol=? AND trade_mode='LIVE' AND status IN ('OPEN','EXIT_PENDING')",
        (symbol,),
    ).fetchone():
        raise BookSafetyError("Other live rows or books already claim exposure on this underlying")
    return [dict(row) for row in rows]


def _eligible_leg(row: dict, inventory: dict) -> dict:
    from src.engine.symbol_resolver import get_expiry_for_tradingsymbol, resolve_instrument

    symbol = row["symbol"]
    resolved = resolve_instrument(symbol, row["expiry"], float(row["strike"]), row["option_type"]) or {}
    ts = resolved.get("tradingsymbol")
    exchange = get_kite_exchange(symbol)
    if (not ts or not resolved.get("instrument_token")
            or get_expiry_for_tradingsymbol(ts) != row["expiry"]
            or row["decision_reason"] != f"Adopted {ts} from Kite"):
        raise BookSafetyError("Adopted contract could not be resolved exactly")
    matches = [data for (ex, name, _), data in inventory.items() if (ex, name) == (exchange, ts)]
    if len(matches) != 1:
        raise BookSafetyError("Manual contract has ambiguous exchange or product ownership")
    data = matches[0]
    lot = int(resolved["lot_size"])
    units = int(row["lots"]) * int(row["lot_size"])
    entry = float(data["average_price"])
    tick = float(resolved.get("tick_size") or 0.05)
    if (units < 1 or lot < 1 or units % lot or not math.isfinite(entry) or entry <= 0
            or not math.isfinite(tick) or tick <= 0 or data["product"] not in {"NRML", "MIS"}
            or int(data["quantity"]) != (units if row["side"] == "BUY" else -units)
            or int(data["instrument_token"]) != int(resolved["instrument_token"])):
        raise BookSafetyError("Broker entry, size, direction or product could not be verified")
    return {
        "trade_id": row["id"], "exchange": exchange, "tradingsymbol": ts, "product": data["product"],
        "instrument_token": int(data["instrument_token"]), "option_type": row["option_type"], "side": row["side"],
        "strike": float(row["strike"]), "quantity": units, "lot_size": lot, "entry_premium": entry, "tick_size": tick,
    }


def preview_book(kite, trade_ids: list[int], stop_rupees: float, *, auto_exit: bool = False) -> dict:
    if not math.isfinite(stop_rupees) or stop_rupees <= 0:
        raise BookSafetyError("Book stop must be positive rupees")
    with get_conn(read_only=True) as conn:
        rows = _load_candidates(trade_ids, conn)
    symbol, expiry = rows[0]["symbol"], rows[0]["expiry"]
    account = account_id(kite)
    inventory = broker_positions(kite, symbol)
    legs = [_eligible_leg(row, inventory) for row in rows]
    if (len(legs) != len(inventory) or len({position_key(leg) for leg in legs}) != len(legs)
            or len({leg["product"] for leg in legs}) != 1):
        raise BookSafetyError("Select the entire underlying inventory in a single broker product")
    check_working_orders(kite, symbol)
    risk = payoff(legs)
    if auto_exit and (not risk.covered or risk.max_loss is None):
        raise BookSafetyError("Automatic unwind requires a fully covered, bounded-loss options book")
    book = {"symbol": symbol, "expiry": expiry, "broker_account": account, "stop_rupees": stop_rupees,
            "auto_exit": auto_exit, "legs": legs, "payoff": asdict(risk)}
    digest = hashlib.sha256(json.dumps(book, sort_keys=True, allow_nan=False).encode()).hexdigest()
    return {**book, "confirmation": digest}


def confirm_book(kite, trade_ids: list[int], stop_rupees: float, fingerprint: str,
                 operator: str, *, auto_exit: bool = False) -> int:
    if not operator.strip():
        raise BookSafetyError("Enter an operator name")
    plan = preview_book(kite, trade_ids, stop_rupees, auto_exit=auto_exit)
    if plan["confirmation"] != fingerprint:
        raise BookSafetyError("Book changed since preview. Review the new preview before confirming")
    operator = operator.strip()
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        current_rows = _load_candidates(trade_ids, conn)
        for row, leg in zip(current_rows, plan["legs"]):
            if (row["symbol"] != plan["symbol"] or row["expiry"] != plan["expiry"]
                    or row["id"] != leg["trade_id"] or row["side"] != leg["side"]
                    or row["strike"] != leg["strike"] or row["option_type"] != leg["option_type"]
                    or row["lots"] * row["lot_size"] != leg["quantity"]
                    or row["decision_reason"] != f'Adopted {leg["tradingsymbol"]} from Kite'):
                raise BookSafetyError("Adoption rows changed while confirming the book")
        book_id = conn.execute(
            "INSERT INTO direct_kite_books (symbol, expiry, broker_account, confirmed_by, confirmed_at, stop_rupees, "
            "auto_exit, live_approved_at, live_approved_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (plan["symbol"], plan["expiry"], plan["broker_account"], operator, now, stop_rupees, int(auto_exit),
             now if auto_exit else None, operator if auto_exit else None),
        ).fetchone()["id"]
        for leg in plan["legs"]:
            conn.execute(
                "INSERT INTO direct_kite_book_legs (book_id, trade_id, exchange, tradingsymbol, product, instrument_token, "
                "option_type, side, strike, quantity, lot_size, entry_premium, tick_size) VALUES "
                "(:book_id, :trade_id, :exchange, :tradingsymbol, :product, :instrument_token, :option_type, :side, "
                ":strike, :quantity, :lot_size, :entry_premium, :tick_size)", {**leg, "book_id": book_id},
            )
            conn.execute(
                "UPDATE live_trades SET leg_group_id=? WHERE id=?",
                (f"{BOOK_GROUP_PREFIX}{book_id}", leg["trade_id"]),
            )
    return book_id


def get_book(book_id: int) -> tuple[dict, list[dict]]:
    with get_conn(read_only=True) as conn:
        book = conn.execute("SELECT * FROM direct_kite_books WHERE id=?", (book_id,)).fetchone()
        if book is None:
            raise BookSafetyError("Unknown Direct Kite book")
        legs = conn.execute(
            "SELECT * FROM direct_kite_book_legs WHERE book_id=? ORDER BY trade_id", (book_id,),
        ).fetchall()
    return dict(book), [dict(leg) for leg in legs]


def list_books(symbol: str | None = None) -> list[dict]:
    with get_conn(read_only=True) as conn:
        if symbol is not None:
            rows = conn.execute(
                "SELECT * FROM direct_kite_books WHERE symbol=? AND status IN ('OPEN','EXIT_PENDING')", (symbol,),
            )
        else:
            rows = conn.execute("SELECT * FROM direct_kite_books ORDER BY id DESC")
        return [dict(row) for row in rows]


def list_candidates() -> list[dict]:
    with get_conn(read_only=True) as conn:
        return [dict(row) for row in conn.execute(
            "SELECT id, symbol, expiry, strike, option_type, side, lots, lot_size "
            "FROM live_trades WHERE setup_type=? AND status='OPEN' AND trade_mode='LIVE' "
            "AND leg_group_id IS NULL ORDER BY symbol, expiry, id", (DIRECT_KITE,),
        )]


def leg_pnl(symbol: str, leg: dict, exit_price: float) -> float:
    lots = leg["quantity"] // leg["lot_size"]
    entry = leg["entry_premium"]
    gross = (exit_price - entry) * leg["quantity"] * (1 if leg["side"] == "BUY" else -1)
    return gross - _calc_transaction_costs(
        leg["option_type"], leg["side"], entry, 0, exit_price, 0, leg["lot_size"], lots, symbol,
    )


def evaluate_book(book: dict, legs: list[dict], close_prices: dict[str, float], market_state: dict,
                  cfg: dict, now: datetime, *, ai_advice: dict | None = None) -> tuple[ExitDecision, float]:
    risk = payoff(legs)
    pnl = sum(leg_pnl(book["symbol"], leg, leg["exit_premium"] if leg["exit_filled"] else
                      close_prices[leg["tradingsymbol"]]) for leg in legs)
    live_legs = [
        {**leg, "lots": leg["quantity"] - leg["exit_filled"], "expiry": book["expiry"], "status": "OPEN"}
        for leg in legs if leg["exit_filled"] < leg["quantity"]
    ]
    basis = min(risk.net_credit, risk.max_profit) if risk.net_credit > 0 and risk.max_profit is not None else (
        risk.net_credit if risk.net_credit > 0 else risk.max_profit or 0.0
    )
    stop = min(book["stop_rupees"], risk.max_loss) if risk.max_loss and risk.covered else book["stop_rupees"]
    strategy = "DIRECT_KITE"
    if len(legs) == 2 and legs[0]["quantity"] == legs[1]["quantity"]:
        low, high = sorted(legs, key=lambda leg: leg["strike"])
        if low["side"] != high["side"] and low["option_type"] == high["option_type"]:
            strategy = "BULL_SPREAD" if low["side"] == "BUY" else "BEAR_SPREAD"
    return evaluate_exit_priority(
        {**book, "strategy_type": strategy, "opened_at": book["confirmed_at"]},
        live_legs, {**market_state, "total_pnl": pnl}, cfg, now,
        ai_verdict=ai_advice,
        book_risk=BookExitRisk(risk.covered, stop, basis, risk.max_profit),
    ), pnl
