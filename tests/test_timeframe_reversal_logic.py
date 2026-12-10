from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from src.engine.decision_pipeline import PipelineContext, step_regime, step_signal_timeframe
from src.engine.live_trading import run_live_timeframe_strategy
from src.engine.trend_analysis import detect_underlying_trend
from src.models.schema import get_conn, init_db


@pytest.fixture(autouse=True)
def reset_db():
    init_db()
    with get_conn() as conn:
        conn.execute("DELETE FROM live_trades")
        conn.execute("DELETE FROM scan_summaries")


def test_detect_underlying_trend_requires_multiple_prior_3h_bars():
    # Single green candle after a downtrend must NOT be treated as an established UPTREND
    pay_3h_single_green = {
        "recent_ohlc": [
            {"open": 64500.0, "high": 64550.0, "low": 64150.0, "close": 64191.45},
            {"open": 64195.0, "high": 64420.0, "low": 64180.0, "close": 64381.05},
        ],
        "ohlc": {"open": 64380.0, "high": 64400.0, "low": 63900.0, "close": 63912.10},
        "prev_ohlc": {"open": 64195.0, "high": 64420.0, "low": 64180.0, "close": 64381.05},
        "prev_prev_ohlc": {"open": 64500.0, "high": 64550.0, "low": 64150.0, "close": 64191.45},
    }
    assert detect_underlying_trend("BANKNIFTY", {"market_regime": "TRENDING_UP"}, pay_3h_single_green) == "NEUTRAL"

    # Two consecutive red falling prior bars -> DOWNTREND
    pay_3h_downtrend = {
        "recent_ohlc": [
            {"open": 64700.0, "high": 64720.0, "low": 64400.0, "close": 64450.0},
            {"open": 64450.0, "high": 64460.0, "low": 64150.0, "close": 64191.45},
        ]
    }
    assert detect_underlying_trend("BANKNIFTY", {}, pay_3h_downtrend) == "DOWNTREND"

    # Two consecutive green rising prior bars -> UPTREND
    pay_3h_uptrend = {
        "recent_ohlc": [
            {"open": 63900.0, "high": 64200.0, "low": 63880.0, "close": 64150.0},
            {"open": 64150.0, "high": 64420.0, "low": 64120.0, "close": 64380.0},
        ]
    }
    assert detect_underlying_trend("BANKNIFTY", {}, pay_3h_uptrend) == "UPTREND"


def test_step_signal_timeframe_blocks_continuation_without_opposite_trend():
    # Breakout higher during an existing UPTREND (no prior DOWNTREND) must be rejected
    ctx = PipelineContext(
        engine="TIMEFRAME",
        symbol="BANKNIFTY",
        direction=None,
        underlying=64800.0,
        scan_context={
            "chart_indicators": {
                "3h": {
                    "ohlc": {"open": 64400.0, "high": 64850.0, "low": 64380.0, "close": 64800.0},
                    "prev_ohlc": {"open": 64150.0, "high": 64420.0, "low": 64120.0, "close": 64380.0},
                    "prev_prev_ohlc": {"open": 63900.0, "high": 64200.0, "low": 63880.0, "close": 64150.0},
                }
            }
        },
        ai_verdict=None,
        steps=[],
    )
    res = step_signal_timeframe(ctx)
    assert res.passed is False
    assert "No 3H reversal detected" in res.reason


def test_step_signal_timeframe_allows_reversal_after_opposite_trend():
    # Green 3H reversal after established DOWNTREND -> LONG allowed
    ctx = PipelineContext(
        engine="TIMEFRAME",
        symbol="BANKNIFTY",
        direction=None,
        underlying=64380.0,
        scan_context={
            "chart_indicators": {
                "3h": {
                    "ohlc": {"open": 64180.0, "high": 64400.0, "low": 64150.0, "close": 64380.0},
                    "prev_ohlc": {"open": 64450.0, "high": 64460.0, "low": 64150.0, "close": 64191.45},
                    "prev_prev_ohlc": {"open": 64700.0, "high": 64720.0, "low": 64400.0, "close": 64450.0},
                }
            }
        },
        ai_verdict=None,
        steps=[],
    )
    res = step_signal_timeframe(ctx)
    assert res.passed is True
    assert ctx.direction == "LONG"
    assert res.data["entry_mode"] == "REVERSAL"


def test_step_regime_mcx_does_not_raise_name_error():
    ctx = PipelineContext(
        engine="TIMEFRAME",
        symbol="NATURALGAS",
        direction="LONG",
        underlying=310.0,
        scan_context={"intel": {"confidence": 80}},
        ai_verdict=None,
        steps=[],
    )
    with patch("src.engine.decision_pipeline.detect_market_regime", return_value="RANGE"):
        res = step_regime(ctx)
    assert res.name == "regime"


def test_live_timeframe_exits_on_1h_cross_even_when_3h_bar_is_stale():
    now_utc = datetime.now(timezone.utc)
    opened_at = (now_utc - timedelta(hours=2)).isoformat()
    stale_3h_end = (now_utc - timedelta(minutes=95)).isoformat()
    fresh_1h_end = (now_utc - timedelta(minutes=2)).isoformat()

    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO live_trades (
                opened_at, symbol, expiry, verdict_label, side, option_type, strike,
                entry_underlying, entry_premium, sl_premium,
                lots, status, setup_type, exit_mode
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                opened_at, "BANKNIFTY", "2026-12-29", "LONG", "BUY", "CE", 63900.0,
                64258.85, 1308.0, 654.0,
                5, "OPEN", "TIMEFRAME", "POLL",
            ),
        )
        # 1 prior-day row for n_scans_ago(3) + 3 today rows for hourly boundary (idx=4 -> 4 % 4 == 0)
        conn.execute(
            "INSERT INTO scan_summaries (symbol, expiry, fetched_at, total_ce_oi, total_pe_oi, underlying) VALUES (?, ?, ?, ?, ?, ?)",
            ("BANKNIFTY", "2026-12-29", (now_utc - timedelta(days=1)).isoformat(), 8000000, 9000000, 64200.0),
        )
        for i in range(3):
            ts = (now_utc - timedelta(minutes=15 * (3 - i))).isoformat()
            conn.execute(
                "INSERT INTO scan_summaries (symbol, expiry, fetched_at, total_ce_oi, total_pe_oi, underlying) VALUES (?, ?, ?, ?, ?, ?)",
                ("BANKNIFTY", "2026-12-29", ts, 8000000, 9000000, 64200.0),
            )

    ctx = {
        "underlying": 63950.0,
        "atm_strike": 64000.0,
        "expiry": "2026-12-29",
        "total_ce_oi": 10000000,
        "total_pe_oi": 8500000,
        "fetched_at": now_utc.isoformat(),
        "chart_indicators": {
            "3h": {
                "ohlc": {"open": 64190.0, "high": 64420.0, "low": 64180.0, "close": 64380.0},
                "prev_ohlc": {"open": 64450.0, "high": 64460.0, "low": 64150.0, "close": 64190.0},
                "bar_end_utc": stale_3h_end,
            },
            "1h": {
                "ohlc": {"open": 64100.0, "high": 64120.0, "low": 63480.0, "close": 63500.0},
                "prev_ohlc": {"open": 64200.0, "high": 64250.0, "low": 64050.0, "close": 64100.0},
                "bar_end_utc": fresh_1h_end,
            },
        },
        "option_rows": [{"strike": 63900.0, "option_type": "CE", "ltp": 1150.0}],
    }

    with (
        patch("src.engine.live_trading._is_market_open", return_value=True),
        patch("config.runtime_config.get_scan_frequency_nse", return_value=15),
        patch(
            "src.engine.live_trading.load_runtime_config",
            return_value={"live_shadow_mode": True, "live_enabled_broker_symbols": ["BANKNIFTY"]},
        ),
        patch("src.engine.live_trading.get_broker_config", return_value={"kill_switch_active": 0}),
        patch("src.engine.live_trading._exit_open_live_trade", return_value={"status": "CLOSED_TF_EXIT"}),
    ):
        res = run_live_timeframe_strategy("BANKNIFTY", ctx, "digest-exit", {})

    assert res is not None
    assert res["action"] == "CLOSED"
    assert res["trade"]["status"] == "CLOSED_TF_EXIT"
