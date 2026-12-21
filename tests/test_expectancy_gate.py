from datetime import date

import pytest

from src.engine import replay_backtester


@pytest.mark.parametrize(
    ("trades", "pf", "pnl", "model", "status"),
    [
        (29, 1.40, 600.0, "STRATEGY_MATCHED_OOS", "INSUFFICIENT_DATA"),
        (30, 1.199, 600.0, "STRATEGY_MATCHED_OOS", "FAILED"),
        (30, 1.20, 0.0, "STRATEGY_MATCHED_OOS", "FAILED"),
        (30, 1.20, 600.0, "SYNTHETIC_OPTION_PROXY", "UNVERIFIED_EVIDENCE"),
        (30, 1.20, 600.0, "STRATEGY_MATCHED_OOS", "VERIFIED"),
    ],
)
def test_banknifty_uses_same_oos_evidence_requirements(trades, pf, pnl, model, status):
    evidence = {
        "status": "COMPLETED",
        "evidence_model": model,
        "walk_forward_out_of_sample": {
            "total_trades": trades,
            "profit_factor": pf,
            "net_pnl_rupees": pnl,
            "win_rate": 0.5,
        },
    }
    result = replay_backtester.verify_positive_expectancy("banknifty weekly", replay_result=evidence)

    assert result["symbol"] == "BANKNIFTY"
    assert result["status"] == status
    assert result["passed"] is (status == "VERIFIED")
    assert result["trades"] == trades


def test_expectancy_fails_closed_on_missing_scan_history():
    result = replay_backtester.verify_positive_expectancy(
        "NIFTY", replay_result={"status": "INSUFFICIENT_DATA", "message": "No stored scans"}
    )

    assert not result["passed"]
    assert result["status"] == "INSUFFICIENT_DATA"
    assert "No stored scans" in result["reason"]


@pytest.mark.parametrize("symbol", ["BANKNIFTY", "NIFTY", "NATURALGAS"])
def test_live_expectancy_stays_blocked_without_strategy_matched_evidence(monkeypatch, symbol):
    def unexpected_replay(**kwargs):
        pytest.fail("Do not run the synthetic replay in the live entry path")

    monkeypatch.setattr(replay_backtester, "run_walk_forward_backtest", unexpected_replay)

    result = replay_backtester.verify_positive_expectancy(symbol)

    assert not result["passed"]
    assert result["status"] == "UNVERIFIED_EVIDENCE"


def test_historical_proxy_passes_ist_entry_and_exit_dates_to_accounting(monkeypatch):
    def calculate_costs(**kwargs):
        assert kwargs["entry_date"] == date(2026, 3, 31)
        assert kwargs["exit_date"] == date(2026, 4, 1)
        assert kwargs["side"] == "BUY"
        return 100.0

    monkeypatch.setattr(replay_backtester, "calculate_transaction_costs", calculate_costs)
    monkeypatch.setattr(replay_backtester, "_resolve_option_premium_for_scan", lambda *_: 150.0)
    trades = replay_backtester.simulate_strategy(
        [
            {
                "fetched_at": "2026-03-31T10:00:00+00:00",
                "confidence": 80,
                "verdict_label": "GO_LONG",
                "underlying": 21000.0,
            },
            {"fetched_at": "2026-03-31T22:00:00+00:00", "underlying": 21300.0},
        ],
        "NIFTY",
        replay_backtester.BacktestParams(),
    )

    assert len(trades) == 1
    assert trades[0].net_pnl == trades[0].gross_pnl - 100.0
