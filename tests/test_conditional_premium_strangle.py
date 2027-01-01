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


def chain(ce_bid: float = 139, ce_ask: float = 141, ce_delta: float = 0.275) -> list[dict]:
    return [
        quote("CE", 80500, ce_bid, ce_ask, ce_delta), quote("CE", 81100, 28, 30),
        quote("PE", 79500, 139, 141, -0.275), quote("PE", 78900, 28, 30),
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
        "symbol_execution_targets": {symbol: "paper" for symbol in runtime_config.CPS_SYMBOLS},
        "live_broker_disabled": True, "live_shadow_mode": True, "trading_paused": True,
        "live_max_daily_loss_rupees": 200000,
    }
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "cps.db")
    with schema.get_conn() as conn:
        conn.execute(dict(schema._MIGRATIONS)["M190_create_conditional_premium_cycles"])
    monkeypatch.setattr(cps, "datetime", Clock)
    monkeypatch.setattr(cps, "load_runtime_config", lambda: settings)
    monkeypatch.setattr(strategy_registry, "load_runtime_config", lambda: settings)
    monkeypatch.setattr(symbol_classes, "is_market_open", lambda *_: True)
    monkeypatch.setattr(time_guards, "is_trading_allowed_now", lambda *_, **__: (True, ""))
    monkeypatch.setattr(cps, "_broker", Mock(side_effect=AssertionError("Paper attempted to access Kite")))
    monkeypatch.setattr(cps, "_authorized", Mock(side_effect=AssertionError("Paper attempted Live authorization")))

    def scan(
        minute: int, rows: list[dict], spot: float = 80000, regime: str = "RANGE", symbol: str = "SENSEX",
    ) -> cps.Cycle:
        Clock.current = OPEN + timedelta(minutes=minute)
        cps._run_cycle({"cps_fresh_monitor": True, "current_expiry": EXPIRY, "current_expiry_option_rows": rows,
                        "underlying_price": spot, "market_regime": regime}, Clock.current, symbol=symbol)
        cycle = cps._load_cycle(SESSION, symbol)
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
    with pytest.raises(ValueError, match="supported option symbol"):
        runtime_config.get_cps_settings({"strategies": {"CPS": {"symbols": {"STOCKFUT": True}}}})
    with pytest.raises(ValueError, match="must be boolean"):
        runtime_config.get_cps_settings({"strategies": {"CPS": {"symbols": {"NIFTY": "true"}}}})


@pytest.mark.parametrize("symbol", runtime_config.CPS_SYMBOLS)
def test_symbol_paper_fill_uses_its_own_strikes_and_lot_size(paper, symbol):
    config, scan = paper
    config["symbols"] = {symbol: True}
    step = symbol_classes.get_strike_step(symbol)
    spot = 100 * step
    width = 6 * step
    short_ce, short_pe = spot + 2 * step, spot - 2 * step
    rows = [
        quote("CE", short_ce, width * .49, width * .51, .275),
        quote("CE", short_ce + width, width * .09, width * .10),
        quote("PE", short_pe, width * .49, width * .51, -.275),
        quote("PE", short_pe - width, width * .09, width * .10),
    ]
    scan(0, rows, spot=spot, symbol=symbol)
    rows[2]["bid"] = width * .80
    rows[2]["ask"] = width * .81
    cycle = scan(2, rows, spot=spot, symbol=symbol)
    assert cycle.symbol == symbol
    assert cycle.mode == "paper"
    assert [fill["quantity"] for fill in cycle.state["fills"]] == [cps.LOT_SIZES[symbol], -cps.LOT_SIZES[symbol]]
    assert [fill["order"]["contract"]["strike"] for fill in cycle.state["fills"]] == [short_pe - width, short_pe]
    assert cps.latest_status()["cycles"][0]["symbol"] == symbol


def test_symbols_have_independent_cycles_and_live_route_is_off(paper, monkeypatch):
    config, scan = paper
    scan(0, chain())
    config["symbols"] = {"SENSEX": False, "FINNIFTY": True, "CRUDEOIL": True}
    config["symbol_execution_modes"] = {"CRUDEOIL": "broker"}
    runtime = strategy_registry.load_runtime_config()
    runtime["symbol_execution_targets"].update({"FINNIFTY": "paper", "CRUDEOIL": "both"})
    rows = [quote("CE", 80500, 139, 141, .275), quote("CE", 80800, 38, 40),
            quote("PE", 79500, 139, 141, -.275), quote("PE", 79200, 38, 40)]
    scan(0, rows, symbol="FINNIFTY")
    assert cps._load_cycle(SESSION, "SENSEX").state["armed"]["CE"]["short"] == 80500
    assert set(cps.scan_symbols(runtime)) == {"SENSEX", "FINNIFTY"}
    assert strategy_registry.get_strategy_execution_mode("CPS", "CRUDEOIL") == "off"
    cps._run_cycle({"market_regime": "RANGE"}, OPEN, symbol="CRUDEOIL")
    assert cps._load_cycle(SESSION, "CRUDEOIL") is None


def test_scheduler_dispatches_opted_in_cps_symbols_outside_watchlist(paper, monkeypatch):
    from src.engine.pipeline import get_eligible_symbols
    from src.scheduler import job_runner

    config, _ = paper
    config["symbols"] = {"FINNIFTY": True, "CRUDEOIL": True}
    runtime = strategy_registry.load_runtime_config()
    monkeypatch.setattr(runtime_config, "load_runtime_config", lambda: runtime)
    monkeypatch.setattr(job_runner, "load_runtime_config", lambda: runtime)
    dispatch = Mock()
    monkeypatch.setattr(job_runner, "run_pipeline", dispatch)

    assert job_runner._guarded_run("NSE_INDEX", force=True)
    assert "FINNIFTY" in get_eligible_symbols(dispatch.call_args.kwargs["symbols"])
    assert job_runner._guarded_run("MCX_COMMODITY", force=True)
    assert "CRUDEOIL" in get_eligible_symbols(dispatch.call_args.kwargs["symbols"])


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
    rows = chain(220, 222) + [quote("PE", 79800, 119, 121, -0.275), quote("PE", 79200, 36, 38)]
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
    rows = chain(232, 234, 0.36) + [quote("CE", 80800, 220, 222, 0.275), quote("CE", 81400, 38, 40)]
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


def test_first_entry_eligibility_and_untrusted_scan(paper):
    _, scan = paper
    rows = chain()
    cps.datetime.current = OPEN.replace(hour=9, minute=19, second=59)
    context = {"cps_fresh_monitor": True, "current_expiry": EXPIRY, "current_expiry_option_rows": rows,
               "underlying_price": 80000, "market_regime": "RANGE"}
    cps._run_cycle(context, cps.datetime.current)
    assert cps._load_cycle(SESSION) is None
    cps.datetime.current = OPEN.replace(hour=9, minute=20)
    cps._run_cycle({**context, "cps_fresh_monitor": False}, cps.datetime.current)
    assert cps._load_cycle(SESSION) is None
    cps._run_cycle(context, cps.datetime.current)
    assert cps._load_cycle(SESSION).state["armed"]


def test_credit_and_delta_checked_when_filling(paper):
    _, scan = paper
    scan(0, chain())
    rejected = chain(220, 222, .31)
    assert not scan(1, rejected).state["fills"]
    rejected = chain(220, 222)
    rejected[1] = quote("CE", 81100, 30, 31)
    assert not scan(2, rejected).state["fills"]
    assert len(scan(3, chain(220, 222)).state["fills"]) == 2


def test_first_side_profit_target_is_35_percent(paper):
    _, scan = paper
    scan(0, chain())
    cycle = scan(1, chain(220, 222))
    assert len(cycle.state["positions"]) == 2
    below = scan(2, chain(150, 151))
    assert below.status == "ACTIVE"
    closed = scan(3, chain(138, 140))
    assert closed.status == "CLOSED"
    assert not closed.state["positions"]


def test_monitor_quote_freshness_and_regime_failure(monkeypatch):
    from src.engine import cps_monitor
    now = datetime.now(IST)
    assert cps_monitor._fresh_quote({"timestamp": now}, now)
    assert not cps_monitor._fresh_quote({"timestamp": now - timedelta(seconds=61)}, now)
    monkeypatch.setattr(cps_monitor, "get_conn", Mock(side_effect=RuntimeError("unavailable")))
    assert cps_monitor._fresh_regime("SENSEX", now) == "NO_TRADE"


def test_monitor_snapshot_drops_mismatched_and_stale_quotes(monkeypatch):
    from src.engine import cps_monitor
    now = datetime.now(IST)
    expiry = (now + timedelta(days=5)).date().isoformat()
    instruments = [
        {"name": "SENSEX", "instrument_type": "CE", "expiry": expiry, "strike": 80500,
         "tradingsymbol": "GOOD", "instrument_token": 1},
        {"name": "SENSEX", "instrument_type": "PE", "expiry": expiry, "strike": 79500,
         "tradingsymbol": "WRONG", "instrument_token": 2},
        {"name": "SENSEX", "instrument_type": "CE", "expiry": expiry, "strike": 80600,
         "tradingsymbol": "STALE", "instrument_token": 3},
    ]
    def option(token, stamp):
        return {"timestamp": stamp, "last_trade_time": stamp, "instrument_token": token,
                "last_price": 100, "depth": {"buy": [{"price": 99}], "sell": [{"price": 101}]}}
    quotes = {"BSE:SENSEX": {"timestamp": now, "last_price": 80000},
              "BFO:GOOD": option(1, now), "BFO:WRONG": option(99, now),
              "BFO:STALE": option(3, now - timedelta(seconds=61))}
    kite = Mock()
    kite.quote.side_effect = lambda keys: {key: quotes[key] for key in keys}
    client = Mock(kite=kite)
    client.get_instruments.return_value = instruments
    client._greeks_calc.calculate_greeks.return_value = {"delta": .275}
    monkeypatch.setattr(cps_monitor, "get_kite_data_client", lambda: client)
    monkeypatch.setattr(cps_monitor, "_fresh_regime", lambda *_: "RANGE")
    result = cps_monitor._snapshot("SENSEX", None)
    assert result["cps_fresh_monitor"] is True
    assert [row["strike"] for row in result["current_expiry_option_rows"]] == [80500]
