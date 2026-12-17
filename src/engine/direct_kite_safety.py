"""Authorization and broker checks for standalone Direct Kite positions."""

import math

DIRECT_KITE = "DIRECT_KITE"
_EXIT_PRODUCTS = {"NRML", "MIS"}
_TERMINAL_ORDERS = {"COMPLETE", "CANCELLED", "REJECTED"}


def direct_exit_enabled(trade: dict, config: dict) -> bool:
    if trade.get("setup_type") != DIRECT_KITE:
        return True
    approved_ids = config.get("direct_kite_standalone_exit_trade_ids", [])
    return (
        config.get("manage_direct_kite_positions") is True
        and isinstance(approved_ids, list)
        and type(trade.get("id")) is int
        and any(type(trade_id) is int and trade_id == trade["id"] for trade_id in approved_ids)
        and trade.get("trade_mode") == "LIVE"
        and not trade.get("leg_group_id")
    )


def broker_exit_product(
    kite, *, symbol: str, exchange: str, tradingsymbol: str, side: str, quantity: int
) -> str:
    """Require the expected signed quantity and an unambiguous standalone position."""
    payload = kite.positions()
    positions = payload.get("net") if isinstance(payload, dict) else None
    if not isinstance(positions, list) or side not in {"BUY", "SELL"} or quantity <= 0:
        raise RuntimeError("Cannot verify Direct Kite exit from broker positions")
    active = [row for row in positions if int(row["quantity"]) != 0]
    peers = [row for row in active if str(row.get("tradingsymbol") or "").startswith(symbol)]
    expected = quantity if side == "BUY" else -quantity
    if len(peers) != 1:
        raise RuntimeError("Direct Kite exit requires a standalone broker position")
    position = peers[0]
    product = position.get("product")
    if (
        position.get("exchange") != exchange
        or position.get("tradingsymbol") != tradingsymbol
        or product not in _EXIT_PRODUCTS
        or int(position["quantity"]) != expected
    ):
        raise RuntimeError("Direct Kite position does not match contract, product, direction or quantity")
    orders = kite.orders()
    if not isinstance(orders, list) or any(
        str(order.get("tradingsymbol") or "").startswith(symbol)
        and order.get("status") not in _TERMINAL_ORDERS
        for order in orders
    ):
        raise RuntimeError("Cannot verify absence of working orders for Direct Kite exit")
    triggers = kite.get_gtts()
    if not isinstance(triggers, list) or any(
        str((trigger.get("condition") or {}).get("tradingsymbol") or "").startswith(symbol)
        and trigger.get("status") in {"active", "triggered"}
        for trigger in triggers
    ):
        raise RuntimeError("Cannot verify absence of GTTs for Direct Kite exit")
    return product


def futures_exit_quote(kite, trade: dict) -> float | None:
    """Get the held future's price, never a spot or front-month substitute."""
    from config.symbol_classes import get_kite_exchange
    from src.engine.symbol_resolver import get_expiry_for_tradingsymbol, resolve_instrument

    if kite is None:
        return None
    try:
        resolved = resolve_instrument(trade["symbol"], trade["expiry"], 0.0, "FUT")
        if not resolved or get_expiry_for_tradingsymbol(resolved["tradingsymbol"]) != trade["expiry"]:
            return None
        key = f'{get_kite_exchange(trade["symbol"])}:{resolved["tradingsymbol"]}'
        price = float(kite.ltp(key)[key]["last_price"])
        return price if math.isfinite(price) and price > 0 else None
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    except Exception:
        import logging

        logging.getLogger(__name__).warning("Direct Kite futures quote unavailable", exc_info=True)
        return None


def effective_exit_limits(trade: dict) -> tuple[float, float]:
    if trade.get("setup_type") == DIRECT_KITE and trade.get("option_type") == "FUT":
        return float(trade.get("sl_underlying") or 0), float(trade.get("target_underlying") or 0)
    return float(trade.get("sl_premium") or 0), float(trade.get("target_premium") or 0)
