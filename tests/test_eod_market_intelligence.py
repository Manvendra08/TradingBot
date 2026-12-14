"""Acceptance and unit tests for EOD Market Intelligence report & helpers."""

from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from src.engine.eod_report_generator import (
    build_eod_intelligence_payload,
    compute_index_close_metrics,
    compute_options_positioning,
    format_eod_intelligence_markdown,
    get_eod_session_calendar,
    get_verified_fii_dii_flows,
)


IST = ZoneInfo("Asia/Kolkata")


def test_acceptance_14_dec_2026_final_closes_and_deltas():
    cal = get_eod_session_calendar(
        reference_dt=datetime(2026, 12, 14, 16, 5, tzinfo=IST),
        session_date_override=date(2026, 12, 14),
    )
    assert cal["prev_session_date"] == date(2026, 12, 11)
    assert cal["next_session_date"] == date(2026, 12, 15)

    bars_by_sym = {
        "NIFTY": [
            {"date": date(2026, 12, 11), "open": 25900.0, "high": 25960.0, "low": 25850.0, "close": 25921.80, "source": "Kite historical daily"},
            {"date": date(2026, 12, 14), "open": 25910.0, "high": 25985.0, "low": 25880.0, "close": 25931.50, "source": "Kite historical daily"},
        ],
        "BANKNIFTY": [
            {"date": date(2026, 12, 11), "open": 64600.0, "high": 64700.0, "low": 64400.0, "close": 64552.90, "source": "Kite historical daily"},
            {"date": date(2026, 12, 14), "open": 64520.0, "high": 64610.0, "low": 64320.0, "close": 64391.65, "source": "Kite historical daily"},
        ],
        "SENSEX": [
            {"date": date(2026, 12, 11), "open": 84550.0, "high": 84700.0, "low": 84450.0, "close": 84605.19, "source": "Kite historical daily"},
            {"date": date(2026, 12, 14), "open": 84610.0, "high": 84710.0, "low": 84480.0, "close": 84602.55, "source": "Kite historical daily"},
        ],
    }

    # ATM strike (25950) differs from largest Call OI strike (26200) and largest OI add strike (26100)
    nifty_chain = [
        {"strike": 25800.0, "option_type": "CE", "oi": 1200000, "oi_change": 100000, "expiry": "2026-12-17", "fetched_at": "2026-12-14T10:00:00Z", "fetcher_source": "kite"},
        {"strike": 25800.0, "option_type": "PE", "oi": 5400000, "oi_change": 450000, "expiry": "2026-12-17", "fetched_at": "2026-12-14T10:00:00Z", "fetcher_source": "kite"},
        {"strike": 25950.0, "option_type": "CE", "oi": 2100000, "oi_change": 200000, "expiry": "2026-12-17", "fetched_at": "2026-12-14T10:00:00Z", "fetcher_source": "kite"},
        {"strike": 25950.0, "option_type": "PE", "oi": 2300000, "oi_change": 120000, "expiry": "2026-12-17", "fetched_at": "2026-12-14T10:00:00Z", "fetcher_source": "kite"},
        {"strike": 26100.0, "option_type": "CE", "oi": 3100000, "oi_change": 950000, "expiry": "2026-12-17", "fetched_at": "2026-12-14T10:00:00Z", "fetcher_source": "kite"},
        {"strike": 26100.0, "option_type": "PE", "oi": 800000, "oi_change": 10000, "expiry": "2026-12-17", "fetched_at": "2026-12-14T10:00:00Z", "fetcher_source": "kite"},
        {"strike": 26200.0, "option_type": "CE", "oi": 6800000, "oi_change": 300000, "expiry": "2026-12-17", "fetched_at": "2026-12-14T10:00:00Z", "fetcher_source": "kite"},
        {"strike": 26200.0, "option_type": "PE", "oi": 400000, "oi_change": -50000, "expiry": "2026-12-17", "fetched_at": "2026-12-14T10:00:00Z", "fetcher_source": "kite"},
    ]
    prior_nifty_chain = [
        {"strike": 25800.0, "option_type": "CE", "oi": 1100000, "expiry": "2026-12-17", "fetched_at": "2026-12-11T10:00:00Z"},
        {"strike": 25800.0, "option_type": "PE", "oi": 4950000, "expiry": "2026-12-17", "fetched_at": "2026-12-11T10:00:00Z"},
        {"strike": 25950.0, "option_type": "CE", "oi": 1900000, "expiry": "2026-12-17", "fetched_at": "2026-12-11T10:00:00Z"},
        {"strike": 25950.0, "option_type": "PE", "oi": 2180000, "expiry": "2026-12-17", "fetched_at": "2026-12-11T10:00:00Z"},
        {"strike": 26100.0, "option_type": "CE", "oi": 2150000, "expiry": "2026-12-17", "fetched_at": "2026-12-11T10:00:00Z"},
        {"strike": 26100.0, "option_type": "PE", "oi": 790000, "expiry": "2026-12-17", "fetched_at": "2026-12-11T10:00:00Z"},
        {"strike": 26200.0, "option_type": "CE", "oi": 6500000, "expiry": "2026-12-17", "fetched_at": "2026-12-11T10:00:00Z"},
        {"strike": 26200.0, "option_type": "PE", "oi": 450000, "expiry": "2026-12-17", "fetched_at": "2026-12-11T10:00:00Z"},
    ]

    payload = build_eod_intelligence_payload(
        session_date_override=date(2026, 12, 14),
        now_ist=datetime(2026, 12, 14, 16, 5, tzinfo=IST),
        daily_bars_by_symbol=bars_by_sym,
        chain_rows_by_symbol={"NIFTY": nifty_chain, "BANKNIFTY": [], "SENSEX": []},
        prev_chain_rows_by_symbol={"NIFTY": prior_nifty_chain, "BANKNIFTY": [], "SENSEX": []},
        fii_override={
            "verified_for_session": False,
            "session_date": "2026-12-14",
            "display": "Not verified for 2026-12-14 (Latest prior verified (2026-12-11): FII -1,250.00 ₹ Cr, DII +1,890.00 ₹ Cr)",
        },
        sector_movers=("NIFTY IT (+1.10%)", "NIFTY METAL (-0.85%)"),
    )

    n = payload["closes"]["NIFTY"]
    b = payload["closes"]["BANKNIFTY"]
    s = payload["closes"]["SENSEX"]

    assert n["delta_pts_str"] == "+9.70"
    assert n["delta_pct_str"] == "+0.04%"
    assert "+0.79%" not in n["delta_pct_str"]

    assert b["delta_pts_str"] == "-161.25"
    assert b["delta_pct_str"] == "-0.25%"

    assert s["delta_pts_str"] == "-2.64"
    assert "effectively flat" in s["delta_pct_str"]
    assert "+0.91%" not in s["delta_pct_str"]

    n_pos = payload["positioning"]["NIFTY"]
    assert n_pos["atm_strike"] == 25950.0
    assert n_pos["largest_call_oi_strike"] == 26200.0
    assert n_pos["largest_call_oi_add_strike"] == 26100.0
    assert n_pos["largest_put_oi_strike"] == 25800.0
    assert "subset-based" in n_pos["max_pain_str"]

    md = format_eod_intelligence_markdown(payload)
    assert "# EOD Market Intelligence | 14 Dec 2026" in md
    assert "| NIFTY 50 | 25,931.50 | +9.70 | +0.04% | 25,880.00–25,985.00 |" in md
    assert "| BANKNIFTY | 64,391.65 | -161.25 | -0.25% | 64,320.00–64,610.00 |" in md
    assert "| SENSEX | 84,602.55 | -2.64 | effectively flat (-0.00%) | 84,480.00–84,710.00 |" in md
    assert "26,200 / 25,800" in md
    assert "Not verified for 2026-12-14" in md


def test_missing_final_close_is_flagged_not_substituted():
    bars = [{"date": date(2026, 12, 11), "open": 25900.0, "high": 25960.0, "low": 25850.0, "close": 25921.80}]
    res = compute_index_close_metrics("NIFTY", date(2026, 12, 14), date(2026, 12, 11), daily_bars=bars)
    assert res["missing_final_close"] is True
    assert res["delta_pts"] is None
    assert "FLAGGED" in res["close_str"]


def test_options_positioning_missing_zero_denominator_and_incomplete_snapshot_skip():
    # Zero CE OI denominator -> PCR must be N/A, incomplete strike comparison -> deltas must be N/A (not 0)
    curr = [
        {"strike": 25900.0, "option_type": "CE", "oi": 0, "expiry": "2026-12-17", "fetched_at": "2026-12-14T10:00:00Z"},
        {"strike": 25900.0, "option_type": "PE", "oi": 100000, "expiry": "2026-12-17", "fetched_at": "2026-12-14T10:00:00Z"},
    ]
    prev_mismatch = [
        {"strike": 25850.0, "option_type": "CE", "oi": 50000, "expiry": "2026-12-17", "fetched_at": "2026-12-11T10:00:00Z"},
        {"strike": 25850.0, "option_type": "PE", "oi": 80000, "expiry": "2026-12-17", "fetched_at": "2026-12-11T10:00:00Z"},
    ]
    pos = compute_options_positioning(
        "NIFTY",
        date(2026, 12, 14),
        date(2026, 12, 11),
        current_rows=curr,
        prev_rows=prev_mismatch,
        spot_close=25931.50,
    )
    assert pos["pcr"] is None
    assert pos["pcr_str"] == "N/A"
    assert pos["ce_oi_delta"] is None
    assert pos["pe_oi_delta"] is None
    assert pos["ce_oi_delta_str"] == "N/A"
    assert "Skipped" in pos["oi_delta_comparison"]


def test_prior_session_fii_flow_never_shown_as_current():
    from src.models.schema import get_conn

    with get_conn() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO fii_positioning (report_date, fii_cash_net, dii_cash_net, fetched_at)
            VALUES (?, ?, ?, ?)
            """,
            ("2026-12-11", -1500.0, 2100.0, "2026-12-11T14:00:00Z"),
        )

    res = get_verified_fii_dii_flows(date(2026, 12, 14))
    assert res["verified_for_session"] is False
    assert res["fii_cash_net"] is None
    assert "Not verified for 2026-12-14" in res["display"]
    assert "2026-12-11" in res["display"]
