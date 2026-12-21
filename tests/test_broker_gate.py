import pytest
from src.engine.broker_gate import authorize_broker_execution, ExecutionAuthorization

def test_authorize_broker_execution_blocked_when_shadow_mode_true(monkeypatch):
    config = {
        "live_shadow_mode": True,
        "live_broker_disabled": False,
        "trading_paused": False,
        "live_enabled_broker_symbols": ["NIFTY"]
    }
    monkeypatch.setattr("config.runtime_config.load_runtime_config", lambda: config)

    auth = authorize_broker_execution("NIFTY", operation="ENTRY")
    assert isinstance(auth, ExecutionAuthorization)
    assert auth.is_authorized is False
    assert auth.is_shadow is True
    assert "shadow mode" in auth.reason.lower()

def test_authorize_broker_execution_blocked_when_trading_paused(monkeypatch):
    config = {
        "live_shadow_mode": False,
        "live_broker_disabled": False,
        "trading_paused": True,
        "live_enabled_broker_symbols": ["NIFTY"]
    }
    monkeypatch.setattr("config.runtime_config.load_runtime_config", lambda: config)

    auth = authorize_broker_execution("NIFTY", operation="ENTRY")
    assert auth.is_authorized is False
    assert "paused" in auth.reason.lower()

def test_authorize_broker_execution_exit_allowed_when_trading_paused(monkeypatch):
    """Protective EXITS must stay executable while trading is paused — they only
    close existing exposure; the pause must not trap open risk on the broker."""
    config = {
        "live_shadow_mode": False,
        "live_broker_disabled": False,
        "trading_paused": True,
        "live_enabled_broker_symbols": ["NIFTY"]
    }
    monkeypatch.setattr("config.runtime_config.load_runtime_config", lambda: config)
    monkeypatch.setattr(
        "src.engine.broker_gate._is_market_open",
        lambda sym, expiry_str=None, operation="ENTRY": True,
    )

    auth = authorize_broker_execution("NIFTY", operation="EXIT")
    assert auth.is_authorized is True
    assert auth.is_shadow is False
    assert auth.reason == "AUTHORIZED"

def test_authorize_broker_execution_blocked_when_broker_disabled(monkeypatch):
    config = {
        "live_shadow_mode": False,
        "live_broker_disabled": True,
        "trading_paused": False,
        "live_enabled_broker_symbols": ["NIFTY"]
    }
    monkeypatch.setattr("config.runtime_config.load_runtime_config", lambda: config)

    auth = authorize_broker_execution("NIFTY", operation="ENTRY")
    assert auth.is_authorized is False
    assert auth.is_shadow is False
    assert "disabled" in auth.reason.lower()

def test_authorize_broker_execution_blocked_when_broker_disabled_even_if_shadow_true(monkeypatch):
    config = {
        "live_shadow_mode": True,
        "live_broker_disabled": True,
        "trading_paused": False,
        "live_enabled_broker_symbols": ["NIFTY"]
    }
    monkeypatch.setattr("config.runtime_config.load_runtime_config", lambda: config)

    auth = authorize_broker_execution("NIFTY", operation="ENTRY")
    assert auth.is_authorized is False
    assert auth.is_shadow is False
    assert "disabled" in auth.reason.lower()

def test_authorize_broker_execution_blocked_when_symbol_not_enabled(monkeypatch):
    config = {
        "live_shadow_mode": False,
        "live_broker_disabled": False,
        "trading_paused": False,
        "live_enabled_broker_symbols": ["BANKNIFTY"]
    }
    monkeypatch.setattr("config.runtime_config.load_runtime_config", lambda: config)

    auth = authorize_broker_execution("NIFTY", operation="ENTRY")
    assert auth.is_authorized is False
    assert "nifty" in auth.reason.lower()

def test_authorize_broker_execution_exit_allowed_when_symbol_not_enabled(monkeypatch):
    """EXIT must bypass the symbol allowlist: a symbol removed from the monitor
    list may still have an open position that must be flattened."""
    config = {
        "live_shadow_mode": False,
        "live_broker_disabled": False,
        "trading_paused": False,
        "live_enabled_broker_symbols": ["BANKNIFTY"]
    }
    monkeypatch.setattr("config.runtime_config.load_runtime_config", lambda: config)
    monkeypatch.setattr(
        "src.engine.broker_gate._is_market_open",
        lambda sym, expiry_str=None, operation="ENTRY": True,
    )

    auth = authorize_broker_execution("NIFTY", operation="EXIT")
    assert auth.is_authorized is True
    assert auth.reason == "AUTHORIZED"

def test_authorize_broker_execution_blocked_when_market_closed(monkeypatch):
    config = {
        "live_shadow_mode": False,
        "live_broker_disabled": False,
        "trading_paused": False,
        "live_enabled_broker_symbols": ["NIFTY"]
    }
    monkeypatch.setattr("config.runtime_config.load_runtime_config", lambda: config)
    monkeypatch.setattr(
        "src.engine.broker_gate._is_market_open",
        lambda sym, expiry_str=None, operation="ENTRY": False,
    )

    auth = authorize_broker_execution("NIFTY", operation="ENTRY")
    assert auth.is_authorized is False
    assert "market closed" in auth.reason.lower()

@pytest.mark.parametrize(
    ('passed', 'trades', 'operation', 'stockfut', 'authorized'),
    [
        (True, 30, 'ENTRY', False, True),
        (False, 29, 'ENTRY', False, False),
        (False, 0, 'ENTRY', False, False),
        (False, 0, 'EXIT', False, True),
        (False, 0, 'ENTRY', True, True),
    ],
)
def test_authorize_broker_execution_expectancy(
    monkeypatch, passed, trades, operation, stockfut, authorized,
):
    config = {
        "live_shadow_mode": False,
        "live_broker_disabled": False,
        "trading_paused": False,
        "live_enabled_broker_symbols": ["NIFTY"]
    }
    monkeypatch.setattr("config.runtime_config.load_runtime_config", lambda: config)
    monkeypatch.setattr(
        "src.engine.broker_gate._is_market_open",
        lambda sym, expiry_str=None, operation="ENTRY": True,
    )

    monkeypatch.setattr('config.runtime_config.is_stockfut_live_enabled', lambda: True)
    monkeypatch.setattr('src.intelligence.edge_monitor.get_monitor', lambda: type(
        'HealthyMonitor', (), {'check_edge_health': lambda self, **kwargs: []},
    )())
    calls = []

    def expectancy(symbol):
        calls.append(symbol)
        return {'passed': passed, 'trades': trades, 'reason': 'replay evidence'}

    monkeypatch.setattr('src.engine.replay_backtester.verify_positive_expectancy', expectancy)
    symbol = 'RELIANCE' if stockfut else 'NIFTY'
    context = {'strategy': 'STOCKFUT'} if stockfut else None
    auth = authorize_broker_execution(symbol, operation=operation, scan_context=context)
    assert auth.is_authorized is authorized
    assert auth.is_shadow is False
    assert calls == ([symbol] if operation == 'ENTRY' and not stockfut else [])
    assert auth.reason == 'AUTHORIZED' if authorized else 'expectancy' in auth.reason.lower()
