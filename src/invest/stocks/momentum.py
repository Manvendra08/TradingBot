"""Risk-adjusted momentum ranking for quality-passed stocks (§6.3)."""

from __future__ import annotations

import math
from dataclasses import dataclass

from src.invest.stocks.types import OhlcvBar


@dataclass(frozen=True)
class RankedStock:
    symbol: str
    score: float
    rank: int
    r_12_1: float
    r_6_1: float
    vol12: float
    vol6: float


def _annualized_vol(closes: list[float]) -> float:
    rets: list[float] = []
    for i in range(1, len(closes)):
        if closes[i - 1] > 0:
            rets.append((closes[i] / closes[i - 1]) - 1.0)
    if len(rets) < 2:
        return 0.0
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var) * math.sqrt(252.0)


def compute_stock_momentum_score(bars: list[OhlcvBar]) -> float | None:
    """score = average(r(12-1)/vol12, r(6-1)/vol6) for stocks closing above 200DMA."""
    if len(bars) < 253:
        return None
    closes = [b.close for b in bars]
    dma200 = sum(closes[-200:]) / 200.0
    if closes[-1] <= dma200:
        return None
    c_1m = closes[-22]
    c_6m = closes[-127]
    c_12m = closes[-253]
    if c_1m <= 0 or c_6m <= 0 or c_12m <= 0:
        return None

    r_12_1 = (c_1m / c_12m) - 1.0
    r_6_1 = (c_1m / c_6m) - 1.0
    vol12 = _annualized_vol(closes[-253:])
    vol6 = _annualized_vol(closes[-127:])
    if vol12 <= 1e-8 or vol6 <= 1e-8:
        return None
    return 0.5 * ((r_12_1 / vol12) + (r_6_1 / vol6))


def rank_stocks(bars_by_symbol: dict[str, list[OhlcvBar]]) -> list[RankedStock]:
    """Return descending risk-adjusted momentum ranking (1 = best)."""
    scored: list[tuple[str, float, float, float, float, float]] = []
    for sym, bars in bars_by_symbol.items():
        if len(bars) < 253:
            continue
        score = compute_stock_momentum_score(bars)
        if score is None:
            continue
        closes = [b.close for b in bars]
        r_12_1 = (closes[-22] / closes[-253]) - 1.0
        r_6_1 = (closes[-22] / closes[-127]) - 1.0
        vol12 = _annualized_vol(closes[-253:])
        vol6 = _annualized_vol(closes[-127:])
        scored.append((sym, score, r_12_1, r_6_1, vol12, vol6))

    scored.sort(key=lambda t: (-t[1], t[0]))
    return [
        RankedStock(symbol=s, score=round(sc, 6), rank=i + 1, r_12_1=r12, r_6_1=r6, vol12=v12, vol6=v6)
        for i, (s, sc, r12, r6, v12, v6) in enumerate(scored)
    ]
