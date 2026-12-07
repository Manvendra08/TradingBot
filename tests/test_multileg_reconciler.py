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
