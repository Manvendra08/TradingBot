import pytest
from unittest.mock import MagicMock, patch
from src.engine.multileg_live_trading import _rollback_placed_legs

def test_rollback_placed_legs_successful():
    placed_legs = [
        {
            "side": "SELL",
            "lots": 1,
            "strike": 24500,
            "option_type": "CE",
            "expiry": "2026-09-10",
            "broker_order_id": "ORDER_123"
        }
    ]
    mock_kite = MagicMock()
    mock_kite.place_order.return_value = "ROLLBACK_ORDER_456"

    with patch("src.engine.multileg_live_trading.resolve_option_contract") as mock_resolve, \
         patch("src.engine.multileg_live_trading.confirm_order_fill") as mock_confirm, \
         patch("src.engine.live_trading.place_kite_order") as mock_place_order:
        mock_resolve.return_value = {"tradingsymbol": "NIFTY26SEP24500CE"}
        mock_confirm.return_value = ("COMPLETE", "Filled")
        mock_place_order.return_value = "ROLLBACK_ORDER_456"

        summary = _rollback_placed_legs("NIFTY", mock_kite, placed_legs)

        assert summary["total"] == 1
        assert summary["filled"] == 1
        assert summary["failed"] == 0
        mock_place_order.assert_called_once()

def test_rollback_placed_legs_no_kite_client():
    placed_legs = [
        {
            "side": "SELL",
            "lots": 1,
            "strike": 24500,
            "option_type": "CE",
            "expiry": "2026-09-10",
            "broker_order_id": "ORDER_123"
        }
    ]
    summary = _rollback_placed_legs("NIFTY", None, placed_legs)
    assert summary["total"] == 1
    assert summary["failed"] == 1


def test_post_fill_net_premium_recomputed_avoids_rollback():
    """Verify actual Kite fill slippage > 0.25 pts does not reject DB insert or trigger rollback."""
    from src.engine.multileg_live_trading import _compute_net_premium_from_legs
    from src.engine.trade_audit import validate_multileg_entry_data

    # Exact fill prices from BANKNIFTY 2026-12-07 09:30 incident:
    # Pre-fill snapshot net_premium was 339.80; actual Kite fill net was 339.34 (0.46 delta > 0.25 tol).
    placed_legs = [
        {"side": "BUY", "lots": 5, "strike": 67000.0, "option_type": "CE", "entry_premium": 213.83},
        {"side": "BUY", "lots": 5, "strike": 61000.0, "option_type": "PE", "entry_premium": 215.81},
        {"side": "SELL", "lots": 5, "strike": 66000.0, "option_type": "CE", "entry_premium": 402.99},
        {"side": "SELL", "lots": 5, "strike": 62000.0, "option_type": "PE", "entry_premium": 365.99},
    ]

    filled_net = _compute_net_premium_from_legs(placed_legs)
    assert filled_net == 339.34

    stale_trade = {"symbol": "BANKNIFTY", "entry_underlying": 63970.20, "net_premium": 339.80}
    ok_stale, _, issues_stale = validate_multileg_entry_data(stale_trade, placed_legs)
    assert ok_stale is False
    assert "net_premium_mismatch" in issues_stale

    fixed_trade = {"symbol": "BANKNIFTY", "entry_underlying": 63970.20, "net_premium": filled_net}
    ok_fixed, rej, issues_fixed = validate_multileg_entry_data(fixed_trade, placed_legs)
    assert ok_fixed is True, f"Expected valid entry after post-fill recompute, got {rej}: {issues_fixed}"
    assert issues_fixed == {}


def test_preflight_kite_margin_blocks_before_leg1():
    """Verify pre-flight Kite basket margin check aborts BEFORE placing Leg 1 BUY hedge."""
    from types import SimpleNamespace
    from config.settings import LOT_SIZES
    from src.engine.multileg_live_trading import _attempt_new_live_entry

    mock_kite = MagicMock()
    mock_kite.margins.return_value = {"net": 9243818.29}
    mock_kite.basket_order_margins.return_value = {
        "initial": {"total": 9_200_000.0},
        "final": {"total": 9_348_114.38},
    }

    verdict = SimpleNamespace(
        strategy_type="IRON_CONDOR",
        action="NEUTRAL",
        legs=[
            {"strike": 63000.0, "option_type": "PE", "side": "SELL", "premium": 399.2, "lots": 5, "delta": -0.22},
            {"strike": 62000.0, "option_type": "PE", "side": "BUY", "premium": 232.45, "lots": 5, "delta": -0.10},
            {"strike": 66500.0, "option_type": "CE", "side": "SELL", "premium": 405.9, "lots": 5, "delta": 0.22},
            {"strike": 67500.0, "option_type": "CE", "side": "BUY", "premium": 211.75, "lots": 10, "delta": 0.10},
        ],
        confidence=82,
        entry_rationale="IC test",
        thesis="Neutral",
        model_name="test",
        net_delta=0.0,
        net_premium=360.9,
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
            {"strike": 66500.0, "option_type": "CE", "ltp": 405.9, "oi": 5000, "bid": 405.5, "ask": 406.2, "delta": 0.22},
            {"strike": 67500.0, "option_type": "CE", "ltp": 211.75, "oi": 5000, "bid": 211.5, "ask": 212.0, "delta": 0.10},
        ],
        "market_regime": "RANGE_BOUND",
    }

    with patch("config.runtime_config.load_runtime_config", return_value={"kill_switch_active": False, "trading_paused": False, "live_shadow_mode": False, "broker_trade_enabled": True, "enabled_symbols": ["BANKNIFTY"], "live_enabled_symbols": ["BANKNIFTY"]}), \
         patch("src.engine.broker_gate.authorize_broker_execution", return_value=SimpleNamespace(is_authorized=True, is_shadow=False, reason="")), \
         patch("src.models.schema.get_open_books_for_symbol", return_value=[]), \
         patch("src.engine.capital_allocator.calculate_trade_lots", return_value=5), \
         patch("src.engine.multileg_strategy.validate_legs", return_value=(True, "")), \
         patch("src.engine.multileg_validator.validate_multileg_trade", return_value=SimpleNamespace(is_valid=True, rejection_reason="")), \
         patch("src.engine.data_validator.validate_trade_leg_data", return_value=(True, [])), \
         patch("src.engine.multileg_strategy.score_entry_quality", return_value=(78, ["OK"])), \
         patch("src.engine.multileg_strategy.check_book_conflicts", return_value=(False, "")), \
         patch("src.engine.multileg_strategy.calculate_combined_margin", return_value=50_000.0), \
         patch("src.engine.live_trading.get_kite_client", return_value=mock_kite), \
         patch("src.engine.symbol_resolver.resolve_instrument", return_value={"tradingsymbol": "BANKNIFTY26DEC62000PE", "tick_size": 0.05}), \
         patch("src.engine.live_trading.place_kite_order") as mock_place:
        res = _attempt_new_live_entry("BANKNIFTY", ctx, "dig-1", {"verdict_label": "Neutral", "confidence": 82}, verdict, "full", "2026-12-08T04:00:00+00:00", [])

    assert res is not None
    assert res["action"] == "BLOCKED_MARGIN"
    basket = mock_kite.basket_order_margins.call_args.args[0]
    assert len(basket) == len(verdict.legs)
    assert [order["quantity"] for order in basket] == [
        lots * LOT_SIZES["BANKNIFTY"] for lots in (5, 10, 5, 5)
    ]
    mock_place.assert_not_called()
