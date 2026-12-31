"""
Strategy Registry.
Manages dynamic loading and routing of strategies.
The LLM Multi-Leg Engine (MULTILEG) acts as the primary trade decision and execution layer.
All quantitative engines (CORE, TIMEFRAME, NG_PARITY, NG_MOMENTUM, NG_EVENT, TFSS) serve
strictly as quantitative analytical intelligence inputs for LLM reasoning.
"""

from typing import Callable, Optional
import logging
from datetime import datetime
import pytz
from config.runtime_config import get_cps_settings, get_symbol_execution_target, load_runtime_config

log = logging.getLogger(__name__)

# Default startup strategies configuration
DEFAULT_STRATEGIES = {
    "MULTILEG": { "enabled": True, "execution_mode": "both", "ai_mode": "full", "symbols": {} },
    "CORE": { "enabled": True, "execution_mode": "both", "ai_mode": "boost_only", "symbols": {} },
    "TIMEFRAME": { "enabled": False, "execution_mode": "both", "ai_mode": "boost_only", "symbols": {} },
    "TFSS": { "enabled": False, "execution_mode": "both", "ai_mode": "advisory", "symbols": {} },
    "NG_PARITY": { "enabled": True, "execution_mode": "both", "ai_mode": "boost_only", "symbols": {} },
    "STOCKFUT": { "enabled": True, "execution_mode": "both", "ai_mode": "advisory", "symbols": {} },
    "CPS": {"enabled": False, "symbols": {"SENSEX": True}, "symbol_execution_modes": {"SENSEX": "paper"}},
}

_CREDIT_STRUCTURES = frozenset({"BULL_PUT_SPREAD", "BEAR_CALL_SPREAD", "IRON_CONDOR", "JADE_LIZARD"})


def focused_entry_allowed(sid: str, symbol: str, config: dict, structure: str | None = None) -> bool:
    """Restrict new entries to the configured core and bounded event strategy."""
    if sid.upper() == "CPS":
        return get_cps_execution_mode(config, symbol.upper()) == "paper"
    if not config.get("focused_strategy_entries", True):
        return True
    sid = sid.upper()
    symbol = symbol.upper()
    if sid == "STOCKFUT":
        return True
    if sid == "NG_EVENT":
        return symbol == "NATURALGAS"
    if sid == "MULTILEG" and symbol in ("NIFTY", "SENSEX"):
        return structure is None or structure.upper() in _CREDIT_STRUCTURES
    return False

def _normalize_exec_mode(raw: object) -> str:
    mode = str(raw or "both").lower().strip()
    if mode in ("broker", "shadow", "live", "broker_shadow"):
        return "broker"
    if mode in ("paper", "off"):
        return mode
    return "both"


def _symbol_enabled_for_strategy(strat_conf: dict, sid: str, symbol: str) -> bool:
    sym_map = strat_conf.get("symbols") or {}
    if symbol in sym_map:
        return bool(sym_map[symbol])
    if sid == "TFSS" and symbol in ("NATURALGAS", "CRUDEOIL"):
        return False
    return True


def get_cps_execution_mode(config: dict, symbol: str) -> str:
    """Allow only the Paper route while CPS Live entries are suspended."""
    enabled, mode, _, _ = get_cps_settings(config, symbol)
    if not enabled or mode != "paper":
        return "off"
    return "paper" if get_symbol_execution_target(symbol, config) in ("paper", "both") else "off"


def get_strategy_execution_mode(sid: str, symbol: str | None = None) -> str:
    """Returns effective execution mode ('both', 'paper', 'broker', or 'off') for a strategy (and optional symbol)."""
    config = load_runtime_config()
    if sid == "CPS":
        return get_cps_execution_mode(config, (symbol or "SENSEX").upper())
    strategies = config.get("strategies", DEFAULT_STRATEGIES)
    strat_conf = strategies.get(sid, {})
    strat_mode = _normalize_exec_mode(strat_conf.get("execution_mode", "both"))
    if not symbol:
        return strat_mode
    sym = str(symbol).upper().strip().split()[0]
    sym_exec_map = strat_conf.get("symbol_execution_modes") or {}
    if isinstance(sym_exec_map, dict) and sym in sym_exec_map:
        strat_mode = _normalize_exec_mode(sym_exec_map[sym])
    sym_target = get_symbol_execution_target(sym, config)
    if strat_mode == "off" or sym_target == "off":
        return "off"
    if strat_mode == "both":
        return sym_target
    if sym_target == "both":
        return strat_mode
    return strat_mode if strat_mode == sym_target else "off"


def is_strategy_enabled_for_paper(sid: str, symbol: str | None = None) -> bool:
    """Check if strategy is configured to run in Paper mode (globally or for a specific symbol)."""
    config = load_runtime_config()
    if symbol and not focused_entry_allowed(sid, symbol, config):
        return False
    strategies = config.get("strategies", DEFAULT_STRATEGIES)
    strat_conf = strategies.get(sid, {})
    if not strat_conf.get("enabled", True):
        return False
    if symbol:
        sym = str(symbol).upper().strip().split()[0]
        if not _symbol_enabled_for_strategy(strat_conf, sid, sym):
            return False
    mode = get_strategy_execution_mode(sid, symbol=symbol)
    return mode in ("both", "paper")


def is_strategy_enabled_for_live(sid: str, symbol: str | None = None) -> bool:
    """Check if strategy is configured to run in Broker/Shadow mode (globally or for a specific symbol)."""
    config = load_runtime_config()
    if symbol and not focused_entry_allowed(sid, symbol, config):
        return False
    strategies = config.get("strategies", DEFAULT_STRATEGIES)
    strat_conf = strategies.get(sid, {})
    if not strat_conf.get("enabled", True):
        return False
    if symbol:
        sym = str(symbol).upper().strip().split()[0]
        if not _symbol_enabled_for_strategy(strat_conf, sid, sym):
            return False
    mode = get_strategy_execution_mode(sid, symbol=symbol)
    return mode in ("both", "broker")


def active_strategies_for(symbol: str, target: Optional[str] = None) -> list[str]:
    """
    Returns active strategy IDs for a symbol based on runtime config and symbol regimes.
    If target is 'paper', only returns strategies enabled for Paper mode.
    If target in ('broker', 'shadow', 'live'), only returns strategies enabled for Broker/Shadow mode.
    If target is None, returns all enabled strategies for the symbol (unless symbol execution target is 'off').
    """
    symbol = str(symbol).upper().strip().split()[0]
    config = load_runtime_config()
    if get_symbol_execution_target(symbol, config) == "off":
        return []
    strategies = config.get("strategies", DEFAULT_STRATEGIES)
    cps_active = get_cps_execution_mode(config, symbol) == "paper" and target in (None, "paper")

    def _matches_target(sid: str) -> bool:
        if target == "paper":
            return is_strategy_enabled_for_paper(sid, symbol=symbol)
        elif target in ("broker", "shadow", "live"):
            return is_strategy_enabled_for_live(sid, symbol=symbol)
        return True

    if symbol == "NATURALGAS":
        from src.engine.ng_session_router import get_ng_regime
        now_ist = datetime.now(pytz.timezone("Asia/Kolkata"))
        regime, _ = get_ng_regime(now_ist)

        ng_parity_enabled = bool(
            config.get("enable_ng_parity_trades", True)
            and strategies.get("NG_PARITY", {}).get("enabled", True)
        )

        active_ng = []
        if regime == "PARITY" and ng_parity_enabled:
            active_ng.append("NG_PARITY")
        elif regime == "EVENT":
            active_ng.append("NG_EVENT")
        elif regime == "MOMENTUM":
            active_ng.append("NG_MOMENTUM")

        timef_conf = strategies.get("TIMEFRAME", {})
        if timef_conf.get("enabled", False) and _symbol_enabled_for_strategy(timef_conf, "TIMEFRAME", symbol):
            active_ng.append("TIMEFRAME")

        multileg_conf = strategies.get("MULTILEG", {})
        if multileg_conf.get("enabled", False) and _symbol_enabled_for_strategy(multileg_conf, "MULTILEG", symbol):
            active_ng.append("MULTILEG")

        core_conf = strategies.get("CORE", {})
        if core_conf.get("enabled", False) and _symbol_enabled_for_strategy(core_conf, "CORE", symbol):
            if "CORE" not in active_ng and not active_ng:
                active_ng.append("CORE")

        if target:
            active_ng = [s for s in active_ng if _matches_target(s)]
        if cps_active:
            active_ng.append("CPS")

        return active_ng

    active = ["CPS"] if cps_active else []
    for sid in ["CORE", "TIMEFRAME", "TFSS", "MULTILEG"]:
        strat_conf = strategies.get(sid, {})
        if not strat_conf.get("enabled", False):
            continue

        if not _matches_target(sid):
            continue

        if _symbol_enabled_for_strategy(strat_conf, sid, symbol):
            active.append(sid)

    return active

def get_runner(sid: str) -> Optional[Callable]:
    """
    Returns the strategy runner function for the strategy ID.
    """
    if sid == "CORE":
        from src.engine.paper_trading import run_paper_trading
        return run_paper_trading
    elif sid == "TFSS":
        config = load_runtime_config()
        tfss_enabled = bool(config.get("strategies", {}).get("TFSS", {}).get("enabled", False))
        if tfss_enabled:
            from src.engine.tfss_execution import run_tfss_strategy
            return run_tfss_strategy
        return None
    elif sid == "TIMEFRAME":
        from src.engine.paper_trading import run_timeframe_strategy
        return run_timeframe_strategy
    elif sid == "NG_PARITY":
        from src.engine.ng_parity_strategy import run_ng_parity_strategy
        return run_ng_parity_strategy
    elif sid == "NG_EVENT":
        from src.engine.ng_eia_strategy import run_ng_eia_strategy
        return run_ng_eia_strategy
    elif sid == "NG_MOMENTUM":
        def run_ng_momentum_strategy(sym, scan_ctx, dig_id, intel_dict, ai_verdict=None):
            from src.engine.ng_momentum_strategy import check_ng_momentum_entry
            # A13 FIX: Use canonical verdict_sets to avoid 'LONG UNWINDING'->BUY or 'SHORT COVERING'->SELL
            from src.engine.verdict_sets import is_bullish, is_bearish
            verdict = str(intel_dict.get("verdict_label", ""))
            if is_bullish(verdict):
                side = "BUY"
            elif is_bearish(verdict):
                side = "SELL"
            else:
                side = None
            if side:
                ok, reason = check_ng_momentum_entry(side, scan_context=scan_ctx, intel=intel_dict)
                if not ok:
                    log.info("NG Momentum Entry Blocked: %s", reason)
                    return {"action": "BLOCKED_DECISION", "reason": reason}
            from src.engine.paper_trading import run_paper_trading
            return run_paper_trading(sym, scan_ctx, dig_id, intel_dict, ai_verdict)
        return run_ng_momentum_strategy
    elif sid == "MULTILEG":
        from src.engine.multileg_paper_trading import run_multileg_paper_strategy
        return run_multileg_paper_strategy
    return None

def get_ai_mode(sid: str) -> str:
    """
    Returns the AI decision mode for the strategy.
    Defaults to 'full' for LLM-driven execution.
    """
    config = load_runtime_config()
    global_mode = config.get("live_ai_decision_mode", "full")
    strategies = config.get("strategies", DEFAULT_STRATEGIES)
    return strategies.get(sid, {}).get("ai_mode", global_mode)


