import calendar
import json
import logging
import re
import threading
import time
from datetime import datetime

from config.settings import DATA_DIR
from config.symbol_classes import get_kite_exchange

log = logging.getLogger("nsebot.symbol_resolver")

# Local instrument cache for the day (TTL-based to avoid repeated SSL failures spamming)
_INSTRUMENT_CACHE: dict = {}
_TRADINGSYMBOL_INDEX: dict[str, dict] = {}
_TSYM_EXPIRY_CACHE: dict = {}
_INSTRUMENT_CACHE_TS = 0.0

# Cache persists to disk so restarts don't re-fetch 57k instruments unnecessarily.
# Instruments rarely change intraday; 24h TTL is safe.
_INSTRUMENT_CACHE_TTL_SEC = 24 * 60 * 60  # 24 hours

_INSTRUMENT_CACHE_PATH = DATA_DIR / "instrument_cache.json"
_TSYM_CACHE_PATH = DATA_DIR / "tsym_cache.json"

_LOAD_FROM_DISK_LOCK = threading.Lock()
_REFRESH_LOCK = threading.Lock()

_REFRESH_IN_PROGRESS = False
_REFRESH_IN_PROGRESS_TS = 0.0

# Rate-limit cache-miss warnings (per key, per TTL window)
_CACHE_MISS_WARNED: dict[tuple, float] = {}
_CACHE_MISS_WARN_TTL_SEC = 30 * 60  # 30 minutes (less noise)

# Track last async-refresh triggered on cache miss (to avoid storm)
_LAST_MISS_REFRESH_TS = 0.0
_MISS_REFRESH_INTERVAL_SEC = 5 * 60  # 5 minutes


def _save_cache_to_disk() -> None:
    """Persist in-memory cache to disk so restarts don't re-fetch."""
    try:
        # Convert tuple keys to string keys for JSON serialization
        serializable = {}
        for key, val in _INSTRUMENT_CACHE.items():
            k_str = json.dumps(key)  # tuple -> JSON array string
            serializable[k_str] = val

        payload = {
            "cache": serializable,
            "tsym_cache": _TSYM_EXPIRY_CACHE,
            "timestamp": _INSTRUMENT_CACHE_TS,
        }
        _INSTRUMENT_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _INSTRUMENT_CACHE_PATH.write_text(
            json.dumps(payload, indent=2), encoding="utf-8"
        )
    except Exception as exc:
        log.debug("Failed to persist instrument cache to disk: %s", exc)


def _load_cache_from_disk() -> bool:
    """Load instrument cache from disk. Returns True if cache is valid and fresh."""
    global _INSTRUMENT_CACHE, _TRADINGSYMBOL_INDEX, _TSYM_EXPIRY_CACHE, _INSTRUMENT_CACHE_TS

    with _LOAD_FROM_DISK_LOCK:
        if _INSTRUMENT_CACHE:
            return True  # already loaded by another thread

        try:
            if not _INSTRUMENT_CACHE_PATH.exists():
                return False

            data = json.loads(_INSTRUMENT_CACHE_PATH.read_text(encoding="utf-8"))
            ts = float(data.get("timestamp", 0))

            # Respect TTL — if disk cache is stale, caller should re-fetch
            if (time.time() - ts) > _INSTRUMENT_CACHE_TTL_SEC:
                log.info(
                    "Disk instrument cache expired (age %.1fh > %dh TTL)",
                    (time.time() - ts) / 3600,
                    _INSTRUMENT_CACHE_TTL_SEC / 3600,
                )
                return False

            # Restore with tuple keys
            raw_cache = data.get("cache", {})
            restored = {}
            for k_str, val in raw_cache.items():
                key = tuple(json.loads(k_str))
                restored[key] = val

            _INSTRUMENT_CACHE = restored
            _TRADINGSYMBOL_INDEX = {
                val.get("tradingsymbol"): val
                for val in restored.values()
                if val.get("tradingsymbol")
            }
            _TSYM_EXPIRY_CACHE = data.get("tsym_cache", {})
            _INSTRUMENT_CACHE_TS = ts

            log.info(
                "Loaded %d instruments from disk cache (%.1fh old)",
                len(_INSTRUMENT_CACHE),
                (time.time() - ts) / 3600,
            )
            return True
        except Exception as exc:
            log.debug("Failed to load instrument cache from disk: %s", exc)
            return False


def _instrument_cache_is_ready() -> bool:
    global _INSTRUMENT_CACHE_TS
    if not _INSTRUMENT_CACHE:
        # Try loading from disk before giving up
        if _load_cache_from_disk():
            if _INSTRUMENT_CACHE and len(_INSTRUMENT_CACHE) > 0:
                return True
        return False
    if len(_INSTRUMENT_CACHE) == 0:
        return False
    if _INSTRUMENT_CACHE_TTL_SEC <= 0:
        return True
    return (time.time() - float(_INSTRUMENT_CACHE_TS)) <= _INSTRUMENT_CACHE_TTL_SEC


def fetch_and_cache_instruments(
    kite_client,
    *,
    timeout_sec: float = 8.0,
    retries: int = 2,
    retry_backoff_sec: float = 0.5,
) -> None:
    """
    Fetch and cache all instruments for NFO, BFO, and MCX.
    Must be failure-tolerant: on SSL/network issues, do not raise and do not poison the cache.
    """
    global _INSTRUMENT_CACHE, _TRADINGSYMBOL_INDEX, _TSYM_EXPIRY_CACHE, _INSTRUMENT_CACHE_TS
    global _REFRESH_IN_PROGRESS, _REFRESH_IN_PROGRESS_TS

    # If disk cache is already fresh, skip the API fetch entirely
    if _instrument_cache_is_ready():
        return

    with _REFRESH_LOCK:
        # Guard against concurrent refresh storms
        if _REFRESH_IN_PROGRESS and (time.time() - float(_REFRESH_IN_PROGRESS_TS)) < 60.0:
            return

        _REFRESH_IN_PROGRESS = True
        _REFRESH_IN_PROGRESS_TS = time.time()
    try:
        cache = {}
        tsym_expiry_cache = {}

        last_exc: Exception | None = None

        for attempt in range(retries + 1):
            try:
                # kiteconnect requests use kite.reqsession; we don't have a guaranteed per-call timeout.
                # Still, retries here help reduce transient failures. Any SSL errors will be handled below.
                if attempt > 0:
                    time.sleep(retry_backoff_sec * attempt)

                log.info("Fetching instruments from Kite (attempt %d)...", attempt + 1)

                # Temporarily disable keep-alive for the large instruments download to prevent transient SSL EOF errors
                req_sess = getattr(kite_client, "reqsession", None)
                old_conn_header = (
                    req_sess.headers.get("Connection") if req_sess else None
                )
                if req_sess:
                    req_sess.headers["Connection"] = "close"
                try:
                    nfo = kite_client.instruments("NFO") or []
                    bfo = kite_client.instruments("BFO") or []
                    mcx = kite_client.instruments("MCX") or []
                finally:
                    if req_sess:
                        if old_conn_header:
                            req_sess.headers["Connection"] = old_conn_header
                        else:
                            req_sess.headers.pop("Connection", None)

                from config.settings import _is_testing
                instruments = nfo + bfo + mcx
                if len(instruments) < 1000 and not _is_testing:
                    log.warning(
                        "[resolver] Fetched too few instruments (%d) from Kite. Aborting cache refresh to prevent poisoning.",
                        len(instruments)
                    )
                    return

                for inst in instruments:
                    name = inst.get("name")
                    if not name:
                        continue
                    name = str(name).upper()

                    expiry = inst.get("expiry")
                    if expiry:
                        if isinstance(expiry, str):
                            exp_str = expiry
                        else:
                            exp_str = expiry.strftime("%Y-%m-%d")
                    else:
                        exp_str = ""

                    strike = float(inst.get("strike") or 0.0)
                    otype = str(
                        inst.get("instrument_type") or ""
                    ).upper()  # CE, PE, FUT
                    tsym = inst.get("tradingsymbol")
                    token = inst.get("instrument_token")
                    lot_size = inst.get("lot_size")

                    key = (name, exp_str, strike, otype)
                    cache[key] = {
                        "name": name,
                        "expiry": exp_str,
                        "strike": strike,
                        "instrument_type": otype,
                        "tradingsymbol": tsym,
                        "instrument_token": token,
                        "lot_size": lot_size,
                        "tick_size": float(inst.get("tick_size") or 0.05),
                    }
                    if tsym:
                        tsym_expiry_cache[str(tsym).upper()] = exp_str

                _INSTRUMENT_CACHE = cache
                _TRADINGSYMBOL_INDEX = {
                    val.get("tradingsymbol"): val
                    for val in cache.values()
                    if val.get("tradingsymbol")
                }
                _TSYM_EXPIRY_CACHE = tsym_expiry_cache
                _INSTRUMENT_CACHE_TS = time.time()
                # Persist to disk so restarts don't re-fetch
                _save_cache_to_disk()
                log.info(
                    "Successfully cached %d instruments and %d trading symbols.",
                    len(_INSTRUMENT_CACHE),
                    len(_TSYM_EXPIRY_CACHE),
                )
                return
            except Exception as exc:
                last_exc = exc
                continue

        # All attempts failed: keep existing cache as-is (do not clear)
        if not _instrument_cache_is_ready() or not _INSTRUMENT_CACHE:
            # Log only once per TTL window to avoid spamming.
            log.warning(
                "Failed to fetch/cache instruments from Kite API (SSL/network). Keeping existing cache. err=%s",
                last_exc,
            )
        else:
            log.info(
                "Instrument refresh failed but existing cache is available. err=%s",
                last_exc,
            )

        # IMPORTANT: If fetching failed, the Kite client might be in a bad state.
        # Invalidate it to force a re-initialization on the next attempt.
        try:
            from src.engine.live_trading import clear_kite_client_cache

            clear_kite_client_cache()
            log.warning("Cleared Kite client cache due to instrument fetch failure.")
        except Exception as e:
            log.error(
                "Failed to clear Kite client cache after instrument fetch failure: %s",
                e,
            )
    finally:
        _REFRESH_IN_PROGRESS = False


def get_expiry_for_tradingsymbol(tsym: str) -> str | None:
    """Resolve expiry YYYY-MM-DD for a given trading symbol, using cache or parsing fallback."""
    if not tsym:
        return None
    tsym = tsym.upper()
    if tsym in _TSYM_EXPIRY_CACHE:
        return _TSYM_EXPIRY_CACHE[tsym]

    # Regex fallback matching
    m_opt = re.match(r"^([A-Z\-]+)(\d{2})([A-Z]{3})(\d+)(CE|PE)$", tsym)
    m_opt_w = re.match(r"^([A-Z\-]+)(\d{2})([0-9OND])(\d{2})(\d+)(CE|PE)$", tsym)
    m_fut = re.match(r"^([A-Z\-]+)(\d{2})([A-Z]{3})(FUT)?$", tsym)
    m_fut_w = re.match(r"^([A-Z\-]+)(\d{2})([0-9OND])(\d{2})(FUT)?$", tsym)

    months = {
        "JAN": "01",
        "FEB": "02",
        "MAR": "03",
        "APR": "04",
        "MAY": "05",
        "JUN": "06",
        "JUL": "07",
        "AUG": "08",
        "SEP": "09",
        "OCT": "10",
        "NOV": "11",
        "DEC": "12",
    }

    m_chars = {
        "1": "01",
        "2": "02",
        "3": "03",
        "4": "04",
        "5": "05",
        "6": "06",
        "7": "07",
        "8": "08",
        "9": "09",
        "O": "10",
        "N": "11",
        "D": "12",
    }

    if m_opt_w:
        yy = m_opt_w.group(2)
        m_char = m_opt_w.group(3)
        dd = m_opt_w.group(4)
        return f"20{yy}-{m_chars.get(m_char, '01')}-{dd}"
    elif m_fut_w:
        yy = m_fut_w.group(2)
        m_char = m_fut_w.group(3)
        dd = m_fut_w.group(4)
        return f"20{yy}-{m_chars.get(m_char, '01')}-{dd}"
    elif m_opt:
        yy = m_opt.group(2)
        mon = m_opt.group(3).upper()
        mm = months.get(mon)
        if mm:
            year = 2000 + int(yy)
            month = int(mm)
            month_days = calendar.monthcalendar(year, month)
            thursdays = []
            for week in month_days:
                day = week[3]
                if day > 0:
                    thursdays.append(day)
            last_thurs = thursdays[-1]
            return f"{year}-{mm}-{last_thurs:02d}"
    elif m_fut:
        yy = m_fut.group(2)
        mon = m_fut.group(3).upper()
        mm = months.get(mon)
        if mm:
            year = 2000 + int(yy)
            name = m_fut.group(1).upper()
            if name in ("NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"):
                from datetime import date

                from config.symbol_classes import get_futures_expiry

                fut_exp = get_futures_expiry(name, ref_date=date(year, int(mm), 1))
                if fut_exp:
                    return fut_exp

            month = int(mm)
            month_days = calendar.monthcalendar(year, month)
            thursdays = []
            for week in month_days:
                day = week[3]
                if day > 0:
                    thursdays.append(day)
            last_thurs = thursdays[-1]
            return f"{year}-{mm}-{last_thurs:02d}"

    return None


def parse_tradingsymbol(tsym: str) -> dict:
    """Parse tradingsymbol into {symbol, option_type, strike, expiry}.

    Handles:
    - Weekly options: NIFTY24O1025000CE -> symbol=NIFTY, option_type=CE, strike=25000.0, expiry=2024-10-10
    - Monthly options: NIFTY24OCT25000CE -> symbol=NIFTY, option_type=CE, strike=25000.0, expiry=...
    - Futures: NIFTY24OCTFUT / NIFTY24O10FUT -> symbol=NIFTY, option_type=FUT, strike=0.0
    - Commodity futures/options: NATURALGAS24NOVFUT / NATURALGAS24NOV250CE
    """
    if not tsym:
        return {"symbol": "", "option_type": "FUT", "strike": 0.0, "expiry": ""}
    tsym = tsym.upper().strip()

    # 1. Fast cache lookup if instrument cache is loaded with full contract metadata
    cached_meta = _TRADINGSYMBOL_INDEX.get(tsym)
    if cached_meta:
        exp = cached_meta.get("expiry")
        exp_str = exp.strftime("%Y-%m-%d") if hasattr(exp, "strftime") else str(exp or "")
        inst_name = cached_meta.get("name") or cached_meta.get("symbol") or ""
        inst_otype = cached_meta.get("instrument_type") or cached_meta.get("option_type") or ""
        inst_strike = cached_meta.get("strike")
        if inst_name and inst_otype and (exp_str or inst_otype == "FUT") and inst_strike is not None:
            return {
                "symbol": inst_name,
                "option_type": inst_otype,
                "strike": float(inst_strike),
                "expiry": exp_str,
                "instrument_token": cached_meta.get("instrument_token"),
                "lot_size": cached_meta.get("lot_size"),
                "tick_size": cached_meta.get("tick_size", 0.05),
            }

    def _with_meta(parsed: dict) -> dict:
        if cached_meta:
            for k in ("instrument_token", "lot_size", "tick_size"):
                if cached_meta.get(k) is not None and k not in parsed:
                    parsed[k] = cached_meta[k]
        return parsed

    m_chars = {
        "1": "01", "2": "02", "3": "03", "4": "04", "5": "05", "6": "06",
        "7": "07", "8": "08", "9": "09", "O": "10", "N": "11", "D": "12",
    }

    # 2. Weekly options pattern: NIFTY24O1025000CE or SENSEX24O1078000PE
    m_opt_w = re.match(r"^([A-Z\-]+)(\d{2})([0-9OND])(\d{2})(\d+(?:\.\d+)?)(CE|PE)$", tsym)
    if m_opt_w:
        sym = m_opt_w.group(1)
        yy = m_opt_w.group(2)
        m_char = m_opt_w.group(3)
        dd = m_opt_w.group(4)
        strike = float(m_opt_w.group(5))
        ot = m_opt_w.group(6)
        exp = f"20{yy}-{m_chars.get(m_char, '01')}-{dd}"
        return _with_meta({"symbol": sym, "option_type": ot, "strike": strike, "expiry": exp})

    # 3. Monthly options pattern: NIFTY24OCT25000CE or NATURALGAS24NOV250CE
    m_opt_m = re.match(r"^([A-Z\-]+)(\d{2})([A-Z]{3})(\d+(?:\.\d+)?)(CE|PE)$", tsym)
    if m_opt_m:
        sym = m_opt_m.group(1)
        strike = float(m_opt_m.group(4))
        ot = m_opt_m.group(5)
        exp = get_expiry_for_tradingsymbol(tsym) or ""
        return _with_meta({"symbol": sym, "option_type": ot, "strike": strike, "expiry": exp})

    # 4. Weekly futures pattern
    m_fut_w = re.match(r"^([A-Z\-]+)(\d{2})([0-9OND])(\d{2})(?:FUT)?$", tsym)
    if m_fut_w:
        sym = m_fut_w.group(1)
        yy = m_fut_w.group(2)
        m_char = m_fut_w.group(3)
        dd = m_fut_w.group(4)
        exp = f"20{yy}-{m_chars.get(m_char, '01')}-{dd}"
        return _with_meta({"symbol": sym, "option_type": "FUT", "strike": 0.0, "expiry": exp})

    # 5. Monthly futures pattern
    m_fut = re.match(r"^([A-Z\-]+)(\d{2})([A-Z]{3})(?:FUT)?$", tsym)
    if m_fut:
        sym = m_fut.group(1)
        exp = get_expiry_for_tradingsymbol(tsym) or ""
        return _with_meta({"symbol": sym, "option_type": "FUT", "strike": 0.0, "expiry": exp})

    # Fallback
    ot = "FUT"
    if tsym.endswith("CE"):
        ot = "CE"
    elif tsym.endswith("PE"):
        ot = "PE"
    return _with_meta({"symbol": tsym, "option_type": ot, "strike": 0.0, "expiry": ""})


def resolve_instrument(
    symbol: str, expiry: str, strike: float, option_type: str
) -> dict | None:
    """
    Lookup instrument details from cache.
    expiry: YYYY-MM-DD
    """
    symbol = symbol.upper()
    option_type = option_type.upper()

    if not _instrument_cache_is_ready():
        try:
            from config.runtime_config import is_broker_trade_enabled
            if is_broker_trade_enabled():
                from src.engine.live_trading import get_kite_client

                kite = get_kite_client()
                if kite:
                    log.info(
                        "[resolver] Cache not ready during resolve. Fetching instruments synchronously..."
                    )
                    fetch_and_cache_instruments(kite)
        except Exception as e:
            log.warning("[resolver] Failed to auto-initialize cache: %s", e)

    # 0. Check if symbol is already a full tradingsymbol (e.g. SENSEX2672376800PE) — O(1) index lookup
    if symbol in _TRADINGSYMBOL_INDEX:
        return _TRADINGSYMBOL_INDEX[symbol]

    # Extract base symbol if full tradingsymbol was passed as symbol
    base_sym = symbol
    for known_base in ("NATURALGAS", "CRUDEOIL", "BANKNIFTY", "MIDCPNIFTY", "FINNIFTY", "NIFTY", "SENSEX", "GOLD", "SILVER"):
        if symbol.startswith(known_base):
            base_sym = known_base
            break

    key = (base_sym, expiry, float(strike), option_type)

    res = _INSTRUMENT_CACHE.get(key)
    if res:
        return res

    # Fallback search if exact key lookup fails (e.g., missing expiry or futures strike mismatch)
    matching_keys = []
    # For FUT: match any strike (Kite stores FUT with strike=0 but some calls pass non-zero)
    # For options: match the requested strike
    target_strike = float(strike)
    for k, val in _INSTRUMENT_CACHE.items():
        # k is (name, exp_str, strike_val, otype)
        if k[0] == symbol and k[3] == option_type:
            if option_type == "FUT":
                # FUT: ignore strike entirely — any expiry match is valid
                matching_keys.append((k, val))
            elif abs(k[2] - target_strike) < 0.01:
                matching_keys.append((k, val))

    if matching_keys:
        # Sort matching expiries to find nearest future/today contract
        today_str = datetime.now().strftime("%Y-%m-%d")
        future_matches = [m for m in matching_keys if m[0][1] >= today_str]
        if not future_matches:
            future_matches = matching_keys
        # Sort by expiry string ascending
        future_matches.sort(key=lambda m: m[0][1])
        best_k, best_val = future_matches[0]
        if expiry and best_k[1] != expiry:
            log.warning(
                "[resolver] Fallback selected different expiry (%s) than requested (%s) for %s strike %g %s",
                best_k[1],
                expiry,
                symbol,
                strike,
                option_type,
            )
        else:
            log.debug(
                "[resolver] Resolved %s (%s, %g, %s) via cache search fallback (found expiry: %s)",
                symbol,
                expiry,
                strike,
                option_type,
                best_k[1],
            )
        return best_val

    now = time.time()
    last = _CACHE_MISS_WARNED.get(key) or 0.0
    if (now - float(last)) > _CACHE_MISS_WARN_TTL_SEC:
        log.warning(
            "Instrument not found in cache for %s. Generating fallback tradingsymbol. Consider manual cache refresh or check Kite API status.",
            key,
        )
        _CACHE_MISS_WARNED[key] = now

    # Trigger a background cache refresh if Kite available and haven't recently refreshed
    global _LAST_MISS_REFRESH_TS
    if (now - float(_LAST_MISS_REFRESH_TS)) > _MISS_REFRESH_INTERVAL_SEC:
        _LAST_MISS_REFRESH_TS = now
        try:
            from config.runtime_config import is_broker_trade_enabled
            if is_broker_trade_enabled():
                import threading

                from src.engine.live_trading import get_kite_client

                kite = get_kite_client()
                if kite and not _REFRESH_IN_PROGRESS:
                    log.info(
                        "[resolver] Cache miss triggered background instrument refresh..."
                    )
                    threading.Thread(
                        target=fetch_and_cache_instruments,
                        args=(kite,),
                        daemon=True,
                        name="instrument-cache-miss-refresh",
                    ).start()
        except Exception as e:
            log.debug("[resolver] Cache miss refresh error: %s", e)

    fallback_tsym = generate_fallback_tradingsymbol(symbol, expiry, strike, option_type)
    return {
        "tradingsymbol": fallback_tsym,
        "instrument_token": None,
        "lot_size": None,
        "tick_size": 0.05,
    }


def generate_fallback_tradingsymbol(
    symbol: str, expiry_str: str, strike: float, option_type: str
) -> str:
    """
    Generate offline fallback tradingsymbol based on standard NFO/BFO and MCX naming rules.
    expiry_str: YYYY-MM-DD
    """
    symbol = symbol.upper()
    option_type = option_type.upper()
    try:
        exp_date = datetime.strptime(expiry_str, "%Y-%m-%d")
    except ValueError:
        return f"{symbol}_{expiry_str}_{strike}_{option_type}"

    yy = exp_date.strftime("%y")  # 2 digits

    if symbol in ("NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"):
        mon_letters = exp_date.strftime("%b").upper()  # e.g. JUN
        if option_type == "FUT":
            return f"{symbol}{yy}{mon_letters}FUT"
        else:
            strike_str = str(int(strike))
            return f"{symbol}{yy}{mon_letters}{strike_str}{option_type}"

    import calendar

    month_days = calendar.monthcalendar(exp_date.year, exp_date.month)
    thursdays = []
    for week in month_days:
        day = week[3]
        if day > 0:
            thursdays.append(day)
    last_thurs = thursdays[-1]

    is_monthly = exp_date.day == last_thurs

    if option_type == "FUT":
        mon_letters = exp_date.strftime("%b").upper()
        return f"{symbol}{yy}{mon_letters}FUT"

    if is_monthly:
        mon_letters = exp_date.strftime("%b").upper()
        strike_str = str(int(strike))
        return f"{symbol}{yy}{mon_letters}{strike_str}{option_type}"
    else:
        m_chars = {
            1: "1",
            2: "2",
            3: "3",
            4: "4",
            5: "5",
            6: "6",
            7: "7",
            8: "8",
            9: "9",
            10: "O",
            11: "N",
            12: "D",
        }
        m_char = m_chars[exp_date.month]
        dd = exp_date.strftime("%d")
        strike_str = str(int(strike))
        return f"{symbol}{yy}{m_char}{dd}{strike_str}{option_type}"
