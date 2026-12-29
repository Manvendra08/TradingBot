"""Targeted unit tests for stock real-data sources (primary XBRL + Kite/CSV fallback)."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

from src.invest.data.stock_sources import (
    CompositeFundamentalsSource,
    CsvStockFundamentalsSource,
    CsvStockSurveillanceSource,
    CsvStockUniverseSource,
    KiteStockPriceSource,
)
from src.invest.data.xbrl_fundamentals import (
    XbrlStockFundamentalsSource,
    aggregate_filings_to_snapshot,
    parse_reg33_xml_facts,
)
from src.invest.stocks.types import CompanyKind, FundamentalSnapshot


class _FakeKiteClient:
    def __init__(self, candles: list[dict], token: int = 738561) -> None:
        self.candles = candles
        self.token = token
        self.calls = 0

    def resolve_instrument_token(self, symbol: str) -> int | None:
        return self.token if symbol == "RELIANCE" else None

    def get_historical_candles(self, **kwargs) -> list[dict]:
        self.calls += 1
        return self.candles


def _sample_reg33_xml(
    start: str,
    end: str,
    *,
    pbt: float,
    pat: float,
    finance_costs: float,
    equity_cap: float,
    reserves: float,
    debt: float,
    ocf: float,
    eps: float,
) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<xbrl xmlns="http://www.xbrl.org/2003/instance"
      xmlns:in-bse-fin="http://www.bseindia.com/xbrl/fin/2020-03-31/in-bse-fin">
  <context id="OneD">
    <entity><identifier scheme="http://www.bseindia.com">500325</identifier></entity>
    <period><startDate>{start}</startDate><endDate>{end}</endDate></period>
  </context>
  <context id="OneI">
    <entity><identifier scheme="http://www.bseindia.com">500325</identifier></entity>
    <period><instant>{end}</instant></period>
  </context>
  <in-bse-fin:ProfitBeforeTax contextRef="OneD">{pbt}</in-bse-fin:ProfitBeforeTax>
  <in-bse-fin:ProfitLossForPeriod contextRef="OneD">{pat}</in-bse-fin:ProfitLossForPeriod>
  <in-bse-fin:FinanceCosts contextRef="OneD">{finance_costs}</in-bse-fin:FinanceCosts>
  <in-bse-fin:BasicEarningsLossPerShare contextRef="OneD">{eps}</in-bse-fin:BasicEarningsLossPerShare>
  <in-bse-fin:PaidUpValueOfEquityShareCapital contextRef="OneI">{equity_cap}</in-bse-fin:PaidUpValueOfEquityShareCapital>
  <in-bse-fin:ReservesExcludingRevaluationReserves contextRef="OneI">{reserves}</in-bse-fin:ReservesExcludingRevaluationReserves>
  <in-bse-fin:Borrowings contextRef="OneI">{debt}</in-bse-fin:Borrowings>
  <in-bse-fin:CashFlowsFromUsedInOperatingActivities contextRef="OneD">{ocf}</in-bse-fin:CashFlowsFromUsedInOperatingActivities>
</xbrl>
""".encode("utf-8")


def _sample_bank_xml(end: str, pat: float, assets: float, gnpa: float, nnpa: float) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<xbrl xmlns="http://www.xbrl.org/2003/instance"
      xmlns:in-bse-fin="http://www.bseindia.com/xbrl/fin/2020-03-31/in-bse-fin">
  <context id="OneD">
    <entity><identifier scheme="http://www.bseindia.com">500180</identifier></entity>
    <period><startDate>2025-04-01</startDate><endDate>{end}</endDate></period>
  </context>
  <in-bse-fin:InterestEarned contextRef="OneD">10000</in-bse-fin:InterestEarned>
  <in-bse-fin:ProfitLossForPeriod contextRef="OneD">{pat}</in-bse-fin:ProfitLossForPeriod>
  <in-bse-fin:TotalAssets contextRef="OneD">{assets}</in-bse-fin:TotalAssets>
  <in-bse-fin:PercentageOfGrossNonPerformingAssets contextRef="OneD">{gnpa}</in-bse-fin:PercentageOfGrossNonPerformingAssets>
  <in-bse-fin:PercentageOfNetNonPerformingAssets contextRef="OneD">{nnpa}</in-bse-fin:PercentageOfNetNonPerformingAssets>
</xbrl>
""".encode("utf-8")


def test_kite_stock_price_source_caches_and_filters_as_of(tmp_path: Path) -> None:
    fake = _FakeKiteClient(
        [
            {"date": datetime(2026, 12, 24), "open": 100, "high": 105, "low": 99, "close": 104, "volume": 1000},
            {"date": datetime(2026, 12, 28), "open": 104, "high": 108, "low": 103, "close": 107, "volume": 1500},
            {"date": datetime(2026, 12, 30), "open": 107, "high": 110, "low": 106, "close": 109, "volume": 2000},
        ]
    )
    src = KiteStockPriceSource(kite_client=fake, cache_dir=tmp_path)
    bars = src.get_history("RELIANCE", as_of=date(2026, 12, 28))
    assert [b.bar_date for b in bars] == [date(2026, 12, 24), date(2026, 12, 28)]
    assert fake.calls == 1

    # Second call served from disk cache
    bars_cached = src.get_history("RELIANCE", as_of=date(2026, 12, 28))
    assert len(bars_cached) == 2
    assert fake.calls == 1

    # Invalid symbol fails closed
    assert src.get_history("../BAD", as_of=date(2026, 12, 28)) == []


def test_csv_universe_picks_latest_monthly_not_after_as_of(tmp_path: Path) -> None:
    (tmp_path / "nifty500_2026-10.csv").write_text("Symbol,Industry\nTCS,IT\n", encoding="utf-8")
    (tmp_path / "nifty500_2026-11.csv").write_text("Symbol,Industry\nINFY,IT\nHDFCBANK,Financials\n", encoding="utf-8")
    (tmp_path / "nifty500_2027-01.csv").write_text("Symbol,Industry\nFUTURE,IT\n", encoding="utf-8")

    src = CsvStockUniverseSource(data_dir=tmp_path)
    nov = src.list_constituents(date(2026, 12, 15))
    assert [e.symbol for e in nov] == ["INFY", "HDFCBANK"]
    oct_res = src.list_constituents(date(2026, 10, 20))
    assert [e.symbol for e in oct_res] == ["TCS"]


def test_csv_surveillance_and_pit_fundamentals_fail_closed(tmp_path: Path) -> None:
    surv_csv = tmp_path / "surveillance.csv"
    surv_csv.write_text("symbol,under_asm_gsm,promoter_pledge_pct\nTCS,false,0.0\nRISKY,true,30.0\n", encoding="utf-8")
    surv = CsvStockSurveillanceSource(path=surv_csv)
    assert surv.get_status("TCS", date(2026, 12, 1)).under_asm_gsm is False
    assert surv.get_status("RISKY", date(2026, 12, 1)).under_asm_gsm is True
    assert surv.get_status("UNKNOWN", date(2026, 12, 1)) is None

    fund_csv = tmp_path / "fundamentals_pit.csv"
    fund_csv.write_text(
        "symbol,kind,period_end,filing_date,roce_3y_avg_pct,debt_to_equity,ocf_y1,ocf_y2,ocf_y3,pat_cagr_3y_pct,ttm_eps\n"
        "TCS,NON_FINANCIAL,2026-06-30,2026-07-15,42.0,0.02,100,110,120,10.0,120.0\n"
        "TCS,NON_FINANCIAL,2026-09-30,2026-10-20,45.0,0.01,110,120,130,11.0,125.0\n",
        encoding="utf-8",
    )
    fsrc = CsvStockFundamentalsSource(path=fund_csv)
    assert fsrc.get_latest_filing("TCS", date(2026, 7, 14)) is None
    jul = fsrc.get_latest_filing("TCS", date(2026, 8, 1))
    assert jul is not None and jul.roce_3y_avg_pct == 42.0
    nov = fsrc.get_latest_filing("TCS", date(2026, 11, 1))
    assert nov is not None and nov.roce_3y_avg_pct == 45.0


def test_xbrl_parser_multi_year_aggregation_and_zero_preservation(tmp_path: Path) -> None:
    sym_dir = tmp_path / "ACME"
    sym_dir.mkdir()
    manifest = []
    for yr, pbt, pat, ocf in [(2023, 100, 75, 80), (2024, 130, 95, 100), (2025, 160, 120, 130), (2026, 200, 150, 160)]:
        fname = f"fy{yr}.xml"
        (sym_dir / fname).write_bytes(
            _sample_reg33_xml(
                f"{yr-1}-04-01", f"{yr}-03-31",
                pbt=pbt, pat=pat, finance_costs=10, equity_cap=100, reserves=400, debt=100, ocf=ocf, eps=25.0,
            )
        )
        manifest.append({"file": fname, "filing_date": f"{yr}-05-15", "kind": "NON_FINANCIAL"})
    (sym_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    xsrc = XbrlStockFundamentalsSource(xbrl_dir=tmp_path)
    # PIT check before FY26 filing
    s25 = xsrc.get_latest_filing("ACME", date(2026, 5, 1))
    assert s25 is not None and s25.period_end == date(2025, 3, 31)
    assert s25.pat_cagr_3y_pct is None  # only 3 annuals filed so far

    s26 = xsrc.get_latest_filing("ACME", date(2026, 6, 1))
    assert s26 is not None
    assert s26.roce_3y_avg_pct is not None and s26.roce_3y_avg_pct > 20.0
    assert s26.debt_to_equity == 0.2
    assert s26.ocf_last_3y == (100.0, 130.0, 160.0)
    assert s26.pat_cagr_3y_pct is not None and s26.pat_cagr_3y_pct > 25.0
    assert s26.ttm_eps == 25.0

    # Zero nnpa must NOT be treated as falsy/missing
    bank = parse_reg33_xml_facts(
        _sample_bank_xml("2026-03-31", pat=1500, assets=100000, gnpa=1.1, nnpa=0.0),
        symbol="HDFCBANK",
        filing_date=date(2026, 4, 20),
        prefer_nse_xbrl_parser=False,
    )
    assert bank is not None
    assert bank.kind == CompanyKind.BANK_NBFC
    assert bank.facts["nnpa_pct"] == 0.0
    bsnap = aggregate_filings_to_snapshot("HDFCBANK", [bank], as_of=date(2026, 5, 1))
    assert bsnap is not None and bsnap.nnpa_pct == 0.0 and bsnap.roa_pct == 1.5


def test_xbrl_normalizes_bse_banking_pure_decimal_ratios() -> None:
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<xbrl xmlns="http://www.xbrl.org/2003/instance"
      xmlns:in-bse-fin="http://www.bseindia.com/xbrl/fin/2020-03-31/in-bse-fin">
  <context id="OneD">
    <entity><identifier scheme="http://www.bseindia.com">500180</identifier></entity>
    <period><startDate>2026-07-01</startDate><endDate>2026-09-30</endDate></period>
  </context>
  <in-bse-fin:InterestEarned contextRef="OneD">10000</in-bse-fin:InterestEarned>
  <in-bse-fin:PercentageOfGrossNpa contextRef="OneD" unitRef="pure">0.0111</in-bse-fin:PercentageOfGrossNpa>
  <in-bse-fin:PercentageOfNpa contextRef="OneD" unitRef="pure">0.0037</in-bse-fin:PercentageOfNpa>
  <in-bse-fin:ReturnOnAssets contextRef="OneD" unitRef="pure">0.0045</in-bse-fin:ReturnOnAssets>
  <in-bse-fin:BasicEarningsPerShareAfterExtraordinaryItems contextRef="OneD" unitRef="INRPerShare">12.66</in-bse-fin:BasicEarningsPerShareAfterExtraordinaryItems>
</xbrl>
"""
    rec = parse_reg33_xml_facts(xml, symbol="HDFCBANK", filing_date=date(2026, 10, 17), prefer_nse_xbrl_parser=False)
    assert rec is not None
    assert rec.kind == CompanyKind.BANK_NBFC
    assert rec.facts["gnpa_pct"] == 1.11
    assert rec.facts["nnpa_pct"] == 0.37
    assert rec.facts["roa_pct"] == 1.8
    assert rec.facts["eps_basic"] == 12.66


def test_composite_fundamentals_uses_primary_then_fallback() -> None:
    class _StaticSrc:
        def __init__(self, name: str, snap: FundamentalSnapshot | None) -> None:
            self.source_name = name
            self._snap = snap

        def get_latest_filing(self, symbol: str, as_of: date) -> FundamentalSnapshot | None:
            return self._snap if symbol == "HIT" else None

    p_snap = FundamentalSnapshot("HIT", CompanyKind.NON_FINANCIAL, date(2026, 9, 30), date(2026, 10, 20), ttm_eps=10.0)
    f_snap = FundamentalSnapshot("MISS", CompanyKind.NON_FINANCIAL, date(2026, 9, 30), date(2026, 10, 20), ttm_eps=5.0)
    comp = CompositeFundamentalsSource(_StaticSrc("primary", p_snap), _StaticSrc("fallback", f_snap))
    assert comp.get_latest_filing("HIT", date(2026, 11, 1)) == p_snap
    # Primary returned None for MISS -> fallback queried (returns None here as static only matches HIT)
    assert comp.get_latest_filing("MISS", date(2026, 11, 1)) is None

    class _FallbackAll:
        source_name = "fallback"

        def get_latest_filing(self, symbol: str, as_of: date) -> FundamentalSnapshot | None:
            return f_snap

    comp2 = CompositeFundamentalsSource(_StaticSrc("primary", p_snap), _FallbackAll())
    assert comp2.get_latest_filing("MISS", date(2026, 11, 1)) == f_snap
