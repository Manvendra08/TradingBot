import pytest
from unittest.mock import patch

from src.engine.capital_allocator import calculate_trade_lots


@pytest.mark.parametrize(
    "config, symbol, expected",
    [
        (
            {
                "live_broker_disabled": True,
                "paper_symbol_lots": {"NIFTY": 3, "SENSEX": 5},
                "paper_lots": 10,
            },
            "NIFTY",
            3,
        ),
        (
            {
                "live_broker_disabled": True,
                "paper_symbol_lots": {"NIFTY": 3},
                "paper_lots": 10,
            },
            "SENSEX",
            10,
        ),
        (
            {
                "live_broker_disabled": False,
                "live_shadow_mode": False,
                "live_symbol_lots": {"SENSEX": 7},
                "paper_symbol_lots": {"SENSEX": 2},
                "paper_lots": 10,
            },
            "SENSEX",
            2,
        ),
        (
            {
                "live_broker_disabled": False,
                "live_shadow_mode": False,
                "live_symbol_lots": {"NIFTY": 4},
                "paper_symbol_lots": {"NIFTY": 2},
            },
            "NIFTY",
            2,
        ),
    ],
)
def test_calculate_trade_lots_paper_modes(config, symbol, expected):
    with patch("src.engine.capital_allocator.load_runtime_config", return_value=config):
        assert calculate_trade_lots(symbol, 100.0, side="BUY", is_paper=True) == expected


def test_calculate_trade_lots_live_respects_symbol_ceiling():
    config = {
        "live_broker_disabled": False,
        "live_symbol_lots": {"SENSEX": 6},
        "live_capital_per_trade_inr": 50000,
    }
    with patch("src.engine.capital_allocator.load_runtime_config", return_value=config):
        assert calculate_trade_lots("SENSEX", 100.0, side="BUY", is_paper=False) == 6


@pytest.mark.parametrize("stop_distance, expected", [(30.0, 1), (100.0, 0)])
def test_configured_live_ceiling_never_overrides_stop_risk(stop_distance, expected):
    config = {
        "live_shadow_mode": False,
        "live_broker_disabled": False,
        "live_symbol_lots": {"NIFTY": 10},
        "live_capital_per_trade_inr": 50_000,
        "live_max_loss_per_trade_inr": 3_000,
    }
    with patch("src.engine.capital_allocator.load_runtime_config", return_value=config):
        assert calculate_trade_lots(
            "NIFTY", 100.0, is_paper=False, sl_distance=stop_distance,
        ) == expected


def test_configured_live_symbol_lots_not_capped_by_default_auto_ceiling():
    config = {
        "live_shadow_mode": False,
        "live_broker_disabled": False,
        "live_symbol_lots": {"SENSEX": 15},
        "live_capital_per_trade_inr": 1_000_000,
    }
    with patch("src.engine.capital_allocator.load_runtime_config", return_value=config):
        assert calculate_trade_lots("SENSEX", 172.4, side="SELL", is_paper=False) == 15


@pytest.mark.parametrize("premium", [0.0, -1.0, float("nan"), float("inf")])
def test_unknown_live_premium_never_creates_orderable_lots(premium):
    config = {"live_symbol_lots": {"NIFTY": 10}, "live_capital_per_trade_inr": 50_000}
    with patch("src.engine.capital_allocator.load_runtime_config", return_value=config):
        assert calculate_trade_lots("NIFTY", premium) == 0


def test_calculate_trade_lots_preserves_explicit_zero_override():
    config = {
        "live_broker_disabled": True,
        "paper_symbol_lots": {"NIFTY": 0},
        "paper_lots": 10,
    }
    with patch("src.engine.capital_allocator.load_runtime_config", return_value=config):
        assert calculate_trade_lots("NIFTY", 100.0, side="BUY", is_paper=True) == 0


def test_calculate_trade_lots_does_not_resurrect_zero_during_pyramiding():
    config = {
        "live_broker_disabled": False,
        "live_symbol_lots": {"NIFTY": 0},
    }
    with patch("src.engine.capital_allocator.load_runtime_config", return_value=config):
        assert calculate_trade_lots("NIFTY", 100.0, side="BUY", is_paper=False, pyramid_level=2) == 0


@pytest.mark.parametrize("tranche_index, expected", [(0, 10), (1, 6), (2, 4)])
def test_tfss_uses_configured_lots_as_tranche_base(tranche_index, expected):
    config = {
        "live_broker_disabled": False,
        "live_shadow_mode": False,
        "live_symbol_lots": {"NIFTY": 20},
        "paper_symbol_lots": {"NIFTY": 20},
        "paper_lots": 10,
        "live_capital_per_trade_inr": 5_000_000,
        "live_max_auto_lots": 30,
    }
    with patch("src.engine.capital_allocator.load_runtime_config", return_value=config):
        assert calculate_trade_lots(
            "NIFTY",
            20.0,
            side="SELL",
            is_paper=False,
            setup_type="TFSS",
            tranche_index=tranche_index,
            option_type="PE",
            strike=25700,
        ) == expected


@pytest.mark.parametrize("tranche_index", [0, 1, 2])
def test_tfss_configured_lots_cannot_revive_zero_risk_sizing(tranche_index):
    config = {"live_symbol_lots": {"NIFTY": 20}, "live_capital_per_trade_inr": 50_000}
    with patch("src.engine.capital_allocator.load_runtime_config", return_value=config):
        assert calculate_trade_lots(
            "NIFTY", 20.0, side="SELL", setup_type="TFSS",
            tranche_index=tranche_index, option_type="PE", strike=25_700,
        ) == 0
