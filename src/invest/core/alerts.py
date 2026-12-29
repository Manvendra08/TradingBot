"""Telegram alert formatting and dispatch for the Investments module."""

from __future__ import annotations

from src.alerts.telegram_dispatcher import send_text
from src.invest.core.types import DecisionType


def _fmt_inr(amount: float) -> str:
    abs_val = abs(amount)
    if abs_val >= 1e7:
        return f"₹{amount / 1e7:.2f} Cr"
    if abs_val >= 1e5:
        return f"₹{amount / 1e5:.2f}L"
    return f"₹{amount:,.0f}"


def format_decision_alert(
    book: str,
    decision_type: DecisionType | str,
    instrument: str,
    amount: float,
    units: float,
    price: float,
    reason: str,
    thesis: str | None,
    deployed: float,
    equity: float,
    tranche_index: int | None = None,
) -> str:
    dtype = decision_type.value if isinstance(decision_type, DecisionType) else str(decision_type)
    icon = "📈" if dtype == "BUY" else "📉" if dtype == "SELL" else "⏸️"
    unit_label = "units" if book.upper() == "MF" else "sh"
    lines = [
        f"{icon} INVEST · {book.upper()} · {dtype}",
        f"{instrument} · {_fmt_inr(amount)} · ~{units:.2f} {unit_label} @ ≈₹{price:,.2f}",
        f"Why: {reason}",
    ]
    if thesis:
        lines.append(f"Thesis: {thesis}")
    tranche_part = f" · tranche {tranche_index}" if tranche_index is not None else ""
    lines.append(f"Book: {_fmt_inr(deployed)} deployed / {_fmt_inr(equity)} equity{tranche_part}")
    return "\n".join(lines)


def send_decision_alert(text: str) -> bool:
    return bool(send_text(text))
