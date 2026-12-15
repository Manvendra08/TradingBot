"""Tests for Stock Futures LiveExecutor (broker_gate, NRML orders, OCO GTTs, emergency flatten)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.models.schema import get_stockfut_trade_by_id, init_db
from src.stockfut.executor import LiveExecutor
from src.stockfut.exits import ExitDecision
from src.stockfut.setups import WatchRow



@pytest.fixture(autouse=True)
def isolated_execution_db(tmp_path, monkeypatch):
    monkeypatch.setattr("src.models.schema.DB_PATH", str(tmp_path / "executor.db"))
    init_db()


def _broker_position(kite, quantity=1100):
    kite.positions.return_value = {"net": [{
        "exchange": "NFO", "product": "NRML", "tradingsymbol": _sample_row().tradingsymbol,
        "quantity": quantity,
    }]}
    kite.get_gtt.return_value = {"status": "active"}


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


def test_entry_timeout_recovers_late_partial_fill_without_resubmission(monkeypatch):
    from datetime import datetime
    from src.models.schema import get_open_stockfut_trades, get_pending_stockfut_orders
    from src.stockfut.executor import IST

    kite = MagicMock()
    _broker_position(kite, 550)
    kite.order_history.return_value = [{"status": "OPEN", "filled_quantity": 0, "average_price": 0}]
    monkeypatch.setattr("src.stockfut.executor.authorize_broker_execution", lambda *a, **k:
                        SimpleNamespace(is_authorized=True, is_shadow=False, reason="OK"))
    place = MagicMock(return_value="LATE_ENTRY")
    monkeypatch.setattr("src.engine.live_trading.place_kite_order", place)
    monkeypatch.setattr("src.engine.live_trading.confirm_order_fill", lambda *a, **k: ("PENDING", "timeout"))
    monkeypatch.setattr("src.engine.live_trading.place_kite_gtt", MagicMock(return_value="LATE_GTT"))
    executor = LiveExecutor(kite_client=SimpleNamespace(kite=kite))
    row = _sample_row()
    assert executor.enter(row, {"price": 1125.0}) is None
    assert get_pending_stockfut_orders()[0]["broker_order_id"] == "LATE_ENTRY"
    assert executor.enter(row, {"price": 1125.0}) is None
    place.assert_called_once()

    kite.order_history.return_value = [{"status": "CANCELLED", "filled_quantity": 550, "average_price": 1125.0}]
    executor.recover_orders(kite, datetime.now(IST))
    executor.recover_orders(kite, datetime.now(IST))
    assert not get_pending_stockfut_orders()
    trades = get_open_stockfut_trades(mode="LIVE")
    assert len(trades) == 1
    assert trades[0]["remaining_qty"] == 550
    assert "LATE_GTT" in trades[0]["gtt_ids"]
    place.assert_called_once()


def test_lost_entry_acknowledgement_is_recovered_by_broker_tag(monkeypatch):
    from datetime import datetime
    from src.models.schema import get_open_stockfut_trades, get_pending_stockfut_orders
    from src.stockfut.executor import IST

    kite = MagicMock()
    _broker_position(kite)
    monkeypatch.setattr("src.stockfut.executor.authorize_broker_execution", lambda *a, **k:
                        SimpleNamespace(is_authorized=True, is_shadow=False, reason="OK"))
    place = MagicMock(side_effect=TimeoutError("response lost"))
    monkeypatch.setattr("src.engine.live_trading.place_kite_order", place)
    monkeypatch.setattr("src.engine.live_trading.place_kite_gtt", MagicMock(side_effect=["GTT1", "GTT2"]))
    executor = LiveExecutor(kite_client=SimpleNamespace(kite=kite))
    row = _sample_row()
    assert executor.enter(row, {"price": 1125.0}) is None
    tag = place.call_args.kwargs["stockfut_order_tag"]
    assert get_pending_stockfut_orders()[0]["intent_id"] == tag
    kite.orders.return_value = [{
        "tag": tag, "order_id": "RECOVERED", "exchange": "NFO", "product": "NRML",
        "tradingsymbol": row.tradingsymbol, "transaction_type": "BUY",
    }]
    kite.order_history.return_value = [{"status": "COMPLETE", "filled_quantity": 1100, "average_price": 1125}]
    assert not executor.recover_orders(kite, datetime.now(IST))
    assert len(get_open_stockfut_trades(mode="LIVE")) == 1
    place.assert_called_once()


def test_exit_waits_for_gtt_cancel_and_accounts_for_late_fill_once(monkeypatch):
    from datetime import datetime
    from src.models.schema import get_pending_stockfut_orders
    from src.stockfut.executor import IST

    kite = MagicMock()
    _broker_position(kite)
    kite.order_history.return_value = [{"status": "COMPLETE", "filled_quantity": 1100, "average_price": 1125.0}]
    monkeypatch.setattr("src.stockfut.executor.authorize_broker_execution", lambda *a, **k:
                        SimpleNamespace(is_authorized=True, is_shadow=False, reason="OK"))
    place = MagicMock(side_effect=["ENTRY", "EXIT"])
    confirmation = MagicMock(side_effect=[("COMPLETE", ""), ("PENDING", ""), ("PENDING", "")])
    cancel = MagicMock(return_value=False)
    monkeypatch.setattr("src.engine.live_trading.place_kite_order", place)
    monkeypatch.setattr("src.engine.live_trading.confirm_order_fill", confirmation)
    monkeypatch.setattr("src.engine.live_trading.place_kite_gtt", MagicMock(side_effect=["GTT1", "GTT2"]))
    monkeypatch.setattr("src.engine.live_trading.cancel_kite_gtt", cancel)
    executor = LiveExecutor(kite_client=SimpleNamespace(kite=kite))
    trade_id = executor.enter(_sample_row(), {"price": 1125.0})
    dec = ExitDecision("HARD_STOP", "EXIT_ALL", 2)
    assert not executor.apply_exit(trade_id, dec, {"price": 1099.0})
    place.assert_called_once()
    cancel.return_value = True
    kite.order_history.return_value = [{"status": "OPEN", "filled_quantity": 0, "average_price": 0}]
    assert not executor.apply_exit(trade_id, dec, {"price": 1099.0})
    assert get_pending_stockfut_orders()[0]["broker_order_id"] == "EXIT"
    assert not executor.apply_exit(trade_id, dec, {"price": 1099.0})
    assert place.call_count == 2

    _broker_position(kite, 0)
    kite.order_history.return_value = [{"status": "COMPLETE", "filled_quantity": 1100, "average_price": 1099.0}]
    executor.recover_orders(kite, datetime.now(IST))
    executor.recover_orders(kite, datetime.now(IST))
    assert not get_pending_stockfut_orders()
    final = get_stockfut_trade_by_id(trade_id)
    assert final["status"] == "CLOSED"
    assert final["exit_price"] == 1099.0
    assert final["gross_pnl"] == (1099.0 - 1125.0) * 1100


def test_live_executor_places_nrml_order_and_two_gtts():
    init_db()
    row = _sample_row()
    mock_kite = MagicMock()
    _broker_position(mock_kite)
    mock_kite.order_history.return_value = [{"status": "COMPLETE", "filled_quantity": 1100, "average_price": 1125.1}]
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
    _broker_position(mock_kite)
    mock_kite.order_history.return_value = [{"status": "COMPLETE", "filled_quantity": 1100, "average_price": 1125.0}]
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
    _broker_position(mock_kite)
    mock_kite.order_history.return_value = [{"status": "COMPLETE", "filled_quantity": 1100, "average_price": 1125.0}]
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

    mock_kite.order_history.return_value = [{"status": "COMPLETE", "filled_quantity": 1100, "average_price": 1185.0}]
    dec = ExitDecision(rule="T2_HIT", action="EXIT_ALL", lots=2, reason="Target 2 reached")
    with (
        patch("src.stockfut.executor.authorize_broker_execution", return_value=allowed),
        patch("src.engine.live_trading.cancel_kite_gtt", return_value=True) as mock_cancel,
        patch("src.engine.live_trading.place_kite_order", return_value="ORD_EXIT"),
        patch("src.engine.live_trading.confirm_order_fill", return_value=("COMPLETE", "Filled")),
    ):
        ex.apply_exit(tid, decision=dec, quote={"price": 1185.0, "bid": 1184.8, "ask": 1185.2})

    assert mock_cancel.call_count == 2
    closed = get_stockfut_trade_by_id(tid)
    assert closed["status"] == "CLOSED"
    assert closed["exit_price"] == 1185.0
    assert closed["exit_reason"] == "T2_HIT"


def test_execute_candidate_entry_skips_paper_when_live_succeeds_and_falls_back_on_failure():
    from src.stockfut.jobs import _execute_candidate_entry

    row = _sample_row()
    quote = {"price": 1125.0, "bid": 1124.8, "ask": 1125.2}
    cfg = {"max_positions": 5, "max_positions_per_sector": 2, "margin_headroom_min_pct": 0.05}
    sector_map = {"TATACONSUM": "FMCG"}
    paper_exec = MagicMock()
    live_exec = MagicMock()

    # 1. Live succeeds -> Paper must NOT be called
    live_exec.enter.return_value = 101
    paper_exec.enter.return_value = 201
    ctx_ok = {
        "paper_open": [],
        "live_risk_positions": [],
        "open_paper_symbols": set(),
        "open_live_symbols": set(),
        "broker_sync_ok": True,
        "free_margin_pct": 0.50,
    }
    with patch("src.stockfut.jobs.check_entry", return_value=(True, "")):
        p_tid, l_tid, _, l_rsn = _execute_candidate_entry(
            row=row, quote=quote, cfg=cfg, equity=10_000_000.0, sector_map=sector_map,
            paper_on=True, live_on=True, paper_exec=paper_exec, live_exec=live_exec,
            ctx=ctx_ok, window_tag="0930",
        )
    assert l_tid == 101
    assert p_tid is None
    assert l_rsn == ""
    paper_exec.enter.assert_not_called()

    # 2. Live fails -> Paper fallback executes
    live_exec.enter.return_value = None
    ctx_fail = {
        "paper_open": [],
        "live_risk_positions": [],
        "open_paper_symbols": set(),
        "open_live_symbols": set(),
        "broker_sync_ok": True,
        "free_margin_pct": 0.50,
    }
    with patch("src.stockfut.jobs.check_entry", return_value=(True, "")):
        p_tid2, l_tid2, _, l_rsn2 = _execute_candidate_entry(
            row=row, quote=quote, cfg=cfg, equity=10_000_000.0, sector_map=sector_map,
            paper_on=True, live_on=True, paper_exec=paper_exec, live_exec=live_exec,
            ctx=ctx_fail, window_tag="0930",
        )
    assert l_tid2 is None
    assert p_tid2 == 201
    assert l_rsn2 == "LIVE_ORDER_OR_GATE_BLOCKED"
    paper_exec.enter.assert_called_once()


def test_partial_entry_fill_creates_managed_trade_and_protects_filled_qty():
    from src.models.schema import get_conn
    init_db()
    row = _sample_row()  # 2 lots * 550 = 1100 qty
    auth = SimpleNamespace(is_authorized=True, is_shadow=False, reason="OK")
    mock_kite = MagicMock()
    _broker_position(mock_kite)
    mock_kite.instruments.return_value = [{"tradingsymbol": row.tradingsymbol, "tick_size": 0.05}]
    mock_kite.order_history.return_value = [
        {"status": "CANCELLED", "filled_quantity": 550, "average_price": 1126.0}
    ]
    mock_client = MagicMock()
    mock_client.kite = mock_kite

    tid = None
    try:
        with patch("src.stockfut.executor.authorize_broker_execution", return_value=auth), \
             patch("src.engine.live_trading.place_kite_order", return_value="ORD_PART"), \
             patch("src.engine.live_trading.confirm_order_fill", side_effect=[("PENDING", "timeout"), ("CANCELLED", "cancelled")]), \
             patch("src.engine.live_trading.place_kite_gtt", return_value="GTT_P1") as mock_gtt:
            ex = LiveExecutor(kite_client=mock_client)
            tid = ex.enter(row, quote={"price": 1125.0, "bid": 1124.8, "ask": 1125.2})

        assert tid is not None
        tr = get_stockfut_trade_by_id(tid)
        assert tr["lots"] == 1
        assert tr["remaining_qty"] == 550
        assert tr["entry_price"] == 1126.0
        assert mock_gtt.call_args.kwargs.get("quantity") == 550
    finally:
        if tid:
            with get_conn() as conn:
                conn.execute("DELETE FROM stockfut_trades WHERE id = ?", (tid,))
                conn.commit()


def test_split_gtt_second_leg_failure_cancels_first_and_verifies_flatten():
    init_db()
    row = _sample_row()
    auth = SimpleNamespace(is_authorized=True, is_shadow=False, reason="OK")
    mock_kite = MagicMock()
    _broker_position(mock_kite)
    mock_kite.instruments.return_value = [{"tradingsymbol": row.tradingsymbol, "tick_size": 0.05}]
    mock_kite.order_history.return_value = [{"status": "COMPLETE", "filled_quantity": 1100, "average_price": 1125.0}]
    mock_client = MagicMock()
    mock_client.kite = mock_kite

    with patch("src.stockfut.executor.authorize_broker_execution", return_value=auth), \
         patch("src.engine.live_trading.place_kite_order", side_effect=["ORD_ENT", "ORD_FLAT"]), \
         patch("src.engine.live_trading.confirm_order_fill", side_effect=[("COMPLETE", "ok"), ("COMPLETE", "flat_ok")]) as mock_conf, \
         patch("src.engine.live_trading.place_kite_gtt", side_effect=["GTT_1", RuntimeError("GTT2 down")]), \
         patch("src.engine.live_trading.cancel_kite_gtt", return_value=True) as mock_cancel_gtt:
        ex = LiveExecutor(kite_client=mock_client)
        tid = ex.enter(row, quote={"price": 1125.0, "bid": 1124.8, "ask": 1125.2})

    assert tid is None
    mock_cancel_gtt.assert_called_once()
    assert mock_cancel_gtt.call_args.args[1] == "GTT_1"
    assert mock_conf.call_count == 2


def test_malformed_positions_returns_none_and_aborts_live_exit():
    from src.models.schema import insert_stockfut_trade, get_conn
    init_db()
    tid = insert_stockfut_trade({
        "symbol": "TATACONSUM",
        "tradingsymbol": "TATACONSUM26DECFUT",
        "expiry": "2026-12-29",
        "side": "LONG",
        "lots": 2,
        "lot_size": 550,
        "entry_price": 1125.0,
        "entry_time": "2026-12-08T09:30:00+05:30",
        "sl": 1100.0,
        "initial_sl": 1100.0,
        "t1": 1160.0,
        "t2": 1185.0,
        "t1_lots": 1,
        "t2_lots": 1,
        "remaining_qty": 1100,
        "gtt_ids": ["GTT_1"],
        "status": "OPEN",
        "mode": "LIVE",
    })
    try:
        auth = SimpleNamespace(is_authorized=True, is_shadow=False, reason="OK")
        mock_kite = MagicMock()
        mock_kite.positions.return_value = {}  # malformed missing "net"
        mock_client = MagicMock()
        mock_client.kite = mock_kite
        ex = LiveExecutor(kite_client=mock_client)

        assert ex._get_live_broker_position_qty(mock_kite, "TATACONSUM26DECFUT") is None
        with patch("src.stockfut.executor.authorize_broker_execution", return_value=auth):
            ok = ex.apply_exit(tid, ExitDecision(rule="HARD_STOP", action="EXIT_ALL", lots=2, reason="sl"), quote={"price": 1099.0})
        assert ok is False
        assert get_stockfut_trade_by_id(tid)["status"] == "OPEN"
    finally:
        with get_conn() as conn:
            conn.execute("DELETE FROM stockfut_trades WHERE id = ?", (tid,))
            conn.commit()


def test_execute_candidate_entry_blocks_when_executable_risk_exceeds_cap():
    from src.stockfut.jobs import _execute_candidate_entry

    row = WatchRow(
        scan_date="2026-12-14", scan_time="19:30:00", symbol="TATACONSUM",
        tradingsymbol="TATACONSUM26DECFUT", expiry="2026-12-29", side="LONG", bias="BULL",
        score=85, planned_entry=1000.0, sl=990.0, t1=1030.0, t2=1050.0,
        lots=2, lot_size=250, r_multiple=3.0, atr=15.0,
    )
    # Ask=1015 -> executable SL dist=25 * 500 = 12,500 > cap (1,000,000 * 0.75% * 1.25 = 9,375)
    quote = {"price": 1012.0, "bid": 1010.0, "ask": 1015.0}
    cfg = {"risk_budget_pct": 0.75, "max_risk_multiplier": 1.25}
    paper_exec = MagicMock()
    live_exec = MagicMock()
    ctx = {
        "paper_open": [], "live_risk_positions": [],
        "open_paper_symbols": set(), "open_live_symbols": set(),
        "broker_sync_ok": True, "free_margin_pct": 0.50,
    }
    p_tid, l_tid, p_rsn, l_rsn = _execute_candidate_entry(
        row=row, quote=quote, cfg=cfg, equity=1_000_000.0, sector_map={},
        paper_on=True, live_on=True, paper_exec=paper_exec, live_exec=live_exec,
        ctx=ctx, window_tag="0930",
    )
    assert p_tid is None and l_tid is None
    assert "EXECUTABLE_RISK_EXCEEDED" in p_rsn and "EXECUTABLE_RISK_EXCEEDED" in l_rsn
    paper_exec.enter.assert_not_called()
    live_exec.enter.assert_not_called()
