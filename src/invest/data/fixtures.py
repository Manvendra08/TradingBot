"""Deterministic fixture data sources for offline testing and simulation."""

from __future__ import annotations

import math
from datetime import date, timedelta

from src.invest.core.types import MFSchemeMeta, NavPoint, TaxCategory

_FIXTURE_START = date(2023, 1, 2)


def _generate_series(
    start: date,
    end: date,
    start_val: float,
    annual_drift: float,
    wave_amp: float = 0.015,
    wave_period: int = 90,
    pullback_tail: float = 0.0,
) -> list[NavPoint]:
    """Generate deterministic weekday series up to `end`."""
    points: list[NavPoint] = []
    cur = start
    idx = 0
    while cur <= end:
        if cur.weekday() < 5:
            t_years = idx / 252.0
            trend = start_val * math.exp(annual_drift * t_years)
            wave = 1.0 + wave_amp * math.sin(2.0 * math.pi * idx / wave_period)
            points.append(NavPoint(nav_date=cur, nav=round(trend * wave, 4)))
            idx += 1
        cur += timedelta(days=1)
    if pullback_tail > 0 and len(points) >= 15:
        peak = max(p.nav for p in points[-126:])
        target_last = round(peak * (1.0 - pullback_tail), 4)
        last = points[-1].nav
        if last > 0:
            for offset in range(1, 11):
                frac = offset / 10.0
                p = points[-11 + offset]
                adj = p.nav + (target_last - last) * frac
                points[-11 + offset] = NavPoint(nav_date=p.nav_date, nav=round(max(1.0, adj), 4))
    return points


def _default_schemes() -> list[MFSchemeMeta]:
    return [
        MFSchemeMeta(
            scheme_code="LARGE_A",
            name="Alpha Large Cap Direct Growth",
            category="LARGE_CAP",
            group="LARGE_CORE",
            tax_category=TaxCategory.EQUITY,
            inception_date=date(2018, 1, 1),
            aum_cr=18500.0,
            expense_ratio_pct=0.55,
            exit_load_pct=1.0,
            exit_load_days=365,
            manager_name="Mgr A",
            manager_since=date(2020, 4, 1),
        ),
        MFSchemeMeta(
            scheme_code="LARGE_B",
            name="Lagging Large Cap Direct Growth",
            category="LARGE_CAP",
            group="LARGE_CORE",
            tax_category=TaxCategory.EQUITY,
            inception_date=date(2018, 1, 1),
            aum_cr=6200.0,
            expense_ratio_pct=0.95,
            exit_load_pct=1.0,
            exit_load_days=365,
            manager_name="Mgr B",
            manager_since=date(2021, 1, 1),
        ),
        MFSchemeMeta(
            scheme_code="LARGE_NEW_MGR",
            name="New Manager Large Cap Direct Growth",
            category="LARGE_CAP",
            group="LARGE_CORE",
            tax_category=TaxCategory.EQUITY,
            inception_date=date(2018, 1, 1),
            aum_cr=5000.0,
            expense_ratio_pct=0.60,
            exit_load_pct=1.0,
            exit_load_days=365,
            manager_name="Mgr New",
            manager_since=date(2026, 2, 1),
        ),
        MFSchemeMeta(
            scheme_code="NIFTY50_IDX_A",
            name="Nifty 50 Index Direct Growth",
            category="NIFTY50_INDEX",
            group="LARGE_CORE",
            tax_category=TaxCategory.EQUITY,
            inception_date=date(2019, 1, 1),
            aum_cr=12000.0,
            expense_ratio_pct=0.18,
            exit_load_pct=0.0,
            exit_load_days=0,
            manager_name="Index Team",
            manager_since=None,
            is_index=True,
            tracking_error_pct=0.05,
        ),
        MFSchemeMeta(
            scheme_code="FLEXI_A",
            name="Core Flexi Cap Direct Growth",
            category="FLEXI_CAP",
            group="FLEXI_LM",
            tax_category=TaxCategory.EQUITY,
            inception_date=date(2017, 6, 1),
            aum_cr=24000.0,
            expense_ratio_pct=0.62,
            exit_load_pct=1.0,
            exit_load_days=365,
            manager_name="Mgr F",
            manager_since=date(2019, 6, 1),
        ),
        MFSchemeMeta(
            scheme_code="MID_A",
            name="Momentum Mid Cap Direct Growth",
            category="MID_CAP",
            group="MID_CAP",
            tax_category=TaxCategory.EQUITY,
            inception_date=date(2018, 4, 1),
            aum_cr=14000.0,
            expense_ratio_pct=0.72,
            exit_load_pct=1.0,
            exit_load_days=365,
            manager_name="Mgr M",
            manager_since=date(2020, 1, 1),
        ),
        MFSchemeMeta(
            scheme_code="SMALL_A",
            name="Quality Small Cap Direct Growth",
            category="SMALL_CAP",
            group="SMALL_CAP",
            tax_category=TaxCategory.EQUITY,
            inception_date=date(2019, 1, 1),
            aum_cr=4500.0,
            expense_ratio_pct=0.80,
            exit_load_pct=1.0,
            exit_load_days=365,
            manager_name="Mgr S",
            manager_since=date(2021, 5, 1),
        ),
        MFSchemeMeta(
            scheme_code="SMALL_LOW_AUM",
            name="Tiny Small Cap Direct Growth",
            category="SMALL_CAP",
            group="SMALL_CAP",
            tax_category=TaxCategory.EQUITY,
            inception_date=date(2019, 1, 1),
            aum_cr=1200.0,
            expense_ratio_pct=0.85,
            exit_load_pct=1.0,
            exit_load_days=365,
            manager_name="Mgr T",
            manager_since=date(2020, 1, 1),
        ),
        MFSchemeMeta(
            scheme_code="MOM_IDX_A",
            name="Nifty 200 Momentum 30 Index Direct Growth",
            category="MOMENTUM_INDEX",
            group="MOMENTUM_INDEX",
            tax_category=TaxCategory.EQUITY,
            inception_date=date(2021, 1, 1),
            aum_cr=3200.0,
            expense_ratio_pct=0.30,
            exit_load_pct=0.0,
            exit_load_days=0,
            manager_name="Index Team",
            manager_since=None,
            is_index=True,
            tracking_error_pct=0.12,
        ),
        MFSchemeMeta(
            scheme_code="GOLD_A",
            name="Gold Savings Direct Growth",
            category="GOLD",
            group="GOLD",
            tax_category=TaxCategory.GOLD,
            inception_date=date(2016, 1, 1),
            aum_cr=5500.0,
            expense_ratio_pct=0.15,
            exit_load_pct=0.0,
            exit_load_days=0,
            manager_name="Commodity Team",
            manager_since=None,
            is_index=True,
            tracking_error_pct=0.20,
        ),
    ]


_DRIFT_MAP: dict[str, tuple[float, float]] = {
    "LARGE_A": (0.14, 0.04),
    "LARGE_B": (0.04, 0.00),
    "LARGE_NEW_MGR": (0.11, 0.04),
    "NIFTY50_IDX_A": (0.11, 0.04),
    "FLEXI_A": (0.16, 0.04),
    "MID_A": (0.24, 0.05),
    "SMALL_A": (0.26, 0.05),
    "SMALL_LOW_AUM": (0.20, 0.04),
    "MOM_IDX_A": (0.28, 0.05),
    "GOLD_A": (0.09, 0.02),
    "NIFTY500": (0.15, 0.00),
}


class FixtureIndexSource:
    source_name = "fixture_index"

    def get_series(self, index_code: str, as_of: date) -> list[NavPoint]:
        drift, pullback = _DRIFT_MAP.get(index_code, (0.12, 0.0))
        return _generate_series(_FIXTURE_START, as_of, 10000.0, drift, wave_amp=0.01, pullback_tail=pullback)


class FixtureMFNavSource:
    source_name = "fixture_mf_nav"

    def get_nav_history(self, scheme_code: str, as_of: date) -> list[NavPoint]:
        if scheme_code not in _DRIFT_MAP:
            return []
        drift, pullback = _DRIFT_MAP[scheme_code]
        return _generate_series(_FIXTURE_START, as_of, 100.0, drift, wave_amp=0.012, pullback_tail=pullback)


class FixtureMFMetaSource:
    source_name = "fixture_mf_meta"

    def __init__(self, schemes: list[MFSchemeMeta] | None = None) -> None:
        self._schemes = schemes if schemes is not None else _default_schemes()

    def list_schemes(self) -> list[MFSchemeMeta]:
        return list(self._schemes)


class FixtureCashRateSource:
    source_name = "fixture_cash_rate"

    def __init__(self, annual_rate: float = 0.065) -> None:
        self._rate = annual_rate

    def get_annual_rate(self, as_of: date) -> float | None:
        return self._rate


class FixtureNewsSource:
    source_name = "fixture_news"

    def get_headlines(self, instrument: str, as_of: date, limit: int = 5) -> list[str]:
        return []
