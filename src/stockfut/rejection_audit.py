"""Exact-contract price evidence for rejected stock-futures watchlist entries."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
import json
import logging
import math
from sqlite3 import Connection
from time import sleep
from typing import Any

from config.holidays import get_nse_holidays
from src.fetchers.kite_fetcher import IST, KiteDataClient, get_kite_data_client
from src.models.schema import get_conn, get_read_conn
from src.stockfut.setups import WatchRow

log = logging.getLogger(__name__)
Plan = dict[str, Any]
ContractKey = tuple[str, str]
LEVELS = {"entry": "planned_entry", "sl": "sl", "t1": "t1", "t2": "t2"}


def rejection_record(
    original: dict, row: WatchRow, window: str, reason: str, quotes: dict,
    *, raw_quote: dict | None = None, entry_quote: dict | None = None,
    rollover: dict | None = None, rollover_failed: bool = False,
) -> dict:
    rejected_at = datetime.now(IST).isoformat()
    original_quote = quotes.get(original["tradingsymbol"]) or {}
    observed_quote = raw_quote if raw_quote is not None else quotes.get(row.tradingsymbol) or {}
    original_plan = dict(original)
    original_plan["instrument_token"] = original.get("instrument_token") or original_quote.get("instrument_token")
    if row.tradingsymbol == original["tradingsymbol"]:
        original_plan["instrument_token"] = original_plan["instrument_token"] or observed_quote.get("instrument_token")
        evaluated_token = original_plan["instrument_token"]
    else:
        evaluated_token = (rollover or {}).get("token") or observed_quote.get("instrument_token")
    evaluated = None if rollover_failed else {**asdict(row), "instrument_token": evaluated_token}
    return {
        "window": window,
        "rejected_at": rejected_at,
        "reason": reason,
        "track_until": max(original["expiry"], row.expiry),
        "payload": {
            "original_plan": original_plan,
            "evaluated_plan": evaluated,
            "quote": observed_quote or None,
            "entry_quote": entry_quote or None,
            "rollover": {
                "candidate": rollover,
                "original_quote": original_quote or None,
                "candidate_quote": quotes.get(rollover["tradingsymbol"]) or None,
                "applied": evaluated is not None,
            } if rollover else None,
        },
    }


def _timestamp(value: Any) -> datetime:
    stamp = datetime.fromisoformat(str(value))
    return stamp.astimezone(IST) if stamp.tzinfo else stamp.replace(tzinfo=IST)


def _bar_range(bar: dict) -> tuple[float, float]:
    low, high = float(bar["low"]), float(bar["high"])
    if not (math.isfinite(low) and math.isfinite(high) and 0 < low <= high):
        raise ValueError("Invalid Kite candle range")
    return low, high


def _touches(plan: Plan, low: float, high: float) -> list[str]:
    long = plan["side"] == "LONG"
    if not long and plan["side"] != "SHORT":
        raise ValueError("Invalid watchlist side")
    hit = []
    for level, field in LEVELS.items():
        price = float(plan[field])
        if level == "entry":
            touched = low <= price <= high
        elif (level == "sl") == long:
            touched = low <= price
        else:
            touched = high >= price
        if touched:
            hit.append(level)
    return hit


def _same_minute(touches: dict[str, str]) -> list[list[str]]:
    grouped: dict[str, list[str]] = defaultdict(list)
    for level, stamp in touches.items():
        grouped[stamp].append(level)
    return [levels for _, levels in sorted(grouped.items()) if len(levels) > 1]


def minute_evidence(plan: Plan, bars: list[dict], rejected_at: datetime) -> dict:
    """Report observed price touches and separately identify ambiguous minute intervals."""
    first: dict[str, str] = {}
    after_entry: dict[str, str] = {}
    entry_minute_touches: list[str] = []
    excluded: list[str] = []
    excluded_observed = False
    eligible_count = 0
    rejected_minute = rejected_at.replace(second=0, microsecond=0)
    for stamp, bar in sorted(((_timestamp(bar["date"]), bar) for bar in bars), key=lambda item: item[0]):
        touched = _touches(plan, *_bar_range(bar))
        if stamp < rejected_minute:
            continue
        if stamp == rejected_minute:
            excluded = touched
            excluded_observed = True
            continue
        eligible_count += 1
        observed = stamp.isoformat()
        if "entry" in touched and "entry" not in first:
            entry_minute_touches = [level for level in touched if level != "entry"]
        for level in touched:
            if level != "entry" and "entry" in first and first["entry"] < observed:
                after_entry.setdefault(level, observed)
            first.setdefault(level, observed)
    return {
        "first_observed": first,
        "same_minute": _same_minute(first),
        "after_entry_minute": after_entry,
        "entry_minute_other_touches": entry_minute_touches,
        "excluded_rejection_minute_observed": excluded_observed,
        "excluded_rejection_minute_touches": excluded,
        "eligible_minute_bars": eligible_count,
    }


def _contract(plan: Plan) -> ContractKey:
    return plan["tradingsymbol"], plan["expiry"]


def _plans(event: dict) -> list[Plan]:
    original = event["original_plan"]
    evaluated = event["evaluated_plan"]
    if evaluated is None:
        return [original]
    return [evaluated] if _contract(original) == _contract(evaluated) else [original, evaluated]


def _archive_start(expiry: date, rejected: date) -> date:
    return min(expiry.replace(day=1), rejected)


def _expected_sessions(start: date, end: date, holidays: set[date]) -> set[str]:
    days = (start + timedelta(days=offset) for offset in range((end - start).days + 1))
    return {day.isoformat() for day in days if day.weekday() < 5 and day not in holidays}


def _daily_rows(conn: Connection, key: ContractKey, start: date, end: date) -> dict[str, dict]:
    return {
        row["session_date"]: dict(row) for row in conn.execute(
            """SELECT session_date, instrument_token, low, high FROM stockfut_audit_daily
               WHERE tradingsymbol = ? AND expiry = ? AND session_date BETWEEN ? AND ?
               ORDER BY session_date""",
            (*key, start.isoformat(), end.isoformat()),
        )
    }


def _history(client: KiteDataClient, token: int, interval: str, start: date, end: date, now: datetime) -> list[dict]:
    # Kite allows three historical requests per second. Leave room between this job's requests.
    sleep(0.4)
    return client.get_historical_candles(
        token, interval=interval, from_date=datetime.combine(start, time.min, IST),
        to_date=min(now, datetime.combine(end, time(23, 59, 59), IST)), continuous=False, oi=False,
    )


def _collect_contract(
    client: KiteDataClient, key: ContractKey, token: int, events: list[dict], now: datetime, holidays: set[date],
) -> None:
    expiry = date.fromisoformat(key[1])
    end = min(expiry, now.date())
    start = min(_archive_start(expiry, event["rejected_at"].date()) for event in events)
    with get_read_conn() as conn:
        daily = _daily_rows(conn, key, start, end)
    missing = _expected_sessions(start, end, holidays) - daily.keys()
    if end == expiry and end.isoformat() not in daily:
        missing.add(end.isoformat())
    # A later pass also checks today's bar for special sessions outside the regular calendar.
    if now.hour >= 20 and now.date().isoformat() not in daily:
        missing.add(now.date().isoformat())
    if missing:
        fetch_start = date.fromisoformat(min(missing))
        new_rows = []
        for bar in _history(client, token, "day", fetch_start, end, now):
            try:
                day = _timestamp(bar["date"]).date()
                low, high = _bar_range(bar)
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if fetch_start <= day <= end:
                new_rows.append((*key, day.isoformat(), token, low, high))
        if new_rows:
            with get_conn() as conn:
                conn.executemany(
                    """INSERT INTO stockfut_audit_daily
                       (tradingsymbol, expiry, session_date, instrument_token, low, high)
                       VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""", new_rows,
                )
                daily = _daily_rows(conn, key, start, end)

    pending: dict[str, list[tuple[dict, list[str]]]] = defaultdict(list)
    with get_read_conn() as conn:
        for event in events:
            plan = event["evaluated_plan"]
            if plan is None or _contract(plan) != key:
                continue
            covered = {
                record[0] for record in conn.execute(
                    "SELECT session_date, evidence_json FROM stockfut_audit_evidence WHERE rejection_id = ?",
                    (event["id"],),
                ) if json.loads(record[1])["daily_extremes_match_minutes"]
            }
            for session, bar in daily.items():
                if session >= event["rejected_at"].date().isoformat() and session not in covered:
                    possible = _touches(plan, bar["low"], bar["high"])
                    if possible:
                        pending[session].append((event, possible))

    for session, candidates in sorted(pending.items()):
        day = date.fromisoformat(session)
        bars = []
        for bar in _history(client, token, "minute", day, day, now):
            try:
                if _timestamp(bar["date"]).date() == day:
                    _bar_range(bar)
                    bars.append(bar)
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
        if not bars:
            # An empty or failed Kite response remains eligible for the next archive pass.
            continue
        with get_conn() as conn:
            for event, possible in candidates:
                evidence = minute_evidence(event["evaluated_plan"], bars, event["rejected_at"])
                evidence["daily_possible_levels"] = possible
                evidence["daily_extremes_match_minutes"] = (
                    min(float(bar["low"]) for bar in bars) == daily[session]["low"]
                    and max(float(bar["high"]) for bar in bars) == daily[session]["high"]
                )
                conn.execute(
                    """INSERT INTO stockfut_audit_evidence VALUES (?, ?, ?)
                       ON CONFLICT(rejection_id, session_date) DO UPDATE SET evidence_json=excluded.evidence_json
                       WHERE json_extract(excluded.evidence_json, '$.daily_extremes_match_minutes')
                          OR json_extract(excluded.evidence_json, '$.eligible_minute_bars') >=
                             json_extract(stockfut_audit_evidence.evidence_json, '$.eligible_minute_bars')""",
                    (event["id"], session, json.dumps(evidence)),
                )


def archive_rejected_stockfut() -> None:
    """Archive completed sessions while Kite still lists the exact contract."""
    now = datetime.now(IST)
    holidays = get_nse_holidays()
    earliest = time(20) if now.weekday() >= 5 or now.date() in holidays else time(16, 15)
    if now.time() < earliest:
        return
    with get_read_conn() as conn:
        rows = conn.execute("SELECT * FROM stockfut_rejections WHERE track_until >= ?", (now.date().isoformat(),))
        grouped: dict[ContractKey, list[dict]] = defaultdict(list)
        for row in rows:
            event = {"id": row["id"], "rejected_at": _timestamp(row["rejected_at"]), **json.loads(row["payload_json"])}
            for key in {_contract(plan) for plan in _plans(event)}:
                if date.fromisoformat(key[1]) >= now.date():
                    grouped[key].append(event)
    if not grouped:
        return

    client = get_kite_data_client()
    kite = client.kite
    if kite is None:
        log.warning("Stock futures rejection archive needs an active Kite session")
        return
    # A fresh, successful master lookup is required. Cached tokens can be recycled.
    active = {
        (item["tradingsymbol"], str(item["expiry"])): int(item["instrument_token"])
        for item in kite.instruments("NFO") if item.get("instrument_type") == "FUT"
    }
    for key, events in grouped.items():
        token = active.get(key)
        recorded = {int(plan["instrument_token"]) for event in events for plan in _plans(event)
                    if _contract(plan) == key and plan.get("instrument_token")}
        if not token or (recorded and recorded != {token}):
            log.warning("Stock futures rejection archive could not verify %s expiring %s", *key)
            continue
        try:
            _collect_contract(client, key, token, events, now, holidays)
        except (TypeError, ValueError, KeyError, OverflowError):
            log.exception("Stock futures rejection archive failed for %s expiring %s", *key)


def rejection_history(limit: int, watchlist_id: int | None = None) -> list[dict]:
    """Return captured decisions, observed prices and explicit evidence gaps."""
    now = datetime.now(IST)
    holidays = get_nse_holidays()
    completed_through = now.date()
    cutoff = time(20) if now.weekday() >= 5 or now.date() in holidays else time(16, 15)
    if now.time() < cutoff:
        completed_through -= timedelta(days=1)
    results = []
    with get_read_conn() as conn:
        rows = conn.execute(
            """SELECT r.*, w.status AS current_watchlist_status FROM stockfut_rejections r
               LEFT JOIN stockfut_watchlist w ON w.id = r.watchlist_id
               WHERE (? IS NULL OR r.watchlist_id = ?)
               ORDER BY r.id DESC LIMIT ?""",
            (watchlist_id, watchlist_id, min(100, max(1, limit))),
        )
        for row in rows:
            event = dict(row)
            event.update(json.loads(event.pop("payload_json")))
            rejected_at = _timestamp(event["rejected_at"])
            evaluated = event["evaluated_plan"]
            event["contracts"] = []
            evidence_rows = {row[0]: json.loads(row[1]) for row in conn.execute(
                "SELECT session_date, evidence_json FROM stockfut_audit_evidence WHERE rejection_id = ?",
                (event["id"],),
            )}
            first: dict[str, str] = {}
            after_entry: dict[str, str] = {}
            entry_minute_touches: list[str] = []
            incomplete = False
            for plan in _plans(event):
                key = _contract(plan)
                expiry = date.fromisoformat(key[1])
                start, end = _archive_start(expiry, rejected_at.date()), min(expiry, completed_through)
                daily = _daily_rows(conn, key, start, end)
                expected = _expected_sessions(start, end, holidays)
                if expiry <= end:
                    expected.add(expiry.isoformat())
                event["contracts"].append({
                    "tradingsymbol": key[0], "expiry": key[1],
                    "instrument_token": plan.get("instrument_token") or next(
                        (bar["instrument_token"] for bar in daily.values()), None,
                    ),
                    "missing_daily_sessions": sorted(expected - daily.keys()),
                    "daily": list(daily.values()),
                })
                if evaluated is None or key != _contract(evaluated):
                    continue
                incomplete = any(session >= rejected_at.date().isoformat() for session in expected - daily.keys())
                for session, bar in daily.items():
                    if session < rejected_at.date().isoformat():
                        continue
                    evidence = evidence_rows.get(session)
                    if evidence is not None:
                        bar["touch_evidence"] = evidence
                        today_touches = evidence["first_observed"]
                        if "entry" in first:
                            for level, stamp in today_touches.items():
                                if level != "entry":
                                    after_entry.setdefault(level, stamp)
                        elif "entry" in today_touches:
                            after_entry.update(evidence["after_entry_minute"])
                            entry_minute_touches = evidence["entry_minute_other_touches"]
                        for level, stamp in today_touches.items():
                            first.setdefault(level, stamp)
                        bar["touch_coverage"] = (
                            "MINUTE_BARS_OBSERVED" if evidence["daily_extremes_match_minutes"] else "PARTIAL"
                        )
                        incomplete |= not evidence["daily_extremes_match_minutes"] or (
                            session == rejected_at.date().isoformat()
                            and not evidence["excluded_rejection_minute_observed"]
                        )
                    elif _touches(evaluated, bar["low"], bar["high"]):
                        bar["touch_coverage"] = "MINUTE_DATA_MISSING"
                        incomplete = True
                    else:
                        bar["touch_coverage"] = "DAILY_RANGE_EXCLUDES_LEVELS"
            event["first_observed"] = first
            event["first_observed_after_entry_minute"] = after_entry
            event["entry_minute_other_touches"] = entry_minute_touches
            event["same_minute"] = _same_minute(first)
            event["ordering_ambiguous"] = bool(
                event["same_minute"] or entry_minute_touches or _same_minute(after_entry)
                or any(evidence["excluded_rejection_minute_touches"] for evidence in evidence_rows.values())
            )
            event["coverage_incomplete"] = incomplete if evaluated is not None else None
            results.append(event)
    return results
