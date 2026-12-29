"""FIFO tax-lot selection, MF exit load/stamp duty, and per-FY delta capital gains tax."""

from __future__ import annotations

from datetime import date
from typing import Any, Iterable

from src.invest.core.types import TaxLot


def lot_holding_days(lot: TaxLot, as_of: date) -> int:
    """Calendar days held from acquisition date."""
    return max(0, (as_of - lot.acquired_date).days)


def is_lot_exit_load_free(lot: TaxLot, as_of: date) -> bool:
    """Return True when the lot is past its exit-load window."""
    return lot_holding_days(lot, as_of) >= int(lot.exit_load_days)


def calc_mf_buy_charges(gross_amount: float, cfg: dict[str, Any]) -> float:
    """Direct-plan MF purchase stamp duty."""
    rate = float(cfg.get("mf_stamp_duty_pct", 0.00005))
    return round(max(0.0, gross_amount) * rate, 2)


def calc_mf_sell_exit_load(lot: TaxLot, qty_sold: float, price: float, as_of: date) -> float:
    """Compute exit load INR for a partial/full lot redemption."""
    if qty_sold <= 0 or is_lot_exit_load_free(lot, as_of):
        return 0.0
    proceeds = qty_sold * price
    return round(proceeds * (float(lot.exit_load_pct) / 100.0), 2)


def select_fifo_lots(
    lots: Iterable[TaxLot],
    qty_needed: float,
    as_of: date,
    unlocked_only: bool = False,
) -> list[tuple[TaxLot, float]]:
    """Select lots oldest-first (FIFO) up to `qty_needed`."""
    ordered = sorted(
        (l for l in lots if l.qty_remaining > 1e-9),
        key=lambda l: (l.acquired_date, l.lot_id),
    )
    selected: list[tuple[TaxLot, float]] = []
    remaining = float(qty_needed)
    for lot in ordered:
        if remaining <= 1e-9:
            break
        if unlocked_only and not is_lot_exit_load_free(lot, as_of):
            continue
        take = min(lot.qty_remaining, remaining)
        selected.append((lot, take))
        remaining -= take
    return selected


def compute_fy_label(d: date) -> str:
    """Return Indian Financial Year label (Apr 1 – Mar 31), e.g. 'FY2026-27'."""
    start_year = d.year if d.month >= 4 else d.year - 1
    end_suffix = str(start_year + 1)[-2:]
    return f"FY{start_year}-{end_suffix}"


def compute_tax_liability_for_fy(
    eq_stcg: float,
    eq_ltcg: float,
    gold_stcg: float,
    gold_ltcg: float,
    debt_gain: float,
    cfg: dict[str, Any],
) -> float:
    """Compute YTD capital gains tax for one book/FY with same-FY loss set-off.

    Rules modelled:
    - Equity STCL offsets equity STCG first, then equity LTCG (and gold LTCG).
    - Equity LTCL offsets equity LTCG only (never STCG).
    - Equity LTCG has per-book annual exemption (default ₹1,25,000).
    - Gold LTCG (>24m MF / >12m ETF) taxed at 12.5%; Gold STCG & Debt gain at slab rate.
    """
    eq_stcg_rate = float(cfg.get("equity_stcg_rate", 0.20))
    eq_ltcg_rate = float(cfg.get("equity_ltcg_rate", 0.125))
    eq_exempt = float(cfg.get("equity_ltcg_exemption", 125_000.0))
    gold_ltcg_rate = float(cfg.get("gold_ltcg_rate", 0.125))
    slab_rate = float(cfg.get("income_slab_rate", 0.30))

    net_eq_stcg = float(eq_stcg)
    net_eq_ltcg = float(eq_ltcg)
    net_gold_stcg = float(gold_stcg)
    net_gold_ltcg = float(gold_ltcg)
    net_debt = float(debt_gain)

    # Set off equity STCL against LTCG buckets if negative
    if net_eq_stcg < 0:
        loss = -net_eq_stcg
        net_eq_stcg = 0.0
        if net_eq_ltcg > 0:
            used = min(net_eq_ltcg, loss)
            net_eq_ltcg -= used
            loss -= used
        if loss > 0 and net_gold_ltcg > 0:
            used = min(net_gold_ltcg, loss)
            net_gold_ltcg -= used

    # Set off gold STCL / debt loss against positive slab/LTCG buckets
    slab_net = net_gold_stcg + net_debt
    if slab_net < 0:
        loss = -slab_net
        slab_net = 0.0
        if net_eq_stcg > 0:
            used = min(net_eq_stcg, loss)
            net_eq_stcg -= used
            loss -= used
        if loss > 0 and net_eq_ltcg > 0:
            used = min(net_eq_ltcg, loss)
            net_eq_ltcg -= used
            loss -= used
        if loss > 0 and net_gold_ltcg > 0:
            used = min(net_gold_ltcg, loss)
            net_gold_ltcg -= used

    eq_stcg_tax = max(0.0, net_eq_stcg) * eq_stcg_rate
    eq_ltcg_tax = max(0.0, net_eq_ltcg - eq_exempt) * eq_ltcg_rate
    gold_ltcg_tax = max(0.0, net_gold_ltcg) * gold_ltcg_rate
    slab_tax = max(0.0, slab_net) * slab_rate

    return round(eq_stcg_tax + eq_ltcg_tax + gold_ltcg_tax + slab_tax, 2)
