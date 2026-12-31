"""Regression tests for PR 1: Active MULTILEG and shared broker safety.

Covers:
1. Panic shutdown verification (unavailable Kite, positions error, rejected order, PAPER isolation).
2. Empty/malformed broker snapshot protection in sync_direct_kite_positions & multileg_startup.
3. Trade-origin enforcement (SHADOW vs LIVE across global mode toggles).
4. Partial-fill reconciliation on CANCELLED/working exits + GTT error blocking.
5. Exit order ID persistence & crash recovery (recover_stale_exit_pending + reclaim_stale_exit_pending).
6. Fail-closed kill-switch, stockfut ledger query, and pre-flight Kite margin checks.
7. Expiry-aware single-leg reconciliation in sync_direct_kite_positions.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


@pytest.mark.parametrize("terminal_status", ["COMPLETE", "REJECTED", "CANCELLED"])
def test_fill_confirmation_honors_terminal_status_on_final_poll(terminal_status):
    from src.engine.live_trading import confirm_order_fill

    kite = MagicMock()
    kite.order_history.side_effect = [[{"status": "OPEN"}]] * 10 + [
        [{"status": terminal_status, "status_message": "Terminal update"}]
    ]
    with patch("time.sleep") as sleep:
        status, _ = confirm_order_fill(kite, "order-1", shadow_mode=False)

    assert status == terminal_status
    assert sleep.call_count == 10


def test_fill_confirmation_keeps_unavailable_history_pending(caplog):
    from src.engine.live_trading import confirm_order_fill

    kite = MagicMock()
    kite.order_history.side_effect = [[{"status": "OPEN"}]] * 10 + [
        RuntimeError("Final history lookup failed")
    ]
    with patch("time.sleep"):
        status, _ = confirm_order_fill(kite, "order-1", shadow_mode=False)

    assert status == "PENDING"
    assert "Final history lookup failed" in caplog.text


def test_quantity_cap_still_applies_when_symbol_is_omitted():
    from src.engine.live_trading import place_kite_order

    kite = MagicMock()
    with patch("config.runtime_config.load_runtime_config", return_value={"live_max_lots_per_order": 1}):
        with pytest.raises(ValueError, match="FAT-FINGER GUARD"):
            place_kite_order(kite, tradingsymbol="NIFTY26DEC25000CE", quantity=2, lot_size=1, shadow_mode=True)
    kite.place_order.assert_not_called()


@pytest.mark.parametrize("saved", [True, False])
def test_empty_multileg_book_reports_database_close_result(saved):
    from src.engine.multileg_live_trading import _monitor_open_books_live

    book = {"id": 7, "book_id": "empty-book"}
    with patch("src.models.schema.get_open_book_legs", return_value=[]), \
         patch("src.models.schema.close_book", return_value=saved), \
         patch("src.engine.multileg_live_trading._update_live_book_pnl", return_value=0.0), \
         patch("src.engine.trade_audit.audit_session_level_multileg_closes"):
        result = _monitor_open_books_live(
            "NIFTY", {"is_test": True}, "digest", {}, [book], "full", _now(),
        )

    assert result["closed"][0]["action"] == ("CLOSED" if saved else "CLOSE_PENDING")
    assert result["open_books_remaining"] == (0 if saved else 1)


def _now(offset_minutes: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=offset_minutes)).isoformat()


def _insert_live_row(**overrides) -> int:
    from src.models.schema import insert_live_trade

    row = {
        "opened_at": _now(-30),
        "symbol": "NIFTY",
        "expiry": "2026-12-24",
        "verdict_label": "LONG",
        "side": "BUY",
        "option_type": "CE",
        "strike": 25000.0,
        "entry_underlying": 24900.0,
        "entry_premium": 150.0,
        "sl_underlying": 24700.0,
        "sl_premium": 100.0,
        "target_underlying": 25200.0,
        "target_premium": 220.0,
        "lots": 2,
        "lot_size": 75,
        "status": "OPEN",
        "reason": "pr1_test",
        "digest_id": f"dig-{_now()}",
        "trade_status": "LIVE",
        "trade_mode": "LIVE",
        "setup_type": "CORE",
        "decision_reason": "test",
        "signal_key": f"sig-{_now()}-{id(overrides)}",
        "broker_order_id": "ENT_ORD_1",
        "broker_status": "COMPLETE",
        "exit_mode": "POLL",
    }
    row.update(overrides)
    return insert_live_trade(row)


def _insert_multileg_book(trade_mode: str = "LIVE", status: str = "OPEN", leg_order_id: str = "ML_ENT_1"):
    from src.models.schema import get_conn, insert_multileg_trade_atomically

    book_id = f"ML-TEST-{trade_mode}-{int(datetime.now(timezone.utc).timestamp() * 1e6)}"
    trade = {
        "symbol": "SENSEX",
        "structure": "IRON_CONDOR",
        "strategy_type": "IRON_CONDOR",
        "net_premium": 200.0,
        "margin_req": 80000.0,
        "opened_at": _now(-30),
        "status": "OPEN",
        "book_id": book_id,
        "trade_ref": f"REF-{book_id}",
        "total_pnl": 0.0,
        "exit_reason": None,
        "closed_at": None,
        "snapshot_id": None,
        "reason": "pr1 test",
        "profit_factor": None,
        "exit_underlying": None,
        "net_delta": 0.0,
        "net_theta": 0.0,
        "net_vega": 0.0,
        "max_profit": 200.0,
        "max_loss": -500.0,
        "profit_target_pct": 0.5,
        "stop_loss_pct": 1.0,
        "time_decay_exit_dte": 0,
        "adjustment_count": 0,
        "confidence_score": 0.8,
        "entry_quality_score": 0.8,
        "digest_id": None,
        "ai_model_name": None,
        "structural_invalidation_spot": None,
        "initial_sl_underlying": None,
        "config_version": None,
        "expiry": "2026-12-17",
        "entry_underlying": 84500.0,
        "trade_mode": trade_mode,
        "entry_reason": "pr1 test",
    }
    legs = [
        {
            "side": "SELL",
            "lots": 2,
            "strike": 85500.0,
            "option_type": "CE",
            "entry_premium": 200.0,
            "exit_premium": None,
            "delta": -0.2,
            "theta": 5.0,
            "vega": -2.0,
            "iv": 18.0,
            "rationale": "pr1 test",
            "status": "OPEN",
            "closed_at": None,
            "exit_reason": None,
            "current_premium": 180.0,
            "expiry": "2026-12-17",
            "broker_order_id": leg_order_id,
            "trade_mode": trade_mode,
        }
    ]
    tid = insert_multileg_trade_atomically(trade, legs)
    if status != "OPEN":
        with get_conn() as conn:
            conn.execute("UPDATE multi_leg_trades SET status=? WHERE id=?", (status, tid))
    with get_conn(read_only=True) as conn:
        leg_rows = [dict(r) for r in conn.execute("SELECT * FROM multi_leg_legs WHERE trade_id=?", (tid,)).fetchall()]
    return tid, book_id, leg_rows


# ── 1. Migrations & Schema ────────────────────────────────────────────────────

def test_pr1_migrations_columns_present():
    from src.models.schema import get_conn, init_db

    init_db()
    with get_conn(read_only=True) as conn:
        lt_cols = {r["name"] for r in conn.execute("PRAGMA table_info(live_trades)").fetchall()}
        mll_cols = {r["name"] for r in conn.execute("PRAGMA table_info(multi_leg_legs)").fetchall()}
    assert {"exit_order_id", "trade_mode"} <= lt_cols
    assert "exit_order_id" in mll_cols


# ── 2. Panic Shutdown Verification ────────────────────────────────────────────

def test_panic_unavailable_kite_keeps_live_and_paper_open():
    from src.engine.live_trading import execute_panic_shutdown
    from src.models.schema import get_conn

    lt_id = _insert_live_row(signal_key="panic-nokite-1")
    live_tid, _, live_legs = _insert_multileg_book(trade_mode="LIVE")
    paper_tid, _, _ = _insert_multileg_book(trade_mode="PAPER", leg_order_id="")

    with patch("config.runtime_config.update_runtime_config"), \
         patch("src.engine.live_trading.get_kite_client", return_value=None), \
         patch("src.alerts.telegram_dispatcher.send_text"):
        summary = execute_panic_shutdown()

    assert "PARTIAL" in summary
    with get_conn(read_only=True) as conn:
        assert conn.execute("SELECT status FROM live_trades WHERE id=?", (lt_id,)).fetchone()["status"] == "OPEN"
        assert conn.execute("SELECT status FROM multi_leg_trades WHERE id=?", (live_tid,)).fetchone()["status"] == "OPEN"
        assert conn.execute("SELECT status FROM multi_leg_trades WHERE id=?", (paper_tid,)).fetchone()["status"] == "OPEN"
        assert conn.execute("SELECT status FROM multi_leg_legs WHERE id=?", (live_legs[0]["id"],)).fetchone()["status"] == "OPEN"


def test_panic_rejected_exit_order_keeps_live_open_and_preserves_paper():
    from src.engine.live_trading import execute_panic_shutdown
    from src.models.schema import get_conn

    lt_id = _insert_live_row(signal_key="panic-rej-1")
    live_tid, _, _ = _insert_multileg_book(trade_mode="LIVE")
    paper_tid, _, _ = _insert_multileg_book(trade_mode="PAPER", leg_order_id="")

    mock_kite = MagicMock()
    mock_kite.get_gtts.return_value = []
    mock_kite.positions.return_value = {
        "net": [{"tradingsymbol": "NIFTY26DEC25000CE", "exchange": "NFO", "product": "NRML", "quantity": 150}]
    }
    mock_kite.place_order.return_value = "PANIC_ORD_1"

    with patch("config.runtime_config.update_runtime_config"), \
         patch("src.engine.live_trading.get_kite_client", return_value=mock_kite), \
         patch("src.engine.live_trading.confirm_order_fill", return_value=("REJECTED", "RMS margin error")), \
         patch("src.engine.symbol_resolver.resolve_instrument", return_value={"tradingsymbol": "NIFTY26DEC25000CE"}), \
         patch("src.alerts.telegram_dispatcher.send_text"):
        summary = execute_panic_shutdown()

    assert "PARTIAL" in summary
    with get_conn(read_only=True) as conn:
        assert conn.execute("SELECT status FROM live_trades WHERE id=?", (lt_id,)).fetchone()["status"] == "OPEN"
        assert conn.execute("SELECT status FROM multi_leg_trades WHERE id=?", (live_tid,)).fetchone()["status"] == "OPEN"
        assert conn.execute("SELECT status FROM multi_leg_trades WHERE id=?", (paper_tid,)).fetchone()["status"] == "OPEN"


def test_panic_complete_closes_live_only_and_preserves_paper():
    from src.engine.live_trading import execute_panic_shutdown
    from src.models.schema import get_conn

    lt_id = _insert_live_row(signal_key="panic-ok-1")
    live_tid, _, live_legs = _insert_multileg_book(trade_mode="LIVE")
    paper_tid, _, _ = _insert_multileg_book(trade_mode="PAPER", leg_order_id="")

    mock_kite = MagicMock()
    mock_kite.get_gtts.return_value = []
    mock_kite.positions.return_value = {
        "net": [{"tradingsymbol": "SENSEX26D1785500CE", "exchange": "BFO", "product": "NRML", "quantity": -40}]
    }
    mock_kite.place_order.return_value = "PANIC_ORD_OK"

    with patch("config.runtime_config.update_runtime_config"), \
         patch("src.engine.live_trading.get_kite_client", return_value=mock_kite), \
         patch("src.engine.live_trading.confirm_order_fill", return_value=("COMPLETE", "Filled")), \
         patch("src.alerts.telegram_dispatcher.send_text"):
        summary = execute_panic_shutdown()

    assert "PANIC SHUTDOWN COMPLETE" in summary
    with get_conn(read_only=True) as conn:
        assert conn.execute("SELECT status FROM live_trades WHERE id=?", (lt_id,)).fetchone()["status"] == "CLOSED_MANUAL"
        assert conn.execute("SELECT status FROM multi_leg_trades WHERE id=?", (live_tid,)).fetchone()["status"] == "CLOSED"
        assert conn.execute("SELECT status FROM multi_leg_legs WHERE id=?", (live_legs[0]["id"],)).fetchone()["status"] == "CLOSED"
        assert conn.execute("SELECT status FROM multi_leg_trades WHERE id=?", (paper_tid,)).fetchone()["status"] == "OPEN"


# ── 3. Empty Snapshot Protection (Startup & Periodic Sync) ────────────────────

def test_empty_snapshot_followed_by_healthy_keeps_positions_open():
    from src.engine.live_trading import sync_direct_kite_positions
    from src.engine.multileg_startup import reconcile_multileg_books_at_startup
    from src.models.schema import get_conn

    lt_id = _insert_live_row(signal_key="empty-snap-1")
    ml_tid, _, ml_legs = _insert_multileg_book(trade_mode="LIVE")

    mock_kite = MagicMock()
    mock_kite.positions.return_value = {"net": []}

    with patch("config.runtime_config.is_broker_trade_enabled", return_value=True), \
         patch("config.runtime_config.load_runtime_config", return_value={"live_shadow_mode": False, "manage_direct_kite_positions": False}), \
         patch("config.settings._is_testing", True), \
         patch("src.engine.live_trading.get_kite_client", return_value=mock_kite), \
         patch("src.engine.live_trading.time.sleep", return_value=None), \
         patch("src.engine.broker_gate.authorize_broker_execution", return_value=SimpleNamespace(is_authorized=True, is_shadow=False, reason="AUTHORIZED")):
        sync_direct_kite_positions()
        reconcile_multileg_books_at_startup("SENSEX")

    with get_conn(read_only=True) as conn:
        assert conn.execute("SELECT status FROM live_trades WHERE id=?", (lt_id,)).fetchone()["status"] == "OPEN"
        assert conn.execute("SELECT status FROM multi_leg_trades WHERE id=?", (ml_tid,)).fetchone()["status"] == "OPEN"
        assert conn.execute("SELECT status FROM multi_leg_legs WHERE id=?", (ml_legs[0]["id"],)).fetchone()["status"] == "OPEN"


# ── 4. Trade-Origin Enforcement ───────────────────────────────────────────────

def test_origin_enforcement_prevents_simulated_exit_of_real_trade():
    from src.engine.live_trading import _exit_open_live_trade
    from src.models.schema import get_conn

    lt_id = _insert_live_row(signal_key="origin-real-1", trade_mode="LIVE", trade_status="LIVE", broker_order_id="REAL_123")
    with get_conn(read_only=True) as conn:
        trade = dict(conn.execute("SELECT * FROM live_trades WHERE id=?", (lt_id,)).fetchone())

    # User toggled global shadow mode ON (caller passes shadow_mode=True)
    with patch("src.engine.broker_gate.authorize_broker_execution", return_value=SimpleNamespace(is_authorized=False, is_shadow=True, reason="Shadow mode enabled")), \
         patch("src.alerts.telegram_dispatcher.send_text"):
        with pytest.raises(RuntimeError, match="broker gate"):
            _exit_open_live_trade(
                kite=MagicMock(),
                symbol="NIFTY",
                trade=trade,
                underlying=25000.0,
                exit_premium=160.0,
                status="CLOSED_TARGET",
                reason="target",
                shadow_mode=True,
                now_iso=_now(),
            )

    with get_conn(read_only=True) as conn:
        assert conn.execute("SELECT status FROM live_trades WHERE id=?", (lt_id,)).fetchone()["status"] == "OPEN"


def test_origin_enforcement_prevents_real_order_for_shadow_trade():
    from src.engine.live_trading import _exit_open_live_trade
    from src.models.schema import get_conn

    lt_id = _insert_live_row(
        signal_key="origin-shadow-1",
        trade_mode="SHADOW",
        trade_status="SHADOW",
        broker_status="SHADOW",
        broker_order_id="sh-entry-1",
    )
    with get_conn(read_only=True) as conn:
        trade = dict(conn.execute("SELECT * FROM live_trades WHERE id=?", (lt_id,)).fetchone())

    mock_kite = MagicMock()
    with patch("src.engine.live_trading.resolve_instrument", return_value={"tradingsymbol": "NIFTY26DEC25000CE", "tick_size": 0.05}), \
         patch("src.engine.live_trading.place_kite_order", return_value="sh-exit-1") as mock_place:
        closed = _exit_open_live_trade(
            kite=mock_kite,
            symbol="NIFTY",
            trade=trade,
            underlying=25000.0,
            exit_premium=170.0,
            status="CLOSED_TARGET",
            reason="target",
            shadow_mode=False,
            now_iso=_now(),
        )

    assert closed["status"] == "CLOSED_TARGET"
    # place_kite_order must have been called with shadow_mode=True
    assert mock_place.call_args[0][6] is True
    mock_kite.place_order.assert_not_called()


# ── 5. Partial-Fill Reconciliation on CANCELLED Exit & GTT Error ──────────────

def test_partial_fill_on_cancelled_single_leg_exit_updates_remaining_lots():
    from src.engine.live_trading import _exit_open_live_trade
    from src.models.schema import get_conn

    lt_id = _insert_live_row(signal_key="partial-cancel-1", lots=2, lot_size=75)
    with get_conn(read_only=True) as conn:
        trade = dict(conn.execute("SELECT * FROM live_trades WHERE id=?", (lt_id,)).fetchone())

    mock_kite = MagicMock()
    mock_kite.positions.return_value = {"net": [{"tradingsymbol": "NIFTY26DEC25000CE", "quantity": 150}]}
    mock_kite.order_history.return_value = [{"status": "CANCELLED", "filled_quantity": 75, "average_price": 165.0}]

    with patch("src.engine.broker_gate.authorize_broker_execution", return_value=SimpleNamespace(is_authorized=True, is_shadow=False, reason="AUTHORIZED")), \
         patch("src.engine.live_trading.resolve_instrument", return_value={"tradingsymbol": "NIFTY26DEC25000CE", "tick_size": 0.05, "instrument_token": 123456}), \
         patch("src.engine.symbol_resolver.resolve_instrument", return_value={"tradingsymbol": "NIFTY26DEC25000CE", "tick_size": 0.05, "instrument_token": 123456}), \
         patch("src.engine.live_trading.place_kite_order", return_value="EXIT_PARTIAL_1"), \
         patch("src.engine.live_trading.confirm_order_fill", return_value=("CANCELLED", "Cancelled after 1 lot")):
        with pytest.raises(RuntimeError, match="Remaining 1 lot"):
            _exit_open_live_trade(
                kite=mock_kite,
                symbol="NIFTY",
                trade=trade,
                underlying=25000.0,
                exit_premium=165.0,
                status="CLOSED_TARGET",
                reason="target",
                shadow_mode=False,
                now_iso=_now(),
            )

    with get_conn(read_only=True) as conn:
        row = dict(conn.execute("SELECT status, lots, exit_order_id FROM live_trades WHERE id=?", (lt_id,)).fetchone())
        assert row["status"] == "OPEN"
        assert row["lots"] == 1
        assert row["exit_order_id"] is None


def test_multileg_gtt_error_blocks_duplicate_exit():
    from src.engine.multileg_live_trading import _close_live_book
    from src.models.schema import get_conn

    tid, book_id, legs = _insert_multileg_book(trade_mode="LIVE")
    with get_conn() as conn:
        conn.execute("UPDATE multi_leg_legs SET gtt_order_id='GTT_999' WHERE id=?", (legs[0]["id"],))
        legs = [dict(r) for r in conn.execute("SELECT * FROM multi_leg_legs WHERE trade_id=?", (tid,)).fetchall()]

    mock_kite = MagicMock()
    mock_kite.get_gtt.side_effect = RuntimeError("GTT timeout")

    with patch("src.engine.broker_gate.authorize_broker_execution", return_value=SimpleNamespace(is_authorized=True, is_shadow=False, reason="AUTHORIZED")), \
         patch("src.engine.live_trading.get_kite_client", return_value=mock_kite), \
         patch("src.engine.symbol_resolver.resolve_instrument", return_value={"tradingsymbol": "SENSEX26D1785500CE", "tick_size": 0.05}), \
         patch("src.engine.live_trading.place_kite_order") as mock_place, \
         patch("src.alerts.telegram_dispatcher.send_text"):
        ok = _close_live_book("SENSEX", book_id, legs, _now(), "CLOSED", "target", 100.0)

    assert ok is False
    mock_place.assert_not_called()
    with get_conn(read_only=True) as conn:
        assert conn.execute("SELECT status FROM multi_leg_trades WHERE id=?", (tid,)).fetchone()["status"] == "OPEN"


# ── 6. Crash Recovery (exit_order_id & EXIT_PENDING) ──────────────────────────

def test_recover_stale_exit_pending_checks_exit_order_id_not_entry():
    from src.models.schema import get_conn, recover_stale_exit_pending

    stale_ts = _now(-45)
    t_complete = _insert_live_row(
        signal_key="rec-complete-1",
        status="EXIT_PENDING",
        broker_order_id="ENT_1",
        exit_order_id="EXIT_COMPLETE_1",
    )
    t_working = _insert_live_row(
        signal_key="rec-working-1",
        status="EXIT_PENDING",
        broker_order_id="ENT_2",
        exit_order_id="EXIT_WORKING_2",
    )
    with get_conn() as conn:
        conn.execute("UPDATE live_trades SET exit_claimed_at=? WHERE id IN (?, ?)", (stale_ts, t_complete, t_working))

    mock_kite = MagicMock()
    mock_kite.order_history.side_effect = lambda oid: (
        [{"status": "COMPLETE", "filled_quantity": 150, "average_price": 195.0}]
        if oid == "EXIT_COMPLETE_1"
        else [{"status": "OPEN", "filled_quantity": 0, "average_price": 0.0}]
    )

    with patch("src.engine.live_trading.get_kite_client", return_value=mock_kite):
        recover_stale_exit_pending(max_age_minutes=10)

    with get_conn(read_only=True) as conn:
        r_comp = dict(conn.execute("SELECT status, exit_premium FROM live_trades WHERE id=?", (t_complete,)).fetchone())
        r_work = dict(conn.execute("SELECT status FROM live_trades WHERE id=?", (t_working,)).fetchone())
        assert r_comp["status"] == "CLOSED_RECOVERED_FILL"
        assert r_comp["exit_premium"] == 195.0
        assert r_work["status"] == "EXIT_PENDING"


def test_multileg_startup_reclaim_keeps_working_exit_pending_and_closes_complete():
    from src.engine.multileg_startup import reclaim_stale_exit_pending
    from src.models.schema import get_conn

    tid_work, _, legs_work = _insert_multileg_book(trade_mode="LIVE", status="EXIT_PENDING", leg_order_id="ML_E_1")
    tid_done, _, legs_done = _insert_multileg_book(trade_mode="LIVE", status="EXIT_PENDING", leg_order_id="ML_E_2")
    with get_conn() as conn:
        conn.execute("UPDATE multi_leg_legs SET exit_order_id='ML_X_WORK' WHERE id=?", (legs_work[0]["id"],))
        conn.execute("UPDATE multi_leg_legs SET exit_order_id='ML_X_DONE' WHERE id=?", (legs_done[0]["id"],))

    mock_kite = MagicMock()
    mock_kite.order_history.side_effect = lambda oid: (
        [{"status": "COMPLETE", "filled_quantity": 40, "average_price": 110.0}]
        if oid == "ML_X_DONE"
        else [{"status": "OPEN", "filled_quantity": 0, "average_price": 0.0}]
    )

    with patch("src.engine.live_trading.get_kite_client", return_value=mock_kite), \
         patch("src.alerts.telegram_dispatcher.send_text"):
        reclaim_stale_exit_pending("SENSEX")

    with get_conn(read_only=True) as conn:
        assert conn.execute("SELECT status FROM multi_leg_trades WHERE id=?", (tid_work,)).fetchone()["status"] == "EXIT_PENDING"
        assert conn.execute("SELECT status FROM multi_leg_trades WHERE id=?", (tid_done,)).fetchone()["status"] == "CLOSED"


# ── 7. Fail-Closed Kill-Switch & Margin Checks ───────────────────────────────

def test_broker_gate_fails_closed_on_kill_switch_and_stockfut_errors():
    from src.engine.broker_gate import authorize_broker_execution

    cfg = {
        "live_shadow_mode": False,
        "live_broker_disabled": False,
        "trading_paused": False,
        "live_enabled_broker_symbols": ["NIFTY"],
    }
    broken_conn = MagicMock()
    broken_conn.__enter__.side_effect = RuntimeError("DB lock")

    with patch("config.runtime_config.load_runtime_config", return_value=cfg), \
         patch("src.engine.broker_gate._is_market_open", return_value=True), \
         patch("src.models.schema.get_conn", return_value=broken_conn):
        auth_entry = authorize_broker_execution("NIFTY", operation="ENTRY")
        auth_exit = authorize_broker_execution("NIFTY", operation="EXIT")

    assert auth_entry.is_authorized is False
    assert "kill switch check failed" in auth_entry.reason.lower()
    assert auth_exit.is_authorized is True


def test_preflight_margin_blocks_on_zero_avail_or_exception():
    from src.engine.multileg_live_trading import _attempt_new_live_entry

    verdict = SimpleNamespace(
        strategy_type="IRON_CONDOR",
        action="NEUTRAL",
        legs=[
            {"strike": 63000.0, "option_type": "PE", "side": "SELL", "premium": 399.2, "lots": 5, "delta": -0.22},
            {"strike": 62000.0, "option_type": "PE", "side": "BUY", "premium": 232.45, "lots": 5, "delta": -0.10},
        ],
        confidence=82,
        entry_rationale="IC",
        thesis="Neutral",
        model_name="test",
        net_delta=0.0,
        net_premium=166.75,
        profit_target_pct=0.4,
        stop_loss_pct=1.0,
        time_decay_exit_dte=2,
        adjustment_plan="",
        structural_invalidation_spot=None,
    )
    ctx = {
        "underlying": 64500.0,
        "expiry": "2026-12-29",
        "option_rows": [
            {"strike": 63000.0, "option_type": "PE", "ltp": 399.2, "oi": 5000, "bid": 399.0, "ask": 399.5, "delta": -0.22},
            {"strike": 62000.0, "option_type": "PE", "ltp": 232.45, "oi": 5000, "bid": 232.0, "ask": 232.8, "delta": -0.10},
        ],
        "market_regime": "RANGE_BOUND",
    }

    mock_kite = MagicMock()
    mock_kite.margins.return_value = {"net": 0.0}
    mock_kite.basket_order_margins.return_value = {"initial": {"total": 50000.0}}

    with patch("config.runtime_config.load_runtime_config", return_value={
        "trading_paused": False, "live_shadow_mode": False, "focused_strategy_entries": False,
    }), \
         patch("src.engine.broker_gate.authorize_broker_execution", return_value=SimpleNamespace(is_authorized=True, is_shadow=False, reason="")), \
         patch("src.models.schema.get_open_books_for_symbol", return_value=[]), \
         patch("src.engine.capital_allocator.calculate_trade_lots", return_value=5), \
         patch("src.engine.multileg_strategy.validate_legs", return_value=(True, "")), \
         patch("src.engine.multileg_validator.validate_multileg_trade", return_value=SimpleNamespace(is_valid=True, rejection_reason="")), \
         patch("src.engine.data_validator.validate_trade_leg_data", return_value=(True, [])), \
         patch("src.engine.multileg_strategy.score_entry_quality", return_value=(78, ["OK"])), \
         patch("src.engine.multileg_strategy.check_book_conflicts", return_value=(False, "")), \
         patch("src.engine.live_trading.get_kite_client", return_value=mock_kite), \
         patch("src.engine.symbol_resolver.resolve_instrument", return_value={"tradingsymbol": "BANKNIFTY26DEC62000PE", "tick_size": 0.05}), \
         patch("src.engine.live_trading.place_kite_order") as mock_place:
        res_zero = _attempt_new_live_entry("BANKNIFTY", ctx, "dig-z", {"verdict_label": "Neutral", "confidence": 82}, verdict, "full", _now(), [])
        mock_kite.basket_order_margins.side_effect = TimeoutError("Kite basket timeout")
        res_err = _attempt_new_live_entry("BANKNIFTY", ctx, "dig-e", {"verdict_label": "Neutral", "confidence": 82}, verdict, "full", _now(), [])

    assert res_zero["action"] == "BLOCKED_MARGIN"
    assert res_err["action"] == "BLOCKED_MARGIN"
    assert mock_kite.basket_order_margins.call_count == 2
    mock_place.assert_not_called()


# ── 8. Expiry-Aware Direct Reconciliation ─────────────────────────────────────

def test_sync_direct_kite_positions_does_not_conflate_expiries():
    from src.engine.live_trading import sync_direct_kite_positions
    from src.models.schema import get_conn

    t_closed_exp = _insert_live_row(signal_key="exp-17", expiry="2026-12-17", strike=25000.0, lots=1)
    t_open_exp = _insert_live_row(signal_key="exp-24", expiry="2026-12-24", strike=25000.0, lots=1)

    mock_kite = MagicMock()
    mock_kite.positions.return_value = {
        "net": [{"tradingsymbol": "NIFTY26DEC25000CE", "quantity": 75, "exchange": "NFO"}]
    }
    mock_kite.orders.return_value = [
        {"tradingsymbol": "NIFTY26D1725000CE", "status": "COMPLETE", "transaction_type": "SELL", "average_price": 180.0}
    ]

    def _fake_resolve(symbol, expiry, strike, option_type):
        if str(expiry).startswith("2026-12-17"):
            return {"tradingsymbol": "NIFTY26D1725000CE"}
        return {"tradingsymbol": "NIFTY26DEC25000CE"}

    with patch("config.runtime_config.is_broker_trade_enabled", return_value=True), \
         patch("config.runtime_config.load_runtime_config", return_value={"live_shadow_mode": False, "manage_direct_kite_positions": False}), \
         patch("config.settings._is_testing", True), \
         patch("src.engine.live_trading.get_kite_client", return_value=mock_kite), \
         patch("src.engine.live_trading.resolve_instrument", side_effect=_fake_resolve), \
         patch("src.engine.symbol_resolver.resolve_instrument", side_effect=_fake_resolve), \
         patch("src.alerts.telegram_dispatcher.send_text"):
        sync_direct_kite_positions()

    with get_conn(read_only=True) as conn:
        assert conn.execute("SELECT status FROM live_trades WHERE id=?", (t_closed_exp,)).fetchone()["status"] == "CLOSED_MANUAL"
        assert conn.execute("SELECT status FROM live_trades WHERE id=?", (t_open_exp,)).fetchone()["status"] == "OPEN"
