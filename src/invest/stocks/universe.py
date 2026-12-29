"""Universe filtering rules for the Stock book (§6.1)."""

from __future__ import annotations

from typing import Any

from src.invest.stocks.types import StockUniverseEntry, SurveillanceStatus


def filter_stock_universe(
    entries: list[StockUniverseEntry],
    surveillance: dict[str, SurveillanceStatus],
    avg_traded_value_20d: dict[str, float],
    cfg: dict[str, Any],
) -> list[StockUniverseEntry]:
    """Keep Nifty 500 stocks passing liquidity, ASM/GSM surveillance, and promoter-pledge caps."""
    min_adv = float(cfg.get("min_avg_traded_value_inr", 50_000_000.0))
    max_pledge = float(cfg.get("max_promoter_pledge_pct", 25.0))
    kept: list[StockUniverseEntry] = []
    for entry in entries:
        if not entry.in_nifty500:
            continue
        adv = avg_traded_value_20d.get(entry.symbol)
        if adv is None or adv < min_adv:
            continue
        surv = surveillance.get(entry.symbol)
        if surv is None or surv.under_asm_gsm or surv.promoter_pledge_pct > max_pledge:
            continue
        kept.append(entry)
    return kept
