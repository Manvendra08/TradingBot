"""SQLite-backed isolated ledger, FIFO tax lots, FY tax delta accounting, and decision log."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from src.invest.core.costs_tax import (
    calc_mf_sell_exit_load,
    compute_fy_label,
    compute_tax_liability_for_fy,
    lot_holding_days,
    select_fifo_lots,
)
from src.invest.core.types import DecisionType, TaxCategory, TaxLot
from src.models.schema import DB_PATH


def compute_input_hash(inputs: dict[str, Any]) -> str:
    """Deterministic SHA-256 hash (16 hex chars) mirroring scan_snapshot.py."""
    canonical = json.dumps(inputs, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


class InvestLedger:
    """Manages isolated invest_* tables in SQLite (WAL mode)."""

    def __init__(self, db_path: Path | str | None = None, rules: dict[str, Any] | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else Path(DB_PATH)
        self.rules = rules or {}

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=60.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 60000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        try:
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(timezone.utc).isoformat()

    def ensure_book(self, book: str, start_date: date, initial_cash: float) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM invest_books WHERE book = ?", (book,)).fetchone()
            if row:
                return dict(row)
            now = self._now_iso()
            conn.execute(
                """INSERT INTO invest_books
                   (book, start_date, initial_cash, cash, cash_return_accrued, realized_pnl,
                    tax_paid, in_accelerated_mode, regime_is_on, regime_below_streak,
                    regime_above_streak, updated_at)
                   VALUES (?, ?, ?, ?, 0.0, 0.0, 0.0, 0, 1, 0, 0, ?)""",
                (book, start_date.isoformat(), float(initial_cash), float(initial_cash), now),
            )
            conn.commit()
            return dict(conn.execute("SELECT * FROM invest_books WHERE book = ?", (book,)).fetchone())

    def get_book(self, book: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM invest_books WHERE book = ?", (book,)).fetchone()
            if not row:
                raise KeyError(f"Invest book not initialized: {book}")
            return dict(row)

    def update_book_flags(
        self,
        book: str,
        *,
        in_accelerated_mode: bool | None = None,
        regime_is_on: bool | None = None,
        regime_below_streak: int | None = None,
        regime_above_streak: int | None = None,
    ) -> None:
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [self._now_iso()]
        if in_accelerated_mode is not None:
            sets.append("in_accelerated_mode = ?")
            params.append(1 if in_accelerated_mode else 0)
        if regime_is_on is not None:
            sets.append("regime_is_on = ?")
            params.append(1 if regime_is_on else 0)
        if regime_below_streak is not None:
            sets.append("regime_below_streak = ?")
            params.append(int(regime_below_streak))
        if regime_above_streak is not None:
            sets.append("regime_above_streak = ?")
            params.append(int(regime_above_streak))
        params.append(book)
        with self._connect() as conn:
            conn.execute(f"UPDATE invest_books SET {', '.join(sets)} WHERE book = ?", params)
            conn.commit()

    def get_open_lots(self, book: str, instrument: str | None = None) -> list[TaxLot]:
        with self._connect() as conn:
            if instrument is not None:
                rows = conn.execute(
                    """SELECT * FROM invest_lots
                       WHERE book = ? AND instrument = ? AND qty_remaining > 1e-9
                       ORDER BY acquired_date ASC, lot_id ASC""",
                    (book, instrument),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM invest_lots
                       WHERE book = ? AND qty_remaining > 1e-9
                       ORDER BY acquired_date ASC, lot_id ASC""",
                    (book,),
                ).fetchall()
        return [
            TaxLot(
                lot_id=int(r["lot_id"]),
                book=str(r["book"]),
                instrument=str(r["instrument"]),
                category=str(r["category"]),
                tax_category=TaxCategory(str(r["tax_category"])),
                acquired_date=date.fromisoformat(str(r["acquired_date"])),
                qty_remaining=float(r["qty_remaining"]),
                unit_cost=float(r["unit_cost"]),
                exit_load_pct=float(r["exit_load_pct"]),
                exit_load_days=int(r["exit_load_days"]),
            )
            for r in rows
        ]

    def count_tranches_in_week(self, book: str, as_of: date) -> int:
        week_start = as_of - timedelta(days=as_of.weekday())  # Monday
        week_end = week_start + timedelta(days=6)  # Sunday
        with self._connect() as conn:
            row = conn.execute(
                """SELECT COUNT(*) AS cnt FROM invest_ledger
                   WHERE book = ? AND side = 'BUY' AND trade_date >= ? AND trade_date <= ?""",
                (book, week_start.isoformat(), week_end.isoformat()),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def is_vetoed(self, book: str, instrument: str, as_of: date) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT 1 FROM invest_vetoes
                   WHERE book = ? AND instrument = ? AND expires_at >= ?
                   LIMIT 1""",
                (book, instrument, as_of.isoformat()),
            ).fetchone()
        return row is not None

    def record_veto(
        self,
        book: str,
        instrument: str,
        veto_reason: str,
        as_of: date,
        cooldown_days: int = 30,
        decision_id: int | None = None,
    ) -> None:
        expires = as_of + timedelta(days=cooldown_days)
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO invest_vetoes (book, instrument, veto_reason, vetoed_at, expires_at, decision_id)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (book, instrument, veto_reason, as_of.isoformat(), expires.isoformat(), decision_id),
            )
            conn.commit()

    def log_decision(
        self,
        book: str,
        decision_type: DecisionType | str,
        instrument: str,
        rule: str,
        reason: str,
        inputs: dict[str, Any],
        as_of: date,
        *,
        data_sources: dict[str, str] | None = None,
        llm_thesis: str | None = None,
        veto_reason: str | None = None,
    ) -> int:
        dtype = decision_type.value if isinstance(decision_type, DecisionType) else str(decision_type)
        input_hash = compute_input_hash(inputs)
        with self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO invest_decisions
                   (book, decision_date, decision_type, instrument, rule, reason,
                    inputs_json, data_sources_json, llm_thesis, veto_reason, input_hash)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    book,
                    as_of.isoformat(),
                    dtype,
                    instrument,
                    rule,
                    reason,
                    json.dumps(inputs, sort_keys=True, default=str),
                    json.dumps(data_sources or {}, sort_keys=True),
                    llm_thesis,
                    veto_reason,
                    input_hash,
                ),
            )
            conn.commit()
            return int(cur.lastrowid)

    def execute_buy(
        self,
        book: str,
        instrument: str,
        category: str,
        tax_category: TaxCategory | str,
        gross_amount: float,
        price: float,
        trade_date: date,
        decision_id: int | None,
        charges: float = 0.0,
        exit_load_pct: float = 0.0,
        exit_load_days: int = 0,
    ) -> dict[str, Any]:
        if gross_amount <= 0 or price <= 0:
            raise ValueError("gross_amount and price must be positive")
        tcat = tax_category.value if isinstance(tax_category, TaxCategory) else str(tax_category)
        qty = gross_amount / price
        total_debit = gross_amount + charges
        now = self._now_iso()

        with self._connect() as conn:
            row = conn.execute("SELECT cash FROM invest_books WHERE book = ?", (book,)).fetchone()
            if not row:
                raise KeyError(f"Invest book not initialized: {book}")
            new_cash = float(row["cash"]) - total_debit
            if new_cash < -1e-6:
                raise ValueError(f"Insufficient cash in {book}: need {total_debit:.2f}, have {row['cash']:.2f}")

            conn.execute(
                "UPDATE invest_books SET cash = ?, updated_at = ? WHERE book = ?",
                (max(0.0, new_cash), now, book),
            )
            lot_cur = conn.execute(
                """INSERT INTO invest_lots
                   (book, instrument, category, tax_category, acquired_date, qty_original,
                    qty_remaining, unit_cost, exit_load_pct, exit_load_days, decision_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    book,
                    instrument,
                    category,
                    tcat,
                    trade_date.isoformat(),
                    qty,
                    qty,
                    price,
                    float(exit_load_pct),
                    int(exit_load_days),
                    decision_id,
                ),
            )
            conn.execute(
                """INSERT INTO invest_ledger
                   (book, trade_date, instrument, side, qty, price, gross_amount,
                    charges, exit_load, tax_delta, realized_gain, decision_id)
                   VALUES (?, ?, ?, 'BUY', ?, ?, ?, ?, 0.0, 0.0, 0.0, ?)""",
                (book, trade_date.isoformat(), instrument, qty, price, gross_amount, charges, decision_id),
            )
            conn.commit()
            return {"lot_id": int(lot_cur.lastrowid), "qty": qty, "total_debit": total_debit, "cash_after": max(0.0, new_cash)}

    def execute_sell(
        self,
        book: str,
        instrument: str,
        qty: float,
        price: float,
        trade_date: date,
        decision_id: int | None,
        charges: float = 0.0,
        unlocked_only: bool = True,
    ) -> dict[str, Any]:
        if qty <= 0 or price <= 0:
            raise ValueError("qty and price must be positive")
        tax_cfg = self.rules.get("costs_tax", {})
        eq_ltcg_days = int(tax_cfg.get("equity_ltcg_days", 365))
        gold_ltcg_days = int(tax_cfg.get("gold_ltcg_days", 730))
        fy_label = compute_fy_label(trade_date)
        now = self._now_iso()

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """SELECT * FROM invest_lots
                   WHERE book = ? AND instrument = ? AND qty_remaining > 1e-9
                   ORDER BY acquired_date ASC, lot_id ASC""",
                (book, instrument),
            ).fetchall()
            open_lots = [
                TaxLot(
                    lot_id=int(r["lot_id"]),
                    book=str(r["book"]),
                    instrument=str(r["instrument"]),
                    category=str(r["category"]),
                    tax_category=TaxCategory(str(r["tax_category"])),
                    acquired_date=date.fromisoformat(str(r["acquired_date"])),
                    qty_remaining=float(r["qty_remaining"]),
                    unit_cost=float(r["unit_cost"]),
                    exit_load_pct=float(r["exit_load_pct"]),
                    exit_load_days=int(r["exit_load_days"]),
                )
                for r in rows
            ]
            selected = select_fifo_lots(open_lots, qty_needed=qty, as_of=trade_date, unlocked_only=unlocked_only)
            if not selected:
                conn.rollback()
                return {"qty_sold": 0.0, "gross_proceeds": 0.0, "exit_load": 0.0, "realized_gain": 0.0, "tax_delta": 0.0}

            qty_sold = 0.0
            exit_load_total = 0.0
            d_eq_stcg = d_eq_ltcg = d_gold_stcg = d_gold_ltcg = d_debt = 0.0

            for lot, take in selected:
                load = calc_mf_sell_exit_load(lot, take, price, trade_date)
                gain = (price - lot.unit_cost) * take - load
                held = lot_holding_days(lot, trade_date)
                if lot.tax_category == TaxCategory.EQUITY:
                    if held > eq_ltcg_days:
                        d_eq_ltcg += gain
                    else:
                        d_eq_stcg += gain
                elif lot.tax_category == TaxCategory.GOLD:
                    if held > gold_ltcg_days:
                        d_gold_ltcg += gain
                    else:
                        d_gold_stcg += gain
                else:
                    d_debt += gain
                qty_sold += take
                exit_load_total += load

            realized_gain = d_eq_stcg + d_eq_ltcg + d_gold_stcg + d_gold_ltcg + d_debt - charges
            gross_proceeds = qty_sold * price

            fy_row = conn.execute(
                "SELECT * FROM invest_fy_tax_state WHERE book = ? AND fy_label = ?",
                (book, fy_label),
            ).fetchone()
            prev_tax = float(fy_row["tax_booked"]) if fy_row else 0.0
            new_eq_stcg = (float(fy_row["eq_stcg"]) if fy_row else 0.0) + d_eq_stcg
            new_eq_ltcg = (float(fy_row["eq_ltcg"]) if fy_row else 0.0) + d_eq_ltcg
            new_gold_stcg = (float(fy_row["gold_stcg"]) if fy_row else 0.0) + d_gold_stcg
            new_gold_ltcg = (float(fy_row["gold_ltcg"]) if fy_row else 0.0) + d_gold_ltcg
            new_debt = (float(fy_row["debt_gain"]) if fy_row else 0.0) + d_debt

            new_tax = compute_tax_liability_for_fy(
                eq_stcg=new_eq_stcg,
                eq_ltcg=new_eq_ltcg,
                gold_stcg=new_gold_stcg,
                gold_ltcg=new_gold_ltcg,
                debt_gain=new_debt,
                cfg=tax_cfg,
            )
            tax_delta = round(new_tax - prev_tax, 2)

            for lot, take in selected:
                conn.execute(
                    "UPDATE invest_lots SET qty_remaining = MAX(0.0, qty_remaining - ?) WHERE lot_id = ?",
                    (take, lot.lot_id),
                )

            conn.execute(
                """INSERT INTO invest_fy_tax_state
                   (book, fy_label, eq_stcg, eq_ltcg, gold_stcg, gold_ltcg, debt_gain, tax_booked, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(book, fy_label) DO UPDATE SET
                     eq_stcg = excluded.eq_stcg,
                     eq_ltcg = excluded.eq_ltcg,
                     gold_stcg = excluded.gold_stcg,
                     gold_ltcg = excluded.gold_ltcg,
                     debt_gain = excluded.debt_gain,
                     tax_booked = excluded.tax_booked,
                     updated_at = excluded.updated_at""",
                (book, fy_label, new_eq_stcg, new_eq_ltcg, new_gold_stcg, new_gold_ltcg, new_debt, new_tax, now),
            )

            net_cash_delta = gross_proceeds - exit_load_total - charges - tax_delta
            conn.execute(
                """UPDATE invest_books
                   SET cash = cash + ?,
                       realized_pnl = realized_pnl + ?,
                       tax_paid = tax_paid + ?,
                       updated_at = ?
                   WHERE book = ?""",
                (net_cash_delta, realized_gain, tax_delta, now, book),
            )
            conn.execute(
                """INSERT INTO invest_ledger
                   (book, trade_date, instrument, side, qty, price, gross_amount,
                    charges, exit_load, tax_delta, realized_gain, decision_id)
                   VALUES (?, ?, ?, 'SELL', ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    book,
                    trade_date.isoformat(),
                    instrument,
                    qty_sold,
                    price,
                    gross_proceeds,
                    charges,
                    exit_load_total,
                    tax_delta,
                    realized_gain,
                    decision_id,
                ),
            )
            conn.commit()

        return {
            "qty_sold": qty_sold,
            "gross_proceeds": gross_proceeds,
            "exit_load": exit_load_total,
            "realized_gain": realized_gain,
            "tax_delta": tax_delta,
        }

    def accrue_daily_cash_return(self, book: str, annual_rate: float, as_of: date) -> float:
        """Credit one day of liquid-fund return on idle cash; tracked separately."""
        if annual_rate <= 0:
            return 0.0
        daily_rate = annual_rate / 365.0
        with self._connect() as conn:
            row = conn.execute("SELECT cash FROM invest_books WHERE book = ?", (book,)).fetchone()
            if not row:
                raise KeyError(f"Invest book not initialized: {book}")
            interest = round(float(row["cash"]) * daily_rate, 2)
            if interest > 0:
                conn.execute(
                    """UPDATE invest_books
                       SET cash = cash + ?, cash_return_accrued = cash_return_accrued + ?, updated_at = ?
                       WHERE book = ?""",
                    (interest, interest, as_of.isoformat(), book),
                )
                conn.commit()
            return interest

    def get_mf_streak(self, book: str, scheme_code: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT underperform_streak FROM invest_mf_streaks WHERE book = ? AND scheme_code = ?",
                (book, scheme_code),
            ).fetchone()
        return int(row["underperform_streak"]) if row else 0

    def set_mf_streak(self, book: str, scheme_code: str, streak: int) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO invest_mf_streaks (book, scheme_code, underperform_streak, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(book, scheme_code) DO UPDATE SET
                     underperform_streak = excluded.underperform_streak,
                     updated_at = excluded.updated_at""",
                (book, scheme_code, max(0, int(streak)), self._now_iso()),
            )
            conn.commit()

    def get_stock_hwm(self, book: str, symbol: str) -> float:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT high_water_mark FROM invest_stock_hwm WHERE book = ? AND symbol = ?",
                (book, symbol),
            ).fetchone()
        return float(row["high_water_mark"]) if row else 0.0

    def set_stock_hwm(self, book: str, symbol: str, price: float) -> float:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT high_water_mark FROM invest_stock_hwm WHERE book = ? AND symbol = ?",
                (book, symbol),
            ).fetchone()
            best = max(float(row["high_water_mark"]) if row else 0.0, float(price))
            conn.execute(
                """INSERT INTO invest_stock_hwm (book, symbol, high_water_mark, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(book, symbol) DO UPDATE SET
                     high_water_mark = excluded.high_water_mark,
                     updated_at = excluded.updated_at""",
                (book, symbol, best, self._now_iso()),
            )
            conn.commit()
            return best

    def record_equity_point(
        self,
        book: str,
        as_of: date,
        cash: float,
        holdings_value: float,
        cash_return_cum: float,
        tax_paid_cum: float,
        benchmark_value: float | None = None,
    ) -> None:
        equity = cash + holdings_value
        deployed_pct = (holdings_value / equity) if equity > 0 else 0.0
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO invest_equity_curve
                   (book, as_of_date, cash, holdings_value, equity, deployed_pct,
                    cash_return_cum, tax_paid_cum, benchmark_value)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(book, as_of_date) DO UPDATE SET
                     cash = excluded.cash,
                     holdings_value = excluded.holdings_value,
                     equity = excluded.equity,
                     deployed_pct = excluded.deployed_pct,
                     cash_return_cum = excluded.cash_return_cum,
                     tax_paid_cum = excluded.tax_paid_cum,
                     benchmark_value = excluded.benchmark_value""",
                (book, as_of.isoformat(), cash, holdings_value, equity, deployed_pct, cash_return_cum, tax_paid_cum, benchmark_value),
            )
            conn.commit()
