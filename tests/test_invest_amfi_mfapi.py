"""Targeted tests for AMFI NAVAll.txt, MFapi.in adapters, and persisted MF streaks."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from config.invest_rules_loader import DEFAULT_INVEST_RULES
from src.invest.core.ledger import InvestLedger
from src.invest.core.types import NavPoint
from src.invest.data.amfi_mfapi import (
    AmfiMFNavSource,
    JsonFileMFMetaSource,
    MFapiCashRateSource,
    parse_amfi_nav_all,
    parse_mfapi_history,
)
from src.invest.mf.engine import MFBookEngine
from src.models.schema import _MIGRATIONS


def test_parse_amfi_nav_all_supports_8col_and_legacy_6col():
    raw = "\n".join([
        "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Plan;Option;Net Asset Value;Date",
        "Open Ended Schemes(Equity Scheme - Flexi Cap Fund)",
        "PPFAS Mutual Fund",
        "122639;INF879O01027;-;Parag Parikh Flexi Cap Fund;Direct Plan;Growth;96.0388;28-Dec-2026",
        "119091;INF179KB1HP9;-;HDFC Liquid Fund;Direct Plan;Growth Option;5680.3257;28-Dec-2026",
        "120716;INF789F01XA0;-;UTI Nifty 50 Index Fund - Direct Plan - Growth;178.8536;28-Dec-2026",
        "BAD;x;y;Ignored;Plan;Opt;N.A.;28-Dec-2026",
    ])
    parsed = parse_amfi_nav_all(raw)
    assert parsed["122639"] == NavPoint(nav_date=date(2026, 12, 28), nav=96.0388)
    assert parsed["119091"] == NavPoint(nav_date=date(2026, 12, 28), nav=5680.3257)
    assert parsed["120716"] == NavPoint(nav_date=date(2026, 12, 28), nav=178.8536)
    assert "BAD" not in parsed


def test_parse_mfapi_history_sorts_ascending():
    payload = {
        "data": [
            {"date": "28-12-2026", "nav": "96.03880"},
            {"date": "24-12-2026", "nav": "95.64310"},
            {"date": "bad-date", "nav": "10.0"},
        ]
    }
    pts = parse_mfapi_history(payload)
    assert [p.nav_date for p in pts] == [date(2026, 12, 24), date(2026, 12, 28)]
    assert pts[-1].nav == pytest.approx(96.0388)


def test_json_meta_source_loads_verified_universe():
    src = JsonFileMFMetaSource()
    schemes = src.list_schemes()
    assert len(schemes) >= 12
    assert all(s.is_direct_growth for s in schemes)
    codes = {s.scheme_code for s in schemes}
    assert {"122639", "120716", "120684", "149800", "119132", "118989", "118778"}.issubset(codes)


def test_amfi_source_rejects_invalid_scheme_code_and_caches_history(tmp_path: Path):
    src = AmfiMFNavSource(cache_dir=tmp_path)
    assert src.get_nav_history("../etc/passwd", as_of=date(2026, 12, 28)) == []

    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "data": [
            {"date": "28-12-2026", "nav": "100.5"},
            {"date": "27-12-2026", "nav": "100.0"},
        ]
    }
    mock_resp.raise_for_status.return_value = None
    with patch("src.invest.data.amfi_mfapi.requests.get", return_value=mock_resp) as mock_get:
        pts1 = src.get_nav_history("122639", as_of=date(2026, 12, 28))
        pts2 = src.get_nav_history("122639", as_of=date(2026, 12, 28))
        assert len(pts1) == 2
        assert pts2 == pts1
        assert mock_get.call_count == 1  # served from local JSON cache on 2nd call


def test_cash_rate_source_annualizes_liquid_nav():
    class _StubNav:
        def get_nav_history(self, scheme_code: str, as_of: date):
            start = as_of - timedelta(days=30)
            pts = []
            for i in range(22):
                d = start + timedelta(days=int(i * 30 / 21))
                nav = 1000.0 * (1.0 + 0.00534 * (i / 21.0))  # ~6.5% annualized over 30d
                pts.append(NavPoint(nav_date=d, nav=nav))
            return pts

    rate = MFapiCashRateSource(_StubNav(), liquid_scheme_code="119091").get_annual_rate(date(2026, 12, 28))
    assert rate is not None
    assert 0.05 < rate < 0.08


def test_mf_underperformance_streak_persists_in_sqlite(tmp_path: Path):
    db_path = tmp_path / "streak.db"
    conn = sqlite3.connect(db_path)
    for m_id, sql in _MIGRATIONS:
        if m_id.startswith(("M177_", "M178_", "M179_", "M180_", "M181_", "M182_", "M183_", "M184_")):
            conn.executescript(sql)
    conn.commit()
    conn.close()

    ledger = InvestLedger(db_path=db_path, rules=DEFAULT_INVEST_RULES)
    ledger.set_mf_streak("MF", "119018", 2)
    assert ledger.get_mf_streak("MF", "119018") == 2
    assert ledger.get_mf_streak("MF", "UNKNOWN") == 0
    ledger.set_mf_streak("MF", "119018", 0)
    assert ledger.get_mf_streak("MF", "119018") == 0
