"""Targeted unit tests for src/invest/mf strategy and fixture simulation (TDD)."""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from pathlib import Path

import pytest

from config.invest_rules_loader import DEFAULT_INVEST_RULES
from src.invest.core.ledger import InvestLedger
from src.invest.core.types import DecisionType
from src.invest.data.fixtures import (
    FixtureCashRateSource,
    FixtureIndexSource,
    FixtureMFMetaSource,
    FixtureMFNavSource,
)
from src.invest.mf.allocation import compute_category_targets
from src.invest.mf.engine import MFBookEngine
from src.invest.mf.jobs import register_invest_jobs
from src.invest.mf.scoring import filter_eligible_funds, rank_funds_in_category
from src.models.schema import _MIGRATIONS


def _make_invest_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "test_invest_mf.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (migration_id TEXT PRIMARY KEY, applied_at TEXT)"
    )
    for m_id, sql in _MIGRATIONS:
        if m_id.startswith(("M177_", "M178_", "M179_", "M180_", "M181_", "M182_", "M183_", "M184_")):
            conn.executescript(sql)
    conn.commit()
    conn.close()
    return db_path


def test_category_allocation_respects_budget_and_bands():
    scores = {
        "LARGE_CORE": 0.12,
        "FLEXI_LM": 0.18,
        "MID_CAP": 0.25,
        "SMALL_CAP": 0.30,
        "MOMENTUM_INDEX": 0.35,
        "GOLD": 0.08,
    }
    cfg = DEFAULT_INVEST_RULES["mf"]

    # Regime ON -> equity budget 90%, cash >= 10%
    on_targets = compute_category_targets(scores, regime_on=True, cfg=cfg)
    assert sum(on_targets.values()) == pytest.approx(0.90, abs=1e-6)
    assert on_targets["LARGE_CORE"] >= 0.20
    assert on_targets["FLEXI_LM"] >= 0.10
    assert on_targets["MOMENTUM_INDEX"] <= 0.15
    assert on_targets["GOLD"] <= 0.10

    # Regime OFF -> equity budget 50%, cash >= 50%
    off_targets = compute_category_targets(scores, regime_on=False, cfg=cfg)
    assert sum(off_targets.values()) == pytest.approx(0.50, abs=1e-6)
    assert off_targets["LARGE_CORE"] >= 0.20
    assert off_targets["FLEXI_LM"] >= 0.10


def test_fund_filtering_and_scoring_uses_updated_weights():
    meta_src = FixtureMFMetaSource()
    nav_src = FixtureMFNavSource()
    as_of = date(2026, 12, 1)
    cfg = DEFAULT_INVEST_RULES["mf"]

    all_meta = meta_src.list_schemes()
    eligible = filter_eligible_funds(all_meta, as_of=as_of, cfg=cfg)
    codes = {m.scheme_code for m in eligible}
    # Small-cap under ₹2,000 Cr or active fund with manager tenure < 2y must be excluded
    assert "SMALL_LOW_AUM" not in codes
    assert "LARGE_NEW_MGR" not in codes
    # Index schemes exempt from manager tenure filter
    assert "NIFTY50_IDX_A" in codes
    assert "LARGE_A" in codes

    ranked = rank_funds_in_category(
        category="LARGE_CAP",
        schemes=eligible,
        nav_source=nav_src,
        benchmark_navs=FixtureIndexSource().get_series("NIFTY500", as_of=as_of),
        as_of=as_of,
    )
    assert len(ranked) >= 2
    assert ranked[0].score >= ranked[1].score


def test_band_min_shortfall_exempt_from_top_half_momentum_deadlock(tmp_path: Path):
    db_path = _make_invest_db(tmp_path)
    ledger = InvestLedger(db_path=db_path, rules=DEFAULT_INVEST_RULES)
    engine = MFBookEngine(
        ledger=ledger,
        nav_source=FixtureMFNavSource(),
        meta_source=FixtureMFMetaSource(),
        index_source=FixtureIndexSource(),
        cash_rate_source=FixtureCashRateSource(),
        rules=DEFAULT_INVEST_RULES,
        alert_fn=lambda msg: True,
    )

    # First day run on fixture data where LARGE_CORE is bottom-half momentum but below 20% band_min
    decisions = engine.run_daily_evaluation(as_of=date(2026, 12, 1), force_monthly=True)
    buys = [d for d in decisions if d["decision_type"] == DecisionType.BUY.value]
    assert len(buys) >= 1
    # Verify a band_min group (LARGE_CORE or FLEXI_LM) can be funded without deadlock
    assert any(b["group"] in ("LARGE_CORE", "FLEXI_LM") for b in buys)


def test_monthly_review_caps_sells_and_respects_unlocked_only_switch(tmp_path: Path):
    db_path = _make_invest_db(tmp_path)
    ledger = InvestLedger(db_path=db_path, rules=DEFAULT_INVEST_RULES)
    ledger.ensure_book("MF", start_date=date(2025, 1, 1), initial_cash=10_000_000.0)

    # Seed 1 unlocked lot (>365d) and 1 locked lot (<365d) of underperforming LARGE_B
    d_id = ledger.log_decision("MF", DecisionType.BUY, "LARGE_B", "SEED", "seed", {}, date(2025, 1, 1))
    ledger.execute_buy("MF", "LARGE_B", "LARGE_CAP", "EQUITY", 500_000.0, 100.0, date(2025, 1, 1), d_id, 0.0, 1.0, 365)
    ledger.execute_buy("MF", "LARGE_B", "LARGE_CAP", "EQUITY", 500_000.0, 110.0, date(2026, 10, 1), d_id, 0.0, 1.0, 365)

    engine = MFBookEngine(
        ledger=ledger,
        nav_source=FixtureMFNavSource(),
        meta_source=FixtureMFMetaSource(),
        index_source=FixtureIndexSource(),
        cash_rate_source=FixtureCashRateSource(),
        rules=DEFAULT_INVEST_RULES,
        alert_fn=lambda msg: True,
    )
    # Force 3 consecutive reviews outside top quartile
    engine.record_underperformance_streak("LARGE_B", 3)
    decisions = engine.run_monthly_review(as_of=date(2026, 12, 1))
    sells = [d for d in decisions if d["decision_type"] == DecisionType.SELL.value]
    assert len(sells) <= DEFAULT_INVEST_RULES["mf"]["monthly_trade_cap"]
    # Locked lot from 2026-10-01 must remain open if switched (only unlocked lots sold)
    remaining = ledger.get_open_lots("MF", "LARGE_B")
    assert any(l.acquired_date == date(2026, 10, 1) for l in remaining)
    assert all(l.acquired_date > date(2025, 12, 1) for l in remaining) or len(sells) == 0


def test_register_invest_jobs_disabled_by_default():
    class _DummyScheduler:
        def __init__(self):
            self.jobs = []

        def add_job(self, *args, **kwargs):
            self.jobs.append(kwargs.get("id"))

    sched = _DummyScheduler()
    register_invest_jobs(sched, enabled=False)
    assert sched.jobs == []
    register_invest_jobs(sched, enabled=True)
    assert len(sched.jobs) == 3
    assert timedelta(days=1).days == 1
