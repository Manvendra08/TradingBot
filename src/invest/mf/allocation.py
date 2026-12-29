"""Category allocation targets within bands, respecting regime equity budget."""

from __future__ import annotations

from typing import Any


def compute_category_targets(
    group_momentum_scores: dict[str, float],
    regime_on: bool,
    cfg: dict[str, Any],
) -> dict[str, float]:
    """Compute target portfolio weights for each MF category group.

    1. Rank groups by momentum score into percentile p in [0, 1] (best = 1.0).
    2. raw = band_min + p * (band_max - band_min).
    3. Equity budget E = 0.90 (ON) or 0.50 (OFF).
    4. If sum(raw) > E, shrink excess above band_min proportionally so sum == E.
    """
    bands: dict[str, dict[str, Any]] = cfg.get("bands", {})
    groups = [g for g in bands if g in group_momentum_scores]
    if not groups:
        return {}

    budget = float(cfg.get("equity_budget_on", 0.90) if regime_on else cfg.get("equity_budget_off", 0.50))
    ranked = sorted(groups, key=lambda g: group_momentum_scores[g])
    denom = max(1, len(ranked) - 1)
    percentiles = {g: (idx / denom if len(ranked) > 1 else 1.0) for idx, g in enumerate(ranked)}

    raw: dict[str, float] = {}
    mins: dict[str, float] = {}
    for g in groups:
        b_min = float(bands[g].get("min", 0.0))
        b_max = float(bands[g].get("max", 0.0))
        mins[g] = b_min
        raw[g] = b_min + percentiles[g] * (b_max - b_min)

    total_raw = sum(raw.values())
    if total_raw <= budget:
        return {g: round(v, 6) for g, v in raw.items()}

    min_sum = sum(mins.values())
    excess_total = total_raw - min_sum
    allowed_excess = max(0.0, budget - min_sum)
    if excess_total <= 1e-12:
        return {g: round(mins[g], 6) for g in groups}

    scale = allowed_excess / excess_total
    scaled = {g: round(mins[g] + (raw[g] - mins[g]) * scale, 6) for g in groups}
    residual = round(budget - sum(scaled.values()), 6)
    if residual != 0.0:
        largest = max(groups, key=lambda g: scaled[g] - mins[g])
        scaled[largest] = round(scaled[largest] + residual, 6)
    return scaled
