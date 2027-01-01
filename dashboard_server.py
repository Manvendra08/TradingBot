"""
NSEBOT FastAPI Dashboard Server
Run: python dashboard_server.py
Deps: pip install fastapi uvicorn
No pandas required.
"""

import json
import logging
import os
import re
import socket as _socket
import sqlite3
import subprocess
import threading
import time
import sys
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
import urllib3
urllib3.util.connection.allowed_gai_family = lambda: __import__("socket").AF_INET
from src.engine.intelligence import IntelligenceResult

# ── Resolve project root so imports work regardless of cwd ────────────────
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# BUG-C06 FIX: Define DATA_DIR so ops-incidents endpoint can locate ops_agent.db
DATA_DIR = ROOT / "data"

try:
    from config.runtime_config import (
        ALLOWED_SCAN_FREQUENCIES,
        MAX_SCAN_FREQUENCY,
        MIN_SCAN_FREQUENCY,
        get_scan_frequency_mcx,
        get_scan_frequency_minutes,
        get_scan_frequency_nse,
        set_scan_frequency_mcx,
        set_scan_frequency_minutes,
        set_scan_frequency_nse,
    )
    from config.settings import DB_PATH, LOT_SIZES, WATCH_SYMBOLS
except ImportError:
    DB_PATH = ROOT / "data" / "nsebot.db"
    WATCH_SYMBOLS = ["NIFTY", "BANKNIFTY", "SENSEX", "NATURALGAS", "CRUDEOIL"]
    ALLOWED_SCAN_FREQUENCIES = [5, 15, 30, 60, 180, 1440]
    MIN_SCAN_FREQUENCY = 5
    MAX_SCAN_FREQUENCY = 1440
    LOT_SIZES = {
        "NIFTY": 65,
        "BANKNIFTY": 30,
        "FINNIFTY": 60,
        "MIDCPNIFTY": 75,
        "SENSEX": 20,
        "NATURALGAS": 1250,
        "CRUDEOIL": 100,
        "GOLD": 100,
        "SILVER": 30,
    }

    def get_scan_frequency_minutes() -> int:
        return 5

    def set_scan_frequency_minutes(minutes: int) -> int:
        return int(minutes)


try:
    import secrets

    import uvicorn
    from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
    from fastapi.responses import HTMLResponse, JSONResponse
    from fastapi.security import HTTPBasic, HTTPBasicCredentials
except ImportError:
    print("[ERROR] Run: python -m pip install fastapi uvicorn")
    sys.exit(1)


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        import anyio.to_thread

        limiter = anyio.to_thread.current_default_thread_limiter()
        limiter.total_tokens = 15
        log.info(
            "Startup: Limited AnyIO default thread pool capacity to 15 to prevent thread/memory exhaustion"
        )
    except Exception as exc:
        log.warning("Could not set AnyIO thread pool limit: %s", exc)

    host = os.environ.get("HOST", "127.0.0.1")
    try:
        from config.runtime_config import load_runtime_config
        if not load_runtime_config().get("dashboard_auth_enabled", True) and host not in {"127.0.0.1", "::1"}:
            log.warning(
                "Startup: dashboard_auth_enabled=false but dashboard is bound to %s; this exposes trading controls without authentication",
                host,
            )
    except Exception as exc:
        log.warning("Could not evaluate dashboard auth startup guard: %s", exc)

    # Warm up instrument cache at startup so resolve_instrument() doesn't miss
    import threading

    def _warmup_instrument_cache():
        try:
            from src.engine.symbol_resolver import (
                _instrument_cache_is_ready,
                fetch_and_cache_instruments,
            )

            if _instrument_cache_is_ready():
                return
            from src.engine.live_trading import get_kite_client

            kite = get_kite_client()
            if kite:
                log.info("[startup] Warming up instrument cache in background...")
                fetch_and_cache_instruments(kite)
            else:
                log.info(
                    "[startup] Kite not connected; instrument cache warm-up skipped."
                )
        except Exception as exc:
            log.warning("[startup] Instrument cache warm-up failed: %s", exc)

    threading.Thread(
        target=_warmup_instrument_cache, daemon=True, name="instrument-cache-warmup"
    ).start()

    yield


app = FastAPI(title="NSEBOT Dashboard API", lifespan=lifespan)
log = logging.getLogger("nsebot.dashboard")


@app.exception_handler(Exception)
async def _api_json_exception_handler(request: Request, exc: Exception):
    """Return structured JSON instead of plain-text 500s for API routes."""
    path = request.url.path or ""
    if path.startswith("/api/") or path.startswith("/v1/"):
        log.exception("Unhandled API error on %s %s: %s", request.method, path, exc)
        return JSONResponse(
            {"ok": False, "error": str(exc) or "Internal server error"},
            status_code=500,
        )
    raise exc

security = HTTPBasic(auto_error=False)


def authenticate(credentials: HTTPBasicCredentials = Depends(security)):
    import secrets

    from fastapi import HTTPException, status

    from config.runtime_config import load_runtime_config

    runtime_config = load_runtime_config()

    # If authentication is disabled explicitly, bypass credentials check
    if not runtime_config.get("dashboard_auth_enabled", True):
        return "anonymous"

    # Authentication is enabled, check credentials
    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Basic"},
        )

    from config.settings import DASHBOARD_PASSWORD, DASHBOARD_USERNAME

    if not DASHBOARD_USERNAME or not DASHBOARD_PASSWORD:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Dashboard credentials are not configured",
        )

    correct_username = secrets.compare_digest(credentials.username or "", DASHBOARD_USERNAME)
    correct_password = secrets.compare_digest(credentials.password or "", DASHBOARD_PASSWORD)
    if not (correct_username and correct_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials.username


# Graceful Disconnect Middleware to suppress noisy ASGI connection reset tracebacks
try:
    from starlette.exceptions import ClientDisconnect
except ImportError:

    class ClientDisconnect(Exception):
        pass


try:
    import anyio

    _DISCONNECT_ERRORS = (
        ConnectionResetError,
        OSError,
        ClientDisconnect,
        anyio.BrokenResourceError,
        anyio.EndOfStream,
    )
except Exception:
    _DISCONNECT_ERRORS = (ConnectionResetError, OSError, ClientDisconnect)


class GracefulDisconnectMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message):
            try:
                await send(message)
            except _DISCONNECT_ERRORS:
                pass

        try:
            await self.app(scope, receive, send_wrapper)
        except _DISCONNECT_ERRORS:
            pass


app.add_middleware(GracefulDisconnectMiddleware)

# Same-origin dashboard needs no wildcard CORS; allow explicit origins only via env if needed
_cors_origins = [o.strip() for o in os.environ.get("DASHBOARD_CORS_ORIGINS", "").split(",") if o.strip()]
if _cors_origins:
    from starlette.middleware.cors import CORSMiddleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )


try:
    from src.engine.intelligence import generate_intelligence
except Exception:
    generate_intelligence = None

try:
    from src.fetchers.chart_fetcher import get_chart_fetcher
except Exception:
    get_chart_fetcher = None

_SCANX_HEATMAP_API = "https://ow-scanx-analytics.dhan.co/customscan/fetchdt"
_SCANX_INDEX_IDS = {"NIFTY": "13", "BANKNIFTY": "25"}
_EXT_CACHE: dict[str, dict] = {}
_MCX_SYMBOLS = {"NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"}

# ── DB helper ─────────────────────────────────────────────────────────────


def _db():
    # BUG-H05 FIX: Use read-only SQLite connection for dashboard reads to prevent
    # WAL lock contention with the main bot process during high-frequency polling.
    try:
        from config.settings import DB_PATH as settings_db_path

        db_p = settings_db_path
    except ImportError:
        db_p = DB_PATH
    try:
        db_uri = Path(db_p).as_uri() + "?mode=ro"
        conn = sqlite3.connect(db_uri, uri=True, timeout=10.0)
    except Exception:
        # Fallback to writable connection if read-only fails (e.g., file not yet created)
        conn = sqlite3.connect(db_p)
    conn.row_factory = sqlite3.Row
    return conn


def _db_writable():
    """Get a writable database connection for mutating operations."""
    try:
        from config.settings import DB_PATH as settings_db_path

        db_p = settings_db_path
    except ImportError:
        db_p = DB_PATH
    conn = sqlite3.connect(db_p, timeout=30.0)
    conn.execute("PRAGMA busy_timeout = 60000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.row_factory = sqlite3.Row
    return conn


def _q(sql: str, params: tuple = ()):
    conn = None
    try:
        conn = _db()
        with conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
    except Exception:
        raise
    finally:
        if conn is not None:
            conn.close()


def _cache_get(key: str, ttl_sec: int):
    item = _EXT_CACHE.get(key)
    if not item:
        return None
    if time.time() - float(item.get("ts") or 0) > ttl_sec:
        return None
    return item.get("data")


def _cache_set(key: str, data):
    _EXT_CACHE[key] = {"ts": time.time(), "data": data}
    return data


def _latest_snapshot_rows(symbol: str) -> list[dict]:
    symbols = _matching_symbols(symbol)
    placeholders, params = _in_clause(symbols)
    rows = _q(
        f"""
        SELECT * FROM option_chain_snapshots
        WHERE symbol IN ({placeholders}) AND fetched_at=(
            SELECT MAX(fetched_at) FROM option_chain_snapshots WHERE symbol IN ({placeholders})
        )
        ORDER BY strike
        """,
        (*params, *params),
    )
    return rows


def _latest_underlying_rows(symbol: str, n: int = 2) -> list[dict]:
    symbols = _matching_symbols(symbol)
    placeholders, params = _in_clause(symbols)
    rows = _q(
        f"SELECT fetched_at, price FROM underlying_price WHERE symbol IN ({placeholders}) ORDER BY fetched_at DESC LIMIT ?",
        (*params, int(n)),
    )
    return rows


def _safe_float(v, default=0.0) -> float:
    try:
        return float(v)
    except Exception:
        return float(default)


def _max_pain(rows: list[dict]) -> float | None:
    ce_map = {
        float(r["strike"]): int(r.get("oi") or 0)
        for r in rows
        if r.get("option_type") == "CE"
    }
    pe_map = {
        float(r["strike"]): int(r.get("oi") or 0)
        for r in rows
        if r.get("option_type") == "PE"
    }
    strikes = sorted(set(ce_map) | set(pe_map))
    if not strikes:
        return None
    best = None
    best_strike = None
    for cand in strikes:
        pain = sum((cand - s) * oi for s, oi in ce_map.items() if cand > s)
        pain += sum((s - cand) * oi for s, oi in pe_map.items() if cand < s)
        if best is None or pain < best:
            best = pain
            best_strike = cand
    return best_strike


def _chain_context(
    rows: list[dict], underlying: float, prev_underlying: float | None
) -> dict:
    ce_rows = [r for r in rows if r.get("option_type") == "CE"]
    pe_rows = [r for r in rows if r.get("option_type") == "PE"]
    strikes = sorted(
        {float(r.get("strike") or 0) for r in rows if r.get("strike") is not None}
    )
    atm = (
        min(strikes, key=lambda s: abs(s - underlying))
        if strikes and underlying > 0
        else (strikes[0] if strikes else None)
    )

    total_ce_oi = sum(int(r.get("oi") or 0) for r in ce_rows)
    total_pe_oi = sum(int(r.get("oi") or 0) for r in pe_rows)
    ce_oi_change = sum(int(r.get("oi_change") or 0) for r in ce_rows)
    pe_oi_change = sum(int(r.get("oi_change") or 0) for r in pe_rows)
    try:
        pcr = (total_pe_oi / total_ce_oi) if total_ce_oi else None
    except (ZeroDivisionError, TypeError, ValueError):
        pcr = None

    support = None
    resistance = None
    if pe_rows:
        below = [
            r
            for r in pe_rows
            if r.get("strike") is not None and float(r["strike"]) <= underlying
        ]
        support = float(
            max((below or pe_rows), key=lambda r: int(r.get("oi") or 0))["strike"]
        )
    if ce_rows:
        above = [
            r
            for r in ce_rows
            if r.get("strike") is not None and float(r["strike"]) >= underlying
        ]
        resistance = float(
            max((above or ce_rows), key=lambda r: int(r.get("oi") or 0))["strike"]
        )
    if (
        support is not None
        and resistance is not None
        and support >= resistance
        and strikes
    ):
        lower = [s for s in strikes if s < underlying]
        upper = [s for s in strikes if s > underlying]
        if lower:
            support = lower[-1]
        if upper:
            resistance = upper[0]

    price_change_pct = None
    if prev_underlying and prev_underlying != 0 and underlying > 0:
        price_change_pct = round(
            (underlying - prev_underlying) / abs(prev_underlying) * 100, 4
        )

    return {
        "underlying": underlying,
        "price_change_pct": price_change_pct,
        "total_ce_oi": total_ce_oi,
        "total_pe_oi": total_pe_oi,
        "ce_oi_change": ce_oi_change,
        "pe_oi_change": pe_oi_change,
        "pcr": round(pcr, 4) if pcr is not None else None,
        "atm_strike": atm,
        "max_pain": _max_pain(rows),
        "support": support,
        "resistance": resistance,
    }


def _chart_payload(symbol: str, underlying: float) -> dict:
    key = f"chart:{symbol.upper()}"
    cached = _cache_get(key, 240)
    if cached is not None:
        return cached
    if get_chart_fetcher is None:
        return {}
    try:
        payload = get_chart_fetcher().fetch(symbol, reference_price=underlying) or {}
        slim = {}
        for tf in ("1h", "3h"):
            tf_data = payload.get(tf)
            if isinstance(tf_data, dict):
                slim[tf] = {
                    "sentiment": str(tf_data.get("sentiment") or "NEUTRAL").upper(),
                    "ohlc": tf_data.get("ohlc") or {},
                }
        return _cache_set(key, slim)
    except Exception as exc:
        log.warning("chart payload failed for %s: %s", symbol, exc)
        return {}


def _synthetic_chart_payload(symbol: str) -> dict:
    """
    Build fallback 1H/3H sentiments from underlying_price history.
    Used when external chart payload is unavailable.
    """
    symbols = _matching_symbols(symbol)
    placeholders, params = _in_clause(symbols)
    rows = _q(
        f"SELECT fetched_at, price FROM underlying_price WHERE symbol IN ({placeholders}) ORDER BY fetched_at",
        params,
    )
    if len(rows) < 2:
        return {}

    try:
        latest_ts = datetime.fromisoformat(str(rows[-1]["fetched_at"]))
    except Exception:
        return {}

    def _window(tf_min: int) -> dict | None:
        cutoff = latest_ts - timedelta(minutes=tf_min)
        in_window = []
        for r in rows:
            try:
                ts = datetime.fromisoformat(str(r["fetched_at"]))
            except Exception:
                continue
            if ts >= cutoff:
                in_window.append(r)
        if len(in_window) < 2:
            in_window = rows[-2:]
        if len(in_window) < 2:
            return None
        o = _safe_float(in_window[0].get("price"), 0.0)
        c = _safe_float(in_window[-1].get("price"), 0.0)
        h = max(_safe_float(x.get("price"), 0.0) for x in in_window)
        l = min(_safe_float(x.get("price"), 0.0) for x in in_window)
        sentiment = "NEUTRAL"
        if c > o:
            sentiment = "BULLISH"
        elif c < o:
            sentiment = "BEARISH"
        return {
            "sentiment": sentiment,
            "ohlc": {
                "open": round(o, 2),
                "high": round(h, 2),
                "low": round(l, 2),
                "close": round(c, 2),
            },
        }

    out = {}
    h1 = _window(60)
    h3 = _window(180)
    if h1:
        out["1h"] = h1
    if h3:
        out["3h"] = h3
    return out


def _dir_label(score: float) -> str:
    if score >= 0.35:
        return "BULLISH"
    if score <= -0.35:
        return "BEARISH"
    return "MIXED"


def _fetch_symbol_news(symbol: str) -> dict:
    """Fetch cached or live Tier-1 news & sentiment for a symbol (10-min dashboard cache)."""
    sym_parts = (symbol or "").upper().strip().split()
    sym = sym_parts[0] if sym_parts else ""
    if not sym:
        return {"items": [], "count_24h": 0, "current_news_direction": "MIXED", "potential_news_direction": "MIXED"}
    cache_key = f"symbol_news:{sym}"
    cached = _cache_get(cache_key, 600)
    if cached is not None:
        return cached
    try:
        from src.services.news_worker import get_cached_news_sentiment
        from src.fetchers.news_fetcher import fetch_news

        data = get_cached_news_sentiment(sym) or {}
        age_min = data.get("age_minutes")
        if not data.get("items") or (age_min is not None and age_min > 120):
            fresh = fetch_news(sym) or {}
            if fresh.get("items") or not data.get("items"):
                data = fresh
        day_score = _safe_float(data.get("news_score_day"), 0.0)
        cur_score = _safe_float(data.get("news_score_current"), 0.0)
        out = {
            "items": list(data.get("items") or []),
            "count_24h": int(data.get("count_24h") or 0),
            "current_news_direction": data.get("current_news_direction") or _dir_label(cur_score),
            "potential_news_direction": _dir_label(day_score),
            "news_score_current": round(cur_score, 3),
            "news_score_day": round(day_score, 3),
        }
        return _cache_set(cache_key, out)
    except Exception as exc:
        log.warning("news fetch failed for %s: %s", sym, exc)
        return {
            "items": [],
            "count_24h": 0,
            "current_news_direction": "MIXED",
            "potential_news_direction": "MIXED",
        }


def _fetch_natgas_news() -> dict:
    return _fetch_symbol_news("NATURALGAS")


def _fetch_scanx_heatmap(symbol: str) -> dict:
    sym = symbol.upper()
    if sym not in _SCANX_INDEX_IDS:
        return {}
    key = f"heatmap:{sym}"
    cached = _cache_get(key, 300)
    if cached is not None:
        return cached
    idx_id = _SCANX_INDEX_IDS[sym]
    payload = {
        "data": {
            "params": [
                {"field": "idxlist.Indexid", "op": "", "val": idx_id},
                {"field": "Exch", "op": "", "val": "NSE"},
            ],
            "logic_op": "AND",
            "fields": [
                "Mcap",
                "Pe",
                "Pb",
                "Volume",
                "AvgVol1week",
                "AvgVol1mon",
                "PPerchange",
                "PricePerchng1week",
                "PricePerchng1mon",
                "PricePerchng3mon",
                "PricePerchng6mon",
                "PricePerchng1year",
                "PricePerchng5year",
                "Sym",
                "Sector",
                "PChange",
                "Sid",
                "Exch",
                "Isin",
                "DispSym",
            ],
            "count": 500,
            "sort": "Mcap",
            "sorder": "desc",
        }
    }
    # BUG-M7 FIX: Always verify SSL - never disable SSL verification.
    # Disabling SSL verify is a security concern and may leak data to MITM.
    # If SSL fails, the request should fail rather than expose data.
    rows = []
    last_exc = None
    for attempt in range(3):
        try:
            res = requests.post(
                _SCANX_HEATMAP_API,
                json=payload,
                timeout=15,
                verify=True,  # BUG-M7 FIX: Always verify SSL
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            )
            res.raise_for_status()
            body = res.json() if res.content else {}
            data = body.get("data") if isinstance(body, dict) else []
            rows = data if isinstance(data, list) else []
            last_exc = None
            break
        except Exception as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))

    try:
        if last_exc is not None:
            raise last_exc
        adv = 0
        dec = 0
        total_mcap = 0.0
        weighted = 0.0
        for r in rows:
            pch = _safe_float(r.get("PPerchange"), 0.0)
            mcap = _safe_float(r.get("Mcap"), 0.0)
            if pch > 0:
                adv += 1
            elif pch < 0:
                dec += 1
            if mcap > 0:
                total_mcap += mcap
                weighted += pch * mcap
        wm = weighted / total_mcap if total_mcap > 0 else 0.0
        top = sorted(
            rows, key=lambda x: abs(_safe_float(x.get("PPerchange"), 0.0)), reverse=True
        )[:8]
        out = {
            "total": len(rows),
            "adv": adv,
            "dec": dec,
            "weighted_change": round(wm, 3),
            "heatmap_direction": _dir_label(wm / 1.5 if wm else 0.0),
            "top_moves": [
                {
                    "symbol": str(r.get("Sym") or ""),
                    "name": str(r.get("DispSym") or ""),
                    "pchange": round(_safe_float(r.get("PPerchange"), 0.0), 3),
                }
                for r in top
            ],
        }
        return _cache_set(key, out)
    except Exception as exc:
        log.warning("scanx heatmap fetch failed for %s: %s", sym, exc)
        return {
            "total": 0,
            "adv": 0,
            "dec": 0,
            "weighted_change": 0.0,
            "heatmap_direction": "MIXED",
            "top_moves": [],
        }


def _parse_intel_fields(raw) -> dict:
    # Fast-path: IntelligenceResult has all fields natively (Phase 3)
    if isinstance(raw, IntelligenceResult):
            summary_lines = [
                x
                for x in [
                    f"Verdict: {raw.verdict_label}",
                    f"Confidence: {raw.confidence}%",
                    raw.action_plan,
                    raw.risk_note,
                    f"Trend: {raw.trend}" if raw.trend else "",
                ]
                if x
            ]
            return {
                "verdict": raw.verdict_label,
                "confidence": raw.confidence,
                "action": raw.action_plan,
                "warning": raw.risk_note,
                "trend": raw.trend,
                "summary_lines": summary_lines,
            }
    # Legacy: parse from Telegram text string
    text = str(raw or "")
    verdict = "UNKNOWN"
    confidence = 0
    trend = ""
    action = ""
    warning = ""
    m = re.search(r"\*Verdict:\s*([^\*]+)\*", text)
    if m:
        verdict = m.group(1).strip()
    m = re.search(r"Confidence:\s*([0-9]{1,3})%", text)
    if m:
        confidence = int(m.group(1))
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("- Action Plan:"):
            action = s.split(":", 1)[1].strip()
        elif s.startswith("- Critical Warning:"):
            warning = s.split(":", 1)[1].strip()
        elif "Broader Trend:" in s:
            trend = s.split(":", 1)[1].strip().strip("*")
    summary_lines = [
        x
        for x in [
            f"Verdict: {verdict}",
            f"Confidence: {confidence}%",
            action,
            warning,
            f"Trend: {trend}" if trend else "",
        ]
        if x
    ]
    return {
        "verdict": verdict,
        "confidence": confidence,
        "action": action,
        "warning": warning,
        "trend": trend,
        "summary_lines": summary_lines,
    }


def _chart_dir_score(chart_payload: dict) -> float:
    score_map = {"BULLISH": 1.0, "BEARISH": -1.0, "NEUTRAL": 0.0}
    vals = []
    for tf in ("1h", "3h"):
        tf_data = chart_payload.get(tf) if isinstance(chart_payload, dict) else None
        if isinstance(tf_data, dict):
            vals.append(
                score_map.get(str(tf_data.get("sentiment") or "NEUTRAL").upper(), 0.0)
            )
    return (sum(vals) / len(vals)) if vals else 0.0


# ── API routes ────────────────────────────────────────────────────────────

# Known valid symbols — filter junk from chrome extension
CANONICAL_SYMBOLS = ["NIFTY", "BANKNIFTY", "SENSEX", "NATURALGAS", "CRUDEOIL"]

_CANONICAL_SET = set(CANONICAL_SYMBOLS)
_ALIASES = {
    "NIFTY 50": "NIFTY",
    "NIFTY50": "NIFTY",
    "HDFC BANK": "HDFCBANK",
}


def _canonical_symbol(symbol: str | None) -> str:
    s = str(symbol or "").upper().strip()
    if not s:
        return ""
    if s in _ALIASES:
        return _ALIASES[s]
    first = s.split()[0]
    if first in _CANONICAL_SET:
        return first
    return s


def _matching_symbols(symbol: str) -> list[str]:
    canonical = _canonical_symbol(symbol)
    if not canonical:
        return [symbol]
    # Fast path: use known watched symbols and aliases without scanning million-row snapshot table
    valid_symbols = set(CANONICAL_SYMBOLS) | set(WATCH_SYMBOLS)
    matches = [s for s in valid_symbols if _canonical_symbol(s) == canonical]
    return sorted(matches) or [canonical]


def _in_clause(values: list[str]) -> tuple[str, tuple]:
    return ",".join("?" for _ in values), tuple(values)


@app.get("/api/symbols")
def get_symbols():
    rows = _q("SELECT DISTINCT symbol FROM option_chain_snapshots ORDER BY symbol")
    configured = [_canonical_symbol(s) for s in WATCH_SYMBOLS]
    from_db = [_canonical_symbol(r["symbol"]) for r in rows]
    seen = set()
    out = []
    for sym in [*configured, *CANONICAL_SYMBOLS, *from_db]:
        if sym in _CANONICAL_SET and sym not in seen:
            out.append(sym)
            seen.add(sym)
    return out


@app.get("/api/meta")
def get_meta(symbol: str):
    symbols = _matching_symbols(symbol)
    placeholders, params = _in_clause(symbols)
    rows = _q(
        "SELECT MAX(fetched_at) AS last_fetch, COUNT(DISTINCT fetched_at) AS snapshots "
        f"FROM option_chain_snapshots WHERE symbol IN ({placeholders})",
        params,
    )
    return rows[0] if rows else {}


@app.get("/api/price")
def get_price(symbol: str, hours: int = 6):
    symbols = _matching_symbols(symbol)
    placeholders, symbol_params = _in_clause(symbols)
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    rows = _q(
        "SELECT fetched_at, price FROM underlying_price "
        f"WHERE symbol IN ({placeholders}) AND fetched_at>=? ORDER BY fetched_at",
        (*symbol_params, cutoff),
    )
    # Fallback: return all data if nothing in window
    if not rows:
        rows = _q(
            "SELECT fetched_at, price FROM underlying_price "
            f"WHERE symbol IN ({placeholders}) ORDER BY fetched_at",
            symbol_params,
        )
    return rows


@app.get("/api/contributors")
def get_contributors_api(index: str = "NIFTY", refresh: bool = False):
    from src.engine.index_contributors import get_index_contributors
    return get_index_contributors(index_name=index, force_refresh=refresh)


@app.get("/api/contributors/heavyweights")
def get_heavyweights_api(refresh: bool = False, limit: int = 5):
    from src.engine.index_contributors import get_heavyweights_history
    # Read-only endpoint: never creates synthetic snapshots on browser fetch
    return get_heavyweights_history(limit=limit)


@app.get("/api/contributors/heavyweights/timeline")
def get_heavyweights_timeline_api(index: str = "NIFTY", day: str = "today", refresh: bool = False):
    from src.engine.index_contributors import get_heavyweights_timeline
    return get_heavyweights_timeline(index_name=index, day_filter=day, force_refresh=refresh)


@app.get("/api/contributors/pro_ai_summary", response_class=JSONResponse)
def get_contributors_pro_ai_summary(index: str = "NIFTY", refresh: bool = False, llm: bool = False):
    """
    Return institutional Pro Trader AI Intelligence briefing for Index Contributors.
    Evaluates institutional footprint, heavyweight concentration, pillar clashes,
    scan delta velocity, and derivatives desk execution playbook.
    """
    from src.engine.contributor_intelligence import generate_pro_trader_intelligence
    result = generate_pro_trader_intelligence(index_name=index, force_refresh=refresh, enable_llm=llm)
    return JSONResponse(result, headers={
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0",
    })


_LIVE_QUOTES_CACHE = {
    "quotes": {},
    "ts": 0.0,
}


def _fetch_live_market_quotes(today_ist_str: str = None) -> dict:
    """Fetch real-time index and commodity quotes.
    Prioritizes Zerodha Kite Connect live quotes.
    Falls back to Yahoo Finance HTTP API.
    Caches results for 10 seconds to prevent outbound throttling.
    """
    now = time.time()
    if now - _LIVE_QUOTES_CACHE["ts"] < 10.0 and _LIVE_QUOTES_CACHE["quotes"]:
        return _LIVE_QUOTES_CACHE["quotes"]

    # 1. Primary: Zerodha Kite Connect live quotes
    try:
        from src.fetchers.kite_fetcher import get_kite_data_client
        kite_client = get_kite_data_client()
        if kite_client.is_authenticated():
            quotes = kite_client.get_market_quotes(
                ["NIFTY", "BANKNIFTY", "SENSEX", "INDIAVIX", "NATURALGAS", "CRUDEOIL"]
            )
            if quotes and "NIFTY" in quotes and "BANKNIFTY" in quotes:
                _LIVE_QUOTES_CACHE["quotes"] = quotes
                _LIVE_QUOTES_CACHE["ts"] = now
                return _LIVE_QUOTES_CACHE["quotes"]
    except Exception as exc:
        log.debug("[dashboard] Kite live market quotes failed: %s", exc)

    import urllib.request
    from concurrent.futures import ThreadPoolExecutor

    IST_TZ = timezone(timedelta(hours=5, minutes=30))
    if not today_ist_str:
        today_ist_str = datetime.now(IST_TZ).strftime("%Y-%m-%d")

    _ticker_map = {
        "NIFTY": "%5ENSEI",
        "BANKNIFTY": "%5ENSEBANK",
        "SENSEX": "%5EBSESN",
        "INDIAVIX": "%5EINDIAVIX",
    }

    def _fetch_single(item):
        s_key, ticker = item
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=5d&interval=1d"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                d = json.loads(resp.read().decode("utf-8"))
                res = d["chart"]["result"][0]
                meta = res.get("meta", {})
                p = meta.get("regularMarketPrice")
                quotes = res.get("indicators", {}).get("quote", [{}])[0]
                closes = quotes.get("close", [])
                timestamps = res.get("timestamp", [])
                prev_close = None
                for ts, c in zip(timestamps, closes):
                    if c is not None:
                        c_date = datetime.fromtimestamp(ts, IST_TZ).strftime("%Y-%m-%d")
                        if c_date < today_ist_str:
                            prev_close = float(c)
                if prev_close is None:
                    prev_close = meta.get("chartPreviousClose") or meta.get("previousClose")
                if p is None and closes:
                    val_closes = [c for c in closes if c is not None]
                    if val_closes:
                        p = val_closes[-1]
                if p is not None and prev_close is not None:
                    return s_key, {"price": float(p), "prev_close": float(prev_close)}
        except Exception:
            pass
        return s_key, None

    res = {}
    try:
        with ThreadPoolExecutor(max_workers=4) as ex:
            fetched = dict(ex.map(_fetch_single, _ticker_map.items()))
            for k, v in fetched.items():
                if v:
                    res[k] = v
    except Exception:
        pass

    if res:
        _LIVE_QUOTES_CACHE["quotes"] = res
        _LIVE_QUOTES_CACHE["ts"] = now
    return _LIVE_QUOTES_CACHE["quotes"]


@app.get("/api/cmps")
@app.get("/api/topbar_cmps")
def get_topbar_cmps():
    symbols = ["NIFTY", "BANKNIFTY", "SENSEX", "NATURALGAS", "CRUDEOIL"]
    today_start = (
        datetime.now(timezone.utc)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .isoformat()
    )
    res = {}
    for sym in symbols:
        # Find latest price
        latest_price = None
        latest_sym = sym
        row = _q(
            "SELECT symbol, price FROM underlying_price WHERE symbol=? ORDER BY fetched_at DESC LIMIT 1",
            (sym,),
        )
        if row:
            latest_price = float(row[0]["price"])
            latest_sym = row[0]["symbol"]
        else:
            row2 = _q(
                "SELECT symbol, price FROM underlying_price WHERE symbol LIKE ? ORDER BY fetched_at DESC LIMIT 20",
                (f"{sym}%",),
            )
            for r in row2:
                if _canonical_symbol(r["symbol"]) == sym:
                    latest_price = float(r["price"])
                    latest_sym = r["symbol"]
                    break

        if latest_price is not None:
            # Find previous close price (last price before today_start UTC)
            prev_price = None
            prev_row = _q(
                "SELECT price FROM underlying_price WHERE symbol=? AND fetched_at < ? ORDER BY fetched_at DESC LIMIT 1",
                (latest_sym, today_start),
            )
            if prev_row:
                prev_price = float(prev_row[0]["price"])
            else:
                # Fallback to general LIKE search
                prev_row2 = _q(
                    "SELECT symbol, price FROM underlying_price WHERE symbol LIKE ? AND fetched_at < ? ORDER BY fetched_at DESC LIMIT 20",
                    (f"{sym}%", today_start),
                )
                for pr in prev_row2:
                    if _canonical_symbol(pr["symbol"]) == sym:
                        prev_price = float(pr["price"])
                        break

            if prev_price is not None and prev_price > 0:
                change = latest_price - prev_price
                pct_change = (change / prev_price) * 100
            else:
                change = 0.0
                pct_change = 0.0

            res[sym] = {
                "price": round(latest_price, 2),
                "change": round(change, 2),
                "pct_change": round(pct_change, 2),
            }
        else:
            res[sym] = None

    # Enrich / reconcile with authoritative live market quotes for indices and commodities
    try:
        live_q = _fetch_live_market_quotes()
        for sym, q in live_q.items():
            if sym in ("NIFTY", "BANKNIFTY", "SENSEX", "NATURALGAS", "CRUDEOIL") and q.get("price") and q.get("prev_close"):
                p = q["price"]
                pc = q["prev_close"]
                chg = q.get("change", p - pc)
                pct = q.get("pct_change", ((p - pc) / pc) * 100 if pc else 0.0)
                res[sym] = {
                    "price": round(p, 2),
                    "change": round(chg, 2),
                    "pct_change": round(pct, 2),
                }
    except Exception:
        pass

    return res


@app.get("/api/oi")
def get_oi(symbol: str):
    symbols = _matching_symbols(symbol)
    placeholders, params = _in_clause(symbols)
    snapshots = _q(
        f"""
        SELECT DISTINCT fetched_at
        FROM option_chain_snapshots
        WHERE symbol IN ({placeholders})
        ORDER BY fetched_at DESC
        LIMIT 2
        """,
        tuple(params),
    )
    if not snapshots:
        return []
    latest_ts = snapshots[0]["fetched_at"]
    rows = _q(
        f"""
        SELECT strike, option_type, oi, oi_change, ltp, iv
        FROM option_chain_snapshots
        WHERE symbol IN ({placeholders}) AND fetched_at=?
        ORDER BY strike
        """,
        (*params, latest_ts),
    )
    # Kite/Shoonya/MCX snapshots often store raw oi_change=0; compute vs previous snapshot
    if rows and all((r.get("oi_change") or 0) == 0 for r in rows) and len(snapshots) > 1:
        prev_ts = snapshots[1]["fetched_at"]
        prev_rows = _q(
            f"""
            SELECT strike, option_type, oi
            FROM option_chain_snapshots
            WHERE symbol IN ({placeholders}) AND fetched_at=?
            """,
            (*params, prev_ts),
        )
        prev_oi_map = {(r["strike"], r["option_type"]): (r.get("oi") or 0) for r in prev_rows}
        for r in rows:
            prev_val = prev_oi_map.get((r["strike"], r["option_type"]))
            if prev_val is not None:
                r["oi_change"] = (r.get("oi") or 0) - prev_val
    return rows


@app.get("/api/pcr")
def get_pcr(symbol: str, hours: int = 6):
    symbols = _matching_symbols(symbol)
    placeholders, symbol_params = _in_clause(symbols)
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    rows = _q(
        f"""
        SELECT fetched_at,
               ROUND(
                 SUM(CASE WHEN option_type='PE' THEN oi ELSE 0 END) * 1.0 /
                 NULLIF(SUM(CASE WHEN option_type='CE' THEN oi ELSE 0 END), 0),
                 3
               ) AS pcr
        FROM option_chain_snapshots
        WHERE symbol IN ({placeholders}) AND fetched_at>=?
        GROUP BY fetched_at
        ORDER BY fetched_at
        """,
        (*symbol_params, cutoff),
    )
    # Fallback: return all data if nothing in window
    if not rows:
        rows = _q(
            f"""
            SELECT fetched_at,
                   ROUND(
                     SUM(CASE WHEN option_type='PE' THEN oi ELSE 0 END) * 1.0 /
                     NULLIF(SUM(CASE WHEN option_type='CE' THEN oi ELSE 0 END), 0),
                     3
                   ) AS pcr
            FROM option_chain_snapshots
            WHERE symbol IN ({placeholders})
            GROUP BY fetched_at
            ORDER BY fetched_at
            """,
            symbol_params,
        )
    return rows


@app.get("/api/alerts")
def get_alerts(symbol: str, limit: int = 100):
    symbols = _matching_symbols(symbol)
    placeholders, params = _in_clause(symbols)
    rows = _q(
        f"SELECT fired_at, alert_type, strike, option_type, expiry, severity, telegram_sent, detail_json "
        f"FROM anomaly_alerts WHERE symbol IN ({placeholders}) ORDER BY fired_at DESC LIMIT ?",
        (*params, limit),
    )
    return rows


@app.get("/api/intelligence_summary")
def get_intelligence_summary(symbol: str):
    sym = _canonical_symbol(symbol)
    rows = _latest_snapshot_rows(sym)
    if not rows:
        return {
            "symbol": sym,
            "available": False,
            "summary_lines": ["No latest scan snapshot available."],
            "news": None,
            "heatmap": None,
        }

    latest_fetch = rows[0].get("fetched_at")
    up_rows = _latest_underlying_rows(sym, n=2)
    underlying = _safe_float((up_rows[0] if up_rows else {}).get("price"), 0.0)
    prev_underlying = (
        _safe_float((up_rows[1] if len(up_rows) > 1 else {}).get("price"), 0.0) or None
    )
    ctx = _chain_context(rows, underlying, prev_underlying)
    chart_payload = _chart_payload(sym, underlying)
    fallback_chart = _synthetic_chart_payload(sym)
    if "1h" not in chart_payload and "1h" in fallback_chart:
        chart_payload["1h"] = fallback_chart["1h"]
    if "3h" not in chart_payload and "3h" in fallback_chart:
        chart_payload["3h"] = fallback_chart["3h"]
    if chart_payload:
        ctx["chart_indicators"] = chart_payload

    symbols = _matching_symbols(sym)
    placeholders, params = _in_clause(symbols)
    alert_rows = _q(
        f"SELECT fired_at, symbol, alert_type, strike, option_type, expiry, detail_json, severity "
        f"FROM anomaly_alerts WHERE symbol IN ({placeholders}) ORDER BY fired_at DESC LIMIT 80",
        params,
    )
    alert_rows = list(reversed(alert_rows))

    intel_text = ""
    if generate_intelligence is not None:
        try:
            intel_text = generate_intelligence(sym, alert_rows, scan_context=ctx) or ""
        except Exception as exc:
            log.warning("intelligence generation failed for %s: %s", sym, exc)
    intel = _parse_intel_fields(intel_text)

    oi_score = 0.0
    ce_chg = _safe_float(ctx.get("ce_oi_change"), 0.0)
    pe_chg = _safe_float(ctx.get("pe_oi_change"), 0.0)
    pcr = _safe_float(ctx.get("pcr"), 0.0)
    if pe_chg > ce_chg:
        oi_score += 0.6
    elif ce_chg > pe_chg:
        oi_score -= 0.6
    if pcr > 1.0:
        oi_score += 0.4
    elif 0 < pcr < 1.0:
        oi_score -= 0.4
    chart_score = _chart_dir_score(chart_payload)

    out = {
        "symbol": sym,
        "available": True,
        "latest_fetch": latest_fetch,
        "summary_lines": intel.get("summary_lines")
        or [f"Verdict: {intel.get('verdict', 'UNKNOWN')}"],
        "verdict": intel.get("verdict", "UNKNOWN"),
        "confidence": int(intel.get("confidence") or 0),
        "trend": intel.get("trend") or "",
        "context": {
            "underlying": ctx.get("underlying"),
            "atm_strike": ctx.get("atm_strike"),
            "pcr": ctx.get("pcr"),
            "support": ctx.get("support"),
            "resistance": ctx.get("resistance"),
            "max_pain": ctx.get("max_pain"),
            "ce_oi_change": ctx.get("ce_oi_change"),
            "pe_oi_change": ctx.get("pe_oi_change"),
            "chart": chart_payload,
        },
        "components": {
            "oi_score": round(oi_score, 3),
            "chart_score": round(chart_score, 3),
        },
        "news": None,
        "heatmap": None,
        "weather": None,
        "market_direction_current": "MIXED",
        "market_direction_potential": "MIXED",
    }

    # Fetch Index Weights Sentiment
    out["index_weights_sentiment"] = None
    if sym in ("NIFTY", "BANKNIFTY", "SENSEX"):
        try:
            from src.engine.index_weights import calculate_index_momentum

            out["index_weights_sentiment"] = calculate_index_momentum(sym)
        except Exception as exc:
            log.warning(
                "failed to calculate index weights momentum for %s: %s", sym, exc
            )

    if sym == "NATURALGAS":
        news = _fetch_natgas_news()
        news_cur = _safe_float(news.get("news_score_current"), 0.0)
        news_day = _safe_float(news.get("news_score_day"), 0.0)
        current_score = (news_cur * 0.60) + (oi_score * 0.25) + (chart_score * 0.15)
        potential_score = (news_day * 0.50) + (oi_score * 0.30) + (chart_score * 0.20)
        out["news"] = news
        out["components"]["news_score_current"] = round(news_cur, 3)
        out["components"]["news_score_day"] = round(news_day, 3)
        out["market_direction_current"] = _dir_label(current_score)
        out["market_direction_potential"] = _dir_label(potential_score)

        # Weather Intelligence (Phase 5)
        try:
            from src.fetchers.weather_fetcher import get_weather_signal, get_latest_weather

            weather_latest = get_latest_weather()
            weather_signal = get_weather_signal()
            out["weather"] = {
                "available": weather_latest is not None and weather_latest.get("valid", 0) == 1,
                "hdd_15d": weather_latest.get("hdd_15d") if weather_latest else 0,
                "cdd_15d": weather_latest.get("cdd_15d") if weather_latest else 0,
                "delta_hdd": weather_latest.get("delta_hdd") if weather_latest else 0,
                "delta_cdd": weather_latest.get("delta_cdd") if weather_latest else 0,
                "zscore": weather_latest.get("zscore") if weather_latest else 0,
                "source": weather_latest.get("source") if weather_latest else "",
                "ts": weather_latest.get("ts") if weather_latest else "",
                "gulf_storm_active": bool(weather_latest.get("gulf_storm_active")) if weather_latest else False,
                "direction": weather_signal.get("direction") if weather_signal else "neutral",
                "signal_z": weather_signal.get("zscore") if weather_signal else 0,
            }
            # Include in direction scoring
            if weather_signal:
                w_dir = 1.0 if weather_signal["direction"] == "bullish" else -1.0 if weather_signal["direction"] == "bearish" else 0.0
                w_z = abs(weather_signal.get("zscore", 0.0))
                w_score = w_dir * min(w_z / 3.0, 1.0)  # normalize z to [-1, 1]
                current_score += w_score * 0.15  # 15% weather weight
                potential_score += w_score * 0.10
                out["components"]["weather_score"] = round(w_score, 3)
                out["components"]["weather_direction"] = weather_signal["direction"]
                out["market_direction_current"] = _dir_label(current_score)
                out["market_direction_potential"] = _dir_label(potential_score)
        except Exception as exc:
            log.debug("Weather intelligence fetch failed for dashboard: %s", exc)
            out["weather"] = {"available": False}
    elif sym in ("NIFTY", "BANKNIFTY"):
        heat = _fetch_scanx_heatmap(sym)
        heat_norm = max(
            -1.0, min(1.0, _safe_float(heat.get("weighted_change"), 0.0) / 1.5)
        )

        # Unified index score (0.5 * ScanX Heatmap + 0.5 * Weighted Heavyweight Momentum)
        gauge_score = 0.0
        if out["index_weights_sentiment"]:
            gauge_score = max(
                -1.0,
                min(
                    1.0,
                    _safe_float(
                        out["index_weights_sentiment"].get("weighted_momentum"), 0.0
                    )
                    / 1.5,
                ),
            )

        combined_index = (heat_norm * 0.5) + (gauge_score * 0.5)
        combined = (combined_index * 0.50) + (oi_score * 0.30) + (chart_score * 0.20)

        out["heatmap"] = heat
        out["components"]["heatmap_score"] = round(heat_norm, 3)
        out["components"]["heavyweight_score"] = round(gauge_score, 3)
        out["market_direction_current"] = _dir_label(combined)
        out["market_direction_potential"] = _dir_label(
            (combined * 0.7) + (chart_score * 0.3)
        )
        idx_news = _fetch_symbol_news(sym)
        out["news"] = idx_news
        out["components"]["news_score_current"] = _safe_float(idx_news.get("news_score_current"), 0.0)
        out["components"]["news_score_day"] = _safe_float(idx_news.get("news_score_day"), 0.0)
    else:
        # SENSEX or others
        gauge_score = 0.0
        if out["index_weights_sentiment"]:
            gauge_score = max(
                -1.0,
                min(
                    1.0,
                    _safe_float(
                        out["index_weights_sentiment"].get("weighted_momentum"), 0.0
                    )
                    / 1.5,
                ),
            )

        combo = (gauge_score * 0.50) + (oi_score * 0.30) + (chart_score * 0.20)
        out["components"]["heavyweight_score"] = round(gauge_score, 3)
        out["market_direction_current"] = _dir_label(combo)
        out["market_direction_potential"] = _dir_label(
            (combo * 0.7) + (chart_score * 0.3)
        )
        if sym in ("SENSEX", "FINNIFTY", "MIDCPNIFTY", "CRUDEOIL"):
            idx_news = _fetch_symbol_news(sym)
            out["news"] = idx_news
            out["components"]["news_score_current"] = _safe_float(idx_news.get("news_score_current"), 0.0)
            out["components"]["news_score_day"] = _safe_float(idx_news.get("news_score_day"), 0.0)

    return out


@app.get("/api/expiries")
async def get_expiries(symbol: str):
    symbols = _matching_symbols(symbol)
    placeholders, params = _in_clause(symbols)
    rows = _q(
        f"SELECT DISTINCT expiry FROM option_chain_snapshots WHERE symbol IN ({placeholders}) ORDER BY expiry",
        params,
    )
    return [r["expiry"] for r in rows]


@app.get("/api/runtime", dependencies=[Depends(authenticate)])
async def get_runtime():
    from config.runtime_config import get_total_capital, get_capital_cap_pct
    return {
        "scan_frequency_minutes": get_scan_frequency_minutes(),
        "scan_frequency_nse": get_scan_frequency_nse(),
        "scan_frequency_mcx": get_scan_frequency_mcx(),
        "scan_frequency_options": ALLOWED_SCAN_FREQUENCIES,
        "min_scan_frequency_minutes": MIN_SCAN_FREQUENCY,
        "max_scan_frequency_minutes": MAX_SCAN_FREQUENCY,
        "total_capital": get_total_capital(),
        "capital_cap_pct": get_capital_cap_pct(),
    }


@app.post("/api/runtime", dependencies=[Depends(authenticate)])
async def set_runtime(
    scan_frequency_minutes: int | None = Query(None),
    scan_frequency_nse: int | None = Query(None),
    scan_frequency_mcx: int | None = Query(None),
    total_capital: float | None = Query(None),
    capital_cap_pct: float | None = Query(None),
):
    from config.runtime_config import (
        set_total_capital,
        get_total_capital,
        set_capital_cap_pct,
        get_capital_cap_pct,
    )
    if scan_frequency_minutes is not None:
        if scan_frequency_minutes not in ALLOWED_SCAN_FREQUENCIES:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "invalid scan_frequency_minutes",
                    "allowed": ALLOWED_SCAN_FREQUENCIES,
                },
                status_code=400,
            )
        set_scan_frequency_minutes(scan_frequency_minutes)
    if scan_frequency_nse is not None:
        if scan_frequency_nse not in ALLOWED_SCAN_FREQUENCIES:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "invalid scan_frequency_nse",
                    "allowed": ALLOWED_SCAN_FREQUENCIES,
                },
                status_code=400,
            )
        set_scan_frequency_nse(scan_frequency_nse)
    if scan_frequency_mcx is not None:
        if scan_frequency_mcx not in ALLOWED_SCAN_FREQUENCIES:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "invalid scan_frequency_mcx",
                    "allowed": ALLOWED_SCAN_FREQUENCIES,
                },
                status_code=400,
            )
        set_scan_frequency_mcx(scan_frequency_mcx)
    if total_capital is not None:
        if total_capital <= 0:
            return JSONResponse({"ok": False, "error": "total_capital must be positive"}, status_code=400)
        set_total_capital(total_capital)
    if capital_cap_pct is not None:
        if capital_cap_pct <= 0:
            return JSONResponse({"ok": False, "error": "capital_cap_pct must be positive"}, status_code=400)
        set_capital_cap_pct(capital_cap_pct)

    return {
        "ok": True,
        "scan_frequency_minutes": get_scan_frequency_minutes(),
        "scan_frequency_nse": get_scan_frequency_nse(),
        "scan_frequency_mcx": get_scan_frequency_mcx(),
        "total_capital": get_total_capital(),
        "capital_cap_pct": get_capital_cap_pct(),
    }


def _enrich_open_trades_with_live_pnl(rows: list[dict]) -> None:
    from config.settings import LOT_SIZES
    from src.engine.accounting import calculate_book_pnl

    for row in rows:
        if row.get("status") != "OPEN":
            continue

        symbol = str(row.get("symbol") or "").upper().strip()
        base_sym = symbol.split()[0] if symbol else ""
        expiry = str(row.get("expiry") or "").strip()
        option_type = str(row.get("option_type") or "").upper().strip()
        strike = row.get("strike")

        # ── Multi-Leg Trade Live P&L Enrichment ──────────────────────────────
        if row.get("is_multileg") or option_type == "MULTILEG":
            legs = row.get("legs") or []
            if not legs and row.get("id"):
                raw_id = str(row["id"]).replace("ML-", "")
                legs = _q("SELECT * FROM multi_leg_legs WHERE trade_id=? ORDER BY strike, option_type", (raw_id,))
                row["legs"] = legs

            sell_cmp_sum = 0.0
            buy_cmp_sum = 0.0
            lot_size = LOT_SIZES.get(symbol, LOT_SIZES.get(base_sym, 1))

            spot_res = _q("SELECT price FROM underlying_price WHERE (symbol=? OR symbol=?) ORDER BY fetched_at DESC LIMIT 1", (symbol, base_sym))
            current_spot = float(spot_res[0]["price"]) if spot_res else float(row.get("entry_underlying") or 0.0)

            for leg in legs:
                leg_stk = float(leg.get("strike") or 0.0)
                leg_opt = (leg.get("option_type") or "").upper()
                leg_side = (leg.get("side") or "SELL").upper()
                entry_p = float(leg.get("entry_premium") or leg.get("entry_price") or 0.0)
                leg_exp = str(leg.get("expiry") or expiry or "").strip()
                leg_status = (leg.get("status") or "OPEN").upper()

                if leg_status == "CLOSED":
                    continue

                cmp_res = None
                if leg_exp:
                    cmp_res = _q(
                        "SELECT ltp FROM option_chain_snapshots WHERE (symbol=? OR symbol=?) AND expiry=? AND ABS(strike - ?) < 0.01 AND option_type=? AND ltp IS NOT NULL AND ltp > 0 ORDER BY fetched_at DESC LIMIT 1",
                        (symbol, base_sym, leg_exp, leg_stk, leg_opt),
                    )

                leg_cmp = entry_p
                if cmp_res:
                    raw_ltp = float(cmp_res[0]["ltp"])
                    if current_spot > 0:
                        from src.engine.trade_plan import is_valid_option_premium
                        if is_valid_option_premium(leg_stk, leg_opt, raw_ltp, current_spot):
                            leg_cmp = raw_ltp
                    else:
                        leg_cmp = raw_ltp

                leg["cmp"] = leg_cmp
                if leg_side == "SELL":
                    sell_cmp_sum += leg_cmp
                else:
                    buy_cmp_sum += leg_cmp

            net_pnl, marked_legs = calculate_book_pnl(
                legs, lot_size, symbol, exit_underlying=current_spot, deduct_transaction_costs=True,
            )
            for leg in marked_legs:
                leg["exit_or_cmp"] = leg["cmp"]
            gross_pnl = round(sum(leg["pnl"] for leg in marked_legs), 2)
            row["legs"] = marked_legs
            row["gross_pnl_rupees"] = gross_pnl
            row["estimated_transaction_costs"] = round(gross_pnl - net_pnl, 2)
            row["pnl_rupees"] = net_pnl
            row["cmp"] = round(sell_cmp_sum - buy_cmp_sum, 2)
            open_legs = [l for l in legs if (l.get("status") or "OPEN").upper() != "CLOSED"]
            total_lots = max((int(l.get("lots") or 1) for l in (open_legs or legs)), default=1)
            row["pnl_points"] = round(gross_pnl / (lot_size * total_lots), 2) if (lot_size * total_lots) > 0 else 0.0
            continue

        # ── Single-Leg Trade Live P&L Enrichment ─────────────────────────────
        cmp = None
        if option_type == "FUT" or not option_type or strike is None:
            res = _q(
                "SELECT price FROM underlying_price WHERE symbol=? ORDER BY fetched_at DESC LIMIT 1",
                (symbol,),
            )
            if res:
                cmp = res[0]["price"]
        else:
            try:
                strike_val = float(strike)
            except (ValueError, TypeError):
                strike_val = 0.0

            res = None
            if expiry:
                res = _q(
                    "SELECT ltp FROM option_chain_snapshots WHERE (symbol=? OR symbol=?) AND expiry=? AND ABS(strike - ?) < 0.01 AND option_type=? AND ltp IS NOT NULL AND ltp > 0 ORDER BY fetched_at DESC LIMIT 1",
                    (symbol, base_sym, expiry, strike_val, option_type),
                )
            if res:
                cmp = res[0]["ltp"]

        if cmp is not None and cmp > 0:
            if option_type == "FUT":
                entry = float(row.get("entry_underlying") or 0.0)
            else:
                entry = float(
                    row.get("entry_premium") or row.get("entry_underlying") or 0.0
                )

            lots = int(row.get("lots") or 1)
            side = str(row.get("side") or "BUY").upper().strip()
            base_sym = symbol.upper().split()[0]
            lot_size = LOT_SIZES.get(base_sym, 1)

            from src.engine.accounting import calculate_leg_pnl

            pnl = calculate_leg_pnl(
                entry_premium=entry,
                current_or_exit_premium=cmp,
                side=side,
                lots=lots,
                lot_size=lot_size,
            )

            row["pnl_rupees"] = round(pnl, 2)
            denom = (lots * lot_size) if (lots and lot_size) else 1
            row["pnl_points"] = round(pnl / denom, 2)
            row["cmp"] = cmp


def _enrich_trade_details(rows: list[dict]) -> None:
    from datetime import datetime

    for row in rows:
        # 1. Prefix verdict label with TF- if setup_type is TIMEFRAME or reason contains timeframe
        is_tf = (row.get("setup_type") == "TIMEFRAME") or (
            "timeframe" in str(row.get("reason") or "").lower()
        )
        if is_tf:
            v = row.get("verdict_label")
            if v and not v.startswith("TF-"):
                row["verdict_label"] = f"TF-{v}"

        # 2. Calculate duration for closed trades
        if row.get("closed_at") and row.get("opened_at"):
            try:
                opened = datetime.fromisoformat(row["opened_at"].replace("Z", "+00:00"))
                closed = datetime.fromisoformat(row["closed_at"].replace("Z", "+00:00"))
                duration_sec = (closed - opened).total_seconds()
                row["duration_minutes"] = round(duration_sec / 60, 1)

                # Human-readable duration
                if duration_sec < 60:
                    row["duration_text"] = f"{int(duration_sec)}s"
                elif duration_sec < 3600:
                    row["duration_text"] = f"{int(duration_sec / 60)}m"
                else:
                    hours = int(duration_sec / 3600)
                    mins = int((duration_sec % 3600) / 60)
                    row["duration_text"] = (
                        f"{hours}h {mins}m" if mins > 0 else f"{hours}h"
                    )
            except (ValueError, TypeError, KeyError):
                row["duration_minutes"] = None
                row["duration_text"] = "-"
        else:
            row["duration_minutes"] = None
            row["duration_text"] = "-"

        # 3. Enrich with human-readable verdict explanation
        row["verdict_explanation"] = _explain_verdict(
            row.get("verdict_label"), row.get("option_type")
        )


def group_tfss_paper_trades(rows: list[dict]) -> list[dict]:
    """
    Consolidates paired TFSS legs (e.g. short put/call + disaster tail hedge) 
    sharing the same leg_group_id into a single unified multi-leg trade object.
    Preserves independent leg execution in the DB while presenting clean,
    institution-grade multi-leg spreads on the dashboard.
    """
    if not rows:
        return rows

    import re
    from collections import defaultdict

    tfss_legs = []
    non_tfss_rows = []

    for r in rows:
        gid = str(r.get("leg_group_id") or "")
        st = str(r.get("setup_type") or "").upper()
        reason = str(r.get("reason") or "")
        if st == "TFSS" or ":TFSS" in gid or "TFSS" in reason:
            tfss_legs.append(r)
        else:
            non_tfss_rows.append(r)

    if not tfss_legs:
        return rows

    short_legs_by_id = {}
    wing_legs = []
    other_legs = []

    for leg in tfss_legs:
        side = (leg.get("side") or "SELL").upper()
        if side == "SELL":
            short_legs_by_id[leg.get("id")] = leg
        else:
            reason = str(leg.get("reason") or "")
            match = re.search(r"paired with short leg #(\d+)", reason)
            if match:
                wing_legs.append((int(match.group(1)), leg))
            else:
                other_legs.append(leg)

    groups = defaultdict(list)

    for short_id, short_leg in short_legs_by_id.items():
        groups[short_id].append(short_leg)

    for short_id, wing_leg in wing_legs:
        if short_id in groups:
            groups[short_id].append(wing_leg)
        else:
            gid = wing_leg.get("leg_group_id") or "TFSS"
            opened_min = str(wing_leg.get("opened_at") or "")[:16]
            groups[f"{gid}:{opened_min}"].append(wing_leg)

    for leg in other_legs:
        gid = leg.get("leg_group_id") or "TFSS"
        opened_min = str(leg.get("opened_at") or "")[:16]
        matched = False
        for g_key, g_legs in groups.items():
            if g_legs and (g_legs[0].get("leg_group_id") == gid) and str(g_legs[0].get("opened_at") or "")[:16] == opened_min:
                g_legs.append(leg)
                matched = True
                break
        if not matched:
            groups[f"{gid}:{opened_min}"].append(leg)

    output_rows = list(non_tfss_rows)

    for g_key, legs in groups.items():
        if not legs:
            continue
        if len(legs) == 1:
            output_rows.append(legs[0])
            continue

        legs.sort(key=lambda l: (0 if (l.get("side") or "").upper() == "SELL" else 1, float(l.get("strike") or 0.0)))
        primary_leg = legs[0]

        has_sell_pe = any((l.get("side") or "").upper() == "SELL" and (l.get("option_type") or "").upper() == "PE" for l in legs)
        has_buy_pe = any((l.get("side") or "").upper() == "BUY" and (l.get("option_type") or "").upper() == "PE" for l in legs)
        has_sell_ce = any((l.get("side") or "").upper() == "SELL" and (l.get("option_type") or "").upper() == "CE" for l in legs)
        has_buy_ce = any((l.get("side") or "").upper() == "BUY" and (l.get("option_type") or "").upper() == "CE" for l in legs)

        if has_sell_pe and has_buy_pe and not (has_sell_ce or has_buy_ce):
            struct_label = "TFSS BULL PUT SPREAD"
        elif has_sell_ce and has_buy_ce and not (has_sell_pe or has_buy_pe):
            struct_label = "TFSS BEAR CALL SPREAD"
        elif (has_sell_pe and has_sell_ce) and (has_buy_pe or has_buy_ce):
            struct_label = "TFSS IRON CONDOR"
        elif has_sell_pe and has_sell_ce:
            struct_label = "TFSS SHORT STRANGLE"
        else:
            struct_label = "TFSS MULTI-LEG"

        sell_prem = sum(float(l.get("entry_premium") or 0.0) for l in legs if (l.get("side") or "").upper() == "SELL")
        buy_prem = sum(float(l.get("entry_premium") or 0.0) for l in legs if (l.get("side") or "").upper() == "BUY")
        net_credit = round(sell_prem - buy_prem, 2)

        statuses = [l.get("status") for l in legs]
        if any(s == "OPEN" for s in statuses):
            group_status = "OPEN"
        elif any(s in ("CLOSED_TARGET", "CLOSED_PROFIT_TARGET") for s in statuses):
            group_status = "CLOSED_TARGET"
        elif any(s in ("CLOSED_SL", "CLOSED_STOP_LOSS") for s in statuses):
            group_status = "CLOSED_SL"
        elif any(s == "CLOSED_MANUAL" for s in statuses):
            group_status = "CLOSED_MANUAL"
        else:
            group_status = primary_leg.get("status") or "CLOSED"

        tot_pnl = sum(float(l.get("pnl_rupees") or 0.0) for l in legs)
        tot_pts = sum(float(l.get("pnl_points") or 0.0) for l in legs)

        strike_parts = []
        for l in legs:
            stk = int(l["strike"]) if l.get("strike") and float(l["strike"]).is_integer() else l.get("strike")
            opt = l.get("option_type") or ""
            strike_parts.append(f"{stk} {opt}".strip())
        strike_summary = " / ".join(strike_parts)

        sell_exit = sum(float(l.get("exit_premium") or 0.0) for l in legs if (l.get("side") or "").upper() == "SELL")
        buy_exit = sum(float(l.get("exit_premium") or 0.0) for l in legs if (l.get("side") or "").upper() == "BUY")
        net_exit_prem = round(sell_exit - buy_exit, 2) if group_status != "OPEN" else None

        formatted_legs = []
        for l in legs:
            formatted_legs.append({
                "id": l.get("id"),
                "leg_id": l.get("id"),
                "side": (l.get("side") or "SELL").upper(),
                "option_type": (l.get("option_type") or "").upper(),
                "strike": l.get("strike"),
                "entry_premium": float(l.get("entry_premium") or 0.0),
                "exit_premium": float(l.get("exit_premium") or 0.0) if l.get("exit_premium") is not None else None,
                "cmp": float(l.get("cmp") or l.get("exit_premium") or l.get("entry_premium") or 0.0),
                "lots": l.get("lots") or 1,
                "status": l.get("status") or "OPEN",
                "rationale": l.get("reason") or "",
                "expiry": l.get("expiry"),
            })

        min_id = primary_leg.get("id")
        latest_closed_at = max((l.get("closed_at") or "" for l in legs), default=None)

        combined = {
            "id": min_id,
            "opened_at": primary_leg.get("opened_at"),
            "closed_at": latest_closed_at if group_status != "OPEN" else None,
            "symbol": primary_leg.get("symbol"),
            "verdict_label": struct_label,
            "option_type": "MULTILEG",
            "strike": strike_summary,
            "entry_underlying": primary_leg.get("entry_underlying") or 0.0,
            "exit_underlying": primary_leg.get("exit_underlying"),
            "sl_underlying": primary_leg.get("sl_underlying"),
            "target_underlying": primary_leg.get("target_underlying"),
            "pnl_points": round(tot_pts, 2),
            "status": group_status,
            "reason": "; ".join(l.get("reason") for l in legs if l.get("reason")),
            "entry_reason": primary_leg.get("reason") or "TFSS Multi-Tranche Volatility Harvesting",
            "exit_reason": "; ".join(str(l.get("exit_reason")) for l in legs if l.get("exit_reason")),
            "digest_id": primary_leg.get("digest_id"),
            "entry_premium": net_credit,
            "exit_premium": net_exit_prem,
            "cmp": net_credit,
            "sl_premium": primary_leg.get("sl_premium"),
            "target_premium": primary_leg.get("target_premium"),
            "lots": primary_leg.get("lots") or 1,
            "pnl_rupees": round(tot_pnl, 2),
            "trade_status": primary_leg.get("trade_status") or "TRIGGERED_CORE",
            "setup_type": "MULTILEG",
            "decision_reason": primary_leg.get("decision_reason") or primary_leg.get("reason"),
            "confidence_score": primary_leg.get("confidence_score") or 80,
            "entry_quality_score": primary_leg.get("entry_quality_score") or 80,
            "trend_alignment_score": primary_leg.get("trend_alignment_score"),
            "regime_score": primary_leg.get("regime_score"),
            "signal_key": primary_leg.get("leg_group_id") or primary_leg.get("signal_key"),
            "pyramid_level": primary_leg.get("pyramid_level") or 1,
            "max_favorable_r": 0.0,
            "side": "SELL",
            "expiry": primary_leg.get("expiry"),
            "leg_group_id": primary_leg.get("leg_group_id"),
            "is_multileg": True,
            "is_tfss": True,
            "legs": formatted_legs,
            "underlying_trade_ids": [l.get("id") for l in legs],
        }
        output_rows.append(combined)

    output_rows.sort(key=lambda r: r.get("opened_at") or "", reverse=True)
    return output_rows


@app.get("/api/paper_trades")
async def get_paper_trades(symbol: str = "", status: str = "", limit: int = 300):
    clauses_pt = []
    params_pt: list = []

    if symbol:
        clauses_pt.append("symbol=?")
        params_pt.append(symbol.upper().strip())
    if status:
        st_u = status.strip().upper()
        if st_u == "CLOSED":
            clauses_pt.append(
                "((status = 'CLOSED' OR status LIKE 'CLOSED_%') OR status IN ('Dead Trade', 'TF-1H-Cross'))"
            )
        elif st_u == "CLOSED_TARGET":
            clauses_pt.append("UPPER(status) IN ('CLOSED_TARGET', 'CLOSED_PROFIT_TARGET')")
        elif st_u == "CLOSED_SL":
            clauses_pt.append("UPPER(status) IN ('CLOSED_SL', 'CLOSED_STOP_LOSS')")
        else:
            clauses_pt.append("status=? COLLATE NOCASE")
            params_pt.append(status.strip())

    where_pt = f"WHERE {' AND '.join(clauses_pt)}" if clauses_pt else ""

    # Common columns
    cols = (
        "id, opened_at, closed_at, symbol, verdict_label, option_type, strike, entry_underlying, "
        "exit_underlying, sl_underlying, target_underlying, pnl_points, status, reason, exit_reason, digest_id, "
        "entry_premium, exit_premium, sl_premium, target_premium, lots, pnl_rupees, trade_status, "
        "setup_type, decision_reason, confidence_score, entry_quality_score, trend_alignment_score, "
        "regime_score, signal_key, pyramid_level, max_favorable_r, side, expiry, leg_group_id"
    )

    sql = f"""
    SELECT {cols} FROM paper_trades {where_pt}
    ORDER BY opened_at DESC LIMIT ?
    """

    all_params = params_pt + [max(int(limit) * 2, 500)]
    rows = _q(sql, all_params)
    rows = group_tfss_paper_trades(rows)

    # Also aggregate multi_leg_trades (Paper mode only for /api/paper_trades)
    clauses_ml = ["status != 'QUARANTINED'", "trade_mode = 'PAPER'"]
    params_ml: list = []
    if symbol:
        clauses_ml.append("symbol=?")
        params_ml.append(symbol.upper().strip())
    if status:
        st_u = status.strip().upper()
        if st_u == "OPEN":
            clauses_ml.append("status='OPEN'")
        elif st_u == "CLOSED":
            clauses_ml.append(
                "(status = 'CLOSED' OR status LIKE 'CLOSED_%')"
            )
        elif st_u == "CLOSED_TARGET":
            clauses_ml.append("UPPER(status) IN ('CLOSED_TARGET', 'CLOSED_PROFIT_TARGET')")
        elif st_u == "CLOSED_SL":
            clauses_ml.append("UPPER(status) IN ('CLOSED_SL', 'CLOSED_STOP_LOSS')")
        else:
            clauses_ml.append("status=? COLLATE NOCASE")
            params_ml.append(status.strip())

    where_ml = f"WHERE {' AND '.join(clauses_ml)}" if clauses_ml else ""
    sql_ml = f"SELECT * FROM multi_leg_trades {where_ml} ORDER BY opened_at DESC LIMIT ?"
    ml_params = params_ml + [int(limit)]
    ml_rows = _q(sql_ml, ml_params)

    for ml in ml_rows:
        trade_id = ml["id"]
        legs_sql = "SELECT * FROM multi_leg_legs WHERE trade_id=? ORDER BY strike, option_type"
        legs = _q(legs_sql, (trade_id,))

        total_lots = max((int(l.get("lots") or 1) for l in legs), default=1)
        net_prem = float(ml.get("net_premium") or 0.0)
        tot_pnl = float(ml.get("total_pnl") or 0.0)
        sym = ml.get("symbol", "")
        base_sym = sym.upper().split()[0] if sym else ""
        from config.settings import LOT_SIZES
        lot_size = LOT_SIZES.get(sym, LOT_SIZES.get(base_sym, 1))

        struct = ml.get("strategy_type") or ml.get("structure") or "MULTILEG"

        exit_und = None
        if ml.get("status") != "OPEN":
            exit_und = ml.get("exit_underlying")
            if exit_und is None:
                closed_at = ml.get("closed_at")
                if closed_at:
                    und_row = _q("SELECT price FROM underlying_price WHERE (symbol=? OR symbol=?) AND fetched_at <= ? ORDER BY fetched_at DESC LIMIT 1", (sym, base_sym, closed_at))
                    if not und_row:
                        und_row = _q("SELECT price FROM underlying_price WHERE (symbol=? OR symbol=?) AND fetched_at >= ? ORDER BY fetched_at ASC LIMIT 1", (sym, base_sym, closed_at))
                else:
                    und_row = _q("SELECT price FROM underlying_price WHERE (symbol=? OR symbol=?) ORDER BY fetched_at DESC LIMIT 1", (sym, base_sym))
                if und_row:
                    exit_und = float(und_row[0]["price"])

        exit_prem = None
        if ml.get("status") != "OPEN" and total_lots > 0 and lot_size > 0:
            exit_prem = round(net_prem - (tot_pnl / (lot_size * total_lots)), 2)

        sell_cmp_sum = sum(float(l.get("cmp") or l.get("entry_premium") or 0.0) for l in legs if (l.get("side") or "SELL").upper() == "SELL")
        buy_cmp_sum = sum(float(l.get("cmp") or l.get("entry_premium") or 0.0) for l in legs if (l.get("side") or "SELL").upper() == "BUY")
        net_cmp = round(sell_cmp_sum - buy_cmp_sum, 2) if (sell_cmp_sum or buy_cmp_sum) else float(ml.get("cmp") or 0.0)

        rows.append({
            "id": f"ML-{ml['id']}",
            "opened_at": ml.get("opened_at"),
            "closed_at": ml.get("closed_at"),
            "symbol": sym,
            "verdict_label": struct.replace("_", " "),
            "option_type": "MULTILEG",
            "strike": None,
            "entry_underlying": ml.get("entry_underlying") or 0.0,
            "exit_underlying": exit_und,
            "sl_underlying": None,
            "target_underlying": None,
            "breakeven_lower": ml.get("breakeven_lower"),
            "breakeven_upper": ml.get("breakeven_upper"),
            "pnl_points": round(tot_pnl / (lot_size * total_lots), 2) if (lot_size * total_lots) > 0 else 0.0,
            "status": ml.get("status", "CLOSED"),
            "reason": ml.get("entry_reason") or (ml.get("reason") if ml.get("status") == "OPEN" else "") or "; ".join(l.get("rationale") for l in legs if l.get("rationale")) or "—",
            "entry_reason": ml.get("entry_reason") or (ml.get("reason") if ml.get("status") == "OPEN" else "") or "; ".join(l.get("rationale") for l in legs if l.get("rationale")) or "—",
            "exit_reason": ml.get("exit_reason") or (ml.get("reason") if ml.get("status") != "OPEN" else "") or "",
            "digest_id": ml.get("digest_id"),
            "entry_premium": net_prem,
            "exit_premium": exit_prem,
            "cmp": net_cmp,
            "sl_premium": None,
            "target_premium": None,
            "lots": total_lots,
            "pnl_rupees": tot_pnl,
            "trade_status": "TRIGGERED_CORE",
            "setup_type": "MULTILEG",
            "decision_reason": ml.get("reason"),
            "confidence_score": ml.get("confidence_score"),
            "entry_quality_score": ml.get("entry_quality_score"),
            "trend_alignment_score": None,
            "regime_score": None,
            "signal_key": ml.get("book_id"),
            "pyramid_level": 1,
            "max_favorable_r": 0.0,
            "side": "SELL",
            "expiry": ml.get("expiry"),
            "leg_group_id": ml.get("book_id"),
            "is_multileg": True,
            "legs": legs,
        })

    rows.sort(key=lambda r: r.get("opened_at") or "", reverse=True)
    rows = rows[:limit]

    _enrich_open_trades_with_live_pnl(rows)
    _enrich_trade_details(rows)
    return rows


def _explain_verdict(verdict: str | None, option_type: str | None) -> dict:
    """Convert verdict_label into human-readable explanation."""
    if not verdict:
        return {"bias": "Unknown", "strategy": "No verdict", "description": ""}

    ot = (option_type or "").upper()

    explanations = {
        "Long Buildup": {
            "bias": "Bullish",
            "strategy": "Fresh buying with rising OI",
            "description": "Price rising + Call OI increasing = Strong bullish momentum",
            "action": "Buy CE" if ot == "CE" else "Sell PE",
            "emoji": "📗",
        },
        "Short Buildup": {
            "bias": "Bearish",
            "strategy": "Fresh selling with rising OI",
            "description": "Price falling + Put OI increasing = Strong bearish momentum",
            "action": "Buy PE" if ot == "PE" else "Sell CE",
            "emoji": "📕",
        },
        "Put Writing": {
            "bias": "Bullish",
            "strategy": "Selling puts (bullish bet)",
            "description": "Put sellers confident price won't fall",
            "action": "Legacy CE proxy; current engine skips writing trades"
            if ot == "CE"
            else "Sell PE",
            "emoji": "📗",
        },
        "Call Writing": {
            "bias": "Bearish",
            "strategy": "Selling calls (bearish bet)",
            "description": "Call sellers confident price won't rise",
            "action": "Legacy PE proxy; current engine skips writing trades"
            if ot == "PE"
            else "Sell CE",
            "emoji": "📕",
        },
        "OI Bias Bullish": {
            "bias": "Cautious Bullish",
            "strategy": "OI + chart sentiment aligned bullish",
            "description": "1H/3H charts bullish + supportive OI pattern",
            "action": "Buy CE on breakout",
            "emoji": "🟡",
        },
        "OI Bias Bearish": {
            "bias": "Cautious Bearish",
            "strategy": "OI + chart sentiment aligned bearish",
            "description": "1H/3H charts bearish + supportive OI pattern",
            "action": "Buy PE on breakdown",
            "emoji": "🟠",
        },
        "Short Covering": {
            "bias": "Cautious Bullish",
            "strategy": "Rally from short exit",
            "description": "Price rising but from shorts closing, not fresh buying",
            "action": "Trail longs, avoid fresh entry",
            "emoji": "📒",
        },
        "Long Unwinding": {
            "bias": "Cautious Bearish",
            "strategy": "Decline from long exit",
            "description": "Price falling from longs closing, not aggressive shorts",
            "action": "Trail shorts, avoid fresh entry",
            "emoji": "📙",
        },
        "Sideways": {
            "bias": "Neutral",
            "strategy": "Range-bound market",
            "description": "No clear directional bias",
            "action": "Wait for breakout",
            "emoji": "⚪",
        },
        "TF-LONG": {
            "bias": "TF-Bullish",
            "strategy": "Timeframe Crossover Long",
            "description": "3H close breakout above previous candle high",
            "action": "Buy FUT" if ot == "FUT" else "Buy CE",
            "emoji": "🟦",
        },
        "TF-SHORT": {
            "bias": "TF-Bearish",
            "strategy": "Timeframe Crossover Short",
            "description": "3H close breakdown below previous candle low",
            "action": "Sell FUT" if ot == "FUT" else "Buy PE",
            "emoji": "🟦",
        },
        "TFSS BULL PUT SPREAD": {
            "bias": "Bullish",
            "strategy": "TFSS Short Put + Disaster Wing",
            "description": "Multi-tranche volatility harvesting with crash wing protection",
            "action": "Harvest theta decay with capped downside",
            "emoji": "🛡️",
        },
        "TFSS BEAR CALL SPREAD": {
            "bias": "Bearish",
            "strategy": "TFSS Short Call + Disaster Wing",
            "description": "Multi-tranche volatility harvesting with upside crash wing protection",
            "action": "Harvest theta decay with capped upside risk",
            "emoji": "🛡️",
        },
        "TFSS IRON CONDOR": {
            "bias": "Neutral",
            "strategy": "TFSS Both Wings + Disaster Wings",
            "description": "Double-sided volatility harvesting with tail protection",
            "action": "Harvest theta decay across range",
            "emoji": "🛡️",
        },
        "TFSS SHORT STRANGLE": {
            "bias": "Neutral",
            "strategy": "TFSS Short Strangle + Wings",
            "description": "Strangle volatility harvesting with delta management",
            "action": "Harvest theta decay across wide strangle",
            "emoji": "🛡️",
        },
        "TFSS MULTI-LEG": {
            "bias": "Volatility Harvest",
            "strategy": "TFSS Volatility Harvesting Spread",
            "description": "Systematic volatility harvesting with tail-risk defense",
            "action": "Harvest theta decay with asymmetric delta stops",
            "emoji": "🛡️",
        },
    }

    return explanations.get(
        verdict,
        {
            "bias": verdict,
            "strategy": "Custom verdict",
            "description": "",
            "action": "",
            "emoji": "📘",
        },
    )


@app.get("/api/multi_leg_trades")
def get_multi_leg_trades(status: str = "ALL", trade_mode: str = ""):
    from src.models.schema import list_multi_leg_trades

    return list_multi_leg_trades(status_filter=status, trade_mode_filter=trade_mode or None)


def _find_open_ml_book(trade_ref: str):
    """OPEN multi_leg_trades row by book_id, then non-zero trade_ref, then id (exact match wins)."""
    from src.models.schema import get_conn

    ref = str(trade_ref).strip().lstrip("#")
    ml_id_ref = ref[3:] if ref.upper().startswith("ML-") else ref
    with get_conn(read_only=True) as conn:
        row = conn.execute(
            "SELECT * FROM multi_leg_trades WHERE status='OPEN' AND (book_id=? OR (trade_ref=? AND trade_ref != 0) OR id=?) "
            "ORDER BY (book_id=?) DESC, (trade_ref=? AND trade_ref != 0) DESC LIMIT 1",
            (ref, ref, ml_id_ref, ref, ref),
        ).fetchone()
    return dict(row) if row else None


def _close_paper_trade_rows(trades_to_close: list[dict], reason: str = "Manual close via dashboard") -> tuple[list[int], float]:
    """Close a list of OPEN paper_trades rows using latest spot/option chain CMP."""
    from config.settings import LOT_SIZES
    from src.engine.accounting import calculate_leg_pnl
    from src.models.schema import close_paper_trade

    now_iso = datetime.now(timezone.utc).isoformat()
    closed_ids: list[int] = []
    total_pnl = 0.0

    for t_row in trades_to_close:
        t_id = int(t_row["id"])
        if t_id in closed_ids:
            continue
        symbol = str(t_row.get("symbol") or "").upper().strip()
        base_sym = symbol.split()[0] if symbol else ""
        option_type = str(t_row.get("option_type") or "").upper().strip()
        strike = t_row.get("strike")
        entry_underlying = float(t_row.get("entry_underlying") or 0.0)

        res_und = _q(
            "SELECT price FROM underlying_price WHERE (symbol=? OR symbol=?) ORDER BY fetched_at DESC LIMIT 1",
            (symbol, base_sym),
        )
        exit_und = float(res_und[0]["price"]) if res_und else entry_underlying

        if option_type in ("CE", "PE") and strike is not None:
            try:
                strike_val = float(strike)
            except (ValueError, TypeError):
                strike_val = 0.0
            expiry = str(t_row.get("expiry") or "").strip()
            if expiry:
                res_opt = _q(
                    "SELECT ltp FROM option_chain_snapshots WHERE (symbol=? OR symbol=?) AND expiry=? AND ABS(strike - ?) < 0.01 AND option_type=? AND ltp IS NOT NULL AND ltp > 0 ORDER BY fetched_at DESC LIMIT 1",
                    (symbol, base_sym, expiry, strike_val, option_type),
                )
            else:
                res_opt = _q(
                    "SELECT ltp FROM option_chain_snapshots WHERE (symbol=? OR symbol=?) AND ABS(strike - ?) < 0.01 AND option_type=? AND ltp IS NOT NULL AND ltp > 0 ORDER BY fetched_at DESC LIMIT 1",
                    (symbol, base_sym, strike_val, option_type),
                )
            exit_prem = float(res_opt[0]["ltp"]) if res_opt else float(t_row.get("entry_premium") or 0.0)
            entry_val = float(t_row.get("entry_premium") or 0.0)
        else:
            exit_prem = exit_und
            entry_val = entry_underlying

        lot_size = LOT_SIZES.get(symbol, LOT_SIZES.get(base_sym, 1))
        total_pnl += calculate_leg_pnl(
            entry_premium=entry_val,
            current_or_exit_premium=exit_prem,
            side=str(t_row.get("side") or "BUY"),
            lots=int(t_row.get("lots") or 1),
            lot_size=lot_size,
        )

        close_paper_trade(
            trade_id=t_id,
            closed_at=now_iso,
            exit_underlying=exit_und,
            exit_premium=exit_prem,
            status="CLOSED_MANUAL",
            reason=reason,
        )
        closed_ids.append(t_id)

    return closed_ids, round(total_pnl, 2)


@app.post("/api/multi_leg_trades/{trade_ref}/close", dependencies=[Depends(authenticate)])
def close_multi_leg_trade_endpoint(trade_ref: str):
    """Close an OPEN multi-leg book or TFSS leg_group_id (history kept). LIVE books square off via the broker gate."""
    from config.settings import LOT_SIZES
    from src.models.schema import close_book, get_open_book_legs

    book = _find_open_ml_book(trade_ref)
    if not book:
        ref = str(trade_ref).strip().lstrip("#")
        tfss_rows = _q(
            "SELECT * FROM paper_trades WHERE status='OPEN' AND (leg_group_id=? OR leg_group_id=?)",
            (str(trade_ref).strip(), ref),
        )
        if tfss_rows:
            closed_ids, total_pnl = _close_paper_trade_rows(tfss_rows, reason="Closed via dashboard")
            return {
                "ok": True,
                "message": f"TFSS group {ref} closed ({len(closed_ids)} leg(s))",
                "closed_ids": closed_ids,
                "total_pnl": total_pnl,
            }
        return JSONResponse(
            {"ok": False, "message": f"No OPEN multi-leg book {trade_ref}"},
            status_code=404,
        )
    symbol = book.get("symbol") or ""
    book_id = book.get("book_id") or ""
    if not book_id:
        return JSONResponse({"ok": False, "message": f"Book {trade_ref} has no book_id"}, status_code=409)
    legs = get_open_book_legs(int(book["id"]))
    lot_size = LOT_SIZES.get(symbol, LOT_SIZES.get(symbol.upper().split()[0] if symbol else "", 1))
    leg_exits = []
    total_pnl = 0.0
    from src.engine.accounting import calculate_leg_pnl
    for leg in legs:
        entry = float(leg.get("entry_premium") or 0.0)
        exit_p = float(leg.get("current_premium") or entry)
        leg_pnl = calculate_leg_pnl(
            entry_premium=entry,
            current_or_exit_premium=exit_p,
            side=str(leg.get("side") or "SELL"),
            lots=int(leg.get("lots") or 1),
            lot_size=lot_size,
        )
        total_pnl += leg_pnl
        leg_exits.append({"id": leg["id"], "exit_premium": exit_p})
    total_pnl = round(total_pnl, 2)
    closed_at = datetime.now(timezone.utc).isoformat()
    reason = "Closed via dashboard"

    if str(book.get("trade_mode") or "PAPER").upper() == "LIVE":
        from src.engine.multileg_live_trading import _close_live_book

        if not _close_live_book(symbol, book_id, legs, closed_at, "CLOSED_MANUAL", reason, total_pnl):
            return JSONResponse(
                {"ok": False, "message": f"Broker exit failed for LIVE book {book_id}; book kept OPEN (will retry)"},
                status_code=502,
            )
    else:
        close_book(book_id, closed_at, "CLOSED_MANUAL", reason, total_pnl, leg_exits=leg_exits)
        if _find_open_ml_book(book_id):
            return JSONResponse({"ok": False, "message": f"close_book rejected book {book_id}"}, status_code=500)
    return {"ok": True, "message": f"Multi-leg book {book_id} closed", "total_pnl": total_pnl}


@app.delete("/api/multi_leg_trades/{trade_ref}", dependencies=[Depends(authenticate)])
def delete_multi_leg_trade_endpoint(trade_ref: str):
    from src.models.schema import delete_multi_leg_trade, get_conn

    raw_ref = str(trade_ref).strip()
    ref = raw_ref.lstrip("#")
    ml_id_ref = ref[3:] if ref.upper().startswith("ML-") else ref

    # Hard-delete destroys history and orphans legs; OPEN books/TFSS groups must be closed first.
    if _find_open_ml_book(raw_ref):
        return JSONResponse(
            {"ok": False, "message": f"Book {trade_ref} is OPEN — close it via POST /api/multi_leg_trades/{{ref}}/close"},
            status_code=409,
        )
    open_tfss = _q(
        "SELECT id FROM paper_trades WHERE status='OPEN' AND (leg_group_id=? OR leg_group_id=?) LIMIT 1",
        (raw_ref, ref),
    )
    if open_tfss:
        return JSONResponse(
            {"ok": False, "message": f"TFSS group {trade_ref} is OPEN — close it via POST /api/multi_leg_trades/{{ref}}/close"},
            status_code=409,
        )

    with get_conn(read_only=True) as conn:
        ml_row = conn.execute(
            "SELECT id, book_id FROM multi_leg_trades WHERE book_id=? OR (trade_ref=? AND trade_ref != 0) OR id=? "
            "ORDER BY (book_id=?) DESC LIMIT 1",
            (ref, ref, ml_id_ref, ref),
        ).fetchone()
    tfss_exists = _q(
        "SELECT id FROM paper_trades WHERE leg_group_id=? OR leg_group_id=? LIMIT 1",
        (raw_ref, ref),
    )
    if not ml_row and not tfss_exists:
        return JSONResponse(
            {"ok": False, "error": f"Multi-leg trade {trade_ref} not found"},
            status_code=404,
        )

    resolved_ref = (ml_row["book_id"] or str(ml_row["id"])) if ml_row else ref
    delete_multi_leg_trade(resolved_ref)
    return {"ok": True, "message": f"Multi-leg trade {trade_ref} deleted"}


@app.get("/api/paper_summary")
async def get_paper_summary(symbol: str = ""):
    clauses_pt = []
    params_pt: list = []
    if symbol:
        clauses_pt.append("symbol=?")
        params_pt.append(symbol.upper().strip())
    where_pt = f"WHERE {' AND '.join(clauses_pt)}" if clauses_pt else ""

    pt_rows = _q(f"SELECT * FROM paper_trades {where_pt}", tuple(params_pt))
    pt_rows = group_tfss_paper_trades(pt_rows)

    clauses_ml = ["status != 'QUARANTINED'", "trade_mode = 'PAPER'"]
    params_ml: list = []
    if symbol:
        clauses_ml.append("symbol=?")
        params_ml.append(symbol.upper().strip())
    where_ml = f"WHERE {' AND '.join(clauses_ml)}" if clauses_ml else ""

    ml_rows = _q(f"SELECT * FROM multi_leg_trades {where_ml}", tuple(params_ml))

    # Unified trade objects
    all_trades = []
    open_rows = []

    for pt in pt_rows:
        st = pt.get("status", "")
        pnl = float(pt.get("pnl_rupees") or 0.0)
        is_open = st == "OPEN"
        is_closed = (st in ("CLOSED", "Dead Trade", "TF-1H-Cross") or str(st).startswith("CLOSED_"))
        t_obj = {
            "symbol": (pt.get("symbol") or "").upper(),
            "status": st,
            "pnl_rupees": pnl,
            "is_closed": is_closed,
            "is_open": is_open,
            "opened_at": pt.get("opened_at"),
            "closed_at": pt.get("closed_at"),
            "raw": pt,
        }
        all_trades.append(t_obj)
        if is_open:
            open_rows.append(pt)

    for ml in ml_rows:
        st = ml.get("status", "CLOSED")
        pnl = float(ml.get("total_pnl") or 0.0)
        is_open = st == "OPEN"
        is_closed = (st == "CLOSED" or str(st).startswith("CLOSED_"))
        ml_trade_dict = {
            "id": f"ML-{ml['id']}",
            "opened_at": ml.get("opened_at"),
            "closed_at": ml.get("closed_at"),
            "symbol": (ml.get("symbol") or "").upper(),
            "verdict_label": ml.get("strategy_type") or ml.get("structure") or "MULTILEG",
            "option_type": "MULTILEG",
            "strike": None,
            "entry_underlying": ml.get("entry_underlying") or 0.0,
            "exit_underlying": ml.get("exit_underlying"),
            "sl_underlying": None,
            "target_underlying": None,
            "breakeven_lower": ml.get("breakeven_lower"),
            "breakeven_upper": ml.get("breakeven_upper"),
            "pnl_points": 0.0,
            "status": st,
            "reason": ml.get("entry_reason") or (ml.get("reason") if st == "OPEN" else "") or "—",
            "entry_reason": ml.get("entry_reason") or (ml.get("reason") if st == "OPEN" else "") or "—",
            "exit_reason": ml.get("exit_reason") or (ml.get("reason") if st != "OPEN" else "") or "",
            "digest_id": ml.get("digest_id"),
            "entry_premium": ml.get("net_premium"),
            "exit_premium": None,
            "sl_premium": None,
            "target_premium": None,
            "lots": 1,
            "pnl_rupees": pnl,
            "trade_status": "TRIGGERED_CORE",
            "setup_type": "MULTILEG",
            "decision_reason": ml.get("reason"),
            "confidence_score": ml.get("confidence_score"),
            "entry_quality_score": ml.get("entry_quality_score"),
            "trend_alignment_score": None,
            "regime_score": None,
            "signal_key": ml.get("book_id"),
            "pyramid_level": 1,
            "max_favorable_r": 0.0,
            "side": "SELL",
            "expiry": ml.get("expiry"),
            "leg_group_id": ml.get("book_id"),
        }
        all_trades.append({
            "symbol": (ml.get("symbol") or "").upper(),
            "status": st,
            "pnl_rupees": pnl,
            "is_closed": is_closed,
            "is_open": is_open,
            "opened_at": ml.get("opened_at"),
            "closed_at": ml.get("closed_at"),
            "raw": ml_trade_dict,
        })
        # Note: Do not append multileg trades to open_rows; they are rendered in their dedicated Multi-Leg Options table

    _enrich_open_trades_with_live_pnl(open_rows)
    _enrich_trade_details(open_rows)

    closed_trades = [t for t in all_trades if t["is_closed"]]
    wins = [t for t in closed_trades if t["pnl_rupees"] > 0]
    losses = [t for t in closed_trades if t["pnl_rupees"] < 0]

    total_count = len(all_trades)
    open_count = sum(1 for t in all_trades if t["is_open"])
    closed_count = len(closed_trades)
    win_count = len(wins)
    loss_count = len(losses)

    closed_pnl = round(sum(t["pnl_rupees"] for t in closed_trades), 2)
    avg_pnl = round(closed_pnl / closed_count, 2) if closed_count > 0 else 0.0
    avg_win = round(sum(t["pnl_rupees"] for t in wins) / win_count, 2) if win_count > 0 else 0.0
    avg_loss = round(sum(t["pnl_rupees"] for t in losses) / loss_count, 2) if loss_count > 0 else 0.0
    max_win = max((t["pnl_rupees"] for t in closed_trades), default=0.0)
    max_loss = min((t["pnl_rupees"] for t in closed_trades), default=0.0)
    win_rate = round((win_count / closed_count) * 100, 2) if closed_count > 0 else 0.0

    total_win_rs = sum(t["pnl_rupees"] for t in wins)
    total_loss_rs = abs(sum(t["pnl_rupees"] for t in losses))
    profit_factor = round(total_win_rs / total_loss_rs, 2) if total_loss_rs > 0 else 0.0

    # Symbol breakdown
    sym_map = {}
    for t in all_trades:
        sym = t["symbol"]
        if sym not in sym_map:
            sym_map[sym] = {"symbol": sym, "total_trades": 0, "wins": 0, "losses": 0, "total_pnl": 0.0, "closed_count": 0}
        sym_map[sym]["total_trades"] += 1
        if t["is_closed"]:
            sym_map[sym]["closed_count"] += 1
            sym_map[sym]["total_pnl"] += t["pnl_rupees"]
            if t["pnl_rupees"] > 0:
                sym_map[sym]["wins"] += 1
            elif t["pnl_rupees"] < 0:
                sym_map[sym]["losses"] += 1

    symbol_stats = []
    for sym, s in sym_map.items():
        c_cnt = s["closed_count"]
        w_cnt = s["wins"]
        s["total_pnl"] = round(s["total_pnl"], 2)
        s["avg_pnl"] = round(s["total_pnl"] / c_cnt, 2) if c_cnt > 0 else 0.0
        s["win_rate"] = round((w_cnt / c_cnt) * 100, 2) if c_cnt > 0 else 0.0
        symbol_stats.append(s)

    symbol_stats.sort(key=lambda x: x["total_pnl"], reverse=True)

    # Gemini AI specific KPI metrics across all GeminiAI trades
    gemini_trades = [
        t for t in all_trades
        if str((t.get("raw") or {}).get("setup_type", "")).upper() == "GEMINIAI"
        or str((t.get("raw") or {}).get("verdict_label", "")).upper() == "GEMINIAI"
        or str((t.get("raw") or {}).get("ai_model_name", "")).upper() == "GEMINIAI"
    ]
    gemini_closed = [t for t in gemini_trades if t["is_closed"]]
    gemini_wins = [t for t in gemini_closed if t["pnl_rupees"] > 0]
    gemini_losses = [t for t in gemini_closed if t["pnl_rupees"] < 0]
    gemini_total_trades = len(gemini_trades)
    gemini_closed_count = len(gemini_closed)
    gemini_total_pnl = round(sum(t["pnl_rupees"] for t in gemini_closed), 2)
    gemini_win_rate = round((len(gemini_wins) / gemini_closed_count) * 100, 2) if gemini_closed_count > 0 else 0.0
    gemini_avg_pnl = round(gemini_total_pnl / gemini_closed_count, 2) if gemini_closed_count > 0 else 0.0

    gemini_stats = {
        "total_trades": gemini_total_trades,
        "closed_trades": gemini_closed_count,
        "wins": len(gemini_wins),
        "losses": len(gemini_losses),
        "win_rate": gemini_win_rate,
        "total_pnl": gemini_total_pnl,
        "avg_pnl": gemini_avg_pnl,
    }

    # Consecutive wins streak on closed trades sorted by closed_at
    closed_trades.sort(key=lambda x: x.get("closed_at") or "")
    consecutive_wins = 0
    for t in reversed(closed_trades):
        if t["pnl_rupees"] > 0:
            consecutive_wins += 1
        else:
            break

    # Holding period analysis from closed trades
    from datetime import datetime
    durations = []
    for t in closed_trades:
        if t.get("opened_at") and t.get("closed_at"):
            try:
                op = datetime.fromisoformat(str(t["opened_at"]).replace("Z", "+00:00"))
                cl = datetime.fromisoformat(str(t["closed_at"]).replace("Z", "+00:00"))
                dur = (cl - op).total_seconds() / 60.0
                if dur >= 0:
                    durations.append(dur)
            except Exception:
                continue

    if durations:
        under_5 = sum(1 for d in durations if d < 5)
        five_to_15 = sum(1 for d in durations if 5 <= d < 15)
        fifteen_to_30 = sum(1 for d in durations if 15 <= d < 30)
        thirty_to_60 = sum(1 for d in durations if 30 <= d < 60)
        over_60 = sum(1 for d in durations if d >= 60)
        sorted_durations = sorted(durations)
        median_idx = len(sorted_durations) // 2
        median = sorted_durations[median_idx]
        n_d = len(durations)
        holding_analysis = {
            "avg_duration_minutes": round(sum(durations) / n_d, 1),
            "median_duration_minutes": round(median, 1),
            "min_duration_minutes": round(min(durations), 1),
            "max_duration_minutes": round(max(durations), 1),
            "distribution": {
                "under_5min": under_5,
                "5_to_15min": five_to_15,
                "15_to_30min": fifteen_to_30,
                "30_to_60min": thirty_to_60,
                "over_60min": over_60,
            },
            "distribution_pct": {
                "under_5min": round((under_5 / n_d) * 100, 1),
                "5_to_15min": round((five_to_15 / n_d) * 100, 1),
                "15_to_30min": round((fifteen_to_30 / n_d) * 100, 1),
                "30_to_60min": round((thirty_to_60 / n_d) * 100, 1),
                "over_60min": round((over_60 / n_d) * 100, 1),
            },
            "fastest_trade": _format_duration(min(durations)),
            "slowest_trade": _format_duration(max(durations)),
        }
    else:
        holding_analysis = {
            "avg_duration_minutes": 0,
            "median_duration_minutes": 0,
            "min_duration_minutes": 0,
            "max_duration_minutes": 0,
            "distribution": {"under_5min": 0, "5_to_15min": 0, "15_to_30min": 0, "30_to_60min": 0, "over_60min": 0},
            "distribution_pct": {"under_5min": 0, "5_to_15min": 0, "15_to_30min": 0, "30_to_60min": 0, "over_60min": 0},
            "fastest_trade": None,
            "slowest_trade": None,
        }

    out = {
        "total": total_count,
        "open_count": open_count,
        "closed_count": closed_count,
        "wins": win_count,
        "losses": loss_count,
        "closed_pnl": closed_pnl,
        "avg_pnl": avg_pnl,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "max_win": max_win,
        "max_loss": max_loss,
        "win_rate": win_rate,
        "profit_factor": profit_factor,
        "consecutive_wins": consecutive_wins,
        "open_trades": open_rows,
        "symbol_breakdown": symbol_stats,
        "gemini_stats": gemini_stats,
        "holding_analysis": holding_analysis,
    }
    return out


def _calculate_holding_analysis(where: str, params: tuple) -> dict:
    """Calculate holding period distribution and metrics."""
    from datetime import datetime

    # Build WHERE clause properly
    if where:
        sql_where = f"{where} AND ((status = 'CLOSED' OR status LIKE 'CLOSED_%') OR status IN ('Dead Trade', 'TF-1H-Cross')) AND closed_at IS NOT NULL"
    else:
        sql_where = "WHERE ((status = 'CLOSED' OR status LIKE 'CLOSED_%') OR status IN ('Dead Trade', 'TF-1H-Cross')) AND closed_at IS NOT NULL"

    rows = _q(
        f"SELECT opened_at, closed_at, status FROM paper_trades {sql_where}", params
    )

    if not rows:
        return {
            "avg_duration_minutes": 0,
            "median_duration_minutes": 0,
            "min_duration_minutes": 0,
            "max_duration_minutes": 0,
            "distribution": {
                "under_5min": 0,
                "5_to_15min": 0,
                "15_to_30min": 0,
                "30_to_60min": 0,
                "over_60min": 0,
            },
            "fastest_trade": None,
            "slowest_trade": None,
        }

    durations = []
    for r in rows:
        try:
            opened = datetime.fromisoformat(r["opened_at"].replace("Z", "+00:00"))
            closed = datetime.fromisoformat(r["closed_at"].replace("Z", "+00:00"))
            duration_min = (closed - opened).total_seconds() / 60
            durations.append(duration_min)
        except (ValueError, TypeError, KeyError):
            continue

    if not durations:
        return {
            "avg_duration_minutes": 0,
            "median_duration_minutes": 0,
            "min_duration_minutes": 0,
            "max_duration_minutes": 0,
            "distribution": {
                "under_5min": 0,
                "5_to_15min": 0,
                "15_to_30min": 0,
                "30_to_60min": 0,
                "over_60min": 0,
            },
            "fastest_trade": None,
            "slowest_trade": None,
        }

    # Calculate distribution
    under_5 = sum(1 for d in durations if d < 5)
    five_to_15 = sum(1 for d in durations if 5 <= d < 15)
    fifteen_to_30 = sum(1 for d in durations if 15 <= d < 30)
    thirty_to_60 = sum(1 for d in durations if 30 <= d < 60)
    over_60 = sum(1 for d in durations if d >= 60)

    # Sort for median
    sorted_durations = sorted(durations)
    median_idx = len(sorted_durations) // 2
    median = sorted_durations[median_idx] if sorted_durations else 0

    return {
        "avg_duration_minutes": round(sum(durations) / len(durations), 1),
        "median_duration_minutes": round(median, 1),
        "min_duration_minutes": round(min(durations), 1),
        "max_duration_minutes": round(max(durations), 1),
        "distribution": {
            "under_5min": under_5,
            "5_to_15min": five_to_15,
            "15_to_30min": fifteen_to_30,
            "30_to_60min": thirty_to_60,
            "over_60min": over_60,
        },
        "distribution_pct": {
            "under_5min": round((under_5 / len(durations)) * 100, 1)
            if durations
            else 0,
            "5_to_15min": round((five_to_15 / len(durations)) * 100, 1)
            if durations
            else 0,
            "15_to_30min": round((fifteen_to_30 / len(durations)) * 100, 1)
            if durations
            else 0,
            "30_to_60min": round((thirty_to_60 / len(durations)) * 100, 1)
            if durations
            else 0,
            "over_60min": round((over_60 / len(durations)) * 100, 1)
            if durations
            else 0,
        },
        "fastest_trade": _format_duration(min(durations)),
        "slowest_trade": _format_duration(max(durations)),
    }


def _format_duration(minutes: float) -> str:
    """Format duration in human-readable format."""
    if minutes < 1:
        return f"{int(minutes * 60)}s"
    elif minutes < 60:
        return f"{int(minutes)}m"
    else:
        hours = int(minutes / 60)
        mins = int(minutes % 60)
        return f"{hours}h {mins}m" if mins > 0 else f"{hours}h"


def _calculate_consecutive_wins(where: str, params: tuple) -> int:
    """Calculate current consecutive wins/losses streak."""
    # Build WHERE clause properly
    if where:
        sql_where = f"{where} AND ((status = 'CLOSED' OR status LIKE 'CLOSED_%') OR status IN ('Dead Trade', 'TF-1H-Cross'))"
    else:
        sql_where = (
            "WHERE ((status = 'CLOSED' OR status LIKE 'CLOSED_%') OR status IN ('Dead Trade', 'TF-1H-Cross'))"
        )

    rows = _q(
        f"SELECT status, pnl_rupees FROM paper_trades {sql_where} ORDER BY closed_at DESC LIMIT 20",
        params,
    )
    streak = 0
    for r in rows:
        pnl = float(r.get("pnl_rupees") or 0.0)
        if pnl > 0:
            streak += 1
        else:
            break
    return streak


@app.post("/api/paper_trades/close", dependencies=[Depends(authenticate)])
async def manual_close_paper_trade(trade_id: int = Query(...)):
    import re

    rows = _q("SELECT * FROM paper_trades WHERE id=?", (trade_id,))
    if not rows:
        return JSONResponse({"ok": False, "error": "Trade not found"}, status_code=404)
    row = rows[0]
    if row.get("status") != "OPEN":
        return JSONResponse(
            {"ok": False, "error": "Trade is already closed"}, status_code=400
        )

    # Check if this trade is part of a TFSS spread; if so, close all paired legs
    trades_to_close = [row]
    reason_str = str(row.get("reason") or "")
    leg_gid = str(row.get("leg_group_id") or "")
    if row.get("setup_type") == "TFSS" or ":TFSS" in leg_gid or "TFSS" in reason_str:
        wings = _q("SELECT * FROM paper_trades WHERE status='OPEN' AND reason LIKE ?", (f"%paired with short leg #{trade_id}%",))
        trades_to_close.extend(wings)
        m = re.search(r"paired with short leg #(\d+)", reason_str)
        if m:
            short_id = int(m.group(1))
            shorts = _q("SELECT * FROM paper_trades WHERE id=? AND status='OPEN'", (short_id,))
            trades_to_close.extend(shorts)
        if leg_gid:
            opened_min = str(row.get("opened_at") or "")[:16]
            if opened_min:
                siblings = _q(
                    "SELECT * FROM paper_trades WHERE status='OPEN' AND leg_group_id=? AND substr(opened_at, 1, 16)=? AND reason NOT LIKE '%paired with short leg #%'",
                    (leg_gid, opened_min),
                )
                trades_to_close.extend(siblings)

    closed_ids, _ = _close_paper_trade_rows(trades_to_close, reason="Manual close via dashboard")
    return {"ok": True, "trade_id": trade_id, "closed_ids": closed_ids}


@app.delete("/api/paper_trades", dependencies=[Depends(authenticate)])
async def delete_paper_trades(
    date_from: str = "",
    date_to: str = "",
    max_duration_minutes: float = None,
    trade_ids: str = "",
):
    """
    Delete paper trades by explicit trade_ids, date range, and/or maximum duration.
    date_from / date_to: ISO date strings e.g. '2026-05-01' or '2026-05-26T23:59:59'
    max_duration_minutes: delete trades with duration (closed_at - opened_at) < max_duration_minutes
    At least one of trade_ids, date_from, date_to, or max_duration_minutes must be provided.
    """
    if trade_ids:
        try:
            pt_to_del = [int(x.strip()) for x in trade_ids.split(",") if x.strip()]
        except ValueError:
            return JSONResponse({"ok": False, "error": "Invalid trade_ids list"}, status_code=400)
        if not pt_to_del:
            return JSONResponse({"ok": False, "error": "No valid trade_ids provided"}, status_code=400)
        conn = _db_writable()
        try:
            with conn:
                ph_pt = ",".join("?" for _ in pt_to_del)
                conn.execute(f"UPDATE decision_audit SET trade_id = NULL WHERE trade_id IN ({ph_pt})", tuple(pt_to_del))
                conn.execute(f"DELETE FROM trade_autopsies WHERE trade_id IN ({ph_pt})", tuple(pt_to_del))
                cur = conn.execute(f"DELETE FROM paper_trades WHERE id IN ({ph_pt})", tuple(pt_to_del))
                deleted_cnt = cur.rowcount
        finally:
            conn.close()
        return {"ok": True, "deleted": deleted_cnt, "paper_deleted": deleted_cnt, "multileg_deleted": 0}

    if not date_from and not date_to and max_duration_minutes is None:
        return JSONResponse(
            {"ok": False, "error": "Provide at least date_from, date_to, or max_duration_minutes"},
            status_code=400,
        )
    clauses = []
    params: list = []
    if date_from:
        clauses.append("opened_at >= ?")
        params.append(date_from)
    if date_to:
        end = date_to if "T" in date_to else date_to + "T23:59:59"
        clauses.append("opened_at <= ?")
        params.append(end)
    where_pt = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    pt_rows = _q(f"SELECT id, opened_at, closed_at FROM paper_trades {where_pt}", tuple(params))
    pt_to_del = []
    for r in pt_rows:
        if max_duration_minutes is not None:
            if not r.get("closed_at") or not r.get("opened_at"):
                continue
            try:
                o = datetime.fromisoformat(r["opened_at"].replace("Z", "+00:00"))
                c = datetime.fromisoformat(r["closed_at"].replace("Z", "+00:00"))
                if (c - o).total_seconds() / 60.0 < float(max_duration_minutes):
                    pt_to_del.append(r["id"])
            except Exception:
                continue
        else:
            pt_to_del.append(r["id"])

    ml_clauses = ["trade_mode = 'PAPER'"] + clauses
    where_ml = "WHERE " + " AND ".join(ml_clauses)
    ml_rows = _q(f"SELECT id, opened_at, closed_at FROM multi_leg_trades {where_ml}", tuple(params))
    ml_to_del = []
    for r in ml_rows:
        if max_duration_minutes is not None:
            if not r.get("closed_at") or not r.get("opened_at"):
                continue
            try:
                o = datetime.fromisoformat(r["opened_at"].replace("Z", "+00:00"))
                c = datetime.fromisoformat(r["closed_at"].replace("Z", "+00:00"))
                if (c - o).total_seconds() / 60.0 < float(max_duration_minutes):
                    ml_to_del.append(r["id"])
            except Exception:
                continue
        else:
            ml_to_del.append(r["id"])

    total_deleted = len(pt_to_del) + len(ml_to_del)

    conn = _db_writable()
    try:
        with conn:
            if pt_to_del:
                ph_pt = ",".join("?" for _ in pt_to_del)
                conn.execute(f"UPDATE decision_audit SET trade_id = NULL WHERE trade_id IN ({ph_pt})", tuple(pt_to_del))
                conn.execute(f"DELETE FROM trade_autopsies WHERE trade_id IN ({ph_pt})", tuple(pt_to_del))
                conn.execute(f"DELETE FROM paper_trades WHERE id IN ({ph_pt})", tuple(pt_to_del))
            if ml_to_del:
                ph_ml = ",".join("?" for _ in ml_to_del)
                conn.execute(f"DELETE FROM multi_leg_legs WHERE trade_id IN ({ph_ml})", tuple(ml_to_del))
                conn.execute(f"DELETE FROM multi_leg_trades WHERE id IN ({ph_ml})", tuple(ml_to_del))
            conn.commit()
    finally:
        conn.close()

    return {
        "ok": True,
        "deleted": total_deleted,
        "paper_deleted": len(pt_to_del),
        "multileg_deleted": len(ml_to_del),
        "date_from": date_from,
        "date_to": date_to,
        "max_duration_minutes": max_duration_minutes,
    }


@app.delete("/api/paper_trades/{trade_id}", dependencies=[Depends(authenticate)])
async def delete_paper_trade(trade_id: int):
    """Delete a single paper trade by ID."""
    conn = _db_writable()
    try:
        with conn:
            # Check trade exists
            row = conn.execute(
                "SELECT id FROM paper_trades WHERE id = ?", (trade_id,)
            ).fetchone()
            if not row:
                return JSONResponse(
                    {"ok": False, "error": f"Paper trade {trade_id} not found"},
                    status_code=404,
                )

            # Clear audit references
            conn.execute(
                "UPDATE decision_audit SET trade_id = NULL WHERE trade_id = ?",
                (trade_id,),
            )
            conn.execute(
                "DELETE FROM trade_autopsies WHERE trade_id = ?", (trade_id,)
            )
            conn.execute(
                "DELETE FROM paper_trades WHERE id = ?", (trade_id,)
            )
            conn.commit()
    finally:
        conn.close()

    return {"ok": True, "deleted": 1, "trade_id": trade_id}


@app.get("/api/paper_equity")
async def get_paper_equity(symbol: str = ""):
    clauses = ["((status = 'CLOSED' OR status LIKE 'CLOSED_%') OR status IN ('Dead Trade', 'TF-1H-Cross'))"]
    params: list = []
    if symbol:
        clauses.append("symbol=?")
        params.append(symbol.upper().strip())
    where = "WHERE " + " AND ".join(clauses)
    rows = _q(
        f"SELECT closed_at, pnl_rupees FROM paper_trades {where} ORDER BY closed_at",
        tuple(params),
    )

    clauses_ml = ["status != 'OPEN' AND status != 'QUARANTINED' AND closed_at IS NOT NULL", "trade_mode = 'PAPER'"]
    params_ml: list = []
    if symbol:
        clauses_ml.append("symbol=?")
        params_ml.append(symbol.upper().strip())
    where_ml = "WHERE " + " AND ".join(clauses_ml)
    ml_rows = _q(
        f"SELECT closed_at, total_pnl AS pnl_rupees FROM multi_leg_trades {where_ml} ORDER BY closed_at",
        tuple(params_ml),
    )

    combined = rows + ml_rows
    combined.sort(key=lambda r: r.get("closed_at") or "")

    equity = 0.0
    out = []
    for row in combined:
        equity += float(row.get("pnl_rupees") or 0.0)
        out.append(
            {
                "closed_at": row.get("closed_at"),
                "pnl_rupees": round(float(row.get("pnl_rupees") or 0.0), 2),
                "equity": round(equity, 2),
            }
        )
    return out


# ── Zerodha Broker and Settings API Endpoints ───────────────────────────────


@app.get("/api/settings", dependencies=[Depends(authenticate)])
async def get_settings():
    from config.runtime_config import load_runtime_config

    return load_runtime_config()


@app.post("/api/settings", dependencies=[Depends(authenticate)])
async def post_settings(data: dict):
    from config.runtime_config import update_runtime_config

    # Partial-merge persist: replacing the whole file would silently DROP every
    # key absent from the request body (irreversible settings wipe).
    try:
        update_runtime_config(data)
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return {"status": "SUCCESS", "message": "Runtime settings updated successfully"}


@app.get("/api/settings/cps-status", dependencies=[Depends(authenticate)])
def get_cps_status():
    from src.engine.conditional_premium_strangle import latest_status

    return latest_status()


@app.get("/api/decision_matrix", dependencies=[Depends(authenticate)])
async def get_decision_matrix():
    import json
    from config.decision_matrix_loader import DECISION_MATRIX_PATH, load_decision_matrix
    try:
        if DECISION_MATRIX_PATH.exists():
            with open(DECISION_MATRIX_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        log.warning("Could not read decision_matrix.json directly: %s", e)
    return load_decision_matrix()


@app.post("/api/decision_matrix", dependencies=[Depends(authenticate)])
async def post_decision_matrix(data: dict):
    from config.decision_matrix_loader import save_decision_matrix, validate_decision_matrix
    errors = validate_decision_matrix(data)
    if errors:
        raise HTTPException(
            status_code=400,
            detail={"status": "ERROR", "message": "Validation failed", "errors": errors},
        )
    success = save_decision_matrix(data)
    if not success:
        raise HTTPException(
            status_code=500,
            detail={"status": "ERROR", "message": "Failed to atomically save decision matrix config"},
        )
    return {"status": "SUCCESS", "message": "Decision matrix configuration updated successfully"}


# Threading locks for cache globals to prevent race conditions
import threading as _dash_threading
_positions_cache = None
_positions_cache_ts = 0.0
_positions_failure_ts = 0.0
_KITE_FAILURE_COOLDOWN_SECONDS = 30.0
_positions_cache_lock = _dash_threading.Lock()
_margins_cache_lock = _dash_threading.Lock()


def _fetch_real_kite_positions(kite) -> list[dict]:
    global _positions_cache, _positions_cache_ts, _positions_failure_ts
    now = time.time()
    with _positions_cache_lock:
        if _positions_cache is not None and (now - _positions_cache_ts) < 10.0:
            return _positions_cache
        if (
            _positions_failure_ts
            and (now - _positions_failure_ts) < _KITE_FAILURE_COOLDOWN_SECONDS
        ):
            return _positions_cache if _positions_cache is not None else []

    try:
        from config.runtime_config import load_runtime_config
        from src.engine.symbol_resolver import resolve_instrument

        shadow_mode = load_runtime_config().get("live_shadow_mode", True)
        positions_data = kite.positions()
        net_positions = positions_data.get("net", [])

        # Fetch active GTTs to map to positions
        gtt_map = {}
        try:
            gtt_list = kite.get_gtts() or []
            for gtt in gtt_list:
                if gtt.get("status") == "active":
                    cond = gtt.get("condition", {})
                    tsym = cond.get("tradingsymbol")
                    if tsym:
                        gtt_map[str(tsym).upper()] = gtt
        except Exception as ge:
            log.warning(
                "Failed to fetch GTTs from Kite in _fetch_real_kite_positions: %s", ge
            )

        open_db_trades = _q(
            "SELECT * FROM live_trades WHERE status='OPEN' AND (trade_status IS NULL OR trade_status != 'SHADOW')"
        )
        db_map = {}
        db_fallback_map = {}
        for t in open_db_trades:
            strike_val = float(t["strike"]) if t.get("strike") is not None else None
            expiry_val = t.get("expiry") or ""
            resolved = None
            if expiry_val:
                resolved = resolve_instrument(
                    t["symbol"], expiry_val, strike_val or 0.0, t["option_type"]
                )
            if resolved and resolved.get("tradingsymbol"):
                db_map[(resolved["tradingsymbol"].upper(), t["side"].upper())] = t
            else:
                key = (
                    t["symbol"].upper(),
                    t["option_type"].upper(),
                    strike_val,
                    t["side"].upper(),
                )
                db_fallback_map[key] = t

        parsed_positions = []
        for pos in net_positions:
            qty = int(pos.get("quantity", 0))
            if qty == 0:
                continue

            tradingsymbol = pos.get("tradingsymbol", "")

            symbol = tradingsymbol
            option_type = "FUT"
            strike = None

            m_opt = re.match(
                r"^([A-Z\-]+)(\d{2}[A-Z]{3}|\d{2}[0-9OND][0-9]{2})(\d+)(CE|PE)$",
                tradingsymbol,
                re.IGNORECASE,
            )
            if m_opt:
                symbol = m_opt.group(1).upper()
                option_type = m_opt.group(4).upper()
                strike = float(m_opt.group(3))
            else:
                m_fut = re.match(
                    r"^([A-Z\-]+)(\d{2}[A-Z]{3}|\d{2}[0-9OND][0-9]{2})(FUT)?$",
                    tradingsymbol,
                    re.IGNORECASE,
                )
                if m_fut:
                    symbol = m_fut.group(1).upper()
                    option_type = "FUT"

            # Resolve position's expiry first
            from src.engine.symbol_resolver import (
                get_expiry_for_tradingsymbol,
                resolve_instrument,
            )

            expiry_val = get_expiry_for_tradingsymbol(tradingsymbol)
            if not expiry_val:
                m_opt = re.match(
                    r"^([A-Z\-]+)(\d{2}[A-Z]{3}|\d{2}[0-9OND][0-9]{2})(\d+)(CE|PE)$",
                    tradingsymbol,
                    re.IGNORECASE,
                )
                if m_opt:
                    expiry_val = m_opt.group(2).upper()
                else:
                    m_fut = re.match(
                        r"^([A-Z\-]+)(\d{2}[A-Z]{3}|\d{2}[0-9OND][0-9]{2})(FUT)?$",
                        tradingsymbol,
                        re.IGNORECASE,
                    )
                    if m_fut:
                        expiry_val = m_fut.group(2).upper()

            if not expiry_val:
                expiry_val = "—"

            # Resolve lot_size using the resolved expiry and instrument details
            lot_size = 1
            if expiry_val and expiry_val != "—":
                try:
                    res_inst = resolve_instrument(
                        symbol, expiry_val, strike or 0.0, option_type
                    )
                    if res_inst and res_inst.get("lot_size"):
                        lot_size = int(res_inst["lot_size"])
                except Exception as le:
                    log.debug("Failed to resolve instrument lot_size: %s", le)
            if lot_size == 1:
                lot_size = LOT_SIZES.get(symbol.upper(), LOT_SIZES.get(symbol, 1))

            side = "BUY" if qty > 0 else "SELL"
            exchange = pos.get("exchange", "")

            if exchange == "MCX":
                lots_count = abs(qty)
            else:
                # BUG-M3 FIX: Use integer rounding for NSE lots (no fractional lots)
                lots_count = round(abs(qty) / lot_size)

            pnl = float(pos.get("pnl", 0.0))
            cmp = float(pos.get("last_price", 0.0))
            entry_px = float(
                pos.get("average_price")
                or pos.get("buy_price")
                or pos.get("sell_price")
                or 0.0
            )

            db_trade = db_map.get((tradingsymbol.upper(), side.upper()))

            if not db_trade:
                candidate_db_trade = db_fallback_map.get(
                    (symbol, option_type, strike, side.upper())
                )
                if candidate_db_trade:
                    db_expiry = candidate_db_trade.get("expiry") or ""

                    # Helper to smart-match expiries (YYYY-MM-DD vs YYMMM etc)
                    def _expiries_match(e1: str, e2: str) -> bool:
                        if not e1 or not e2 or e1 == "—" or e2 == "—":
                            return False
                        e1_clean = e1.strip().upper().replace("-", "")
                        e2_clean = e2.strip().upper().replace("-", "")
                        if e1_clean == e2_clean:
                            return True

                        def standardize(e: str) -> str:
                            if len(e) == 8 and e.isdigit():
                                return f"20{e[2:4]}-{e[4:6]}-{e[6:]}"
                            m = re.match(r"^(\d{2})([A-Z]{3})$", e)
                            if m:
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
                                return f"20{m.group(1)}-{months.get(m.group(2), '01')}"
                            return e

                        s1 = standardize(e1_clean)
                        s2 = standardize(e2_clean)
                        return s1 == s2 or s1.startswith(s2) or s2.startswith(s1)

                    if _expiries_match(expiry_val, db_expiry):
                        db_trade = candidate_db_trade

            if db_trade and db_trade.get("expiry"):
                expiry_val = db_trade.get("expiry")

            if db_trade:
                db_lots = int(db_trade.get("lots") or 1)
                db_side = db_trade.get("side", "BUY").upper()
                db_qty = db_lots if exchange == "MCX" else db_lots * lot_size

                sl_val = (
                    db_trade.get("sl_premium") or db_trade.get("sl_underlying") or "—"
                )
                tgt_val = (
                    db_trade.get("target_premium")
                    or db_trade.get("target_underlying")
                    or "—"
                )

                if sl_val == "—" or tgt_val == "—":
                    gtt = gtt_map.get(tradingsymbol.upper())
                    if gtt and gtt.get("status") == "active":
                        cond = gtt.get("condition", {})
                        triggers = [float(x) for x in cond.get("trigger_values", [])]
                        if len(triggers) == 2:
                            t1, t2 = triggers[0], triggers[1]
                            if side == "BUY":
                                if sl_val == "—":
                                    sl_val = min(t1, t2)
                                if tgt_val == "—":
                                    tgt_val = max(t1, t2)
                            else:
                                if sl_val == "—":
                                    sl_val = max(t1, t2)
                                if tgt_val == "—":
                                    tgt_val = min(t1, t2)
                        elif len(triggers) == 1:
                            t = triggers[0]
                            if side == "BUY":
                                if t < entry_px:
                                    if sl_val == "—":
                                        sl_val = t
                                else:
                                    if tgt_val == "—":
                                        tgt_val = t
                            else:
                                if t > entry_px:
                                    if sl_val == "—":
                                        sl_val = t
                                else:
                                    if tgt_val == "—":
                                        tgt_val = t

                trade_status = db_trade.get("trade_status") or "LIVE"
                is_direct_kite_db = (
                    (db_trade.get("setup_type") or "").upper() == "DIRECT_KITE"
                    or (db_trade.get("broker_order_id") or "").lower() == "direct"
                )
                exit_mode_val = "KITE" if is_direct_kite_db else "BOT"

                # Check for same-expiry split where user has manual overlay on a bot-placed trade
                if not is_direct_kite_db and db_side == side and abs(qty) > db_qty:
                    # 1. BOT portion
                    if option_type == "FUT":
                        bot_entry = float(db_trade.get("entry_underlying") or entry_px)
                    else:
                        bot_entry = float(
                            db_trade.get("entry_premium")
                            or db_trade.get("entry_underlying")
                            or entry_px
                        )

                    bot_pnl = (
                        (cmp - bot_entry) * db_lots * lot_size
                        if side == "BUY"
                        else (bot_entry - cmp) * db_lots * lot_size
                    )

                    parsed_positions.append(
                        {
                            "symbol": symbol,
                            "expiry": expiry_val,
                            "side": side,
                            "option_type": option_type,
                            "strike": strike,
                            "lots": db_lots,
                            "lot_size": lot_size,
                            "quantity": db_lots if exchange == "MCX" else db_lots * lot_size,
                            "entry_premium": bot_entry,
                            "cmp": cmp,
                            "sl_premium": sl_val,
                            "target_premium": tgt_val,
                            "pnl_rupees": round(bot_pnl, 2),
                            "exit_mode": "BOT",
                            "trade_status": trade_status,
                            "status": "OPEN",
                            "tradingsymbol": tradingsymbol,
                        }
                    )

                    # 2. KITE/Manual portion
                    manual_lots = lots_count - db_lots
                    manual_pnl = pnl - bot_pnl

                    parsed_positions.append(
                        {
                            "symbol": symbol,
                            "expiry": expiry_val,
                            "side": side,
                            "option_type": option_type,
                            "strike": strike,
                            "lots": manual_lots,
                            "lot_size": lot_size,
                            "quantity": manual_lots if exchange == "MCX" else manual_lots * lot_size,
                            "entry_premium": entry_px,
                            "cmp": cmp,
                            "sl_premium": "—",
                            "target_premium": "—",
                            "pnl_rupees": round(manual_pnl, 2),
                            "exit_mode": "KITE",
                            "trade_status": "LIVE",
                            "status": "OPEN",
                            "tradingsymbol": tradingsymbol,
                        }
                    )
                else:
                    # Single trade display (BOT trade, or adopted DIRECT_KITE position)
                    if is_direct_kite_db and entry_px > 0:
                        bot_entry = entry_px
                    elif option_type == "FUT":
                        bot_entry = float(db_trade.get("entry_underlying") or entry_px)
                    else:
                        bot_entry = float(
                            db_trade.get("entry_premium")
                            or db_trade.get("entry_underlying")
                            or entry_px
                        )

                    parsed_positions.append(
                        {
                            "symbol": symbol,
                            "expiry": expiry_val,
                            "side": side,
                            "option_type": option_type,
                            "strike": strike,
                            "lots": lots_count,
                            "lot_size": lot_size,
                            "quantity": abs(qty),
                            "entry_premium": bot_entry,
                            "cmp": cmp,
                            "sl_premium": sl_val,
                            "target_premium": tgt_val,
                            "pnl_rupees": pnl,
                            "exit_mode": exit_mode_val,
                            "setup_type": db_trade.get("setup_type"),
                            "broker_order_id": db_trade.get("broker_order_id"),
                            "trade_status": trade_status,
                            "status": "OPEN",
                            "tradingsymbol": tradingsymbol,
                        }
                    )
            else:
                sl_val = "—"
                tgt_val = "—"
                gtt = gtt_map.get(tradingsymbol.upper())
                if gtt and gtt.get("status") == "active":
                    cond = gtt.get("condition", {})
                    triggers = [float(x) for x in cond.get("trigger_values", [])]
                    if len(triggers) == 2:
                        t1, t2 = triggers[0], triggers[1]
                        if side == "BUY":
                            sl_val = min(t1, t2)
                            tgt_val = max(t1, t2)
                        else:
                            sl_val = max(t1, t2)
                            tgt_val = min(t1, t2)
                    elif len(triggers) == 1:
                        t = triggers[0]
                        if side == "BUY":
                            if t < entry_px:
                                sl_val = t
                            else:
                                tgt_val = t
                        else:
                            if t > entry_px:
                                sl_val = t
                            else:
                                tgt_val = t

                parsed_positions.append(
                    {
                        "symbol": symbol,
                        "expiry": expiry_val,
                        "side": side,
                        "option_type": option_type,
                        "strike": strike,
                        "lots": lots_count,
                        "lot_size": lot_size,
                        "quantity": abs(qty),
                        "entry_premium": entry_px,
                        "cmp": cmp,
                        "sl_premium": sl_val,
                        "target_premium": tgt_val,
                        "pnl_rupees": pnl,
                        "exit_mode": "KITE",
                        "trade_status": "LIVE",
                        "status": "OPEN",
                        "tradingsymbol": tradingsymbol,
                    }
                )
        with _positions_cache_lock:
            _positions_cache = parsed_positions
            _positions_cache_ts = now
            _positions_failure_ts = 0.0
        return parsed_positions
    except Exception as e:
        with _positions_cache_lock:
            _positions_failure_ts = now
        err_msg = str(e).lower()
        if "api_key" in err_msg or "token" in err_msg:
            try:
                from src.services.zerodha_auth import invalidate_token
                invalidate_token()
            except Exception:
                pass
        log.error(
            "Failed to fetch positions from Kite; using cached data for %.0fs: %s",
            _KITE_FAILURE_COOLDOWN_SECONDS,
            e,
        )
        with _positions_cache_lock:
            return _positions_cache if _positions_cache is not None else []


_kite_closed_trades_cache = None
_kite_closed_trades_cache_ts = 0.0


def _get_kite_closed_trades(kite) -> list[dict]:
    global _kite_closed_trades_cache, _kite_closed_trades_cache_ts
    now = time.time()
    if _kite_closed_trades_cache is not None and (now - _kite_closed_trades_cache_ts) < 15.0:
        return _kite_closed_trades_cache

    import re
    from datetime import datetime

    import pytz

    from config.runtime_config import load_runtime_config
    from config.settings import LOT_SIZES

    shadow_mode = load_runtime_config().get("live_shadow_mode", True)

    try:
        positions_data = kite.positions()
        net_positions = positions_data.get("net", [])
    except Exception as e:
        log.error("Failed to fetch positions in _get_kite_closed_trades: %s", e)
        return []

    closed_positions = []

    # Fetch orders to map exact close times and entry sides
    orders = []
    try:
        orders = kite.orders() or []
    except Exception as oe:
        log.warning("Failed to fetch orders in _get_kite_closed_trades: %s", oe)

    completed_orders_map = {}
    for o in orders:
        if o.get("status") == "COMPLETE":
            tsym = o.get("tradingsymbol", "").upper()
            if tsym:
                if tsym not in completed_orders_map:
                    completed_orders_map[tsym] = []
                completed_orders_map[tsym].append(o)

    for tsym in completed_orders_map:
        completed_orders_map[tsym].sort(
            key=lambda x: str(x.get("order_timestamp") or "")
        )

    for pos in net_positions:
        qty = int(pos.get("quantity", 0))
        if qty != 0:
            continue

        buy_qty = int(pos.get("buy_quantity", 0))
        sell_qty = int(pos.get("sell_quantity", 0))
        if buy_qty == 0 and sell_qty == 0:
            continue

        tradingsymbol = pos.get("tradingsymbol", "").upper()
        pnl = float(pos.get("pnl", 0.0))

        # Parse fields
        symbol = tradingsymbol
        option_type = "FUT"
        strike = None

        m_opt = re.match(
            r"^([A-Z\-]+)(\d{2}[A-Z]{3})(\d+)(CE|PE)$", tradingsymbol, re.IGNORECASE
        )
        if m_opt:
            symbol = m_opt.group(1).upper()
            option_type = m_opt.group(4).upper()
            strike = float(m_opt.group(3))
        else:
            m_fut = re.match(
                r"^([A-Z\-]+)(\d{2}[A-Z]{3})(FUT)?$", tradingsymbol, re.IGNORECASE
            )
            if m_fut:
                symbol = m_fut.group(1).upper()
                option_type = "FUT"

        # Expiry
        from src.engine.symbol_resolver import get_expiry_for_tradingsymbol

        expiry_val = get_expiry_for_tradingsymbol(tradingsymbol)
        if not expiry_val:
            m_opt = re.match(
                r"^([A-Z\-]+)(\d{2}[A-Z]{3}|\d{2}[0-9OND][0-9]{2})(\d+)(CE|PE)$",
                tradingsymbol,
                re.IGNORECASE,
            )
            if m_opt:
                expiry_val = m_opt.group(2).upper()
            else:
                m_fut = re.match(
                    r"^([A-Z\-]+)(\d{2}[A-Z]{3}|\d{2}[0-9OND][0-9]{2})(FUT)?$",
                    tradingsymbol,
                    re.IGNORECASE,
                )
                if m_fut:
                    expiry_val = m_fut.group(2).upper()

        if not expiry_val:
            expiry_val = "—"

        side = "BUY"
        closed_at = None

        tsym_orders = completed_orders_map.get(tradingsymbol, [])
        if tsym_orders:
            entry_order = tsym_orders[0]
            exit_order = tsym_orders[-1]
            # BUG-M12 FIX: Verify side from position quantity sign instead of order history
            # to handle complex orders (partial fills, amendments) correctly.
            buy_qty = int(pos.get("buy_quantity", 0))
            sell_qty = int(pos.get("sell_quantity", 0))
            if buy_qty > sell_qty:
                side = "BUY"
            elif sell_qty > buy_qty:
                side = "SELL"
            else:
                side = entry_order.get("transaction_type", "BUY").upper()

            raw_ts = exit_order.get("order_timestamp")
            if raw_ts:
                if isinstance(raw_ts, str):
                    closed_at = raw_ts.replace(" ", "T")
                else:
                    closed_at = raw_ts.isoformat()
        else:
            overnight_qty = int(pos.get("overnight_quantity", 0))
            if overnight_qty > 0:
                side = "BUY"
            elif overnight_qty < 0:
                side = "SELL"
            else:
                side = "BUY"

        buy_price = float(pos.get("buy_price") or pos.get("average_price") or 0.0)
        sell_price = float(pos.get("sell_price") or pos.get("average_price") or 0.0)

        if side == "BUY":
            entry_px = buy_price
            exit_px = sell_price
        else:
            entry_px = sell_price
            exit_px = buy_price

        if not closed_at:
            IST = pytz.timezone("Asia/Kolkata")
            closed_at = datetime.now(IST).isoformat()

        lot_size = LOT_SIZES.get(symbol, 1)
        lots_traded = max(buy_qty, sell_qty)
        lots_count = round(lots_traded / lot_size, 2) if lot_size else lots_traded

        closed_positions.append(
            {
                "id": f"kite-{tradingsymbol}",
                "symbol": symbol,
                "expiry": expiry_val,
                "side": side,
                "option_type": option_type,
                "strike": strike,
                "lots": lots_count,
                "entry_premium": entry_px,
                "exit_premium": exit_px,
                "pnl_rupees": round(pnl, 2),
                "status": "CLOSED",
                "closed_at": closed_at,
                "opened_at": None,
                "reason": "Kite Manual Exit",
                "trade_status": "LIVE",
                "exit_mode": "KITE",
                "tradingsymbol": tradingsymbol,
            }
        )

    return closed_positions


def _safe_strike(v) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (ValueError, TypeError):
        return None


def _is_duplicate_closed_trade(kite_pos, db_trades, today_str) -> bool:
    from src.engine.symbol_resolver import resolve_instrument

    ktsym = kite_pos.get("tradingsymbol", "").upper()
    k_strike = _safe_strike(kite_pos.get("strike"))
    k_opt = kite_pos.get("option_type", "").upper()
    k_sym = kite_pos.get("symbol", "").upper()

    for t in db_trades:
        db_close = t.get("closed_at") or ""
        if not db_close.startswith(today_str):
            continue

        db_strike = _safe_strike(t.get("strike"))
        db_opt = t.get("option_type", "").upper()
        db_sym = t.get("symbol", "").upper()

        db_tsym = ""
        db_expiry = t.get("expiry") or ""
        if db_expiry:
            try:
                resolved = resolve_instrument(
                    db_sym, db_expiry, db_strike or 0.0, db_opt
                )
                if resolved:
                    db_tsym = resolved.get("tradingsymbol", "").upper()
            except Exception:
                pass

        if db_tsym and ktsym:
            if db_tsym == ktsym:
                return True
        else:
            if db_sym == k_sym and db_opt == k_opt:
                if (
                    k_strike is None
                    or db_strike is None
                    or abs(db_strike - k_strike) < 0.01
                ):
                    return True
    return False


_open_orders_cache = None
_open_orders_cache_ts = 0.0


@app.get("/api/open_orders")
def get_open_orders():
    global _open_orders_cache, _open_orders_cache_ts
    now = time.time()
    if _open_orders_cache is not None and (now - _open_orders_cache_ts) < 10.0:
        return _open_orders_cache

    from src.engine.live_trading import get_kite_client

    kite = get_kite_client()
    if not kite:
        return []
    try:
        orders = kite.orders() or []
        open_orders = []
        for o in orders:
            status = o.get("status", "")
            if status not in ("COMPLETE", "REJECTED", "CANCELLED"):
                open_orders.append(
                    {
                        "order_timestamp": str(o.get("order_timestamp")),
                        "tradingsymbol": o.get("tradingsymbol"),
                        "transaction_type": o.get("transaction_type"),
                        "order_type": o.get("order_type"),
                        "quantity": o.get("quantity"),
                        "price": o.get("price"),
                        "trigger_price": o.get("trigger_price"),
                        "status": status,
                        "status_message": o.get("status_message") or "",
                    }
                )
        open_orders.sort(key=lambda x: x["order_timestamp"], reverse=True)
        _open_orders_cache = open_orders
        _open_orders_cache_ts = now
        return open_orders
    except Exception as e:
        log.error("Failed to fetch open orders: %s", e)
        return []


@app.get("/api/live_trades")
def get_live_trades(symbol: str = "", status: str = "", limit: int = 300):
    from config.runtime_config import load_runtime_config

    config = load_runtime_config()
    shadow_mode = config.get("live_shadow_mode", True)

    if status.upper() == "OPEN":
        from src.engine.live_trading import get_kite_client

        kite = get_kite_client()
        real_positions = []
        if kite:
            real_positions = _fetch_real_kite_positions(kite)
            # Filter out any closed manual positions (with status="CLOSED")
            real_positions = [
                p
                for p in real_positions
                if p.get("status") != "CLOSED"
                and float(p.get("lots") or p.get("quantity", 0)) != 0
            ]

        real_tsyms_map = {
            (p["tradingsymbol"].upper(), p["side"].upper()): p
            for p in real_positions
            if p.get("tradingsymbol")
        }
        real_keys_map = {
            (
                p["symbol"].upper(),
                p["option_type"].upper(),
                float(p["strike"]) if p.get("strike") is not None else None,
                p["side"].upper(),
            ): p
            for p in real_positions
            if not p.get("tradingsymbol")
        }

        from src.engine.symbol_resolver import resolve_instrument

        if shadow_mode:
            db_rows = _q("SELECT * FROM live_trades WHERE status='OPEN'")
            _enrich_open_trades_with_live_pnl(db_rows)
            _enrich_trade_details(db_rows)

            for row in db_rows:
                strike_val = (
                    float(row["strike"]) if row.get("strike") is not None else None
                )
                expiry_val = row.get("expiry") or ""
                resolved = None
                if expiry_val:
                    resolved = resolve_instrument(
                        row["symbol"], expiry_val, strike_val or 0.0, row["option_type"]
                    )

                db_tsym = (
                    resolved["tradingsymbol"].upper()
                    if (resolved and resolved.get("tradingsymbol"))
                    else ""
                )

                is_duplicate = False
                if db_tsym:
                    if (db_tsym, row["side"].upper()) in real_tsyms_map:
                        is_duplicate = True
                else:
                    key = (
                        row["symbol"].upper(),
                        row["option_type"].upper(),
                        strike_val,
                        row["side"].upper(),
                    )
                    if key in real_keys_map:
                        is_duplicate = True

                if not is_duplicate:
                    real_positions.append(row)

        # Always include open multi-leg legs (LIVE always; SHADOW when shadow_mode is enabled)
        ml_modes_sql = "('SHADOW', 'LIVE')" if shadow_mode else "('LIVE')"
        ml_rows = _q(f"SELECT * FROM multi_leg_trades WHERE status='OPEN' AND trade_mode IN {ml_modes_sql}")
        from config.settings import LOT_SIZES
        from src.engine.accounting import calculate_leg_pnl, calculate_transaction_costs
        from src.engine.trade_plan import is_valid_option_premium

        for ml in ml_rows:
            ml_id = ml["id"]
            ml_sym = (ml.get("symbol") or "").upper().strip()
            ml_base = ml_sym.split()[0] if ml_sym else ""
            ml_lot_size = LOT_SIZES.get(ml_sym, LOT_SIZES.get(ml_base, 1))
            ml_mode = (ml.get("trade_mode") or "SHADOW").upper()
            ml_struct = (ml.get("structure") or ml.get("strategy_type") or "MULTILEG").replace("_", " ")

            spot_res = _q("SELECT price FROM underlying_price WHERE (symbol=? OR symbol=?) ORDER BY fetched_at DESC LIMIT 1", (ml_sym, ml_base))
            current_spot = float(spot_res[0]["price"]) if spot_res else float(ml.get("entry_underlying") or 0.0)

            legs = _q("SELECT * FROM multi_leg_legs WHERE trade_id=? AND status='OPEN' ORDER BY strike, option_type", (ml_id,))
            for leg in legs:
                leg_stk = float(leg.get("strike") or 0.0)
                leg_opt = (leg.get("option_type") or "CE").upper()
                leg_side = (leg.get("side") or "SELL").upper()
                entry_p = float(leg.get("entry_premium") or leg.get("entry_price") or 0.0)
                leg_lots = int(leg.get("lots") or 1)
                leg_exp = str(leg.get("expiry") or ml.get("expiry") or "").strip()

                cmp_res = None
                if leg_exp and leg_stk > 0:
                    cmp_res = _q(
                        "SELECT ltp FROM option_chain_snapshots WHERE (symbol=? OR symbol=?) AND expiry=? AND ABS(strike - ?) < 0.01 AND option_type=? AND ltp IS NOT NULL AND ltp > 0 ORDER BY fetched_at DESC LIMIT 1",
                        (ml_sym, ml_base, leg_exp, leg_stk, leg_opt),
                    )

                leg_cmp = entry_p
                if cmp_res:
                    raw_ltp = float(cmp_res[0]["ltp"])
                    if current_spot > 0:
                        if is_valid_option_premium(leg_stk, leg_opt, raw_ltp, current_spot):
                            leg_cmp = raw_ltp
                    else:
                        leg_cmp = raw_ltp

                leg_pnl = calculate_leg_pnl(
                    entry_premium=entry_p,
                    current_or_exit_premium=leg_cmp,
                    side=leg_side,
                    lots=leg_lots,
                    lot_size=ml_lot_size,
                )

                resolved_leg = None
                if leg_exp:
                    resolved_leg = resolve_instrument(ml_sym, leg_exp, leg_stk, leg_opt)
                leg_tsym = resolved_leg["tradingsymbol"].upper() if (resolved_leg and resolved_leg.get("tradingsymbol")) else ""

                matched_pos = None
                if leg_tsym and (leg_tsym, leg_side) in real_tsyms_map:
                    matched_pos = real_tsyms_map[(leg_tsym, leg_side)]
                elif (ml_sym, leg_opt, leg_stk, leg_side) in real_keys_map:
                    matched_pos = real_keys_map[(ml_sym, leg_opt, leg_stk, leg_side)]

                if matched_pos is not None:
                    matched_pos.setdefault("book_id", ml.get("book_id"))
                    matched_pos.setdefault("trade_ref", ml.get("trade_ref"))
                    matched_pos.setdefault("structure", ml_struct)
                    matched_pos.setdefault("setup_type", "MULTILEG")
                    matched_pos.setdefault("ml_trade_id", ml_id)
                    if not matched_pos.get("expiry") or matched_pos.get("expiry") == "—":
                        matched_pos["expiry"] = leg_exp
                else:
                    costs = calculate_transaction_costs(
                        option_type=leg_opt,
                        side=leg_side,
                        entry_premium=entry_p,
                        entry_underlying=float(ml.get("entry_underlying") or current_spot),
                        exit_premium=leg_cmp,
                        exit_underlying=current_spot,
                        lot_size=ml_lot_size,
                        lots=leg_lots,
                        symbol=ml_sym,
                    )
                    real_positions.append({
                        "id": f"ML-LEG-{leg['id']}",
                        "book_id": ml.get("book_id"),
                        "trade_ref": ml.get("trade_ref"),
                        "structure": ml_struct,
                        "ml_trade_id": ml_id,
                        "symbol": ml_sym,
                        "expiry": leg_exp,
                        "option_type": leg_opt,
                        "side": leg_side,
                        "strike": leg_stk,
                        "lots": leg_lots,
                        "lot_size": ml_lot_size,
                        "entry_premium": entry_p,
                        "cmp": round(leg_cmp, 2),
                        "gross_pnl_rupees": round(leg_pnl, 2),
                        "estimated_transaction_costs": costs,
                        "pnl_rupees": round(leg_pnl - costs, 2),
                        "trade_status": ml_mode,
                        "broker_status": ml_mode,
                        "exit_mode": "BOT",
                        "verdict_label": f"{ml_struct} ({leg_side} {leg_stk} {leg_opt})",
                        "setup_type": "MULTILEG",
                        "status": "OPEN",
                        "opened_at": ml.get("opened_at"),
                        "reason": ml.get("entry_reason") or ml.get("reason") or "Multi-leg strategy",
                    })

        if symbol:
            sym_upper = symbol.upper().strip()
            real_positions = [p for p in real_positions if p["symbol"] == sym_upper]

        return real_positions

    clauses = []
    params: list = []
    if symbol:
        clauses.append("symbol=?")
        params.append(symbol.upper().strip())
    if status:
        stat_up = status.upper().strip()
        if stat_up == "CLOSED":
            clauses.append(
                "((status = 'CLOSED' OR status LIKE 'CLOSED_%') OR status IN ('Dead Trade', 'TF-1H-Cross'))"
            )
        else:
            clauses.append("status=?")
            params.append(stat_up)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    order_by = "closed_at DESC" if status.upper() == "CLOSED" else "opened_at DESC"

    rows = _q(
        f"SELECT * FROM live_trades {where} ORDER BY {order_by} LIMIT ?",
        (*params, int(limit)),
    )
    _enrich_open_trades_with_live_pnl(rows)
    _enrich_trade_details(rows)

    if status.upper() == "CLOSED":
        from config.settings import LOT_SIZES

        ml_modes_sql = "('SHADOW', 'LIVE')" if shadow_mode else "('LIVE')"
        ml_clauses = [
            "(status = 'CLOSED' OR status LIKE 'CLOSED_%')",
            "status != 'QUARANTINED'",
            f"trade_mode IN {ml_modes_sql}",
        ]
        ml_params: list = []
        if symbol:
            ml_clauses.append("symbol=?")
            ml_params.append(symbol.upper().strip())
        ml_closed_rows = _q(
            f"SELECT * FROM multi_leg_trades WHERE {' AND '.join(ml_clauses)} ORDER BY closed_at DESC LIMIT ?",
            (*ml_params, int(limit)),
        )
        for ml in ml_closed_rows:
            ml_legs = _q("SELECT * FROM multi_leg_legs WHERE trade_id=? ORDER BY strike, option_type", (ml["id"],))
            total_lots = max((int(l.get("lots") or 1) for l in ml_legs), default=1)
            net_prem = float(ml.get("net_premium") or 0.0)
            tot_pnl = float(ml.get("total_pnl") or 0.0)
            sym = (ml.get("symbol") or "").upper()
            base_sym = sym.split()[0] if sym else ""
            lot_size = LOT_SIZES.get(sym, LOT_SIZES.get(base_sym, 1))
            exit_prem = round(net_prem - (tot_pnl / (lot_size * total_lots)), 2) if (total_lots > 0 and lot_size > 0) else None
            ml_mode = (ml.get("trade_mode") or "SHADOW").upper()
            ml_struct = (ml.get("structure") or ml.get("strategy_type") or "MULTILEG").replace("_", " ")
            rows.append({
                "id": f"ML-{ml['id']}",
                "book_id": ml.get("book_id"),
                "symbol": sym,
                "expiry": ml.get("expiry"),
                "side": "SELL",
                "option_type": "MULTILEG",
                "strike": None,
                "lots": total_lots,
                "entry_premium": net_prem,
                "exit_premium": exit_prem,
                "pnl_rupees": round(tot_pnl, 2),
                "status": ml.get("status") or "CLOSED",
                "opened_at": ml.get("opened_at"),
                "closed_at": ml.get("closed_at"),
                "reason": ml.get("exit_reason") or ml.get("reason") or ml_struct,
                "verdict_label": ml_struct,
                "setup_type": "MULTILEG",
                "trade_status": ml_mode,
                "broker_status": ml_mode,
                "exit_mode": "BOT",
                "legs": ml_legs,
            })

        from src.engine.live_trading import get_kite_client

        kite = get_kite_client()
        if kite:
            try:
                import pytz

                IST = pytz.timezone("Asia/Kolkata")
                today_str = datetime.now(IST).strftime("%Y-%m-%d")

                kite_closed = _get_kite_closed_trades(kite)
                unique_kite_closed = []
                for kp in kite_closed:
                    if not _is_duplicate_closed_trade(kp, rows, today_str):
                        unique_kite_closed.append(kp)

                if symbol:
                    sym_upper = symbol.upper().strip()
                    unique_kite_closed = [
                        kp for kp in unique_kite_closed if kp["symbol"] == sym_upper
                    ]

                rows.extend(unique_kite_closed)
            except Exception as ke:
                log.error(
                    "Failed to merge closed Kite positions in live_trades: %s", ke
                )

        def get_closed_at_key(x):
            ca = x.get("closed_at") or ""
            return ca.replace("T", " ").replace("Z", "")

        rows.sort(key=get_closed_at_key, reverse=True)
        rows = rows[:limit]

    return rows


@app.get("/api/portfolio_metrics")
def get_portfolio_metrics():
    try:
        # Fetch live open trades (reusing logic from get_live_trades)
        open_positions = get_live_trades(symbol="", status="OPEN", limit=300)
    except Exception as e:
        log.error("Failed to get_live_trades in portfolio_metrics: %s", e)
        return {}

    # Group by base symbol
    groups = {}
    for p in open_positions:
        sym = p.get("symbol", "")
        base = sym
        if sym.startswith("NATURALGAS"):
            base = "NATURALGAS"
        elif sym.startswith("NIFTY"):
            base = "NIFTY"
        elif sym.startswith("BANKNIFTY"):
            base = "BANKNIFTY"
        elif sym.startswith("CRUDEOIL"):
            base = "CRUDEOIL"
        elif sym.startswith("GOLD"):
            base = "GOLD"
        elif sym.startswith("MCX"):
            base = "MCX"
        else:
            import re

            m = re.match(r"^[A-Z]+", sym)
            if m:
                base = m.group(0)

        if base not in groups:
            groups[base] = []
        groups[base].append(p)

    metrics = {}
    for base, positions in groups.items():
        from config.settings import LOT_SIZES

        lot_size = LOT_SIZES.get(base)
        if not lot_size:
            for pos_item in positions:
                if pos_item.get("lot_size") and int(pos_item["lot_size"]) > 1:
                    lot_size = int(pos_item["lot_size"])
                    break
        if not lot_size:
            for pos_item in positions:
                tsym = pos_item.get("tradingsymbol") or ""
                if tsym:
                    try:
                        from src.engine.symbol_resolver import parse_tradingsymbol, resolve_instrument
                        parsed = parse_tradingsymbol(tsym)
                        if parsed:
                            inst = resolve_instrument(
                                parsed["symbol"],
                                parsed.get("expiry", ""),
                                parsed.get("strike", 0.0),
                                parsed.get("option_type", ""),
                            )
                            if inst and inst.get("lot_size"):
                                lot_size = int(inst["lot_size"])
                                break
                    except Exception:
                        pass
        if not lot_size or lot_size < 1:
            lot_size = 1

        # Get the latest underlying and delta from DB for options
        rows = _q(
            "SELECT * FROM option_chain_snapshots WHERE symbol=? ORDER BY id DESC LIMIT 200",
            (base,),
        )
        if rows:
            latest_time = rows[0]["fetched_at"]
            rows = [r for r in rows if r["fetched_at"] == latest_time]

        net_delta = 0.0
        net_theta = 0.0
        net_gamma = 0.0
        net_vega = 0.0
        min_strike = float("inf")
        max_strike = 0.0
        underlying = None

        for p in positions:
            side = 1 if p.get("side") == "BUY" else -1
            pos_lot_size = int(p.get("lot_size") or lot_size)
            if p.get("quantity") and float(p.get("quantity") or 0) > 0:
                qty = abs(float(p["quantity"]))
            else:
                raw_lots = p.get("lots")
                if raw_lots is None or raw_lots == "" or float(raw_lots or 0) == 0:
                    raw_qty = float(p.get("qty", 0) or 0)
                    raw_lots = raw_qty / pos_lot_size if pos_lot_size else 0
                qty = abs(float(raw_lots or 0)) * pos_lot_size
            opt_type = (p.get("option_type") or "").upper()

            if opt_type == "FUT":
                delta = qty * side * 1.0
                if not (delta != delta):  # NaN guard
                    net_delta += delta
            elif opt_type in ("CE", "PE"):
                strike = p.get("strike")
                if strike is not None:
                    try:
                        strike = float(strike)
                    except (ValueError, TypeError):
                        strike = None
                if strike:
                    min_strike = min(min_strike, strike)
                    max_strike = max(max_strike, strike)
                    match = None
                    if rows:
                        match = next(
                            (
                                r
                                for r in rows
                                if abs(float(r["strike"] or 0) - strike) < 0.01
                                and r["option_type"] == opt_type
                            ),
                            None,
                        )

                    d = None
                    th = None
                    ga = None
                    ve = None
                    if match:
                        d = (
                            float(match.get("delta") or 0)
                            if match.get("delta") is not None
                            else None
                        )
                        th = (
                            float(match.get("theta") or 0)
                            if match.get("theta") is not None
                            else None
                        )
                        ga = (
                            float(match.get("gamma") or 0)
                            if match.get("gamma") is not None
                            else None
                        )
                        ve = (
                            float(match.get("vega") or 0)
                            if match.get("vega") is not None
                            else None
                        )
                        if underlying is None:
                            u = match.get("underlying_price")
                            if u:
                                underlying = float(u)

                    # Dynamic Greeks calculation fallback if theta or delta is missing/zero
                    if (th is None or th == 0) and strike:
                        try:
                            from src.utils.greeks_calculator import GreeksCalculator
                            g_calc = GreeksCalculator()
                            spot_val = float(underlying or p.get("entry_underlying") or p.get("cmp") or strike)
                            opt_val = float(p.get("cmp") or p.get("entry_premium") or 10.0)
                            exp_val = p.get("expiry") or (match.get("expiry") if match else None) or "2026-07-30"
                            exch_val = "MCX" if base in ("NATURALGAS", "CRUDEOIL", "GOLD", "SILVER") else "NFO"
                            
                            g_res = g_calc.calculate_greeks(
                                underlying_price=spot_val,
                                strike_price=strike,
                                option_price=opt_val,
                                expiry_date=exp_val,
                                option_type=opt_type,
                                exchange=exch_val
                            )
                            if d is None or d == 0:
                                d = float(g_res.get("delta") or 0)
                            th = float(g_res.get("theta") or 0)
                            ga = float(g_res.get("gamma") or 0)
                            ve = float(g_res.get("vega") or 0)
                        except Exception as ge:
                            log.warning("Greeks fallback failed for %s: %s", p.get("symbol"), ge)

                    if d is None:
                        d = 0.5 if opt_type == "CE" else -0.5

                    if d is not None and not (d != d):  # NaN guard
                        net_delta += qty * side * d
                    if th is not None:
                        net_theta += qty * side * th
                    if ga is not None:
                        net_gamma += qty * side * ga
                    if ve is not None:
                        net_vega += qty * side * ve

        if underlying is None and rows:
            u = rows[0].get("underlying_price")
            if u:
                underlying = float(u)

        # Additional robust fallbacks for underlying spot price
        if underlying is None or underlying == 0:
            res_up = _q(
                "SELECT price FROM underlying_price WHERE symbol=? ORDER BY fetched_at DESC LIMIT 1",
                (base,),
            )
            if res_up:
                underlying = float(res_up[0]["price"])

        if underlying is None or underlying == 0:
            if min_strike != float("inf") and min_strike > 0:
                underlying = min_strike

        if underlying is None or underlying == 0:
            for p in positions:
                u = p.get("cmp") or p.get("entry_underlying") or p.get("entry_premium")
                if u and float(u) > 0:
                    underlying = float(u)
                    break

        if underlying is None or underlying == 0:
            underlying = 100.0  # Fallback to prevent division by zero or empty values

        if min_strike == float("inf"):
            min_strike = underlying
            max_strike = underlying

        sim_min = min_strike * 0.7
        sim_max = max_strike * 1.3
        prices = [0.0] + [sim_min + i * (sim_max - sim_min) / 100 for i in range(101)]

        payoffs = []
        for S in prices:
            pnl = 0.0
            for p in positions:
                side = 1 if p.get("side") == "BUY" else -1
                pos_lot_size = int(p.get("lot_size") or lot_size)
                if p.get("quantity") and float(p.get("quantity") or 0) > 0:
                    qty = abs(float(p["quantity"]))
                else:
                    raw_lots = p.get("lots")
                    if raw_lots is None or raw_lots == "" or float(raw_lots or 0) == 0:
                        raw_qty = float(p.get("quantity", 0) or p.get("qty", 0) or 0)
                        raw_lots = raw_qty / pos_lot_size if pos_lot_size else 0
                    qty = abs(float(raw_lots or 0)) * pos_lot_size
                opt_type = (p.get("option_type") or "").upper()

                if opt_type == "FUT":
                    entry = float(
                        p.get("entry_underlying") or p.get("entry_premium") or 0
                    )
                    if entry > 0:  # Only include in payoff if valid entry
                        pnl += side * qty * (S - entry)
                elif opt_type == "CE":
                    entry = float(p.get("entry_premium") or 0)
                    strike = float(p.get("strike") or 0)
                    if strike > 0:  # Valid position
                        pnl += side * qty * (max(0, S - strike) - entry)
                elif opt_type == "PE":
                    entry = float(p.get("entry_premium") or 0)
                    strike = float(p.get("strike") or 0)
                    if strike > 0:  # Valid position
                        pnl += side * qty * (max(0, strike - S) - entry)
            payoffs.append(pnl)

        if not payoffs:
            metrics[base] = {
                "net_delta": round(net_delta, 2),
                "net_theta": round(net_theta, 2),
                "net_gamma": round(net_gamma, 6),
                "net_vega": round(net_vega, 2),
                "max_profit": 0,
                "max_loss": 0,
            }
            continue

        max_p = max(payoffs)
        min_p = min(payoffs)

        is_max_inf = max_p == payoffs[-1] and payoffs[-1] > payoffs[-2]
        is_min_inf = min_p == payoffs[-1] and payoffs[-1] < payoffs[-2]

        has_fut = any((p.get("option_type") or "").upper() == "FUT" for p in positions)
        has_options = any(
            (p.get("option_type") or "").upper() in ("CE", "PE") for p in positions
        )
        is_naked_fut = has_fut and not has_options
        if is_naked_fut:
            is_max_inf = True
            is_min_inf = True

        metrics[base] = {
            "net_delta": round(net_delta, 2),
            "net_theta": round(net_theta, 2),
            "net_gamma": round(net_gamma, 6),
            "net_vega": round(net_vega, 2),
            "max_profit": "∞" if is_max_inf else round(max_p, 2),
            "max_loss": "∞" if is_min_inf else round(min_p, 2),
        }

    return metrics


@app.get("/api/risk_metrics")
def get_risk_metrics(mode: str = "live"):
    import pytz

    from config.settings import LOT_SIZES, MAX_DAILY_LOSS_RUPEES
    from src.models.schema import get_conn

    IST = pytz.timezone("Asia/Kolkata")
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")

    # today_start in UTC for day boundary calculations
    ist_midnight = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
    today_start = ist_midnight.astimezone(timezone.utc).isoformat()

    # 1. Fetch available cash
    available_cash = 0.0
    if mode == "live":
        margin_info = get_broker_margin()
        equity_margin = margin_info.get("equity", {})
        if isinstance(equity_margin, dict):
            available_cash = float(equity_margin.get("available") or 0.0) + float(
                equity_margin.get("utilized") or 0.0
            )
        if available_cash <= 0.0:
            available_cash = 1000000.0  # fallback mock cash
    else:
        # For paper: available_cash = 1,000,000 + closed_pnl (single-leg + paper multi-leg)
        closed_pnl = 0.0
        with get_conn() as conn:
            row = conn.execute(
                "SELECT SUM(pnl_rupees) AS total FROM paper_trades WHERE ((status = 'CLOSED' OR status LIKE 'CLOSED_%') OR status IN ('Dead Trade', 'TF-1H-Cross'))"
            ).fetchone()
            if row and row["total"] is not None:
                closed_pnl += float(row["total"])
            ml_row = conn.execute(
                "SELECT SUM(total_pnl) AS total FROM multi_leg_trades WHERE trade_mode='PAPER' AND (status = 'CLOSED' OR status LIKE 'CLOSED_%') AND status != 'QUARANTINED'"
            ).fetchone()
            if ml_row and ml_row["total"] is not None:
                closed_pnl += float(ml_row["total"])
        available_cash = 1000000.0 + closed_pnl

    # 2. Fetch open positions & calculate MTM (total_open_pnl)
    open_positions = []
    if mode == "live":
        try:
            open_positions = get_live_trades(symbol="", status="OPEN", limit=300)
        except Exception as e:
            log.error("Failed to get live trades in risk_metrics: %s", e)
    else:
        # Paper open trades (single-leg + open paper multi-leg books)
        with get_conn() as conn:
            open_rows = conn.execute(
                "SELECT * FROM paper_trades WHERE status='OPEN'"
            ).fetchall()
            open_positions = [dict(r) for r in open_rows]
            ml_open_rows = conn.execute(
                "SELECT * FROM multi_leg_trades WHERE status='OPEN' AND trade_mode='PAPER'"
            ).fetchall()
            for ml in ml_open_rows:
                ml_d = dict(ml)
                ml_d["id"] = f"ML-{ml_d['id']}"
                ml_d["option_type"] = "MULTILEG"
                ml_d["is_multileg"] = True
                open_positions.append(ml_d)
            _enrich_open_trades_with_live_pnl(open_positions)
            _enrich_trade_details(open_positions)

    total_open_pnl = sum(_safe_float(p.get("pnl_rupees")) for p in open_positions)
    current_equity = available_cash + total_open_pnl

    # 3. Update & fetch Peak Equity / calculate Max Drawdown
    peak_equity = current_equity
    with get_conn() as conn:
        row = conn.execute(
            "SELECT peak_equity FROM daily_equity_peaks WHERE date=? AND mode=?",
            (today_str, mode),
        ).fetchone()
        if row:
            peak_equity = max(float(row["peak_equity"]), current_equity)
            if current_equity > float(row["peak_equity"]):
                conn.execute(
                    "UPDATE daily_equity_peaks SET peak_equity=? WHERE date=? AND mode=?",
                    (current_equity, today_str, mode),
                )
        else:
            conn.execute(
                "INSERT INTO daily_equity_peaks (date, mode, peak_equity) VALUES (?, ?, ?)",
                (today_str, mode, current_equity),
            )

    drawdown_abs = max(0.0, peak_equity - current_equity)
    drawdown_pct = (drawdown_abs / peak_equity * 100.0) if peak_equity > 0 else 0.0

    # 4. Profit Factor
    table_name = "live_trades" if mode == "live" else "paper_trades"
    ml_mode_filter = "trade_mode IN ('LIVE', 'SHADOW')" if mode == "live" else "trade_mode = 'PAPER'"
    total_wins = 0.0
    total_losses = 0.0
    with get_conn() as conn:
        wins_row = conn.execute(
            f"SELECT SUM(pnl_rupees) AS total FROM {table_name} WHERE ((status = 'CLOSED' OR status LIKE 'CLOSED_%') OR status IN ('Dead Trade', 'TF-1H-Cross')) AND pnl_rupees > 0"
        ).fetchone()
        if wins_row and wins_row["total"] is not None:
            total_wins += float(wins_row["total"])

        ml_wins_row = conn.execute(
            f"SELECT SUM(total_pnl) AS total FROM multi_leg_trades WHERE {ml_mode_filter} AND (status = 'CLOSED' OR status LIKE 'CLOSED_%') AND status != 'QUARANTINED' AND total_pnl > 0"
        ).fetchone()
        if ml_wins_row and ml_wins_row["total"] is not None:
            total_wins += float(ml_wins_row["total"])

        losses_row = conn.execute(
            f"SELECT SUM(pnl_rupees) AS total FROM {table_name} WHERE ((status = 'CLOSED' OR status LIKE 'CLOSED_%') OR status IN ('Dead Trade', 'TF-1H-Cross')) AND pnl_rupees < 0"
        ).fetchone()
        if losses_row and losses_row["total"] is not None:
            total_losses += abs(float(losses_row["total"]))

        ml_losses_row = conn.execute(
            f"SELECT SUM(total_pnl) AS total FROM multi_leg_trades WHERE {ml_mode_filter} AND (status = 'CLOSED' OR status LIKE 'CLOSED_%') AND status != 'QUARANTINED' AND total_pnl < 0"
        ).fetchone()
        if ml_losses_row and ml_losses_row["total"] is not None:
            total_losses += abs(float(ml_losses_row["total"]))

    # 5. Daily Loss Limit %
    # Fetch realized daily PnL (closed today)
    today_realized_pnl = 0.0
    db_today_closed_pnl = 0.0
    with get_conn() as conn:
        row = conn.execute(
            f"SELECT SUM(pnl_rupees) AS total FROM {table_name} WHERE closed_at >= ? AND ((status = 'CLOSED' OR status LIKE 'CLOSED_%') OR status IN ('Dead Trade', 'TF-1H-Cross'))",
            (today_start,),
        ).fetchone()
        if row and row["total"] is not None:
            db_today_closed_pnl += float(row["total"])
        ml_today_row = conn.execute(
            f"SELECT SUM(total_pnl) AS total FROM multi_leg_trades WHERE {ml_mode_filter} AND closed_at >= ? AND (status = 'CLOSED' OR status LIKE 'CLOSED_%') AND status != 'QUARANTINED'",
            (today_start,),
        ).fetchone()
        if ml_today_row and ml_today_row["total"] is not None:
            db_today_closed_pnl += float(ml_today_row["total"])

    today_realized_pnl = db_today_closed_pnl

    if mode == "live":
        from src.engine.live_trading import get_kite_client

        kite = get_kite_client()
        if kite:
            try:
                db_today_trades = _q(
                    f"SELECT * FROM {table_name} WHERE closed_at >= ? AND ((status = 'CLOSED' OR status LIKE 'CLOSED_%') OR status IN ('Dead Trade', 'TF-1H-Cross'))",
                    (today_start,),
                )
                kite_closed = _get_kite_closed_trades(kite)
                for kp in kite_closed:
                    if not _is_duplicate_closed_trade(kp, db_today_trades, today_str):
                        kp_pnl = kp.get("pnl_rupees", 0.0)
                        if kp_pnl > 0:
                            total_wins += kp_pnl
                        else:
                            total_losses += abs(kp_pnl)
                        today_realized_pnl += kp_pnl
            except Exception as e:
                log.error(
                    "Failed to merge closed trades for Profit Factor and realized PnL: %s",
                    e,
                )

    profit_factor = (
        round(total_wins / total_losses, 2)
        if total_losses > 0
        else (99.99 if total_wins > 0 else 0.0)
    )

    # Daily running PnL = realized today + unrealized today (all open positions)
    today_running_pnl = today_realized_pnl + total_open_pnl
    from config.runtime_config import load_runtime_config

    runtime_config = load_runtime_config()
    daily_loss_limit = float(
        runtime_config.get("live_max_daily_loss_rupees", MAX_DAILY_LOSS_RUPEES)
    )

    # Daily loss limit % utilization is calculated only if running pnl is negative (a loss)
    if today_running_pnl < 0:
        daily_loss_pct = round((abs(today_running_pnl) / daily_loss_limit) * 100.0, 2)
    else:
        daily_loss_pct = 0.0

    # 6. Risk-to-Reward Ratio (Avg Active R:R)
    rr_values = []
    for p in open_positions:
        opt_type = (p.get("option_type") or "").upper()
        if opt_type == "FUT":
            entry = _safe_float(p.get("entry_underlying"))
            sl = _safe_float(p.get("sl_underlying"))
            target = _safe_float(p.get("target_underlying"))
        else:
            entry = _safe_float(p.get("entry_premium") or p.get("entry_underlying"))
            sl = _safe_float(p.get("sl_premium") or p.get("sl_underlying"))
            target = _safe_float(p.get("target_premium") or p.get("target_underlying"))

        if entry > 0 and sl > 0 and target > 0:
            target_diff = abs(target - entry)
            sl_diff = abs(entry - sl)
            if sl_diff > 0:
                rr_values.append(target_diff / sl_diff)

    avg_rr = round(sum(rr_values) / len(rr_values), 2) if rr_values else 0.0

    # 7. Total Exposure (Notional Exposure)
    total_notional_exposure = 0.0
    for p in open_positions:
        sym = p.get("symbol", "")
        base = sym
        if sym.startswith("NATURALGAS"):
            base = "NATURALGAS"
        elif sym.startswith("NIFTY"):
            base = "NIFTY"
        elif sym.startswith("BANKNIFTY"):
            base = "BANKNIFTY"
        elif sym.startswith("CRUDEOIL"):
            base = "CRUDEOIL"
        elif sym.startswith("GOLD"):
            base = "GOLD"
        elif sym.startswith("MCX"):
            base = "MCX"
        else:
            import re

            m = re.match(r"^[A-Z]+", sym)
            if m:
                base = m.group(0)

        lot_size = LOT_SIZES.get(base, 1)

        # Prefer "lots", fallback to qty / lot_size
        raw_lots = p.get("lots")
        if raw_lots is None or raw_lots == "" or float(raw_lots or 0) == 0:
            raw_qty = float(p.get("quantity", 0) or p.get("qty", 0) or 0)
            raw_lots = raw_qty / lot_size if lot_size else 0
        lots_val = float(raw_lots or 0)
        qty = lots_val * lot_size

        opt_type = (p.get("option_type") or "").upper()

        if opt_type == "FUT":
            val = qty * float(p.get("entry_underlying") or 0.0)
        else:
            strike = p.get("strike")
            if strike is not None:
                try:
                    strike = float(strike)
                except:
                    strike = None
            if strike:
                val = qty * strike
            else:
                val = qty * float(p.get("entry_underlying") or 0.0)
        total_notional_exposure += val

    return {
        "mode": mode,
        "available_cash": round(available_cash, 2),
        "total_open_pnl": round(total_open_pnl, 2),
        "current_equity": round(current_equity, 2),
        "peak_equity": round(peak_equity, 2),
        "drawdown_abs": round(drawdown_abs, 2),
        "drawdown_pct": round(drawdown_pct, 2),
        "profit_factor": profit_factor,
        "today_running_pnl": round(today_running_pnl, 2),
        "daily_loss_pct": daily_loss_pct,
        "avg_rr": avg_rr,
        "total_notional_exposure": round(total_notional_exposure, 2),
        "max_daily_loss_limit": daily_loss_limit,
    }


@app.get("/api/calibration")
def get_calibration_curve(days: int = 90, symbol: str = ""):
    """Confidence calibration curve (Phase 5)."""
    from src.intelligence.history_analyzer import get_confidence_calibration_curve
    return get_confidence_calibration_curve(days=days, symbol=symbol or None)


@app.get("/api/model_scorecard")
def get_model_scorecard_api(days: int = 7):
    """Weekly per-model win rate and scorecard (Phase 4)."""
    from src.engine.llm_enrichment import get_model_scorecard
    return get_model_scorecard(days=days)


@app.get("/api/broker_status", dependencies=[Depends(authenticate)])
def get_broker_status():
    from src.models.schema import get_broker_config

    config = get_broker_config()
    if not config:
        return {
            "status": "NOT_CONFIGURED",
            "api_key": None,
            "last_login_date": None,
            "kill_switch_active": 0,
            "has_user_id": False,
            "has_totp": False,
            "has_password": False,
            "user_name": None,
        }

    from datetime import datetime, timedelta, timezone

    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")
    is_connected = (
        bool(config.get("access_token")) and config.get("last_login_date") == today
    )

    user_name = None
    if is_connected:
        from src.engine.live_trading import get_cached_user_name

        try:
            user_name = get_cached_user_name()
        except Exception:
            pass

    return {
        "status": "CONNECTED" if is_connected else "DISCONNECTED",
        "api_key": config.get("api_key"),
        "last_login_date": config.get("last_login_date"),
        "kill_switch_active": config.get("kill_switch_active", 0),
        "user_id": config.get("user_id"),
        "has_user_id": bool(config.get("user_id")),
        "has_password": bool(config.get("password")),
        "has_totp": bool(config.get("totp_secret")),
        "user_name": user_name,
    }


@app.post("/api/broker_config", dependencies=[Depends(authenticate)])
async def post_broker_config(data: dict):
    # Build kwargs with ONLY non-empty values so existing secrets aren't wiped
    kwargs = {}
    for key in ("api_key", "api_secret", "user_id", "password", "totp_secret"):
        val = data.get(key)
        if val and val.strip():
            kwargs[key] = val  # Pass raw — encryption handled by update_broker_config

    from src.models.schema import update_broker_config

    update_broker_config(**kwargs)
    return {
        "status": "SUCCESS",
        "message": "Broker configurations updated successfully",
    }


@app.post("/api/broker/killswitch", dependencies=[Depends(authenticate)])
async def toggle_kill_switch(data: dict):
    active = bool(data.get("active", False))
    from src.models.schema import set_kill_switch

    set_kill_switch(active)
    return {"status": "SUCCESS", "message": f"Kill Switch set to {active}"}


_margins_cache = None
_margins_cache_ts = 0.0
_margins_failure_ts = 0.0


@app.get("/api/broker_margin", dependencies=[Depends(authenticate)])
def get_broker_margin():
    global _margins_cache, _margins_cache_ts, _margins_failure_ts
    now = time.time()
    from config.runtime_config import load_runtime_config

    config = load_runtime_config()

    if _margins_cache is not None and (now - _margins_cache_ts) < 15.0:
        # Update shadow_mode to reflect latest config dynamically
        _margins_cache["shadow_mode"] = config.get("live_shadow_mode", True)
        return _margins_cache
    if (
        _margins_failure_ts
        and (now - _margins_failure_ts) < _KITE_FAILURE_COOLDOWN_SECONDS
    ):
        if _margins_cache is not None:
            _margins_cache["shadow_mode"] = config.get("live_shadow_mode", True)
            return _margins_cache
        return {
            "shadow_mode": True,
            "equity": {"available": 1000000.0, "utilized": 0.0},
            "commodity": {"available": 500000.0, "utilized": 0.0},
        }

    from src.engine.live_trading import get_kite_client

    # ALWAYS try to get real margins if connected, regardless of shadow mode
    kite = get_kite_client()
    if kite:
        try:
            margins = kite.margins()

            # Helper to extract available margin safely
            def get_avail(sec):
                section = margins.get(sec, {})
                if not isinstance(section, dict):
                    return 0.0
                if "net" in section and isinstance(section["net"], (int, float)):
                    return float(section["net"])
                avail = section.get("available", {})
                if isinstance(avail, dict):
                    return float(
                        avail.get(
                            "live_balance",
                            avail.get("cash", avail.get("opening_balance", 0.0)),
                        )
                    )
                return 0.0

            # Helper to extract utilized margin safely
            def get_util(sec):
                section = margins.get(sec, {})
                if not isinstance(section, dict):
                    return 0.0
                utilised = section.get("utilised", {})
                if isinstance(utilised, dict):
                    return float(utilised.get("debits", utilised.get("exposure", 0.0)))
                elif isinstance(utilised, (int, float)):
                    return float(utilised)
                return 0.0

            result = {
                "shadow_mode": config.get("live_shadow_mode", True),
                "equity": {
                    "available": get_avail("equity"),
                    "utilized": get_util("equity"),
                },
                "commodity": {
                    "available": get_avail("commodity"),
                    "utilized": get_util("commodity"),
                },
            }
            _margins_cache = result
            _margins_cache_ts = now
            _margins_failure_ts = 0.0
            return result
        except Exception as e:
            _margins_failure_ts = now
            log.error(
                "Failed to fetch margins from Kite; using cached data for %.0fs: %s",
                _KITE_FAILURE_COOLDOWN_SECONDS,
                e,
            )
            if _margins_cache is not None:
                _margins_cache["shadow_mode"] = config.get("live_shadow_mode", True)
                return _margins_cache

    # Mock data fallback
    return {
        "shadow_mode": True,
        "equity": {"available": 1000000.0, "utilized": 0.0},
        "commodity": {"available": 500000.0, "utilized": 0.0},
    }


@app.post("/api/broker/logout", dependencies=[Depends(authenticate)])
async def broker_logout():
    """Clear stored access token and cached Kite client."""
    global _positions_cache, _positions_cache_ts, _positions_failure_ts, _margins_cache, _margins_cache_ts, _margins_failure_ts
    from src.models.schema import update_broker_config

    update_broker_config(access_token="", request_token="", last_login_date="")
    try:
        from src.engine.live_trading import clear_kite_client_cache

        clear_kite_client_cache()
    except Exception:
        log.exception("Failed to clear Kite client cache during logout")
    finally:
        _positions_cache = None
        _positions_cache_ts = 0.0
        _positions_failure_ts = 0.0
        _margins_cache = None
        _margins_cache_ts = 0.0
        _margins_failure_ts = 0.0
    return {"status": "SUCCESS", "message": "Logged out successfully"}


@app.post("/api/broker/auto_login", dependencies=[Depends(authenticate)])
async def trigger_auto_login(data: dict = {}):
    """Trigger headless Kite auto-login. Optionally pass force=true to re-login even if token is valid."""
    force = bool(data.get("force", False))
    from src.services.zerodha_auto_login import auto_login_kite

    result = auto_login_kite(force=force)
    return result


@app.post("/internal/reauth")
async def internal_reauth(request: Request):
    """
    Internal endpoint for ops_agent.py to trigger Shoonya re-authentication.
    Enforces loopback-only client address.
    """
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1"):
        raise HTTPException(status_code=403, detail="Loopback only")
    try:
        from src.fetchers.shoonya_fetcher import get_shoonya_fetcher
        from src.fetchers.shoonya_ip_guard import reset_shoonya_ip_skip
        reset_shoonya_ip_skip()
        f = get_shoonya_fetcher()
        # Clear cached token to force fresh OAuth
        f.access_token = None
        f._token_created_at = 0
        # Attempt fresh login
        success = f.login()
        if success:
            log.info("Internal reauth: Shoonya re-auth successful")
            return {"status": "ok", "message": "Shoonya re-auth successful"}
        else:
            log.warning("Internal reauth: Shoonya re-auth failed")
            return JSONResponse(
                {"status": "error", "message": "Shoonya re-auth failed"},
                status_code=500
            )
    except Exception as e:
        log.error("Internal reauth exception: %s", e)
        return JSONResponse(
            {"status": "error", "message": str(e)},
            status_code=500
        )


@app.get("/api/zerodha/callback")
@app.get("/brokers/zerodha/redirect/{client_id}")
def zerodha_callback(client_id: str = None, request_token: str = None):
    if not request_token:
        return HTMLResponse("<h1>Error: request_token is missing</h1>", status_code=400)

    from src.models.schema import get_broker_config, update_broker_config

    config = get_broker_config()
    if not config or not config.get("api_key") or not config.get("api_secret"):
        return HTMLResponse(
            "<h1>Error: Zerodha api_key or api_secret not configured in database</h1>",
            status_code=400,
        )

    valid_ids = {
        str(config.get("api_key", "")).strip().lower(),
        str(config.get("user_id", "")).strip().lower(),
    } - {""}
    if client_id and client_id.strip().lower() not in valid_ids:
        return HTMLResponse(
            "<h1>Error: Invalid client_id for stored Zerodha configuration</h1>",
            status_code=400,
        )

    import time

    from kiteconnect import KiteConnect

    try:
        kite = KiteConnect(api_key=config["api_key"])

        # Mount resilient TLS adapter with pool-eviction retry logic
        try:
            from src.utils.tls_adapter import mount_resilient_tls

            mount_resilient_tls(kite.reqsession)
        except Exception as ssl_err:
            log.warning(
                "Failed to configure TLS adapter for Zerodha callback: %s", ssl_err
            )

        # Retry generate_session up to 3 times to handle transient SSL EOFs or timeouts
        session = None
        last_err = None
        for attempt in range(1, 4):
            try:
                session = kite.generate_session(
                    request_token, api_secret=config["api_secret"]
                )
                break
            except Exception as err:
                last_err = err
                err_msg = str(err).lower()
                if "token is invalid" in err_msg or "token" in err_msg:
                    break
                log.warning(
                    "generate_session attempt %d/3 failed: %s. Retrying in 1s...",
                    attempt,
                    err,
                )
                time.sleep(1)

        if not session:
            raise last_err or Exception("Failed to generate session after 3 attempts")

        access_token = session["access_token"]

        from datetime import datetime, timedelta, timezone

        today = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime(
            "%Y-%m-%d"
        )

        update_broker_config(
            access_token=access_token,
            request_token=request_token,
            last_login_date=today,
        )
        # Invalidate cached Kite client so live_trading picks up the new token
        try:
            from src.engine.live_trading import clear_kite_client_cache

            clear_kite_client_cache()
        except Exception:
            pass
        return HTMLResponse("""
            <html>
                <body style="background:#121212; color:#fff; font-family: sans-serif; text-align:center; padding-top:100px;">
                    <h1 style="color:#4caf50;">Authentication Successful!</h1>
                    <p>Zerodha Access Token has been updated. You can close this window now.</p>
                    <script>
                        if (window.opener) {
                            window.opener.postMessage("kite_login_success", "*");
                        }
                        setTimeout(function() { window.close(); }, 3000);
                    </script>
                </body>
            </html>
        """)
    except Exception as e:
        log.exception("Failed to generate Zerodha session")
        return HTMLResponse(
            f"<h1>Failed to generate Zerodha session: {e}</h1>", status_code=500
        )


from fastapi import Request


@app.post("/api/zerodha/postback")
async def zerodha_postback(request: Request):
    import hashlib
    import hmac

    from src.models.schema import close_live_trade, get_broker_config, get_conn

    body = await request.body()

    config = get_broker_config()
    if not config or not config.get("api_secret"):
        log.warning("Postback received but api_secret is not configured")
        return JSONResponse({"error": "Broker config missing"}, status_code=400)

    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)

    log.info("Zerodha postback received: %s", payload)

    order_id = str(payload.get("order_id") or "")
    order_timestamp = str(payload.get("order_timestamp") or "")
    status = str(payload.get("status") or "").upper()
    checksum = str(payload.get("checksum") or "")
    tradingsymbol = str(payload.get("tradingsymbol") or "")

    if not order_id or not order_timestamp or not status or not checksum:
        return JSONResponse(
            {"error": "Missing required postback fields"}, status_code=400
        )

    expected = hashlib.sha256(
        f"{order_id}{order_timestamp}{config['api_secret']}".encode("utf-8")
    ).hexdigest()
    if not hmac.compare_digest(checksum, expected):
        log.warning("Postback received with invalid checksum")
        return JSONResponse({"error": "Invalid checksum"}, status_code=401)

    close_args = None
    with get_conn() as conn:
        trade = conn.execute(
            "SELECT * FROM live_trades WHERE broker_order_id=? AND status='OPEN'",
            (order_id,),
        ).fetchone()
        if trade:
            trade = dict(trade)
            if status in ("REJECTED", "CANCELLED"):
                close_args = (
                    trade["id"],
                    datetime.now(timezone.utc).isoformat(),
                    trade["entry_underlying"],
                    0.0,
                    f"CLOSED_{status}",
                    f"Entry order {status}: {payload.get('status_message')}",
                )
                log.info(
                    "Live trade %s closed because entry order was %s",
                    trade["id"],
                    status,
                )
            elif status == "COMPLETE":
                conn.execute(
                    "UPDATE live_trades SET broker_status='COMPLETE' WHERE id=?",
                    (trade["id"],),
                )
                log.info("Live trade %s entry order COMPLETE", trade["id"])
            if not close_args:
                return {"status": "processed"}

        trade = None
        if payload.get("gtt_id"):
            trade = conn.execute(
                "SELECT * FROM live_trades WHERE gtt_order_id=? AND status='OPEN'",
                (str(payload.get("gtt_id")),),
            ).fetchone()

        if not trade and status == "COMPLETE" and tradingsymbol:
            tx_side = str(payload.get("transaction_type") or "").upper()
            open_trades = conn.execute(
                "SELECT * FROM live_trades WHERE status='OPEN'"
            ).fetchall()
            from src.engine.symbol_resolver import resolve_instrument

            matches = []
            for ot in open_trades:
                ot = dict(ot)
                resolved = resolve_instrument(
                    ot["symbol"], ot["expiry"], ot["strike"], ot["option_type"]
                )
                expected_exit_side = "SELL" if ot.get("side") == "BUY" else "BUY"
                if (
                    resolved
                    and resolved.get("tradingsymbol") == tradingsymbol
                    and tx_side == expected_exit_side
                    and order_id != ot.get("broker_order_id")
                ):
                    matches.append(ot)
            if len(matches) == 1:
                trade = matches[0]
            elif len(matches) > 1:
                log.warning(
                    "Ambiguous Zerodha exit postback for %s matched %d open trades",
                    tradingsymbol,
                    len(matches),
                )

        if trade and status == "COMPLETE":
            trade = dict(trade)
            exit_premium = float(
                payload.get("average_price") or payload.get("price") or 0.0
            )
            res_u = conn.execute(
                "SELECT price FROM underlying_price WHERE symbol=? ORDER BY fetched_at DESC LIMIT 1",
                (trade["symbol"],),
            ).fetchone()
            exit_underlying = res_u["price"] if res_u else trade["entry_underlying"]
            close_args = (
                trade["id"],
                datetime.now(timezone.utc).isoformat(),
                exit_underlying,
                exit_premium,
                "CLOSED_GTT",
                "Closed via verified Zerodha postback",
            )
            log.info("Live trade %s closed via verified Zerodha postback", trade["id"])

    if close_args:
        close_live_trade(*close_args)
    return {"status": "processed"}


# ── Phase 1: AI Intelligence API Endpoints ───────────────────────────────
# AI_INTELLIGENCE_ROADMAP_v3.0 — Trade History Analyzer integration


@app.get("/api/ai/patterns")
async def get_ai_patterns(symbol: str = None):
    """
    Get discovered trading patterns with full quant metrics.

    Uses module-level singleton + 5-min in-memory cache.
    Cache invalidates on trade close or after 5 minutes.
    Optional query param: symbol (e.g. NIFTY, BANKNIFTY)
    """
    try:
        from src.intelligence.history_analyzer import get_analyzer

        analyzer = get_analyzer()
        patterns = analyzer.get_cached_patterns(symbol=symbol)
        return [
            {
                "name": p.pattern_name,
                "win_rate": p.win_rate,
                "avg_pnl": p.avg_pnl,
                "sample_size": p.sample_size,
                "recommendation": p.recommendation,
                "best_time": p.best_time,
                "profit_factor": getattr(p, "profit_factor", 0.0),
                "net_pnl": getattr(p, "net_pnl", 0.0),
                "avg_win": getattr(p, "avg_win", 0.0),
                "avg_loss": getattr(p, "avg_loss", 0.0),
                "dimension": getattr(p, "dimension", "Setup"),
            }
            for p in patterns[:24]
        ]
    except Exception as e:
        log.exception("Failed to get AI patterns")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/ai/trade-dna/{symbol}")
async def get_trade_dna(symbol: str, verdict: str = None, confidence: int = 0):
    """
    Get historical match for a potential trade.

    Query params:
      verdict: verdict label (e.g. 'Long Buildup')
      confidence: confidence score (0-100)
    """
    try:
        from src.intelligence.history_analyzer import IST_OFFSET, get_analyzer

        analyzer = get_analyzer()
        context = {
            "symbol": symbol.upper(),
            "verdict_label": verdict,
            "confidence": confidence,
            "ist_hour": (datetime.now(timezone.utc) + IST_OFFSET).hour,
        }
        return analyzer.get_trade_dna_match(context)
    except Exception as e:
        log.exception("Failed to get Trade DNA for %s", symbol)
        return JSONResponse({"error": str(e)}, status_code=500)


# ── Phase 2: ML Prediction API Endpoint ────────────────────────────────────
# AI_INTELLIGENCE_ROADMAP_v3.0 — ML Success Predictor integration
#
# v3.0 FIX: Hydrates the FULL feature context from the latest scan snapshot.
# Previously this passed only symbol/verdict/confidence, so the model scored
# a near-empty vector (every OI/distance/RSI/regime feature = 0) and returned
# a DIFFERENT probability than the pipeline, which passes full context. Same
# trade, two answers. Now both call sites feed identical features.

# ── Phase 3: Edge Health API Endpoints ──────────────────────────────────────
# AI_INTELLIGENCE_ROADMAP_v3.0 — Edge Decay Monitor integration


@app.get("/api/ai/edge-health")
async def get_edge_health(symbol: str = None):
    """
    Get edge health for all strategies.

    Returns:
      JSON list of EdgeHealth objects with strategy_name, current_win_rate,
      historical_win_rate, win_rate_trend, pnl_trend, health_score, recommendation.
    Optional query param: symbol (e.g. NIFTY, BANKNIFTY)
    """
    try:
        from src.intelligence.edge_monitor import get_monitor

        monitor = get_monitor()
        health_reports = monitor.get_all_strategies_health(symbol=symbol)
        return [h.to_dict() for h in health_reports]
    except Exception as e:
        log.exception("Failed to get edge health")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/ai/edge-health/{symbol}")
async def get_edge_health_symbol(symbol: str, verdict: str | None = None):
    """
    Get edge health for a specific symbol or symbol+verdict combination.

    Query params:
      verdict: Optional verdict filter (e.g. 'Long Buildup')
    """
    try:
        from src.intelligence.edge_monitor import get_monitor

        monitor = get_monitor()
        strategy_filter = {"symbol": symbol.upper()}
        if verdict:
            strategy_filter["verdict_label"] = verdict
        health_reports = monitor.check_edge_health(strategy_filter)
        return [h.to_dict() for h in health_reports]
    except Exception as e:
        log.exception("Failed to get edge health for %s", symbol)
        return JSONResponse({"error": str(e)}, status_code=500)


# ── Phase 2: ML prediction API Endpoint ─────────────────────────────────────
# AI_INTELLIGENCE_ROADMAP_v3.0 — ML Success Predictor integration


@app.get("/api/ai/ml-prediction/{symbol}")
async def get_ml_prediction(symbol: str, verdict: str = None, confidence: int = 0):
    """
    Get ML prediction for a potential trade.

    Query params:
      verdict: verdict label (e.g. 'Long Buildup', 'Short Buildup')
      confidence: confidence score (0-100)

    Returns:
      JSON with success_probability, confidence_level, top_factors,
      model_version, training_samples.
    """
    try:
        from src.engine.scan_cache import get_latest_scan_snapshot
        from src.intelligence.ml_predictor import get_predictor
    except ImportError as e:
        return JSONResponse(
            {"available": False, "message": f"ML dependencies not available: {e}"},
            status_code=503,
        )

    if not verdict:
        return JSONResponse(
            {"available": False, "error": "Missing verdict parameter"},
            status_code=400,
        )

    predictor = get_predictor()  # v2.2: Use singleton
    if predictor.model is None:
        msg = (
            "Model discarded — retrain required (feature-set drift)"
            if getattr(predictor, "_needs_retrain", False)
            else "Model not trained yet (needs 30+ trades with feature data)"
        )
        return {"available": False, "message": msg}

    # v3.0: Pull the most recent scan context for this symbol and merge the
    # user-supplied verdict/confidence on top. Missing snapshot -> explicit
    # low-confidence response rather than a silent zero-vector prediction.
    snap = get_latest_scan_snapshot(symbol) or {}
    ctx = {
        **snap,
        "symbol": symbol.upper(),
        "verdict_label": verdict,
        "confidence": int(confidence),
    }

    try:
        prediction = predictor.predict(ctx)
    except Exception as e:
        log.warning("ML prediction failed for %s: %s", symbol, e)
        return {"available": False, "message": f"Prediction error: {e}"}

    if prediction is None:
        return {"available": False, "message": "Prediction returned None"}

    return {
        "available": True,
        "context_complete": bool(snap),  # v3.0: tells UI if features were full
        "success_probability": prediction.success_probability,
        "confidence_level": prediction.confidence_level,
        "top_factors": prediction.top_factors,
        "model_version": prediction.model_version,
        "training_samples": prediction.training_samples,
    }


# ── Decision Audit Pipeline API Endpoints ─────────────────────────────────


@app.get("/api/decisions")
async def get_decisions(
    symbol: str = None,
    engine: str = None,
    action: str = None,
    block_step: str = None,
    limit: int = 50,
):
    """
    Get recent decision audits from decision_audit table with optional filters.
    """
    try:
        from src.models.schema import get_conn

        query = "SELECT * FROM decision_audit"
        params = []
        where_clauses = []

        if symbol:
            where_clauses.append("symbol = ?")
            params.append(symbol.upper())
        if engine:
            where_clauses.append("engine = ?")
            params.append(engine.upper())
        if action:
            where_clauses.append("action = ?")
            params.append(action.upper())
        if block_step:
            where_clauses.append("block_step = ?")
            params.append(block_step.lower())

        if where_clauses:
            query += " WHERE " + " AND ".join(where_clauses)

        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)

        with get_conn() as conn:
            rows = conn.execute(query, params).fetchall()
            results = []
            for r in rows:
                item = dict(r)
                if item.get("trail_json"):
                    try:
                        item["trail"] = json.loads(item["trail_json"])
                    except Exception:
                        item["trail"] = []
                results.append(item)
            return results
    except Exception as e:
        log.exception("Failed to fetch decisions")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/decisions/stats")
async def get_decision_stats(symbol: str = None):
    """
    Get funnel statistics and block step frequency distribution.
    """
    try:
        from src.models.schema import get_conn

        where_clause = ""
        params = []
        if symbol:
            where_clause = " WHERE symbol = ?"
            params.append(symbol.upper())

        with get_conn() as conn:
            total_eval = conn.execute(
                f"SELECT COUNT(*) FROM decision_audit{where_clause}", params
            ).fetchone()[0]

            executed = conn.execute(
                f"SELECT COUNT(*) FROM decision_audit WHERE action = 'TRADE'"
                + (f" AND symbol = ?" if symbol else ""),
                params if symbol else [],
            ).fetchone()[0]

            query_steps = (
                f"SELECT block_step, COUNT(*) as count FROM decision_audit WHERE action = 'SKIP'"
                + (f" AND symbol = ?" if symbol else "")
                + " GROUP BY block_step ORDER BY count DESC"
            )
            step_rows = conn.execute(query_steps, params if symbol else []).fetchall()
            steps = [{"step": r["block_step"] or "None", "count": r["count"]} for r in step_rows]

            # Compute specific funnel counts
            step_dict = {s["step"].lower(): s["count"] for s in steps}
            signal_blocked = step_dict.get("signal", 0)
            tfss_vetoed = step_dict.get("tfss_handoff", 0)
            risk_blocked = sum(
                step_dict.get(k, 0)
                for k in ["risk", "entry_quality", "time", "holding", "max_trades", "loss_cap"]
            )
            ai_blocked = step_dict.get("ai", 0)

            return {
                "total_evaluated": total_eval,
                "executed": executed,
                "signal_blocked": signal_blocked,
                "tfss_vetoed": tfss_vetoed,
                "risk_blocked": risk_blocked,
                "ai_blocked": ai_blocked,
                "steps": steps,
            }
    except Exception as e:
        log.exception("Failed to fetch decision stats")
        return JSONResponse({"error": str(e)}, status_code=500)


# ── Serve Static Assets ────────────────────────────────────────────────────


@app.get("/static/theme.css")
def get_theme_css():
    from fastapi import Response

    css_path = ROOT / "src" / "dashboard" / "theme.css"
    if css_path.exists():
        return Response(
            content=css_path.read_text(encoding="utf-8"), media_type="text/css"
        )
    return Response(status_code=404)


@app.get("/static/theme.js")
def get_theme_js():
    from fastapi import Response

    js_path = ROOT / "src" / "dashboard" / "theme.js"
    if js_path.exists():
        return Response(
            content=js_path.read_text(encoding="utf-8"),
            media_type="application/javascript",
        )
    return Response(status_code=404)


@app.get("/static/kite-logo.png")
def get_kite_logo():
    from fastapi.responses import FileResponse

    logo_path = ROOT / "src" / "dashboard" / "kite-logo.png"
    if logo_path.exists():
        return FileResponse(logo_path, media_type="image/png")
    from fastapi import Response

    return Response(status_code=404)


# ── Phase 4: AI Insights Static Assets ──────────────────────────────────────
# AI_INTELLIGENCE_ROADMAP_v3.0 — AI Dashboard UI assets


@app.get("/static/ai_insights.css")
def get_ai_insights_css():
    """Serve AI Insights CSS (Phase 4)."""
    from fastapi import Response

    css_path = ROOT / "src" / "dashboard" / "ai_insights.css"
    if css_path.exists():
        return Response(
            content=css_path.read_text(encoding="utf-8"), media_type="text/css"
        )
    return Response(status_code=404)


@app.get("/static/ai_insights.js")
def get_ai_insights_js():
    """Serve AI Insights JavaScript module (Phase 4)."""
    from fastapi import Response

    js_path = ROOT / "src" / "dashboard" / "ai_insights.js"
    if js_path.exists():
        return Response(
            content=js_path.read_text(encoding="utf-8"),
            media_type="application/javascript",
        )
    return Response(status_code=404)


# ── Serve dashboard HTML ───────────────────────────────────────────────────


@app.get("/broker", response_class=HTMLResponse)
async def broker_page(username: str = Depends(authenticate)):
    html_path = ROOT / "src" / "dashboard" / "broker.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>broker.html not found</h1>", status_code=404)


@app.get("/health", response_class=JSONResponse)
async def health_endpoint():
    """Unauthenticated health endpoint for ops_agent.py and healthchecks.io."""
    import tempfile
    from src.models.schema import (
        read_health_state_ro,
        get_open_live_positions_count_ro,
        get_open_paper_positions_count_ro,
    )
    try:
        health = read_health_state_ro()
        live_count = get_open_live_positions_count_ro()
        paper_count = get_open_paper_positions_count_ro()
        open_count = live_count + paper_count
        # BUG-C02 FIX: Use cross-platform temp directory
        heartbeat_path = Path(tempfile.gettempdir()) / "nsebot.heartbeat"
        heartbeat_age_s = None
        if heartbeat_path.exists():
            heartbeat_age_s = time.time() - heartbeat_path.stat().st_mtime
        return JSONResponse({
            "status": "ok",
            "health": health,
            "open_positions": open_count,
            "open_live_positions": live_count,
            "open_paper_positions": paper_count,
            "heartbeat_age_s": heartbeat_age_s,
        })
    except Exception as e:
        return JSONResponse({"status": "error", "detail": str(e)}, status_code=500)


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(username: str = Depends(authenticate)):
    html_path = ROOT / "src" / "dashboard" / "settings.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>settings.html not found</h1>", status_code=404)


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    html_path = ROOT / "src" / "dashboard" / "index.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>index.html not found</h1>", status_code=404)


@app.get("/paper", response_class=HTMLResponse)
async def paper_dashboard():
    html_path = ROOT / "src" / "dashboard" / "paper.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>paper.html not found</h1>", status_code=404)


@app.get("/ai", response_class=HTMLResponse)
async def ai_insights_page():
    html_path = ROOT / "src" / "dashboard" / "ai.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>ai.html not found</h1>", status_code=404)


@app.get("/ops", response_class=HTMLResponse)
async def ops_monitor_page():
    """Ops Agent Monitor — health components, KPIs, and incident log."""
    html_path = ROOT / "src" / "dashboard" / "ops.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>ops.html not found</h1>", status_code=404)


# ── EOD Report Web Page & Live Scan Synchronization Endpoint ─────────────────


@app.get("/contribution", response_class=HTMLResponse)
@app.get("/contributors", response_class=HTMLResponse)
async def contributors_page():
    """Index Contributors & Point Impact Breakdown (NIFTY 50, BANK NIFTY, SENSEX)."""
    html_path = ROOT / "src" / "dashboard" / "contributors.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>contributors.html not found</h1>", status_code=404)


@app.get("/report", response_class=HTMLResponse)
async def report_page():
    """SteadyAlpha Executive Derivatives Intelligence Report — Live Web Format."""
    html_path = ROOT / "src" / "dashboard" / "report.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>report.html not found</h1>", status_code=404)


@app.get("/eod", response_class=HTMLResponse)
async def eod_redirect():
    """Convenience alias for /report."""
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/report")


# ── Stock Futures Dashboard & API Endpoints ─────────────────────────────────

_FUT_IST = timezone(timedelta(hours=5, minutes=30))


@app.get("/futures", response_class=HTMLResponse)
async def futures_page():
    """NSE Stock Futures Portfolio & Execution Cockpit."""
    html_path = ROOT / "src" / "dashboard" / "futures.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>futures.html not found</h1>", status_code=404)


@app.get("/api/futures/overview")
async def get_futures_overview():
    """Stock Futures summary KPIs, regime, and capital utilization."""
    from config.runtime_config import load_runtime_config
    from config.stockfut_loader import resolve_stockfut_equity, load_stockfut_config, load_stockfut_sectors
    from src.models.schema import get_open_stockfut_trades
    from src.stockfut.portfolio_risk import compute_portfolio_metrics, is_halted

    cfg = load_stockfut_config()
    sector_map = load_stockfut_sectors()
    capital = resolve_stockfut_equity(cfg, load_runtime_config().get("total_capital"))
    open_trades = get_open_stockfut_trades()
    risk_metrics = compute_portfolio_metrics(open_trades, equity=capital, cfg=cfg, sector_map=sector_map)

    # Today's realized P&L
    now_ist = datetime.now(timezone.utc).astimezone(_FUT_IST)
    today_str = now_ist.strftime("%Y-%m-%d")
    today_trades = _q(
        "SELECT * FROM stockfut_trades WHERE entry_time LIKE ? OR exit_time LIKE ?",
        (f"{today_str}%", f"{today_str}%"),
    )
    today_realized_pnl = sum(
        float(t.get("pnl", 0.0) or 0.0)
        for t in today_trades
        if t.get("status") == "CLOSED"
    )

    all_closed = _q("SELECT * FROM stockfut_trades WHERE status = 'CLOSED'")
    total_trades = len(all_closed)
    wins = [t for t in all_closed if float(t.get("pnl", 0.0) or 0.0) > 0]
    win_rate = (len(wins) / total_trades * 100.0) if total_trades > 0 else 0.0

    closed_realized_pnl = round(sum(float(t.get("pnl", 0.0) or 0.0) for t in all_closed), 2)
    partial_realized_pnl = round(
        sum(
            float(t.get("pnl", 0.0) or 0.0)
            for t in open_trades
            if str(t.get("status") or "").upper() == "PARTIAL" or float(t.get("pnl", 0.0) or 0.0) != 0.0
        ),
        2,
    )
    total_realized_pnl = round(closed_realized_pnl + partial_realized_pnl, 2)

    r_multiples = [
        float(t.get("pnl_r", 0.0) or 0.0)
        for t in all_closed
        if t.get("pnl_r") is not None
    ]
    expectancy_r = (sum(r_multiples) / len(r_multiples)) if r_multiples else 0.0

    from config.runtime_config import is_stockfut_live_enabled

    halted, halt_reason = is_halted()
    rt_cfg = load_runtime_config()
    if is_stockfut_live_enabled():
        mode = "SHADOW" if rt_cfg.get("live_shadow_mode", True) else "LIVE"
    else:
        mode = "PAPER"
    regime_row = _q("SELECT regime FROM stockfut_watchlist WHERE regime IS NOT NULL ORDER BY id DESC LIMIT 1")
    current_regime = regime_row[0]["regime"] if regime_row and regime_row[0].get("regime") else "NEUTRAL"

    return {
        "mode": mode,
        "capital_reference": capital,
        "margin_used": risk_metrics["estimated_margin_used"],
        "margin_used_pct": round(
            (risk_metrics["estimated_margin_used"] / capital) * 100.0, 1
        )
        if capital > 0
        else 0.0,
        "gross_notional": risk_metrics["gross_notional"],
        "gross_notional_multiple": risk_metrics["gross_notional_multiple"],
        "max_gross_notional_multiple": risk_metrics["max_gross_notional_multiple"],
        "net_direction": risk_metrics["net_direction"],
        "net_directional_pct": risk_metrics["net_directional_pct"],
        "max_net_directional_pct": risk_metrics["max_net_directional_pct"],
        "today_pnl": today_realized_pnl,
        "closed_realized_pnl": closed_realized_pnl,
        "partial_realized_pnl": partial_realized_pnl,
        "total_realized_pnl": total_realized_pnl,
        "active_positions_count": len(open_trades),
        "max_positions": risk_metrics["max_open_positions"],
        "total_trades_count": total_trades,
        "win_rate": round(win_rate, 1),
        "expectancy_r": round(expectancy_r, 2),
        "halted": halted,
        "halt_reason": halt_reason,
        "regime": current_regime,
    }


@app.get("/api/futures/watchlist")
async def get_futures_watchlist(date: str = ""):
    """Latest EOD ARMED watchlist."""
    from src.models.schema import get_latest_stockfut_watchlist

    if not date:
        now_ist = datetime.now(timezone.utc).astimezone(_FUT_IST)
        date_str = now_ist.strftime("%Y-%m-%d")
    else:
        date_str = date.strip()

    watchlist = get_latest_stockfut_watchlist(scan_date=date_str)
    if not watchlist and not date:
        # If no watchlist for today yet, fetch latest available scan_date
        latest_row = _q("SELECT scan_date FROM stockfut_watchlist ORDER BY scan_date DESC LIMIT 1")
        if latest_row:
            date_str = latest_row[0]["scan_date"]
            watchlist = get_latest_stockfut_watchlist(scan_date=date_str)

    def _sort_key(w):
        status = w.get("status")
        status_rank = 0 if status == "ARMED" else (1 if status == "RETRY" else (2 if status == "TRIGGERED" else 3))
        return (status_rank, -int(w.get("score", 0)))

    watchlist = sorted(watchlist, key=_sort_key)
    return {"scan_date": date_str, "count": len(watchlist), "watchlist": watchlist}


@app.get("/api/futures/watchlist/rejection-audit")
def get_futures_rejection_audit(limit: int = 20, watchlist_id: int | None = None):
    """Read rejection evidence for exact contracts.

    Daily ranges cover the whole session. Touch timestamps are one-minute bar starts.
    Entry touches use range containment, and stop and target touches use directional thresholds.
    These observations do not establish an executable fill.
    """
    from src.stockfut.rejection_audit import rejection_history

    events = rejection_history(limit, watchlist_id)
    return {"count": len(events), "rejections": events}


@app.get("/api/futures/watchlist/history")
async def get_futures_watchlist_history(status: str = "ALL", limit: int = 100):
    """Historical EOD ARMED watchlist across all scan dates with rejection pattern breakdown."""
    from src.models.schema import get_stockfut_watchlist_history

    all_items = get_stockfut_watchlist_history(limit=500, status_filter=None)
    status_counts: dict[str, int] = {}
    reason_counts: dict[str, int] = {}
    total_rejections = 0

    for item in all_items:
        st = str(item.get("status") or "UNKNOWN").upper()
        status_counts[st] = status_counts.get(st, 0) + 1
        raw_reason = str(item.get("skip_reason") or "").strip()
        if raw_reason and st in ("SKIPPED", "EXPIRED", "CANCELLED", "RETRY"):
            total_rejections += 1
            # Extract individual stage reasons (handles "09:30: X (...) | 12:20: Y (...)")
            for part in raw_reason.split("|"):
                cleaned = part.strip()
                if cleaned.startswith("09:30:") or cleaned.startswith("12:20:"):
                    cleaned = cleaned.split(":", 2)[-1].strip()
                code = cleaned.split("(")[0].strip().split(" ")[0].strip()
                if code:
                    reason_counts[code] = reason_counts.get(code, 0) + 1

    reason_total = sum(reason_counts.values()) or 1
    rejection_summary = [
        {
            "reason": k,
            "count": v,
            "pct": round((v / reason_total) * 100, 1),
        }
        for k, v in sorted(reason_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    filtered = get_stockfut_watchlist_history(limit=limit, status_filter=status)
    return {
        "count": len(filtered),
        "total_preserved": len(all_items),
        "total_rejections": total_rejections,
        "status_counts": status_counts,
        "rejection_summary": rejection_summary,
        "items": filtered,
    }


@app.get("/api/futures/positions")
async def get_futures_positions():
    """Active open futures positions with live P&L and GTT state."""
    from src.fetchers.kite_fetcher import get_kite_data_client
    from src.models.schema import get_open_stockfut_trades

    open_trades = get_open_stockfut_trades()
    quotes: dict[str, dict] = {}
    try:
        symbols = [t["tradingsymbol"] for t in open_trades if t.get("tradingsymbol")]
        if symbols:
            client = get_kite_data_client()
            quotes = client.get_futures_quotes(symbols)
    except Exception as e:
        log.debug("Live quote fetch for stock futures positions skipped: %s", e)

    positions = []
    for t in open_trades:
        tsym = t.get("tradingsymbol", "")
        q = quotes.get(tsym, {})
        current_px = float(q.get("price") or t.get("entry_price", 0.0))
        entry_px = float(t.get("entry_price", 0.0))
        side = t.get("side", t.get("direction", "LONG")).upper()
        lot_size = max(1, int(t.get("lot_size") or 1))
        qty = int(t.get("remaining_qty") if t.get("remaining_qty") is not None else (int(t.get("lots") or 0) * lot_size))
        rem_lots = (qty // lot_size) if qty > 0 else 0

        if side in ("LONG", "BUY"):
            unrealized_pnl = (current_px - entry_px) * qty
        else:
            unrealized_pnl = (entry_px - current_px) * qty

        pos = dict(t)
        pos["direction"] = side
        pos["remaining_lots"] = rem_lots
        pos["current_price"] = current_px
        pos["sl_price"] = float(t.get("sl", 0.0))
        pos["t1_price"] = float(t.get("t1", 0.0))
        pos["t2_price"] = float(t.get("t2", 0.0))
        pos["entered_at"] = t.get("entry_time", "")
        pos["unrealized_pnl"] = round(unrealized_pnl, 2)
        pos["realized_pnl"] = round(float(t.get("pnl") or 0.0), 2)
        raw_gtts = t.get("gtt_ids")
        try:
            gids = json.loads(raw_gtts) if isinstance(raw_gtts, str) and raw_gtts.strip() else (raw_gtts if isinstance(raw_gtts, list) else [])
        except Exception:
            gids = []
        gids = [g for g in gids if g]
        if str(t.get("mode", "PAPER")).upper() == "PAPER":
            pos["gtt_status"] = "PAPER"
        elif gids:
            pos["gtt_status"] = f"ACTIVE ({len(gids)})"
        else:
            pos["gtt_status"] = "NONE"
        positions.append(pos)

    return {"count": len(positions), "positions": positions}


@app.post("/api/futures/positions/{trade_id}/close")
async def close_paper_futures_position(trade_id: int):
    """Manually close an open PAPER stock futures position at live CMP."""
    from src.fetchers.kite_fetcher import get_kite_data_client
    from src.models.schema import get_stockfut_trade_by_id
    from src.stockfut.executor import PaperExecutor
    from src.stockfut.exits import ExitDecision

    trade = get_stockfut_trade_by_id(trade_id)
    if not trade:
        raise HTTPException(status_code=404, detail="Trade not found")
    if str(trade.get("mode", "")).upper() != "PAPER":
        raise HTTPException(status_code=403, detail="Only PAPER positions can be closed manually here")
    if str(trade.get("status", "")).upper() not in ("OPEN", "PARTIAL"):
        raise HTTPException(status_code=400, detail=f"Trade is already {trade.get('status')}")

    tsym = str(trade.get("tradingsymbol") or "")
    quote: dict[str, Any] = {"price": float(trade.get("entry_price") or 0.0)}
    try:
        if tsym:
            quotes = get_kite_data_client().get_futures_quotes([tsym]) or {}
            if quotes.get(tsym) and float(quotes[tsym].get("price") or 0.0) > 0:
                quote = quotes[tsym]
    except Exception as e:
        log.debug("Manual close quote fallback for #%d (%s): %s", trade_id, tsym, e)

    lot_size = max(1, int(trade.get("lot_size") or 1))
    rem_qty = int(trade.get("remaining_qty") if trade.get("remaining_qty") is not None else (int(trade.get("lots") or 1) * lot_size))
    rem_lots = max(1, rem_qty // lot_size)
    ok = PaperExecutor().apply_exit(
        trade_id,
        decision=ExitDecision(
            rule="MANUAL_CLOSE",
            action="EXIT_ALL",
            lots=rem_lots,
            reason="Manual close from Futures dashboard",
        ),
        quote=quote,
    )
    if not ok:
        raise HTTPException(status_code=500, detail="Failed to close PAPER position")

    return {"ok": True, "trade_id": trade_id, "trade": get_stockfut_trade_by_id(trade_id)}


@app.get("/api/futures/trades")
async def get_futures_trades(limit: int = 50, offset: int = 0):
    """Historical completed stock futures trades."""
    raw_trades = _q(
        "SELECT * FROM stockfut_trades WHERE status = 'CLOSED' ORDER BY exit_time DESC LIMIT ? OFFSET ?",
        (limit, offset),
    )
    trades = []
    for t in raw_trades:
        row = dict(t)
        row["closed_at"] = row.get("exit_time") or ""
        row["direction"] = str(row.get("side") or "LONG").upper()
        row["realized_pnl"] = float(row.get("pnl") or 0.0)
        row["r_multiple_realized"] = row.get("pnl_r")
        trades.append(row)
    total_row = _q("SELECT COUNT(*) as c FROM stockfut_trades WHERE status = 'CLOSED'")
    total = total_row[0]["c"] if total_row else 0
    return {"total": total, "trades": trades}


@app.get("/api/futures/risk")
async def get_futures_risk():
    """Real-time portfolio exposure, net directional tilt, and gap stress."""
    from config.runtime_config import load_runtime_config
    from config.stockfut_loader import resolve_stockfut_equity, load_stockfut_config, load_stockfut_sectors
    from src.models.schema import get_open_stockfut_trades
    from src.stockfut.portfolio_risk import compute_portfolio_metrics, is_halted

    cfg = load_stockfut_config()
    sector_map = load_stockfut_sectors()
    capital = resolve_stockfut_equity(cfg, load_runtime_config().get("total_capital"))
    open_trades = get_open_stockfut_trades()
    risk_info = compute_portfolio_metrics(open_trades, equity=capital, cfg=cfg, sector_map=sector_map)
    halted, halt_reason = is_halted()
    risk_info["halted"] = halted
    risk_info["halt_reason"] = halt_reason
    return risk_info


@app.get("/api/futures/performance")
async def get_futures_performance():
    """Equity curve trajectory, total P&L, and R-multiple progression."""
    from config.runtime_config import load_runtime_config
    from config.stockfut_loader import resolve_stockfut_equity, load_stockfut_config

    cfg = load_stockfut_config()
    capital = resolve_stockfut_equity(cfg, load_runtime_config().get("total_capital"))

    trades = _q("SELECT * FROM stockfut_trades WHERE status = 'CLOSED' ORDER BY exit_time ASC")
    curve = [{"trade_no": 0, "date": "Initial", "equity": capital, "realized_pnl": 0.0, "r_multiple": 0.0}]
    current_equity = capital
    for i, t in enumerate(trades, 1):
        pnl = float(t.get("pnl", 0.0) or 0.0)
        current_equity += pnl
        closed_date = (t.get("exit_time") or "")[:10]
        r_mult = float(t.get("pnl_r", 0.0) or 0.0)
        curve.append({
            "trade_no": i,
            "date": closed_date,
            "equity": round(current_equity, 2),
            "realized_pnl": pnl,
            "r_multiple": r_mult,
            "symbol": t.get("symbol", ""),
        })

    return {
        "starting_capital": capital,
        "current_equity": round(current_equity, 2),
        "total_pnl": round(current_equity - capital, 2),
        "curve": curve,
    }


@app.post("/api/futures/scan", dependencies=[Depends(authenticate)])
async def post_futures_scan():
    """Trigger an on-demand Stock Futures scan across all F&O universe stocks."""
    try:
        import threading
        from src.stockfut.jobs import job_stockfut_eod_scan

        threading.Thread(target=job_stockfut_eod_scan, daemon=True, name="api-stockfut-scan").start()
        return {"status": "SUCCESS", "message": "Stock Futures scan dispatched in background"}
    except Exception as e:
        log.error("API /api/futures/scan failed: %s", e)
        return JSONResponse({"status": "FAILED", "message": str(e)}, status_code=500)


@app.post("/api/futures/pause", dependencies=[Depends(authenticate)])
async def post_futures_pause(data: dict):
    """Pause or resume stock futures execution."""
    from src.stockfut.portfolio_risk import set_halt

    pause = bool(data.get("pause", True))
    if pause:
        set_halt(True, reason="MANUAL_OPERATOR_PAUSE")
        return {"status": "SUCCESS", "message": "Stock futures engine PAUSED"}
    else:
        set_halt(False, reason="")
        return {"status": "SUCCESS", "message": "Stock futures engine RESUMED"}


@app.post("/api/futures/arm_live", dependencies=[Depends(authenticate)])
async def post_futures_arm_live(data: dict):
    """Toggle stock futures between LIVE and PAPER modes."""
    from config.runtime_config import load_runtime_config, update_runtime_config

    enable_live = bool(data.get("stockfut_live_enabled", False))
    cfg = load_runtime_config()
    enabled_syms = [str(s) for s in (cfg.get("live_enabled_broker_symbols") or [])]
    if enable_live and "STOCKFUT" not in enabled_syms:
        enabled_syms.append("STOCKFUT")
    elif not enable_live:
        enabled_syms = [s for s in enabled_syms if s != "STOCKFUT"]

    updates: dict = {
        "stockfut_live_enabled": enable_live,
        "live_enabled_broker_symbols": enabled_syms,
    }
    targets = cfg.get("symbol_execution_targets")
    if isinstance(targets, dict) and "STOCKFUT" in targets:
        new_targets = dict(targets)
        paper_on = "STOCKFUT" in (cfg.get("paper_enabled_symbols") or [])
        if enable_live:
            new_targets["STOCKFUT"] = "both" if paper_on else "broker"
        else:
            new_targets["STOCKFUT"] = "paper" if paper_on else "off"
        updates["symbol_execution_targets"] = new_targets

    update_runtime_config(updates)
    return {"status": "SUCCESS", "stockfut_live_enabled": enable_live}


@app.post("/api/futures/flatten", dependencies=[Depends(authenticate)])
async def post_futures_flatten(data: dict):
    """Emergency flatten open futures positions (requires confirm: True)."""
    if not data.get("confirm", False):
        return JSONResponse({"status": "FAILED", "message": "Confirmation required (pass confirm: true)"}, status_code=400)

    from config.stockfut_loader import load_stockfut_config
    from src.fetchers.kite_fetcher import get_kite_data_client
    from src.models.schema import get_open_stockfut_trades
    from src.stockfut.executor import LiveExecutor, PaperExecutor
    from src.stockfut.exits import ExitDecision
    from src.stockfut.jobs import _EXECUTION_LOCK

    cfg = load_stockfut_config()
    client = get_kite_data_client()
    paper_exec = PaperExecutor(cfg=cfg)
    live_exec = LiveExecutor(cfg=cfg, kite_client=client)

    closed_count = 0
    skipped_count = 0
    with _EXECUTION_LOCK:
        open_trades = get_open_stockfut_trades()
        tsyms = sorted({str(t["tradingsymbol"]) for t in open_trades if t.get("tradingsymbol")})
        quotes: dict[str, dict] = {}
        if tsyms:
            try:
                quotes = client.get_futures_quotes(tsyms) or {}
            except Exception as q_exc:
                log.warning("Flatten quote fetch failed (falling back to entry_price): %s", q_exc)

        for t in open_trades:
            tsym = str(t.get("tradingsymbol", ""))
            entry_px = float(t.get("entry_price") or 0.0)
            q = quotes.get(tsym) or {"price": entry_px, "bid": entry_px, "ask": entry_px}
            lot_size = max(1, int(t.get("lot_size") or 1))
            rem_qty = int(t.get("remaining_qty") or (int(t.get("lots") or 1) * lot_size))
            rem_lots = max(1, rem_qty // lot_size)
            dec = ExitDecision(
                rule="MANUAL_OPERATOR_FLATTEN",
                action="EXIT_ALL",
                lots=rem_lots,
                reason="Manual operator emergency flatten",
            )
            ex = live_exec if str(t.get("mode", "")).upper() in ("LIVE", "SHADOW") else paper_exec
            if ex.apply_exit(int(t["id"]), decision=dec, quote=q):
                closed_count += 1
            else:
                skipped_count += 1

    return {
        "status": "SUCCESS" if skipped_count == 0 else "PARTIAL",
        "closed_count": closed_count,
        "skipped_count": skipped_count,
        "message": f"Flattened {closed_count} open futures positions" + (f" ({skipped_count} skipped/blocked)" if skipped_count else ""),
    }


@app.get("/api/eod_report_pdf")
async def download_eod_report_pdf():
    """Serve the latest SteadyAlpha executive PDF report."""
    from fastapi.responses import FileResponse
    import pytz
    reports_dir = ROOT / "docs" / "reports"
    now_ist = datetime.now(timezone.utc).astimezone(pytz.timezone("Asia/Kolkata"))
    today_str = now_ist.strftime("%Y%m%d")
    today_pdf = reports_dir / f"eod_report_steadyalpha_{today_str}.pdf"

    if today_pdf.exists():
        return FileResponse(
            today_pdf,
            media_type="application/pdf",
            filename=f"SteadyAlpha_EOD_Intelligence_{today_str}.pdf",
        )

    # Fallback to the latest steadyalpha or any pdf in docs/reports
    candidates = sorted(reports_dir.glob("eod_report_steadyalpha_*.pdf"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not candidates:
        candidates = sorted(reports_dir.glob("*.pdf"), key=lambda p: p.stat().st_mtime, reverse=True)

    if candidates:
        return FileResponse(
            candidates[0],
            media_type="application/pdf",
            filename=candidates[0].name,
        )
    return JSONResponse({"error": "No PDF report generated yet"}, status_code=404)


def _get_sebi_cas_status(now_ist) -> dict:
    """Compute SEBI Call Auction Session (CAS) & Derivatives market execution state."""
    weekday = now_ist.weekday()
    if weekday >= 5:
        return {"phase": "WEEKEND", "badge": "closed", "title": "Weekend Halt • Risk Off", "detail": "Markets closed until Monday 09:00 IST.", "is_trading_active": False, "countdown": ""}
    m = now_ist.hour * 60 + now_ist.minute
    if m < 540:
        return {"phase": "PRE_MARKET", "badge": "neutral", "title": "Pre-Market Desk Prep", "detail": "Pre-Open Auction begins at 09:00 IST.", "is_trading_active": False, "countdown": ""}
    elif m < 548:
        return {"phase": "PRE_OPEN_AUCTION", "badge": "neutral", "title": "Pre-Open Order Auction (09:00–09:08)", "detail": "Equilibrium price discovery.", "is_trading_active": False, "countdown": ""}
    elif m < 555:
        return {"phase": "PRE_OPEN_BUFFER", "badge": "neutral", "title": "Pre-Open Buffer (09:08–09:15)", "detail": "Continuous opens at 09:15 IST.", "is_trading_active": False, "countdown": ""}
    elif m < 915:
        rem = 915 - m
        h, mn = rem // 60, rem % 60
        cd = f"{h}h {mn}m" if h > 0 else f"{mn}m"
        return {"phase": "CONTINUOUS", "badge": "bullish", "title": "Continuous Market Trading", "detail": f"Cash & F&O active. Cash CAS starts in {cd} (15:15 IST).", "is_trading_active": True, "countdown": cd}
    elif m < 920:
        return {"phase": "CAS_TRANSITION", "badge": "neutral", "title": "Cash CAS Freeze (15:15–15:20)", "detail": "Cash orders frozen. F&O contracts trading actively until 15:40.", "is_trading_active": True, "countdown": ""}
    elif m < 930:
        return {"phase": "CAS_AUCTION", "badge": "neutral", "title": "Cash Call Auction (15:20–15:30)", "detail": "Cash auction active. Derivatives active until 15:40.", "is_trading_active": True, "countdown": ""}
    elif m < 935:
        return {"phase": "CAS_MATCHING", "badge": "neutral", "title": "Cash Price Matching (15:30–15:35)", "detail": "Cash close matching. Derivatives active until 15:40.", "is_trading_active": True, "countdown": ""}
    elif m < 940:
        is_friday = weekday == 4
        return {"phase": "DERIVATIVES_SQUAREOFF", "badge": "bearish", "title": "F&O Derivatives Closeout (15:35–15:40)", "detail": "Mandatory Friday square-off window." if is_friday else "Final 5-minute derivative positioning window before 15:40 close.", "is_trading_active": True, "countdown": ""}
    elif m < 1410:
        return {"phase": "MCX_EVENING", "badge": "bullish", "title": "MCX Commodities Session", "detail": "NSE closed. Natural Gas / MCX trading active until 23:30 IST.", "is_trading_active": True, "countdown": ""}
    else:
        return {"phase": "CLOSED", "badge": "closed", "title": "All Markets Closed", "detail": "Closed until tomorrow 09:00 IST.", "is_trading_active": False, "countdown": ""}


@app.get("/api/eod_live_data", response_class=JSONResponse)
async def get_eod_live_data():
    """Return real-time derivative intelligence refreshed from the latest scan cycle.

    Provides:
      - Latest scan timestamp and age
      - Quantitative derivatives flow and strike bounds (NIFTY, BANKNIFTY, SENSEX, NATURALGAS)
      - Pre-rendered SVG charts (OI Waterfall & Multi-Zone Sentiment Gauges)
      - Dynamic SCIR narrative and strategic executive takeaways
      - Tactical Battleground Matrix
      - FII/DII and sector breadth
    """
    import pytz
    from src.engine.eod_report_generator import (
        _render_oi_chart_svg,
        _render_pcr_gauges_svg,
        compute_index_close_metrics,
        compute_options_positioning,
        format_close_delta,
        get_eod_session_calendar,
        get_verified_fii_dii_flows,
    )

    IST = pytz.timezone("Asia/Kolkata")
    now_ist = datetime.now(timezone.utc).astimezone(IST)
    cal = get_eod_session_calendar(now_ist)
    date_display = cal["session_date_str"]
    now_display = now_ist.strftime("%H:%M:%S IST")

    # 1. Fetch latest scan record per symbol
    rows = _q("""
        SELECT s.*
        FROM scan_summaries s
        INNER JOIN (
            SELECT symbol, MAX(fetched_at) AS max_fa
            FROM scan_summaries
            GROUP BY symbol
        ) latest ON s.symbol = latest.symbol AND s.fetched_at = latest.max_fa
        ORDER BY s.symbol
    """)

    # 2. Fetch previous trading day close prices to compute true Day Change
    prev_close_rows = _q("""
        SELECT symbol, underlying, fetched_at
        FROM scan_summaries
        WHERE fetched_at = (
            SELECT MAX(s2.fetched_at)
            FROM scan_summaries s2
            WHERE s2.symbol = scan_summaries.symbol
              AND date(s2.fetched_at, '+05:30') < date('now', '+05:30')
        )
    """)
    prev_close_map = {r["symbol"]: r["underlying"] for r in prev_close_rows}

    # Fetch immediately preceding scan prices to compute intra-scan underlying change
    prev_scan_rows = _q("""
        SELECT s.symbol, s.underlying, s.fetched_at
        FROM scan_summaries s
        WHERE s.fetched_at = (
            SELECT MAX(s2.fetched_at)
            FROM scan_summaries s2
            WHERE s2.symbol = s.symbol AND s2.fetched_at < (
                SELECT MAX(s3.fetched_at) FROM scan_summaries s3 WHERE s3.symbol = s.symbol
            )
        )
    """)
    prev_scan_map = {r["symbol"]: r["underlying"] for r in prev_scan_rows}

    # Fast real-time quotes via lightweight market quote helper (for live spot & day change precision)
    today_ist_str = now_ist.strftime("%Y-%m-%d")
    live_quotes = _fetch_live_market_quotes(today_ist_str)

    # Symbol lookups
    sym_map = {r["symbol"]: r for r in rows}
    nifty = sym_map.get("NIFTY", {})
    bn = sym_map.get("BANKNIFTY", {})
    sensex = sym_map.get("SENSEX", {})
    natgas = sym_map.get("NATURALGAS", {})

    # Determine latest scan timestamp across all symbols
    all_fetched = [r.get("fetched_at") for r in rows if r.get("fetched_at")]
    latest_scan_iso = max(all_fetched) if all_fetched else now_ist.isoformat()
    try:
        dt = datetime.fromisoformat(latest_scan_iso.replace("Z", "+00:00")).astimezone(IST)
        latest_scan_display = dt.strftime("%d %b %Y, %H:%M:%S IST")
        latest_scan_time_str = dt.strftime("%H:%M:%S IST")
        scan_age_seconds = max(0, int((now_ist - dt).total_seconds()))
    except Exception:
        latest_scan_display = now_display
        latest_scan_time_str = now_display
        scan_age_seconds = 0

    def _sf(val, default=0.0):
        try:
            return float(val) if val is not None else float(default)
        except Exception:
            return float(default)

    def _fmt_change(curr, prev):
        if curr is None or prev is None or prev == 0:
            return {"pts": None, "pct": None, "str": "N/A", "dir": "MISSING"}
        pts = curr - prev
        pct = (pts / prev) * 100.0
        pts_s, pct_s, direction = format_close_delta(pts, pct)
        dir_map = {"UP": "BULLISH", "DOWN": "BEARISH", "FLAT": "NEUTRAL", "MISSING": "MISSING"}
        return {"pts": pts, "pct": pct, "str": f"{pts_s} ({pct_s})", "dir": dir_map.get(direction, "NEUTRAL")}

    from config.symbol_classes import is_market_open
    is_equity_open = any(is_market_open(idx, now_ist) for idx in ("NIFTY", "BANKNIFTY", "SENSEX"))

    def _format_symbol_metrics(sym_data, sym_key):
        underlying = _sf(sym_data.get("underlying"))
        atm = _sf(sym_data.get("atm_strike"))
        mp = _sf(sym_data.get("max_pain"))
        pcr = sym_data.get("pcr")
        ce_delta = sym_data.get("ce_oi_change")
        pe_delta = sym_data.get("pe_oi_change")
        tot_ce = int(sym_data.get("total_ce_oi") or 0)
        tot_pe = int(sym_data.get("total_pe_oi") or 0)
        prev_close_val = prev_close_map.get(sym_key)
        session_low = None
        session_high = None
        close_source = "Scan DB"
        missing_final_close = False

        if not is_equity_open and sym_key in ("NIFTY", "BANKNIFTY", "SENSEX"):
            cls_m = compute_index_close_metrics(sym_key, cal["session_date"], cal["prev_session_date"])
            if not cls_m["missing_final_close"]:
                underlying = cls_m["close"]
                prev_close_val = cls_m["prior_close"]
                session_low = cls_m.get("low")
                session_high = cls_m.get("high")
                close_source = cls_m.get("source", "Exchange Daily Close")
                day_chg = {
                    "pts": cls_m["delta_pts"],
                    "pct": cls_m["delta_pct"],
                    "str": f"{cls_m['delta_pts_str']} ({cls_m['delta_pct_str']})",
                    "dir": {"UP": "BULLISH", "DOWN": "BEARISH", "FLAT": "NEUTRAL"}.get(cls_m["direction"], "NEUTRAL"),
                }
            else:
                missing_final_close = True
                close_source = cls_m.get("flag_reason") or "MISSING FINAL CLOSE"
                day_chg = {"pts": None, "pct": None, "str": "FLAGGED: MISSING FINAL CLOSE", "dir": "MISSING"}
        else:
            lq = live_quotes.get(sym_key)
            if lq and lq.get("price"):
                underlying = lq["price"]
                if lq.get("prev_close"):
                    prev_close_val = lq["prev_close"]
                session_low = lq.get("low")
                session_high = lq.get("high")
                if atm == 0.0:
                    step = 100.0 if sym_key in ("BANKNIFTY", "SENSEX") else 50.0
                    atm = round(underlying / step) * step
            day_chg = _fmt_change(underlying, prev_close_val)

        # Authoritative options positioning (separate ATM, largest OI strikes, max pain scope)
        pos_m = None
        if sym_key in ("NIFTY", "BANKNIFTY", "SENSEX"):
            pos_m = compute_options_positioning(sym_key, cal["session_date"], cal["prev_session_date"], spot_close=underlying)
            if pos_m.get("expiry") != "N/A":
                pcr = pos_m["pcr"]
                ce_delta = pos_m["ce_oi_delta"]
                pe_delta = pos_m["pe_oi_delta"]
                if pos_m.get("atm_strike") is not None:
                    atm = pos_m["atm_strike"]
                if pos_m.get("max_pain") is not None:
                    mp = pos_m["max_pain"]

        prev_scan_val = prev_scan_map.get(sym_key)
        intra_chg = _fmt_change(underlying, prev_scan_val)

        # Per-symbol scan timestamp & freshness
        sym_fetched_iso = sym_data.get("fetched_at") or ""
        sym_scan_time_str = "—"
        sym_age_min = 0
        if sym_fetched_iso:
            try:
                s_dt = datetime.fromisoformat(sym_fetched_iso.replace("Z", "+00:00")).astimezone(IST)
                sym_scan_time_str = s_dt.strftime("%H:%M:%S IST")
                sym_age_min = max(0, int((now_ist - s_dt).total_seconds() / 60))
            except Exception:
                pass

        if pcr is None:
            pcr_zone = "N/A"
            pcr_badge = "neutral"
        elif pcr < 0.75:
            pcr_zone = "Low PCR"
            pcr_badge = "bearish"
        elif pcr < 0.95:
            pcr_zone = "Moderate Low"
            pcr_badge = "bearish"
        elif pcr <= 1.20:
            pcr_zone = "Balanced"
            pcr_badge = "neutral"
        else:
            pcr_zone = "Put Heavy"
            pcr_badge = "bullish"

        return {
            "symbol": sym_data.get("symbol", sym_key),
            "underlying": underlying,
            "underlying_str": f"{underlying:,.2f}" if (underlying and not missing_final_close) else "FLAGGED: MISSING",
            "session_low": session_low,
            "session_high": session_high,
            "close_source": close_source,
            "missing_final_close": missing_final_close,
            "atm_strike": atm,
            "atm_strike_str": f"{atm:,.0f}" if atm else "N/A",
            "max_pain": mp,
            "max_pain_str": pos_m["max_pain_str"] if pos_m and pos_m.get("max_pain") is not None else (f"{mp:,.0f}" if mp else "N/A"),
            "pcr": pcr,
            "pcr_str": f"{pcr:.2f}" if pcr is not None else "N/A",
            "pcr_zone": pcr_zone,
            "pcr_badge": pcr_badge,
            "ce_oi_change": ce_delta,
            "pe_oi_change": pe_delta,
            "ce_oi_delta_str": pos_m["ce_oi_delta_str"] if pos_m else ("N/A" if ce_delta is None else f"{ce_delta:+,.0f}"),
            "pe_oi_delta_str": pos_m["pe_oi_delta_str"] if pos_m else ("N/A" if pe_delta is None else f"{pe_delta:+,.0f}"),
            "largest_call_oi_strike": pos_m["largest_call_oi_strike"] if pos_m else None,
            "largest_put_oi_strike": pos_m["largest_put_oi_strike"] if pos_m else None,
            "largest_oi_strikes_str": pos_m["largest_oi_strikes_str"] if pos_m else "N/A",
            "strike_scope": pos_m["strike_scope"] if pos_m else "N/A",
            "oi_unit": pos_m["oi_unit"] if pos_m else "shares (contract qty)",
            "oi_delta_comparison": pos_m["oi_delta_comparison"] if pos_m else "N/A",
            "expiry": pos_m["expiry"] if pos_m else (sym_data.get("expiry") or "N/A"),
            "total_ce_oi": tot_ce,
            "total_pe_oi": tot_pe,
            "support": pos_m["largest_put_oi_strike"] if (pos_m and pos_m.get("largest_put_oi_strike")) else _sf(sym_data.get("support")),
            "resistance": pos_m["largest_call_oi_strike"] if (pos_m and pos_m.get("largest_call_oi_strike")) else _sf(sym_data.get("resistance")),
            "verdict_label": sym_data.get("verdict_label") or "Neutral",
            "confidence": sym_data.get("confidence") or 50,
            "candle_1h": sym_data.get("candle_1h") or "NEUTRAL",
            "candle_3h": sym_data.get("candle_3h") or "NEUTRAL",
            "top_signal_type": sym_data.get("top_signal_type") or "CONSOLIDATION",
            "change": day_chg,
            "day_change": day_chg,
            "intra_change": intra_chg,
            "prev_close": prev_close_val,
            "digest_id": sym_data.get("digest_id") or "N/A",
            "fetched_at": sym_fetched_iso,
            "scan_time_str": sym_scan_time_str,
            "scan_age_min": sym_age_min,
        }

    nifty_m = _format_symbol_metrics(nifty, "NIFTY")
    bn_m = _format_symbol_metrics(bn, "BANKNIFTY")
    sensex_m = _format_symbol_metrics(sensex, "SENSEX")
    natgas_m = _format_symbol_metrics(natgas, "NATURALGAS")

    # Process India VIX
    vix_quote = live_quotes.get("INDIAVIX")
    vix_price = 14.50
    vix_prev = 14.50
    if vix_quote:
        vix_price = vix_quote.get("price", 14.50)
        vix_prev = vix_quote.get("prev_close", vix_price)
    vix_chg = _fmt_change(vix_price, vix_prev)

    if vix_price < 13.0:
        vix_regime = "Low Volatility / Compression"
        vix_badge = "neutral"
    elif vix_price <= 17.5:
        vix_regime = "Optimal Harvesting / Steady Theta"
        vix_badge = "bullish"
    elif vix_price <= 22.0:
        vix_regime = "Elevated Volatility / Wide Wings Mandate"
        vix_badge = "bearish"
    else:
        vix_regime = "Extreme Volatility / Defined Risk Only"
        vix_badge = "bearish"

    vix_data = {
        "price": vix_price,
        "prev_close": vix_prev,
        "change_pts": vix_chg["pts"],
        "change_pct": vix_chg["pct"],
        "change_str": vix_chg["str"],
        "regime": vix_regime,
        "badge": vix_badge,
    }

    # 3. Generate live SVGs
    oi_chart_svg = _render_oi_chart_svg(
        nifty_m["ce_oi_change"], nifty_m["pe_oi_change"],
        bn_m["ce_oi_change"], bn_m["pe_oi_change"],
        sensex_m["ce_oi_change"], sensex_m["pe_oi_change"]
    )
    pcr_gauge_svg = _render_pcr_gauges_svg(
        nifty_m["pcr"], bn_m["pcr"], sensex_m["pcr"]
    )

    # 4. Dynamic Executive Takeaways
    n_supp_text = f"above {nifty_m['support']:,.0f}" if nifty_m['support'] > 0 else f"around ATM {nifty_m['atm_strike_str']}"
    s_res_str = f"{sensex_m['resistance']:,.0f}" if sensex_m['resistance'] > 0 else f"{round((sensex_m['underlying'] or 82000)/1000)*1000:,.0f}"

    takeaways = [
        f"<b>Index Close:</b> NIFTY 50 closed at {nifty_m['underlying_str']} ({nifty_m['change']['str']}) with OI PCR at {nifty_m['pcr_str']} ({nifty_m['pcr_zone']}).",
        f"<b>Options Positioning:</b> NIFTY Net CE Δ {nifty_m['ce_oi_delta_str']} vs PE Δ {nifty_m['pe_oi_delta_str']} ({nifty_m['strike_scope']}); largest Call/Put OI at {nifty_m['largest_oi_strikes_str']}.",
        f"<b>Max Pain (Separate from S/R):</b> NIFTY {nifty_m['max_pain_str']}, BANKNIFTY {bn_m['max_pain_str']}, SENSEX {sensex_m['max_pain_str']}.",
        f"<b>Institutional Flows:</b> {fii_dii['status']}.",
    ]

    # 5. Dynamic SCIR Context
    pcr_val = nifty_m["pcr"]
    if pcr_val is None:
        scir_imp = "Option chain positioning incomplete; skipping PCR-based volatility skew classification."
        scir_res = "Wait for verified full-side chain coverage before sizing directional or delta-neutral structures."
    elif pcr_val < 0.75:
        scir_imp = "Low put/call OI ratio indicates heavier call OI than put OI across the reported strike scope."
        scir_res = "Prioritize Bear Call Spreads or defined-risk Iron Condors anchored away from the largest call OI strike."
    elif pcr_val > 1.25:
        scir_imp = f"Put-heavy OI concentration provides downside cushion below spot; watch {nifty_m['largest_oi_strikes_str']} for upside test."
        scir_res = "Favor Bull Put Spreads or Jade Lizards with defined-risk wings."
    else:
        scir_imp = f"OI distribution remains balanced around ATM {nifty_m['atm_strike_str']} ({nifty_m['strike_scope']})."
        scir_res = "Deploy defined-risk multi-tranche structures (Iron Condor / Short Strangles) and enforce mechanical delta-stop exits."

    scir = {
        "situation": f"Indices maintain disciplined range-bound containment following the latest scan. NIFTY spot ({nifty_m['underlying_str']}) anchors adjacent to ATM {nifty_m['atm_strike_str']}, while BANKNIFTY ({bn_m['underlying_str']}) displays {bn_m['verdict_label']} with PCR at {bn_m['pcr_str']}.",
        "complication": f"Persistent call writing at {nifty_m['resistance']:,.0f} and {s_res_str} caps upside breakouts, while selective put additions prevent swift breakdown, compressing overall realized volatility.",
        "implication": scir_imp,
        "resolution": scir_res,
    }

    # 6. Strategic Battleground Matrix
    battleground = [
        {
            "symbol": "NIFTY 50",
            "spot": nifty_m["underlying_str"],
            "straddle": nifty_m["atm_strike_str"],
            "put_wall": f"{nifty_m['support']:,.0f} (Base)",
            "call_wall": f"{nifty_m['resistance']:,.0f} (Cap)",
            "max_pain": nifty_m["max_pain_str"],
            "pcr": nifty_m["pcr_str"],
            "bias": nifty_m["verdict_label"],
            "strategy": "Range-bound Iron Condor / Delta Neutral Strangle"
        },
        {
            "symbol": "BANKNIFTY",
            "spot": bn_m["underlying_str"],
            "straddle": bn_m["atm_strike_str"],
            "put_wall": f"{bn_m['support']:,.0f} (Base)",
            "call_wall": f"{bn_m['resistance']:,.0f} (Cap)",
            "max_pain": bn_m["max_pain_str"],
            "pcr": bn_m["pcr_str"],
            "bias": bn_m["verdict_label"],
            "strategy": "Bear Call Spread / OTM Strangle with CE bias"
        },
        {
            "symbol": "SENSEX",
            "spot": sensex_m["underlying_str"],
            "straddle": sensex_m["atm_strike_str"],
            "put_wall": f"{sensex_m['support']:,.0f} (Base)",
            "call_wall": f"{sensex_m['resistance']:,.0f} (Cap)",
            "max_pain": sensex_m["max_pain_str"],
            "pcr": sensex_m["pcr_str"],
            "bias": sensex_m["verdict_label"],
            "strategy": f"Strangle Premium Harvest; monitor {s_res_str} Call Wall"
        },
        {
            "symbol": "NATURALGAS",
            "spot": natgas_m["underlying_str"],
            "straddle": natgas_m["atm_strike_str"],
            "put_wall": f"{natgas_m['support']:,.1f} (Base)",
            "call_wall": f"{natgas_m['resistance']:,.1f} (Cap)",
            "max_pain": natgas_m["max_pain_str"],
            "pcr": natgas_m["pcr_str"],
            "bias": natgas_m["verdict_label"],
            "strategy": "Event/Parity Volatility Arbitrage (MCX Evening)"
        },
    ]

    # 7. Institutional Flows & Sector Data (strictly session-verified)
    fii_info = get_verified_fii_dii_flows(cal["session_date"])
    if fii_info["verified_for_session"]:
        f_cash = fii_info["fii_cash_net"] or 0.0
        d_cash = fii_info["dii_cash_net"] or 0.0
        net_comb = f_cash + d_cash
        fii_dii = {
            "verified_for_session": True,
            "fii_cash": f"{f_cash:+,.1f} Cr",
            "dii_cash": f"{d_cash:+,.1f} Cr",
            "net_combined": f"{net_comb:+,.1f} Cr",
            "fii_index_futures": "Provisional (NSE)",
            "status": f"Verified {fii_info['session_date']} (Provisional, NSE)",
        }
    else:
        fii_dii = {
            "verified_for_session": False,
            "fii_cash": f"Not verified ({cal['session_date_iso']})",
            "dii_cash": f"Not verified ({cal['session_date_iso']})",
            "net_combined": "Not verified",
            "fii_index_futures": "—",
            "status": fii_info["display"],
        }

    # Live / EOD Sectoral Breadth (strictly session_date vs prev_session_date when closed; never hardcoded stale numbers)
    sectors = []
    try:
        sec_tickers = [
            ("NIFTY BANK", "%5ENSEBANK"),
            ("NIFTY IT", "%5ECNXIT"),
            ("NIFTY AUTO", "%5ECNXAUTO"),
            ("NIFTY ENERGY", "%5ECNXENERGY"),
            ("NIFTY METAL", "%5ECNXMETAL"),
            ("NIFTY FMCG", "%5ECNXFMCG"),
        ]
        s_iso = cal["session_date_iso"]
        p_iso = cal["prev_session_date_iso"]
        for s_name, s_ticker in sec_tickers:
            try:
                s_url = f"https://query1.finance.yahoo.com/v8/finance/chart/{s_ticker}?range=10d&interval=1d"
                s_req = urllib.request.Request(s_url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
                with urllib.request.urlopen(s_req, timeout=2.5) as s_resp:
                    s_d = json.loads(s_resp.read().decode("utf-8"))
                    s_res = s_d["chart"]["result"][0]
                    s_meta = s_res.get("meta", {})
                    s_quotes = s_res.get("indicators", {}).get("quote", [{}])[0]
                    s_closes = s_quotes.get("close", [])
                    s_ts = s_res.get("timestamp", [])
                    by_dt = {}
                    for ts, c in zip(s_ts, s_closes):
                        if c is not None:
                            c_dt = datetime.fromtimestamp(ts, timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")
                            by_dt[c_dt] = float(c)
                    if not is_equity_open:
                        s_curr = by_dt.get(s_iso)
                        s_prev = by_dt.get(p_iso)
                    else:
                        s_curr = s_meta.get("regularMarketPrice") or by_dt.get(s_iso)
                        s_prev = by_dt.get(p_iso)
                    if s_curr is not None and s_prev and s_prev > 0:
                        s_pct = ((s_curr - s_prev) / s_prev) * 100.0
                        s_status = "Accumulation" if s_pct > 0.5 else ("Profit Taking" if s_pct < -1.0 else ("Steady" if s_pct > 0 else "Consolidating"))
                        sectors.append({"name": s_name, "change": f"{s_pct:+.2f}%", "status": s_status})
                    else:
                        sectors.append({"name": s_name, "change": "N/A", "status": "Missing close"})
            except Exception:
                sectors.append({"name": s_name, "change": "N/A", "status": "Unavailable"})
    except Exception:
        pass

    pdf_path = ROOT / "docs" / "reports" / f"eod_report_steadyalpha_{now_ist.strftime('%Y%m%d')}.pdf"
    has_pdf = pdf_path.exists()

    # 8. Calculate Volatility Risk Premium (VRP: IV vs Realized Volatility)
    rv_20d = 14.81
    try:
        rv_rows = _q("""
            SELECT date(fetched_at, '+05:30') as dt, underlying 
            FROM scan_summaries 
            WHERE symbol = 'NIFTY'
            GROUP BY dt 
            ORDER BY dt DESC 
            LIMIT 22
        """)
        if len(rv_rows) >= 5:
            p_list = [r["underlying"] for r in reversed(rv_rows)]
            import math
            log_rets = [math.log(p_list[i] / p_list[i-1]) for i in range(1, len(p_list))]
            mean_r = sum(log_rets) / len(log_rets)
            var_r = sum((lr - mean_r)**2 for lr in log_rets) / (len(log_rets) - 1)
            rv_20d = math.sqrt(var_r) * math.sqrt(252) * 100
    except Exception:
        pass

    vrp_spread = vix_price - rv_20d
    vrp_spread_pct = (vrp_spread / rv_20d) * 100 if rv_20d > 0 else 0.0
    if vrp_spread > 1.5:
        vrp_regime = "PREMIUM RICH"
        vrp_badge = "bullish"
        vrp_desc = f"Options overpriced by {vrp_spread:+.2f} pts vs Realized Vol ({rv_20d:.1f}% RV)"
    elif vrp_spread >= -1.0:
        vrp_regime = "FAIR VALUE"
        vrp_badge = "neutral"
        vrp_desc = f"Implied volatility aligned with 20D Realized Vol ({rv_20d:.1f}% RV)"
    else:
        vrp_regime = "DISCOUNTED"
        vrp_badge = "bearish"
        vrp_desc = f"Realized moves outpace implied premiums ({rv_20d:.1f}% RV); define wings tightly"

    vrp_data = {
        "rv_20d": round(rv_20d, 2),
        "vix": round(vix_price, 2),
        "spread": round(vrp_spread, 2),
        "spread_str": f"{vrp_spread:+.2f}%",
        "spread_pct": round(vrp_spread_pct, 1),
        "regime": vrp_regime,
        "badge": vrp_badge,
        "desc": vrp_desc,
    }

    # 9. SEBI CAS State
    sebi_cas = _get_sebi_cas_status(now_ist)

    return JSONResponse({
        "status": "ok",
        "date_display": date_display,
        "next_session_date": cal["next_session_date_str"],
        "now_display": now_display,
        "is_market_open": is_equity_open,
        "session_status": "LIVE INTRADAY" if is_equity_open else "EOD CLOSE",
        "vix": vix_data,
        "vrp": vrp_data,
        "sebi_cas": sebi_cas,
        "last_scan_iso": latest_scan_iso,
        "last_scan_display": latest_scan_display,
        "last_scan_time_str": latest_scan_time_str,
        "scan_age_seconds": scan_age_seconds,
        "symbols": {
            "NIFTY": nifty_m,
            "BANKNIFTY": bn_m,
            "SENSEX": sensex_m,
            "NATURALGAS": natgas_m,
        },
        "oi_chart_svg": oi_chart_svg,
        "pcr_gauge_svg": pcr_gauge_svg,
        "executive_takeaways": takeaways,
        "scir": scir,
        "battleground": battleground,
        "fii_dii": fii_dii,
        "sectors": sectors,
        "has_pdf": has_pdf,
        "pdf_url": "/api/eod_report_pdf",
    }, headers={
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0",
    })


@app.get("/api/ops-incidents", response_class=JSONResponse)
async def ops_incidents():
    """Return last 100 Ops Agent incidents from ops_agent.db (read-only)."""
    agent_db = DATA_DIR / "ops_agent.db"
    if not agent_db.exists():
        return JSONResponse([])
    try:
        db_uri = agent_db.as_uri() + "?mode=ro"
        conn = sqlite3.connect(db_uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, ts, playbook_id, trigger_state, action, result, acked "
            "FROM incidents ORDER BY ts DESC LIMIT 100"
        ).fetchall()
        conn.close()
        return JSONResponse([dict(r) for r in rows])
    except Exception as e:
        log.warning("ops-incidents query failed: %s", e)
        return JSONResponse([])


@app.get("/api/sentinel-incidents", response_class=JSONResponse)
async def sentinel_incidents() -> JSONResponse:
    """Return the latest diagnoses and their scan provenance, including legacy rows."""
    try:
        with closing(sqlite3.connect(Path(DB_PATH).as_uri() + "?mode=ro", uri=True, timeout=3)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """SELECT id, ts, symbol, severity, summary, root_cause, recommended_action,
                          action_executed, diagnostics_json
                   FROM sentinel_incidents ORDER BY id DESC LIMIT 50"""
            ).fetchall()
        incidents = []
        for row in rows:
            try:
                details = json.loads(row["diagnostics_json"])
            except (TypeError, ValueError):
                details = {}
            if not isinstance(details, dict):
                details = {}
            incidents.append({
                **dict(row), "snapshot_id": details.get("snapshot_id"),
                "triggered_rules": details.get("triggered_rules", []),
                "diagnostic_source": details.get("diagnostic_source"),
            })
        return JSONResponse(incidents)
    except (sqlite3.Error, ValueError):
        log.warning("Sentinel incident history unavailable", exc_info=True)
        return JSONResponse([], status_code=503)


@app.get("/api/sentinel-runs", response_class=JSONResponse)
async def sentinel_runs() -> JSONResponse:
    """Return the last published scan for each symbol with current session context."""
    from config.settings import IST, MCX_SYMBOLS
    from src.engine.scan_sentinel import _expiry, _in_session

    try:
        runs_file = DATA_DIR / "sentinel" / "latest.jsonl"
        if not runs_file.exists():
            return JSONResponse([])
        runs: dict[str, dict] = {}
        now = datetime.now(IST)
        nse_interval, mcx_interval = get_scan_frequency_nse(), get_scan_frequency_mcx()
        with runs_file.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or not isinstance(row.get("symbol"), str) or row.get("is_test"):
                    continue
                symbol = row["symbol"]
                row["session_open"] = _in_session(symbol, now, _expiry(row.get("expiry")))
                interval = mcx_interval if symbol.partition(" ")[0] in MCX_SYMBOLS else nse_interval
                row["stale_minutes"] = interval * 2
                runs[symbol] = row
        if not runs and runs_file.stat().st_size:
            return JSONResponse([], status_code=503)
        return JSONResponse(list(runs.values()))
    except (OSError, ValueError, TypeError):
        log.warning("Sentinel telemetry unavailable", exc_info=True)
        return JSONResponse([], status_code=503)


# ── Supervise Ops Agent (keeps the Ops Agent Activity Log live) ────────────
def _ops_agent_already_running() -> bool:
    """Check if ops_agent.py is already actively running (via single-instance lock file)."""
    lock_file = ROOT / "data" / "ops_agent.lock"
    if not lock_file.exists():
        return False
    try:
        with open(lock_file, "a+") as f:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        # We were able to acquire and release the lock, so no active process holds it
        return False
    except (IOError, OSError):
        # File is locked by an active ops_agent process
        return True


def _terminate_external_ops_agent():
    """Best-effort kill of any ops_agent.py process using PID recorded in lock file or system tools."""
    lock_file = ROOT / "data" / "ops_agent.lock"
    if lock_file.exists():
        try:
            with open(lock_file, "r") as f:
                content = f.read().strip()
                if content.isdigit():
                    pid = int(content)
                    if pid != os.getpid():
                        if sys.platform == "win32":
                            subprocess.call(
                                ["taskkill", "/F", "/PID", str(pid)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
                            )
                        else:
                            import signal
                            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
    try:
        if sys.platform != "win32":
            subprocess.call(
                ["pkill", "-f", "ops_agent.py"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
            )
    except Exception as e:
        log.warning("ops_agent supervisor: failed to terminate external instance: %s", e)


def _supervise_ops_agent():
    """Launch ``ops_agent.py`` as a supervised child so the Ops Agent Activity
    Log keeps updating even if the user only starts the dashboard.

    The run mode (``observe`` = safe notify-only, ``normal`` = full protective
    actions) is read from ``runtime_config["ops_agent_mode"]`` and re-applied
    whenever it changes — the supervised process is restarted with the new flag.
    The supervisor owns ops_agent: any external instance is terminated so the
    UI-configured mode is authoritative. ops_agent dedups incidents per active
    (unacked) playbook, so a transient missing bot health-state will not flood
    ``ops_agent.db`` with duplicates.
    """
    agent_script = ROOT / "ops_agent.py"
    if not agent_script.exists():
        log.warning("ops_agent supervisor: %s not found — skipping auto-launch", agent_script)
        return

    py = sys.executable
    proc = None
    current_mode = None
    while True:
        try:
            # Resolve desired mode from runtime config (default: observe / safe)
            try:
                from config.runtime_config import load_runtime_config
                desired = (load_runtime_config().get("ops_agent_mode") or "observe").lower()
            except Exception:
                desired = "observe"
            if desired not in ("observe", "normal"):
                desired = "observe"

            # Restart our owned instance if the configured mode changed.
            if proc is not None and proc.poll() is None and desired != current_mode:
                log.info("ops_agent mode changed %s -> %s — restarting", current_mode, desired)
                try:
                    proc.terminate()
                    proc.wait(timeout=10)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                proc = None
                current_mode = None

            # If we don't own an instance, check if an external one is running.
            if proc is None and _ops_agent_already_running():
                log.info("ops_agent supervisor: taking over external instance")
                _terminate_external_ops_agent()
                time.sleep(2)
                # If still locked (e.g. external process didn't terminate yet), do not spawn to avoid collision
                if _ops_agent_already_running():
                    time.sleep(15)
                    continue

            if proc is None or (proc is not None and proc.poll() is not None):
                if proc is not None:
                    # If proc exited with rc=0 because another instance held lock, wait before retry
                    if proc.returncode == 0 and _ops_agent_already_running():
                        proc = None
                        time.sleep(15)
                        continue
                    log.warning("ops_agent exited (rc=%s) — restarting", proc.returncode)
                args = [py, str(agent_script)]
                if desired != "normal":
                    args.append("--observe-only")
                flags = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW
                proc = subprocess.Popen(
                    args,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=flags,
                )
                current_mode = desired
                log.info("ops_agent supervisor: started pid=%s (mode=%s)", proc.pid, desired)
        except Exception as e:  # pragma: no cover - best effort supervisor
            log.error("ops_agent supervisor launch failed: %s", e)
        time.sleep(15)


# ─── OpenAI-Compatible Antigravity Gateway for Browgent & External Agents ─────

@app.get("/v1/models")
async def list_v1_models(request: Request):
    """Return available Antigravity models in standard OpenAI format."""
    import secrets

    auth_header = request.headers.get("authorization", "")
    token = auth_header.replace("Bearer ", "").strip() if auth_header.startswith("Bearer ") else ""
    expected_key = os.environ.get("ANTIGRAVITY_GATEWAY_KEY", "")
    if not expected_key or not secrets.compare_digest(token, expected_key):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")

    return {
        "object": "list",
        "data": [
            {"id": "gemini-3-flash", "object": "model", "owned_by": "antigravity"},
            {"id": "gemini-3.8-flash", "object": "model", "owned_by": "antigravity"},
            {"id": "gemini-2.5-flash", "object": "model", "owned_by": "antigravity"},
            {"id": "anti", "object": "model", "owned_by": "antigravity"},
        ]
    }


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    """
    OpenAI-compatible /v1/chat/completions proxy to Antigravity Cloud Code.
    Does NOT affect NSEBOT internal execution, shares thread-safe AntigravityClient.
    """
    import secrets

    auth_header = request.headers.get("authorization", "")
    token = auth_header.replace("Bearer ", "").strip() if auth_header.startswith("Bearer ") else ""
    expected_key = os.environ.get("ANTIGRAVITY_GATEWAY_KEY", "")
    if not expected_key or not secrets.compare_digest(token, expected_key):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    model_req = body.get("model", "gemini-3-flash")
    # Resolve aliases
    if model_req in ("anti", "default", "gemini-3.8-flash"):
        model_name = "gemini-3-flash"
    else:
        model_name = model_req

    messages = body.get("messages", [])
    if not messages:
        raise HTTPException(status_code=400, detail="messages array is required")

    system_instruction = None
    user_prompt_parts = []

    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        # Handle string content or multimodal content list
        if isinstance(content, list):
            text_items = [item.get("text", "") for item in content if isinstance(item, dict) and item.get("type") == "text"]
            content = " ".join(text_items)
        if role in ("system", "developer"):
            if system_instruction:
                system_instruction += "\n" + content
            else:
                system_instruction = content
        elif role == "user":
            user_prompt_parts.append(f"User: {content}")
        elif role == "assistant":
            user_prompt_parts.append(f"Assistant: {content}")

    full_prompt = "\n\n".join(user_prompt_parts)
    if not full_prompt and system_instruction:
        full_prompt = system_instruction
        system_instruction = None

    try:
        from src.engine.antigravity_client import get_antigravity_client
        client = get_antigravity_client()
        temperature = float(body.get("temperature", 0.7))
        max_tokens = int(body.get("max_tokens", 4096))

        raw_resp, ag_status, ag_err = client.generate_content_with_status(
            prompt=full_prompt,
            model=model_name,
            system_instruction=system_instruction,
            temperature=temperature,
            max_output_tokens=max_tokens,
        )

        if ag_status != 200 or not raw_resp:
            return JSONResponse(
                {
                    "error": {
                        "message": ag_err or "Antigravity upstream error",
                        "type": "upstream_error",
                        "code": ag_status,
                    }
                },
                status_code=ag_status if ag_status in (400, 401, 403, 429, 500, 502, 503) else 502,
            )

        import uuid
        resp_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        created_ts = int(time.time())

        return {
            "id": resp_id,
            "object": "chat.completion",
            "created": created_ts,
            "model": model_name,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": raw_resp,
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": len(full_prompt) // 4,
                "completion_tokens": len(raw_resp) // 4,
                "total_tokens": (len(full_prompt) + len(raw_resp)) // 4,
            },
        }

    except Exception as e:
        log.error("[v1/chat/completions] Gateway exception: %s", e)
        return JSONResponse(
            {"error": {"message": str(e), "type": "internal_error", "code": 500}},
            status_code=500,
        )


from src.invest.api import router as _invest_router

app.include_router(_invest_router)


@app.get("/invest", response_class=HTMLResponse)
async def invest_page():
    """Investments Module — Virtual Stocks & Mutual Funds Portfolios."""
    html_path = ROOT / "src" / "dashboard" / "invest.html"
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>invest.html not found</h1>", status_code=404)


if __name__ == "__main__":
    # Supervise-launch ops_agent so the Ops Agent Activity Log stays live
    threading.Thread(target=_supervise_ops_agent, daemon=True).start()

    port = int(os.environ.get("PORT", 8080))
    host = os.environ.get("HOST", "127.0.0.1")
    print(f"  DB: {DB_PATH}")
    print(f"  Dashboard: http://{host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level="warning")
