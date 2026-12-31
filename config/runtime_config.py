"""Runtime-configurable settings persisted to data/runtime_config.json."""
from __future__ import annotations

import json
from pathlib import Path

from config.settings import DATA_DIR, FETCH_INTERVAL_MINUTES

RUNTIME_CONFIG_PATH = DATA_DIR / "runtime_config.json"
ALLOWED_SCAN_FREQUENCIES = [5, 10, 15, 30, 60, 180, 1440]
MIN_SCAN_FREQUENCY = ALLOWED_SCAN_FREQUENCIES[0]
MAX_SCAN_FREQUENCY = ALLOWED_SCAN_FREQUENCIES[-1]
CPS_SYMBOLS = ("NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY", "NATURALGAS", "CRUDEOIL")

# Symbols shown in broker/paper lot controls (Settings → Cockpit)
TRADE_CONTROL_SYMBOLS = [
    "NIFTY",
    "BANKNIFTY",
    "FINNIFTY",
    "MIDCPNIFTY",
    "SENSEX",
    "NATURALGAS",
    "CRUDEOIL",
    "STOCKFUT",
]


VALID_SYMBOL_EXECUTION_TARGETS = ("both", "paper", "broker", "off")


def default_symbol_lots(default_lot: int = 1) -> dict[str, int]:
    return {sym: (2 if sym == "STOCKFUT" else default_lot) for sym in TRADE_CONTROL_SYMBOLS}


def _clamp_minutes(value: int) -> int:
    v = int(value)
    if v in ALLOWED_SCAN_FREQUENCIES:
        return v
    # fallback to nearest allowed value
    return min(ALLOWED_SCAN_FREQUENCIES, key=lambda x: abs(x - v))


import os
import tempfile

_CACHED_CONFIG: dict | None = None
_CACHED_MTIME: float = 0.0
_CACHED_PATH: str | None = None


def get_fail_closed_defaults(default_freq: int = 15) -> dict:
    """Return strict fail-closed defaults for maximum safety when config is missing or corrupted."""
    return {
        "scan_frequency_minutes": default_freq,
        "scan_frequency_nse": default_freq,
        "scan_frequency_mcx": default_freq,
        "live_shadow_mode": True,  # FORCE SHADOW MODE
        "total_capital": 125000.0,
        "capital_cap_pct": 0.03,
        "live_capital_per_trade_inr": 20000,
        "live_max_concurrent_positions": 2,
        "live_max_daily_loss_rupees": 200000,
        "live_symbol_lots": default_symbol_lots(1),
        "paper_symbol_lots": default_symbol_lots(10),
        "paper_lots": 10,
        "live_enabled_broker_symbols": [],  # BLOCK ALL SYMBOLS
        "paper_enabled_symbols": [],  # BLOCK ALL SYMBOLS
        "symbol_execution_targets": {},
        "oi_spike_threshold_pct": 10.0,
        "price_spike_threshold_pct": 2.0,
        "dashboard_auth_enabled": True,
        "live_ai_decision_mode": "advisory",  # ADVISORY ONLY
        "live_ai_min_confidence_boost": 80,
        "live_ai_min_confidence_veto": 85,
        "live_ai_exit_advisor_enabled": False,  # DISABLE AI EXIT ADVISOR
        "emp_boost_min_trades": 20,
        "emp_boost_min_winrate": 0.60,
        "ml_predictor_mode": "shadow",
        "derive_min_confidence": False,
        "llm_enrichment_async": False,
        "llm_enrich_timeout_s": 120,
        "autopsy_enabled": True,
        "autopsy_time_ist": "23:45",
        "manage_direct_kite_positions": True,
        "direct_kite_standalone_exit_trade_ids": [],
        "direct_kite_books_live_enabled": False,
        "direct_kite_initialization_mode": "fixed_pct",
        "direct_kite_default_sl_pct": 75.0,
        "direct_kite_default_tgt_pct": 60.0,
        "live_broker_disabled": True,  # FORCE BROKER DISABLED
        "trading_paused": True,  # FORCE TRADING PAUSED
        "enable_tfss_trade_blocked_rules": True,
        "enable_tfss_tranche_scaling": True,
        "enable_ng_parity_trades": False,  # BLOCK NG PARITY
        "focused_strategy_entries": True,  # STRICT FOCUS ON CORRUPT/MISSING CONFIG
        "enforce_expectancy_gate": True,  # FAIL-CLOSED: require strategy-matched OOS evidence
        "stockfut_live_enabled": False,  # STOCK FUTURES LIVE TRADING
        "stockfut_paper_enabled": True,  # STOCK FUTURES PAPER TRADING
        "invest_stocks_enabled": False,  # INVESTMENTS MODULE - STOCKS BOOK (DISABLED BY DEFAULT)
        "invest_mf_enabled": False,      # INVESTMENTS MODULE - MF BOOK (DISABLED BY DEFAULT)
        "sentinel_report_mode": "anomalies",
        "telegram_scan_alert_mode": "all_scans",
        "ops_agent_mode": "observe",
        "tiered_gates_enabled": True,
        "typesafe_conviction_floor": 0.30,
        "typesafe_event_shock_enabled": True,
        "typesafe_thesis_verification_enabled": True,
    }


def validate_config_dict(config: dict) -> None:
    """Validate runtime config types and enum values before saving."""
    if not isinstance(config, dict):
        raise TypeError("Runtime config must be a dict")
    if "live_ai_decision_mode" in config:
        if config["live_ai_decision_mode"] not in {"advisory", "boost_only", "full"}:
            raise ValueError(f"Invalid live_ai_decision_mode: {config['live_ai_decision_mode']}")
    if "telegram_scan_alert_mode" in config:
        if config["telegram_scan_alert_mode"] not in {"all_scans", "trades_only"}:
            raise ValueError(f"Invalid telegram_scan_alert_mode: {config['telegram_scan_alert_mode']}")
    if "total_capital" in config:
        try:
            if float(config["total_capital"]) <= 0:
                raise ValueError
        except (ValueError, TypeError):
            raise ValueError(f"Config field 'total_capital' must be a positive number, got {config.get('total_capital')}")
    if "capital_cap_pct" in config:
        try:
            if float(config["capital_cap_pct"]) <= 0:
                raise ValueError
        except (ValueError, TypeError):
            raise ValueError(f"Config field 'capital_cap_pct' must be a positive number, got {config.get('capital_cap_pct')}")
    for bool_key in ("live_shadow_mode", "live_broker_disabled", "trading_paused", "live_ai_exit_advisor_enabled", "gemini_spark_feed_enabled", "stockfut_live_enabled", "stockfut_paper_enabled", "direct_kite_books_live_enabled", "focused_strategy_entries", "enforce_expectancy_gate"):
        if bool_key in config and not isinstance(config[bool_key], bool):
            raise TypeError(f"Config field '{bool_key}' must be a boolean, got {type(config[bool_key]).__name__}")
    for list_key in ("live_enabled_broker_symbols", "paper_enabled_symbols"):
        if list_key in config and not isinstance(config[list_key], (list, tuple)):
            raise TypeError(f"Config field '{list_key}' must be a list, got {type(config[list_key]).__name__}")
    if "direct_kite_standalone_exit_trade_ids" in config:
        ids = config["direct_kite_standalone_exit_trade_ids"]
        if not isinstance(ids, list) or any(type(trade_id) is not int or trade_id <= 0 for trade_id in ids):
            raise ValueError("direct_kite_standalone_exit_trade_ids must be a list of positive trade IDs")
    strategies = config.get("strategies")
    if isinstance(strategies, dict) and "CPS" in strategies:
        get_cps_settings(config)
    if "symbol_execution_targets" in config:
        targets = config["symbol_execution_targets"]
        if not isinstance(targets, dict):
            raise TypeError(f"Config field 'symbol_execution_targets' must be a dict, got {type(targets).__name__}")
        for sym, mode in targets.items():
            if str(mode).lower().strip() not in VALID_SYMBOL_EXECUTION_TARGETS:
                raise ValueError(f"Invalid symbol_execution_targets[{sym!r}]: {mode!r}")


def get_cps_settings(config: dict, symbol: str = "SENSEX") -> tuple[bool, str, str, bool]:
    """Validate CPS settings and return the requested symbol's activation and route."""
    strategies = config.get("strategies")
    raw = strategies.get("CPS", {}) if isinstance(strategies, dict) else {}
    if not isinstance(raw, dict):
        raise ValueError("CPS settings must be an object")
    symbols = raw.get("symbols", {})
    routes = raw.get("symbol_execution_modes", {})
    if not isinstance(symbols, dict) or not isinstance(routes, dict):
        raise ValueError("CPS symbols and routes must be objects")
    if (symbols.keys() | routes.keys()) - set(CPS_SYMBOLS):
        raise ValueError("CPS settings require a supported option symbol")
    enabled = raw.get("enabled", False)
    rolls = raw.get("same_expiry_rolls", False)
    if any(type(flag) is not bool for flag in (enabled, rolls, *symbols.values())):
        raise ValueError("CPS enable, symbol and roll settings must be boolean")
    pending = raw.get("pending_mode", "static")
    if any(route not in ("paper", "broker") for route in routes.values()) or pending not in ("static", "dynamic"):
        raise ValueError("CPS requires Paper or Live and Static or Dynamic")
    active = symbol in CPS_SYMBOLS and symbols.get(symbol, symbol == "SENSEX")
    route = routes.get(symbol, "paper")
    return enabled and active, route, pending, rolls


def load_runtime_config() -> dict:
    global _CACHED_CONFIG, _CACHED_MTIME, _CACHED_PATH

    default_freq = _clamp_minutes(int(FETCH_INTERVAL_MINUTES))
    defaults = {
        "scan_frequency_minutes": default_freq,
        "scan_frequency_nse": default_freq,
        "scan_frequency_mcx": default_freq,
        "live_shadow_mode": True,
        "total_capital": 125000.0,
        "capital_cap_pct": 0.03,
        "live_capital_per_trade_inr": 20000,
        "live_max_concurrent_positions": 2,
        "live_max_daily_loss_rupees": 200000,
        "live_symbol_lots": default_symbol_lots(1),
        "paper_symbol_lots": default_symbol_lots(10),
        "paper_lots": 10,  # Global fallback when paper_symbol_lots has no entry
        "live_enabled_broker_symbols": ["NIFTY", "BANKNIFTY", "NATURALGAS", "CRUDEOIL"],
        "paper_enabled_symbols": ["NIFTY", "BANKNIFTY", "NATURALGAS", "CRUDEOIL"],
        "symbol_execution_targets": {},
        "oi_spike_threshold_pct": 10.0,
        "price_spike_threshold_pct": 2.0,
        "dashboard_auth_enabled": True,
        "live_ai_decision_mode": "advisory",
        "live_ai_min_confidence_boost": 80,
        "live_ai_min_confidence_veto": 85,
        "live_ai_exit_advisor_enabled": False,
        "emp_boost_min_trades": 20,
        "emp_boost_min_winrate": 0.60,
        "ml_predictor_mode": "shadow",
        "derive_min_confidence": False,  # v3.1: data-driven MIN_PAPER_CONFIDENCE (gated, needs 50+ trades)
        "llm_enrichment_async": False,
        "llm_enrich_timeout_s": 120,
        "autopsy_enabled": True,
        "autopsy_time_ist": "23:45",
        "manage_direct_kite_positions": True,
        "direct_kite_standalone_exit_trade_ids": [],
        "direct_kite_books_live_enabled": False,
        "direct_kite_initialization_mode": "fixed_pct",
        "direct_kite_default_sl_pct": 75.0,
        "direct_kite_default_tgt_pct": 60.0,
        "live_broker_disabled": True,  # Completely block all broker order placement (fail-closed)
        "trading_paused": True,  # OPS Agent safety switch — one-way (human-only unpause, fail-closed)
        "enable_tfss_trade_blocked_rules": True,
        "enable_tfss_tranche_scaling": True,
        "enable_ng_parity_trades": True,  # Natural Gas Fair Value Parity arbitrage
        "focused_strategy_entries": False,  # Defer to Per-Symbol Strategy & Execution Target matrix unless enabled
        "enforce_expectancy_gate": True,  # Require strategy-matched OOS evidence for live non-StockFut entries
        "gemini_spark_feed_enabled": True,  # Independent Gemini Spark trade feed via Google Sheets
        "gemini_spark_sheet_id": "19OiN3QrC75S5TRccF0QdzoC5SX1XGshzlJ2hPyIkW7I",
        "gemini_spark_poll_interval_sec": 20,
        "sentinel_report_mode": "anomalies",  # "anomalies" = only when rules fire; "full" = every scan
        "telegram_scan_alert_mode": "all_scans",  # "all_scans" | "trades_only"
        "ops_agent_mode": "observe",  # "observe" = safe notify-only; "normal" = full protective actions
        "tiered_gates_enabled": True,
        "typesafe_conviction_floor": 0.30,
        "typesafe_event_shock_enabled": True,
        "typesafe_thesis_verification_enabled": True,
    }

    if not RUNTIME_CONFIG_PATH.exists():
        import logging
        logging.getLogger(__name__).warning("Runtime config %s not found; returning fail-closed defaults.", RUNTIME_CONFIG_PATH)
        _CACHED_CONFIG = None
        _CACHED_PATH = None
        return get_fail_closed_defaults(default_freq)

    try:
        current_path_str = str(RUNTIME_CONFIG_PATH)
        current_mtime = os.path.getmtime(RUNTIME_CONFIG_PATH)
        if _CACHED_CONFIG is not None and current_mtime == _CACHED_MTIME and _CACHED_PATH == current_path_str:
            return json.loads(json.dumps(_CACHED_CONFIG))

        data = json.loads(RUNTIME_CONFIG_PATH.read_text(encoding="utf-8"))
        # Fail-closed load validation: a hand-edited or truncated file must
        # never poison gate invariants (e.g. live_shadow_mode="yes" string
        # passing silently). Invalid values route to fail-closed defaults.
        if not isinstance(data, dict):
            raise TypeError("Runtime config file must contain a JSON object")
        validate_config_dict(data)
        # Older files may still contain the retired, unenforced utilization setting.
        data.pop("live_max_capital_utilisation_pct", None)
        defaults.update(data)
        # Merge nested symbol-lot maps so new symbols (e.g. SENSEX) get defaults.
        for lots_key in ("live_symbol_lots", "paper_symbol_lots"):
            saved_lots = data.get(lots_key)
            if isinstance(saved_lots, dict):
                merged = default_symbol_lots(1 if lots_key == "live_symbol_lots" else 10)
                merged.update(saved_lots)
                defaults[lots_key] = merged
        defaults["scan_frequency_minutes"] = _clamp_minutes(defaults.get("scan_frequency_minutes", default_freq))
        defaults["scan_frequency_nse"] = _clamp_minutes(defaults.get("scan_frequency_nse", defaults["scan_frequency_minutes"]))
        defaults["scan_frequency_mcx"] = _clamp_minutes(defaults.get("scan_frequency_mcx", defaults["scan_frequency_minutes"]))

        _CACHED_CONFIG = defaults
        _CACHED_MTIME = current_mtime
        _CACHED_PATH = current_path_str
        return json.loads(json.dumps(defaults))
    except Exception as exc:
        import logging
        logging.getLogger(__name__).error("Failed to load or parse %s, returning fail-closed defaults: %s", RUNTIME_CONFIG_PATH, exc)
        return get_fail_closed_defaults(default_freq)


import threading

_CONFIG_LOCK = threading.Lock()


def save_runtime_config(config: dict) -> None:
    global _CACHED_CONFIG, _CACHED_MTIME, _CACHED_PATH
    validate_config_dict(config)

    with _CONFIG_LOCK:
        if "scan_frequency_minutes" in config:
            config["scan_frequency_minutes"] = _clamp_minutes(config["scan_frequency_minutes"])
        if "scan_frequency_nse" in config:
            config["scan_frequency_nse"] = _clamp_minutes(config["scan_frequency_nse"])
        if "scan_frequency_mcx" in config:
            config["scan_frequency_mcx"] = _clamp_minutes(config["scan_frequency_mcx"])
            
        RUNTIME_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)

        # Atomic file write using thread/PID unique temporary file replacement
        persisted = dict(config)
        persisted.pop("live_max_capital_utilisation_pct", None)
        content = json.dumps(persisted, indent=2)
        tmp_path = RUNTIME_CONFIG_PATH.with_suffix(f".{os.getpid()}_{threading.get_ident()}.tmp")
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, RUNTIME_CONFIG_PATH)

        _CACHED_CONFIG = json.loads(content)
        _CACHED_PATH = str(RUNTIME_CONFIG_PATH)
        try:
            _CACHED_MTIME = os.path.getmtime(RUNTIME_CONFIG_PATH)
        except Exception:
            _CACHED_MTIME = 0.0


def update_runtime_config(updates: dict) -> dict:
    """Update runtime config with partial updates and persist atomically."""
    if not isinstance(updates, dict):
        raise TypeError("Updates must be a dict")
    config = load_runtime_config()
    config.update(updates)
    config.pop("live_max_capital_utilisation_pct", None)
    save_runtime_config(config)
    return config


def get_scan_frequency_minutes() -> int:
    return load_runtime_config().get("scan_frequency_minutes", 15)


def get_scan_frequency_nse() -> int:
    cfg = load_runtime_config()
    return cfg.get("scan_frequency_nse", cfg.get("scan_frequency_minutes", 15))


def get_scan_frequency_mcx() -> int:
    cfg = load_runtime_config()
    return cfg.get("scan_frequency_mcx", cfg.get("scan_frequency_minutes", 15))


def set_scan_frequency_minutes(minutes: int) -> int:
    val = _clamp_minutes(minutes)
    config = load_runtime_config()
    config["scan_frequency_minutes"] = val
    config["scan_frequency_nse"] = val
    config["scan_frequency_mcx"] = val
    save_runtime_config(config)
    return val


def set_scan_frequency_nse(minutes: int) -> int:
    val = _clamp_minutes(minutes)
    config = load_runtime_config()
    config["scan_frequency_nse"] = val
    save_runtime_config(config)
    return val


def set_scan_frequency_mcx(minutes: int) -> int:
    val = _clamp_minutes(minutes)
    config = load_runtime_config()
    config["scan_frequency_mcx"] = val
    save_runtime_config(config)
    return val


def is_broker_trade_enabled() -> bool:
    """Check whether live broker trade (order placement & broker sync) is enabled.

    Returns False if:
    - live_shadow_mode is True (shadow/paper mode — broker activities disabled)
    - live_broker_disabled is True
    - trading_paused is True
    """
    cfg = load_runtime_config()
    if cfg.get("live_shadow_mode", True):
        return False
    if cfg.get("live_broker_disabled", True):
        return False
    if cfg.get("trading_paused", True):
        return False
    return True


def get_symbol_execution_target(symbol: str, config: dict | None = None) -> str:
    """Return execution target for a symbol: 'both', 'paper', 'broker', or 'off'."""
    cfg = config if isinstance(config, dict) else load_runtime_config()
    base = str(symbol or "").upper().strip().split()[0]
    targets = cfg.get("symbol_execution_targets")
    if isinstance(targets, dict) and base in targets:
        mode = str(targets[base] or "both").lower().strip()
        if mode in ("broker", "shadow", "live", "broker_shadow"):
            return "broker"
        if mode in ("paper", "off", "both"):
            return mode
        return "both"

    # Backward-compatible derivation from live_enabled_broker_symbols & paper_enabled_symbols
    has_live_list = "live_enabled_broker_symbols" in cfg
    has_paper_list = "paper_enabled_symbols" in cfg
    if not has_live_list and not has_paper_list:
        return "both"
    in_live = base in set(cfg.get("live_enabled_broker_symbols") or [])
    in_paper = base in set(cfg.get("paper_enabled_symbols") or [])
    if in_live and in_paper:
        return "both"
    if in_live:
        return "broker"
    if in_paper:
        return "paper"
    return "off"


def is_stockfut_live_enabled() -> bool:
    """Check whether stock futures live broker execution is enabled."""
    cfg = load_runtime_config()
    if cfg.get("live_broker_disabled", True) or cfg.get("trading_paused", True):
        return False
    if cfg.get("stockfut_live_enabled") is False:
        return False
    strat_sf = (cfg.get("strategies") or {}).get("STOCKFUT", {})
    if strat_sf.get("enabled") is False:
        return False
    exec_mode = str(strat_sf.get("execution_mode") or "both").lower().strip()
    if exec_mode == "paper":
        return False
    if "stockfut_live_enabled" in cfg and bool(cfg.get("stockfut_live_enabled")):
        explicit_target = (cfg.get("symbol_execution_targets") or {}).get("STOCKFUT")
        if explicit_target is not None and str(explicit_target).lower().strip() in ("paper", "off"):
            return False
        return True
    if get_symbol_execution_target("STOCKFUT", cfg) not in ("both", "broker"):
        return False
    return "STOCKFUT" in cfg.get("live_enabled_broker_symbols", [])


def is_stockfut_paper_enabled() -> bool:
    """Check whether stock futures paper execution is enabled."""
    cfg = load_runtime_config()
    strat_sf = (cfg.get("strategies") or {}).get("STOCKFUT", {})
    if strat_sf.get("enabled") is False:
        return False
    exec_mode = str(strat_sf.get("execution_mode") or "both").lower().strip()
    if exec_mode in ("broker", "shadow", "live", "broker_shadow"):
        return False
    if get_symbol_execution_target("STOCKFUT", cfg) not in ("both", "paper"):
        return False
    if "STOCKFUT" in cfg.get("paper_enabled_symbols", []):
        return True
    return bool(cfg.get("stockfut_paper_enabled", True))


def is_gemini_spark_feed_enabled() -> bool:
    return bool(load_runtime_config().get("gemini_spark_feed_enabled", True))


def get_gemini_spark_sheet_id(symbol: str = "NATURALGAS") -> str:
    cfg = load_runtime_config()
    sheet_ids = cfg.get("gemini_spark_sheet_ids")
    base_sym = str(symbol or "").upper().split()[0]
    if isinstance(sheet_ids, dict) and base_sym in sheet_ids:
        return str(sheet_ids[base_sym])
    if "NIFTY" in base_sym:
        return "1iWS-yDJ40QGtfuunjv3PuHpDyIAXhIVF_OmBUsV6B5E"
    return "19OiN3QrC75S5TRccF0QdzoC5SX1XGshzlJ2hPyIkW7I"


def get_gemini_spark_poll_interval_sec() -> int:
    return int(load_runtime_config().get("gemini_spark_poll_interval_sec", 20))


def get_total_capital() -> float:
    """Return total portfolio capital in INR (default 125000.0)."""
    cfg = load_runtime_config()
    val = cfg.get("total_capital")
    if val is not None:
        try:
            f = float(val)
            if f > 0:
                return f
        except (ValueError, TypeError):
            pass
    return 125000.0


def set_total_capital(amount: float) -> float:
    """Set and persist total portfolio capital in INR."""
    val = float(amount)
    if val <= 0:
        raise ValueError(f"total_capital must be positive, got {amount}")
    config = load_runtime_config()
    config["total_capital"] = val
    save_runtime_config(config)
    return val


def get_capital_cap_pct() -> float:
    """Return max loss cap per trade book as decimal fraction (default 0.03 = 3.0%)."""
    cfg = load_runtime_config()
    val = cfg.get("capital_cap_pct")
    if val is not None:
        try:
            f = float(val)
            if f > 1.0:
                f /= 100.0
            if f > 0:
                return f
        except (ValueError, TypeError):
            pass
    return 0.03


def set_capital_cap_pct(pct: float) -> float:
    """Set and persist max loss cap per trade book (accepts decimal fraction or percentage)."""
    val = float(pct)
    if val > 1.0:
        val /= 100.0
    if val <= 0 or val > 1.0:
        raise ValueError(f"capital_cap_pct must be between 0 and 1.0 (or 0-100%), got {pct}")
    config = load_runtime_config()
    config["capital_cap_pct"] = val
    save_runtime_config(config)
    return val


def is_expectancy_gate_enforced() -> bool:
    """Return True unless runtime_config explicitly sets enforce_expectancy_gate=False (fail-closed)."""
    try:
        cfg = load_runtime_config()
        val = cfg.get("enforce_expectancy_gate", True)
        return val is not False
    except Exception:
        return True


