"""Market regime confirmation state machine (Nifty 500 vs 200DMA)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class RegimeState:
    is_on: bool = True
    below_streak: int = 0
    above_streak: int = 0


def update_regime_state(
    state: RegimeState,
    close: float,
    dma200: float,
    confirm_sessions: int = 5,
) -> RegimeState:
    """Flip OFF after `confirm_sessions` consecutive closes below DMA; ON after above."""
    if close < dma200:
        below = state.below_streak + 1
        above = 0
        is_on = False if below >= confirm_sessions else state.is_on
        return RegimeState(is_on=is_on, below_streak=below, above_streak=above)
    if close > dma200:
        above = state.above_streak + 1
        below = 0
        is_on = True if above >= confirm_sessions else state.is_on
        return RegimeState(is_on=is_on, below_streak=below, above_streak=above)
    return RegimeState(is_on=state.is_on, below_streak=0, above_streak=0)


def evaluate_regime_series(
    closes: Sequence[float],
    sma_window: int = 200,
    confirm_sessions: int = 5,
) -> RegimeState:
    """Evaluate regime state sequentially across a daily close series."""
    state = RegimeState(is_on=True, below_streak=0, above_streak=0)
    if len(closes) < sma_window:
        return state
    for idx in range(sma_window - 1, len(closes)):
        window = closes[idx - sma_window + 1 : idx + 1]
        sma = sum(window) / sma_window
        state = update_regime_state(state, close=closes[idx], dma200=sma, confirm_sessions=confirm_sessions)
    return state
