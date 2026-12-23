"""Tests for stock futures universe builder."""

from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock
from src.stockfut.universe import UniverseBuilder, count_trading_sessions, Contract


def test_trading_sessions_count():
    # Tuesday 24 November is an NSE holiday.
    assert count_trading_sessions(date(2026, 11, 23), date(2026, 11, 27)) == 3
    assert count_trading_sessions(date(2026, 11, 23), date(2026, 11, 30)) == 4


def test_banned_and_event_names_excluded():
    mock_client = MagicMock()
    mock_client.list_stock_futures.return_value = [
        {"symbol": "IDEA", "tradingsymbol": "IDEA26NOVFUT", "expiry": "2026-11-26", "lot_size": 10000},
        {"symbol": "INFY", "tradingsymbol": "INFY26NOVFUT", "expiry": "2026-11-26", "lot_size": 400},
        {"symbol": "TCS", "tradingsymbol": "TCS26NOVFUT", "expiry": "2026-11-26", "lot_size": 175},
    ]

    builder = UniverseBuilder(kite_client=mock_client)
    res = builder.build_universe(
        asof=date(2026, 11, 10),
        capital=10000000.0,
        ban_list={"IDEA"},
        mwpl_dict={"INFY": 45.0, "TCS": 30.0},
        events_dict={"TCS": ["EARNINGS_2026-11-15"], "INFY": []},
    )

    symbols = [c.symbol for c in res]
    assert "IDEA" not in symbols  # in ban
    assert "TCS" not in symbols   # has event within 7 sessions
    assert "INFY" in symbols


def test_near_month_used_only_until_entry_safety_window():
    mock_client = MagicMock()
    # Contract 1: near month expiry 2026-11-26
    # Contract 2: next month expiry 2026-12-31
    mock_client.list_stock_futures.return_value = [
        {"symbol": "RELIANCE", "tradingsymbol": "RELIANCE26NOVFUT", "expiry": "2026-11-26", "lot_size": 250},
        {"symbol": "RELIANCE", "tradingsymbol": "RELIANCE26DECFUT", "expiry": "2026-12-31", "lot_size": 250},
    ]

    builder = UniverseBuilder(kite_client=mock_client)

    # Five sessions left -> use the near expiry.
    res_before = builder.build_universe(
        asof=date(2026, 11, 18),
        capital=10000000.0,
        ban_list=set(),
        mwpl_dict={},
        events_dict={},
    )
    assert len(res_before) == 1
    assert res_before[0].tradingsymbol == "RELIANCE26NOVFUT"

    for asof in (date(2026, 11, 25), date(2026, 11, 26)):
        res_expiry = builder.build_universe(
            asof=asof,
            capital=10000000.0,
            ban_list=set(),
            mwpl_dict={},
            events_dict={},
        )
        assert len(res_expiry) == 1
        assert res_expiry[0].tradingsymbol == "RELIANCE26DECFUT"


def test_unsizable_two_lots_at_2atr_excluded():
    mock_client = MagicMock()
    # Huge lot size stock: lot_size 5000, ATR = 50 -> 2 lots at 2.0x ATR = 2 * (100 * 5000) = ₹1,000,000 risk!
    # Hard cap on 1 Cr = 1 Cr * 0.75% * 1.25 = ₹93,750
    mock_client.list_stock_futures.return_value = [
        {"symbol": "HUGEVOL", "tradingsymbol": "HUGEVOL26NOVFUT", "expiry": "2026-11-26", "lot_size": 5000},
        {"symbol": "NORMAL", "tradingsymbol": "NORMAL26NOVFUT", "expiry": "2026-11-26", "lot_size": 250},
    ]

    builder = UniverseBuilder(kite_client=mock_client)
    res = builder.build_universe(
        asof=date(2026, 11, 10),
        capital=10000000.0,
        ban_list=set(),
        mwpl_dict={},
        events_dict={},
        atr_map={"HUGEVOL": 50.0, "NORMAL": 30.0},  # NORMAL risk: 2 * (60 * 250) = ₹30,000 < ₹93,750
    )
    symbols = [c.symbol for c in res]
    assert "HUGEVOL" not in symbols
    assert "NORMAL" in symbols


def test_fetch_error_excludes_everything_and_logs(monkeypatch):
    from src.fetchers import nse_eod_fetcher

    def bad_ban(**kwargs):
        raise nse_eod_fetcher.FetchError("Network down")

    monkeypatch.setattr("src.stockfut.universe.fetch_ban_list", bad_ban)

    mock_client = MagicMock()
    mock_client.list_stock_futures.return_value = [
        {"symbol": "INFY", "tradingsymbol": "INFY26NOVFUT", "expiry": "2026-11-26", "lot_size": 400},
    ]
    builder = UniverseBuilder(kite_client=mock_client)
    res = builder.build_universe(asof=date(2026, 11, 10), capital=10000000.0)
    assert res == []
    mock_client.list_stock_futures.assert_not_called()


def test_spread_gate_skipped_after_hours_and_drop_reasons_recorded():
    mock_client = MagicMock()
    mock_client.list_stock_futures.return_value = [
        {"symbol": "INFY", "tradingsymbol": "INFY26NOVFUT", "expiry": "2026-11-26", "lot_size": 400},
    ]
    quotes = {
        "INFY26NOVFUT": {"price": 1500.0, "oi": 1000000, "bid": 1495.0, "ask": 1505.0}  # ~0.67% wide spread
    }
    builder = UniverseBuilder(kite_client=mock_client)

    # During market hours (check_spread=True): wide spread drops INFY and records reason
    drops_live: dict[str, str] = {}
    res_live = builder.build_universe(
        asof=date(2026, 11, 10),
        capital=10000000.0,
        ban_list=set(),
        mwpl_dict={},
        events_dict={},
        futures_quotes_map=quotes,
        check_spread=True,
        drop_reasons=drops_live,
    )
    assert res_live == []
    assert drops_live["INFY"].startswith("WIDE_SPREAD(")

    # After hours (check_spread=False, e.g. 19:30 EOD): stale bid/ask spread does not drop INFY
    drops_eod: dict[str, str] = {}
    res_eod = builder.build_universe(
        asof=date(2026, 11, 10),
        capital=10000000.0,
        ban_list=set(),
        mwpl_dict={},
        events_dict={},
        futures_quotes_map=quotes,
        check_spread=False,
        drop_reasons=drops_eod,
    )
    assert len(res_eod) == 1
    assert res_eod[0].symbol == "INFY"
    assert "INFY" not in drops_eod


def test_expiry_day_watchlist_rolls_to_next_month_instead_of_rejecting():
    from src.stockfut.jobs import _apply_rollover_to_row, _resolve_rollover_contracts
    from src.stockfut.setups import WatchRow, open_check

    today = date(2026, 12, 29)  # Expiry day for Dec (sessions left = 0 < 1)
    mock_client = MagicMock()
    mock_client.list_stock_futures.return_value = [
        {"symbol": "SRF", "tradingsymbol": "SRF26DECFUT", "expiry": "2026-12-29", "lot_size": 200},
        {"symbol": "SRF", "tradingsymbol": "SRF27JANFUT", "expiry": "2027-01-28", "lot_size": 200},
    ]
    r_dict = {
        "id": 1, "scan_date": "2026-12-28", "scan_time": "19:30:00",
        "symbol": "SRF", "tradingsymbol": "SRF26DECFUT", "expiry": "2026-12-29",
        "side": "LONG", "bias": "BULL", "score": 92,
        "planned_entry": 2625.0, "sl": 2575.0, "t1": 2725.0, "t2": 2775.0,
        "lots": 2, "lot_size": 200, "r_multiple": 2.0, "status": "ARMED",
    }
    row = WatchRow(
        scan_date="2026-12-28", scan_time="19:30:00", symbol="SRF",
        tradingsymbol="SRF26DECFUT", expiry="2026-12-29", side="LONG", bias="BULL",
        score=92, planned_entry=2625.0, sl=2575.0, t1=2725.0, t2=2775.0,
        lots=2, lot_size=200, r_multiple=2.0,
    )
    rollover_map = _resolve_rollover_contracts([r_dict], today, 1, mock_client)
    quotes = {
        "SRF26DECFUT": {"price": 2625.0, "bid": 2624.5, "ask": 2625.5, "bid_qty": 1000, "ask_qty": 1000},
        "SRF27JANFUT": {"price": 2640.0, "bid": 2639.5, "ask": 2640.5, "bid_qty": 1000, "ask_qty": 1000},
    }
    now = datetime.now(timezone.utc)
    for quote in quotes.values():
        quote["timestamp"] = now.isoformat()
    for patch in ({"timestamp": (now - timedelta(minutes=2)).isoformat()}, {"price": float("nan")}):
        invalid_quotes = {**quotes, row.tradingsymbol: {**quotes[row.tradingsymbol], **patch}}
        assert _apply_rollover_to_row(row, rollover_map, invalid_quotes, {}, 10000000.0) == (
            row, "ROLLOVER_SPREAD_UNAVAILABLE",
        )
    rolled, skip = _apply_rollover_to_row(row, rollover_map, quotes, {}, 10000000.0)
    assert skip is None
    assert rolled.tradingsymbol == "SRF27JANFUT"
    assert rolled.expiry == "2027-01-28"
    assert rolled.planned_entry == 2640.0
    assert rolled.sl == 2590.0
    assert rolled.t1 == 2740.0

    ok, reason = open_check(rolled, quotes["SRF27JANFUT"], atr=50.0, asof=today, min_sessions_near=1)
    assert ok is True, reason
