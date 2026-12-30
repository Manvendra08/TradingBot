"""Tests for stock futures feature calculation."""

from src.stockfut.features import (
    build_sector_peer_returns,
    classify_oi_flow,
    compute_atr,
    compute_features,
    market_regime,
    merge_combined_oi,
)


def test_oi_flow_truth_table():
    # Long Buildup: Price ↑, OI ↑ (> 3% noise)
    assert classify_oi_flow(1.5, 4.0, noise=3.0) == "LONG_BUILDUP"
    # Short Buildup: Price ↓, OI ↑ (> 3% noise)
    assert classify_oi_flow(-2.0, 5.0, noise=3.0) == "SHORT_BUILDUP"
    # Short Covering: Price ↑, OI ↓ (< -3% noise)
    assert classify_oi_flow(1.2, -4.5, noise=3.0) == "SHORT_COVERING"
    # Long Unwinding: Price ↓, OI ↓ (< -3% noise)
    assert classify_oi_flow(-1.8, -5.2, noise=3.0) == "LONG_UNWINDING"
    # Below noise floor
    assert classify_oi_flow(2.0, 2.5, noise=3.0) == "NONE"
    assert classify_oi_flow(-1.0, -1.5, noise=3.0) == "NONE"
    # Zero price change
    assert classify_oi_flow(0.0, 10.0, noise=3.0) == "NONE"


def test_empty_history_returns_none():
    assert compute_features("RELIANCE", []) is None
    # Less than 25 candles
    assert compute_features("RELIANCE", [{"close": 100}] * 20) is None


def test_atr_is_daily():
    daily = [
        {"high": 105.0, "low": 95.0, "close": 100.0},
        {"high": 110.0, "low": 100.0, "close": 108.0},
        {"high": 112.0, "low": 102.0, "close": 104.0},
    ]
    atr = compute_atr(daily, period=2)
    assert atr > 0.0


def test_flow_uses_combined_near_next_oi():
    # Synthetic 30 daily bars
    daily = []
    base_price = 1000.0
    for i in range(30):
        p = base_price + i * 5
        daily.append({
            "open": p - 2,
            "high": p + 10,
            "low": p - 5,
            "close": p,
            "volume": 100000,
            "oi": 50000,
        })

    # Combined OI increases by 20% over 20 days
    combined_oi = [50000 + i * 1000 for i in range(30)]
    f = compute_features("TEST", daily, combined_oi_daily=combined_oi)
    assert f is not None
    assert f["oi_flow_20d"] == "LONG_BUILDUP"


def test_market_regime_classification():
    # High breadth, low vix -> RISK_ON
    regime = market_regime(
        index_daily=None,
        universe_breadth_pct_above_ema50=75.0,
        vix_value=13.5,
        vix_change_pct=-6.0,
    )
    assert regime == "RISK_ON"

    # Low breadth, high vix -> RISK_OFF
    regime_off = market_regime(
        index_daily=None,
        universe_breadth_pct_above_ema50=35.0,
        vix_value=22.0,
        vix_change_pct=10.0,
    )
    assert regime_off == "RISK_OFF"


def test_missing_sector_does_not_copy_nifty_rs():
    daily = [{"open": 100 + i * 2, "high": 102 + i * 2, "low": 99 + i * 2, "close": 100 + i * 2, "volume": 100000} for i in range(30)]
    nifty = [{"close": 100.0} for _ in range(30)]  # flat NIFTY -> stock strongly outperforms
    f = compute_features("TEST", daily, index_daily=nifty, sector_daily=None)
    assert f is not None
    assert f["rs_rank_index"] == 70.0
    assert f["rs_rank_sector"] == 50.0
    assert f["has_sector_rs"] is False


def test_sector_peer_returns_exclude_self_and_mismatched_window():
    from datetime import date, timedelta

    def bars(step: float, offset: int = 0) -> list[dict]:
        return [
            {
                "date": (date(2026, 11, 1) + timedelta(days=i + offset)).isoformat(),
                "close": 100 + i * step, "high": 101 + i * step, "low": 99 + i * step,
            }
            for i in range(25)
        ]

    histories = {"A": bars(2), "B": bars(0), "C": bars(4, 1), "D": bars(-1)}
    peers = build_sector_peer_returns(histories, {"A": "BANK", "B": "BANK", "C": "BANK", "D": "IT"})
    assert peers.keys() == {"A", "B"}
    assert peers["A"] == 0.0
    fast = compute_features("A", histories["A"], sector_peer_return_20d=peers["A"])
    slow = compute_features("B", histories["B"], sector_peer_return_20d=peers["B"])
    assert fast is not None and fast["has_sector_rs"] and fast["rs_rank_sector"] == 70.0
    assert slow is not None and slow["has_sector_rs"] and slow["rs_rank_sector"] == 30.0


def test_merge_combined_oi_aligns_near_and_next_by_date():
    daily = [
        {"date": "2026-12-01", "close": 100.0},
        {"date": "2026-12-02", "close": 101.0},
        {"date": "2026-12-03", "close": 102.0},
    ]
    near = [
        {"date": "2026-12-01", "oi": 1000},
        {"date": "2026-12-02", "oi": 900},
        {"date": "2026-12-03", "oi": 700},
    ]
    next_m = [
        {"date": "2026-12-02", "oi": 200},
        {"date": "2026-12-03", "oi": 500},
    ]
    merged = merge_combined_oi(daily, [near, next_m])
    assert merged == [None, 1100, 1200]


def test_merge_combined_oi_preserves_none_on_missing_dates():
    daily = [
        {"date": "2026-12-01", "close": 100.0},
        {"date": "2026-12-02", "close": 101.0},
        {"date": "2026-12-03", "close": 102.0},
    ]
    near = [{"date": "2026-12-01", "oi": 1000}, {"date": "2026-12-03", "oi": 900}]
    merged = merge_combined_oi(daily, [near])
    assert merged == [1000, None, 900]


def test_live_regime_reuses_eod_breadth_for_parity(monkeypatch):
    from datetime import datetime
    from src.stockfut import jobs

    today = datetime.now(jobs.IST).date().isoformat()
    nifty_bars = [{"date": today, "close": 25000.0} for _ in range(55)]
    nifty_bars[-1] = {"date": today, "close": 25300.0}  # > EMA50 (+1)
    vix_bars = [{"date": today, "close": 13.0}, {"date": today, "close": 13.1}]  # <= 15 (+1), chg +0.8% (0)

    class _FakeClient:
        def resolve_instrument_token(self, sym):
            return 256265 if sym == "NIFTY" else 264969

        def get_historical_candles(self, token, interval, from_date, to_date):
            return nifty_bars if token == 256265 else vix_bars

    monkeypatch.setattr(
        jobs,
        "get_latest_stockfut_decision",
        lambda kind, symbol=None: {"payload": {"scan_date": today, "breadth_pct": 35.0}},
    )
    assert jobs._compute_live_regime(_FakeClient()) == "NEUTRAL"

    # Without persisted breadth, same NIFTY + VIX would drift to RISK_ON
    monkeypatch.setattr(jobs, "get_latest_stockfut_decision", lambda kind, symbol=None: None)
    assert jobs._compute_live_regime(_FakeClient()) == "RISK_ON"

