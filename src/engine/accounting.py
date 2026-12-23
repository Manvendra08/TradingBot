"""Centralized Accounting Engine for NSEBOT.

Provides a single source of truth for:
- Leg-level and book-level gross P&L (short and long options, futures).
- Indian exchange transaction costs (Brokerage, STT/CTT, Exchange charges, SEBI turnover fees, Stamp Duty, GST).
- Net realized P&L and net mark-to-market (MTM).
"""

from __future__ import annotations

from datetime import date
from math import isfinite
from typing import Any, Mapping

BSE_INDEX_SYMBOLS = frozenset({"SENSEX", "BANKEX", "SENSEX50"})
INDEX_SYMBOLS = BSE_INDEX_SYMBOLS | {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50"}
_STT_APR_2026 = date(2026, 4, 1)
_STT_OCT_2024 = date(2024, 10, 1)

MCX_COMMODITY_SYMBOLS = frozenset({
    "NATURALGAS", "NATGAS", "CRUDEOIL", "GOLD", "SILVER",
    "COPPER", "ZINC", "ALUMINIUM", "LEAD", "NICKEL", "MENTHA", "COTTON", "CPO"
})


def calculate_leg_pnl(
    entry_premium: float,
    current_or_exit_premium: float,
    side: str,
    lots: int,
    lot_size: int,
) -> float:
    """Calculate gross P&L for a single option leg.

    Short options (SELL):  (entry - exit) * lots * lot_size
    Long options (BUY):    (exit - entry) * lots * lot_size
    """
    entry = float(entry_premium or 0.0)
    current = float(current_or_exit_premium or 0.0)
    num_lots = int(lots or 0)
    size = int(lot_size or 0)
    s = str(side or "SELL").upper().strip()

    if s in ("SELL", "SHORT"):
        return round((entry - current) * num_lots * size, 2)
    return round((current - entry) * num_lots * size, 2)


def calculate_single_trade_pnl(
    option_type: str,
    side: str,
    entry_underlying: float,
    exit_underlying: float,
    entry_premium: float,
    exit_premium: float,
    lots: int,
    lot_size: int,
    symbol: str = "",
    *,
    settlement_intrinsic: float | None = None,
) -> tuple[float, float, float, float]:
    """Calculate single-leg trade gross points, gross rupees, net rupees, and transaction costs.

    Centralized mathematical formula for paper_trades and live_trades:
    - Options (CE/PE): Points = (entry - exit) for SELL, (exit - entry) for BUY.
    - Futures (FUT): Points = (entry - exit) for SELL, (exit - entry) for BUY.
    - Gross P&L (₹) = pnl_points * lot_size * lots.
    - Net P&L (₹) = gross_pnl_rupees - tx_cost.
    - For confirmed cash-settled index options use the settlement intrinsic value.

    Returns:
        tuple: (pnl_points, gross_pnl_rupees, net_pnl_rupees, tx_cost)
    """
    opt_type = str(option_type or "FUT").upper().strip()
    s = str(side or "BUY").upper().strip()
    num_lots = int(lots or 1)
    size = int(lot_size or 1)

    if opt_type in ("CE", "PE"):
        ep = float(entry_premium or 0.0)
        xp = settlement_intrinsic if settlement_intrinsic is not None else float(exit_premium or 0.0)
        pnl_points = (ep - xp) if s in ("SELL", "SHORT") else (xp - ep)
    else:
        eu = float(entry_underlying or 0.0)
        xu = float(exit_underlying or 0.0)
        pnl_points = (eu - xu) if s in ("SELL", "SHORT") else (xu - eu)

    gross_pnl_rupees = round(pnl_points * size * num_lots, 2)
    tx_cost = calculate_transaction_costs(
        option_type=opt_type,
        side=s,
        entry_premium=entry_premium,
        entry_underlying=entry_underlying,
        exit_premium=exit_premium,
        exit_underlying=exit_underlying,
        lot_size=size,
        lots=num_lots,
        symbol=symbol,
        settlement_intrinsic=settlement_intrinsic,
    )
    net_pnl_rupees = round(gross_pnl_rupees - tx_cost, 2)
    return round(pnl_points, 4), gross_pnl_rupees, net_pnl_rupees, tx_cost


def calculate_transaction_costs(
    option_type: str,
    side: str,
    entry_premium: float,
    entry_underlying: float,
    exit_premium: float,
    exit_underlying: float,
    lot_size: int,
    lots: int,
    symbol: str = "",
    *,
    entry_date: date | None = None,
    exit_date: date | None = None,
    settlement_intrinsic: float | None = None,
    include_entry_brokerage: bool = True,
) -> float:
    """Estimate Zerodha F&O fees, assuming one order per traded side.

    Uses published exchange charges and date-sensitive equity STT. Missing
    dates use the April 2026 STT rates. Estimates retain fractional tax before
    adding charges, whereas the broker reconciles and rounds the contract note.

    Pass settlement_intrinsic (per unit, zero when worthless) only for a
    confirmed cash-settled index expiry. The settlement replaces the exit
    order. Physical delivery and account-specific charges are outside this model.
    """
    base_symbol = symbol.upper().split()[0] if symbol else ""
    is_mcx = base_symbol in MCX_COMMODITY_SYMBOLS
    is_bse = base_symbol in BSE_INDEX_SYMBOLS
    is_option = str(option_type or "").upper().strip() in ("CE", "PE")
    is_buy = str(side or "SELL").upper().strip() in ("BUY", "LONG")
    quantity = int(lots or 1) * int(lot_size or 1)
    is_settlement = settlement_intrinsic is not None
    if settlement_intrinsic is not None and (
        not is_option or base_symbol not in INDEX_SYMBOLS
        or not isfinite(settlement_intrinsic) or settlement_intrinsic < 0
    ):
        raise ValueError("Settlement requires nonnegative intrinsic value for a cash-settled index option")

    if is_option:
        entry_turnover = float(entry_premium or 0.0) * quantity
        exit_turnover = 0.0 if is_settlement else float(exit_premium or 0.0) * quantity
        if settlement_intrinsic == 0:
            brokerage = 20.0 if include_entry_brokerage else 0.0
        else:
            brokerage = 40.0 if include_entry_brokerage else 20.0
        exchange_rate = 0.000418 if is_mcx else 0.000325 if is_bse else 0.0003553
        stamp_rate = 0.00003
    else:
        entry_turnover = float(entry_underlying or 0.0) * quantity
        exit_turnover = float(exit_underlying or 0.0) * quantity
        entry_brokerage = min(20.0, entry_turnover * 0.0003) if include_entry_brokerage else 0.0
        brokerage = entry_brokerage + min(20.0, exit_turnover * 0.0003)
        exchange_rate = 0.000021 if is_mcx else 0.0 if is_bse else 0.0000183
        stamp_rate = 0.00002

    sell_turnover = exit_turnover if is_buy else entry_turnover
    buy_turnover = entry_turnover if is_buy else exit_turnover
    sell_date = (exit_date if is_buy else entry_date) or _STT_APR_2026
    if is_mcx:
        tax_rate = 0.0005 if is_option else 0.0001
    elif sell_date >= _STT_APR_2026:
        tax_rate = 0.0015 if is_option else 0.0005
    elif sell_date >= _STT_OCT_2024:
        tax_rate = 0.001 if is_option else 0.0002
    else:
        tax_rate = 0.000625 if is_option else 0.000125
    tax = sell_turnover * tax_rate
    if is_buy and settlement_intrinsic:
        exercise_rate = 0.0015 if (exit_date or _STT_APR_2026) >= _STT_APR_2026 else 0.00125
        tax += settlement_intrinsic * quantity * exercise_rate

    turnover = entry_turnover + exit_turnover
    gst_base = brokerage + turnover * (exchange_rate + 0.000001)
    return round(gst_base * 1.18 + tax + buy_turnover * stamp_rate, 2)


def calculate_book_pnl(
    legs: list[Mapping[str, Any] | dict[str, Any]],
    lot_size: int,
    symbol: str = "",
    exit_underlying: float = 0.0,
    deduct_transaction_costs: bool = False,
) -> tuple[float, list[dict[str, Any]]]:
    """Calculate total book P&L and return enriched legs.

    Correctly handles:
    - OPEN legs using their current market CMP.
    - CLOSED/rolled legs using their locked exit_premium.
    - Optional transaction cost deduction for net realized settlement.

    Returns:
        tuple of (total_pnl, list_of_enriched_legs)
    """
    total_pnl = 0.0
    total_tx_costs = 0.0
    enriched_legs: list[dict[str, Any]] = []

    for raw_leg in legs:
        leg = dict(raw_leg)
        leg_status = str(leg.get("status") or "OPEN").upper().strip()
        side = str(leg.get("side") or "SELL").upper().strip()
        lots = int(leg.get("lots") or leg.get("ratio") or 1)
        entry_p = float(leg.get("entry_premium") or leg.get("entry_price") or 0.0)
        opt_type = str(leg.get("option_type") or "CE").upper().strip()

        if leg_status == "CLOSED":
            if leg.get("exit_premium") is not None:
                cmp_val = float(leg.get("exit_premium"))
            elif leg.get("current_premium") is not None:
                cmp_val = float(leg.get("current_premium"))
            else:
                cmp_val = entry_p
        else:
            if leg.get("cmp") is not None:
                cmp_val = float(leg.get("cmp"))
            elif leg.get("current_premium") is not None:
                cmp_val = float(leg.get("current_premium"))
            else:
                cmp_val = entry_p

        leg_pnl = calculate_leg_pnl(
            entry_premium=entry_p,
            current_or_exit_premium=cmp_val,
            side=side,
            lots=lots,
            lot_size=lot_size,
        )

        leg["cmp"] = round(cmp_val, 2)
        leg["pnl"] = round(leg_pnl, 2)
        total_pnl += leg_pnl

        if deduct_transaction_costs:
            tx = calculate_transaction_costs(
                option_type=opt_type,
                side=side,
                entry_premium=entry_p,
                entry_underlying=exit_underlying,
                exit_premium=cmp_val,
                exit_underlying=exit_underlying,
                lot_size=lot_size,
                lots=lots,
                symbol=symbol,
            )
            total_tx_costs += tx

        enriched_legs.append(leg)

    final_pnl = round(total_pnl - total_tx_costs, 2) if deduct_transaction_costs else round(total_pnl, 2)
    return final_pnl, enriched_legs
