"""Tests for stock futures broker reconciliation."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from src.models.schema import (
    get_conn,
    get_stockfut_trade_by_id,
    init_db,
    insert_stockfut_trade,
    insert_stockfut_watchlist,
)
from src.stockfut.reconcile import (
    StockfutReconciler,
    heartbeat_gap_alert,
    kite_token_alert,
)



import pytest
from types import SimpleNamespace


@pytest.fixture(autouse=True)
def live_reconciliation(monkeypatch):
    monkeypatch.setattr("src.stockfut.reconcile.load_runtime_config", lambda: {"live_shadow_mode": False})
    monkeypatch.setattr(
        "src.stockfut.executor.authorize_broker_execution",
        lambda *args, **kwargs: SimpleNamespace(is_authorized=True, is_shadow=False, reason="OK"),
    )


def test_heartbeat_gap_alert():
    # 2 positions open, down for 45 minutes -> ALERT!
    assert heartbeat_gap_alert(open_positions_count=2, minutes_down=45) is True
    # 2 positions open, down for 15 minutes -> No alert
    assert heartbeat_gap_alert(open_positions_count=2, minutes_down=15) is False
    # 0 positions open, down for 60 minutes -> No alert
    assert heartbeat_gap_alert(open_positions_count=0, minutes_down=60) is False


def test_kite_token_alert():
    # Positions open, unauthenticated -> ALERT!
    assert kite_token_alert(open_positions_count=3, is_authenticated=False) is True
    # Positions open, authenticated -> No alert
    assert kite_token_alert(open_positions_count=3, is_authenticated=True) is False


def test_flat_position_without_verified_fills_stays_open() -> None:
    from src.stockfut.jobs import _load_execution_contexts

    init_db()
    # Insert open LIVE trade
    trade_id = insert_stockfut_trade({
        "symbol": "RELIANCE",
        "tradingsymbol": "RELIANCE26NOVFUT",
        "expiry": "2026-11-26",
        "side": "LONG",
        "lots": 2,
        "lot_size": 250,
        "entry_price": 1300.0,
        "entry_time": "2026-11-23T09:30:00+05:30",
        "sl": 1260.0,
        "t1": 1364.0,
        "t2": 1400.0,
        "t1_lots": 1,
        "t2_lots": 1,
        "remaining_qty": 500,
        "status": "OPEN",
        "mode": "LIVE",
    })

    mock_client = MagicMock()
    mock_kite = MagicMock()
    # Broker has NO open positions
    mock_kite.positions.return_value = {"net": [{
            "tradingsymbol": "RELIANCE26NOVFUT", "exchange": "NFO", "product": "NRML", "quantity": 0,
        }]}
    mock_client.kite = mock_kite

    reconciler = StockfutReconciler(kite_client=mock_client)
    report = reconciler.reconcile(auto_fix_db=True)

    assert report.is_clean is False
    assert len(report.db_open_broker_flat) == 1
    try:
        trade_after = get_stockfut_trade_by_id(trade_id)
        assert trade_after["status"] == "OPEN"
        assert trade_after["remaining_qty"] == 500
        assert trade_after["pnl"] == 0
        context = _load_execution_contexts(mock_client, live_on=True, rt_cfg={"live_shadow_mode": False})
        assert not context["broker_sync_ok"]
    finally:
        _cleanup_stockfut_rows(trade_id)


def _cleanup_stockfut_rows(trade_id: int, snapshot_id: str | None = None) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM stockfut_trades WHERE id = ?", (trade_id,))
        if snapshot_id:
            conn.execute("DELETE FROM stockfut_watchlist WHERE snapshot_id = ?", (snapshot_id,))


def test_reconcile_t1_gtt_fill_uses_watchlist_atr_and_places_runner_gtt():
    init_db()
    snap_id = "SNAP_RECON_T1_ATR_TEST"
    insert_stockfut_watchlist({
        "scan_date": "2026-12-06",
        "scan_time": "19:30:00",
        "symbol": "SBIN",
        "tradingsymbol": "SBIN26DECFUT",
        "expiry": "2026-12-29",
        "side": "LONG",
        "bias": "BULL",
        "score": 88,
        "planned_entry": 800.0,
        "sl": 780.0,
        "t1": 832.0,
        "t2": 860.0,
        "lots": 3,
        "lot_size": 750,
        "r_multiple": 1.6,
        "status": "TRIGGERED",
        "snapshot_id": snap_id,
        "atr": 12.0,  # initial SL distance is 20, but true ATR is 12 -> runner_sl = 800 - 0.25*12 = 797.0
    })
    trade_id = insert_stockfut_trade({
        "symbol": "SBIN",
        "tradingsymbol": "SBIN26DECFUT",
        "expiry": "2026-12-29",
        "side": "LONG",
        "lots": 3,
        "lot_size": 750,
        "entry_price": 800.0,
        "entry_time": "2026-12-07T09:30:00+05:30",
        "sl": 780.0,
        "initial_sl": 780.0,
        "t1": 832.0,
        "t2": 860.0,
        "t1_lots": 1,
        "t2_lots": 2,
        "remaining_qty": 2250,
        "gtt_ids": ["GTT_T1", "GTT_T2"],
        "snapshot_id": snap_id,
        "status": "OPEN",
        "mode": "LIVE",
    })
    try:
        mock_kite = MagicMock()
        mock_kite.positions.return_value = {
            "net": [{"exchange": "NFO", "product": "NRML", "tradingsymbol": "SBIN26DECFUT", "quantity": 1500, "last_price": 835.0}]
        }
        mock_kite.get_gtts.return_value = [
            {
                "id": "GTT_T1",
                "status": "triggered",
                "condition": {"tradingsymbol": "SBIN26DECFUT", "trigger_values": [780.0, 832.0]},
                "orders": [{"quantity": 750, "result": {"order_result": {"order_id": "ORD_T1"}}}],
            },
            {
                "id": "GTT_T2",
                "status": "active",
                "condition": {"tradingsymbol": "SBIN26DECFUT", "trigger_values": [780.0, 860.0]},
                "orders": [{"quantity": 1500}],
            },
        ]
        mock_kite.get_gtt.side_effect = lambda gid: next(r for r in mock_kite.get_gtts.return_value if str(r["id"]) == str(gid))
        mock_kite.order_history.return_value = [{"status": "COMPLETE", "average_price": 833.0, "filled_quantity": 750}]
        mock_client = MagicMock()
        mock_client.kite = mock_kite
        allowed = SimpleNamespace(is_authorized=True, is_shadow=False, reason="OK")

        with (
            patch("src.stockfut.executor.authorize_broker_execution", return_value=allowed),
            patch("src.engine.live_trading.cancel_kite_gtt", return_value=True) as mock_cancel,
            patch("src.engine.live_trading.place_kite_gtt", return_value="GTT_RUNNER") as mock_place,
        ):
            reconciler = StockfutReconciler(kite_client=mock_client)
            report = reconciler.reconcile(auto_fix_db=True)

        assert len(report.quantity_mismatches) == 1
        assert len(report.gtt_mismatches) == 0
        trade_after = get_stockfut_trade_by_id(trade_id)
        assert trade_after["status"] == "PARTIAL"
        assert trade_after["remaining_qty"] == 1500
        assert trade_after["sl"] == 797.0
        assert "GTT_RUNNER" in trade_after["gtt_ids"]
        mock_cancel.assert_called_once()
        assert mock_cancel.call_args.args[1] == "GTT_T2"
        mock_place.assert_called_once()
        assert mock_place.call_args.kwargs["trigger_values"] == [797.0, 860.0]
        assert mock_place.call_args.kwargs["quantity"] == 1500
    finally:
        _cleanup_stockfut_rows(trade_id, snap_id)


def test_reconcile_resyncs_stale_sl_on_partial_runner_gtt():
    init_db()
    trade_id = insert_stockfut_trade({
        "symbol": "INFY",
        "tradingsymbol": "INFY26DECFUT",
        "expiry": "2026-12-29",
        "side": "LONG",
        "lots": 3,
        "lot_size": 400,
        "entry_price": 1500.0,
        "entry_time": "2026-12-07T09:30:00+05:30",
        "sl": 1495.0,  # tightened runner SL in DB
        "initial_sl": 1470.0,
        "t1": 1545.0,
        "t2": 1580.0,
        "t1_lots": 1,
        "t2_lots": 2,
        "remaining_qty": 800,
        "gtt_ids": ["GTT_STALE"],
        "status": "PARTIAL",
        "mode": "LIVE",
    })
    try:
        mock_kite = MagicMock()
        mock_kite.positions.return_value = {
            "net": [{"exchange": "NFO", "product": "NRML", "tradingsymbol": "INFY26DECFUT", "quantity": 800, "last_price": 1550.0}]
        }
        # Kite still holds old SL=1470.0 instead of tightened runner SL=1495.0
        mock_kite.get_gtts.return_value = [
            {
                "id": "GTT_STALE",
                "status": "active",
                "condition": {"tradingsymbol": "INFY26DECFUT", "trigger_values": [1470.0, 1580.0]},
                "orders": [{"quantity": 800}],
            }
        ]
        mock_client = MagicMock()
        mock_client.kite = mock_kite
        allowed = SimpleNamespace(is_authorized=True, is_shadow=False, reason="OK")

        mock_kite.get_gtt.side_effect = lambda gid: next(r for r in mock_kite.get_gtts.return_value if str(r["id"]) == str(gid))
        with (
            patch("src.stockfut.executor.authorize_broker_execution", return_value=allowed),
            patch("src.engine.live_trading.cancel_kite_gtt", return_value=True) as mock_cancel,
            patch("src.engine.live_trading.place_kite_gtt", return_value="GTT_SYNCED") as mock_place,
        ):
            reconciler = StockfutReconciler(kite_client=mock_client)
            report = reconciler.reconcile(auto_fix_db=True)

        assert report.is_clean is False
        assert len(report.gtt_mismatches) == 1
        assert "GTT_SL_OUT_OF_SYNC" in report.gtt_mismatches[0]["reason"]
        mock_cancel.assert_called_once()
        mock_place.assert_called_once()
        assert mock_place.call_args.kwargs["trigger_values"] == [1495.0, 1580.0]
        trade_after = get_stockfut_trade_by_id(trade_id)
        assert "GTT_SYNCED" in trade_after["gtt_ids"]
    finally:
        _cleanup_stockfut_rows(trade_id)


def test_reconcile_adverse_partial_fill_does_not_mark_partial_or_tighten_sl():
    init_db()
    trade_id = insert_stockfut_trade({
        "symbol": "TCS",
        "tradingsymbol": "TCS26DECFUT",
        "expiry": "2026-12-29",
        "side": "LONG",
        "lots": 2,
        "lot_size": 175,
        "entry_price": 4000.0,
        "entry_time": "2026-12-07T09:30:00+05:30",
        "sl": 3950.0,
        "initial_sl": 3950.0,
        "t1": 4080.0,
        "t2": 4120.0,
        "t1_lots": 1,
        "t2_lots": 1,
        "remaining_qty": 350,
        "gtt_ids": ["GTT_1", "GTT_2"],
        "status": "OPEN",
        "mode": "LIVE",
    })
    try:
        mock_kite = MagicMock()
        # GTT_1 triggered on SL side (3948) and price is still at 3948 <= 3950
        mock_kite.positions.return_value = {
            "net": [{"exchange": "NFO", "product": "NRML", "tradingsymbol": "TCS26DECFUT", "quantity": 175, "last_price": 3948.0}]
        }
        mock_kite.get_gtts.return_value = [
            {
                "id": "GTT_1",
                "status": "triggered",
                "condition": {"tradingsymbol": "TCS26DECFUT", "trigger_values": [3950.0, 4080.0]},
                "orders": [{"quantity": 175, "result": {"order_result": {"order_id": "ORD_SL1"}}}],
            }
        ]
        mock_kite.get_gtt.side_effect = lambda gid: next(r for r in mock_kite.get_gtts.return_value if str(r["id"]) == str(gid))
        mock_kite.order_history.return_value = [{"status": "COMPLETE", "average_price": 3948.0, "filled_quantity": 175}]
        mock_client = MagicMock()
        mock_client.kite = mock_kite

        with patch("src.engine.live_trading.cancel_kite_gtt", return_value=True):
            reconciler = StockfutReconciler(kite_client=mock_client)
            report = reconciler.reconcile(auto_fix_db=True)

        trade_after = get_stockfut_trade_by_id(trade_id)
        assert trade_after["status"] == "OPEN"
        assert trade_after["sl"] == 3950.0
        assert trade_after["remaining_qty"] == 175
        assert trade_after["pnl"] < 0
        # Keep the runner trigger reference when a replacement cannot be placed.
        assert trade_after["gtt_ids"] == '["GTT_2"]'
        assert len(report.gtt_mismatches) == 1
    finally:
        _cleanup_stockfut_rows(trade_id)


def test_reconcile_flat_computes_weighted_exit_across_t1_and_t2_gtts():
    init_db()
    trade_id = insert_stockfut_trade({
        "symbol": "HDFCBANK",
        "tradingsymbol": "HDFCBANK26DECFUT",
        "expiry": "2026-12-29",
        "side": "LONG",
        "lots": 3,
        "lot_size": 550,
        "entry_price": 1700.0,
        "entry_time": "2026-12-07T09:30:00+05:30",
        "sl": 1670.0,
        "initial_sl": 1670.0,
        "t1": 1750.0,
        "t2": 1780.0,
        "t1_lots": 1,
        "t2_lots": 2,
        "remaining_qty": 1650,
        "gtt_ids": ["GTT_A", "GTT_B"],
        "status": "OPEN",
        "mode": "LIVE",
    })
    try:
        mock_kite = MagicMock()
        mock_kite.positions.return_value = {"net": [{"tradingsymbol": "HDFCBANK26DECFUT", "exchange": "NFO", "product": "NRML", "quantity": 0}]}
        mock_kite.get_gtts.return_value = [
            {
                "id": "GTT_A",
                "status": "triggered",
                "condition": {"tradingsymbol": "HDFCBANK26DECFUT", "trigger_values": [1670.0, 1750.0]},
                "orders": [{"quantity": 550, "result": {"order_result": {"order_id": "ORD_A"}}}],
            },
            {
                "id": "GTT_B",
                "status": "triggered",
                "condition": {"tradingsymbol": "HDFCBANK26DECFUT", "trigger_values": [1670.0, 1780.0]},
                "orders": [{"quantity": 1100, "result": {"order_result": {"order_id": "ORD_B"}}}],
            },
        ]
        mock_kite.get_gtt.side_effect = lambda gid: next(r for r in mock_kite.get_gtts.return_value if str(r["id"]) == str(gid))
        mock_kite.order_history.side_effect = lambda oid: (
            [{"status": "COMPLETE", "average_price": 1750.0, "filled_quantity": 550}]
            if oid == "ORD_A"
            else [{"status": "COMPLETE", "average_price": 1780.0, "filled_quantity": 1100}]
        )
        mock_client = MagicMock()
        mock_client.kite = mock_kite

        with patch("src.engine.live_trading.cancel_kite_gtt", return_value=True):
            reconciler = StockfutReconciler(kite_client=mock_client)
            reconciler.reconcile(auto_fix_db=True)

        trade_after = get_stockfut_trade_by_id(trade_id)
        assert trade_after["status"] == "CLOSED"
        # Weighted exit: (550*1750 + 1100*1780) / 1650 = 1770.0
        assert trade_after["exit_price"] == 1770.0
    finally:
        _cleanup_stockfut_rows(trade_id)


@pytest.mark.parametrize("legacy_partial", [False, True])
def test_hal_reconciles_only_unbooked_exit_fills(legacy_partial: bool) -> None:
    from src.engine.accounting import calculate_transaction_costs

    init_db()
    tsym = "HAL26DECFUT"
    prices = {"ORD_T1": 5792.50, "ORD_T2": 5811.00}
    fees = {
        oid: calculate_transaction_costs("FUT", "LONG", 0, 5462, 0, price, 150, 1, "HAL")
        for oid, price in prices.items()
    }
    # Use two distinct prices with the runner trigger listed first.
    trade_id = insert_stockfut_trade({
        "symbol": "HAL", "tradingsymbol": tsym, "expiry": "2026-12-29", "side": "LONG",
        "lots": 2, "lot_size": 150, "entry_price": 5462.0, "entry_time": "2026-12-18T09:30:00+05:30",
        "sl": 5350.0, "t1": 5790.0, "t2": 5810.0, "t1_lots": 1, "t2_lots": 1,
        "remaining_qty": 150 if legacy_partial else 300, "gtt_ids": ["GTT_T2", "GTT_T1"],
        "status": "PARTIAL" if legacy_partial else "OPEN", "mode": "LIVE",
        "gross_pnl": 49575.0 if legacy_partial else 0.0,
        "tx_costs": fees["ORD_T1"] if legacy_partial else 0.0,
        "pnl": 49575.0 - fees["ORD_T1"] if legacy_partial else 0.0,
    })
    positions = {"net": [{
        "tradingsymbol": tsym, "exchange": "NFO", "product": "NRML",
        "quantity": 0 if legacy_partial else 150, "last_price": 5792.50,
    }]}
    first = {"id": "GTT_T1", "status": "triggered", "orders": [
        {"result": {"order_result": {"order_id": "ORD_T1"}}},
    ]}
    runner = {"id": "GTT_T2", "status": "active", "orders": [
        {"result": {"order_result": {"order_id": "ORD_T2"}}},
    ]}
    kite = MagicMock()
    kite.positions.return_value = positions
    kite.get_gtts.return_value = [runner, first]
    kite.order_history.side_effect = lambda oid: [{
        "status": "COMPLETE", "average_price": prices[oid], "filled_quantity": 150,
        "exchange_update_timestamp": (
            "2026-12-21 09:15:02" if oid == "ORD_T1" else "2026-12-21 09:17:16"
        ),
    }]
    reconciler = StockfutReconciler(kite_client=SimpleNamespace(kite=kite))
    try:
        if legacy_partial:
            with get_conn() as conn:
                conn.execute(
                    "UPDATE stockfut_trades SET updated_at = ? WHERE id = ?",
                    ("2026-12-21T09:16:04+05:30", trade_id),
                )
        # Even when protection cannot be rearmed, the first fill is accounted once.
        with patch.object(reconciler, "_rearm_trade_gtts", return_value=(["GTT_T2"], "GTT_CANCEL_UNCONFIRMED")):
            reconciler.reconcile(exits_only=True)
        partial = get_stockfut_trade_by_id(trade_id)
        assert partial["remaining_qty"] == 150
        assert partial["gross_pnl"] == 49575.0
        if not legacy_partial:
            assert partial["gtt_ids"] == '["GTT_T2"]'

        positions["net"][0]["quantity"] = 0
        runner["status"] = "triggered"
        reconciler.reconcile(exits_only=True)
        closed = get_stockfut_trade_by_id(trade_id)
        assert closed["status"] == "CLOSED"
        assert closed["exit_price"] == 5801.75
        assert closed["exit_time"] == "2026-12-21T09:17:16+05:30"
        assert closed["gross_pnl"] == 101925.0
        assert closed["pnl"] == pytest.approx(round(101925.0 - sum(fees.values()), 2))
        reconciler.reconcile(exits_only=True)
        assert get_stockfut_trade_by_id(trade_id)["pnl"] == closed["pnl"]
    finally:
        _cleanup_stockfut_rows(trade_id)


def test_morning_syncs_confirmed_exits_before_loading_entry_context(monkeypatch) -> None:
    from src.stockfut import jobs

    client = SimpleNamespace(kite=MagicMock())
    reconciler = MagicMock()
    monkeypatch.setattr(jobs, "get_kite_data_client", lambda: client)
    monkeypatch.setattr(jobs, "get_open_stockfut_trades", lambda: [])
    monkeypatch.setattr(jobs, "load_runtime_config", lambda: {"live_shadow_mode": False})
    monkeypatch.setattr(jobs, "is_stockfut_paper_enabled", lambda: False)
    monkeypatch.setattr(jobs, "is_stockfut_live_enabled", lambda: True)
    monkeypatch.setattr(jobs, "StockfutReconciler", lambda **kwargs: reconciler)
    monkeypatch.setattr(jobs, "get_latest_stockfut_watchlist", lambda **kwargs: [])
    monkeypatch.setattr(jobs, "load_stockfut_sectors", lambda: {})
    monkeypatch.setattr(jobs, "resolve_stockfut_equity", lambda *args: 100000.0)
    monkeypatch.setattr(jobs, "prev_trading_date", lambda today: today)
    monkeypatch.setattr(jobs.time, "sleep", lambda seconds: None)

    def require_reconciliation(**kwargs) -> dict:
        reconciler.reconcile.assert_called_once_with(exits_only=True)
        return {"broker_sync_ok": True}

    context = MagicMock(side_effect=require_reconciliation)
    monkeypatch.setattr(jobs, "_load_execution_contexts", context)
    jobs._run_morning_execution_locked()
    context.assert_called_once()


def test_shadow_mode_never_mutates_real_broker_gtts(monkeypatch):
    from src.models.schema import get_stockfut_trade_by_id, insert_stockfut_trade

    trade_id = insert_stockfut_trade({
        "symbol": "INFY", "tradingsymbol": "INFY26DECFUT", "expiry": "2026-12-29",
        "side": "LONG", "lots": 1, "lot_size": 400, "entry_price": 1000,
        "entry_time": "2026-12-14T09:30:00+05:30", "sl": 975, "t1": 1040, "t2": 1060,
        "t1_lots": 1, "t2_lots": 0, "remaining_qty": 400, "mode": "LIVE", "gtt_ids": ["40"],
    })
    kite = MagicMock()
    kite.positions.return_value = {"net": [{
        "exchange": "NFO", "product": "NRML", "tradingsymbol": "INFY26DECFUT", "quantity": 0,
    }]}
    monkeypatch.setattr("src.stockfut.reconcile.load_runtime_config", lambda: {"live_shadow_mode": True})
    try:
        StockfutReconciler(kite_client=SimpleNamespace(kite=kite)).reconcile()
        kite.delete_gtt.assert_not_called()
        kite.place_gtt.assert_not_called()
        assert get_stockfut_trade_by_id(trade_id)["status"] == "OPEN"
    finally:
        _cleanup_stockfut_rows(trade_id)


def test_reconcile_does_not_auto_close_contract_missing_from_nonempty_snapshot():
    from src.models.schema import get_stockfut_trade_by_id, insert_stockfut_trade

    trade_id = insert_stockfut_trade({
        "symbol": "INFY", "tradingsymbol": "INFY26DECFUT", "expiry": "2026-12-29",
        "side": "LONG", "lots": 1, "lot_size": 400, "entry_price": 1000,
        "entry_time": "2026-12-14T09:30:00+05:30", "sl": 975, "t1": 1040, "t2": 1060,
        "t1_lots": 1, "t2_lots": 0, "remaining_qty": 400, "mode": "LIVE", "gtt_ids": ["40"],
    })
    kite = MagicMock()
    kite.positions.return_value = {"net": [{
        "exchange": "NFO", "product": "NRML", "tradingsymbol": "TCS26DECFUT", "quantity": 10,
    }]}
    try:
        report = StockfutReconciler(kite_client=SimpleNamespace(kite=kite)).reconcile()
        assert not report.is_clean
        assert get_stockfut_trade_by_id(trade_id)["status"] == "OPEN"
        kite.delete_gtt.assert_not_called()
    finally:
        _cleanup_stockfut_rows(trade_id)
