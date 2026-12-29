"""Typed protocols for all external data sources (fail-closed on missing inputs)."""

from __future__ import annotations

from datetime import date
from typing import Protocol

from src.invest.core.types import MFSchemeMeta, NavPoint


class IndexSource(Protocol):
    source_name: str

    def get_series(self, index_code: str, as_of: date) -> list[NavPoint]:
        ...


class MFNavSource(Protocol):
    source_name: str

    def get_nav_history(self, scheme_code: str, as_of: date) -> list[NavPoint]:
        ...


class MFMetaSource(Protocol):
    source_name: str

    def list_schemes(self) -> list[MFSchemeMeta]:
        ...


class CashRateSource(Protocol):
    source_name: str

    def get_annual_rate(self, as_of: date) -> float | None:
        ...


class NewsSource(Protocol):
    source_name: str

    def get_headlines(self, instrument: str, as_of: date, limit: int = 5) -> list[str]:
        ...
