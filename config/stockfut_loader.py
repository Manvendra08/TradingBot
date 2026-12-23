"""Loader for stock futures configuration (config/stockfut.json).
Fails closed with safe defaults if file is missing, corrupt, or invalid.
"""

from __future__ import annotations

import copy
import json
import logging
import math
from pathlib import Path
from typing import Any, Dict

logger = logging.getLogger("stockfut.config")

CONFIG_PATH = Path(__file__).resolve().parent / "stockfut.json"
SECTORS_PATH = Path(__file__).resolve().parent / "stockfut_sectors.json"
DEFAULT_STOCKFUT_SCORING_WEIGHTS = {
    "trend": 25,
    "relative_strength": 25,
    "oi_flow": 30,
    "regime_fit": 20,
}


def load_stockfut_sectors(sectors_path: Path | str | None = None) -> Dict[str, str]:
    """Load symbol -> sector mapping for Stock Futures sector concentration limits."""
    path = Path(sectors_path) if sectors_path else SECTORS_PATH
    if not path.is_file():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        return {str(k).upper(): str(v).upper() for k, v in data.items() if k and v}
    except Exception as exc:
        logger.warning("Failed to parse stockfut sectors at %s: %s", path, exc)
        return {}

DEFAULT_STOCKFUT_CONFIG: Dict[str, Any] = {
    "capital_reference": 5000000.0,
    "risk_budget_fraction": 0.0075,
    "min_lots": 2,
    "max_lots": 2,
    "max_risk_multiplier": 1.25,
    "max_open_positions": 6,
    "max_positions_per_sector": 2,
    "max_net_directional_pct": 0.60,
    "max_gross_notional_mult": 2.0,
    "gap_stress_loss_cap_pct": 0.06,
    "margin_headroom_min_pct": 0.20,
    "daily_loss_limit_pct": 0.02,
    "weekly_loss_limit_pct": 0.04,
    "consecutive_loss_limit": 3,
    "drawdown_kill_switch_pct": 0.08,
    "min_sessions_to_expiry_near": 1,
    "expiry_squareoff_sessions": 0,
    "events_blackout_sessions": 7,
    "mwpl_max_pct": 70.0,
    "min_oi_value_cr": 50.0,
    "universe_max_spread_pct": 0.15,
    "max_spread_pct": 0.10,
    "hard_max_spread_pct": 0.20,
    "max_spread_sl_ratio": 0.10,
    "sl_atr_min": 0.55,
    "sl_atr_max": 2.0,
    "target_r_ratio": 1.4,
    "entry_max_drift_atr": 0.6,
    "midday_min_r_multiple": 1.25,
    "midday_min_sl_atr": 0.4,
    "gtt_sl_limit_buffer_atr": 0.3,
    "runner_sl_entry_buffer_atr": 0.25,
    "scoring_weights": DEFAULT_STOCKFUT_SCORING_WEIGHTS,
    "matrix_permissions": {
        "STRONG_BULL": {
            "RISK_ON": {"side": "LONG", "min_score": 65},
            "NEUTRAL": {"side": "LONG", "min_score": 70},
            "RISK_OFF": {"side": "LONG", "min_score": 90, "regime_points": 12},
        },
        "BULL": {
            "RISK_ON": {"side": "LONG", "min_score": 70},
            "NEUTRAL": {"side": "LONG", "min_score": 75},
            "RISK_OFF": {"side": "LONG", "min_score": 90, "regime_points": 12},
        },
        "NEUTRAL": {
            "RISK_ON": None,
            "NEUTRAL": None,
            "RISK_OFF": None,
        },
        "BEAR": {
            "RISK_ON": {"side": "SHORT", "min_score": 90, "regime_points": 12},
            "NEUTRAL": {"side": "SHORT", "min_score": 75},
            "RISK_OFF": {"side": "SHORT", "min_score": 70},
        },
        "STRONG_BEAR": {
            "RISK_ON": {"side": "SHORT", "min_score": 90, "regime_points": 12},
            "NEUTRAL": {"side": "SHORT", "min_score": 70},
            "RISK_OFF": {"side": "SHORT", "min_score": 65},
        },
    },
    "whitelist": [],
}


def load_stockfut_config(config_path: Path | str | None = None) -> Dict[str, Any]:
    """Load stock futures configuration with fail-closed fallback."""
    path = Path(config_path) if config_path else CONFIG_PATH
    if not path.is_file():
        logger.warning("Stockfut config file not found at %s; using safe defaults", path)
        return {**copy.deepcopy(DEFAULT_STOCKFUT_CONFIG), "capital_reference": 0.0}

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            logger.error("Stockfut config is not a JSON object; failing closed")
            return {**copy.deepcopy(DEFAULT_STOCKFUT_CONFIG), "capital_reference": 0.0}

        data.pop("stockfut_live_enabled", None)
        fraction = get_stockfut_risk_budget_fraction(data)
        if "risk_budget_pct" in data:
            data["risk_budget_fraction"] = fraction
            del data["risk_budget_pct"]
        min_lots = data.get("min_lots", DEFAULT_STOCKFUT_CONFIG["min_lots"])
        max_lots = data.setdefault("max_lots", min_lots)
        if type(min_lots) is not int or type(max_lots) is not int or not 1 <= min_lots <= max_lots:
            raise ValueError("stock futures lots must be positive integers with max_lots >= min_lots")
        weights = data.get("scoring_weights", DEFAULT_STOCKFUT_SCORING_WEIGHTS)
        if (
            not isinstance(weights, dict) or weights.keys() != DEFAULT_STOCKFUT_SCORING_WEIGHTS.keys()
            or any(type(weight) is not int or weight < 0 for weight in weights.values())
            or sum(weights.values()) != 100
        ):
            raise ValueError("scoring_weights must define four nonnegative integer weights totaling 100")

        # Merge with defaults to ensure all keys exist
        merged = copy.deepcopy(DEFAULT_STOCKFUT_CONFIG)
        merged.update(data)
        return merged
    except Exception as exc:
        logger.error("Failed to parse stockfut config at %s: %s; failing closed", path, exc)
        return {**copy.deepcopy(DEFAULT_STOCKFUT_CONFIG), "capital_reference": 0.0}


def get_stockfut_risk_budget_fraction(cfg: Dict[str, Any]) -> float:
    """Return a fraction. Convert the legacy risk_budget_pct percentage points."""
    if "risk_budget_fraction" in cfg:
        fraction = float(cfg["risk_budget_fraction"])
    else:
        fraction = float(cfg.get("risk_budget_pct", 0.75)) / 100.0
    if not 0 < fraction <= 1:
        raise ValueError("stock futures risk budget fraction must be in (0, 1]")
    return fraction


def resolve_stockfut_equity(cfg: Dict[str, Any], runtime_capital: Any) -> float:
    """Use portfolio capital as a hard ceiling on the explicit StockFut allocation."""
    try:
        capital = float(runtime_capital)
        allocation = float(cfg.get("capital_reference", capital))
    except (ValueError, TypeError, OverflowError):
        return 0.0
    if not math.isfinite(capital) or not math.isfinite(allocation) or min(capital, allocation) <= 0:
        return 0.0
    return min(capital, allocation)
