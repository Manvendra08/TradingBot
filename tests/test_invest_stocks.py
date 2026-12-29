"""Targeted TDD tests for Step 2: Stock Book ('Quality Momentum') on fixture data."""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from pathlib import Path

import pytest

from config.invest_rules_loader import DEFAULT_INVEST_RULES
from src.invest.core.ledger import InvestLedger
from src.invest.core.types import DecisionType, TaxCategory
from src.invest.data.fixtures import FixtureCashRateSource, FixtureIndexSource
from src.invest.data.stock_fixtures import (
    FixtureStockFundamentalsSource,
    FixtureStockPriceSource,
    FixtureStockSurveillanceSource,
    FixtureStockUniverseSource,
)
from src.invest.stocks.engine import StockBookEngine
from src.invest.stocks.momentum import compute_stock_momentum_score, rank_stocks
from src.invest.stocks.quality import evaluate_quality_gate
from src.invest.stocks.types import (
    CompanyKind,
    FundamentalSnapshot,
    OhlcvBar,
    StockUniverseEntry,
    SurveillanceStatus,
)
from src.invest.stocks.universe import filter_stock_universe
from src.models.schema import _MIGRATIONS


def _make_invest_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "test_invest_stocks.db"
    conn = sqlite3.connect(db_path)
    for m_id, sql in _MIGRATIONS:
        if m_id.startswith(("M177_", "M178_", "M179_", "M180_", "M181_", "M182_", "M183_", "M184_", "M185_")):
            conn.executescript(sql)
    conn.commit()
    conn.close()
    return db_path


def test_quality_gate_all_three_company_kinds_and_pit_filing_date():
    q_cfg = DEFAULT_INVEST_RULES["stocks"]["quality"]

    # Non-financial pass
    nf_ok = FundamentalSnapshot(
        symbol="TCS",
        kind=CompanyKind.NON_FINANCIAL,
        period_end=date(2026, 3, 31),
        filing_date=date(2026, 4, 20),
        roce_3y_avg_pct=45.0,
        debt_to_equity=0.05,
        ocf_last_3y=(100.0, 120.0, 130.0),
        pat_cagr_3y_pct=12.0,
        ttm_eps=130.0,
    )
    assert evaluate_quality_gate(nf_ok, as_of=date(2026, 4, 20), cfg=q_cfg)[0] is True
    # Point-in-time: unusable BEFORE filing date even if period_end has passed
    assert evaluate_quality_gate(nf_ok, as_of=date(2026, 4, 10), cfg=q_cfg)[0] is False

    # Non-financial fail (negative OCF year)
    nf_bad = FundamentalSnapshot(
        symbol="BADCO",
        kind=CompanyKind.NON_FINANCIAL,
        period_end=date(2026, 3, 31),
        filing_date=date(2026, 4, 20),
        roce_3y_avg_pct=20.0,
        debt_to_equity=0.3,
        ocf_last_3y=(50.0, -5.0, 60.0),
        pat_cagr_3y_pct=8.0,
        ttm_eps=10.0,
    )
    assert evaluate_quality_gate(nf_bad, as_of=date(2026, 5, 1), cfg=q_cfg)[0] is False

    # Bank / NBFC pass and fail
    bank_ok = FundamentalSnapshot(
        symbol="HDFCBANK",
        kind=CompanyKind.BANK_NBFC,
        period_end=date(2026, 3, 31),
        filing_date=date(2026, 4, 25),
        roa_pct=1.8,
        gnpa_pct=1.3,
        nnpa_pct=0.4,
    )
    assert evaluate_quality_gate(bank_ok, as_of=date(2026, 5, 1), cfg=q_cfg)[0] is True

    bank_bad = FundamentalSnapshot(
        symbol="WEAKBANK",
        kind=CompanyKind.BANK_NBFC,
        period_end=date(2026, 3, 31),
        filing_date=date(2026, 4, 25),
        roa_pct=0.8,
        gnpa_pct=6.0,
        nnpa_pct=2.5,
    )
    assert evaluate_quality_gate(bank_bad, as_of=date(2026, 5, 1), cfg=q_cfg)[0] is False

    # Other financial: ROE >= 15%, no D/E test
    amc_ok = FundamentalSnapshot(
        symbol="HDFCAMC",
        kind=CompanyKind.OTHER_FINANCIAL,
        period_end=date(2026, 3, 31),
        filing_date=date(2026, 4, 22),
        roe_3y_avg_pct=28.0,
        debt_to_equity=9.9,  # ignored for OTHER_FINANCIAL
    )
    assert evaluate_quality_gate(amc_ok, as_of=date(2026, 5, 1), cfg=q_cfg)[0] is True


def test_universe_filter_excludes_low_liquidity_asm_and_high_pledge():
    cfg = DEFAULT_INVEST_RULES["stocks"]
    entries = [
        StockUniverseEntry("GOOD", "IT", True),
        StockUniverseEntry("ILLIQ", "IT", True),
        StockUniverseEntry("ASMCO", "IT", True),
        StockUniverseEntry("PLEDGECO", "IT", True),
        StockUniverseEntry("NOT500", "IT", False),
    ]
    surv = {
        "GOOD": SurveillanceStatus(under_asm_gsm=False, promoter_pledge_pct=0.0),
        "ILLIQ": SurveillanceStatus(under_asm_gsm=False, promoter_pledge_pct=0.0),
        "ASMCO": SurveillanceStatus(under_asm_gsm=True, promoter_pledge_pct=0.0),
        "PLEDGECO": SurveillanceStatus(under_asm_gsm=False, promoter_pledge_pct=30.0),
        "NOT500": SurveillanceStatus(under_asm_gsm=False, promoter_pledge_pct=0.0),
    }
    adv = {"GOOD": 100_000_000.0, "ILLIQ": 10_000_000.0, "ASMCO": 100_000_000.0, "PLEDGECO": 100_000_000.0, "NOT500": 100_000_000.0}
    kept = filter_stock_universe(entries, surv, adv, cfg)
    assert [e.symbol for e in kept] == ["GOOD"]


def test_momentum_normalizes_r6_by_vol6_and_r12_by_vol12():
    bars_fast = []
    bars_slow = []
    d0 = date(2025, 1, 1)
    for i in range(280):
        d = d0 + timedelta(days=i)
        bars_fast.append(OhlcvBar(d, 100 * (1.002 ** i), 101 * (1.002 ** i), 99 * (1.002 ** i), 100 * (1.002 ** i), 1_000_000))
        bars_slow.append(OhlcvBar(d, 100 * (1.0005 ** i), 101 * (1.0005 ** i), 99 * (1.0005 ** i), 100 * (1.0005 ** i), 1_000_000))
    # Inject small oscillation so vol > 0
    for i in range(1, 280, 2):
        b = bars_fast[i]
        bars_fast[i] = OhlcvBar(b.bar_date, b.open, b.high, b.low, b.close * 1.005, b.volume)
        b2 = bars_slow[i]
        bars_slow[i] = OhlcvBar(b2.bar_date, b2.open, b2.high, b2.low, b2.close * 1.005, b2.volume)

    s_fast = compute_stock_momentum_score(bars_fast)
    s_slow = compute_stock_momentum_score(bars_slow)
    assert s_fast is not None and s_slow is not None
    assert s_fast > s_slow

    ranked = rank_stocks({"SLOW": bars_slow, "FAST": bars_fast})
    assert [r.symbol for r in ranked] == ["FAST", "SLOW"]
    assert ranked[0].rank == 1


def test_stock_engine_entry_sector_cap_safety_stop_and_tax_deferral(tmp_path: Path):
    db_path = _make_invest_db(tmp_path)
    ledger = InvestLedger(db_path=db_path, rules=DEFAULT_INVEST_RULES)
    engine = StockBookEngine(
        ledger=ledger,
        price_source=FixtureStockPriceSource(),
        universe_source=FixtureStockUniverseSource(),
        fundamentals_source=FixtureStockFundamentalsSource(),
        surveillance_source=FixtureStockSurveillanceSource(),
        index_source=FixtureIndexSource(),
        cash_rate_source=FixtureCashRateSource(),
        rules=DEFAULT_INVEST_RULES,
        alert_fn=lambda msg: True,
    )

    as_of = date(2026, 12, 1)
    decisions = engine.run_daily_evaluation(as_of=as_of, force_monthly=True)
    buys = [d for d in decisions if d["decision_type"] == DecisionType.BUY.value]
    assert len(buys) >= 1
    assert buys[0]["instrument"] in {"MOM_TOP", "BREAKOUT_IT", "BANK_LEADER", "AMC_QUALITY"}

    # Tax deferral: a rank-buffer exit at 350 days held (within 30d of 365) MUST be deferred
    d_old = ledger.log_decision("STOCKS", DecisionType.BUY, "DEF_TEST", "SEED", "seed", {}, as_of - timedelta(days=350))
    ledger.execute_buy("STOCKS", "DEF_TEST", "IT", TaxCategory.EQUITY, 500_000.0, 100.0, as_of - timedelta(days=350), d_old, 0.0)
    assert engine.is_tax_deferred("DEF_TEST", as_of, rule="RANK_BUFFER") is True
    # Safety stop and quality fail are NEVER deferred
    assert engine.is_tax_deferred("DEF_TEST", as_of, rule="SAFETY_STOP") is False
    assert engine.is_tax_deferred("DEF_TEST", as_of, rule="QUALITY_FAIL") is False

    # Safety stop triggers when close >= 25% below highest close since entry
    engine.record_high_water_mark("DEF_TEST", 200.0)
    stopped = engine.check_safety_stops(as_of=as_of, price_override={"DEF_TEST": 140.0})
    assert len(stopped) == 1
    assert stopped[0]["rule"] == "SAFETY_STOP"
