"""Tests for stock futures exit matrix rules and priority."""

from datetime import datetime, date, timedelta, timezone
from src.stockfut.exits import evaluate_future_exit, ExitDecision

IST = timezone(timedelta(hours=5, minutes=30))


def test_priority_hard_stop_beats_time_stop():
    # Long trade: entry 1000, SL 975, held for 6 sessions (eligible for TIME_STOP)
    # But current LTP = 970 (breaching SL) -> HARD_STOP must take priority!
    trade = {
        "symbol": "INFY",
        "side": "LONG",
        "lots": 4,
        "lot_size": 400,
        "remaining_qty": 1600,
        "entry_price": 1000.0,
        "sl": 975.0,
        "t1": 1050.0,
        "t2": 1100.0,
        "entry_time": (datetime.now(IST) - timedelta(days=8)).isoformat(),
        "status": "OPEN",
    }
    market = {"price": 970.0, "low": 968.0, "high": 980.0, "open": 980.0}
    dec = evaluate_future_exit(trade, market)
    assert dec is not None
    assert dec.rule == "HARD_STOP"
    assert dec.action == "EXIT_ALL"


def test_t1_books_floor_half_and_moves_stop_to_entry_minus_quarter_atr():
    # 5 lots trade: t1_lots = 2, t2_lots = 3
    trade = {
        "symbol": "RELIANCE",
        "side": "LONG",
        "lots": 5,
        "lot_size": 250,
        "t1_lots": 2,
        "t2_lots": 3,
        "remaining_qty": 1250,
        "entry_price": 1300.0,
        "sl": 1260.0,
        "t1": 1364.0,
        "t2": 1400.0,
        "atr": 32.0,
        "status": "OPEN",
    }
    market = {"price": 1365.0, "high": 1368.0, "low": 1340.0, "open": 1345.0}
    dec = evaluate_future_exit(trade, market)
    assert dec is not None
    assert dec.rule == "T1_HIT"
    assert dec.action == "PARTIAL_T1"
    assert dec.lots == 2
    # new_sl = 1300.0 - 0.25 * 32.0 = 1292.0
    assert dec.new_sl == 1292.0


def test_expiry_exit_before_delivery_window():
    expiry = "2026-11-26"  # Expiry date
    trade = {
        "symbol": "SBIN",
        "side": "LONG",
        "lots": 2,
        "lot_size": 750,
        "remaining_qty": 1500,
        "entry_price": 800.0,
        "sl": 780.0,
        "t1": 840.0,
        "t2": 870.0,
        "expiry": expiry,
        "status": "OPEN",
    }
    market = {"price": 810.0, "open": 810.0, "high": 815.0, "low": 808.0}

    cfg = {"expiry_squareoff_sessions": 3}
    now_dt_before = datetime(2026, 11, 20, 9, 30, tzinfo=IST)
    dec_before = evaluate_future_exit(trade, market, now=now_dt_before, cfg=cfg, session_counter=lambda *_: 4)
    assert dec_before is None

    # Inside the delivery buffer, expiry takes priority over booking T1.
    near_expiry = datetime(2026, 11, 23, 9, 30, tzinfo=IST)
    dec_near = evaluate_future_exit(
        trade, {**market, "price": 845, "high": 845}, now=near_expiry, cfg=cfg, session_counter=lambda *_: 3,
    )
    assert dec_near is not None and (dec_near.rule, dec_near.action) == ("EXPIRY", "EXIT_ALL")

    # On expiry day, the exit also works without a trading-session lookup.
    now_dt_expiry = datetime(2026, 11, 26, 15, 10, tzinfo=IST)
    dec_expiry = evaluate_future_exit(trade, market, now=now_dt_expiry, cfg=cfg)
    assert dec_expiry is not None
    assert dec_expiry.rule == "EXPIRY"
    assert dec_expiry.action == "EXIT_ALL"


def test_banned_held_name_exits_only():
    trade = {
        "symbol": "IDEA",
        "side": "LONG",
        "lots": 2,
        "lot_size": 10000,
        "remaining_qty": 20000,
        "entry_price": 10.0,
        "sl": 9.0,
        "t1": 12.0,
        "t2": 14.0,
        "status": "OPEN",
    }
    market = {"price": 10.2, "open": 10.1, "high": 10.3, "low": 10.0}
    dec = evaluate_future_exit(trade, market, ban_list={"IDEA"})
    assert dec is not None
    assert dec.rule == "EVENT"
    assert dec.action == "EXIT_ALL"


def test_short_mirrors_long():
    # Short trade: entry 1000, SL 1040, T1 936, ATR 32
    trade = {
        "symbol": "TATASTEEL",
        "side": "SHORT",
        "lots": 4,
        "lot_size": 5500,
        "t1_lots": 2,
        "t2_lots": 2,
        "remaining_qty": 22000,
        "entry_price": 1000.0,
        "sl": 1040.0,
        "t1": 936.0,
        "t2": 900.0,
        "atr": 32.0,
        "status": "OPEN",
    }
    # T1 touched on Short: low drops to 935 <= 936
    market = {"price": 935.0, "low": 935.0, "high": 960.0, "open": 955.0}
    dec = evaluate_future_exit(trade, market)
    assert dec is not None
    assert dec.rule == "T1_HIT"
    assert dec.action == "PARTIAL_T1"
    assert dec.lots == 2
    # new_sl on short = entry + 0.25 * atr = 1000 + 8 = 1008.0
    assert dec.new_sl == 1008.0


def test_t1_hit_never_loosens_tighter_sl():
    # Suppose REGIME_TURN already tightened SL to 1298.0 (above entry - 0.25*atr = 1292.0)
    trade = {
        "symbol": "RELIANCE",
        "side": "LONG",
        "lots": 3,
        "lot_size": 250,
        "t1_lots": 1,
        "t2_lots": 2,
        "remaining_qty": 750,
        "entry_price": 1300.0,
        "sl": 1298.0,
        "t1": 1364.0,
        "t2": 1400.0,
        "atr": 32.0,
        "status": "OPEN",
    }
    market = {"price": 1365.0, "high": 1368.0, "low": 1340.0, "open": 1345.0}
    dec = evaluate_future_exit(trade, market)
    assert dec is not None
    assert dec.rule == "T1_HIT"
    assert dec.new_sl == 1298.0


def test_intraday_sl_breach_triggers_hard_stop_without_open_price():
    trade = {
        "symbol": "INFY",
        "side": "LONG",
        "lots": 2,
        "lot_size": 400,
        "t1_lots": 1,
        "t2_lots": 1,
        "remaining_qty": 800,
        "entry_price": 1000.0,
        "sl": 975.0,
        "t1": 1040.0,
        "t2": 1060.0,
        "atr": 15.0,
        "status": "OPEN",
    }
    # 15m intraday monitor passes quote without open; must trigger HARD_STOP (not GAP_THROUGH)
    intraday_market = {"price": 970.0, "bid": 969.9, "ask": 970.1, "atr": 15.0}
    dec = evaluate_future_exit(trade, intraday_market, evaluate_gap=False)
    assert dec is not None
    assert dec.rule == "HARD_STOP"
    assert dec.action == "EXIT_ALL"


def test_intraday_monitor_ignores_full_day_extremes(monkeypatch):
    from src.stockfut import jobs

    now = datetime(2026, 12, 15, 10, 0, tzinfo=IST)
    trade = {
        "id": 42, "symbol": "INFY", "tradingsymbol": "INFY26DECFUT", "mode": "PAPER",
        "side": "LONG", "entry_price": 1000, "sl": 975, "t1": 1030, "t2": 1050,
        "entry_time": now.replace(minute=0, hour=9).isoformat(), "remaining_qty": 400, "lot_size": 400,
    }
    quote = {"price": 1000, "ohlc": {"open": 970, "high": 1060, "low": 970}}
    applied = []

    class Executor:
        def __init__(self, **kwargs):
            pass

        def apply_exit(self, trade_id, decision, **kwargs):
            applied.append(decision.rule)
            return False

    class Client:
        def get_futures_quotes(self, symbols):
            return {symbols[0]: quote}

    monkeypatch.setattr(jobs, "get_open_stockfut_trades", lambda: [trade])
    monkeypatch.setattr(jobs, "get_kite_data_client", Client)
    monkeypatch.setattr(jobs, "PaperExecutor", Executor)
    monkeypatch.setattr(jobs, "LiveExecutor", Executor)
    jobs._evaluate_intraday_paper_exits(now)
    assert applied == []
    quote["price"] = 970
    jobs._evaluate_intraday_paper_exits(now)
    assert applied == ["HARD_STOP"]
