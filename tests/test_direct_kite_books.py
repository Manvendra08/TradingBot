from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from config.decision_matrix_loader import load_decision_matrix
from config.settings import IST
from src.engine import direct_kite_book_exit as exits
from src.engine import direct_kite_books as books
from src.models import schema


class SimulatedKite:
    VARIETY_REGULAR = "regular"
    ORDER_TYPE_LIMIT = "LIMIT"
    VALIDITY_IOC = "IOC"

    def __init__(self, legs):
        self.account = "TEST_ACCOUNT"
        self.net = {leg["tradingsymbol"]: dict(leg) for leg in legs}
        self.submitted = []
        self.gtts = []
        self.fail_after_submit = False
        self.now = datetime.now(IST)

    def profile(self):
        return {"user_id": self.account}

    def positions(self):
        return {"net": list(self.net.values())}

    def orders(self):
        return [dict(order) for order in self.submitted]

    def get_gtts(self):
        return self.gtts

    def quote(self, keys):
        result = {}
        for key in keys:
            if key == "NSE:NIFTY 50":
                result[key] = {"timestamp": self.now, "last_price": 99}
                continue
            row = self.net[key.split(":")[1]]
            result[key] = {
                "timestamp": self.now, "instrument_token": row["instrument_token"],
                "depth": {"sell": [{"price": 8, "quantity": 200}], "buy": [{"price": 4, "quantity": 200}]},
            }
        return result

    def ltp(self, key):
        return {key: {"last_price": 99}}

    def place_order(self, **order):
        order_id = str(len(self.submitted) + 1)
        self.submitted.append({**order, "order_id": order_id, "status": "OPEN", "filled_quantity": 0})
        if self.fail_after_submit:
            raise TimeoutError("Cannot determine whether submission reached Kite")
        return order_id

    def order_history(self, order_id):
        return [dict(self.submitted[int(order_id) - 1])]

    def fill(self, number, qty=None, *, terminal=False):
        order = self.submitted[number - 1]
        quantity = order["quantity"] if qty is None else qty
        matched = self.net[order["tradingsymbol"]]
        matched["quantity"] += quantity * (1 if order["transaction_type"] == "BUY" else -1)
        order.update(filled_quantity=quantity, average_price=order["price"],
                     status="CANCELLED" if terminal else "COMPLETE")


@pytest.fixture
def manual_book(tmp_path, monkeypatch):
    path = tmp_path / "manual-book.db"
    monkeypatch.setattr(schema, "DB_PATH", path)
    schema.init_db()
    expiry = (datetime.now(IST).date() + timedelta(days=10)).isoformat()
    legs = [
        {"tradingsymbol": "NIFTYTEST120CE", "strike": 120, "quantity": 150, "instrument_token": 2, "average_price": 4},
        {"tradingsymbol": "NIFTYTEST100CE", "strike": 100, "quantity": -150, "instrument_token": 1, "average_price": 12},
    ]
    for leg in legs:
        leg.update(exchange="NFO", product="MIS", lot_size=75, tick_size=0.05)
    from src.engine import symbol_resolver

    monkeypatch.setattr(symbol_resolver, "resolve_instrument", lambda symbol, exp, strike, kind:
                        next((leg for leg in legs if leg["strike"] == strike), None))
    monkeypatch.setattr(symbol_resolver, "get_expiry_for_tradingsymbol", lambda ts: expiry)
    ids = [
        schema.insert_live_trade({
            "symbol": "NIFTY", "opened_at": datetime.now(IST).isoformat(), "expiry": expiry,
            "side": "BUY" if leg["quantity"] > 0 else "SELL", "option_type": "CE", "strike": leg["strike"],
            "lots": 2, "lot_size": 75, "entry_underlying": 99, "entry_premium": leg["average_price"],
            "status": "OPEN", "trade_mode": "LIVE", "setup_type": "DIRECT_KITE",
            "decision_reason": f'Adopted {leg["tradingsymbol"]} from Kite',
            "broker_order_id": "direct", "broker_status": "COMPLETE", "exit_mode": "POLL",
        })
        for leg in legs
    ]
    return SimulatedKite(legs), ids


def _confirm(kite, ids, *, auto_exit=False):
    plan = books.preview_book(kite, ids, 1200, auto_exit=auto_exit)
    return books.confirm_book(kite, ids, 1200, plan["confirmation"], "tester", auto_exit=auto_exit)


def _enable_broker_gate(monkeypatch):
    flags = {
        "manage_direct_kite_positions": True, "direct_kite_books_live_enabled": True,
        "live_shadow_mode": False, "live_broker_disabled": False, "trading_paused": False,
    }
    monkeypatch.setattr(exits, "load_runtime_config", lambda: flags)
    monkeypatch.setattr(exits, "get_decision_matrix_mode", lambda symbol: "enforce")
    monkeypatch.setattr(exits, "authorize_broker_execution", lambda *args, **kwargs: SimpleNamespace(
        is_authorized=True, is_shadow=False, reason="test",
    ))
    return flags


def test_preview_and_confirmation_bind_snapshot_and_book_ownership(manual_book):
    kite, ids = manual_book
    plan = books.preview_book(kite, ids, 1200)
    assert plan["payoff"]["max_loss"] == 1800
    assert plan["payoff"]["max_profit"] == 1200
    assert plan["payoff"]["net_credit"] == 1200
    kite.account = "DIFFERENT_ACCOUNT"
    with pytest.raises(books.BookSafetyError, match="changed since preview"):
        books.confirm_book(kite, ids, 1200, plan["confirmation"], "tester")
    kite.account = "TEST_ACCOUNT"
    book_id = books.confirm_book(kite, ids, 1200, plan["confirmation"], "tester")
    book, legs = books.get_book(book_id)
    assert book["auto_exit"] == 0
    assert {leg["product"] for leg in legs} == {"MIS"}
    with schema.get_conn(read_only=True) as conn:
        assert {r[0] for r in conn.execute("SELECT leg_group_id FROM live_trades")} == {f"direct-book:{book_id}"}
    with pytest.raises(books.BookSafetyError, match="unassigned"):
        _confirm(kite, ids)
    assert not kite.submitted


def test_book_cannot_take_other_product_or_partial_underlying_inventory(manual_book):
    kite, ids = manual_book
    kite.net["NIFTYTEST120CE"]["product"] = "NRML"
    with pytest.raises(books.BookSafetyError, match="single broker product"):
        _confirm(kite, ids)
    kite.net["NIFTYTEST120CE"]["product"] = "MIS"
    kite.net["NIFTYTEST140PE"] = {**kite.net["NIFTYTEST120CE"], "tradingsymbol": "NIFTYTEST140PE"}
    with pytest.raises(books.BookSafetyError, match="entire underlying"):
        _confirm(kite, ids)


def test_payoff_uses_exact_unequal_quantities_and_tails():
    def leg(kind, strike, side, units, premium):
        return {"option_type": kind, "strike": strike, "side": side, "quantity": units, "entry_premium": premium}

    rows = [leg("CE", 100, "SELL", 150, 12), leg("CE", 120, "BUY", 225, 4),
            leg("PE", 90, "SELL", 75, 6), leg("PE", 80, "BUY", 75, 2)]
    risk = books.payoff(rows)
    assert (risk.net_credit, risk.max_loss, risk.max_profit, risk.covered) == (1200, 1800, None, True)
    risk = books.payoff([rows[0], rows[-1]])
    assert risk.max_loss is None and not risk.covered


def test_combined_profit_and_exit_priority(manual_book):
    kite, ids = manual_book
    book, legs = books.get_book(_confirm(kite, ids))
    cfg = load_decision_matrix()
    state = {"underlying": 95, "upcoming_event": {"name": "TEST", "minutes_to_event": 5}, "total_capital": 100000}
    quotes = {"NIFTYTEST100CE": 8, "NIFTYTEST120CE": 4}
    target, pnl = books.evaluate_book(book, legs, quotes, {**state, "upcoming_event": False}, cfg, kite.now)
    assert 480 < pnl < 600 and target.exit_reason == "TARGET"
    decision, _ = books.evaluate_book(book, legs, quotes, state, cfg, kite.now)
    assert decision.exit_reason == "EVENT"
    loss, _ = books.evaluate_book(book, legs, {**quotes, "NIFTYTEST100CE": 25}, state, cfg, kite.now)
    assert loss.exit_reason == "HARD_RISK"
    assert [leg["side"] for leg in loss.ordered_legs] == ["SELL", "BUY"]


def test_timestamp_and_full_size_depth_required(manual_book):
    kite, ids = manual_book
    _, legs = books.get_book(_confirm(kite, ids))
    assert exits.closing_prices(kite, legs, kite.now) == {"NIFTYTEST120CE": 4, "NIFTYTEST100CE": 8}
    with pytest.raises(books.BookSafetyError, match="Stale"):
        exits.closing_prices(kite, legs, kite.now + timedelta(seconds=61))
    with pytest.raises(books.BookSafetyError, match="Insufficient"):
        exits.closing_prices(kite, [{**legs[0], "quantity": 201}], kite.now)


@pytest.mark.parametrize("switch", ["manage_direct_kite_positions", "direct_kite_books_live_enabled",
                                    "live_shadow_mode", "live_broker_disabled", "trading_paused", "book", "matrix"])
def test_each_live_gate_blocks_before_kite_submission(manual_book, monkeypatch, switch):
    kite, ids = manual_book
    book_id = _confirm(kite, ids, auto_exit=switch != "book")
    flags = _enable_broker_gate(monkeypatch)
    if switch == "matrix":
        monkeypatch.setattr(exits, "get_decision_matrix_mode", lambda symbol: "shadow")
    elif switch != "book":
        flags[switch] = not flags[switch]
    with pytest.raises(books.BookSafetyError, match="execution is disabled"):
        exits.unwind_book(kite, book_id, "test")
    assert not kite.submitted
    assert books.get_book(book_id)[0]["status"] == "OPEN"


def test_unwind_is_short_first_with_restart_and_tag_recovery(manual_book, monkeypatch):
    kite, ids = manual_book
    book_id = _confirm(kite, ids, auto_exit=True)
    _enable_broker_gate(monkeypatch)
    kite.fail_after_submit = True
    with pytest.raises(TimeoutError):
        exits.unwind_book(kite, book_id, "HARD_RISK")
    assert [(order["transaction_type"], order["product"]) for order in kite.submitted] == [("BUY", "MIS")]
    assert kite.submitted[0]["validity"] == "IOC"
    kite.fail_after_submit = False
    with pytest.raises(books.BookSafetyError, match="verified full fill"):
        exits.unwind_book(kite, book_id, "HARD_RISK")
    assert len(kite.submitted) == 1
    kite.fill(1)
    with pytest.raises(books.BookSafetyError, match="verified full fill"):
        exits.unwind_book(kite, book_id, "HARD_RISK")
    assert [order["transaction_type"] for order in kite.submitted] == ["BUY", "SELL"]
    kite.fill(2)
    assert exits.unwind_book(kite, book_id, "HARD_RISK")
    assert books.get_book(book_id)[0]["status"] == "CLOSED"
    assert len(kite.submitted) == 2
    with schema.get_conn(read_only=True) as conn:
        assert {row[0] for row in conn.execute("SELECT status FROM live_trades")} == {"CLOSED_DIRECT_BOOK"}


def test_partial_short_fill_keeps_hedge_and_no_duplicate(manual_book, monkeypatch):
    kite, ids = manual_book
    book_id = _confirm(kite, ids, auto_exit=True)
    _enable_broker_gate(monkeypatch)
    with pytest.raises(books.BookSafetyError, match="verified full fill"):
        exits.unwind_book(kite, book_id, "EXPIRY")
    kite.fill(1, qty=75, terminal=True)
    with pytest.raises(books.BookSafetyError, match="verified full fill"):
        exits.unwind_book(kite, book_id, "EXPIRY")
    assert len(kite.submitted) == 1
    assert kite.net["NIFTYTEST120CE"]["quantity"] == 150
    assert books.get_book(book_id)[0]["status"] == "EXIT_PENDING"


def test_external_same_size_reentry_halts_book(manual_book, monkeypatch):
    kite, ids = manual_book
    book_id = _confirm(kite, ids, auto_exit=True)
    _enable_broker_gate(monkeypatch)
    ts = books.get_book(book_id)[0]["confirmed_at"]
    kite.submitted.append({"tradingsymbol": "NIFTYTEST100CE", "status": "COMPLETE", "filled_quantity": 150,
                           "order_timestamp": ts})
    with pytest.raises(books.BookSafetyError, match="lifecycle"):
        exits.unwind_book(kite, book_id, "HARD_RISK")
    assert len(kite.submitted) == 1


def test_ops_account_wide_automation_cannot_bypass_book_gate(manual_book, monkeypatch):
    import emergency_flat

    kite, ids = manual_book
    _confirm(kite, ids)
    monkeypatch.setattr(emergency_flat.sys, "argv", ["emergency_flat.py", "--auto"])
    monkeypatch.setattr(emergency_flat, "AUTO_MODE", True)
    monkeypatch.setattr(emergency_flat, "DRY_RUN", False)
    monkeypatch.setattr(emergency_flat, "P09_MODE", False)
    with patch("emergency_flat._get_kite") as connect:
        assert emergency_flat.main() == 1
    connect.assert_not_called()


def test_friday_watchdog_respects_confirmed_carry_but_reports_pending_book(manual_book):
    import json
    from src.ops.weekend_risk import live_risk_positions

    kite, ids = manual_book
    book_id = _confirm(kite, ids)
    now = datetime.now(IST)
    with schema.get_conn() as conn:
        rows, _ = live_risk_positions(conn, ("NIFTY",), friday=True, now=now)
        assert len(rows) == 1
        conn.execute(
            "UPDATE direct_kite_books SET last_evaluation=? WHERE id=?",
            (json.dumps({"evaluated_at": now.isoformat(), "should_exit": False}), book_id),
        )
        assert live_risk_positions(conn, ("NIFTY",), friday=True, now=now) == ([], [])
        rows, _ = live_risk_positions(conn, ("NIFTY",), friday=True, now=now + timedelta(minutes=21))
        assert len(rows) == 1
        conn.execute("UPDATE direct_kite_books SET status='EXIT_PENDING' WHERE id=?", (book_id,))
        rows, _ = live_risk_positions(conn, ("NIFTY",), friday=True, now=now)
    assert len(rows) == 1 and rows[0]["side"] == "SELL"


def test_adoption_can_track_new_lifecycle_after_closed_book(manual_book, monkeypatch):
    from config import runtime_config
    from src.engine import live_trading, symbol_resolver

    kite, ids = manual_book
    book_id = _confirm(kite, ids)
    with schema.get_conn() as conn:
        conn.execute("UPDATE direct_kite_books SET status='CLOSED' WHERE id=?", (book_id,))
        conn.execute("UPDATE live_trades SET status='CLOSED_DIRECT_BOOK'")
    monkeypatch.setattr(runtime_config, "is_broker_trade_enabled", lambda: True)
    monkeypatch.setattr(runtime_config, "load_runtime_config", lambda: {"manage_direct_kite_positions": True})
    monkeypatch.setattr(live_trading, "get_kite_client", lambda: kite)
    monkeypatch.setattr(live_trading, "reconcile_and_cancel_orphan_gtts", lambda *_: 0)
    monkeypatch.setattr(live_trading, "resolve_instrument", symbol_resolver.resolve_instrument)
    monkeypatch.setattr(live_trading, "get_expiry_for_tradingsymbol", symbol_resolver.get_expiry_for_tradingsymbol)
    monkeypatch.setattr(symbol_resolver, "parse_tradingsymbol", lambda ts: {
        "symbol": "NIFTY", "option_type": "CE", "strike": kite.net[ts]["strike"],
    })
    live_trading.sync_direct_kite_positions()
    live_trading.sync_direct_kite_positions()
    new = books.list_candidates()
    assert len(new) == 2
    assert set(ids).isdisjoint({row["id"] for row in new})


def test_verified_inventory_change_halts_before_first_order(manual_book, monkeypatch):
    kite, ids = manual_book
    book_id = _confirm(kite, ids, auto_exit=True)
    _enable_broker_gate(monkeypatch)
    kite.net["NIFTYTEST100CE"]["quantity"] = -75
    with pytest.raises(books.BookSafetyError, match="quantities"):
        exits.unwind_book(kite, book_id, "HARD_RISK")
    assert not kite.submitted


def test_explicit_flat_reconciliation_records_no_unverified_fill(manual_book):
    kite, ids = manual_book
    book_id = _confirm(kite, ids)
    open_rows = dict(kite.net)
    kite.net.clear()
    with pytest.raises(books.BookSafetyError, match="unavailable"):
        exits.reconcile_flat_book(kite, book_id)
    kite.net.update({name: {**row, "quantity": 0} for name, row in open_rows.items()})
    exits.reconcile_flat_book(kite, book_id)
    book, legs = books.get_book(book_id)
    assert book["status"] == "CLOSED"
    assert all(leg["exit_premium"] is None for leg in legs)
    with schema.get_conn(read_only=True) as conn:
        assert {(row["status"], row["pnl_rupees"]) for row in conn.execute(
            "SELECT status, pnl_rupees FROM live_trades"
        )} == {("CLOSED_DIRECT_RECONCILED", None)}


def test_monitor_records_decision_while_global_live_gate_is_off(manual_book, monkeypatch):
    from src.engine import live_trading

    kite, ids = manual_book
    book_id = _confirm(kite, ids, auto_exit=True)
    flags = _enable_broker_gate(monkeypatch)
    flags["direct_kite_books_live_enabled"] = False
    monkeypatch.setattr(live_trading, "get_kite_client", lambda: kite)
    assert exits.monitor_books("NIFTY", {}, {})
    assert "TARGET" in books.get_book(book_id)[0]["last_evaluation"]
    assert not kite.submitted


def test_previous_session_approval_expires_and_operator_can_renew(manual_book, monkeypatch):
    kite, ids = manual_book
    book_id = _confirm(kite, ids, auto_exit=True)
    config = _enable_broker_gate(monkeypatch)
    with schema.get_conn() as conn:
        conn.execute(
            "UPDATE direct_kite_books SET live_approved_at=? WHERE id=?",
            ((datetime.now(IST) - timedelta(days=1)).isoformat(), book_id),
        )
    with pytest.raises(books.BookSafetyError, match="execution is disabled"):
        exits.unwind_book(kite, book_id, "HARD_RISK")
    assert not kite.submitted
    exits.renew_live_approval(kite, book_id, "renewing-operator")
    book = books.get_book(book_id)[0]
    assert book["live_approved_by"] == "renewing-operator"
    assert exits.book_execution_enabled(book, config)
    assert not kite.submitted


def test_gate_rechecked_after_broker_preflight_before_submit(manual_book, monkeypatch):
    kite, ids = manual_book
    book_id = _confirm(kite, ids, auto_exit=True)
    config = _enable_broker_gate(monkeypatch)
    prices = exits.closing_prices

    def close_gate_after_quote(client, legs, now):
        result = prices(client, legs, now)
        if len(legs) == 1:
            config["direct_kite_books_live_enabled"] = False
        return result

    monkeypatch.setattr(exits, "closing_prices", close_gate_after_quote)
    with pytest.raises(books.BookSafetyError, match="execution is disabled"):
        exits.unwind_book(kite, book_id, "HARD_RISK")
    book, legs = books.get_book(book_id)
    assert book["status"] == "OPEN"
    assert all(leg["exit_tag"] is None for leg in legs)
    assert not kite.submitted


def test_strict_book_exit_refuses_unreadable_db_kill_switch(monkeypatch):
    from config import runtime_config
    from src.engine import broker_gate

    monkeypatch.setattr(runtime_config, "load_runtime_config", lambda: {
        "live_broker_disabled": False, "live_shadow_mode": False, "trading_paused": False,
    })
    with patch("src.models.schema.get_conn", side_effect=OSError("DB busy")):
        auth = broker_gate.authorize_broker_execution("NIFTY", "EXIT", require_kill_switch_read=True)
    assert not auth.is_authorized
    assert "kill switch check failed" in auth.reason
