import sqlite3
from unittest.mock import Mock

import pytest

from src.engine.direct_kite_safety import (
    broker_exit_product,
    direct_exit_enabled,
    effective_exit_limits,
    futures_exit_quote,
)
from src.ops.weekend_risk import live_risk_positions


def test_direct_exits_require_explicit_live_standalone_approval():
    row = {"id": 42, "setup_type": "DIRECT_KITE", "trade_mode": "LIVE", "option_type": "FUT"}
    config = {"manage_direct_kite_positions": True}
    assert not direct_exit_enabled(row, config)
    assert not direct_exit_enabled(row, {**config, "direct_kite_standalone_exit_trade_ids": ["42"]})
    config["direct_kite_standalone_exit_trade_ids"] = [42]
    assert direct_exit_enabled(row, config)
    assert not direct_exit_enabled({**row, "leg_group_id": "spread"}, config)
    assert not direct_exit_enabled({**row, "trade_mode": "SHADOW"}, config)
    assert not direct_exit_enabled(row, {**config, "manage_direct_kite_positions": False})


def test_unapproved_direct_exit_cannot_reach_kite(monkeypatch):
    from src.engine import live_trading

    kite = Mock()
    monkeypatch.setattr(live_trading, "load_runtime_config", lambda: {"manage_direct_kite_positions": True})
    with pytest.raises(RuntimeError, match="requires explicit standalone"):
        live_trading._exit_open_live_trade(
            kite=kite, symbol="NATURALGAS",
            trade={"id": 42, "setup_type": "DIRECT_KITE", "trade_mode": "LIVE", "side": "SELL"},
            underlying=100, exit_premium=100, status="CLOSED", reason="Friday",
            shadow_mode=False, now_iso="2026-12-18T23:50:00+05:30",
        )
    assert not kite.mock_calls


@pytest.mark.parametrize("product", ["MIS", "NRML"])
def test_verified_exit_uses_matching_product(product):
    kite = Mock()
    kite.positions.return_value = {"net": [
        {"exchange": "MCX", "tradingsymbol": "NATURALGAS26DECFUT", "quantity": -1250, "product": product},
        {"exchange": "NFO", "tradingsymbol": "NIFTY26DECFUT", "quantity": 75, "product": "NRML"},
    ]}
    kite.orders.return_value = []
    kite.get_gtts.return_value = []
    args = dict(symbol="NATURALGAS", exchange="MCX", tradingsymbol="NATURALGAS26DECFUT", side="SELL", quantity=1250)
    assert broker_exit_product(kite, **args) == product
    assert not kite.place_order.called


@pytest.mark.parametrize("case", ["hedge", "size", "direction", "missing", "working", "gtt", "exchange", "product"])
def test_refuse_ambiguous_manual_exit(case):
    kite = Mock()
    row = {"exchange": "MCX", "tradingsymbol": "NATURALGAS26DECFUT", "quantity": -1250, "product": "MIS"}
    net = [row]
    kite.positions.return_value = {"net": net}
    kite.orders.return_value = []
    kite.get_gtts.return_value = []
    if case == "hedge":
        net.append({**row, "tradingsymbol": "NATURALGAS27JANFUT", "quantity": 1250})
    elif case == "size":
        row["quantity"] = -250
    elif case == "direction":
        row["quantity"] = 1250
    elif case == "missing":
        net.clear()
    elif case == "working":
        kite.orders.return_value = [{**row, "status": "OPEN"}]
    elif case == "gtt":
        kite.get_gtts.return_value = [{"condition": row, "status": "active"}]
    elif case == "exchange":
        row["exchange"] = "NFO"
    else:
        row["product"] = "CNC"
    with pytest.raises(RuntimeError):
        broker_exit_product(
            kite, symbol="NATURALGAS", exchange="MCX", tradingsymbol="NATURALGAS26DECFUT",
            side="SELL", quantity=1250,
        )
    assert not kite.place_order.called


def test_direct_future_uses_contract_price_and_underlying_limits(monkeypatch):
    from src.engine import symbol_resolver

    kite = Mock()
    ts = "NATURALGAS27JANFUT"
    kite.ltp.return_value = {f"MCX:{ts}": {"last_price": 375}}
    monkeypatch.setattr(symbol_resolver, "resolve_instrument", lambda *args: {"tradingsymbol": ts})
    monkeypatch.setattr(symbol_resolver, "get_expiry_for_tradingsymbol", lambda _: "2027-01-25")
    row = {"setup_type": "DIRECT_KITE", "symbol": "NATURALGAS", "expiry": "2027-01-25",
           "option_type": "FUT", "sl_underlying": 370, "target_underlying": 350, "sl_premium": 0}
    assert effective_exit_limits(row) == (370, 350)
    assert futures_exit_quote(kite, row) == 375
    kite.ltp.assert_called_once_with(f"MCX:{ts}")
    assert futures_exit_quote(kite, {**row, "expiry": "2026-12-28"}) is None
    assert kite.ltp.call_count == 1


def test_friday_watchdog_excludes_shadows_unrelated_symbols_and_carried_hedges():
    with sqlite3.connect(":memory:") as conn:
        conn.executescript("""
            CREATE TABLE live_trades (id INTEGER, symbol TEXT, status TEXT, trade_mode TEXT, option_type TEXT, side TEXT);
            CREATE TABLE multi_leg_trades (id INTEGER, symbol TEXT, status TEXT, trade_mode TEXT);
            CREATE TABLE multi_leg_legs (trade_id INTEGER, status TEXT, option_type TEXT, side TEXT, lots INTEGER, expiry TEXT);
            INSERT INTO live_trades VALUES
                (1, 'NIFTY', 'OPEN', 'SHADOW', 'FUT', 'SELL'),
                (2, 'NIFTY', 'OPEN', 'LIVE', 'CE', 'BUY'),
                (3, 'NATURALGAS', 'OPEN', 'LIVE', 'PE', 'SELL'),
                (4, 'NIFTY', 'OPEN', 'LIVE', 'PE', 'SELL'),
                (5, 'NIFTY', 'EXIT_PENDING', 'LIVE', 'PE', 'BUY');
            INSERT INTO multi_leg_trades VALUES (6, 'NIFTY', 'OPEN', 'LIVE'), (7, 'NIFTY', 'OPEN', 'LIVE');
            INSERT INTO multi_leg_legs VALUES
                (6, 'OPEN', 'CE', 'SELL', 1, '2026-12-22'),
                (6, 'OPEN', 'CE', 'BUY', 1, '2026-12-22'),
                (7, 'OPEN', 'PE', 'SELL', 1, '2026-12-22');
        """)
        singles, books = live_risk_positions(conn, ("NIFTY",), friday=True)
    assert {row["id"] for row in singles} == {4, 5}
    assert [book["id"] for book, _ in books] == [7]


def test_scoped_emergency_never_uses_account_wide_cancellation_or_sweep(monkeypatch):
    import emergency_flat

    scoped = Mock(return_value=False)
    monkeypatch.setattr(emergency_flat, "P09_MODE", True)
    monkeypatch.setattr(emergency_flat, "AUTO_MODE", True)
    monkeypatch.setattr(emergency_flat, "DRY_RUN", False)
    monkeypatch.setattr(emergency_flat, "_is_shadow_mode", lambda: False)
    monkeypatch.setattr(emergency_flat.sys, "argv", ["emergency_flat.py", "--auto", "--p09-naturalgas"])
    monkeypatch.setattr(emergency_flat, "_get_kite", Mock())
    monkeypatch.setattr(emergency_flat, "_close_p09_naturalgas", scoped)
    cancel = Mock()
    sweep = Mock()
    monkeypatch.setattr(emergency_flat, "_cancel_all_orders", cancel)
    monkeypatch.setattr(emergency_flat, "_close_broker_net_positions", sweep)
    assert emergency_flat.main() == 1
    scoped.assert_called_once()
    cancel.assert_not_called()
    sweep.assert_not_called()


@pytest.mark.parametrize("origin", ["CORE", "DIRECT_KITE"])
def test_p09_executes_only_verified_owned_naturalgas(monkeypatch, tmp_path, origin):
    from types import SimpleNamespace

    import emergency_flat
    from src.engine import broker_gate, live_trading, symbol_resolver

    ts = "NATURALGAS26DECFUT"
    db = tmp_path / "bot.db"
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE live_trades (
                id INTEGER, symbol TEXT, status TEXT, setup_type TEXT, trade_mode TEXT,
                expiry TEXT, strike REAL, option_type TEXT, lots INTEGER, side TEXT
            );
            CREATE TABLE multi_leg_trades (id INTEGER, symbol TEXT, status TEXT, trade_mode TEXT);
            INSERT INTO live_trades VALUES (2, 'NIFTY', 'OPEN', 'CORE', 'LIVE', '2026-12-29', 0, 'FUT', 1, 'BUY');
        """)
        conn.execute(
            """INSERT INTO live_trades
                VALUES (1, 'NATURALGAS', 'OPEN', ?, 'LIVE', '2026-12-28', 0, 'FUT', 1, 'SELL')""",
            (origin,),
        )
    monkeypatch.setattr(emergency_flat, "DB_PATH", db)
    monkeypatch.setattr(broker_gate, "authorize_broker_execution", lambda *args, **kwargs: SimpleNamespace(is_authorized=True))
    monkeypatch.setattr(symbol_resolver, "resolve_instrument", lambda *args: {"tradingsymbol": ts, "lot_size": 1250})
    monkeypatch.setattr(symbol_resolver, "get_expiry_for_tradingsymbol", lambda _: "2026-12-28")
    close = Mock()
    monkeypatch.setattr(live_trading, "_exit_open_live_trade", close)
    kite = Mock()
    ng = {"exchange": "MCX", "tradingsymbol": ts, "quantity": -1250, "product": "NRML"}
    nifty = {"exchange": "NFO", "tradingsymbol": "NIFTY26DECFUT", "quantity": 75, "product": "NRML"}
    kite.positions.side_effect = [{"net": [ng, nifty]}, {"net": [nifty]}]
    kite.orders.return_value = []
    kite.get_gtts.return_value = []
    kite.ltp.return_value = {f"MCX:{ts}": {"last_price": 375}}
    assert emergency_flat._close_p09_naturalgas(kite) is (origin == "CORE")
    if origin == "CORE":
        close.assert_called_once()
        assert close.call_args.kwargs["trade"]["id"] == 1
    else:
        close.assert_not_called()
        kite.positions.assert_not_called()
