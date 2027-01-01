from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from src.fetchers.kite_fetcher import KiteDataClient
from src.models import schema
from src.stockfut import rejection_audit as audit
from src.stockfut.rejection_audit import minute_evidence
from src.stockfut.setups import WatchRow


def test_excludes_rejection_minute_and_flags_same_bar_touches():
    plan = {"side": "LONG", "planned_entry": 100, "sl": 95, "t1": 105, "t2": 110}
    rejected_at = datetime.fromisoformat("2026-12-16T09:30:20+05:30")
    bars = [
        {"date": "2026-12-16T09:30:00+05:30", "low": 94, "high": 110},
        {"date": "2026-12-16T09:31:00+05:30", "low": 94, "high": 105},
        {"date": "2026-12-16T09:32:00+05:30", "low": 106, "high": 112},
    ]

    evidence = minute_evidence(plan, bars, rejected_at)

    assert evidence["excluded_rejection_minute_touches"] == ["entry", "sl", "t1", "t2"]
    assert evidence["first_observed"]["entry"] == "2026-12-16T09:31:00+05:30"
    assert evidence["first_observed"]["t2"] == "2026-12-16T09:32:00+05:30"
    assert evidence["same_minute"] == [["entry", "sl", "t1"]]


def test_short_levels_mirror_long_and_pre_rejection_bars_are_ignored():
    plan = {"side": "SHORT", "planned_entry": 100, "sl": 105, "t1": 95, "t2": 90}
    rejected_at = datetime.fromisoformat("2026-12-16T09:30:20+05:30")
    bars = [
        {"date": "2026-12-16T09:29:00+05:30", "low": 89, "high": 106},
        {"date": "2026-12-17T09:15:00+05:30", "low": 96, "high": 104},
        {"date": "2026-12-17T09:16:00+05:30", "low": 89, "high": 94},
    ]

    evidence = minute_evidence(plan, bars, rejected_at)

    assert evidence["first_observed"] == {
        "entry": "2026-12-17T09:15:00+05:30",
        "t1": "2026-12-17T09:16:00+05:30",
        "t2": "2026-12-17T09:16:00+05:30",
    }
    assert evidence["same_minute"] == [["t1", "t2"]]
    assert evidence["after_entry_minute"] == dict.fromkeys(("t1", "t2"), "2026-12-17T09:16:00+05:30")


def test_rejection_archive_separates_rollovers_and_shares_daily_price_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(schema, "DB_PATH", tmp_path / "audit.db")
    schema.init_db()
    original = WatchRow("2026-12-15", "19:30:00", "ABC", "ABC26DECFUT", "2026-12-17",
                        "LONG", "BULLISH", 70, 100, 95, 105, 110, 2, 100, 1.0)
    rolled = replace(original, tradingsymbol="ABC27JANFUT", expiry="2027-01-28",
                     planned_entry=102, sl=97, t1=107, t2=112)
    original_plan = {**asdict(original), "instrument_token": 123}
    watchlist_id = schema.insert_stockfut_watchlist(original_plan)
    assert schema.get_latest_stockfut_watchlist(original.scan_date)[0]["instrument_token"] == 123
    rollover = {"tradingsymbol": rolled.tradingsymbol, "expiry": rolled.expiry, "token": 456}
    quote_time = "2026-12-16T09:30:15+05:30"
    rejection = audit.rejection_record(original_plan, rolled, "0930", "WIDE_SPREAD", {
        rolled.tradingsymbol: {"price": 103.0, "timestamp": quote_time},
    }, rollover=rollover)
    rejection["rejected_at"] = "2026-12-16T09:30:20+05:30"
    schema.update_stockfut_watchlist_status(watchlist_id, "RETRY", "WIDE_SPREAD", rejection=rejection)
    retry = audit.rejection_record(original_plan, rolled, "1220", "MISSING_QUOTE", {}, rollover=rollover)
    retry["rejected_at"] = "2026-12-16T12:20:20+05:30"
    schema.update_stockfut_watchlist_status(watchlist_id, "EXPIRED", "WIDE_SPREAD | MISSING_QUOTE", rejection=retry)

    class ArchiveClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat("2026-12-16T16:20:00+05:30")

    monkeypatch.setattr(audit, "datetime", ArchiveClock)
    monkeypatch.setattr(audit, "get_nse_holidays", lambda: set())
    events = audit.rejection_history(20, watchlist_id)
    assert [event["reason"] for event in events] == ["MISSING_QUOTE", "WIDE_SPREAD"]
    assert events[0]["quote"] is None
    assert events[1]["quote"]["timestamp"] == quote_time
    assert events[1]["original_plan"]["planned_entry"] == 100
    assert events[1]["evaluated_plan"]["planned_entry"] == 102
    assert events[1]["evaluated_plan"]["instrument_token"] == 456

    monkeypatch.setattr(audit, "_history", lambda client, token, interval, start, end, now: [{
        "date": "2026-12-16T12:21:00+05:30", "low": 96, "high": 108,
    }])
    with schema.get_read_conn() as conn:
        archive_events = [
            {**event, "rejected_at": datetime.fromisoformat(event["rejected_at"])} for event in events
        ]
        assert conn.execute("SELECT COUNT(*) FROM stockfut_audit_daily").fetchone()[0] == 0
    client = Mock(spec=KiteDataClient)
    for _ in range(2):
        audit._collect_contract(client, (rolled.tradingsymbol, rolled.expiry), 456, archive_events,
                                ArchiveClock.now(), set())
    with schema.get_read_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM stockfut_audit_daily").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM stockfut_audit_evidence").fetchone()[0] == 2
    events = audit.rejection_history(20, watchlist_id)
    assert all(event["ordering_ambiguous"] for event in events)
    assert all(event["first_observed"]["entry"] == "2026-12-16T12:21:00+05:30" for event in events)
