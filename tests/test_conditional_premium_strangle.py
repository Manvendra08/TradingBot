from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from config import runtime_config, symbol_classes
from config.settings import IST
from src.engine import conditional_premium_strangle as cps
from src.engine import strategy_registry, time_guards
from src.models import schema


SESSION = "2026-12-28"
EXPIRY = "2026-12-31"
OPEN = datetime(2026, 12, 28, 10, 0, tzinfo=IST)


def quote(side: str, strike: int, bid: float, ask: float, delta: float = 0) -> dict:
    return {"option_type": side, "strike": strike, "bid": bid, "ask": ask,
            "ltp": (bid + ask) / 2, "delta": delta, "expiry": EXPIRY}


def chain(ce_bid: float = 139, ce_ask: float = 141, ce_delta: float = 0.175) -> list[dict]:
    return [
        quote("CE", 80500, ce_bid, ce_ask, ce_delta), quote("CE", 81100, 38, 40),
        quote("PE", 79500, 139, 141, -0.175), quote("PE", 78900, 38, 40),
    ]


@pytest.fixture
def paper(tmp_path, monkeypatch):
    class Clock(datetime):
        current = OPEN

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    settings = {
        "strategies": {"CPS": {"enabled": True, "symbols": {"SENSEX": True}}},
        "symbol_execution_targets": {"SENSEX": "paper"},
        "live_broker_disabled": True, "live_shadow_mode": True, "trading_paused": True,
        "live_max_daily_loss_rupees": 20000,
    }
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "cps.db")
    with schema.get_conn() as conn:
        conn.execute(dict(schema._MIGRATIONS)["M190_create_conditional_premium_cycles"])
    monkeypatch.setattr(cps, "datetime", Clock)
    monkeypatch.setattr(cps, "load_runtime_config", lambda: settings)
    monkeypatch.setattr(strategy_registry, "load_runtime_config", lambda: settings)
    monkeypatch.setattr(symbol_classes, "is_market_open", lambda *_: True)
    monkeypatch.setattr(time_guards, "is_trading_allowed_now", lambda *_: (True, ""))
    monkeypatch.setattr(cps, "_broker", Mock(side_effect=AssertionError("Paper attempted to access Kite")))
    monkeypatch.setattr(cps, "_authorized", Mock(side_effect=AssertionError("Paper attempted Live authorization")))

    def scan(minute: int, rows: list[dict], spot: float = 80000, regime: str = "RANGE") -> cps.Cycle:
        Clock.current = OPEN + timedelta(minutes=minute)
        cps._run_cycle({"current_expiry": EXPIRY, "current_expiry_option_rows": rows,
                        "underlying_price": spot, "market_regime": regime}, Clock.current)
        cycle = cps._load_cycle(SESSION)
        assert cycle
        return cycle

    return settings["strategies"]["CPS"], scan


def test_defaults_and_symbol_routing(paper):
    config, _ = paper
    assert runtime_config.get_cps_settings({}) == (False, "paper", "static", False)
    assert strategy_registry.get_strategy_execution_mode("CPS", "SENSEX") == "paper"
    assert strategy_registry.get_strategy_execution_mode("CPS", "NIFTY") == "off"
    config["symbol_execution_modes"] = {"SENSEX": "broker"}
    assert strategy_registry.get_strategy_execution_mode("CPS", "SENSEX") == "off"
    with pytest.raises(ValueError, match="SENSEX only"):
        runtime_config.get_cps_settings({"strategies": {"CPS": {"symbols": {"NIFTY": True}}}})


@pytest.mark.parametrize("mode, expected_strike, expected_limit", [
    ("static", 79500, 210), ("dynamic", 79800, 180),
])
def test_pending_behaviour_after_hedged_fill(paper, mode, expected_strike, expected_limit):
    config, scan = paper
    config["pending_mode"] = mode
    armed = scan(0, chain())
    assert not armed.state["fills"]
    assert armed.state["armed"]["CE"]["limit"] == 210
    assert not scan(1, chain(209, 211)).state["fills"]
    first = scan(2, chain(220, 222))
    assert [f["order"]["quantity"] > 0 for f in first.state["fills"]] == [True, False]
    assert first.state["fills"][-1]["price"] == 210
    rows = chain(220, 222) + [quote("PE", 79800, 119, 121, -0.175), quote("PE", 79200, 36, 38)]
    rows[2] = quote("PE", 79500, 100, 102, -0.15)
    later = scan(18, rows, spot=80200)
    assert later.state["armed"]["PE"] == {"short": expected_strike, "limit": expected_limit}
    assert len(later.state["fills"]) == 2


@pytest.mark.parametrize("rolls", [False, True])
def test_roll_is_outward_and_preserves_expiry_and_realised_loss(paper, rolls):
    config, scan = paper
    config["same_expiry_rolls"] = rolls
    scan(0, chain())
    scan(2, chain(220, 222))
    rows = chain(232, 234, 0.36) + [quote("CE", 80800, 220, 222, 0.175), quote("CE", 81400, 38, 40)]
    cycle = scan(18, rows, spot=80200, regime="TRENDING_UP")
    assert cycle.expiry == EXPIRY
    assert cycle.state["rolled"] == (["CE"] if rolls else [])
    assert {p["contract"]["strike"] for p in cycle.state["positions"].values()} == (
        {80800, 81400} if rolls else {80500, 81100}
    )
    assert cycle.realised == (-26 * cps.LOT_SIZES["SENSEX"] if rolls else 0)
    if rolls:
        assert [f["order"]["quantity"] > 0 for f in cycle.state["fills"][2:]] == [True, False, True, False]


def test_disable_cancels_pending_and_still_flattens_at_cutoff(paper):
    config, scan = paper
    scan(0, chain())
    scan(1, chain(220, 222))
    config["enabled"] = False
    cycle = scan(2, chain(220, 222))
    assert not cycle.state["armed"]
    assert len(cycle.state["positions"]) == 2
    cycle = scan(310, chain(220, 222))
    assert cycle.status == "CLOSED"
    assert not cycle.state["positions"]
    assert cycle.mode == "paper"


def test_unconfirmed_broker_order_blocks_resubmission(paper):
    _, scan = paper
    cycle = scan(0, chain())
    order = cps._spread(cycle, "CE", 80500, 210)[0]
    cycle.state["queue"] = [order]
    cycle.state["intent"] = {"order": order, "tag": "CPS0001", "order_id": ""}
    cycle.save()
    broker = Mock()
    broker.orders.return_value = []
    with pytest.raises(RuntimeError, match="unresolved"):
        cps._advance(cycle, broker, OPEN, {}, allow_entry=True)
    broker.place_order.assert_not_called()
    reloaded = cps._load_cycle(SESSION)
    assert reloaded and reloaded.state["intent"]["tag"] == "CPS0001"
