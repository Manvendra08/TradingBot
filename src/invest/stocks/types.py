"""Typed models and data-source protocols for the Stock book."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Protocol


class CompanyKind(str, Enum):
    NON_FINANCIAL = "NON_FINANCIAL"
    BANK_NBFC = "BANK_NBFC"
    OTHER_FINANCIAL = "OTHER_FINANCIAL"


@dataclass(frozen=True)
class OhlcvBar:
    bar_date: date
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class StockUniverseEntry:
    symbol: str
    sector: str
    in_nifty500: bool = True


@dataclass(frozen=True)
class SurveillanceStatus:
    under_asm_gsm: bool = False
    promoter_pledge_pct: float = 0.0


@dataclass(frozen=True)
class FundamentalSnapshot:
    symbol: str
    kind: CompanyKind
    period_end: date
    filing_date: date
    roce_3y_avg_pct: float | None = None
    debt_to_equity: float | None = None
    ocf_last_3y: tuple[float, float, float] | None = None
    pat_cagr_3y_pct: float | None = None
    ttm_eps: float | None = None
    roa_pct: float | None = None
    gnpa_pct: float | None = None
    nnpa_pct: float | None = None
    roe_3y_avg_pct: float | None = None


class StockPriceSource(Protocol):
    source_name: str

    def get_history(self, symbol: str, as_of: date) -> list[OhlcvBar]:
        ...


class StockUniverseSource(Protocol):
    source_name: str

    def list_constituents(self, as_of: date) -> list[StockUniverseEntry]:
        ...


class StockFundamentalsSource(Protocol):
    source_name: str

    def get_latest_filing(self, symbol: str, as_of: date) -> FundamentalSnapshot | None:
        ...


class StockSurveillanceSource(Protocol):
    source_name: str

    def get_status(self, symbol: str, as_of: date) -> SurveillanceStatus | None:
        ...
