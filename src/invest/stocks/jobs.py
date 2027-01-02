"""APScheduler job registration for the Stock book (ships disabled by default)."""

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
from src.invest.data.stock_sources import (
    CompositeFundamentalsSource,
    CsvStockFundamentalsSource,
    CsvStockSurveillanceSource,
    CsvStockUniverseSource,
    KiteStockPriceSource,
)
from src.invest.data.xbrl_fundamentals import XbrlStockFundamentalsSource
from src.invest.stocks.engine import StockBookEngine

log = logging.getLogger("invest.stocks.jobs")


def _is_first_trading_day_of_month(d: date) -> bool:
    if not is_trading_day(d):
        return False
    return not any(is_trading_day(date(d.year, d.month, day)) for day in range(1, d.day))


def _build_live_stock_engine() -> tuple[StockBookEngine, AmfiMFNavSource]:
    rules = load_invest_rules()
    raw_meta = JsonFileMFMetaSource().load_raw()
    liquid_code = str(raw_meta.get("cash_rate_scheme_code", "119091"))
    bench_code = str(raw_meta.get("benchmark_index_scheme_code", "120716"))
    nav_src = AmfiMFNavSource()
    engine = StockBookEngine(
        ledger=InvestLedger(rules=rules),
        price_source=KiteStockPriceSource(),
        universe_source=CsvStockUniverseSource(),
        fundamentals_source=CompositeFundamentalsSource(
            primary=XbrlStockFundamentalsSource(),
            fallback=CsvStockFundamentalsSource(),
        ),
        surveillance_source=CsvStockSurveillanceSource(),
        index_source=MFIndexProxySource(nav_src, proxy_scheme_code=bench_code),
        cash_rate_source=MFapiCashRateSource(nav_src, liquid_scheme_code=liquid_code),
        rules=rules,
        alert_fn=send_decision_alert,
    )
    return engine, nav_src


def job_invest_stocks_daily_eval() -> None:
    if not is_trading_day():
        return
    engine, nav_src = _build_live_stock_engine()
    nav_src.refresh_daily_amfi()
    decisions = engine.run_daily_evaluation(as_of=date.today())
    log.info("[invest] Daily STOCKS eval complete (%d decisions)", len(decisions))


def job_invest_stocks_monthly_review() -> None:
    today = date.today()
    if not _is_first_trading_day_of_month(today):
        return
    engine, nav_src = _build_live_stock_engine()
    nav_src.refresh_daily_amfi()
    decisions = engine.run_daily_evaluation(as_of=today, force_monthly=True)
    log.info("[invest] Monthly STOCKS review complete (%d decisions)", len(decisions))


def register_stock_invest_jobs(scheduler: Any, enabled: bool = False) -> None:
    """Register stock invest cron jobs only when explicitly enabled (fail-closed default: False)."""
    if scheduler is None or not enabled:
        log.info("[invest] STOCKS jobs disabled (enabled=%s)", enabled)
        return

    scheduler.add_job(
        job_invest_stocks_daily_eval,
        "cron", hour=19, minute=10, day_of_week="mon-fri",
        id="invest_stocks_daily_eval", replace_existing=True,
    )
    scheduler.add_job(
        job_invest_stocks_monthly_review,
        "cron", day="1-7", day_of_week="mon-fri", hour=19, minute=40,
        id="invest_stocks_monthly_review", replace_existing=True,
    )
    log.info("[invest] Registered STOCKS jobs with APScheduler")
