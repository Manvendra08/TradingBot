import pytest

from src.engine.strategy_registry import focused_entry_allowed


@pytest.mark.parametrize(
    ("strategy", "symbol", "structure", "allowed"),
    [
        ("MULTILEG", "NIFTY", "BULL_PUT_SPREAD", True),
        ("MULTILEG", "SENSEX", "IRON_CONDOR", True),
        ("MULTILEG", "BANKNIFTY", "IRON_CONDOR", False),
        ("MULTILEG", "NIFTY", "SHORT_STRANGLE", False),
        ("NG_EVENT", "NATURALGAS", None, True),
        ("NG_PARITY", "NATURALGAS", None, False),
        ("TFSS", "NIFTY", None, False),
        ("CORE", "NIFTY", None, False),
        ("STOCKFUT", "RELIANCE", None, True),
    ],
)
def test_focused_entries(strategy, symbol, structure, allowed):
    assert focused_entry_allowed(strategy, symbol, {}, structure) is allowed


def test_focus_can_be_explicitly_disabled():
    assert focused_entry_allowed("TFSS", "NIFTY", {"focused_strategy_entries": False})


def test_ng_event_live_entry_requires_dedicated_route(monkeypatch):
    from src.engine.broker_gate import authorize_broker_execution

    monkeypatch.setattr("config.runtime_config.load_runtime_config", lambda: {
        "live_broker_disabled": False, "live_shadow_mode": False, "trading_paused": False,
    })
    auth = authorize_broker_execution("NATURALGAS", "ENTRY", {"strategy": "NG_EVENT"})
    assert not auth.is_authorized
    assert "dedicated verified EIA" in auth.reason
