"""Tests for Stock Futures LiveExecutor (broker_gate, NRML orders, OCO GTTs, emergency flatten)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.models.schema import get_stockfut_trade_by_id, init_db
from src.stockfut.executor import LiveExecutor
from src.stockfut.exits import ExitDecision
from src.stockfut.setups import WatchRow


def _sample_row() -> WatchRow:
    return WatchRow(
        scan_date="2026-12-04",
        scan_time="19:30:00",
        symbol="TATACONSUM",
        tradingsymbol="TATACONSUM26DECFUT",
        expiry="2026-12-29",
        side="LONG",
        bias="BULL",
        score=90,
        planned_entry=1122.2,
        sl=1102.55,
        t1=1183.1,
        t2=1195.0,
        lots=2,
        lot_size=550,
        r_multiple=3.1,
        atr=27.02,
    )


def test_live_executor_blocks_when_broker_gate_denies():
    init_db()
    row = _sample_row()
    denied = SimpleNamespace(is_authorized=False, is_shadow=False, reason="Live broker disabled")
    with patch("src.stockfut.executor.authorize_broker_execution", return_value=denied):
        ex = LiveExecutor(kite_client=MagicMock())
        tid = ex.enter(row, quote={"price": 1125.0, "bid": 1124.8, "ask": 1125.2})
    assert tid is None


def test_live_executor_places_nrml_order_and_two_gtts():
    init_db()
    row = _sample_row()
    mock_kite = MagicMock()
    mock_kite.order_history.return_value = [{"status": "COMPLETE", "average_price": 1125.1}]
    mock_client = SimpleNamespace(kite=mock_kite)
    allowed = SimpleNamespace(is_authorized=True, is_shadow=False, reason="OK")

    with (
        patch("src.stockfut.executor.authorize_broker_execution", return_value=allowed),
        patch("src.engine.live_trading.place_kite_order", return_value="ORD123") as mock_order,
        patch("src.engine.live_trading.confirm_order_fill", return_value=("COMPLETE", "Filled")),
        patch("src.engine.live_trading.place_kite_gtt", side_effect=["GTT1", "GTT2"]) as mock_gtt,
    ):
        ex = LiveExecutor(kite_client=mock_client)
        tid = ex.enter(row, quote={"price": 1125.0, "bid": 1124.8, "ask": 1125.2})

    assert tid is not None
    mock_order.assert_called_once()
    assert mock_order.call_args.kwargs["exchange"] == "NFO"
    assert mock_order.call_args.kwargs["quantity"] == 1100
    assert mock_gtt.call_count == 2
    trade = get_stockfut_trade_by_id(tid)
    assert trade["mode"] == "LIVE"
    assert trade["entry_price"] == 1125.1
    assert "GTT1" in trade["gtt_ids"] and "GTT2" in trade["gtt_ids"]


def test_live_executor_emergency_flattens_when_gtt_fails():
    init_db()
    row = _sample_row()
    mock_kite = MagicMock()
    mock_kite.order_history.return_value = [{"status": "COMPLETE", "average_price": 1125.0}]
    mock_client = SimpleNamespace(kite=mock_kite)
    allowed = SimpleNamespace(is_authorized=True, is_shadow=False, reason="OK")

    with (
        patch("src.stockfut.executor.authorize_broker_execution", return_value=allowed),
        patch("src.engine.live_trading.place_kite_order", side_effect=["ORD_ENTRY", "ORD_FLAT"]) as mock_order,
        patch("src.engine.live_trading.confirm_order_fill", return_value=("COMPLETE", "Filled")),
        patch("src.engine.live_trading.place_kite_gtt", side_effect=RuntimeError("GTT API down")),
    ):
        ex = LiveExecutor(kite_client=mock_client)
        tid = ex.enter(row, quote={"price": 1125.0, "bid": 1124.8, "ask": 1125.2})

    assert tid is None
    assert mock_order.call_count == 2
    assert mock_order.call_args_list[1].kwargs["transaction_type"] == "SELL"


def test_live_executor_apply_exit_cancels_gtts_and_closes():
    init_db()
    row = _sample_row()
    mock_kite = MagicMock()
    mock_kite.order_history.return_value = [{"status": "COMPLETE", "average_price": 1125.0}]
    mock_client = SimpleNamespace(kite=mock_kite)
    allowed = SimpleNamespace(is_authorized=True, is_shadow=False, reason="OK")

    with (
        patch("src.stockfut.executor.authorize_broker_execution", return_value=allowed),
        patch("src.engine.live_trading.place_kite_order", return_value="ORD1"),
        patch("src.engine.live_trading.confirm_order_fill", return_value=("COMPLETE", "Filled")),
        patch("src.engine.live_trading.place_kite_gtt", side_effect=["GTT1", "GTT2"]),
    ):
        ex = LiveExecutor(kite_client=mock_client)
        tid = ex.enter(row, quote={"price": 1125.0, "bid": 1124.8, "ask": 1125.2})

    mock_kite.order_history.return_value = [{"status": "COMPLETE", "average_price": 1185.0}]
    dec = ExitDecision(rule="T2_HIT", action="EXIT_ALL", lots=2, reason="Target 2 reached")
    with (
        patch("src.stockfut.executor.authorize_broker_execution", return_value=allowed),
        patch("src.engine.live_trading.cancel_kite_gtt") as mock_cancel,
        patch("src.engine.live_trading.place_kite_order", return_value="ORD_EXIT"),
        patch("src.engine.live_trading.confirm_order_fill", return_value=("COMPLETE", "Filled")),
    ):
        ex.apply_exit(tid, decision=dec, quote={"price": 1185.0, "bid": 1184.8, "ask": 1185.2})

    assert mock_cancel.call_count == 2
    closed = get_stockfut_trade_by_id(tid)
    assert closed["status"] == "CLOSED"
    assert closed["exit_price"] == 1185.0
    assert closed["exit_reason"] == "RECONCILE_FLAT_T2_HIT"
