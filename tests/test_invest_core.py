"""Targeted unit tests for src/invest core modules (TDD)."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import pytest

from config.holidays import is_trading_day
from config.invest_rules_loader import DEFAULT_INVEST_RULES, load_invest_rules
from config.runtime_config import get_fail_closed_defaults
from src.invest.core.alerts import format_decision_alert
from src.invest.core.costs_tax import (
    calc_mf_buy_charges,
    calc_mf_sell_exit_load,
    compute_fy_label,
    compute_tax_liability_for_fy,
    lot_holding_days,
    select_fifo_lots,
)
from src.invest.core.ledger import (
    InvestLedger,
    compute_input_hash,
)
from src.invest.core.regime import RegimeState, evaluate_regime_series, update_regime_state
from src.invest.core.tranche import TrancheState, evaluate_tranche_allowance
from src.invest.core.types import DecisionType, TaxCategory, TaxLot
from src.models.schema import _MIGRATIONS


def test_runtime_config_invest_flags_fail_closed():
    defaults = get_fail_closed_defaults()
    assert defaults["invest_stocks_enabled"] is False
    assert defaults["invest_mf_enabled"] is False


def test_is_trading_day_handles_weekend_and_holiday():
    assert is_trading_day(date(2026, 12, 26)) is False  # Saturday
    assert is_trading_day(date(2026, 12, 27)) is False  # Sunday
    assert is_trading_day(date(2026, 12, 25)) is False  # Christmas
    assert is_trading_day(date(2026, 12, 28)) is True   # Monday


def test_invest_rules_loader_fail_closed_on_missing_or_corrupt(tmp_path: Path):
    missing = tmp_path / "does_not_exist.json"
    cfg = load_invest_rules(path=missing, force_reload=True)
    assert cfg["tranche"]["equity_pct"] == DEFAULT_INVEST_RULES["tranche"]["equity_pct"]
    assert cfg["regime"]["confirm_sessions"] == 5

    corrupt = tmp_path / "bad.json"
    corrupt.write_text("{not valid json", encoding="utf-8")
    cfg2 = load_invest_rules(path=corrupt, force_reload=True)
    assert cfg2["mf"]["monthly_trade_cap"] == 4

    invalid = tmp_path / "invalid.json"
    invalid.write_text(json.dumps({"tranche": {"equity_pct": 1.5}}), encoding="utf-8")
    cfg3 = load_invest_rules(path=invalid, force_reload=True)
    assert cfg3["tranche"]["equity_pct"] == DEFAULT_INVEST_RULES["tranche"]["equity_pct"]


def test_schema_migrations_include_invest_tables_from_m177():
    ids = [m_id for m_id, _ in _MIGRATIONS]
    assert "M177_create_invest_books" in ids
    assert "M178_create_invest_lots" in ids
    assert "M179_create_invest_ledger" in ids
    assert "M180_create_invest_fy_tax_state" in ids
    assert "M181_create_invest_decisions" in ids
    assert "M182_create_invest_equity_curve" in ids
    assert "M183_create_invest_vetoes" in ids


def test_regime_five_day_confirmation():
    state = RegimeState(is_on=True, below_streak=0, above_streak=0)
    # 4 days below 200DMA should NOT flip OFF
    for _ in range(4):
        state = update_regime_state(state, close=95.0, dma200=100.0, confirm_sessions=5)
        assert state.is_on is True
    # 5th consecutive day flips OFF
    state = update_regime_state(state, close=95.0, dma200=100.0, confirm_sessions=5)
    assert state.is_on is False
    # 1 day above resets below streak; still OFF until 5 consecutive above
    for _ in range(4):
        state = update_regime_state(state, close=105.0, dma200=100.0, confirm_sessions=5)
        assert state.is_on is False
    state = update_regime_state(state, close=105.0, dma200=100.0, confirm_sessions=5)
    assert state.is_on is True

    # Series helper with 200-day warmup check
    closes = [100.0] * 200 + [90.0] * 5
    assert evaluate_regime_series(closes, sma_window=200, confirm_sessions=5).is_on is False


def test_tranche_sizing_floor_and_acceleration():
    rules = DEFAULT_INVEST_RULES["tranche"]
    # Normal mode on ₹1 Cr book -> ₹5L tranche, 2/wk max
    al = evaluate_tranche_allowance(
        TrancheState(
            as_of=date(2026, 1, 15),
            book_start=date(2026, 1, 1),
            book_equity=10_000_000.0,
            free_cash=10_000_000.0,
            holdings_value=0.0,
            tranches_this_week=0,
            in_accelerated_mode=False,
        ),
        rules,
    )
    assert al.allowed is True
    assert al.amount == pytest.approx(500_000.0)
    assert al.accelerated is False
    assert al.max_per_week == 2

    # Compounded book at ₹1.4 Cr -> tranche scales to 5% = ₹7L
    al_scaled = evaluate_tranche_allowance(
        TrancheState(
            as_of=date(2026, 2, 1),
            book_start=date(2026, 1, 1),
            book_equity=14_000_000.0,
            free_cash=4_000_000.0,
            holdings_value=10_000_000.0,
            tranches_this_week=1,
            in_accelerated_mode=False,
        ),
        rules,
    )
    assert al_scaled.allowed is True
    assert al_scaled.amount == pytest.approx(700_000.0)

    # Free cash below ₹2.5L floor blocks tranche
    al_floor = evaluate_tranche_allowance(
        TrancheState(
            as_of=date(2026, 2, 1),
            book_start=date(2026, 1, 1),
            book_equity=10_000_000.0,
            free_cash=200_000.0,
            holdings_value=9_800_000.0,
            tranches_this_week=0,
            in_accelerated_mode=False,
        ),
        rules,
    )
    assert al_floor.allowed is False
    assert al_floor.amount == 0.0

    # ≥90 calendar days & <50% deployed enters accelerated mode (3/wk)
    al_acc = evaluate_tranche_allowance(
        TrancheState(
            as_of=date(2026, 4, 5),
            book_start=date(2026, 1, 1),
            book_equity=10_000_000.0,
            free_cash=6_000_000.0,
            holdings_value=4_000_000.0,
            tranches_this_week=2,
            in_accelerated_mode=False,
        ),
        rules,
    )
    assert al_acc.accelerated is True
    assert al_acc.max_per_week == 3
    assert al_acc.allowed is True

    # Stays in accelerated mode between 50% and 79.9% deployed
    al_hyst = evaluate_tranche_allowance(
        TrancheState(
            as_of=date(2026, 4, 15),
            book_start=date(2026, 1, 1),
            book_equity=10_000_000.0,
            free_cash=3_000_000.0,
            holdings_value=7_000_000.0,
            tranches_this_week=0,
            in_accelerated_mode=True,
        ),
        rules,
    )
    assert al_hyst.accelerated is True

    # Exits accelerated mode at ≥80% deployed
    al_exit = evaluate_tranche_allowance(
        TrancheState(
            as_of=date(2026, 4, 20),
            book_start=date(2026, 1, 1),
            book_equity=10_000_000.0,
            free_cash=2_000_000.0,
            holdings_value=8_000_000.0,
            tranches_this_week=0,
            in_accelerated_mode=True,
        ),
        rules,
    )
    assert al_exit.accelerated is False


def test_mf_charges_exit_load_and_fy_delta_tax_setoff():
    tax_cfg = DEFAULT_INVEST_RULES["costs_tax"]
    assert calc_mf_buy_charges(500_000.0, tax_cfg) == pytest.approx(25.0)  # 0.005%

    lot_old = TaxLot(
        lot_id=1,
        book="MF",
        instrument="MF001",
        category="LARGE_CAP",
        tax_category=TaxCategory.EQUITY,
        acquired_date=date(2025, 1, 1),
        qty_remaining=100.0,
        unit_cost=100.0,
        exit_load_pct=1.0,
        exit_load_days=365,
    )
    lot_new = TaxLot(
        lot_id=2,
        book="MF",
        instrument="MF001",
        category="LARGE_CAP",
        tax_category=TaxCategory.EQUITY,
        acquired_date=date(2026, 10, 1),
        qty_remaining=100.0,
        unit_cost=120.0,
        exit_load_pct=1.0,
        exit_load_days=365,
    )
    assert lot_holding_days(lot_old, date(2026, 12, 1)) > 365
    assert calc_mf_sell_exit_load(lot_old, 100.0, 150.0, date(2026, 12, 1)) == 0.0
    assert calc_mf_sell_exit_load(lot_new, 50.0, 150.0, date(2026, 12, 1)) == pytest.approx(75.0)

    # Unlocked-only FIFO selection excludes lot_new
    picked = select_fifo_lots([lot_new, lot_old], qty_needed=150.0, as_of=date(2026, 12, 1), unlocked_only=True)
    assert len(picked) == 1
    assert picked[0][0].lot_id == 1
    assert picked[0][1] == pytest.approx(100.0)

    # Indian FY label
    assert compute_fy_label(date(2026, 3, 31)) == "FY2025-26"
    assert compute_fy_label(date(2026, 4, 1)) == "FY2026-27"

    # Equity FY tax with LTCG ₹1.25L exemption and STCL offsetting STCG & LTCG
    t1 = compute_tax_liability_for_fy(
        eq_stcg=100_000.0, eq_ltcg=225_000.0, gold_stcg=0.0, gold_ltcg=0.0, debt_gain=0.0, cfg=tax_cfg
    )
    # STCG: 100k * 20% = 20k; LTCG: (225k - 125k) * 12.5% = 12.5k => 32.5k
    assert t1 == pytest.approx(32_500.0)

    # STCL of -100k offsets the 100k STCG => only LTCG remains
    t2 = compute_tax_liability_for_fy(
        eq_stcg=0.0, eq_ltcg=225_000.0, gold_stcg=0.0, gold_ltcg=0.0, debt_gain=0.0, cfg=tax_cfg
    )
    assert t2 == pytest.approx(12_500.0)

    # Gold LTCG taxed at 12.5% (NOT debt slab 30%)
    t_gold = compute_tax_liability_for_fy(
        eq_stcg=0.0, eq_ltcg=0.0, gold_stcg=0.0, gold_ltcg=100_000.0, debt_gain=0.0, cfg=tax_cfg
    )
    assert t_gold == pytest.approx(12_500.0)

    # Debt fund gain taxed at slab 30%
    t_debt = compute_tax_liability_for_fy(
        eq_stcg=0.0, eq_ltcg=0.0, gold_stcg=0.0, gold_ltcg=0.0, debt_gain=100_000.0, cfg=tax_cfg
    )
    assert t_debt == pytest.approx(30_000.0)


def _make_invest_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "test_invest.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (migration_id TEXT PRIMARY KEY, applied_at TEXT)"
    )
    for m_id, sql in _MIGRATIONS:
        if m_id.startswith(("M177_", "M178_", "M179_", "M180_", "M181_", "M182_", "M183_")):
            conn.executescript(sql)
    conn.commit()
    conn.close()
    return db_path


def test_ledger_buy_sell_fy_tax_refund_delta_and_cash_accrual(tmp_path: Path):
    db_path = _make_invest_db(tmp_path)
    ledger = InvestLedger(db_path=db_path, rules=DEFAULT_INVEST_RULES)
    ledger.ensure_book("MF", start_date=date(2026, 4, 1), initial_cash=10_000_000.0)

    # Buy ₹5L of MF001 @ NAV 100
    d_buy = ledger.log_decision(
        book="MF",
        decision_type=DecisionType.BUY,
        instrument="MF001",
        rule="OPPORTUNITY",
        reason="Top category pullback",
        inputs={"nav": 100.0, "rank": 1},
        as_of=date(2026, 4, 1),
    )
    ledger.execute_buy(
        book="MF",
        instrument="MF001",
        category="LARGE_CAP",
        tax_category=TaxCategory.EQUITY,
        gross_amount=500_000.0,
        price=100.0,
        trade_date=date(2026, 4, 1),
        decision_id=d_buy,
        charges=25.0,
        exit_load_pct=1.0,
        exit_load_days=365,
    )
    book = ledger.get_book("MF")
    assert book["cash"] == pytest.approx(9_499_975.0)
    lots = ledger.get_open_lots("MF", "MF001")
    assert len(lots) == 1
    assert lots[0].qty_remaining == pytest.approx(5_000.0)

    # Sell half at a gain of ₹1,00,000 (price=140, 2500 units, STCG, unlocked_only=False)
    res_gain = ledger.execute_sell(
        book="MF",
        instrument="MF001",
        qty=2_500.0,
        price=140.0,
        trade_date=date(2026, 5, 1),
        decision_id=d_buy,
        unlocked_only=False,
    )
    # Gross gain = 2500 * (140 - 100) = 100,000; exit load 1% of 350,000 = 3,500; net gain = 96,500
    # STCG tax = 96,500 * 20% = 19,300
    assert res_gain["tax_delta"] == pytest.approx(19_300.0)

    # Sell remaining half at a loss of ₹1,00,000 (price=60) -> FY STCG resets to negative -> FULL tax refund delta!
    res_loss = ledger.execute_sell(
        book="MF",
        instrument="MF001",
        qty=2_500.0,
        price=60.0,
        trade_date=date(2026, 6, 1),
        decision_id=d_buy,
        unlocked_only=False,
    )
    assert res_loss["tax_delta"] == pytest.approx(-19_300.0)
    book_after = ledger.get_book("MF")
    assert book_after["tax_paid"] == pytest.approx(0.0)

    # Accrue daily liquid cash return
    accrued = ledger.accrue_daily_cash_return("MF", annual_rate=0.065, as_of=date(2026, 6, 2))
    assert accrued > 0.0

    # Input hash determinism & alert formatting
    h1 = compute_input_hash({"b": 2, "a": 1})
    h2 = compute_input_hash({"a": 1, "b": 2})
    assert h1 == h2
    msg = format_decision_alert(
        book="MF",
        decision_type=DecisionType.BUY,
        instrument="MF_NIFTY50",
        amount=500_000.0,
        units=2500.0,
        price=200.0,
        reason="band_min fill",
        thesis="Low TER index anchor.",
        deployed=500_000.0,
        equity=10_000_000.0,
        tranche_index=1,
    )
    assert "INVEST · MF · BUY" in msg
    assert "MF_NIFTY50" in msg
    assert timedelta(days=1).days == 1
