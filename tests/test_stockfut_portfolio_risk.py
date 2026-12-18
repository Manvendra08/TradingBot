"""Tests for portfolio risk controls and gap stress checks."""

from src.stockfut.portfolio_risk import (
    check_entry,
    check_mode_loss_limits,
    compute_portfolio_metrics,
    daily_loss_exceeded,
    weekly_loss_exceeded,
    consecutive_losses_exceeded,
    set_halt,
    is_halted,
)


def test_drawdown_latches_by_mode_before_daily_limit(tmp_path, monkeypatch):
    from src.models.schema import init_db

    monkeypatch.setattr("src.models.schema.DB_PATH", str(tmp_path / "risk.db"))
    monkeypatch.setattr("src.stockfut.portfolio_risk.HALT_STATE_FILE", tmp_path / "halt.json")
    init_db()

    blocked, reason = check_mode_loss_limits("LIVE", equity=100_000, unrealized_pnl=-8_000)
    assert not blocked
    assert reason.startswith("DRAWDOWN_KILL_SWITCH_BREACHED")
    assert is_halted("LIVE")[0]
    assert is_halted()[0]
    assert not is_halted("PAPER")[0]
    candidate = {"symbol": "INFY", "side": "LONG", "lots": 2, "lot_size": 10, "entry_price": 1000}
    assert not check_entry(candidate, [], equity=100_000, mode="LIVE")[0]
    assert check_entry(candidate, [], equity=100_000, mode="PAPER") == (True, "OK")
    assert check_mode_loss_limits("PAPER", equity=100_000) == (True, "OK")
    assert not check_mode_loss_limits("LIVE", equity=100_000, unrealized_pnl=1_000)[0]
    set_halt(True, reason="MANUAL_OPERATOR_PAUSE")
    assert is_halted("PAPER") == (True, "MANUAL_OPERATOR_PAUSE")
    set_halt(False)
    assert not is_halted()[0]
    assert check_mode_loss_limits("LIVE", equity=100_000, unrealized_pnl=1_000) == (True, "OK")


def test_invalid_halt_state_blocks_entries(tmp_path, monkeypatch):
    halt_file = tmp_path / "halt.json"
    halt_file.write_text('{"halted": "false"}', encoding="utf-8")
    monkeypatch.setattr("src.stockfut.portfolio_risk.HALT_STATE_FILE", halt_file)
    assert is_halted("LIVE") == (True, "HALT_STATE_UNAVAILABLE")
    assert check_mode_loss_limits("LIVE", equity=100_000) == (False, "SYSTEM_HALTED: HALT_STATE_UNAVAILABLE")


def test_net_notional_is_measured_against_equity():
    small = {"symbol": "INFY", "side": "LONG", "lots": 1, "lot_size": 100, "entry_price": 500}
    larger = {**small, "entry_price": 650}
    cfg = {"max_net_directional_pct": 0.60}
    assert check_entry(small, [], equity=100_000, cfg=cfg, respect_halts=False) == (True, "OK")
    assert check_entry(larger, [], equity=100_000, cfg=cfg, respect_halts=False)[1] == (
        "NET_EXPOSURE_BREACH (65.0% of equity > 60.0%)"
    )
    metrics = compute_portfolio_metrics([small], equity=100_000, cfg=cfg)
    assert metrics["net_directional_pct"] == 50.0
    assert metrics["max_gross_notional_multiple"] == 1.2
    assert metrics["configured_max_gross_notional_multiple"] == 2.0


def test_drawdown_write_failure_still_blocks_entries(tmp_path, monkeypatch):
    from src.models.schema import init_db

    monkeypatch.setattr("src.models.schema.DB_PATH", str(tmp_path / "risk.db"))
    monkeypatch.setattr("src.stockfut.portfolio_risk.HALT_STATE_FILE", tmp_path / "halt.json")
    init_db()

    def fail_write(*args, **kwargs):
        raise OSError("simulated disk write failure")

    monkeypatch.setattr("src.stockfut.portfolio_risk.os.replace", fail_write)
    allowed, reason = check_mode_loss_limits("LIVE", equity=100_000, unrealized_pnl=-8_000)
    assert not allowed
    assert reason.startswith("DRAWDOWN_HALT_PERSIST_FAILED")


def test_partial_pnl_keeps_its_original_session_attribution(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from src.models.schema import close_stockfut_trade, init_db, insert_stockfut_trade, update_stockfut_trade
    from src.stockfut.portfolio_risk import check_mode_loss_limits

    monkeypatch.setattr("src.models.schema.DB_PATH", str(tmp_path / "risk.db"))
    init_db()
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    prior = (now - timedelta(days=1)).isoformat()
    trade_id = insert_stockfut_trade({
        "symbol": "INFY", "tradingsymbol": "INFY26DECFUT", "expiry": "2026-12-29",
        "side": "LONG", "lots": 2, "lot_size": 100, "entry_price": 1000, "entry_time": prior,
        "sl": 970, "t1": 1050, "t2": 1080, "t1_lots": 1, "t2_lots": 1,
        "remaining_qty": 200, "mode": "LIVE",
    })
    update_stockfut_trade(trade_id, {"status": "PARTIAL", "remaining_qty": 100, "pnl": -2500}, asof=prior)
    close_stockfut_trade(trade_id, 999, now.isoformat(), "HARD_STOP", -2600, -0.44)

    cfg = {"daily_loss_limit_pct": 0.02, "weekly_loss_limit_pct": 0.10}
    assert check_mode_loss_limits("LIVE", equity=100_000, cfg=cfg) == (True, "OK")
    assert check_mode_loss_limits("LIVE", equity=100_000, cfg=cfg, unrealized_pnl=None) == (
        False, "MISSING_OPEN_POSITION_MARK",
    )


def test_max_positions_limit():
    equity = 10000000.0  # 1 Cr
    candidate = {"symbol": "NEWSTOCK", "side": "LONG", "lots": 2, "lot_size": 250, "entry_price": 1000.0}
    # 6 open positions already
    open_pos = [{"symbol": f"SYM{i}", "side": "LONG", "lots": 2, "lot_size": 250, "entry_price": 1000.0} for i in range(6)]

    ok, reason = check_entry(candidate, open_pos, equity=equity)
    assert ok is False
    assert "MAX_POSITIONS_REACHED" in reason


def test_sector_concentration_limit():
    equity = 10000000.0
    candidate = {"symbol": "INFY", "side": "LONG", "lots": 2, "lot_size": 400, "entry_price": 1800.0}
    # 2 IT stocks already open: TCS, WIPRO
    open_pos = [
        {"symbol": "TCS", "side": "LONG", "lots": 2, "lot_size": 175, "entry_price": 4000.0},
        {"symbol": "WIPRO", "side": "LONG", "lots": 2, "lot_size": 1500, "entry_price": 500.0},
    ]
    sector_map = {"INFY": "IT", "TCS": "IT", "WIPRO": "IT"}

    ok, reason = check_entry(candidate, open_pos, equity=equity, sector_map=sector_map)
    assert ok is False
    assert "SECTOR_LIMIT_REACHED" in reason


def test_gap_stress_blocks_candidate_that_breaches():
    equity = 10000000.0  # 1 Cr, gap stress cap = 6% = ₹600,000
    # Candidate with ₹1.5 Cr notional
    candidate = {"symbol": "BIG", "side": "LONG", "lots": 10, "lot_size": 1000, "entry_price": 1500.0}
    # Stressed gap loss = 5% of 1.5 Cr = ₹750,000 > ₹600,000 cap!
    ok, reason = check_entry(candidate, [], equity=equity)
    assert ok is False
    assert "GAP_STRESS_BREACH" in reason


def test_daily_loss_counts_unrealised():
    equity = 10000000.0  # 1 Cr, 0.02 fraction = ₹200,000
    # Realized -100k, Unrealized -110k -> Total -210k -> Exceeded!
    assert daily_loss_exceeded(equity=equity, realized_pnl=-100000.0, unrealized_pnl=-110000.0, limit_pct=0.02) is True
    # Realized -50k, Unrealized -100k -> Total -150k -> Safe
    assert daily_loss_exceeded(equity=equity, realized_pnl=-50000.0, unrealized_pnl=-100000.0, limit_pct=0.02) is False
    # Exact unit check: ₹100,000 equity with 0.02 fraction -> ₹2,000 threshold
    assert daily_loss_exceeded(equity=100000.0, realized_pnl=-2000.0, unrealized_pnl=0.0, limit_pct=0.02) is True
    assert daily_loss_exceeded(equity=100000.0, realized_pnl=-1999.0, unrealized_pnl=0.0, limit_pct=0.02) is False


def test_consecutive_losses():
    assert consecutive_losses_exceeded([-1000.0, -2000.0, -500.0], limit=3) is True
    assert consecutive_losses_exceeded([-1000.0, 5000.0, -500.0], limit=3) is False


def test_halt_flag_persistence(tmp_path, monkeypatch):
    monkeypatch.setattr("src.stockfut.portfolio_risk.HALT_STATE_FILE", tmp_path / "halt.json")
    set_halt(True, reason="8% drawdown hit")
    halted, reason = is_halted()
    assert halted is True
    assert "8% drawdown hit" in reason

    # Clear halt
    set_halt(False)
    halted_cleared, _ = is_halted()
    assert halted_cleared is False


def test_check_entry_requires_margin_data_when_requested():
    cand = {"symbol": "INFY", "side": "LONG", "lots": 2, "lot_size": 400, "entry_price": 1500.0}
    ok, reason = check_entry(cand, [], equity=10_000_000.0, free_margin_pct=None, require_margin_data=True)
    assert ok is False
    assert reason == "MARGIN_FETCH_FAILED"


def test_mode_loss_limits_isolates_modes_counts_partial_and_resets_weekly():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from src.models.schema import get_conn, init_db, insert_stockfut_trade, update_stockfut_trade
    from src.stockfut.portfolio_risk import check_mode_loss_limits

    init_db()
    ist = ZoneInfo("Asia/Kolkata")
    now_ist = datetime.now(ist)
    today_iso = now_ist.isoformat()
    last_week_iso = (now_ist - timedelta(days=now_ist.weekday() + 3)).isoformat()

    created_ids = []
    try:
        # 1. SHADOW huge loss must NOT block LIVE
        s_id = insert_stockfut_trade({
            "symbol": "SHADOWX", "tradingsymbol": "SHADOWX26DECFUT", "expiry": "2026-12-31",
            "side": "LONG", "lots": 2, "lot_size": 500, "entry_price": 1000.0, "entry_time": today_iso,
            "sl": 950.0, "initial_sl": 950.0, "t1": 1080.0, "t2": 1120.0,
            "t1_lots": 1, "t2_lots": 1, "remaining_qty": 0, "status": "CLOSED", "mode": "SHADOW",
        })
        update_stockfut_trade(s_id, {"pnl": -500000.0, "exit_time": today_iso})
        created_ids.append(s_id)
        ok_live, rsn_live = check_mode_loss_limits("LIVE", equity=10_000_000.0, cfg={"daily_loss_limit_pct": 0.02})
        assert ok_live is True, rsn_live

        # 2. Old consecutive losses from previous week reset on new week
        for i in range(3):
            old_id = insert_stockfut_trade({
                "symbol": f"OLD{i}", "tradingsymbol": f"OLD{i}26DECFUT", "expiry": "2026-12-31",
                "side": "LONG", "lots": 2, "lot_size": 500, "entry_price": 1000.0, "entry_time": last_week_iso,
                "sl": 950.0, "initial_sl": 950.0, "t1": 1080.0, "t2": 1120.0,
                "t1_lots": 1, "t2_lots": 1, "remaining_qty": 0, "status": "CLOSED", "mode": "LIVE",
            })
            update_stockfut_trade(old_id, {"pnl": -1000.0, "exit_time": last_week_iso})
            created_ids.append(old_id)
        ok_reset, rsn_reset = check_mode_loss_limits("LIVE", equity=10_000_000.0, cfg={"consecutive_loss_limit": 3})
        assert ok_reset is True, rsn_reset

        # 3. PARTIAL trade realized P&L is counted toward daily limit
        p_id = insert_stockfut_trade({
            "symbol": "PARTL", "tradingsymbol": "PARTL26DECFUT", "expiry": "2026-12-31",
            "side": "LONG", "lots": 2, "lot_size": 500, "entry_price": 1000.0, "entry_time": today_iso,
            "sl": 950.0, "initial_sl": 950.0, "t1": 1080.0, "t2": 1120.0,
            "t1_lots": 1, "t2_lots": 1, "remaining_qty": 500, "status": "PARTIAL", "mode": "LIVE",
        })
        update_stockfut_trade(p_id, {"pnl": -210000.0})
        created_ids.append(p_id)
        ok_part, rsn_part = check_mode_loss_limits("LIVE", equity=10_000_000.0, cfg={"daily_loss_limit_pct": 0.02})
        assert ok_part is False and "DAILY_LOSS_LIMIT_BREACHED" in rsn_part
    finally:
        if created_ids:
            with get_conn() as conn:
                conn.execute(f"DELETE FROM stockfut_trades WHERE id IN ({','.join('?' for _ in created_ids)})", tuple(created_ids))
                conn.commit()
