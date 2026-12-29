"""Backtest CLI for the Investments module (§11).

Replays the exact MFBookEngine / StockBookEngine into an isolated temporary SQLite DB.
Mandatory honesty rule: Stock backtests without point-in-time fundamentals and delisted
universe are explicitly labelled BIASED.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from config.holidays import is_trading_day
from config.invest_rules_loader import load_invest_rules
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
from src.invest.data.stock_fixtures import (
    FixtureStockFundamentalsSource,
    FixtureStockPriceSource,
    FixtureStockSurveillanceSource,
    FixtureStockUniverseSource,
)
from src.invest.data.stock_sources import (
    CompositeFundamentalsSource,
    CsvStockFundamentalsSource,
    CsvStockSurveillanceSource,
    CsvStockUniverseSource,
    KiteStockPriceSource,
)
from src.invest.data.xbrl_fundamentals import XbrlStockFundamentalsSource
from src.invest.mf.engine import MFBookEngine
from src.invest.stocks.engine import StockBookEngine
from src.models.schema import _MIGRATIONS


def _init_temp_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    for m_id, sql in _MIGRATIONS:
        if m_id.startswith(("M177_", "M178_", "M179_", "M180_", "M181_", "M182_", "M183_", "M184_", "M185_")):
            conn.executescript(sql)
    conn.commit()
    conn.close()


def _max_drawdown_pct(values: list[float]) -> float:
    peak = 0.0
    max_dd = 0.0
    for v in values:
        if v > peak:
            peak = v
        if peak > 0:
            dd = (peak - v) / peak
            if dd > max_dd:
                max_dd = dd
    return round(max_dd * 100.0, 2)


def run_backtest(
    book: str,
    start_date: date,
    end_date: date,
    source: str = "fixture",
    rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run an isolated replay backtest and return summary metrics."""
    b = book.upper()
    if b not in ("MF", "STOCKS"):
        raise ValueError(f"Unsupported book: {book!r}")
    if end_date < start_date:
        raise ValueError("end_date must be >= start_date")

    cfg = rules or load_invest_rules()
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "backtest.db"
        _init_temp_db(db_path)
        ledger = InvestLedger(db_path=db_path, rules=cfg)

        if b == "MF":
            if source == "amfi":
                meta_src = JsonFileMFMetaSource()
                raw = meta_src.load_raw()
                nav_src = AmfiMFNavSource()
                nav_src.refresh_daily_amfi()
                idx_src = MFIndexProxySource(nav_src, str(raw.get("benchmark_index_scheme_code", "120716")))
                cash_src = MFapiCashRateSource(nav_src, str(raw.get("cash_rate_scheme_code", "119091")))
            else:
                meta_src = FixtureMFMetaSource()
                nav_src = FixtureMFNavSource()
                idx_src = FixtureIndexSource()
                cash_src = FixtureCashRateSource(float(cfg.get("cash_rate_fallback_annual", 0.065)))
            engine: Any = MFBookEngine(ledger, nav_src, meta_src, idx_src, cash_src, cfg)
            biased = False
            bias_reason = None
        else:
            if source == "live":
                meta_src = JsonFileMFMetaSource()
                raw = meta_src.load_raw()
                nav_src = AmfiMFNavSource()
                nav_src.refresh_daily_amfi()
                price_src: Any = KiteStockPriceSource()
                uni_src: Any = CsvStockUniverseSource()
                fund_src: Any = CompositeFundamentalsSource(
                    primary=XbrlStockFundamentalsSource(),
                    fallback=CsvStockFundamentalsSource(),
                )
                surv_src: Any = CsvStockSurveillanceSource()
                idx_src = MFIndexProxySource(nav_src, str(raw.get("benchmark_index_scheme_code", "120716")))
                cash_src = MFapiCashRateSource(nav_src, str(raw.get("cash_rate_scheme_code", "119091")))
                bias_reason = "Kite lacks dividend adjustment & delisted stocks; XBRL/CSV PIT coverage incomplete"
            else:
                price_src = FixtureStockPriceSource()
                uni_src = FixtureStockUniverseSource()
                fund_src = FixtureStockFundamentalsSource()
                surv_src = FixtureStockSurveillanceSource()
                idx_src = FixtureIndexSource()
                cash_src = FixtureCashRateSource(float(cfg.get("cash_rate_fallback_annual", 0.065)))
                bias_reason = "fixture/non-PIT universe and no delisted stocks"
            engine = StockBookEngine(
                ledger=ledger,
                price_source=price_src,
                universe_source=uni_src,
                fundamentals_source=fund_src,
                surveillance_source=surv_src,
                index_source=idx_src,
                cash_rate_source=cash_src,
                rules=cfg,
            )
            biased = True

        cur = start_date
        last_month: tuple[int, int] | None = None
        while cur <= end_date:
            if is_trading_day(cur):
                ym = (cur.year, cur.month)
                is_first = last_month is not None and ym != last_month
                engine.run_daily_evaluation(as_of=cur, force_monthly=(last_month is None or is_first))
                last_month = ym
            cur += timedelta(days=1)

        conn = sqlite3.connect(str(db_path))
        try:
            conn.row_factory = sqlite3.Row
            bk = conn.execute("SELECT * FROM invest_books WHERE book = ?", (b,)).fetchone()
            curve = conn.execute(
                "SELECT equity, benchmark_value FROM invest_equity_curve WHERE book = ? ORDER BY as_of_date ASC",
                (b,),
            ).fetchall()
            txns = conn.execute("SELECT gross_amount FROM invest_ledger WHERE book = ?", (b,)).fetchall()
        finally:
            conn.close()

        init_c = float(bk["initial_cash"]) if bk else float(cfg.get("initial_capital", 10_000_000.0))
        eq_series = [float(r["equity"]) for r in curve] or [init_c]
        final_eq = eq_series[-1]
        years = max(1 / 365.25, (end_date - start_date).days / 365.25)
        months = max(1.0, (end_date - start_date).days / 30.4375)
        cagr_pct = (math.pow(final_eq / init_c, 1.0 / years) - 1.0) * 100.0 if init_c > 0 and final_eq > 0 else 0.0
        avg_eq = sum(eq_series) / len(eq_series)
        turnover_pct = (sum(float(t["gross_amount"]) for t in txns) / avg_eq * 100.0) if avg_eq > 0 else 0.0

        bench_vals = [float(r["benchmark_value"]) for r in curve if r["benchmark_value"] is not None]
        bench_ret_pct = ((bench_vals[-1] / bench_vals[0]) - 1.0) * 100.0 if len(bench_vals) >= 2 and bench_vals[0] > 0 else None

        return {
            "book": b,
            "source": source,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "initial_capital": init_c,
            "final_equity": round(final_eq, 2),
            "cagr_pct": round(cagr_pct, 2),
            "max_drawdown_pct": _max_drawdown_pct(eq_series),
            "trades_count": len(txns),
            "trades_per_month": round(len(txns) / months, 2),
            "turnover_pct": round(turnover_pct, 2),
            "cash_return_accrued": round(float(bk["cash_return_accrued"]), 2) if bk else 0.0,
            "tax_paid": round(float(bk["tax_paid"]), 2) if bk else 0.0,
            "benchmark_return_pct": round(bench_ret_pct, 2) if bench_ret_pct is not None else None,
            "biased": biased,
            "bias_reason": bias_reason,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run isolated Investments module backtest")
    parser.add_argument("--book", choices=["mf", "stocks"], required=True)
    parser.add_argument("--start", required=True, help="Start date YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="End date YYYY-MM-DD")
    parser.add_argument("--source", choices=["fixture", "amfi", "live"], default="fixture")
    args = parser.parse_args()
    res = run_backtest(
        book=args.book,
        start_date=date.fromisoformat(args.start),
        end_date=date.fromisoformat(args.end),
        source=args.source,
    )
    if res["biased"]:
        print(f"WARNING: BIASED BACKTEST — {res['bias_reason']}")
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
