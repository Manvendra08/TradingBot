"""Regression tests for PR 2, Friday hedge-coverage policy, PR 3, PR 4, and PR 5."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


# ── PR 2: NG_PARITY typed signal & paper sizing ──────────────────────────────

def test_ng_parity_paper_sizing_independent_of_broker_switch():
    from src.engine.ng_parity_strategy import run_ng_parity_strategy

    parity_ok = SimpleNamespace(valid=True, dev_pct=0.80, fair_value=245.0)
    with patch("config.settings.NG_STRATEGY_ENABLED", True), \
         patch("src.engine.ng_session_router.get_ng_regime", return_value=("PARITY", "ok")), \
         patch("src.engine.ng_parity_strategy.get_parity_state", return_value=parity_ok), \
         patch("src.engine.ng_parity_strategy.check_ng_position_limit", return_value=True), \
         patch("src.engine.ng_parity_strategy.check_ng_daily_loss_cap", return_value=False), \
         patch("src.engine.ng_parity_strategy.check_deviation_stable_or_shrinking", return_value=True), \
         patch("config.runtime_config.load_runtime_config", return_value={"live_broker_disabled": False}), \
         patch("src.engine.capital_allocator.calculate_trade_lots", return_value=2) as mock_lots, \
         patch("src.engine.ng_parity_strategy.insert_paper_trade", return_value=42), \
         patch("src.alerts.telegram_dispatcher.send_text"):
        res = run_ng_parity_strategy("NATURALGAS", {"underlying": 250.0, "futures_expiry": "2026-12-28"}, "d1", {})

    assert res is not None
    assert res["action"] == "EXECUTED", f"Got {res}"
    assert mock_lots.call_args.kwargs["is_paper"] is True


def test_live_trading_honors_explicit_ng_parity_signal():
    from src.engine.live_trading import run_live_trading

    intel = {
        "verdict_label": "Long Buildup",
        "confidence": 90,
        "ng_parity_signal": {
            "action": "ENTER",
            "setup_type": "NG_PARITY",
            "side": "SELL",
            "option_type": "FUT",
            "strike": None,
            "expiry": "2026-12-28",
            "verdict_label": "NG Parity - Short",
            "entry_underlying": 252.0,
            "entry_premium": 252.0,
            "sl_underlying": 255.0,
            "sl_premium": 255.0,
            "target_underlying": 248.0,
            "target_premium": 248.0,
        },
    }
    ctx = {"underlying": 252.0, "expiry": "2026-12-28", "option_rows": []}
    with patch("src.engine.broker_gate.authorize_broker_execution", return_value=SimpleNamespace(is_authorized=False, is_shadow=True, reason="shadow")), \
         patch("src.engine.live_trading.get_kite_client", return_value=None), \
         patch("src.models.schema.get_open_live_trade", return_value=None), \
         patch("src.engine.live_trading.load_runtime_config", return_value={"live_shadow_mode": True, "live_enabled_broker_symbols": ["NATURALGAS"]}), \
         patch("config.runtime_config.load_runtime_config", return_value={"live_shadow_mode": True, "live_enabled_broker_symbols": ["NATURALGAS"]}), \
         patch("src.engine.live_trading.check_live_risk_limits", return_value=(True, "OK")), \
         patch("src.engine.live_trading.calculate_trade_lots", return_value=1), \
         patch("src.engine.live_trading.resolve_instrument", return_value={"tradingsymbol": "NATURALGAS26DECFUT", "tick_size": 0.1}), \
         patch("src.engine.live_trading.place_kite_order", return_value="sh-ng-1"), \
         patch("src.engine.live_trading.confirm_order_fill", return_value=("SHADOW", "Shadow")), \
         patch("src.engine.live_trading.insert_live_trade", return_value=101) as mock_ins, \
         patch("src.engine.live_trading.update_live_trade_entry"), \
         patch("src.alerts.telegram_dispatcher.send_text"):
        res = run_live_trading("NATURALGAS", ctx, "dig-ng", intel)

    assert res["action"] in ("ENTERED", "EXECUTED")
    inserted = mock_ins.call_args[0][0]
    assert inserted["side"] == "SELL"
    assert inserted["option_type"] == "FUT"
    assert inserted["setup_type"] == "NG_PARITY"


# ── Friday Hedge-Coverage Policy Correction ──────────────────────────────────

def test_friday_exemption_checks_actual_open_hedge_coverage():
    from zoneinfo import ZoneInfo
    from src.engine.exit_evaluator import evaluate_exit_priority, is_fully_hedged_limited_loss

    ist = ZoneInfo("Asia/Kolkata")
    friday_close = datetime(2026, 12, 11, 15, 42, tzinfo=ist)  # Friday 15:42 IST

    ic_legs = [
        {"side": "SELL", "option_type": "CE", "lots": 2, "strike": 25500, "expiry": "2026-12-24", "status": "OPEN"},
        {"side": "BUY", "option_type": "CE", "lots": 2, "strike": 25800, "expiry": "2026-12-24", "status": "OPEN"},
        {"side": "SELL", "option_type": "PE", "lots": 2, "strike": 24500, "expiry": "2026-12-24", "status": "OPEN"},
        {"side": "BUY", "option_type": "PE", "lots": 2, "strike": 24200, "expiry": "2026-12-24", "status": "OPEN"},
    ]
    ic_book = {"symbol": "NIFTY", "structure": "IRON_CONDOR", "strategy_type": "IRON_CONDOR", "expiry": "2026-12-24"}
    assert is_fully_hedged_limited_loss(ic_book, ic_legs) is True

    # Jade Lizard has uncovered short PE -> NOT limited-loss!
    jl_legs = [
        {"side": "SELL", "option_type": "CE", "lots": 2, "strike": 25500, "expiry": "2026-12-24", "status": "OPEN"},
        {"side": "BUY", "option_type": "CE", "lots": 2, "strike": 25800, "expiry": "2026-12-24", "status": "OPEN"},
        {"side": "SELL", "option_type": "PE", "lots": 2, "strike": 24500, "expiry": "2026-12-24", "status": "OPEN"},
    ]
    jl_book = {"symbol": "NIFTY", "structure": "JADE_LIZARD", "strategy_type": "JADE_LIZARD", "expiry": "2026-12-24"}
    assert is_fully_hedged_limited_loss(jl_book, jl_legs) is False

    # Broken-wing IC (long PE closed) -> NOT limited-loss!
    broken_ic_legs = [
        *ic_legs[:3],
        {**ic_legs[3], "status": "CLOSED"},
    ]
    assert is_fully_hedged_limited_loss(ic_book, broken_ic_legs) is False

    cfg = {"exits": {"priority_order": ["EXPIRY"], "expiry": {"session_close_buffer_minutes": 10}}}
    dec_ic = evaluate_exit_priority(ic_book, ic_legs, {"underlying": 25000.0}, cfg=cfg, now_ist=friday_close)
    dec_jl = evaluate_exit_priority(jl_book, jl_legs, {"underlying": 25000.0}, cfg=cfg, now_ist=friday_close)
    assert dec_ic.should_exit is False
    assert dec_jl.should_exit is True
    assert dec_jl.exit_reason in ("EXPIRY", "FRIDAY_CLOSE")


# ── PR 3: Stockfut Safety, Loss Limits, Spread & Replay ──────────────────────

def test_stockfut_reconcile_rejects_empty_snapshot():
    from src.models.schema import get_stockfut_trade_by_id, insert_stockfut_trade
    from src.stockfut.reconcile import reconcile_startup

    tid = insert_stockfut_trade({
        "symbol": "INFY", "tradingsymbol": "INFY26DECFUT", "expiry": "2026-12-31",
        "side": "LONG", "lots": 2, "lot_size": 400, "entry_price": 1800.0,
        "entry_time": "2026-12-14T09:30:00+05:30", "sl": 1750.0, "initial_sl": 1750.0,
        "t1": 1870.0, "t2": 1920.0, "t1_lots": 1, "t2_lots": 1, "remaining_qty": 800,
        "status": "OPEN", "mode": "LIVE",
    })
    mock_kite = MagicMock()
    mock_kite.positions.return_value = {"net": []}
    with patch("src.engine.live_trading.get_kite_client", return_value=mock_kite):
        rep = reconcile_startup()
    assert rep is not None
    assert get_stockfut_trade_by_id(tid)["status"] == "OPEN"


def test_stockfut_executor_refuses_simulated_exit_of_live_trade_in_shadow():
    from src.models.schema import get_stockfut_trade_by_id, insert_stockfut_trade
    from src.stockfut.executor import LiveExecutor
    from src.stockfut.exits import ExitDecision

    tid = insert_stockfut_trade({
        "symbol": "TCS", "tradingsymbol": "TCS26DECFUT", "expiry": "2026-12-31",
        "side": "LONG", "lots": 2, "lot_size": 175, "entry_price": 4000.0,
        "entry_time": "2026-12-14T09:30:00+05:30", "sl": 3900.0, "initial_sl": 3900.0,
        "t1": 4140.0, "t2": 4250.0, "t1_lots": 1, "t2_lots": 1, "remaining_qty": 350,
        "status": "OPEN", "mode": "LIVE",
    })
    exec_live = LiveExecutor(kite_client=SimpleNamespace(kite=MagicMock()))
    dec = ExitDecision(rule="HARD_STOP", action="EXIT_ALL", lots=2, reason="stop")
    with patch("src.stockfut.executor.authorize_broker_execution", return_value=SimpleNamespace(is_authorized=False, is_shadow=True, reason="Shadow mode")):
        ok = exec_live.apply_exit(tid, dec, quote={"price": 3890.0})
    assert ok is False
    assert get_stockfut_trade_by_id(tid)["status"] == "OPEN"


def test_stockfut_loss_limits_and_spread_depth():
    from src.models.schema import close_stockfut_trade, insert_stockfut_trade
    from src.stockfut.portfolio_risk import check_mode_loss_limits
    from src.stockfut.setups import WatchRow, is_retryable_skip, open_check

    for i in range(3):
        tid = insert_stockfut_trade({
            "symbol": f"LOSS{i}", "tradingsymbol": f"LOSS{i}26DECFUT", "expiry": "2026-12-31",
            "side": "LONG", "lots": 2, "lot_size": 100, "entry_price": 100.0,
            "entry_time": "2026-12-14T09:30:00+05:30", "sl": 95.0, "initial_sl": 95.0,
            "t1": 107.0, "t2": 112.0, "t1_lots": 1, "t2_lots": 1, "remaining_qty": 200,
            "status": "OPEN", "mode": "PAPER",
        })
        close_stockfut_trade(tid, 95.0, datetime.now().isoformat(), "HARD_STOP", -500.0, -1.0, -450.0, 50.0)

    ok_p, rsn_p = check_mode_loss_limits("PAPER", equity=10000000.0, cfg={"consecutive_loss_limit": 3})
    assert ok_p is False and "CONSECUTIVE_LOSS" in rsn_p

    row = WatchRow("2026-12-11", "19:30:00", "INFY", "INFY26DECFUT", "2026-12-31", "LONG", "STRONG_BULL", 85, 1800.0, 1760.0, 1860.0, 1900.0, 2, 400, 1.5)
    ok_missing, rsn_missing = open_check(row, quote={"price": 1800.0, "bid": 0.0, "ask": 0.0}, atr=30.0)
    assert ok_missing is False and "INVALID_DEPTH" in rsn_missing
    assert is_retryable_skip(rsn_missing) is True


def test_stockfut_replay_gap_through_and_chronology():
    from src.stockfut.exits import evaluate_future_exit
    from src.stockfut.replay import ReplayEngine

    # Gap beyond SL on valid daily bar must trigger GAP_THROUGH, not HARD_STOP
    dec = evaluate_future_exit(
        trade={"side": "LONG", "sl": 95.0, "t1": 110.0, "t2": 120.0, "lots": 2, "remaining_qty": 2, "lot_size": 1, "entry_price": 100.0, "status": "OPEN"},
        market={"open": 90.0, "high": 94.0, "low": 89.0, "price": 92.0},
    )
    assert dec.rule == "GAP_THROUGH"

    eng = ReplayEngine(capital=100000.0, gap_slippage_bps=10.0)
    trades = []
    pos = {
        "symbol": "TEST", "side": "LONG", "entry_date": "2026-12-10", "entry_idx": 0,
        "entry_price": 100.0, "lots": 2, "remaining_lots": 2, "lot_size": 10, "t1_lots": 1, "t2_lots": 1,
        "remaining_qty": 20, "sl": 95.0, "t1": 110.0, "t2": 120.0, "sl_distance": 5.0, "atr": 4.0, "status": "OPEN",
    }
    sym_data = {"TEST": [
        {"date": "2026-12-10", "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0},
        {"date": "2026-12-11", "open": 90.0, "high": 94.0, "low": 89.0, "close": 92.0},
    ]}
    rem = eng._step_exits([pos], sym_data, "2026-12-11", "2026-12-10", 1, trades, phase="OPEN")
    assert rem == []
    assert len(trades) == 1
    assert trades[0].exit_rule == "GAP_THROUGH"
    assert trades[0].exit_price < 90.0  # adverse slippage applied


# ── PR 4: TFSS Live Wing Rollback & Exit Routing ─────────────────────────────

def test_tfss_live_wing_failure_rolls_back_short_and_shadow_labels():
    from src.engine.tfss_execution import run_live_tfss_strategy

    persisted = SimpleNamespace(is_valid=True, label="BULLISH", agreeing_count=4)
    mock_kite = MagicMock()
    scan_ctx = {
        "underlying": 25000.0,
        "expiry": "2026-12-24",
        "option_rows": [
            {"strike": 24700.0, "option_type": "PE", "delta": -0.15, "ltp": 65.0},
            {"strike": 23800.0, "option_type": "PE", "delta": -0.03, "ltp": 8.0},
        ],
    }

    placed_txns = []
    def _fake_place(**kwargs):
        placed_txns.append(kwargs["transaction_type"])
        if len(placed_txns) == 2:
            raise RuntimeError("Wing rejected")
        return f"ORD_{len(placed_txns)}"

    with patch("src.engine.tfss_execution.monitor_tfss_exits", return_value=[]), \
         patch("src.engine.broker_gate.authorize_broker_execution", return_value=SimpleNamespace(is_authorized=True, is_shadow=False, reason="")), \
         patch("src.engine.tfss_execution._is_tfss_trading_allowed", return_value=(True, "OK")), \
         patch("src.engine.tfss_execution.get_open_tfss_legs", return_value=[]), \
         patch("src.engine.tfss_execution.compute_persisted_trend", return_value=persisted), \
         patch("src.engine.tfss_execution._extract_option_chain", return_value=scan_ctx["option_rows"]), \
         patch("src.engine.tfss_execution.select_candidate", return_value={"strike": 24700.0, "premium": 65.0, "delta": 0.15}), \
         patch("src.engine.tfss_execution.calculate_trade_lots", return_value=1), \
         patch("src.engine.tfss_execution.check_live_risk_limits", return_value=(True, "OK")), \
         patch("src.engine.live_trading.get_kite_client", return_value=mock_kite), \
         patch("src.engine.symbol_resolver.resolve_instrument", side_effect=lambda s, e, k, o: {"tradingsymbol": f"NIFTY{int(k)}{o}", "tick_size": 0.05}), \
         patch("src.engine.live_trading.place_kite_order", side_effect=_fake_place), \
         patch("src.engine.live_trading.confirm_order_fill", return_value=("COMPLETE", "Filled")):
        res = run_live_tfss_strategy("NIFTY", scan_ctx, "dig-tfss", {})

    assert res["action"] == "BLOCKED_WING_ROLLED_BACK"
    assert placed_txns == ["SELL", "BUY", "BUY"]


# ── PR 5: TIMEFRAME Gate, Dedup Key, Exit-Only & 1H Decoupling ───────────────

def test_timeframe_signal_key_live_suffix_and_1h_decoupled():
    from src.engine.decision_pipeline import PipelineContext, step_rule_timeframe
    from src.engine.live_trading import run_live_timeframe_strategy
    from src.models.schema import get_conn, insert_live_trade

    now_utc = datetime.now(timezone.utc)
    bar_end = (now_utc - timedelta(minutes=5)).isoformat()
    insert_live_trade({
        "opened_at": now_utc.isoformat(),
        "symbol": "NIFTY",
        "expiry": "2026-12-24",
        "verdict_label": "LONG",
        "side": "BUY",
        "option_type": "CE",
        "strike": 25000.0,
        "entry_underlying": 25000.0,
        "entry_premium": 150.0,
        "lots": 1,
        "status": "OPEN",
        "setup_type": "TIMEFRAME",
        "signal_key": f"NIFTY:TIMEFRAME:3H:LONG:{bar_end}:live",
        "trade_mode": "LIVE",
        "trade_status": "LIVE",
    })

    # step_rule_timeframe must detect :live duplicate key when is_live=True
    pctx = PipelineContext(
        engine="TIMEFRAME",
        symbol="NIFTY",
        direction="LONG",
        underlying=25000.0,
        scan_context={"is_live": True, "chart_indicators": {"3h": {"bar_end_utc": bar_end}}},
        ai_verdict=None,
        steps=[],
    )
    res_rule = step_rule_timeframe(pctx)
    assert res_rule.passed is False
    assert ":live" in res_rule.data["signal_key"]

    # Exit-only invocation must NOT trigger entry logic
    with patch("src.engine.live_trading._is_market_open", return_value=True), \
         patch("src.engine.live_trading.load_runtime_config", return_value={"live_shadow_mode": True}), \
         patch("src.engine.live_trading.get_kite_client", return_value=None), \
         patch("src.engine.live_trading._exit_open_live_trade") as mock_exit:
        res_exit_only = run_live_timeframe_strategy(
            "BANKNIFTY",
            {"underlying": 64000.0, "chart_indicators": {"3h": {"bar_end_utc": bar_end, "ohlc": {"open": 1, "high": 2, "low": 1, "close": 2}, "prev_ohlc": {"open": 2, "high": 2, "low": 1, "close": 1}}}},
            "dig-eo",
            {"is_exit_poll": True},
        )
    assert res_exit_only["action"] == "HOLD"
    assert res_exit_only["reason"] == "EXIT_CHECK_ONLY"
    mock_exit.assert_not_called()

    # Valid 3H entry must NOT fail merely because 1h chart data is absent
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO scan_summaries (symbol, expiry, fetched_at, total_ce_oi, total_pe_oi) VALUES (?, ?, ?, ?, ?)",
            ("SENSEX", "2026-12-17", (now_utc - timedelta(hours=1)).isoformat(), 100000, 100000),
        )
    ctx_no_1h = {
        "underlying": 84500.0,
        "atm_strike": 84500.0,
        "expiry": "2026-12-17",
        "total_ce_oi": 100000,
        "total_pe_oi": 150000,
        "fetched_at": now_utc.isoformat(),
        "chart_indicators": {
            "3h": {
                "bar_end_utc": bar_end,
                "ohlc": {"open": 84200.0, "high": 84550.0, "low": 84180.0, "close": 84500.0},
                "prev_ohlc": {"open": 84450.0, "high": 84460.0, "low": 84150.0, "close": 84190.0},
                "prev_prev_ohlc": {"open": 84700.0, "high": 84720.0, "low": 84400.0, "close": 84450.0},
            }
        },
        "option_rows": [{"strike": 84100.0, "option_type": "CE", "ltp": 450.0}],
    }
    with patch("src.engine.live_trading._is_market_open", return_value=True), \
         patch("src.engine.live_trading.load_runtime_config", return_value={"live_shadow_mode": True}), \
         patch("src.engine.live_trading.get_kite_client", return_value=None), \
         patch("src.engine.broker_gate.authorize_broker_execution", return_value=SimpleNamespace(is_authorized=False, is_shadow=True, reason="shadow")), \
         patch("src.engine.live_trading.resolve_instrument", return_value={"tradingsymbol": "SENSEX26D1784100CE", "tick_size": 0.05}), \
         patch("src.engine.live_trading.place_kite_order", return_value="sh-tf-1"), \
         patch("src.engine.live_trading.confirm_order_fill", return_value=("SHADOW", "Shadow")), \
         patch("src.engine.live_trading.place_kite_gtt", return_value="sh-gtt-1"), \
         patch("src.alerts.telegram_dispatcher.send_text"):
        res_no_1h = run_live_timeframe_strategy("SENSEX", ctx_no_1h, "dig-no1h", {})
    assert res_no_1h["action"] in ("ENTERED", "EXECUTED")
