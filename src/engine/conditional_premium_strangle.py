"""Standalone intraday option strategy with hedge-first fills."""
from __future__ import annotations

import json
import logging
import math
import threading
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, TypedDict
from uuid import uuid4

from config.runtime_config import CPS_SYMBOLS, get_cps_settings, load_runtime_config
from config.settings import IST, LOT_SIZES, MAX_DAILY_LOSS_RUPEES
from config.symbol_classes import get_kite_exchange, get_strike_step
from src.engine.strategy_registry import get_cps_execution_mode
from src.models.schema import get_conn

log = logging.getLogger(__name__)
SYMBOL = "SENSEX"
WIDTH = 6 * get_strike_step(SYMBOL)
MIN_NET_CREDIT_FRACTION = 0.30
FIRST_ENTRY = time(9, 20)
LAST_ENTRY = time(14, 40)
FLATTEN_AT = time(15, 10)
TERMINAL = {"COMPLETE", "CANCELLED", "REJECTED"}
_LOCKS = {symbol: threading.Lock() for symbol in CPS_SYMBOLS}


class Contract(TypedDict):
    side: str
    strike: float
    name: str
    token: int
    lot: int
    tick: float


class Order(TypedDict):
    contract: Contract
    quantity: int  # Positive buys, negative sells
    entry: bool
    minimum: float  # Minimum short entry price, zero for other orders
    maximum: float  # Maximum hedge entry price, zero when unset


class Position(TypedDict):
    contract: Contract
    quantity: int
    average: float


class Pending(TypedDict):
    short: float
    limit: float


class Intent(TypedDict):
    order: Order
    tag: str
    order_id: str


class Fill(TypedDict):
    order: Order
    order_id: str
    tag: str
    quantity: int
    price: float
    at: str


class State(TypedDict):
    armed: dict[str, Pending]
    positions: dict[str, Position]
    queue: list[Order]
    intent: Intent | None
    credits: dict[str, float]
    rolled: list[str]
    moved_pending: bool
    first_fill_at: str
    anchor: float
    last_scan: str
    flatten: bool
    reason: str
    account: str
    plan_until: str
    fills: list[Fill]


@dataclass
class Cycle:
    session: str
    expiry: str
    mode: str
    version: int
    realised: float
    state: State
    status: str = "ACTIVE"
    symbol: str = SYMBOL

    @property
    def width(self) -> int:
        return 6 * get_strike_step(self.symbol)

    def save(self) -> None:
        with get_conn() as conn:
            updated = conn.execute(
                """UPDATE conditional_premium_cycles
                   SET state_json=?, status=?, realised_pnl=?, updated_at=?, version=version+1
                   WHERE session_date=? AND symbol=? AND version=?""",
                (json.dumps(self.state, allow_nan=False), self.status, self.realised,
                 datetime.now(IST).isoformat(), self.session, self.symbol, self.version),
            )
            if updated.rowcount != 1:
                raise RuntimeError("CPS state changed in another process")
        self.version += 1


def _load_cycle(today: str, symbol: str = SYMBOL) -> Cycle | None:
    with get_conn(read_only=True) as conn:
        row = conn.execute(
            """SELECT * FROM conditional_premium_cycles WHERE symbol=?
               AND (status='ACTIVE' OR session_date=?)
               ORDER BY (status='ACTIVE') DESC, session_date LIMIT 1""", (symbol, today),
        ).fetchone()
    if row:
        return Cycle(row["session_date"], row["expiry"], row["mode"], row["version"],
                     row["realised_pnl"], json.loads(row["state_json"]), row["status"], row["symbol"])
    return None


def scan_symbols(config: dict) -> list[str]:
    """Include Paper routes and active cycles that still need quotes."""
    try:
        with get_conn(read_only=True) as conn:
            active = {row["symbol"] for row in conn.execute(
                "SELECT DISTINCT symbol FROM conditional_premium_cycles WHERE status='ACTIVE'"
            )}
    except Exception:
        log.exception("Could not read active CPS cycles")
        active = set()
    return [symbol for symbol in CPS_SYMBOLS
            if symbol in active or get_cps_execution_mode(config, symbol) == "paper"]


def latest_status() -> dict[str, Any]:
    cycles = []
    with get_conn(read_only=True) as conn:
        for symbol in CPS_SYMBOLS:
            row = conn.execute(
                """SELECT * FROM conditional_premium_cycles WHERE symbol=?
                   ORDER BY (status='ACTIVE') DESC, session_date DESC LIMIT 1""", (symbol,),
            ).fetchone()
            if row:
                state: State = json.loads(row["state_json"])
                cycles.append({
                    "symbol": symbol, "session_date": row["session_date"], "expiry": row["expiry"],
                    "status": row["status"], "mode": row["mode"], "reason": state["reason"],
                    "armed": state["armed"], "open_legs": len(state["positions"]),
                    "reconciling_order": state["intent"] is not None,
                    "realised_pnl": round(row["realised_pnl"], 2),
                })
    sensex_status = next((cycle for cycle in cycles if cycle["symbol"] == SYMBOL), {})
    return {**sensex_status, "cycles": cycles}


def _positive(value: object) -> float:
    try:
        number = float(str(value))
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) and number > 0 else 0.0


def _delta(quote: dict[str, Any]) -> float:
    try:
        finite_delta = abs(float(quote.get("delta") or 0))
    except (TypeError, ValueError):
        return 0.0
    return finite_delta if 0 < finite_delta <= 1 else 0.0


Chain = dict[tuple[str, float], dict[str, Any]]


def _wing(side: str, strike: float, width: int = WIDTH) -> float:
    return strike + width if side == "CE" else strike - width


def _select(chain: Chain, side: str, spot: float, outward_of: float | None = None, *, width: int = WIDTH) -> float | None:
    eligible = []
    for (right, strike), quote in chain.items():
        hedge = chain.get((side, _wing(side, strike, width)), {})
        delta = _delta(quote)
        direction = 1 if side == "CE" else -1
        if (right == side and (strike - spot) * direction > 0
                and (outward_of is None or (strike - outward_of) * direction > 0)
                and 0.25 <= delta <= 0.30 and _positive(quote.get("ltp"))
                and _positive(quote.get("bid")) and _positive(hedge.get("ask"))):
            eligible.append((abs(delta - 0.275), strike))
    return min(eligible)[1] if eligible else None


def _pending(chain: Chain, side: str, strike: float) -> Pending:
    return {"short": strike, "limit": _positive(chain[(side, strike)].get("ltp")) * 1.5}


def _start(today: str, expiry: str, mode: str, spot: float, scan: str, chain: Chain, symbol: str = SYMBOL) -> Cycle | None:
    armed: dict[str, Pending] = {}
    width = 6 * get_strike_step(symbol)
    for side in ("CE", "PE"):
        strike = _select(chain, side, spot, width=width)
        if strike is None:
            return None
        armed[side] = _pending(chain, side, strike)
    state: State = {
        "armed": armed, "positions": {}, "queue": [], "intent": None, "credits": {},
        "rolled": [], "moved_pending": False, "first_fill_at": "", "anchor": spot,
        "last_scan": scan, "flatten": False, "reason": "Both entry limits armed",
        "account": "", "plan_until": "", "fills": [],
    }
    with get_conn() as conn:
        inserted = conn.execute(
            """INSERT OR IGNORE INTO conditional_premium_cycles
               (session_date, symbol, mode, expiry, status, updated_at, state_json)
               VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?)""",
            (today, symbol, mode, expiry, scan, json.dumps(state, allow_nan=False)),
        ).rowcount
    return Cycle(today, expiry, mode, 0, 0.0, state, symbol=symbol) if inserted else None


def _contract(cycle: Cycle, side: str, strike: float) -> Contract:
    if cycle.mode == "paper":
        from src.engine.trade_plan import TICK_SIZES

        return {"side": side, "strike": strike, "name": f"{side}:{strike:g}",
                "token": 0, "lot": LOT_SIZES[cycle.symbol], "tick": TICK_SIZES.get(cycle.symbol, 0.05)}
    from src.engine.symbol_resolver import resolve_instrument

    data = resolve_instrument(cycle.symbol, cycle.expiry, strike, side) or {}
    if (data.get("name") != cycle.symbol or data.get("expiry") != cycle.expiry or data.get("strike") != strike
            or data.get("instrument_type") != side or not data.get("tradingsymbol")
            or not _positive(data.get("instrument_token")) or not _positive(data.get("lot_size"))
            or not _positive(data.get("tick_size"))):
        raise RuntimeError(f"CPS could not verify the exact {cycle.expiry} {strike:g} {side} contract")
    return {"side": side, "strike": strike, "name": str(data["tradingsymbol"]),
            "token": int(data["instrument_token"]), "lot": int(data["lot_size"]), "tick": float(data["tick_size"])}


def _spread(cycle: Cycle, side: str, strike: float, limit: float) -> list[Order]:
    short = _contract(cycle, side, strike)
    hedge = _contract(cycle, side, _wing(side, strike, cycle.width))
    if short["lot"] != hedge["lot"]:
        raise RuntimeError("CPS lot sizes differ within the same expiry")
    minimum = round(math.ceil(limit / short["tick"] - 1e-9) * short["tick"], 8)
    return [
        {"contract": hedge, "quantity": hedge["lot"], "entry": True, "minimum": 0.0, "maximum": 0.0},
        {"contract": short, "quantity": -short["lot"], "entry": True, "minimum": minimum, "maximum": 0.0},
    ]


def _closing_orders(cycle: Cycle, side: str | None = None) -> list[Order]:
    positions = sorted(cycle.state["positions"].values(), key=lambda p: p["quantity"])
    return [
        {"contract": p["contract"], "quantity": -p["quantity"], "entry": False, "minimum": 0.0, "maximum": 0.0}
        for p in positions if side is None or p["contract"]["side"] == side
    ]


def _fill(cycle: Cycle, order: Order, filled: int, price: float, now: datetime) -> None:
    if filled:
        contract = order["contract"]
        key = contract["name"]
        position = cycle.state["positions"].get(key)
        quantity = filled if order["quantity"] > 0 else -filled
        if order["entry"]:
            if position:
                raise RuntimeError("CPS entry would add to existing inventory")
            cycle.state["positions"][key] = {"contract": contract, "quantity": quantity, "average": price}
            if quantity < 0 and filled == abs(order["quantity"]):
                side = contract["side"]
                hedge_price = next(
                    leg["average"] for leg in cycle.state["positions"].values()
                    if leg["contract"]["side"] == side and leg["quantity"] == filled
                )
                cycle.state["credits"].setdefault(side, (price - hedge_price) * filled)
                if not cycle.state["first_fill_at"]:
                    cycle.state["first_fill_at"] = now.isoformat()
        else:
            if not position or abs(position["quantity"]) < filled or position["quantity"] * quantity >= 0:
                raise RuntimeError("CPS fill does not reduce recorded inventory")
            cycle.realised += quantity * (position["average"] - price)
            position["quantity"] += quantity
            if not position["quantity"]:
                del cycle.state["positions"][key]
        intent = cycle.state["intent"]
        cycle.state["fills"].append({
            "order": order, "order_id": intent["order_id"] if intent else "",
            "tag": intent["tag"] if intent else "", "quantity": quantity, "price": price, "at": now.isoformat(),
        })
    cycle.state["intent"] = None
    cycle.state["queue"].pop(0)
    if filled != abs(order["quantity"]):
        _flatten(cycle, "Order did not fill in full. Reducing recorded exposure")
    cycle.save()


def _flatten(cycle: Cycle, reason: str) -> None:
    state = cycle.state
    state["flatten"] = True
    state["reason"] = reason
    state["armed"].clear()
    if state["intent"] is None:
        state["queue"] = _closing_orders(cycle)


def _broker(cycle: Cycle) -> Any:
    from src.engine.direct_kite_books import account_id
    from src.engine.live_trading import get_kite_client

    kite = get_kite_client()
    if kite is None:
        raise RuntimeError("CPS Kite session unavailable")
    account = account_id(kite)
    if cycle.state["account"] and cycle.state["account"] != account:
        raise RuntimeError("CPS Kite account changed during an active cycle")
    if not cycle.state["account"]:
        cycle.state["account"] = account
        cycle.save()
    return kite


def _broker_orders(kite: Any) -> list[dict[str, Any]]:
    orders = kite.orders()
    if not isinstance(orders, list):
        raise RuntimeError("CPS cannot reconcile the Kite order book")
    return orders


def _reconcile(kite: Any, cycle: Cycle, now: datetime) -> bool:
    intent = cycle.state["intent"]
    if intent is None:
        return True
    if intent["order_id"]:
        history = kite.order_history(intent["order_id"])
        matches = history[-1:] if isinstance(history, list) else []
    else:
        matches = [record for record in _broker_orders(kite) if record.get("tag") == intent["tag"]]
    if len(matches) != 1:
        raise RuntimeError(f"CPS broker result unresolved for order tag {intent['tag']}")
    record = matches[0]
    order = intent["order"]
    quantity = abs(order["quantity"])
    broker_id = str(record.get("order_id") or "")
    if (not broker_id or (intent["order_id"] and broker_id != intent["order_id"])
            or record.get("tag") != intent["tag"] or record.get("exchange") != get_kite_exchange(cycle.symbol)
            or record.get("tradingsymbol") != order["contract"]["name"] or record.get("product") != "NRML"
            or record.get("transaction_type") != ("BUY" if order["quantity"] > 0 else "SELL")
            or int(record.get("quantity") or 0) != quantity):
        raise RuntimeError(f"CPS order identity mismatch for tag {intent['tag']}")
    if record.get("status") not in TERMINAL:
        return False
    filled = int(record.get("filled_quantity") or 0)
    price = _positive(record.get("average_price"))
    if (not 0 <= filled <= quantity or (filled and not price)
            or (record.get("status") == "COMPLETE" and filled != quantity)):
        raise RuntimeError("CPS order has invalid fill details")
    intent["order_id"] = broker_id
    _fill(cycle, order, filled, price, now)
    return True


def _check_inventory(kite: Any, cycle: Cycle, orders: list[Order]) -> None:
    net = kite.positions().get("net")
    if not isinstance(net, list):
        raise RuntimeError("CPS Kite inventory unavailable")
    expected = {name: p["quantity"] for name, p in cycle.state["positions"].items()}
    touched = {o["contract"]["name"] for o in orders} | expected.keys()
    actual = {name: 0 for name in touched}
    exchange = get_kite_exchange(cycle.symbol)
    for position in net:
        name = position.get("tradingsymbol")
        if position.get("exchange") == exchange and name in touched:
            quantity = int(position["quantity"])
            if quantity and position.get("product") != "NRML":
                raise RuntimeError(f"CPS found another product position on {name}")
            actual[name] += quantity
    if any(actual[name] != expected.get(name, 0) for name in touched):
        raise RuntimeError("CPS Kite inventory differs from the recorded strategy positions")
    if any(record.get("exchange") == exchange and record.get("tradingsymbol") in touched
           and record.get("status") not in TERMINAL for record in _broker_orders(kite)):
        raise RuntimeError("CPS found a working broker order on a strategy contract")


def _prices(kite: Any, orders: list[Order], now: datetime, chain: Chain, symbol: str) -> list[float]:
    if kite is None:
        return [_positive(chain.get((o["contract"]["side"], o["contract"]["strike"]), {}).get(
            "ask" if o["quantity"] > 0 else "bid")) for o in orders]
    from src.engine.direct_kite_book_exit import closing_prices

    legs = [{
        "exchange": get_kite_exchange(symbol), "tradingsymbol": o["contract"]["name"], "instrument_token": o["contract"]["token"],
        "side": "SELL" if o["quantity"] > 0 else "BUY", "quantity": abs(o["quantity"]), "exit_filled": 0,
    } for o in orders]
    if len({leg["tradingsymbol"] for leg in legs}) < len(legs):
        return [closing_prices(kite, [leg], now)[leg["tradingsymbol"]] for leg in legs]
    prices = closing_prices(kite, legs, now)
    return [prices[o["contract"]["name"]] for o in orders]


def _authorized(expiry: str, entry: bool, symbol: str) -> None:
    from src.engine.broker_gate import authorize_broker_execution

    if entry:
        raise RuntimeError("CPS Live entry disabled")
    auth = authorize_broker_execution(
        symbol, "EXIT", {"expiry": expiry, "strategy": "CPS"},
        require_kill_switch_read=True,
    )
    if not auth.is_authorized or auth.is_shadow:
        raise RuntimeError(auth.reason)


def _order_args(order: Order, price: float, symbol: str) -> dict[str, Any]:
    return {"exchange": get_kite_exchange(symbol), "tradingsymbol": order["contract"]["name"],
            "transaction_type": "BUY" if order["quantity"] > 0 else "SELL",
            "quantity": abs(order["quantity"]), "variety": "regular", "product": "NRML",
            "order_type": "LIMIT", "price": price}


def _advance(cycle: Cycle, kite: Any, now: datetime, chain: Chain, allow_entry: bool) -> None:
    state = cycle.state
    if state["intent"] is not None and not _reconcile(kite, cycle, now):
        return
    if state["flatten"]:
        state["queue"] = _closing_orders(cycle)
    # A queued entry may resume only inside its original quote window.
    if not allow_entry and any(order["entry"] for order in state["queue"]):
        _flatten(cycle, "Interrupted entry or roll")
        cycle.save()
    while state["queue"]:
        order = state["queue"][0]
        if order["entry"] and order["quantity"] < 0:
            contract = order["contract"]
            delta = _delta(chain.get((contract["side"], contract["strike"]), {}))
            if not 0.25 <= delta <= 0.30:
                _fill(cycle, order, 0, 0.0, now)
                break
        if kite is not None:
            _authorized(cycle.expiry, order["entry"], cycle.symbol)
            _check_inventory(kite, cycle, [order])
        price = _prices(kite, [order], datetime.now(IST), chain, cycle.symbol)[0]
        if not price or price < order["minimum"] or (order["maximum"] and price > order["maximum"]):
            if order["entry"]:
                _fill(cycle, order, 0, 0.0, now)
            break
        if kite is None:
            _fill(cycle, order, abs(order["quantity"]), order["minimum"] or price, now)
        else:
            if order["minimum"]:
                price = order["minimum"]
            if order["maximum"]:
                price = order["maximum"]
            tag = "CPS" + uuid4().hex[:17]
            state["intent"] = {"order": order, "tag": tag, "order_id": ""}
            cycle.save()
            order_id = kite.place_order(**_order_args(order, price, cycle.symbol), validity="IOC", tag=tag)
            if order_id:
                state["intent"]["order_id"] = str(order_id)
                cycle.save()
            if not _reconcile(kite, cycle, now):
                return
        if state["flatten"] and not order["entry"] and order["contract"]["name"] in state["positions"]:
            break  # Never spin on a partial or rejected exit.
    if state["flatten"] and not state["positions"] and not state["intent"]:
        cycle.status = "CLOSED"
        cycle.save()


def _preflight(
    cycle: Cycle, kite: Any, plan: list[Order], now: datetime, chain: Chain, risk_limit: float,
) -> bool:
    if kite is not None:
        _authorized(cycle.expiry, True, cycle.symbol)
        _check_inventory(kite, cycle, plan)
    prices = _prices(kite, plan, now, chain, cycle.symbol)
    if any(not price or price < order["minimum"] for order, price in zip(plan, prices)):
        return False
    hedge, short = plan[-2:]
    credit = (short["minimum"] or prices[-1]) - prices[-2]
    width = abs(short["contract"]["strike"] - hedge["contract"]["strike"])
    if not width * MIN_NET_CREDIT_FRACTION <= credit < width:
        return False
    closing_pnl = sum(
        o["quantity"] * (cycle.state["positions"][o["contract"]["name"]]["average"] - price)
        for o, price in zip(plan[:-2], prices[:-2])
    )
    if (width - credit) * hedge["contract"]["lot"] - cycle.realised - closing_pnl > risk_limit:
        return False
    if kite is not None:
        basket = [_order_args(o, o["minimum"] or p, cycle.symbol) for o, p in zip(plan, prices)]
        margins = kite.basket_order_margins(basket, consider_positions=True)
        amounts = [_positive(margins.get(phase, {}).get("total")) for phase in ("initial", "final")]
        available = _positive(kite.margins("equity").get("net"))
        if not amounts[0] or max(amounts) > available:
            return False
    hedge["maximum"] = prices[-2]
    short["minimum"] = short["minimum"] or prices[-1]
    return True


def _evaluate(
    cycle: Cycle, kite: Any, now: datetime, chain: Chain, spot: float,
    entry_allowed: bool, new_scan: bool, regime: str, pending_mode: str, rolls: bool, risk_limit: float,
) -> None:
    state = cycle.state
    closing = _closing_orders(cycle)
    if closing:
        if any(o["quantity"] > 0 and _delta(
            chain.get((o["contract"]["side"], o["contract"]["strike"]), {})
        ) >= 0.50 for o in closing):
            _flatten(cycle, "Short delta reached 0.50")
            cycle.save()
            _advance(cycle, kite, now, chain, False)
            return
        prices = _prices(kite, closing, now, chain, cycle.symbol)
        if any(not price for price in prices):
            return
        pnl = cycle.realised + sum(
            order["quantity"] * (state["positions"][order["contract"]["name"]]["average"] - price)
            for order, price in zip(closing, prices)
        )
        credit = sum(state["credits"].values())
        if credit and (pnl <= -min(risk_limit, 0.5 * credit)
                       or pnl >= credit * (0.4 if len(state["credits"]) == 2 else 0.35)):
            _flatten(cycle, "Strategy stop or profit target")
            cycle.save()
            _advance(cycle, kite, now, chain, False)
            return
    if not new_scan or not entry_allowed:
        return
    if rolls and regime in ("RANGE", "TRENDING_UP", "TRENDING_DOWN"):
        for order in closing:
            contract = order["contract"]
            side, strike = contract["side"], contract["strike"]
            quote = chain.get((side, strike), {})
            delta = _delta(quote)
            if order["quantity"] <= 0 or side in state["rolled"] or delta < 0.35:
                continue
            replacement = _select(chain, side, spot, outward_of=strike, width=cycle.width)
            if replacement is None:
                continue
            plan = _closing_orders(cycle, side) + _spread(cycle, side, replacement, 0.0)
            if _preflight(cycle, kite, plan, now, chain, risk_limit):
                state["rolled"].append(side)
                state["queue"] = plan
                state["plan_until"] = (now + timedelta(seconds=60)).isoformat()
                state["reason"] = f"Rolling tested {side} to {replacement:g} in the same expiry"
                cycle.save()
                _advance(cycle, kite, now, chain, True)
                return
    if regime != "RANGE":
        return
    first = state["first_fill_at"]
    if (first and state["armed"] and pending_mode == "dynamic" and not state["moved_pending"]
            and abs(spot - state["anchor"]) >= 2 * get_strike_step(cycle.symbol)
            and (now - datetime.fromisoformat(first)).total_seconds() >= 900):
        side = next(iter(state["armed"]))
        strike = _select(chain, side, spot, width=cycle.width)
        if strike is not None and strike != state["armed"][side]["short"]:
            state["armed"][side] = _pending(chain, side, strike)
            state["moved_pending"] = True
            state["reason"] = f"Rearmed pending {side} at {strike:g}"
            cycle.save()
            return  # A newly armed order can fill starting with the next scan.
    for side, pending in state["armed"].items():
        strike, minimum = pending["short"], pending["limit"]
        quote = chain.get((side, strike), {})
        delta = _delta(quote)
        if (_positive(quote.get("bid")) < minimum or not 0.25 <= delta <= 0.30
                or (side == "CE" and strike <= spot) or (side == "PE" and strike >= spot)):
            continue
        plan = _spread(cycle, side, strike, minimum)
        if _preflight(cycle, kite, plan, now, chain, risk_limit):
            del state["armed"][side]
            state["queue"] = plan
            state["plan_until"] = (now + timedelta(seconds=60)).isoformat()
            state["reason"] = f"Entering hedged {side} side"
            cycle.save()
            _advance(cycle, kite, now, chain, True)
            return  # Reassess both sides on the next scan.


def run_cycle(
    context: dict[str, Any] | None = None, fetched_at: str | datetime | None = None, *, symbol: str = SYMBOL,
) -> None:
    """Process a fresh scan, or manage existing Live risk with current broker quotes."""
    lock = _LOCKS.get(symbol)
    if lock is None or not lock.acquire(blocking=False):
        return
    try:
        _run_cycle(context or {}, fetched_at, symbol=symbol)
    except Exception as error:
        log.warning("CPS %s did not advance: %s", symbol, error)
    finally:
        lock.release()


def _run_cycle(context: dict[str, Any], fetched_at: str | datetime | None, *, symbol: str = SYMBOL) -> None:
    from config.symbol_classes import is_market_open
    from src.engine.time_guards import is_trading_allowed_now

    now = datetime.now(IST)
    if symbol not in CPS_SYMBOLS or not is_market_open(symbol, now):
        return
    today = now.date().isoformat()
    config = load_runtime_config()
    _, _, pending_mode, rolls = get_cps_settings(config, symbol)
    route = get_cps_execution_mode(config, symbol)
    cycle = _load_cycle(today, symbol)
    if (cycle is None and (route == "off" or fetched_at is None)) or (cycle and cycle.status == "CLOSED"):
        return

    stamp = datetime.fromisoformat(fetched_at) if isinstance(fetched_at, str) else fetched_at
    fresh = bool(stamp and stamp.tzinfo and -5 <= (now - stamp).total_seconds() <= 120)
    scan = stamp.astimezone(IST).isoformat() if fresh and stamp else ""
    expiry = str(context.get("current_expiry") or context.get("expiry") or "")
    spot = _positive(context.get("underlying_price") or (context.get("oc_data") or {}).get("underlying_price"))
    same_expiry = cycle is None or cycle.expiry == expiry
    chain: Chain = {
        (str(row.get("option_type")), _positive(row.get("strike"))): row
        for row in context.get("current_expiry_option_rows", [])
        if row.get("expiry") in (None, "", expiry)
    } if fresh and same_expiry and context.get("cps_fresh_monitor") is True else {}
    can_enter = bool(
        chain and spot and route == "paper"
        and FIRST_ENTRY <= now.time() < LAST_ENTRY and date.fromisoformat(expiry) > now.date()
        and is_trading_allowed_now(symbol, expiry, skip_opening_noise=True)[0]
    )
    regime = str(context.get("market_regime") or "")
    range_entry = can_enter and regime == "RANGE"
    if cycle is None:
        if range_entry:
            _start(today, expiry, route, spot, scan, chain, symbol)
        return

    state = cycle.state
    new_scan = bool(chain and scan > state["last_scan"])
    changed = new_scan
    if new_scan:
        state["last_scan"] = scan
    if route != cycle.mode or now.time() >= LAST_ENTRY:
        changed = changed or bool(state["armed"])
        state["armed"].clear()
    if not state["flatten"] and (now.time() >= FLATTEN_AT or cycle.session != today):
        _flatten(cycle, "Intraday cutoff or previous session")
        changed = True
    if date.fromisoformat(cycle.expiry) < now.date() and (state["positions"] or state["intent"]):
        raise RuntimeError("CPS has unresolved inventory after expiry. Reconcile in Kite")
    if changed:
        cycle.save()
    if not (state["positions"] or state["intent"] or state["queue"] or state["armed"]):
        cycle.status = "CLOSED"
        cycle.save()
        return
    if cycle.mode == "paper" and not chain:
        return
    if cycle.mode == "broker" and not (state["positions"] or state["intent"] or state["queue"]
                                       or (new_scan and range_entry)):
        return
    kite = _broker(cycle) if cycle.mode == "broker" else None
    if state["intent"] or state["queue"] or state["flatten"]:
        resume_entry = bool(
            can_enter and route == cycle.mode == "paper" and state["plan_until"]
            and now < datetime.fromisoformat(state["plan_until"]) and now.time() < LAST_ENTRY
        )
        _advance(cycle, kite, now, chain, resume_entry)
        return
    risk = _positive(config.get("live_max_daily_loss_rupees") or MAX_DAILY_LOSS_RUPEES)
    _evaluate(cycle, kite, now, chain, spot, can_enter and route == cycle.mode,
              new_scan, regime, pending_mode, rolls, risk)
