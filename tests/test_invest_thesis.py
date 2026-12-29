"""Targeted unit tests for the LLM BUY-only thesis & veto wrapper."""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

from config.invest_rules_loader import load_invest_rules
from src.invest.core.ledger import InvestLedger
from src.invest.core.thesis import (
    INVEST_THESIS_SYSTEM_PROMPT,
    InvestThesisVerdict,
    evaluate_buy_thesis,
)
from src.invest.core.types import VetoReason
from src.invest.data.fixtures import FixtureCashRateSource, FixtureIndexSource
from src.invest.data.stock_fixtures import (
    FixtureStockFundamentalsSource,
    FixtureStockPriceSource,
    FixtureStockSurveillanceSource,
    FixtureStockUniverseSource,
)
from src.invest.stocks.engine import StockBookEngine
from src.models.schema import _MIGRATIONS


def _init_db(db_path: Path) -> InvestLedger:
    conn = sqlite3.connect(str(db_path))
    for m_id, sql in _MIGRATIONS:
        if m_id.startswith(("M177_", "M178_", "M179_", "M180_", "M181_", "M182_", "M183_", "M184_", "M185_")):
            conn.executescript(sql)
    conn.commit()
    conn.close()
    return InvestLedger(db_path=db_path, rules=load_invest_rules())


def test_evaluate_buy_thesis_allow_veto_and_fail_open() -> None:
    allow = evaluate_buy_thesis(
        "STOCKS", "TCS", "OPPORTUNITY", {"rank": 2},
        as_of=date(2026, 12, 28),
        llm_fn=lambda sym, pr: {"decision": "ALLOW", "thesis": "Clean balance sheet.", "confidence": 85},
    )
    assert allow.decision == "ALLOW"
    assert allow.thesis == "Clean balance sheet."
    assert allow.degraded is False

    veto = evaluate_buy_thesis(
        "STOCKS", "BADCO", "OPPORTUNITY", {"rank": 3},
        as_of=date(2026, 12, 28),
        llm_fn=lambda sym, pr: {
            "decision": "VETO",
            "thesis": "Auditor resigned over revenue recognition.",
            "veto_reason": "earnings_quality",
            "red_flags": ["auditor resignation"],
            "confidence": 92,
        },
    )
    assert veto.decision == "VETO"
    assert veto.veto_reason == VetoReason.EARNINGS_QUALITY

    # Outage / exception fails open to ALLOW with degraded=True (never guesses a VETO)
    def _boom(sym: str, pr: str):
        raise RuntimeError("timeout")

    degraded = evaluate_buy_thesis(
        "STOCKS", "TCS", "OPPORTUNITY", {"rank": 2},
        as_of=date(2026, 12, 28),
        llm_fn=_boom,
    )
    assert degraded.decision == "ALLOW"
    assert degraded.degraded is True
    assert degraded.thesis == ""

    # System prompt explicitly excludes F&O options terminology
    assert "Options trading analyst" not in INVEST_THESIS_SYSTEM_PROMPT
    assert "InvestThesisVerdict" in INVEST_THESIS_SYSTEM_PROMPT


def test_stock_engine_respects_llm_veto_and_never_vetoes_stops(tmp_path: Path) -> None:
    ledger = _init_db(tmp_path / "t.db")
    rules = load_invest_rules()
    alerts: list[str] = []

    def _veto_all(book, inst, rule, metrics, **kwargs) -> InvestThesisVerdict:
        return InvestThesisVerdict(
            decision="VETO",
            thesis="Regulatory probe underway.",
            veto_reason=VetoReason.REGULATORY_ACTION,
            confidence=90,
        )

    eng = StockBookEngine(
        ledger=ledger,
        price_source=FixtureStockPriceSource(),
        universe_source=FixtureStockUniverseSource(),
        fundamentals_source=FixtureStockFundamentalsSource(),
        surveillance_source=FixtureStockSurveillanceSource(),
        index_source=FixtureIndexSource(),
        cash_rate_source=FixtureCashRateSource(0.065),
        rules=rules,
        alert_fn=lambda txt: (alerts.append(txt), True)[1],
        thesis_fn=_veto_all,
    )
    decisions = eng.run_daily_evaluation(as_of=date(2026, 12, 28), force_monthly=True)
    vetoes = [d for d in decisions if d["decision_type"] == "VETO"]
    buys = [d for d in decisions if d["decision_type"] == "BUY"]
    assert len(vetoes) == 1
    assert len(buys) == 0
    assert ledger.is_vetoed("STOCKS", vetoes[0]["instrument"], date(2026, 12, 29))

    # Now switch to ALLOW -> BUY includes thesis in alert
    eng.thesis_fn = lambda book, inst, rule, metrics, **kwargs: InvestThesisVerdict(
        decision="ALLOW", thesis="Strong cash flows, no red flags.", confidence=80,
    )
    decisions2 = eng.run_daily_evaluation(as_of=date(2026, 12, 29), force_monthly=False)
    buys2 = [d for d in decisions2 if d["decision_type"] == "BUY"]
    assert len(buys2) == 1
    assert any("Thesis: Strong cash flows, no red flags." in a for a in alerts)

    # Safety stop fires even when thesis_fn always returns VETO
    eng.thesis_fn = _veto_all
    sym = buys2[0]["instrument"]
    stops = eng.check_safety_stops(date(2026, 12, 30), price_override={sym: 1.0})
    assert len(stops) == 1
    assert stops[0]["rule"] == "SAFETY_STOP"
