"""Read-only FastAPI router for the /invest dashboard (isolated invest_* tables)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from fastapi import APIRouter, HTTPException, Query

from src.models.schema import DB_PATH

router = APIRouter(prefix="/api/invest", tags=["invest"])

_VALID_BOOKS = {"STOCKS", "MF"}


def _validate_book(book: str) -> str:
    b = book.strip().upper()
    if b not in _VALID_BOOKS:
        raise HTTPException(status_code=422, detail=f"Invalid book {book!r}; expected STOCKS or MF")
    return b


@contextmanager
def _connect(db_path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    target = Path(db_path) if db_path is not None else Path(DB_PATH)
    conn = sqlite3.connect(str(target), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 15000")
    try:
        yield conn
    finally:
        conn.close()


def get_book_summary(book: str, db_path: Path | str | None = None) -> dict[str, Any]:
    b = _validate_book(book)
    try:
        with _connect(db_path) as conn:
            row = conn.execute("SELECT * FROM invest_books WHERE book = ?", (b,)).fetchone()
            curve = conn.execute(
                "SELECT * FROM invest_equity_curve WHERE book = ? ORDER BY as_of_date DESC LIMIT 1",
                (b,),
            ).fetchone()
            first_curve = conn.execute(
                "SELECT * FROM invest_equity_curve WHERE book = ? ORDER BY as_of_date ASC LIMIT 1",
                (b,),
            ).fetchone()
    except sqlite3.OperationalError:
        row = None
        curve = None
        first_curve = None

    if not row:
        return {
            "initialized": False,
            "book": b,
            "initial_cash": 10_000_000.0,
            "cash": 10_000_000.0,
            "holdings_value": 0.0,
            "equity": 10_000_000.0,
            "deployed_pct": 0.0,
            "cash_return_accrued": 0.0,
            "realized_pnl": 0.0,
            "tax_paid": 0.0,
            "mode": "normal",
            "regime_is_on": True,
            "vs_benchmark_pct": None,
        }

    cash = float(row["cash"])
    holdings_val = float(curve["holdings_value"]) if curve else 0.0
    equity = float(curve["equity"]) if curve else cash
    deployed_pct = (holdings_val / equity) if equity > 0 else 0.0
    vs_bench = None
    if curve and first_curve and first_curve["benchmark_value"] and curve["benchmark_value"]:
        b0 = float(first_curve["benchmark_value"])
        b1 = float(curve["benchmark_value"])
        init_c = float(row["initial_cash"])
        if b0 > 0 and init_c > 0:
            book_ret = (equity / init_c) - 1.0
            bench_ret = (b1 / b0) - 1.0
            vs_bench = round((book_ret - bench_ret) * 100.0, 2)

    return {
        "initialized": True,
        "book": b,
        "start_date": str(row["start_date"]),
        "initial_cash": float(row["initial_cash"]),
        "cash": round(cash, 2),
        "holdings_value": round(holdings_val, 2),
        "equity": round(equity, 2),
        "deployed_pct": round(deployed_pct * 100.0, 2),
        "cash_return_accrued": round(float(row["cash_return_accrued"]), 2),
        "realized_pnl": round(float(row["realized_pnl"]), 2),
        "tax_paid": round(float(row["tax_paid"]), 2),
        "mode": "accelerated" if int(row["in_accelerated_mode"]) else "normal",
        "regime_is_on": bool(row["regime_is_on"]),
        "vs_benchmark_pct": vs_bench,
    }


def get_book_holdings(book: str, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    b = _validate_book(book)
    try:
        with _connect(db_path) as conn:
            rows = conn.execute(
                """SELECT lot_id, instrument, category, tax_category, acquired_date,
                          qty_remaining, unit_cost, exit_load_pct, exit_load_days
                   FROM invest_lots
                   WHERE book = ? AND qty_remaining > 1e-9
                   ORDER BY instrument ASC, acquired_date ASC""",
                (b,),
            ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        {
            "lot_id": int(r["lot_id"]),
            "instrument": str(r["instrument"]),
            "category": str(r["category"]),
            "tax_category": str(r["tax_category"]),
            "acquired_date": str(r["acquired_date"]),
            "qty": round(float(r["qty_remaining"]), 4),
            "unit_cost": round(float(r["unit_cost"]), 4),
            "cost_value": round(float(r["qty_remaining"]) * float(r["unit_cost"]), 2),
            "exit_load_pct": float(r["exit_load_pct"]),
            "exit_load_days": int(r["exit_load_days"]),
        }
        for r in rows
    ]


def get_book_decisions(book: str, limit: int = 50, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    b = _validate_book(book)
    safe_limit = max(1, min(200, int(limit)))
    try:
        with _connect(db_path) as conn:
            rows = conn.execute(
                """SELECT decision_id, decision_date, decision_type, instrument, rule,
                          reason, inputs_json, llm_thesis, veto_reason, input_hash
                   FROM invest_decisions
                   WHERE book = ?
                   ORDER BY decision_id DESC
                   LIMIT ?""",
                (b, safe_limit),
            ).fetchall()
    except sqlite3.OperationalError:
        return []
    out: list[dict[str, Any]] = []
    for r in rows:
        try:
            inputs = json.loads(r["inputs_json"] or "{}")
        except Exception:
            inputs = {}
        out.append(
            {
                "decision_id": int(r["decision_id"]),
                "date": str(r["decision_date"]),
                "type": str(r["decision_type"]),
                "instrument": str(r["instrument"]),
                "rule": str(r["rule"]),
                "reason": str(r["reason"]),
                "inputs": inputs,
                "thesis": r["llm_thesis"],
                "veto_reason": r["veto_reason"],
                "input_hash": str(r["input_hash"]),
            }
        )
    return out


def get_book_equity_curve(book: str, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    b = _validate_book(book)
    try:
        with _connect(db_path) as conn:
            rows = conn.execute(
                """SELECT as_of_date, cash, holdings_value, equity, deployed_pct,
                          cash_return_cum, tax_paid_cum, benchmark_value
                   FROM invest_equity_curve
                   WHERE book = ?
                   ORDER BY as_of_date ASC""",
                (b,),
            ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        {
            "date": str(r["as_of_date"]),
            "cash": round(float(r["cash"]), 2),
            "holdings_value": round(float(r["holdings_value"]), 2),
            "equity": round(float(r["equity"]), 2),
            "deployed_pct": round(float(r["deployed_pct"]) * 100.0, 2),
            "cash_return_cum": round(float(r["cash_return_cum"]), 2),
            "tax_paid_cum": round(float(r["tax_paid_cum"]), 2),
            "benchmark_value": float(r["benchmark_value"]) if r["benchmark_value"] is not None else None,
        }
        for r in rows
    ]


@router.get("/{book}/summary")
def api_invest_summary(book: str) -> dict[str, Any]:
    return {"data": get_book_summary(book)}


@router.get("/{book}/holdings")
def api_invest_holdings(book: str) -> dict[str, Any]:
    return {"data": get_book_holdings(book)}


@router.get("/{book}/decisions")
def api_invest_decisions(book: str, limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
    return {"data": get_book_decisions(book, limit=limit)}


@router.get("/{book}/equity_curve")
def api_invest_equity_curve(book: str) -> dict[str, Any]:
    return {"data": get_book_equity_curve(book)}
