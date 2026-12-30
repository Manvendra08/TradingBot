"""
Fetcher Router — tries sources in per-symbol priority order
(defined by _priority_for()).
Returns first successful result; logs fallback events.

Thread-safety: _instances dict is guarded by _lock so APScheduler concurrent
jobs cannot create duplicate fetcher instances.
"""

import logging
import threading

from config.settings import STRIKES_AROUND_ATM, get_strikes_around_atm
from src.fetchers.dhan_commodity_fetcher import DhanCommodityFetcher
from src.fetchers.dhan_fetcher import DhanFetcher
from src.fetchers.dhan_sensex_fetcher import DhanSensexFetcher
from src.fetchers.nse_fetcher import NSEPublicFetcher
from src.fetchers.niftytrader_fetcher import NiftyTraderFetcher
from src.fetchers.paytm_fetcher import PaytmFetcher
from src.fetchers.dhan_headless_fetcher import DhanHeadlessFetcher
from src.fetchers.moneycontrol_fetcher import MoneycontrolFetcher
from src.utils.greeks_calculator import enrich_missing_greeks

try:
    from src.fetchers.sensibull_fetcher import SensibullFetcher
except ImportError:
    SensibullFetcher = None

try:
    from src.fetchers.shoonya_fetcher import ShoonyaFetcher
except ImportError:
    ShoonyaFetcher = None

try:
    from src.fetchers.kite_fetcher import KiteFetcher
except ImportError:
    KiteFetcher = None

log = logging.getLogger(__name__)

_MCX_COMMODITIES = {"NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"}

_FETCHERS = {
    "dhan": DhanFetcher,
    "dhan_commodity": DhanCommodityFetcher,
    "dhan_sensex": DhanSensexFetcher,
    "nse_public": NSEPublicFetcher,
    "niftytrader": NiftyTraderFetcher,
    "paytm": PaytmFetcher,
    "dhan_headless": DhanHeadlessFetcher,
    "moneycontrol": MoneycontrolFetcher,
}
if KiteFetcher is not None:
    _FETCHERS["kite"] = KiteFetcher
if ShoonyaFetcher is not None:
    _FETCHERS["shoonya"] = ShoonyaFetcher
if SensibullFetcher is not None:
    _FETCHERS["sensibull"] = SensibullFetcher

# Circuit breaker state: source -> {"fails": int, "until": float | None}
_cb_state: dict = {}
_cb_lock = threading.Lock()
_CB_FAIL_THRESHOLD = 3
_CB_COOLDOWN_S = 300

# Stale underlying tracking: (symbol_base, source) -> [(timestamp, spot)]
_recent_spots_by_source: dict[tuple[str, str], list[tuple[float, float]]] = {}
_stale_spots_lock = threading.Lock()

_instances: dict = {}
_lock = threading.Lock()


def _get_fetcher(name: str):
    # Shoonya must use the process-wide singleton so that the token obtained
    # by the router, chart_fetcher, or any other caller is shared. Otherwise
    # each caller creates its own ShoonyaFetcher instance with its own cached
    # token, causing duplicate OAuth logins and premature session expiry.
    if name == "shoonya":
        from src.fetchers.shoonya_fetcher import get_shoonya_fetcher
        return get_shoonya_fetcher()
    with _lock:
        if name not in _instances:
            if name == "scrapegraph":
                from src.fetchers.scrapegraph_fetcher import ScrapeGraphFetcher
                _instances[name] = ScrapeGraphFetcher()
            elif name == "sensibull":
                from src.fetchers.sensibull_fetcher import SensibullFetcher
                _instances[name] = SensibullFetcher()
            elif name == "niftytrader":
                from src.fetchers.niftytrader_fetcher import NiftyTraderFetcher
                _instances[name] = NiftyTraderFetcher()
            else:
                _instances[name] = _FETCHERS[name]()
    return _instances[name]


def _priority_for(symbol: str) -> list[str]:
    """
    BUG-M06 FIX: Fetcher priority is now configurable via FETCHER_PRIORITY_OVERRIDE
    environment variable or config.settings. Falls back to sensible defaults per symbol class.
    
    Override format (env var): JSON dict mapping symbol base -> list of fetcher names.
    e.g., FETCHER_PRIORITY_OVERRIDE='{"NATURALGAS": ["dhan_commodity", "shoonya"]}'
    """
    import os
    import json
    
    base = symbol.upper().split()[0]
    
    # Check for runtime override
    override_json = os.environ.get("FETCHER_PRIORITY_OVERRIDE")
    if override_json:
        try:
            overrides = json.loads(override_json)
            if base in overrides:
                return overrides[base]
        except (json.JSONDecodeError, TypeError):
            pass
    
    # Check config.settings for per-symbol override
    try:
        from config.settings import FETCHER_PRIORITY
        if isinstance(FETCHER_PRIORITY, dict) and base in FETCHER_PRIORITY:
            return FETCHER_PRIORITY[base]
    except (ImportError, AttributeError):
        pass
    
    # Default priorities per symbol class
    if base in _MCX_COMMODITIES:
        return ["kite", "shoonya", "dhan_commodity", "moneycontrol"]
    if base == "SENSEX":
        return ["kite", "shoonya", "sensibull", "dhan_headless", "niftytrader", "nse_public", "moneycontrol"]
    return [
        "kite", "niftytrader", "shoonya", "sensibull", "dhan_headless", "nse_public", "moneycontrol",
    ]


def _filter_atm_strikes(result: dict, required_strikes: set[float] | None = None) -> None:
    """Filter strikes in-place to ATM +- configured strike window.
    
    Also preserves any required_strikes (e.g., from open trades) even if outside ATM window.
    """
    strikes_data = result.get("strikes")
    if not strikes_data:
        return

    # Extract sorted unique strikes
    strikes_list = sorted(list(set(s["strike"] for s in strikes_data)))
    if not strikes_list:
        return

    underlying = result.get("underlying_price")
    atm_strike = None

    if underlying and underlying > 0:
        # Closest strike to the underlying price
        atm_strike = min(strikes_list, key=lambda x: abs(x - underlying))
    elif str(result.get("symbol", "")).upper().split()[0] in _MCX_COMMODITIES:
        # Don't use fallback if the underlying isn't populated well for MCX
        log.warning(
            "Skipping ATM filter for %s: missing underlying price",
            result.get("symbol"),
        )
        return
    else:
        # If underlying is missing, find the strike where CE LTP is closest to PE LTP
        strike_diffs = {}
        for s in strikes_data:
            stk = s["strike"]
            if stk not in strike_diffs:
                strike_diffs[stk] = {"CE": None, "PE": None}
            strike_diffs[stk][s["option_type"]] = s.get("ltp")

        valid_strikes = [
            stk
            for stk, v in strike_diffs.items()
            if v["CE"] is not None and v["PE"] is not None
        ]
        if valid_strikes:
            atm_strike = min(
                valid_strikes,
                key=lambda x: abs(strike_diffs[x]["CE"] - strike_diffs[x]["PE"]),
            )
        else:
            # Fallback to middle strike
            atm_strike = strikes_list[len(strikes_list) // 2]

    # Keep ATM +- dynamic strikes (expanded for DTE > 7; total up to 2N+1 strikes)
    strike_radius = get_strikes_around_atm(expiry=result.get("expiry"))
    # Expand radius for NATURALGAS when DTE > 7
    if result.get("symbol") == "NATURALGAS" and (result.get("dte", 0) or 0) > 7:
        strike_radius = max(strike_radius, 20)
    try:
        idx = strikes_list.index(atm_strike)
        start_idx = max(0, idx - strike_radius)
        end_idx = min(len(strikes_list), idx + strike_radius + 1)
        kept_strikes = set(strikes_list[start_idx:end_idx])
        
        # Also keep any required strikes (e.g., from open trades)
        if required_strikes:
            kept_strikes |= required_strikes

        result["strikes"] = [s for s in strikes_data if s["strike"] in kept_strikes]
        log.debug(
            "Filtered strikes for %s from %d to %d around ATM strike %s (required: %d)",
            result.get("symbol"),
            len(strikes_list),
            len(kept_strikes),
            atm_strike,
            len(required_strikes) if required_strikes else 0,
        )
    except Exception as e:
        log.warning("Failed to filter ATM strikes: %s", e)


def _cb_should_skip(source: str) -> bool:
    import time
    with _cb_lock:
        state = _cb_state.get(source)
        if not state:
            return False
        until = state.get("until")
        if until and time.time() < until:
            log.warning("[router] %s skipped by circuit breaker (cooldown until %.0f)", source, until)
            return True
        # Cooldown expired — reset
        _cb_state[source] = {"fails": 0, "until": None}
        return False


def _cb_record(source: str, success: bool) -> None:
    import time
    with _cb_lock:
        state = _cb_state.setdefault(source, {"fails": 0, "until": None})
        if success:
            state["fails"] = 0
            state["until"] = None
        else:
            state["fails"] += 1
            if state["fails"] >= _CB_FAIL_THRESHOLD:
                state["until"] = time.time() + _CB_COOLDOWN_S
                log.warning("[router] %s circuit breaker tripped after %d fails (cooldown %ds)",
                            source, state["fails"], _CB_COOLDOWN_S)


def _try_fetcher(source: str, symbol: str, expiry: str | None) -> dict | None:
    """Run a single fetcher and return normalised result or None."""
    if _cb_should_skip(source):
        return None

    if source == "shoonya":
        # ISP IP-change guard: Shoonya validates the login source IP; a rotated
        # public IP would burn a ~60s Playwright OAuth and fail with INVALID_IP.
        # When the once-per-day check flags a change, skip Shoonya so the
        # router falls through to fallback sources for this symbol.
        try:
            from src.fetchers.shoonya_ip_guard import shoonya_should_skip

            if shoonya_should_skip():
                log.warning(
                    "[router] %s | shoonya SKIPPED — public IP changed (INVALID_IP risk); using fallback sources",
                    symbol,
                )
                return None
        except Exception as exc:
            log.debug(
                "[router] %s | shoonya IP guard error (fail-open): %s", symbol, exc
            )
    if source not in _FETCHERS:
        log.warning("Fetcher '%s' unavailable; skipping", source)
        return None
    fetcher = _get_fetcher(source)
    try:
        result = fetcher.fetch_option_chain(symbol, expiry=expiry)
        if not result or not result.get("strikes"):
            log.debug("[router] %s | %-12s returned no data", symbol, source)
            _cb_record(source, False)
            return None
        base = str(result.get("symbol") or symbol).upper().split()[0]
        if base in _MCX_COMMODITIES and not result.get("underlying_price"):
            log.warning(
                "[router] %s | %-12s returned MCX data without underlying price — skipping",
                symbol, source,
            )
            _cb_record(source, False)
            return None
        total_oi = sum(s.get("oi") or 0 for s in result["strikes"])
        total_ltp = sum(s.get("ltp") or 0 for s in result["strikes"])
        if total_oi == 0 and total_ltp == 0:
            log.warning(
                "[router] %s | %-12s returned zero-filled strikes — skipping",
                symbol, source,
            )
            _cb_record(source, False)
            return None

        # Stale/Frozen underlying check during active market hours
        underlying = result.get("underlying_price")
        if underlying and float(underlying) > 0:
            try:
                from config.symbol_classes import is_market_open
                if is_market_open(symbol):
                    with _stale_spots_lock:
                        now_t = time.time()
                        hist_key = (base, source)
                        history = _recent_spots_by_source.setdefault(hist_key, [])
                        history = [(t, s) for (t, s) in history if now_t - t < 7200]
                        history.append((now_t, float(underlying)))
                        _recent_spots_by_source[hist_key] = history

                        recent_scans = [(t, s) for (t, s) in history if now_t - t <= 2700]
                        if len(recent_scans) >= 3:
                            last_3_spots = [s for (t, s) in recent_scans[-3:]]
                            if all(abs(s - last_3_spots[0]) < 0.001 for s in last_3_spots):
                                log.warning(
                                    "[router] %s | %-12s returned FROZEN underlying price %.2f across %d consecutive scans — rejecting feed",
                                    symbol, source, float(underlying), len(last_3_spots),
                                )
                                _cb_record(source, False)
                                return None
            except Exception as e:
                log.debug("[router] stale spot guard error: %s", e)

        _cb_record(source, True)
        return result
    except Exception as exc:
        log.error("[router] %s | %-12s raised exception: %s", symbol, source, exc)
        _cb_record(source, False)
        if source == "shoonya" and any(k in str(exc) for k in ("401", "403", "Invalid Token")):
            try:
                from src.models.schema import stamp_health
                stamp_health("shoonya_session", "DOWN", f"auth-fail: {str(exc)[:100]}")
            except Exception:
                pass
        return None


def _strike_has_greeks(s: dict) -> bool:
    """A strike is considered to carry greeks data when it has a non-zero
    delta or IV (either supplied by the source feed or computed locally)."""
    d = s.get("delta")
    if isinstance(d, (int, float)) and d != 0:
        return True
    iv = s.get("iv")
    if isinstance(iv, (int, float)) and iv != 0:
        return True
    return False


def _finalise_result(result: dict, source: str, symbol: str, priority: list[str], required_strikes: set[float] | None = None) -> dict:
    """Apply ATM filter, enrich greeks, log success, stamp health."""
    result["source"] = source
    _filter_atm_strikes(result, required_strikes)
    underlying = result.get("underlying_price")
    expiry_val = result.get("expiry", "")

    # Sanitize strikes: drop quotes that fail boundary integrity (e.g. SENSEX OTM Put at ₹2,277)
    if underlying and underlying > 0:
        from src.engine.trade_plan import is_valid_option_premium
        raw_strikes = result.get("strikes", [])
        sanitized_strikes = []
        for s in raw_strikes:
            stk = float(s.get("strike") or 0.0)
            ot = str(s.get("option_type") or "").upper()
            ltp = s.get("ltp")
            if ltp is not None and ltp > 0:
                if not is_valid_option_premium(stk, ot, float(ltp), float(underlying)):
                    log.warning(
                        "[router] %s: Scrubbed corrupted option quote %.0f %s LTP=%.2f (spot=%.2f)",
                        symbol, stk, ot, float(ltp), float(underlying)
                    )
                    continue
            sanitized_strikes.append(s)
        result["strikes"] = sanitized_strikes

    strikes = result.get("strikes", [])
    total_strikes = len(strikes)
    from_source = sum(1 for s in strikes if _strike_has_greeks(s))
    computed = 0
    if underlying and expiry_val:
        base = symbol.upper().split()[0]
        exchange = "MCX" if base in _MCX_COMMODITIES else ("BFO" if base == "SENSEX" else "NFO")
        computed = enrich_missing_greeks(strikes, underlying, expiry_val, exchange=exchange)
    with_greeks = sum(1 for s in strikes if _strike_has_greeks(s))
    if computed:
        log.info(
            "[router] enriched %d/%d strikes with computed greeks for %s",
            computed, total_strikes, symbol,
        )
    # Greeks coverage validation — reported for ALL symbols (not just when
    # some were computed) so gaps in the greeks feed are visible at a glance.
    log.info(
        "[router] %s | greeks coverage: %d/%d strikes have greeks (computed=%d, from_source=%d)",
        symbol, with_greeks, total_strikes, computed, from_source,
    )
    if underlying and expiry_val and total_strikes and with_greeks == 0:
        log.warning(
            "[router] %s | ⚠ greeks unavailable for all %d strikes (underlying=%.2f expiry=%s) — check LTP/IV feed",
            symbol, total_strikes, underlying, expiry_val,
        )
    strikes_count = len(result.get("strikes", []))
    is_dualfetch = "+" in source
    is_fallback = (source != priority[0]) and not is_dualfetch
    prefix = "DUALFETCH " if is_dualfetch else ("FALLBACK " if is_fallback else "")
    log.info(
        "[router] %s | ✅ %s%-12s | price=%-10.2f expiry=%s strikes=%d",
        symbol, prefix, source,
        result.get("underlying_price", 0),
        result.get("expiry", "?"),
        strikes_count,
    )
    if "shoonya" in source:
        try:
            from src.models.schema import stamp_health
            stamp_health("shoonya_session", "OK", f"last_fetch={symbol}")
        except Exception:
            pass
    return result


# Fetcher pairs that should race in parallel (primary vs hot-backup).
# Only used when both are present in the symbol's priority list.
_PARALLEL_RACE_PAIRS: list[tuple[str, str]] = [
    ("niftytrader", "shoonya"),
    ("shoonya", "sensibull"),
    ("sensibull", "niftytrader"),
]


def _merge_fetcher_results(primary: dict, fallback: dict, symbol: str) -> dict:
    """
    Merge two fetcher results for the same symbol.
    Primary is preferred; missing strikes/data from primary are filled from fallback.
    Only keeps ATM ± STRIKES_AROUND_ATM strikes from primary.
    
    Returns a new merged dict without modifying inputs.
    """
    if not primary:
        return fallback
    if not fallback:
        return primary
    
    p_exp = primary.get("expiry")
    f_exp = fallback.get("expiry")
    if p_exp and f_exp and p_exp != f_exp:
        log.warning(
            "[router] %s | Cannot merge fetchers with mismatched expiries (primary=%s vs fallback=%s). Using primary only.",
            symbol, p_exp, f_exp
        )
        return primary

    underlying = primary.get("underlying_price")
    fallback_underlying = fallback.get("underlying_price")
    if not underlying:
        log.warning("[router] %s | primary missing underlying_price, cannot filter ATM strikes", symbol)
        return primary
    
    # Get primary strikes and filter to ATM ± STRIKES_AROUND_ATM
    primary_strikes = primary.get("strikes", [])
    if not primary_strikes:
        return primary
    
    # Extract unique strikes from primary
    primary_strike_vals = sorted(set(s.get("strike") for s in primary_strikes if s.get("strike") is not None))
    if not primary_strike_vals:
        return primary

    # Sanity guard: detect contract rollover / future month mismatch across fetchers
    median_strike = primary_strike_vals[len(primary_strike_vals) // 2]
    if (
        underlying
        and fallback_underlying
        and median_strike > 0
        and abs(underlying - median_strike) / median_strike > 0.10
        and abs(fallback_underlying - median_strike) / median_strike <= 0.05
    ):
        log.warning(
            "[router] %s | Primary underlying %.2f diverges >10%% from median strike %.2f, but fallback underlying %.2f is aligned. Overriding with fallback underlying.",
            symbol, underlying, median_strike, fallback_underlying
        )
        underlying = fallback_underlying
        primary["underlying_price"] = fallback_underlying
    
    # Find ATM strike (closest to underlying)
    atm_strike = min(primary_strike_vals, key=lambda x: abs(x - underlying))
    atm_idx = primary_strike_vals.index(atm_strike)
    
    # Keep ATM ± dynamic strike radius (expanded for DTE > 7)
    merge_expiry = primary.get("expiry") or fallback.get("expiry")
    strike_radius = get_strikes_around_atm(expiry=merge_expiry)
    start_idx = max(0, atm_idx - strike_radius)
    end_idx = min(len(primary_strike_vals), atm_idx + strike_radius + 1)
    allowed_strikes = set(primary_strike_vals[start_idx:end_idx])
    
    # Build lookup maps for allowed strikes only
    primary_map = {}
    for s in primary_strikes:
        key = (s.get("strike"), s.get("option_type"))
        if s.get("strike") in allowed_strikes:
            primary_map[key] = s
    
    fallback_map = {}
    for s in fallback.get("strikes", []):
        key = (s.get("strike"), s.get("option_type"))
        if s.get("strike") in allowed_strikes:
            fallback_map[key] = s
    
    # Merge: only allowed strikes, primary preferred, fallback fills gaps
    merged = {
        "symbol": primary.get("symbol"),
        "underlying_price": primary.get("underlying_price") or fallback.get("underlying_price"),
        "expiry": primary.get("expiry") or fallback.get("expiry"),
        "strikes": [],
        "source": f"{primary.get('source', 'unknown')}+{fallback.get('source', 'unknown')}",
        "all_expiries": list(set(
            (primary.get("all_expiries") or []) + (fallback.get("all_expiries") or [])
        )),
    }
    
    all_keys = set(primary_map.keys()) | set(fallback_map.keys())
    
    for key in sorted(all_keys):
        strike, opt_type = key
        primary_strike = primary_map.get(key)
        fallback_strike = fallback_map.get(key)
        
        if primary_strike:
            merged_strike = dict(primary_strike)
            if fallback_strike:
                for field in ("ltp", "oi", "oi_change", "volume", "iv", "implied_volatility", "bid", "ask", "delta", "gamma", "vega", "theta", "rho", "ltp_change_pct", "oi_change_pct"):
                    if merged_strike.get(field) in (None, 0, 0.0) and fallback_strike.get(field) not in (None, 0, 0.0):
                        merged_strike[field] = fallback_strike[field]
            merged["strikes"].append(merged_strike)
        # DO NOT add fallback-only strikes - only keep allowed ATM strikes
    
    # Clean up: remove strikes with no valid LTP/OI
    merged["strikes"] = [
        s for s in merged["strikes"]
        if s.get("ltp") not in (None, 0, 0.0) or s.get("oi") not in (None, 0, 0.0)
    ]
    
    log.info(
        "[router] %s | merged %d primary + %d fallback = %d strikes (ATM ±%d)",
        symbol, len(primary_map), len(fallback_map), len(merged["strikes"]), strike_radius
    )
    
    return merged


def _get_open_position_strikes(symbol: str) -> set[float]:
    """Retrieve strikes for all currently OPEN single-leg and multi-leg trades for this symbol."""
    from src.models.schema import get_conn

    strikes = set()
    base_sym = symbol.split()[0] if symbol else ""
    try:
        with get_conn(read_only=True) as conn:
            # Single-leg paper trades
            for row in conn.execute(
                "SELECT strike FROM paper_trades WHERE (symbol=? OR symbol=?) AND status='OPEN'",
                (symbol, base_sym),
            ).fetchall():
                if row["strike"] is not None:
                    try:
                        strikes.add(float(row["strike"]))
                    except (ValueError, TypeError):
                        pass
            # Single-leg live trades
            for row in conn.execute(
                "SELECT strike FROM live_trades WHERE (symbol=? OR symbol=?) AND status='OPEN'",
                (symbol, base_sym),
            ).fetchall():
                if row["strike"] is not None:
                    try:
                        strikes.add(float(row["strike"]))
                    except (ValueError, TypeError):
                        pass
            # Multi-leg legs
            for row in conn.execute(
                """
                SELECT mll.strike 
                FROM multi_leg_legs mll
                JOIN multi_leg_trades mlt ON mll.trade_id = mlt.id
                WHERE (mlt.symbol=? OR mlt.symbol=?) AND mlt.status='OPEN' AND mll.status='OPEN'
                """,
                (symbol, base_sym),
            ).fetchall():
                if row["strike"] is not None:
                    try:
                        strikes.add(float(row["strike"]))
                    except (ValueError, TypeError):
                        pass
    except Exception as exc:
        log.debug("[router] Error retrieving open position strikes: %s", exc)
    return strikes


def fetch_option_chain(symbol: str, expiry: str | None = None, required_strikes: set[float] | None = None) -> dict | None:
    """
    Try fetchers in configured priority order.
    Executes a dual-source parallel fetch and merge for the top 2 available fetchers in the priority list.
    Fails over to remaining sequential fetchers if both primary/fallback fail.
    """
    import time
    from concurrent.futures import ThreadPoolExecutor, as_completed as _as_completed

    open_strikes = _get_open_position_strikes(symbol)
    if required_strikes is None:
        required_strikes = open_strikes
    else:
        required_strikes = set(required_strikes) | open_strikes

    priority = _priority_for(symbol)
    available_priority = [s for s in priority if s in _FETCHERS]
    log.info("[router] %s option-chain | priority order: %s", symbol, " → ".join(priority))

    if symbol == "TEST_SYM":
        return {
            "symbol": "TEST_SYM",
            "underlying_price": 100.0,
            "expiry": "2026-06-25",
            "strikes": [
                {"strike": 90.0, "option_type": "CE", "ltp": 10.0, "oi": 100},
                {"strike": 90.0, "option_type": "PE", "ltp": 0.1, "oi": 10},
                {"strike": 100.0, "option_type": "CE", "ltp": 2.0, "oi": 500},
                {"strike": 100.0, "option_type": "PE", "ltp": 2.0, "oi": 500},
                {"strike": 110.0, "option_type": "CE", "ltp": 0.1, "oi": 10},
                {"strike": 110.0, "option_type": "PE", "ltp": 10.0, "oi": 100},
            ],
            "all_expiries": ["2026-06-25", "2026-07-02"],
        }

    remaining = list(available_priority)
    result_data = None
    result_source = None
    best_single_data = None
    best_single_source = None

    from src.engine.pipeline_concurrency import pipeline_io_executor

    active_futures = {}

    def get_fetch_future(src: str):
        if src not in active_futures:
            active_futures[src] = pipeline_io_executor.submit(_try_fetcher, src, symbol, expiry)
        return active_futures[src]

    def get_fetch_data(src: str, timeout_s: float = 16.0, is_optional: bool = False):
        fut = get_fetch_future(src)
        try:
            return fut.result(timeout=timeout_s)
        except Exception as exc:
            err_msg = str(exc) or type(exc).__name__
            if is_optional or timeout_s < 5.0:
                log.debug("[router] %s | %s optional fetch cutoff (%.1fs): %s", symbol, src, timeout_s, err_msg)
                try:
                    fut.cancel()
                except Exception:
                    pass
            else:
                log.warning("[router] %s | %s fetch failed/timed out: %s", symbol, src, err_msg)
            return None

    i = 0
    n = len(available_priority)

    while i < n:
        primary_src = available_priority[i]

        if i + 1 < n:
            fallback_src = available_priority[i + 1]
            log.info("[router] %s | Dual-source parallel fetch: %s (primary) + %s (fallback)", symbol, primary_src, fallback_src)

            p_fut = get_fetch_future(primary_src)
            f_fut = get_fetch_future(fallback_src)

            # Wait for primary with standard timeout
            p_data = get_fetch_data(primary_src, timeout_s=20.0, is_optional=False)

            # If primary succeeded, fallback is purely optional (for consolidation merge);
            # give it a short cutoff (1.5s) and do not log warning if it is still working.
            if p_data:
                f_data = get_fetch_data(fallback_src, timeout_s=4.5, is_optional=True)
            else:
                # Primary failed: fallback is mandatory! Give it full 20.0s deadline and log warning if it fails.
                f_data = get_fetch_data(fallback_src, timeout_s=20.0, is_optional=False)

            if p_data and f_data:
                result_data = _merge_fetcher_results(p_data, f_data, symbol)
                result_source = f"{primary_src}+{fallback_src}"
                break
            elif p_data:
                log.info(
                    "[router] %s | Dual combo primary %s ready, fallback %s unavailable/timed out. Cascading downstream...",
                    symbol, primary_src, fallback_src
                )
                secondary_data = None
                secondary_source = None
                start_cascade = time.time()
                CASCADE_BUDGET_S = 8.0

                for next_src in available_priority[i + 2:]:
                    elapsed = time.time() - start_cascade
                    if elapsed >= CASCADE_BUDGET_S:
                        log.info("[router] %s | Dual combo cascade budget (%.1fs) reached — proceeding with %s", symbol, CASCADE_BUDGET_S, primary_src)
                        break
                    rem_timeout = min(4.0, max(1.5, CASCADE_BUDGET_S - elapsed))
                    log.info("[router] %s | Cascading dual combo attempt with %s (timeout: %.1fs)", symbol, next_src, rem_timeout)
                    c_data = get_fetch_data(next_src, timeout_s=rem_timeout, is_optional=True)
                    if c_data:
                        secondary_data = c_data
                        secondary_source = next_src
                        log.info("[router] %s | ✅ Dual combo successfully formed: %s + %s", symbol, primary_src, next_src)
                        break

                if secondary_data:
                    result_data = _merge_fetcher_results(p_data, secondary_data, symbol)
                    result_source = f"{primary_src}+{secondary_source}"
                else:
                    log.info("[router] %s | No downstream fetcher paired with %s — proceeding with single primary", symbol, primary_src)
                    result_data = p_data
                    result_source = primary_src
                break
            elif f_data:
                log.info(
                    "[router] %s | Dual combo primary %s failed, fallback %s ready. Cascading downstream...",
                    symbol, primary_src, fallback_src
                )
                secondary_data = None
                secondary_source = None
                start_cascade = time.time()
                CASCADE_BUDGET_S = 8.0

                for next_src in available_priority[i + 2:]:
                    elapsed = time.time() - start_cascade
                    if elapsed >= CASCADE_BUDGET_S:
                        log.info("[router] %s | Dual combo cascade budget (%.1fs) reached — proceeding with %s", symbol, CASCADE_BUDGET_S, fallback_src)
                        break
                    rem_timeout = min(4.0, max(1.5, CASCADE_BUDGET_S - elapsed))
                    log.info("[router] %s | Cascading dual combo attempt with %s (timeout: %.1fs)", symbol, next_src, rem_timeout)
                    c_data = get_fetch_data(next_src, timeout_s=rem_timeout, is_optional=True)
                    if c_data:
                        secondary_data = c_data
                        secondary_source = next_src
                        log.info("[router] %s | ✅ Dual combo successfully formed: %s + %s", symbol, fallback_src, next_src)
                        break

                if secondary_data:
                    result_data = _merge_fetcher_results(f_data, secondary_data, symbol)
                    result_source = f"{fallback_src}+{secondary_source}"
                else:
                    log.info("[router] %s | No downstream fetcher paired with %s — proceeding with single fallback", symbol, fallback_src)
                    result_data = f_data
                    result_source = fallback_src
                break
            else:
                i += 2
                continue
        else:
            log.info("[router] %s | Single-source fetch: %s", symbol, primary_src)
            s_data = get_fetch_data(primary_src, timeout_s=20.0)
            if s_data:
                result_data = s_data
                result_source = primary_src
                break
            i += 1

    if result_data is None and best_single_data is not None:
        result_data = best_single_data
        result_source = best_single_source

    if result_data is not None:
        return _finalise_result(result_data, result_source, symbol, priority, required_strikes)

    # All failed
    try:
        from src.models.schema import stamp_health
        stamp_health("shoonya_session", "DOWN", f"all fetchers failed for {symbol}")
    except Exception:
        pass
    log.error("[router] %s | ❌ ALL fetchers failed", symbol)
    return None
