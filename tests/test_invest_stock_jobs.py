"""Tests for Stock book APScheduler jobs and surveillance pre-filtering."""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock

from src.invest.stocks import jobs as stock_jobs
from src.invest.stocks.engine import StockBookEngine
from src.invest.stocks.types import StockUniverseEntry, SurveillanceStatus


def test_register_stock_invest_jobs_respects_enabled_flag() -> None:
    sched = MagicMock()
    stock_jobs.register_stock_invest_jobs(sched, enabled=False)
    sched.add_job.assert_not_called()

    stock_jobs.register_stock_invest_jobs(sched, enabled=True)
    assert sched.add_job.call_count == 2
    ids = {c.kwargs["id"] for c in sched.add_job.call_args_list}
    assert ids == {"invest_stocks_daily_eval", "invest_stocks_monthly_review"}


def test_first_trading_day_of_month_skips_weekends_and_later_days(monkeypatch) -> None:
    # Pretend Jan 1 (Fri) is a holiday, Jan 2-3 weekend, Jan 4 (Mon) first trading day
    trading = {date(2027, 1, 4), date(2027, 1, 5)}
    monkeypatch.setattr(stock_jobs, "is_trading_day", lambda d=None: d in trading)

    assert stock_jobs._is_first_trading_day_of_month(date(2027, 1, 1)) is False
    assert stock_jobs._is_first_trading_day_of_month(date(2027, 1, 4)) is True
    assert stock_jobs._is_first_trading_day_of_month(date(2027, 1, 5)) is False


def test_job_invest_stocks_daily_eval_skips_non_trading_day(monkeypatch) -> None:
    monkeypatch.setattr(stock_jobs, "is_trading_day", lambda d=None: False)
    called = False

    def _boom():
        nonlocal called
        called = True
        raise AssertionError("Should not build engine on non-trading day")

    monkeypatch.setattr(stock_jobs, "_build_live_stock_engine", _boom)
    stock_jobs.job_invest_stocks_daily_eval()
    assert not called


def test_job_invest_stocks_daily_and_monthly_invoke_engine(monkeypatch) -> None:
    fake_engine = MagicMock()
    fake_engine.run_daily_evaluation.return_value = [{"decision_type": "BUY"}]
    fake_nav = MagicMock()

    monkeypatch.setattr(stock_jobs, "is_trading_day", lambda d=None: True)
    monkeypatch.setattr(stock_jobs, "_is_first_trading_day_of_month", lambda d: True)
    monkeypatch.setattr(stock_jobs, "_build_live_stock_engine", lambda: (fake_engine, fake_nav))

    stock_jobs.job_invest_stocks_daily_eval()
    fake_nav.refresh_daily_amfi.assert_called_once()
    fake_engine.run_daily_evaluation.assert_called_once_with(as_of=date.today())

    fake_nav.reset_mock()
    fake_engine.reset_mock()
    stock_jobs.job_invest_stocks_monthly_review()
    fake_nav.refresh_daily_amfi.assert_called_once()
    fake_engine.run_daily_evaluation.assert_called_once_with(as_of=date.today(), force_monthly=True)


def test_refresh_rankings_skips_price_fetch_without_surveillance_or_index() -> None:
    price_src = MagicMock()
    price_src.get_history.return_value = []
    uni_src = MagicMock()
    uni_src.list_constituents.return_value = [
        StockUniverseEntry(symbol="IN_INDEX_NO_SURV", sector="IT", in_nifty500=True),
        StockUniverseEntry(symbol="OUT_OF_INDEX", sector="IT", in_nifty500=False),
        StockUniverseEntry(symbol="VALID", sector="IT", in_nifty500=True),
    ]
    surv_src = MagicMock()
    surv_src.get_status.side_effect = lambda sym, as_of: (
        SurveillanceStatus(under_asm_gsm=False, promoter_pledge_pct=0.0) if sym == "VALID" else None
    )
    fund_src = MagicMock()
    fund_src.get_latest_filing.return_value = None

    engine = StockBookEngine(
        ledger=MagicMock(),
        price_source=price_src,
        universe_source=uni_src,
        fundamentals_source=fund_src,
        surveillance_source=surv_src,
        index_source=MagicMock(),
        cash_rate_source=MagicMock(),
        rules={"stocks": {"quality": {}}},
    )
    engine._refresh_rankings(date(2027, 1, 4))
    price_src.get_history.assert_called_once_with("VALID", date(2027, 1, 4))
