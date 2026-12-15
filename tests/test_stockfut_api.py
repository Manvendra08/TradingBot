"""Unit and Integration tests for Stock Futures Dashboard & API endpoints.
Validates:
- All 9 HTML templates contain the '/futures' navigation link
- Swiss Modern Flat architecture constraints in futures.html
- FastAPI test client responses for all /api/futures/* endpoints
"""

from __future__ import annotations

import pathlib
from typing import Any
import pytest
from fastapi.testclient import TestClient

from dashboard_server import app


def test_nav_links_across_templates():
    dashboard_dir = pathlib.Path("src/dashboard")
    templates = [
        "index.html",
        "paper.html",
        "broker.html",
        "ai.html",
        "contributors.html",
        "report.html",
        "settings.html",
        "ops.html",
        "futures.html",
    ]
    for t in templates:
        p = dashboard_dir / t
        assert p.exists(), f"Template missing: {t}"
        content = p.read_text(encoding="utf-8")
        assert 'href="/futures"' in content, f"Template {t} missing href='/futures'"
        assert "Stock Futures" in content, f"Template {t} missing 'Stock Futures' label"


def test_settings_stockfut_controls():
    p = pathlib.Path("src/dashboard/settings.html")
    assert p.exists()
    content = p.read_text(encoding="utf-8")
    assert "STOCKFUT" in content
    assert "STOCK FUTURES" in content
    assert "strategy-card-STOCKFUT" in content


def test_futures_html_architecture():
    p = pathlib.Path("src/dashboard/futures.html")
    assert p.exists()
    content = p.read_text(encoding="utf-8")
    assert "data-theme" in content
    assert "tabular-nums" in content
    assert "theme-toggle-btn" in content
    assert "Chart.js" in content


def test_api_futures_routes():
    from src.models.schema import init_db
    init_db()

    client = TestClient(app)

    # 1. HTML route
    res = client.get("/futures")
    assert res.status_code == 200
    assert "STOCK FUTURES COCKPIT" in res.text

    # 2. Overview
    res = client.get("/api/futures/overview")
    assert res.status_code == 200
    data = res.json()
    assert "mode" in data
    assert "capital_reference" in data
    assert "margin_used" in data
    assert "active_positions_count" in data
    assert "gross_notional" in data
    assert "net_direction" in data

    # 3. Watchlist
    res = client.get("/api/futures/watchlist")
    assert res.status_code == 200
    data = res.json()
    assert "watchlist" in data
    assert "count" in data

    # 4. Positions
    res = client.get("/api/futures/positions")
    assert res.status_code == 200
    data = res.json()
    assert "positions" in data
    assert "count" in data

    # 5. Trades
    res = client.get("/api/futures/trades")
    assert res.status_code == 200
    data = res.json()
    assert "trades" in data
    assert "total" in data

    # 6. Risk
    res = client.get("/api/futures/risk")
    assert res.status_code == 200
    data = res.json()
    assert "gross_notional" in data
    assert "net_directional_pct" in data
    assert "gap_stress_loss" in data

    # 7. Performance
    res = client.get("/api/futures/performance")
    assert res.status_code == 200
    data = res.json()
    assert "curve" in data
    assert "starting_capital" in data


def test_api_futures_manual_close_paper_only():
    from unittest.mock import MagicMock, patch
    from src.models.schema import get_conn, get_stockfut_trade_by_id, init_db, insert_stockfut_trade

    init_db()
    paper_id = insert_stockfut_trade({
        "symbol": "INFY", "tradingsymbol": "INFY26DECFUT", "expiry": "2026-12-29",
        "side": "LONG", "lots": 2, "lot_size": 400, "entry_price": 1500.0,
        "entry_time": "2026-12-15T09:30:00+05:30", "sl": 1470.0, "initial_sl": 1470.0,
        "t1": 1550.0, "t2": 1580.0, "t1_lots": 1, "t2_lots": 1,
        "remaining_qty": 800, "status": "OPEN", "mode": "PAPER",
    })
    live_id = insert_stockfut_trade({
        "symbol": "TCS", "tradingsymbol": "TCS26DECFUT", "expiry": "2026-12-29",
        "side": "LONG", "lots": 2, "lot_size": 175, "entry_price": 4000.0,
        "entry_time": "2026-12-15T09:30:00+05:30", "sl": 3950.0, "initial_sl": 3950.0,
        "t1": 4080.0, "t2": 4120.0, "t1_lots": 1, "t2_lots": 1,
        "remaining_qty": 350, "status": "OPEN", "mode": "LIVE",
    })
    try:
        client = TestClient(app)
        # LIVE trade must be rejected (403)
        res_live = client.post(f"/api/futures/positions/{live_id}/close")
        assert res_live.status_code == 403

        # PAPER trade closes cleanly at live CMP
        mock_kite_client = MagicMock()
        mock_kite_client.get_futures_quotes.return_value = {
            "INFY26DECFUT": {"price": 1525.0, "bid": 1524.8, "ask": 1525.2}
        }
        with patch("src.fetchers.kite_fetcher.get_kite_data_client", return_value=mock_kite_client):
            res_paper = client.post(f"/api/futures/positions/{paper_id}/close")
        assert res_paper.status_code == 200
        body = res_paper.json()
        assert body["ok"] is True
        closed = get_stockfut_trade_by_id(paper_id)
        assert closed["status"] == "CLOSED"
        assert closed["exit_reason"] == "MANUAL_CLOSE"
        assert closed["pnl"] > 0

        # HTML includes manual close handler
        html = pathlib.Path("src/dashboard/futures.html").read_text(encoding="utf-8")
        assert "closePaperFuture" in html
    finally:
        with get_conn() as conn:
            conn.execute("DELETE FROM stockfut_trades WHERE id IN (?, ?)", (paper_id, live_id))
            conn.commit()
