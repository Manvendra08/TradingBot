"""Replay CPS Paper decisions with archived quotes and strictly prior scan summaries."""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from itertools import groupby
import json
from pathlib import Path
import sqlite3
from statistics import median
from typing import Any
from unittest.mock import patch

from config import holidays
from config.runtime_config import CPS_SYMBOLS
from config.settings import IST
from src.engine import conditional_premium_strangle as cps
from src.engine import event_shock, regime_detector, strategy_registry, time_guards
from src.models.schema import _MIGRATIONS


class ReplayClock(datetime):
    current: datetime

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


def _live_forbidden(*_args: Any, **_kwargs: Any) -> None:
    raise AssertionError("Paper replay reached a Live execution path")


def _snapshots(source: sqlite3.Connection, symbol: str) -> list[tuple[datetime, dict[str, Any]]]:
    rows = source.execute(
        """SELECT fetched_at, expiry, strike, option_type, ltp, delta, bid, ask, underlying_price
           FROM option_chain_snapshots WHERE symbol=?
           ORDER BY fetched_at, expiry, strike, option_type, id""", (symbol,),
    )
    result = []
    for fetched_at, records in groupby(rows, key=lambda row: row["fetched_at"]):
        stamp = datetime.fromisoformat(fetched_at)
        if stamp.tzinfo is None:
            raise ValueError(f"Snapshot timestamp is missing its timezone: {fetched_at}")
        stamp = stamp.astimezone(IST)
        contracts = list(records)
        expiries = sorted({row["expiry"] for row in contracts if row["expiry"] >= stamp.date().isoformat()})
        if not expiries:
            continue
        expiry = expiries[0]
        selected = [dict(row) for row in contracts if row["expiry"] == expiry]
        spots = {float(row["underlying_price"]) for row in selected if cps._positive(row["underlying_price"])}
        if len(spots) != 1:
            raise ValueError(f"Missing or conflicting {symbol} spot at {fetched_at}")
        if len(selected) != len({(row["option_type"], row["strike"]) for row in selected}):
            raise ValueError(f"Duplicate {symbol} option quotes at {fetched_at}")
        result.append((stamp, {"current_expiry": expiry, "current_expiry_option_rows": selected,
                               "underlying_price": spots.pop()}))
    result.sort(key=lambda item: item[0])
    return result


def _asof_regimes(
    source: sqlite3.Connection, snapshots: list[tuple[datetime, dict[str, Any]]], symbol: str,
) -> dict[datetime, str]:
    prior = sorted((
        (datetime.fromisoformat(row["fetched_at"]), tuple(row)) for row in source.execute(
            """SELECT fetched_at, verdict_label, underlying, confidence FROM scan_summaries
               WHERE symbol=? AND (is_fallback IS NULL OR is_fallback=0)""", (symbol,),
        )
    ), key=lambda item: item[0])
    result: dict[datetime, str] = {}
    with closing(sqlite3.connect(":memory:")) as history:
        history.row_factory = sqlite3.Row
        history.execute("""CREATE TABLE scan_summaries (
            fetched_at TEXT, verdict_label TEXT, underlying REAL, confidence REAL,
            symbol TEXT, is_fallback INTEGER
        )""")

        @contextmanager
        def read_history() -> Iterator[sqlite3.Connection]:
            yield history

        with patch.object(regime_detector, "get_conn", read_history):
            cursor = 0
            for stamp, _ in snapshots:
                while cursor < len(prior) and prior[cursor][0] < stamp:
                    _, (raw_at, label, spot, confidence) = prior[cursor]
                    history.execute("INSERT INTO scan_summaries VALUES (?, ?, ?, ?, ?, 0)",
                                    (raw_at, label, spot, confidence, symbol))
                    cursor += 1
                ReplayClock.current = stamp
                result[stamp] = regime_detector.detect_market_regime(symbol)
    return result


def _variant(
    snapshots: list[tuple[datetime, dict[str, Any]]], regimes: dict[datetime, str],
    pending_mode: str, rolls: bool, loss_limit: float, min_credit_fraction: float,
    symbol: str,
) -> dict[str, Any]:
    config = {
        "strategies": {"CPS": {
            "enabled": True, "symbols": {symbol: True},
            "symbol_execution_modes": {symbol: "paper"},
            "pending_mode": pending_mode, "same_expiry_rolls": rolls,
        }},
        "symbol_execution_targets": {symbol: "paper"},
        "live_broker_disabled": True, "live_shadow_mode": True, "trading_paused": True,
        "live_max_daily_loss_rupees": loss_limit,
    }
    with closing(sqlite3.connect(":memory:")) as journal:
        journal.row_factory = sqlite3.Row
        journal.execute(dict(_MIGRATIONS)["M190_create_conditional_premium_cycles"])

        @contextmanager
        def journal_conn(read_only: bool = False) -> Iterator[sqlite3.Connection]:
            if read_only:
                yield journal
            else:
                with journal:
                    yield journal

        with (
            patch.object(cps, "get_conn", journal_conn),
            patch.object(cps, "datetime", ReplayClock),
            patch.object(time_guards, "datetime", ReplayClock),
            patch.object(cps, "load_runtime_config", lambda: config),
            patch.object(strategy_registry, "load_runtime_config", lambda: config),
            patch.object(cps, "_authorized", _live_forbidden),
            patch.object(cps, "_broker", _live_forbidden),
            patch.object(cps, "MIN_NET_CREDIT_FRACTION", min_credit_fraction),
            patch.object(holidays, "is_market_holiday", return_value=False),
            patch.object(event_shock, "is_event_shock_active", return_value=(False, "")),
        ):
            arming: dict[str, dict] = {}
            peak_trigger: dict[str, dict[str, float]] = {}
            for stamp, context in snapshots:
                ReplayClock.current = stamp
                session = stamp.date().isoformat()
                prev = cps._load_cycle(session, symbol)
                if prev and prev.status == "ACTIVE" and stamp.time() < cps.LAST_ENTRY:
                    for side, limit in prev.state["armed"].items():
                        for row in context["current_expiry_option_rows"]:
                            if (row["expiry"], row["option_type"], row["strike"]) == (
                                prev.expiry, side, limit["short"],
                            ):
                                ratios = peak_trigger.setdefault(session, {})
                                ratios[side] = max(ratios.get(side, 0), cps._positive(row["bid"]) / limit["limit"])
                cps._run_cycle({**context, "market_regime": regimes[stamp]}, stamp, symbol=symbol)
                if prev is None:
                    started = cps._load_cycle(session, symbol)
                    if started:
                        arming[session] = {"at": stamp.isoformat(), "limits": started.state["armed"]}
        results = []
        for row in journal.execute("SELECT * FROM conditional_premium_cycles ORDER BY symbol, session_date"):
            state = json.loads(row["state_json"])
            session = row["session_date"]
            results.append({
                "symbol": symbol, "session": session, "expiry": row["expiry"], "status": row["status"],
                "arming": arming.get(session), "end_reason": state["reason"],
                "entry_sides": sorted({fill["order"]["contract"]["side"] for fill in state["fills"]
                                       if fill["order"]["entry"] and fill["quantity"] < 0}),
                "fills": state["fills"], "rolled": state["rolled"],
                "pending_replaced": state["moved_pending"], "open_legs_at_end": len(state["positions"]),
                "max_bid_fraction_of_limit": {side: round(ratio, 4)
                                              for side, ratio in peak_trigger.get(session, {}).items()},
                "realised_gross_rupees": round(row["realised_pnl"], 2),
            })
    return {"symbol": symbol, "pending_mode": pending_mode, "same_expiry_rolls": rolls, "sessions": results}


def _symbol_replay(
    source: sqlite3.Connection, symbol: str, args: argparse.Namespace,
) -> dict[str, Any]:
    snapshots = _snapshots(source, symbol)
    if not snapshots:
        return {"symbol": symbol, "available": False, "reason": "No usable option snapshots"}
    regimes = _asof_regimes(source, snapshots, symbol)
    gaps = [(right - left).total_seconds() / 60
            for (left, _), (right, _) in zip(snapshots, snapshots[1:]) if left.date() == right.date()]
    return {
        "symbol": symbol, "available": True,
        "snapshot_groups": len(snapshots),
        "snapshot_rows": sum(len(ctx["current_expiry_option_rows"]) for _, ctx in snapshots),
        "sessions": dict(Counter(stamp.date().isoformat() for stamp, _ in snapshots)),
        "first_timestamp_ist": snapshots[0][0].isoformat(),
        "last_timestamp_ist": snapshots[-1][0].isoformat(),
        "median_intraday_gap_minutes": round(median(gaps), 2) if gaps else None,
        "max_intraday_gap_minutes": round(max(gaps), 2) if gaps else None,
        "regime_counts": dict(Counter(regimes.values())),
        "variants": [_variant(snapshots, regimes, pending, rolls, args.loss_limit,
                              args.min_credit_fraction, symbol)
                     for pending in ("static", "dynamic") for rolls in (False, True)],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/nsebot.db"))
    parser.add_argument("--loss-limit", type=float, default=200000.0,
                        help="Daily-loss ceiling supplied to the Paper engine in rupees")
    parser.add_argument("--min-credit-fraction", type=float, default=cps.MIN_NET_CREDIT_FRACTION,
                        help="Minimum net credit as a fraction of wing width")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--symbols", nargs="+", choices=CPS_SYMBOLS, default=list(CPS_SYMBOLS))
    args = parser.parse_args()
    source_path = args.db.resolve()
    if args.output and args.output.resolve() == source_path:
        parser.error("The report output cannot replace the source database")
    if not cps._positive(args.loss_limit):
        parser.error("--loss-limit must be finite and positive")
    if not 0 < args.min_credit_fraction < 1:
        parser.error("--min-credit-fraction must be greater than zero and less than one")
    with closing(sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True)) as source:
        source.row_factory = sqlite3.Row
        per_symbol = [_symbol_replay(source, symbol, args) for symbol in args.symbols]
    result = {
        "source": str(source_path), "execution": "paper", "live_disabled": True,
        "loss_limit_rupees": args.loss_limit,
        "min_credit_fraction": args.min_credit_fraction,
        "assumptions": [
            "Decision timestamps are recorded snapshot times. No price movement is inferred between snapshots.",
            "Uses logged preceding non-fallback scan summaries for regime. Historical event-shock state is unavailable.",
            "Recorded trading sessions are treated as open on the historical clock, subject to exchange session times.",
            "Simulated short fills at the limit require the observed bid to meet it. Other fills use the observed bid or ask without depth.",
            "Reported realised P&L is gross of fees; unresolved positions are listed separately.",
        ],
        "symbols": per_symbol,
    }
    encoded = json.dumps(result, indent=2, allow_nan=False)
    if args.output:
        with args.output.open("x", encoding="utf-8") as handle:
            handle.write(encoded + "\n")
    print(encoded)


if __name__ == "__main__":
    main()
