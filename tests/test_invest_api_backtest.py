"""Targeted tests for Steps 3-5: /api/invest endpoints, backtest CLI, and M185 stock HWM."""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from config.invest_rules_loader import DEFAULT_INVEST_RULES
from scripts.invest_backtest import run_backtest
from src.invest.api import get_book_decisions, get_book_equity_curve, get_book_holdings, get_book_summary, router
from src.invest.core.ledger import InvestLedger
from src.invest.core.types import DecisionType, TaxCategory
from src.models.schema import _MIGRATIONS


def _make_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "invest_api.db"
    conn = sqlite3.connect(db_path)
    for m_id, sql in _MIGRATIONS:
        if m_id.startswith(("M177_", "M178_", "M179_", "M180_", "M181_", "M182_", "M183_", "M184_", "M185_")):
            conn.executescript(sql)
    conn.commit()
    conn.close()
    return db_path


def test_invest_api_queries_and_validation(tmp_path: Path):
    db_path = _make_db(tmp_path)
    ledger = InvestLedger(db_path=db_path, rules=DEFAULT_INVEST_RULES)
    ledger.ensure_book("MF", start_date=date(2026, 12, 1), initial_cash=10_000_000.0)
    d_id = ledger.log_decision("MF", DecisionType.BUY, "122639", "OPPORTUNITY", "test", {"gap": 0.1}, date(2026, 12, 1))
    ledger.execute_buy("MF", "122639", "FLEXI_CAP", TaxCategory.EQUITY, 500_000.0, 100.0, date(2026, 12, 1), d_id, 25.0)
    ledger.record_equity_point("MF", date(2026, 12, 1), 9_499_975.0, 500_000.0, 0.0, 0.0, benchmark_value=100.0)

    s = get_book_summary("MF", db_path=db_path)
    assert s["initialized"] is True
    assert s["deployed_pct"] == 5.0
    assert len(get_book_holdings("MF", db_path=db_path)) == 1
    assert len(get_book_decisions("MF", db_path=db_path)) == 1
    assert len(get_book_equity_curve("MF", db_path=db_path)) == 1

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    assert client.get("/api/invest/INVALID/summary").status_code == 422


def test_invest_html_template_exists_and_matches_theme_contract():
    html = Path("src/dashboard/invest.html").read_text(encoding="utf-8")
    assert "/static/theme.css" in html
    assert "theme-toggle-btn" in html
    assert "nsebot-theme" in html
    assert "/api/invest/" in html


def test_backtest_runs_both_books_and_labels_stocks_biased():
    mf = run_backtest("MF", date(2026, 11, 2), date(2026, 12, 4), source="fixture")
    assert mf["book"] == "MF"
    assert mf["biased"] is False
    assert mf["final_equity"] > 0

    stk = run_backtest("STOCKS", date(2026, 11, 2), date(2026, 12, 4), source="fixture")
    assert stk["book"] == "STOCKS"
    assert stk["biased"] is True
    assert stk["bias_reason"] is not None
    assert stk["trades_count"] >= 1


def test_stock_hwm_persists_in_sqlite(tmp_path: Path):
    db_path = _make_db(tmp_path)
    ledger = InvestLedger(db_path=db_path, rules=DEFAULT_INVEST_RULES)
    assert ledger.get_stock_hwm("STOCKS", "TCS") == 0.0
    assert ledger.set_stock_hwm("STOCKS", "TCS", 4100.0) == 4100.0
    # Lower price must NEVER decrease the high-water mark
    assert ledger.set_stock_hwm("STOCKS", "TCS", 3900.0) == 4100.0
    assert ledger.get_stock_hwm("STOCKS", "TCS") == 4100.0
