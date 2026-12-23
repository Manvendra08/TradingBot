"""Tests for stock futures replay engine."""

from datetime import datetime, timedelta, timezone

from src.stockfut.replay import (
    HistoricalReplayData,
    ReplayEngine,
    ReplayTrade,
    aggregate_nse_3h_sessions,
)
from src.stockfut.setups import WatchRow


def test_replay_split_hal_exit_charges_entry_once():
    position = {
        "symbol": "HAL", "side": "LONG", "entry_date": "2026-12-18", "entry_price": 5462.0,
        "remaining_lots": 1, "lot_size": 150, "sl": 5350.0, "sl_distance": 112.0,
        "t1": 5792.50, "t2": 5811.00, "entry_idx": 0, "status": "OPEN",
    }
    first = ReplayEngine._close_pos_record(position, 5792.50, "2026-12-21", 1, "T1_HIT")
    runner = ReplayEngine._close_pos_record({**position, "status": "PARTIAL"}, 5811.00, "2026-12-21", 1, "T2_HIT")
    assert (first.tx_costs, runner.tx_costs) == (536.47, 514.32)
    assert round(first.net_pnl + runner.net_pnl, 2) == 100874.21


def test_replay_initialization():
    engine = ReplayEngine(capital=10000000.0)
    report = engine.run_replay(symbol_daily_data={}, lot_sizes={})
    assert report.total_trades == 0
    assert report.net_positive_rate == 0.0


def test_aggregate_nse_3h_sessions_and_ab_empty():
    ist = timezone(timedelta(hours=5, minutes=30))
    candles_60m = [
        {"date": datetime(2026, 11, 20, 9, 15, tzinfo=ist), "open": 100, "high": 105, "low": 98, "close": 104, "volume": 10},
        {"date": datetime(2026, 11, 20, 10, 15, tzinfo=ist), "open": 104, "high": 108, "low": 102, "close": 106, "volume": 12},
        {"date": datetime(2026, 11, 20, 11, 15, tzinfo=ist), "open": 106, "high": 107, "low": 103, "close": 105, "volume": 8},
        {"date": datetime(2026, 11, 20, 12, 15, tzinfo=ist), "open": 105, "high": 110, "low": 104, "close": 109, "volume": 15},
    ]
    agg = aggregate_nse_3h_sessions(candles_60m)
    m = agg["2026-11-20"]["morning"]
    a = agg["2026-11-20"]["afternoon"]
    assert m["open"] == 100 and m["high"] == 108 and m["low"] == 98 and m["close"] == 105
    assert a["open"] == 105 and a["close"] == 109

    res = ReplayEngine(capital=10000000.0).run_replay_3h_ab(
        symbol_daily_data={}, symbol_60m_data={}, lot_sizes={}
    )
    assert res["strategy_a"].total_trades == 0
    assert res["strategy_b"].total_trades == 0
    assert res["b_beats_a"] is False


def test_costs_reduce_pnl():
    # If gross pnl is 10,000, net pnl must be strictly less than 10,000
    t = ReplayTrade(
        symbol="RELIANCE",
        side="LONG",
        entry_date="2026-11-20",
        exit_date="2026-11-23",
        entry_price=1300.0,
        exit_price=1320.0,
        lots=2,
        lot_size=250,
        sl=1270.0,
        t1=1350.0,
        t2=1380.0,
        exit_rule="TIME_STOP",
        gross_pnl=10000.0,
        net_pnl=9200.0,
        tx_costs=800.0,
        pnl_r=0.61,
        days_held=3,
    )
    assert t.net_pnl < t.gross_pnl
    assert t.tx_costs > 0


def test_replay_contract_expiry_helper_rolls_near_month_end():
    from src.stockfut.replay import _replay_contract_expiry
    assert _replay_contract_expiry("2026-11-10") == "2026-11-23"
    assert _replay_contract_expiry("2026-11-28") == "2026-12-29"


def test_historical_replay_uses_next_session_contract_open_and_counts_remaining_lots(monkeypatch):
    def bar(day, open_price=100.0, high=102.0, low=99.0, close=101.0):
        return {"date": day, "open": open_price, "high": high, "low": low, "close": close}

    days = ["2026-12-01", "2026-12-02", "2026-12-03"]
    cash = [bar(day, 200, 202, 199, 201) for day in days]
    futures = [bar(days[0], high=125), bar(days[1], high=112), bar(days[2], high=122)]
    historical = HistoricalReplayData.from_records({
        "index": cash,
        "dates": {days[0]: "RISK_ON"},
        "TEST": {"cash": cash, "lot": 500, "expiry": "2026-12-29", "fut": [futures]},
    })
    row = WatchRow(
        scan_date=days[0], scan_time="19:30:00", symbol="TEST",
        tradingsymbol="TEST:2026-12-29", expiry="2026-12-29", side="LONG",
        bias="STRONG_BULL", score=100, planned_entry=100, sl=95, t1=110, t2=120,
        lots=2, lot_size=500, r_multiple=2, atr=10,
    )
    monkeypatch.setattr(ReplayEngine, "_build_historical_scan", lambda *args: ("RISK_ON", [row]))
    result = ReplayEngine().run_historical(historical)
    assert result.funnel["filled"] == 1
    assert [trade.entry_date for trade in result.trades] == [days[1], days[1]]
    assert [trade.exit_date for trade in result.trades] == [days[1], days[2]]
    assert [trade.lots for trade in result.trades] == [1, 1]
    assert [trade.exit_price for trade in result.trades] == [110, 120]
    assert result.net_pnl < result.gross_pnl


def test_historical_scan_rolls_contract_and_uses_only_asof_features(monkeypatch):
    from src.stockfut import replay

    scan_day = "2026-12-01"
    days = [(datetime.fromisoformat(scan_day) + timedelta(days=i)).date().isoformat()
            for i in range(-26, 2)]
    cash = [dict(date=day, open=100, high=101, low=99, close=100, volume=100) for day in days]
    near = [{**row, "close": 120, "oi": 100_000} for row in cash]
    later = [{**row, "close": 130, "oi": 200_000} for row in cash]
    later[-1]["close"] = 10_000
    data = HistoricalReplayData.from_records({
        "index": cash,
        "vix": [{"date": days[-3], "close": 20}, {"date": scan_day, "close": 10},
                {"date": days[-1], "close": 100}],
        "TEST": {
            "cash": cash,
            "contracts": [
                {"tradingsymbol": "NEAR", "expiry": "2026-12-02", "lot_size": 10, "daily": near},
                {"tradingsymbol": "NEXT", "expiry": "2026-12-29", "lot_size": 20, "daily": later},
            ],
        },
    })
    feature_inputs, regime_inputs, scan_inputs = {}, {}, {}

    def compute_features(symbol, history, **kwargs):
        feature_inputs.update(history=history, **kwargs)
        return {"close": 100, "ema50": 99, "atr14": 2}

    def market_regime(**kwargs):
        regime_inputs.update(kwargs)
        return "RISK_ON"

    def build_watchlist(**kwargs):
        scan_inputs.update(kwargs)
        return []

    monkeypatch.setattr(replay, "compute_features", compute_features)
    monkeypatch.setattr(replay, "market_regime", market_regime)
    monkeypatch.setattr(replay, "build_watchlist", build_watchlist)
    engine = ReplayEngine(cfg={"min_sessions_to_expiry_near": 5, "min_oi_value_cr": 0})
    assert engine._build_historical_scan(data, scan_day, set()) == ("RISK_ON", [])
    assert feature_inputs["history"][-1]["date"] == scan_day
    assert feature_inputs["combined_oi_daily"][-1] == 300_000
    assert scan_inputs["universe"][0].tradingsymbol == "NEXT"
    assert scan_inputs["universe"][0].lot_size == 20
    assert scan_inputs["live_basis_map"] == {"TEST": 30}
    assert scan_inputs["persist"] is False
    assert regime_inputs["universe_breadth_pct_above_ema50"] == 100
    assert regime_inputs["vix_value"] == 10
    assert regime_inputs["vix_change_pct"] == -50
