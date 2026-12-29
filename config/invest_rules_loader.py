"""Fail-closed loader for config/invest_rules.json."""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import Any

log = logging.getLogger("invest.config")

CONFIG_PATH = Path(__file__).resolve().parent / "invest_rules.json"

DEFAULT_INVEST_RULES: dict[str, Any] = {
    "initial_capital": 10_000_000.0,
    "cash_rate_fallback_annual": 0.065,
    "veto_cooldown_days": 30,
    "tranche": {
        "equity_pct": 0.05,
        "min_amount": 250_000.0,
        "normal_max_per_week": 2,
        "accel_after_days": 90,
        "accel_below_deployed_pct": 0.50,
        "accel_exit_deployed_pct": 0.80,
        "accel_max_per_week": 3,
    },
    "regime": {
        "sma_window": 200,
        "confirm_sessions": 5,
    },
    "costs_tax": {
        "mf_stamp_duty_pct": 0.00005,
        "stock_brokerage_pct": 0.0,
        "stock_stt_pct": 0.001,
        "stock_stamp_duty_buy_pct": 0.00015,
        "stock_slippage_pct": 0.001,
        "equity_stcg_rate": 0.20,
        "equity_ltcg_rate": 0.125,
        "equity_ltcg_exemption": 125_000.0,
        "equity_ltcg_days": 365,
        "gold_ltcg_days": 730,
        "gold_ltcg_rate": 0.125,
        "income_slab_rate": 0.30,
    },
    "mf": {
        "equity_budget_on": 0.90,
        "equity_budget_off": 0.50,
        "min_fund_age_years": 3.0,
        "min_aum_cr": 1000.0,
        "min_small_cap_aum_cr": 2000.0,
        "min_manager_tenure_years": 2.0,
        "rebalance_drift_pp": 0.05,
        "drawdown_stop_pp": 0.10,
        "switch_underperform_reviews": 3,
        "switch_hurdle_pp": 0.01,
        "monthly_trade_cap": 4,
        "pullback_min_pct": 0.03,
        "pullback_max_pct": 0.10,
        "scoring_weights": {
            "consistency": 0.40,
            "downside_capture": 0.25,
            "return_6m": 0.20,
            "expense_ratio": 0.15,
        },
        "bands": {
            "LARGE_CORE": {"min": 0.20, "max": 0.60, "categories": ["LARGE_CAP", "NIFTY50_INDEX", "NEXT50_INDEX"]},
            "FLEXI_LM": {"min": 0.10, "max": 0.40, "categories": ["FLEXI_CAP", "LARGE_MID_CAP"]},
            "MID_CAP": {"min": 0.00, "max": 0.30, "categories": ["MID_CAP"]},
            "SMALL_CAP": {"min": 0.00, "max": 0.25, "categories": ["SMALL_CAP"]},
            "MOMENTUM_INDEX": {"min": 0.00, "max": 0.15, "categories": ["MOMENTUM_INDEX"]},
            "GOLD": {"min": 0.00, "max": 0.10, "categories": ["GOLD"]},
        },
    },
    "stocks": {
        "min_avg_traded_value_inr": 50_000_000.0,
        "max_promoter_pledge_pct": 25.0,
        "max_holdings": 20,
        "max_sector_weight_pct": 0.25,
        "entry_rank_max": 20,
        "exit_rank_min": 40,
        "pullback_dma20_band_pct": 0.02,
        "breakout_volume_mult": 1.5,
        "safety_stop_drawdown_pct": 0.25,
        "regime_off_equity_cap_pct": 0.50,
        "tax_deferral_window_days": 30,
        "quality": {
            "min_roce_3y_pct": 15.0,
            "max_debt_to_equity": 1.0,
            "bank_min_roa_pct": 1.0,
            "bank_max_gnpa_pct": 5.0,
            "bank_max_nnpa_pct": 2.0,
            "other_fin_min_roe_3y_pct": 15.0,
        },
    },
}

_CACHE: dict[str, Any] | None = None
_CACHE_MTIME: float = 0.0
_CACHE_PATH: str | None = None


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def validate_invest_rules(cfg: dict[str, Any]) -> list[str]:
    """Return validation error messages; empty list means valid."""
    errors: list[str] = []
    if float(cfg.get("initial_capital", 0)) <= 0:
        errors.append("initial_capital must be > 0")
    tranche = cfg.get("tranche", {})
    eq_pct = float(tranche.get("equity_pct", -1))
    if not (0 < eq_pct <= 1.0):
        errors.append("tranche.equity_pct must be in (0, 1]")
    if float(tranche.get("min_amount", -1)) < 0:
        errors.append("tranche.min_amount must be >= 0")
    if int(tranche.get("normal_max_per_week", 0)) < 1:
        errors.append("tranche.normal_max_per_week must be >= 1")
    if int(tranche.get("accel_max_per_week", 0)) < 1:
        errors.append("tranche.accel_max_per_week must be >= 1")
    regime = cfg.get("regime", {})
    if int(regime.get("confirm_sessions", 0)) < 1:
        errors.append("regime.confirm_sessions must be >= 1")
    if int(regime.get("sma_window", 0)) < 1:
        errors.append("regime.sma_window must be >= 1")
    mf = cfg.get("mf", {})
    if int(mf.get("monthly_trade_cap", 0)) < 1:
        errors.append("mf.monthly_trade_cap must be >= 1")
    if not (0 < float(mf.get("equity_budget_off", 0)) <= float(mf.get("equity_budget_on", 0)) <= 1.0):
        errors.append("mf equity budgets must satisfy 0 < off <= on <= 1")
    weights = mf.get("scoring_weights", {})
    if abs(sum(float(v) for v in weights.values()) - 1.0) > 1e-4:
        errors.append("mf.scoring_weights must sum to 1.0")
    return errors


def load_invest_rules(path: Path | str | None = None, force_reload: bool = False) -> dict[str, Any]:
    """Load and validate invest rules; fail-closed to DEFAULT_INVEST_RULES on any error."""
    global _CACHE, _CACHE_MTIME, _CACHE_PATH
    target = Path(path) if path is not None else CONFIG_PATH
    target_str = str(target)

    if not target.is_file():
        log.warning("invest_rules config missing at %s — using fail-closed defaults", target)
        return copy.deepcopy(DEFAULT_INVEST_RULES)

    try:
        mtime = target.stat().st_mtime
        if not force_reload and _CACHE is not None and _CACHE_PATH == target_str and _CACHE_MTIME == mtime:
            return copy.deepcopy(_CACHE)
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Root config must be a JSON object")
        merged = _deep_merge(DEFAULT_INVEST_RULES, raw)
        errors = validate_invest_rules(merged)
        if errors:
            log.error("Invalid invest_rules at %s (%s) — using fail-closed defaults", target, "; ".join(errors))
            return copy.deepcopy(DEFAULT_INVEST_RULES)
        _CACHE = merged
        _CACHE_MTIME = mtime
        _CACHE_PATH = target_str
        return copy.deepcopy(merged)
    except Exception as exc:
        log.error("Failed reading invest_rules at %s (%s) — using fail-closed defaults", target, exc)
        return copy.deepcopy(DEFAULT_INVEST_RULES)
