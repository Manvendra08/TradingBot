"""Deterministic fixture sources for the Stock book ('Quality Momentum')."""

from __future__ import annotations

import math
from datetime import date, timedelta

from src.invest.stocks.types import (
    CompanyKind,
    FundamentalSnapshot,
    OhlcvBar,
    StockUniverseEntry,
    SurveillanceStatus,
)

_FIXTURE_START = date(2025, 1, 2)


def _gen_bars(
    end: date,
    drift: float,
    start_price: float = 100.0,
    breakout_last: bool = False,
) -> list[OhlcvBar]:
    bars: list[OhlcvBar] = []
    cur = _FIXTURE_START
    idx = 0
    while cur <= end:
        if cur.weekday() < 5:
            base = start_price * math.exp(drift * (idx / 252.0))
            wave = 1.0 + 0.008 * math.sin(2.0 * math.pi * idx / 25.0)
            c = round(base * wave, 2)
            vol = 1_000_000.0
            bars.append(OhlcvBar(cur, c * 0.995, c * 1.005, c * 0.99, c, vol))
            idx += 1
        cur += timedelta(days=1)
    if breakout_last and len(bars) >= 25:
        prev_high = max(b.high for b in bars[-21:-1])
        last = bars[-1]
        c = round(prev_high * 1.02, 2)
        bars[-1] = OhlcvBar(last.bar_date, prev_high, c * 1.005, prev_high * 0.995, c, 2_500_000.0)
    return bars


_UNIVERSE = [
    StockUniverseEntry("MOM_TOP", "INDUSTRIALS", True),
    StockUniverseEntry("BREAKOUT_IT", "IT", True),
    StockUniverseEntry("BANK_LEADER", "FINANCIALS", True),
    StockUniverseEntry("AMC_QUALITY", "FINANCIALS", True),
    StockUniverseEntry("BAD_QUALITY", "IT", True),
    StockUniverseEntry("ASM_STOCK", "METALS", True),
]

_SURV = {
    "MOM_TOP": SurveillanceStatus(False, 0.0),
    "BREAKOUT_IT": SurveillanceStatus(False, 5.0),
    "BANK_LEADER": SurveillanceStatus(False, 0.0),
    "AMC_QUALITY": SurveillanceStatus(False, 0.0),
    "BAD_QUALITY": SurveillanceStatus(False, 0.0),
    "ASM_STOCK": SurveillanceStatus(True, 0.0),
}

_FUNDAMENTALS = {
    "MOM_TOP": FundamentalSnapshot(
        "MOM_TOP", CompanyKind.NON_FINANCIAL, date(2026, 9, 30), date(2026, 10, 25),
        roce_3y_avg_pct=24.0, debt_to_equity=0.2, ocf_last_3y=(120.0, 140.0, 180.0),
        pat_cagr_3y_pct=18.0, ttm_eps=42.0,
    ),
    "BREAKOUT_IT": FundamentalSnapshot(
        "BREAKOUT_IT", CompanyKind.NON_FINANCIAL, date(2026, 9, 30), date(2026, 10, 20),
        roce_3y_avg_pct=32.0, debt_to_equity=0.05, ocf_last_3y=(200.0, 220.0, 250.0),
        pat_cagr_3y_pct=14.0, ttm_eps=88.0,
    ),
    "BANK_LEADER": FundamentalSnapshot(
        "BANK_LEADER", CompanyKind.BANK_NBFC, date(2026, 9, 30), date(2026, 10, 22),
        roa_pct=1.8, gnpa_pct=1.3, nnpa_pct=0.4,
    ),
    "AMC_QUALITY": FundamentalSnapshot(
        "AMC_QUALITY", CompanyKind.OTHER_FINANCIAL, date(2026, 9, 30), date(2026, 10, 24),
        roe_3y_avg_pct=26.0,
    ),
    "BAD_QUALITY": FundamentalSnapshot(
        "BAD_QUALITY", CompanyKind.NON_FINANCIAL, date(2026, 9, 30), date(2026, 10, 24),
        roce_3y_avg_pct=8.0, debt_to_equity=1.8, ocf_last_3y=(10.0, -5.0, 2.0),
        pat_cagr_3y_pct=-3.0, ttm_eps=4.0,
    ),
    "ASM_STOCK": FundamentalSnapshot(
        "ASM_STOCK", CompanyKind.NON_FINANCIAL, date(2026, 9, 30), date(2026, 10, 24),
        roce_3y_avg_pct=22.0, debt_to_equity=0.3, ocf_last_3y=(50.0, 60.0, 70.0),
        pat_cagr_3y_pct=10.0, ttm_eps=20.0,
    ),
}

_BAR_CFG = {
    "MOM_TOP": (0.36, 500.0, True),
    "BREAKOUT_IT": (0.28, 1200.0, True),
    "BANK_LEADER": (0.22, 800.0, True),
    "AMC_QUALITY": (0.25, 900.0, True),
    "BAD_QUALITY": (0.30, 300.0, True),
    "ASM_STOCK": (0.40, 200.0, True),
}


class FixtureStockPriceSource:
    source_name = "fixture_stock_price"

    def get_history(self, symbol: str, as_of: date) -> list[OhlcvBar]:
        cfg = _BAR_CFG.get(symbol)
        if not cfg:
            return []
        drift, start_px, bo = cfg
        return _gen_bars(as_of, drift=drift, start_price=start_px, breakout_last=bo)


class FixtureStockUniverseSource:
    source_name = "fixture_stock_universe"

    def list_constituents(self, as_of: date) -> list[StockUniverseEntry]:
        return list(_UNIVERSE)


class FixtureStockFundamentalsSource:
    source_name = "fixture_stock_fundamentals"

    def get_latest_filing(self, symbol: str, as_of: date) -> FundamentalSnapshot | None:
        return _FUNDAMENTALS.get(symbol)


class FixtureStockSurveillanceSource:
    source_name = "fixture_stock_surveillance"

    def get_status(self, symbol: str, as_of: date) -> SurveillanceStatus | None:
        return _SURV.get(symbol)
