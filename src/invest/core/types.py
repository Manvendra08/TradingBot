"""Core data types and enums for the Investments module."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import Enum


class DecisionType(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    SKIP = "SKIP"
    VETO = "VETO"
    HOLD = "HOLD"


class TaxCategory(str, Enum):
    EQUITY = "EQUITY"
    GOLD = "GOLD"
    DEBT = "DEBT"


class VetoReason(str, Enum):
    GOVERNANCE_FRAUD = "governance_fraud"
    REGULATORY_ACTION = "regulatory_action"
    EARNINGS_QUALITY = "earnings_quality"
    PENDING_LITIGATION = "pending_litigation"
    MANAGER_MANDATE_CHANGE = "manager_mandate_change"
    OTHER = "other"


@dataclass(frozen=True)
class TaxLot:
    lot_id: int
    book: str
    instrument: str
    category: str
    tax_category: TaxCategory
    acquired_date: date
    qty_remaining: float
    unit_cost: float
    exit_load_pct: float = 0.0
    exit_load_days: int = 0


@dataclass(frozen=True)
class NavPoint:
    nav_date: date
    nav: float


@dataclass(frozen=True)
class MFSchemeMeta:
    scheme_code: str
    name: str
    category: str
    group: str
    tax_category: TaxCategory
    inception_date: date
    aum_cr: float
    expense_ratio_pct: float
    exit_load_pct: float
    exit_load_days: int
    manager_name: str
    manager_since: date | None
    is_index: bool = False
    tracking_error_pct: float = 0.0
    is_direct_growth: bool = True
