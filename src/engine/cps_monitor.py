"""Refresh CPS Paper quotes independently of the main scan scheduler."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime

from config.runtime_config import CPS_SYMBOLS, load_runtime_config
from config.settings import IST
from config.symbol_classes import get_kite_exchange, get_strike_step, is_market_open
from src.engine import conditional_premium_strangle as cps
from src.engine.direct_kite_book_exit import _fresh_quote
from src.engine.regime_detector import detect_market_regime
from src.fetchers.kite_fetcher import get_kite_data_client
from src.models.schema import get_conn

log = logging.getLogger(__name__)
_quote_lock = threading.Lock()
_last_quote_request = 0.0


def _quote(kite, keys: list[str]) -> dict:
    """Pace CPS requests across symbols to avoid concurrent quote bursts."""
    global _last_quote_request
    with _quote_lock:
        delay = 0.4 - (time.monotonic() - _last_quote_request)
        if delay > 0:
            time.sleep(delay)
        _last_quote_request = time.monotonic()
        return kite.quote(keys)


def _fresh_regime(symbol: str, now: datetime) -> str:
    # The regime detector otherwise admits scan history from previous sessions.
    try:
        with get_conn(read_only=True) as conn:
            row = conn.execute(
                "SELECT fetched_at FROM scan_summaries WHERE symbol=? "
                "AND (is_fallback IS NULL OR is_fallback=0) ORDER BY fetched_at DESC LIMIT 1",
                (symbol,),
            ).fetchone()
        stamp = datetime.fromisoformat(str(row["fetched_at"]).replace("Z", "+00:00")) if row else None
        if stamp is None or stamp.tzinfo is None:
            return "NO_TRADE"
        age = (now - stamp).total_seconds()
        if not 0 <= age <= 1800 or stamp.astimezone(IST).date() != now.date():
            return "NO_TRADE"
        return detect_market_regime(symbol)
    except Exception:
        log.exception("CPS %s regime unavailable", symbol)
        return "NO_TRADE"

_SPOT_KEYS = {
    "NIFTY": "NSE:NIFTY 50",
    "BANKNIFTY": "NSE:NIFTY BANK",
    "FINNIFTY": "NSE:NIFTY FIN SERVICE",
    "SENSEX": "BSE:SENSEX",
}


def _snapshot(symbol: str, cycle: cps.Cycle | None) -> dict | None:
    client = get_kite_data_client()
    kite = client.kite
    if kite is None:
        return None
    exchange = get_kite_exchange(symbol)
    instruments = client.get_instruments(exchange)
    today = datetime.now(IST).date().isoformat()
    options = [i for i in instruments if i.get("name") == symbol
               and i.get("instrument_type") in ("CE", "PE") and (i.get("expiry") or "") >= today]
    if not options:
        return None
    expiry = cycle.expiry if cycle else min(i["expiry"] for i in options)
    options = [i for i in options if i.get("expiry") == expiry]
    if not options:
        return None
    spot_key = _SPOT_KEYS.get(symbol)
    if not spot_key:
        futures = [i for i in instruments if i.get("name") == symbol and i.get("instrument_type") == "FUT"
                   and (i.get("expiry") or "") >= today]
        future = client._match_mcx_future(futures, target_expiry=expiry)
        if not future:
            return None
        spot_key = f"{exchange}:{future['tradingsymbol']}"
    underlying = _quote(kite, [spot_key]).get(spot_key, {})
    now = datetime.now(IST)
    if not _fresh_quote(underlying, now):
        return None
    spot = cps._positive(underlying.get("last_price"))
    if not spot:
        return None
    required = set()
    if cycle:
        for pending in cycle.state["armed"].values():
            required.add(float(pending["short"]))
            required.add(float(pending["short"]) - cycle.width)
            required.add(float(pending["short"]) + cycle.width)
        required.update(float(position["contract"]["strike"]) for position in cycle.state["positions"].values())
    selected = [i for i in options if abs(float(i.get("strike") or 0) - spot) <= 20 * get_strike_step(symbol)
                or float(i.get("strike") or 0) in required]
    rows = []
    for start in range(0, len(selected), 250):
        group = selected[start:start + 250]
        keys = [f"{exchange}:{i['tradingsymbol']}" for i in group]
        quotes = _quote(kite, keys)
        now = datetime.now(IST)
        for instrument, key in zip(group, keys):
            quote = quotes.get(key, {})
            if (not _fresh_quote(quote, now)
                    or quote.get("instrument_token") != instrument.get("instrument_token")):
                continue
            depth = quote.get("depth") or {}
            buys, sells = depth.get("buy") or [], depth.get("sell") or []
            ltp = cps._positive(quote.get("last_price"))
            strike = float(instrument["strike"])
            right = instrument["instrument_type"]
            greeks = client._greeks_calc.calculate_greeks(
                underlying_price=spot, strike_price=strike, option_price=ltp,
                expiry_date=expiry, option_type=right, exchange=exchange,
            ) if ltp and _fresh_quote({"timestamp": quote.get("last_trade_time")}, now) else {}
            rows.append({"expiry": expiry, "strike": strike, "option_type": right, "ltp": ltp,
                         "bid": cps._positive(buys[0].get("price")) if buys else 0,
                         "ask": cps._positive(sells[0].get("price")) if sells else 0,
                         "delta": greeks.get("delta", 0)})
    if not rows or not _fresh_quote(underlying, datetime.now(IST)):
        return None
    return {"cps_fresh_monitor": True, "current_expiry": expiry, "current_expiry_option_rows": rows, "underlying_price": spot,
            "market_regime": _fresh_regime(symbol, datetime.now(IST))}


def _monitor_symbol(symbol: str, stop: threading.Event) -> None:
    while not stop.is_set():
        started = datetime.now(IST)
        try:
            if is_market_open(symbol, started):
                config = load_runtime_config()
                cycle = cps._load_cycle(started.date().isoformat(), symbol)
                if cycle and cycle.mode == "broker":
                    cps.run_cycle(symbol=symbol)
                elif symbol in cps.scan_symbols(config):
                    context = _snapshot(symbol, cycle)
                    if context:
                        cps.run_cycle(context, datetime.now(IST), symbol=symbol)
        except Exception:
            log.exception("CPS %s quote monitoring failed", symbol)
        elapsed = (datetime.now(IST) - started).total_seconds()
        stop.wait(max(0.1, 15.0 - elapsed))


def start_monitor(stop: threading.Event) -> None:
    """Start a single independent monitoring loop for each CPS symbol."""
    for symbol in CPS_SYMBOLS:
        threading.Thread(target=_monitor_symbol, args=(symbol, stop), daemon=True,
                         name=f"cps-quotes-{symbol}").start()
