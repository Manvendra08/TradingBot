"""APScheduler job registration for the Investments module (ships disabled by default)."""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

from config.holidays import is_trading_day
from config.invest_rules_loader import load_invest_rules
from src.invest.core.alerts import send_decision_alert
from src.invest.core.ledger import InvestLedger
from src.invest.data.amfi_mfapi import (
    AmfiMFNavSource,
    JsonFileMFMetaSource,
    MFapiCashRateSource,
    MFIndexProxySource,
)
from src.invest.data.fixtures import (
    FixtureCashRateSource,
    FixtureIndexSource,
    FixtureMFMetaSource,
    FixtureMFNavSource,
)
from src.invest.mf.engine import MFBookEngine

log = logging.getLogger("invest.mf.jobs")


def _build_fixture_mf_engine() -> MFBookEngine:
    rules = load_invest_rules()
    return MFBookEngine(
        ledger=InvestLedger(rules=rules),
        nav_source=FixtureMFNavSource(),
        meta_source=FixtureMFMetaSource(),
        index_source=FixtureIndexSource(),
        cash_rate_source=FixtureCashRateSource(float(rules.get("cash_rate_fallback_annual", 0.065))),
        rules=rules,
        alert_fn=send_decision_alert,
    )


def _build_live_mf_engine() -> tuple[MFBookEngine, AmfiMFNavSource]:
    rules = load_invest_rules()
    meta_src = JsonFileMFMetaSource()
    raw_meta = meta_src.load_raw()
    liquid_code = str(raw_meta.get("cash_rate_scheme_code", "119091"))
    bench_code = str(raw_meta.get("benchmark_index_scheme_code", "120716"))
    nav_src = AmfiMFNavSource()
    engine = MFBookEngine(
        ledger=InvestLedger(rules=rules),
        nav_source=nav_src,
        meta_source=meta_src,
        index_source=MFIndexProxySource(nav_src, proxy_scheme_code=bench_code),
        cash_rate_source=MFapiCashRateSource(nav_src, liquid_scheme_code=liquid_code),
        rules=rules,
        alert_fn=send_decision_alert,
    )
    return engine, nav_src


def job_invest_eod_refresh() -> None:
    if not is_trading_day():
        return
    _, nav_src = _build_live_mf_engine()
    count = nav_src.refresh_daily_amfi()
    log.info("[invest] AMFI EOD refresh complete (%d schemes)", count)


def job_invest_daily_eval() -> None:
    if not is_trading_day():
        return
    engine, nav_src = _build_live_mf_engine()
    nav_src.refresh_daily_amfi()
    decisions = engine.run_daily_evaluation(as_of=date.today())
    log.info("[invest] Daily MF eval complete (%d decisions)", len(decisions))


def job_invest_monthly_review() -> None:
    if not is_trading_day():
        return
    engine, nav_src = _build_live_mf_engine()
    nav_src.refresh_daily_amfi()
    decisions = engine.run_monthly_review(as_of=date.today())
    log.info("[invest] Monthly MF review complete (%d decisions)", len(decisions))


def register_invest_jobs(scheduler: Any, enabled: bool = False) -> None:
    """Register invest cron jobs only when explicitly enabled (fail-closed default: False)."""
    if scheduler is None or not enabled:
        log.info("[invest] Jobs disabled (enabled=%s)", enabled)
        return

    scheduler.add_job(
        job_invest_eod_refresh,
        "cron", hour=18, minute=30, day_of_week="mon-fri",
        id="invest_eod_refresh", replace_existing=True,
    )
    scheduler.add_job(
        job_invest_daily_eval,
        "cron", hour=19, minute=0, day_of_week="mon-fri",
        id="invest_daily_eval", replace_existing=True,
    )
    scheduler.add_job(
        job_invest_monthly_review,
        "cron", day="1-7", day_of_week="mon-fri", hour=19, minute=30,
        id="invest_monthly_review", replace_existing=True,
    )
    log.info("[invest] Registered MF jobs with APScheduler")
