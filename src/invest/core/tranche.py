"""Tranche sizing, weekly pace limits, and 90-day idle acceleration rules."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any


@dataclass(frozen=True)
class TrancheState:
    as_of: date
    book_start: date
    book_equity: float
    free_cash: float
    holdings_value: float
    tranches_this_week: int
    in_accelerated_mode: bool


@dataclass(frozen=True)
class TrancheAllowance:
    allowed: bool
    amount: float
    accelerated: bool
    max_per_week: int
    deployed_pct: float
    reason: str


def evaluate_tranche_allowance(state: TrancheState, cfg: dict[str, Any]) -> TrancheAllowance:
    """Determine if a tranche may be deployed today, its INR size, and acceleration state."""
    equity_pct = float(cfg.get("equity_pct", 0.05))
    min_amount = float(cfg.get("min_amount", 250_000.0))
    normal_max = int(cfg.get("normal_max_per_week", 2))
    accel_days = int(cfg.get("accel_after_days", 90))
    accel_below = float(cfg.get("accel_below_deployed_pct", 0.50))
    accel_exit = float(cfg.get("accel_exit_deployed_pct", 0.80))
    accel_max = int(cfg.get("accel_max_per_week", 3))

    deployed_pct = (state.holdings_value / state.book_equity) if state.book_equity > 0 else 0.0
    age_days = (state.as_of - state.book_start).days

    accelerated = state.in_accelerated_mode
    if not accelerated:
        if age_days >= accel_days and deployed_pct < accel_below:
            accelerated = True
    elif deployed_pct >= accel_exit:
        accelerated = False

    max_per_week = accel_max if accelerated else normal_max
    if state.tranches_this_week >= max_per_week:
        return TrancheAllowance(False, 0.0, accelerated, max_per_week, deployed_pct, "weekly_pace_cap")

    target_size = max(0.0, state.book_equity * equity_pct)
    amount = min(state.free_cash, target_size)
    if amount < min_amount:
        return TrancheAllowance(False, 0.0, accelerated, max_per_week, deployed_pct, "below_min_tranche")

    return TrancheAllowance(True, amount, accelerated, max_per_week, deployed_pct, "ok")
