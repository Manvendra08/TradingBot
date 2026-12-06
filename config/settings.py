import os
from pathlib import Path

from dotenv import load_dotenv

# Load .env from project root (works whether you run from root or a subdirectory)
load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)

from datetime import datetime, timezone, timedelta
IST = timezone(timedelta(hours=5, minutes=30))

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"

# Global safeguard: Automatically redirect DB_PATH to test database when executing tests
# BUG-M1 FIX: More robust test detection - use pytest in sys.modules and
# environment variables instead of fragile sys.argv checking.
# Non-test scripts with "test_" prefix will no longer incorrectly use test DB.
import sys
_is_testing = (
    "pytest" in sys.modules or
    os.environ.get("PYTEST_CURRENT_TEST") is not None or
    os.environ.get("NSEBOT_TEST") == "1"
)
DB_PATH = DATA_DIR / "nsebot_test.db" if _is_testing else DATA_DIR / "nsebot.db"

LOG_DIR = BASE_DIR / "logs"
DATA_DIR.mkdir(exist_ok=True)
LOG_DIR.mkdir(exist_ok=True)

WATCH_NSE = ["NIFTY", "BANKNIFTY"]
WATCH_BSE = ["SENSEX"]
WATCH_MCX = ["NATURALGAS"]
WATCH_SYMBOLS = WATCH_NSE + WATCH_BSE + WATCH_MCX

FETCH_INTERVAL_MINUTES = 15

HTTP_TIMEOUT_SECONDS = 15
HTTP_MAX_RETRIES = 3
HTTP_BACKOFF_FACTOR = 2


def _optional_env(key: str, default: str | None = None) -> str | None:
    return os.environ.get(key, default)


# ── Broker Selection ────────────────────────────────────────────────────────────────────────────────────────
ACTIVE_BROKER = os.environ.get("ACTIVE_BROKER", "zerodha").lower()

# ── Dhan Credentials ────────────────────────────────────────────────────────────────────────────────────
DHAN_CLIENT_ID = _optional_env("DHAN_CLIENT_ID")
DHAN_ACCESS_TOKEN = _optional_env("DHAN_ACCESS_TOKEN")
DHAN_BASE_URL = _optional_env("DHAN_BASE_URL", "https://api.dhan.co/v2")

# ── Shoonya / Finvasia Credentials ───────────────────────────────────────────────────────────────────────
SHOONYA_USER_ID = _optional_env("SHOONYA_USER_ID")
SHOONYA_PASSWORD = _optional_env("SHOONYA_PASSWORD")
SHOONYA_TOTP_KEY = _optional_env("SHOONYA_TOTP_KEY")
SHOONYA_VENDOR_CODE = _optional_env("SHOONYA_VENDOR_CODE")
SHOONYA_API_SECRET = _optional_env("SHOONYA_API_SECRET")
SHOONYA_IMEI = _optional_env("SHOONYA_IMEI", "abc1234")

# ── Zerodha Credentials ─────────────────────────────────────────────────────────────────────────────────────────
ZERODHA_API_KEY = _optional_env("ZERODHA_API_KEY")
ZERODHA_API_SECRET = _optional_env("ZERODHA_API_SECRET")
ZERODHA_ACCESS_TOKEN = _optional_env("ZERODHA_ACCESS_TOKEN")

# ── ICICIDirect Credentials ────────────────────────────────────────────────────────────────────────────────────────
ICICI_API_KEY = _optional_env("ICICI_API_KEY")
ICICI_API_SECRET = _optional_env("ICICI_API_SECRET")
ICICI_SESSION_TOKEN = _optional_env("ICICI_SESSION_TOKEN")

# ── TradingView Credentials ───────────────────────────────────────────────────────────────────────────────────────
TV_USERNAME = _optional_env("TV_USERNAME")
TV_PASSWORD = _optional_env("TV_PASSWORD")
TV_SESSIONID = _optional_env("TV_SESSIONID")
# Set TV_DISABLE=true to skip all tvDatafeed auth attempts.
# Use this when TradingView credentials are stale or unavailable — chart data
# will come from Shoonya GetTimePriceSeries (primary) or Yahoo Finance (fallback).
TV_DISABLE: bool = os.environ.get("TV_DISABLE", "false").lower() == "true"

# ── NewsAPI.org ─────────────────────────────────────────────────────────────────────────────────────
NEWSAPI_KEY = _optional_env("NEWSAPI_KEY")

# ── Google Drive Backup ─────────────────────────────────────────────────────────────────────────────
GOOGLE_DRIVE_FOLDER_ID = _optional_env("GOOGLE_DRIVE_FOLDER_ID")


# ── Market Windows ─────────────────────────────────────────────────────────────────────────────────────────
# Dynamic MCX session close & final scan times (DST-aware: 23:30 summer, 23:55 winter)
def _get_mcx_window_times() -> tuple[str, str]:
    try:
        from src.engine.time_guards import get_mcx_close_time
        close_h, close_m = get_mcx_close_time()
        close_str = f"{close_h:02d}:{close_m:02d}"
        scan_m = close_m - 2
        scan_h = close_h
        if scan_m < 0:
            scan_m += 60
            scan_h -= 1
        scan_str = f"{scan_h:02d}:{scan_m:02d}"
        return close_str, scan_str
    except Exception:
        return "23:55", "23:53"

def _get_fno_window_times() -> tuple[str, str]:
    """Return F&O close and final scan times per SEBI CAS schedule.

    Until Dec 4, 2026: 15:40 close, 15:38 final scan.
    From Dec 7, 2026 (SEBI Circular HO/47/11/11(3)2025-MRD-POD2/I/23843/2026):
      15:45 close, 15:43 final scan (note: expiring index contracts halt at 15:30).
    """
    try:
        from datetime import date as _date
        now_d = datetime.now(IST).date()
        if now_d >= _date(2026, 12, 7):
            return "15:45", "15:43"
    except Exception:
        pass
    return "15:40", "15:38"

_mcx_close_t, _mcx_scan_t = _get_mcx_window_times()
_fno_close_t, _fno_scan_t = _get_fno_window_times()

# Format: (open_time, close_time, weekdays)  — weekdays: 0=Mon … 6=Sun
MARKET_WINDOWS = {
    "NSE_INDEX": ("09:15", _fno_close_t, [0, 1, 2, 3, 4]),  # F&O closing extended per SEBI CAS
    "BSE_INDEX": ("09:15", _fno_close_t, [0, 1, 2, 3, 4]),  # F&O closing extended per SEBI CAS
    "NSE_EQUITY": ("09:15", "15:30", [0, 1, 2, 3, 4]),
    "NFO": ("09:15", _fno_close_t, [0, 1, 2, 3, 4]),  # F&O closing extended per SEBI CAS
    "MCX_COMMODITY": (
        "09:00",
        _mcx_close_t,
        [0, 1, 2, 3, 4],
    ),
}

# ── Market Close Final Scan Times ──────────────────────────────────────────────────────────────────────────
# Scheduled 2 minutes before exchange close to allow execution window for adjustments and square-offs.
MARKET_CLOSE_SCAN_TIMES = {
    "NSE_INDEX": _fno_scan_t,
    "BSE_INDEX": _fno_scan_t,
    "NSE_EQUITY": "15:28",
    "NFO": _fno_scan_t,
    "MCX_COMMODITY": _mcx_scan_t,
}


# ── Symbol → Market Window mapping ───────────────────────────────────────────────────────────────────────
SYMBOL_MARKET = {
    "NIFTY": "NSE_INDEX",
    "BANKNIFTY": "NSE_INDEX",
    "FINNIFTY": "NSE_INDEX",
    "MIDCPNIFTY": "NSE_INDEX",
    "SENSEX": "BSE_INDEX",
    "NATURALGAS": "MCX_COMMODITY",
    "CRUDEOIL": "MCX_COMMODITY",
    "GOLD": "MCX_COMMODITY",
    "SILVER": "MCX_COMMODITY",
}

# ── Lot Sizes ────────────────────────────────────────────────────────────────────────────────────────────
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

# Default lots per trade (used as fallback when capital allocator is not active)
DEFAULT_LOTS_PER_TRADE = 10

# ── Strike Step Sizes ────────────────────────────────────────────────────────────────────────────────────────────
STRIKE_STEPS = {
    "NIFTY": 50,
    "BANKNIFTY": 100,
    "FINNIFTY": 50,
    "MIDCPNIFTY": 25,
    "SENSEX": 100,
    "NATURALGAS": 5,
    "CRUDEOIL": 50,
    "GOLD": 100,
    "SILVER": 100,
}

# ── Dhan Security IDs ────────────────────────────────────────────────────────────────────────────────────────────
DHAN_SECURITY_IDS = {
    "NIFTY": 13,
    "BANKNIFTY": 25,
    "FINNIFTY": 27,
    "MIDCPNIFTY": 442,
    "SENSEX": 51,
    # FIX #15: MCX contract IDs expire at month-end.  These IDs MUST be updated
    # manually before each monthly rollover (or automated via Dhan instrument dump).
    # Update procedure: download https://images.dhan.co/api-data/api-scrip-master.csv,
    # filter SEM_SMST_SECURITY_ID where SEM_TRADING_SYMBOL matches the near-month
    # continuous contract (e.g. NATURALGAS25JULFUT), and replace the values below.
    # Resolved via src/utils/dhan_resolver.py on 2026-07-15 (live near-month contracts):
    "NATURALGAS": 561496,  # NATURALGAS 26AUG2026 FUT  <-- updated on rollover to Aug 2026 contract
    "CRUDEOIL": 520702,  # CRUDEOIL  20JUL2026 FUT  <-- update on rollover
    "GOLD": 466583,  # GOLD      05AUG2026 FUT  <-- update on rollover
    "SILVER": 471725,  # SILVER    04SEP2026 FUT  <-- update on rollover
}
def _get_dynamic_fallback_expiry() -> str:
    from datetime import datetime
    now = datetime.now()
    if now.day > 20:
        m = now.month % 12 + 1
        y = now.year + (1 if m == 1 else 0)
        return f"{y:04d}-{m:02d}"
    return now.strftime("%Y-%m")

DHAN_FALLBACK_EXPIRIES = {
    "NATURALGAS": _get_dynamic_fallback_expiry(),
    "CRUDEOIL": _get_dynamic_fallback_expiry(),
    "GOLD": _get_dynamic_fallback_expiry(),
    "SILVER": _get_dynamic_fallback_expiry(),
}
DHAN_SEGMENTS = {
    "NIFTY": "IDX_I",
    "BANKNIFTY": "IDX_I",
    "FINNIFTY": "IDX_I",
    "MIDCPNIFTY": "IDX_I",
    "SENSEX": "BSE_IND",
    "NATURALGAS": "MCX_COMM",
    "CRUDEOIL": "MCX_COMM",
    "GOLD": "MCX_COMM",
    "SILVER": "MCX_COMM",
}

NSE_BASE_URL = "https://www.nseindia.com"
NSE_OPTION_CHAIN_URL = (
    "https://www.nseindia.com/api/option-chain-indices?symbol={symbol}"
)
NSE_EQUITY_OC_URL = "https://www.nseindia.com/api/option-chain-equities?symbol={symbol}"
NSE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/option-chain",
}

TELEGRAM_BOT_TOKEN = _optional_env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = _optional_env("TELEGRAM_CHAT_ID")
ENABLE_ZERO_SIGNAL_TELEGRAM: bool = os.environ.get("ENABLE_ZERO_SIGNAL_TELEGRAM", "false").lower() == "true"
DISCORD_WEBHOOK_URL = _optional_env("DISCORD_WEBHOOK_URL")
GEMINI_API_KEY = _optional_env("GEMINI_API_KEY")
SAMBANOVA_API_KEY = _optional_env("SAMBANOVA_API_KEY")
OPENCODE_API_KEY = _optional_env("OPENCODE_API_KEY")
NVIDIA_API_KEY = _optional_env("NVIDIA_API_KEY")
OMNIROUTER_API_KEY = _optional_env("OMNIROUTER_API_KEY")
OMNIROUTER_BASE_URL = _optional_env("OMNIROUTER_BASE_URL", "http://localhost:20128/v1")
TYPESAFE_API_KEY: str = os.getenv("TYPESAFE_API_KEY", "")

# ── Dashboard Authentication ────────────────────────────────────────────────────────────────────────────
# FIX #13: Removed insecure admin/admin defaults.
# Both vars MUST be set in .env — the dashboard will refuse to start if either
# is absent.  Set DASHBOARD_USERNAME and DASHBOARD_PASSWORD in your .env file.
DASHBOARD_USERNAME = _optional_env("DASHBOARD_USERNAME")
DASHBOARD_PASSWORD = _optional_env("DASHBOARD_PASSWORD")

# Strikes window around ATM:
# - Weekly / near expiries (DTE <= 7): ±15 strikes (default)
# - Monthly / far expiries (DTE > 7): ±30 strikes (±3000 pts on BANKNIFTY) so wide OTM wings stay inside chain
STRIKES_AROUND_ATM = int(os.environ.get("STRIKES_AROUND_ATM", "15"))
STRIKES_AROUND_ATM_MONTHLY = int(os.environ.get("STRIKES_AROUND_ATM_MONTHLY", "30"))


def get_strikes_around_atm(expiry: str | None = None, dte: int | None = None) -> int:
    """Return ATM strike radius; expands to STRIKES_AROUND_ATM_MONTHLY when DTE > 7."""
    if STRIKES_AROUND_ATM <= 0:
        return STRIKES_AROUND_ATM
    try:
        resolved_dte = dte
        if resolved_dte is None and expiry:
            exp_date = datetime.strptime(str(expiry).strip()[:10], "%Y-%m-%d").date()
            resolved_dte = (exp_date - datetime.now(IST).date()).days
        if resolved_dte is not None and resolved_dte > 7:
            return max(STRIKES_AROUND_ATM, STRIKES_AROUND_ATM_MONTHLY)
    except Exception:
        pass
    return STRIKES_AROUND_ATM

# ── Fetcher Priority ────────────────────────────────────────────────────────────────────────────────────────────
# Order in which fetchers are tried for each symbol.
FETCHER_PRIORITY = {
    "NIFTY": ["kite", "niftytrader", "shoonya", "sensibull", "dhan_headless", "nse_public", "moneycontrol"],
    "BANKNIFTY": ["kite", "niftytrader", "shoonya", "sensibull", "dhan_headless", "nse_public", "moneycontrol"],
    "FINNIFTY": ["kite", "niftytrader", "shoonya", "sensibull", "dhan_headless", "nse_public", "moneycontrol"],
    "MIDCPNIFTY": ["kite", "niftytrader", "shoonya", "sensibull", "dhan_headless", "nse_public", "moneycontrol"],
    "SENSEX": ["kite", "niftytrader", "shoonya", "sensibull", "dhan_headless", "nse_public", "moneycontrol"],
    "NATURALGAS": ["kite", "shoonya", "dhan_commodity", "moneycontrol"],
    "CRUDEOIL": ["kite", "shoonya", "dhan_commodity", "moneycontrol"],
    "GOLD": ["kite", "shoonya", "dhan_commodity", "moneycontrol"],
    "SILVER": ["kite", "shoonya", "dhan_commodity", "moneycontrol"],
}

# Order in which chart providers are tried for candles (1H, 3H)
CHART_PROVIDER_PRIORITY = ["kite", "dhan_builtup", "yfinance", "shoonya"]

LOG_LEVEL = "INFO"
LOG_ROTATION = "midnight"
LOG_BACKUP_COUNT = 30

# ── Global Anomaly Detection Defaults ─────────────────────────────────────────────────────────────────────────────
# Default fallback values when no symbol-specific override is defined in SYMBOL_THRESHOLD_OVERRIDES.
OI_SPIKE_THRESHOLD_PCT = 15.0      # % change in OI to trigger spike alert
PRICE_SPIKE_THRESHOLD_PCT = 2.0    # % change in LTP to trigger price spike
PCR_EXTREME_LOW = 0.5              # PCR below this is extreme bearish
PCR_EXTREME_HIGH = 2             # PCR above this is extreme bullish
PCR_SHIFT_THRESHOLD = 0.3          # min PCR change to trigger alert
PCR_EXTREME_SEVERITY_BAND = 0.1    # band around extremes for severity bump
IV_SPIKE_ATM_THRESHOLD = 20.0      # % IV change at ATM to trigger alert
MAX_PAIN_SHIFT_PCT = 1.0           # % of underlying price — max pain shift to trigger alert
SEVERITY_HIGH_MULT = 1.5           # multiplier for HIGH severity thresholds
SEVERITY_MED_MULT = 1.0            # multiplier for MEDIUM severity thresholds
BUILDUP_OI_MIN_PCT = 10.0          # min OI change % for buildup detection
BUILDUP_LTP_MIN_PCT = 3.0          # min LTP change % for buildup detection
OTM_STRIKE_RANGE = 3               # strikes to check for OTM unusual moves
OTM_OI_SPIKE_PCT = 20.0            # OI spike % threshold for OTM unusual
VOLUME_AGGRESSION_HIGH = 2.5       # volume multiplier for high aggression
VOLUME_AGGRESSION_LOW = 1.5        # volume multiplier for low aggression
IV_CRUSH_THRESHOLD = 15.0          # % IV drop to trigger crush alert
STRADDLE_DELTA_PCT = 5.0           # delta move % for straddle premium alert
ATM_LEG_MOVE_PCT = 2.0             # ATM premium move % for straddle
PCR_VELOCITY_WINDOW = 3            # number of snapshots to track PCR velocity
MIN_OI_THRESHOLD = 1000            # min OI for a strike to be considered
ALERT_COOLDOWN_MINUTES = 60        # don't re-alert same type within N minutes
ALERT_COOLDOWN_HIGH_MINUTES = 30   # shorter cooldown for HIGH severity
INDIVIDUAL_ALERT_MIN_SEVERITY = "LOW"  # min severity to send individual alerts
DEDUP_CLUSTER_STRIKES = 2          # cluster strikes within N steps of fired key
MAX_ANOMALIES_PER_SYMBOL = 25      # cap raw anomalies per symbol to prevent noise floods
ANOMALY_MIN_SEVERITY = "MEDIUM"    # drop LOW severity anomalies before digest

# ── Per-symbol threshold overrides ──────────────────────────────────────────────────────────────────────────────
# MCX commodities have lower absolute OI volumes than NSE indices.
# Use tighter thresholds so the engine fires on meaningful but smaller moves.
SYMBOL_THRESHOLD_OVERRIDES: dict[str, dict] = {
    # ── NSE Indices (high liquidity, huge OI — need HIGHER thresholds) ──
    "NIFTY": {
        "oi_threshold": 30.0,
        "ltp_threshold": 4.0,
        "price_spike_threshold_pct": 2.0,
        "pcr_shift_threshold": 0.30,
        "pcr_extreme_low": 0.5,
        "pcr_extreme_high": 1.8,
        "buildup_oi_min_pct": 25.0,
        "buildup_ltp_min_pct": 6.0,
        "otm_oi_spike_pct": 40.0,
        "otm_strike_range": 3,
        "max_pain_shift_pct": 0.5,
        "max_dte_expiry_sensitive": 2,
        "min_oi_threshold": 1000,
    },
    "BANKNIFTY": {
        "oi_threshold": 25.0,
        "ltp_threshold": 3.5,
        "price_spike_threshold_pct": 2.0,
        "pcr_shift_threshold": 0.25,
        "pcr_extreme_low": 0.5,
        "pcr_extreme_high": 1.8,
        "buildup_oi_min_pct": 20.0,
        "buildup_ltp_min_pct": 5.0,
        "otm_oi_spike_pct": 35.0,
        "otm_strike_range": 3,
        "max_pain_shift_pct": 0.5,
        "max_dte_expiry_sensitive": 2,
        "min_oi_threshold": 1000,
    },
    "FINNIFTY": {
        "oi_threshold": 20.0,
        "ltp_threshold": 3.0,
        "price_spike_threshold_pct": 2.0,
        "pcr_shift_threshold": 0.20,
        "pcr_extreme_low": 0.5,
        "pcr_extreme_high": 1.8,
        "buildup_oi_min_pct": 18.0,
        "buildup_ltp_min_pct": 5.0,
        "otm_oi_spike_pct": 30.0,
        "otm_strike_range": 3,
        "max_pain_shift_pct": 1.0,
        "max_dte_expiry_sensitive": 2,
        "min_oi_threshold": 1000,
    },
    "MIDCPNIFTY": {
        "oi_threshold": 18.0,
        "ltp_threshold": 3.0,
        "price_spike_threshold_pct": 2.0,
        "pcr_shift_threshold": 0.20,
        "pcr_extreme_low": 0.5,
        "pcr_extreme_high": 1.8,
        "buildup_oi_min_pct": 15.0,
        "buildup_ltp_min_pct": 4.0,
        "otm_oi_spike_pct": 25.0,
        "otm_strike_range": 3,
        "max_pain_shift_pct": 1.0,
        "max_dte_expiry_sensitive": 2,
        "min_oi_threshold": 1000,
    },
    "SENSEX": {
        "oi_threshold": 28.0,
        "ltp_threshold": 4.0,
        "price_spike_threshold_pct": 2.0,
        "pcr_shift_threshold": 0.28,
        "pcr_extreme_low": 0.5,
        "pcr_extreme_high": 1.8,
        "buildup_oi_min_pct": 22.0,
        "buildup_ltp_min_pct": 6.0,
        "otm_oi_spike_pct": 38.0,
        "otm_strike_range": 3,
        "max_pain_shift_pct": 0.5,
        "max_dte_expiry_sensitive": 2,
        "min_oi_threshold": 1000,
    },
    # ── MCX Commodities (lower liquidity, different volatility profiles) ──
    # Restructured: Using custom PCR extremes, DTE sensitive bounds, and price spike limits to avoid alert spam
    "NATURALGAS": {
        "oi_threshold": 10.0,                 # very volatile, low OI — tightest
        "ltp_threshold": 4.0,
        "price_spike_threshold_pct": 4.0,      # Natural Gas moves 4% intraday routinely
        "pcr_shift_threshold": 0.20,           # PCR shift raised from 0.10 to 0.20 to avoid noise
        "pcr_extreme_low": 0.3,                # swings naturally lower
        "pcr_extreme_high": 2.2,               # swings naturally higher
        "buildup_oi_min_pct": 10.0,
        "buildup_ltp_min_pct": 3.0,
        "otm_oi_spike_pct": 15.0,
        "otm_strike_range": 5,                 # Spaced by 1 rupee, need wider OTM range check
        "max_pain_shift_pct": 2.0,
        "max_dte_expiry_sensitive": 5,        # monthly commodity contracts: allow IV/straddle check up to 10 DTE
        "min_oi_threshold": 150,               # Commodity options are thin; lower from 1000 to 150
        "min_vol_aggressive": 500,
        "min_oi_delta": 50,
        "volume_aggression_high": 2.5,
        "volume_aggression_low": 1.5,
    },
    "CRUDEOIL": {
        "oi_threshold": 15.0,
        "ltp_threshold": 5.0,
        "price_spike_threshold_pct": 3.0,
        "pcr_shift_threshold": 0.15,
        "pcr_extreme_low": 0.4,
        "pcr_extreme_high": 2.0,
        "buildup_oi_min_pct": 12.0,
        "buildup_ltp_min_pct": 4.0,
        "otm_oi_spike_pct": 20.0,
        "otm_strike_range": 5,
        "max_pain_shift_pct": 1.0,
        "max_dte_expiry_sensitive": 10,
        "min_oi_threshold": 150,
        "min_vol_aggressive": 500,
        "min_oi_delta": 50,
        "volume_aggression_high": 2.5,
        "volume_aggression_low": 1.5,
    },
    "GOLD": {
        "oi_threshold": 20.0,
        "ltp_threshold": 5.0,
        "price_spike_threshold_pct": 2.5,
        "pcr_shift_threshold": 0.20,
        "pcr_extreme_low": 0.4,
        "pcr_extreme_high": 2.0,
        "buildup_oi_min_pct": 15.0,
        "buildup_ltp_min_pct": 5.0,
        "otm_oi_spike_pct": 25.0,
        "otm_strike_range": 4,
        "max_pain_shift_pct": 1.0,
        "max_dte_expiry_sensitive": 10,
        "min_oi_threshold": 100,
        "min_vol_aggressive": 200,
        "min_oi_delta": 20,
        "volume_aggression_high": 2.5,
        "volume_aggression_low": 1.5,
    },
    "SILVER": {
        "oi_threshold": 18.0,
        "ltp_threshold": 4.5,
        "price_spike_threshold_pct": 2.5,
        "pcr_shift_threshold": 0.18,
        "pcr_extreme_low": 0.4,
        "pcr_extreme_high": 2.0,
        "buildup_oi_min_pct": 14.0,
        "buildup_ltp_min_pct": 4.5,
        "otm_oi_spike_pct": 22.0,
        "otm_strike_range": 4,
        "max_pain_shift_pct": 1.0,
        "max_dte_expiry_sensitive": 10,
        "min_oi_threshold": 150,
        "min_vol_aggressive": 300,
        "min_oi_delta": 30,
        "volume_aggression_high": 2.5,
        "volume_aggression_low": 1.5,
    },
}


def get_symbol_thresholds(symbol: str) -> dict:
    """Return threshold overrides for the given symbol, or empty dict for defaults."""
    base = symbol.upper().split()[0]
    return SYMBOL_THRESHOLD_OVERRIDES.get(base, {})

def _safe_int_env(key: str, default: int) -> int:
    try:
        return int(os.environ.get(key, str(default)))
    except (ValueError, TypeError):
        return default


def _safe_float_env(key: str, default: float) -> float:
    try:
        return float(os.environ.get(key, str(default)))
    except (ValueError, TypeError):
        return default


# Research mode: True = EXPERIMENTAL trades allowed; False = CORE only
PAPER_RESEARCH_MODE = os.environ.get("PAPER_RESEARCH_MODE", "false").lower() == "true"

# Trade decision thresholds — CORE (high-quality setups)
MIN_CONFIDENCE_CORE = 70
MIN_ENTRY_QUALITY_CORE = 60
MIN_TREND_ALIGNMENT_CORE = 70
MIN_REGIME_SCORE_CORE = 60
# High-confidence bypass: when OI confidence >= this, trend alignment check is relaxed
# to MIN_TREND_ALIGNMENT_CORE * 0.6 (allows entries in choppy markets with strong OI conviction)
HIGH_CONFIDENCE_BYPASS_THRESHOLD = 90
HEAVYWEIGHT_THRESHOLDS = {
    "NIFTY": 0.30,
    "BANKNIFTY": 0.60,
}


# Trade decision thresholds — EXPERIMENTAL (research / marginal setups)
MIN_CONFIDENCE_EXPERIMENTAL = 50
MIN_ENTRY_QUALITY_EXPERIMENTAL = 40

# Reversal trade: higher confidence bar
REVERSAL_MIN_CONFIDENCE = 75

# ── Contra (Counter-Trend) Trade Settings ───────────────────────────────────────────
# Contra trades fire when the verdict opposes a strong directional broader trend
# but has enough confirming evidence (consecutive scans, PCR divergence) to justify
# fading the trend.  These are inherently higher-risk than trend-continuation setups.
CONTRA_ENABLED = os.environ.get("CONTRA_ENABLED", "true").lower() == "true"
CONTRA_MIN_CONFIDENCE = _safe_int_env("CONTRA_MIN_CONFIDENCE", 75)
CONTRA_CONFIRM_SCANS = _safe_int_env("CONTRA_CONFIRM_SCANS", 2)
CONTRA_MAX_LOOKBACK = _safe_int_env("CONTRA_MAX_LOOKBACK", 6)
# Allowed regimes for contra trades. Empty set = allow all regimes.
_contra_regimes_env = os.environ.get("CONTRA_ALLOWED_REGIMES", "TRENDING_UP,TRENDING_DOWN")
CONTRA_ALLOWED_REGIMES: set[str] = {
    r.strip() for r in _contra_regimes_env.split(",") if r.strip()
}
CONTRA_REQUIRE_DIVERGENCE = os.environ.get("CONTRA_REQUIRE_DIVERGENCE", "false").lower() == "true"
CONTRA_PCR_MOVE = _safe_float_env("CONTRA_PCR_MOVE", 0.08)
CONTRA_MIN_SCORE = _safe_int_env("CONTRA_MIN_SCORE", 45)
CONTRA_RISK_SCALE = _safe_float_env("CONTRA_RISK_SCALE", 0.5)
CONTRA_SL_SCALE = _safe_float_env("CONTRA_SL_SCALE", 0.75)
CONTRA_MAX_PER_DAY = _safe_int_env("CONTRA_MAX_PER_DAY", 2)

# Tiered Gates Architecture (Option A) — Composite Scoring Profiles
TIERED_GATES_ENABLED = os.environ.get("TIERED_GATES_ENABLED", "true").lower() == "true"

TIERED_GATES_PROFILES = {
    "MCX_COMMODITY": {
        "composite_threshold": 55.0,
        "weights": {
            "entry_quality": 0.35,
            "trend": 0.35,
            "regime": 0.30,
            "heavyweight_alignment": 0.0,
        },
        "floors": {
            "entry_quality": 40.0,
            "trend": 20.0,
            "regime": 15.0,
            "heavyweight_alignment": 0.0,
        },
        "confidence_scaling_step": 5.0,
        "confidence_scaling_reduction": 2.0,
    },
    "DEFAULT": {
        "composite_threshold": 62.0,
        "weights": {
            "entry_quality": 0.25,
            "trend": 0.35,
            "regime": 0.30,
            "heavyweight_alignment": 0.10,
        },
        "floors": {
            "entry_quality": 40.0,
            "trend": 30.0,
            "regime": 20.0,
            "heavyweight_alignment": 0.0,
        },
        "confidence_scaling_step": 5.0,
        "confidence_scaling_reduction": 1.5,
    },
}


def get_tiered_gates_profile(symbol: str) -> dict:
    """Return the symbol-class specific Tiered Gates profile."""
    from config.symbol_classes import get_symbol_class
    sym_class = get_symbol_class(symbol)
    if sym_class == "MCX_COMMODITY":
        return TIERED_GATES_PROFILES["MCX_COMMODITY"]
    return TIERED_GATES_PROFILES["DEFAULT"]


# Risk engine — applies to paper trading too (overtrading distorts results)
MAX_OPEN_TRADES_PER_SYMBOL = 5
MAX_OPEN_TRADES_TOTAL = 20
MAX_TRADES_PER_SYMBOL_PER_DAY = 10
MAX_DAILY_LOSS_RUPEES = 250000
LOSS_COOLDOWN_MINUTES = 60


# ── Trend-Based Trading Logic ──────────────────────────────────────────────────────────────────────────────────────
# Mode: "conservative" | "balanced" | "aggressive" | "hybrid"
TREND_FILTER_MODE = "hybrid"

# Minimum non-fallback scan summaries required before any trend-based trade
# fires for a symbol. Prevents new symbols from getting TRIGGERED_CORE with
# zero trend validation. (#6)
TREND_MIN_SCANS = 3

# Trend persistence: fraction of last N scans that must agree (0.0-1.0)
TREND_CONSISTENCY_THRESHOLD = 0.6

# Momentum scoring: 0-100 score threshold to trigger trade
# Used as the momentum fallback gate in hybrid mode (#7)
MOMENTUM_SCORE_THRESHOLD = 75

# ── Regime Detection ──────────────────────────────────────────────────────────────────────────────────────────────
# Thresholds for the explicit RANGE classification branch (#10).
# A session where abs(price_change_pct) < MAX_CHANGE and
# price_range_pct < MAX_RANGE is classified as RANGE rather than NO_TRADE.
REGIME_RANGE_MAX_CHANGE_PCT = 0.5  # % half-session price drift
REGIME_RANGE_MAX_RANGE_PCT = 1.5  # % high-low range over session

# ── Trade Plan ──────────────────────────────────────────────────────────────────────────────────────────────────
# Maximum strike-steps between current underlying and support/resistance
# before the level is considered "too far" and ATM is used instead (#13)
MAX_LEVEL_DISTANCE_STEPS = 3

# Timeframe Strategy Settings
TIMEFRAME_OI_MIN_DIFF_PCT = 0.005  # 0.5% of base side's previous OI

TF_CANDLE_BODY_MIN_RATIO = 0.45
TF_CANDLE_CLOSE_POSITION_LONG = 0.65  # close must be in top 35%
TF_CANDLE_CLOSE_POSITION_SHORT = 0.35  # close must be in bottom 35%
TF_BREAKOUT_RANGE_PCT = 0.25  # 25% of prev candle range
TF_BREAKOUT_CMP_CAP_PCT = 0.002  # 0.2% of CMP
TF_EXHAUSTION_HARD_BLOCK = 4  # block at 4+ with weak OI
TF_REENTRY_COOLDOWN_BARS = 1  # wait 1 3H bar after SL
TF_CONTINUATION_OI_MULTIPLIER = 2.0  # 2x OI threshold for non-reversal entries


# ── Transaction Cost Model ──────────────────────────────────────────────────────────────────────────────────────────
# Per-trade round-trip costs in rupees (both legs combined).
# STT rates are approximate based on NSE/MCX exchange circulars.
# Options STT: 0.0625% of sell-side premium turnover (NSE)
# Futures STT: 0.01% of turnover (NSE/MCX)
# Brokerage: flat ₹20 per trade (Zerodha/Dhan/Shoonya typical)
TRANSACTION_COSTS = {
    "OPTIONS": {
        "flat_brokerage": 20.0,
        "stt_pct_turnover": 0.000625,  # 0.0625% of sell-side premium turnover
    },
    "FUTURES": {
        "flat_brokerage": 20.0,
        "stt_pct_turnover": 0.0001,  # 0.01% of futures turnover
    },
}


# ── AI Brain Settings ─────────────────────────────────────────────────────────────────────────────────────────────────
# Controls how the AI verdict influences trade decisions.
#   advisory   — AI verdict logged and displayed, but does NOT change trade outcomes
#   empirical  — Empirical boost based on pattern history (ADR-007 v2)
#   full       — AI can both promote (empirical) and veto trade decisions (post-Tier-2 only)
AI_DECISION_MODE = os.environ.get("AI_DECISION_MODE", "empirical")

# Minimum AI confidence to influence trade decisions (boost/veto) - kept for backward compatibility
AI_MIN_CONFIDENCE_BOOST = int(os.environ.get("AI_MIN_CONFIDENCE_BOOST", "80"))
AI_MIN_CONFIDENCE_VETO = int(os.environ.get("AI_MIN_CONFIDENCE_VETO", "85"))

# ── ADR-007: AI role redesign ──
EMP_BOOST_MIN_TRADES = int(os.environ.get("EMP_BOOST_MIN_TRADES", "20"))
EMP_BOOST_MIN_WINRATE = float(os.environ.get("EMP_BOOST_MIN_WINRATE", "0.60"))
ML_PREDICTOR_MODE = os.environ.get("ML_PREDICTOR_MODE", "shadow")          # off | shadow | live (live gated by §7)
LLM_ENRICHMENT_ASYNC = os.environ.get("LLM_ENRICHMENT_ASYNC", "false").lower() == "true"
LLM_ENRICH_TIMEOUT_S = int(os.environ.get("LLM_ENRICH_TIMEOUT_S", "120"))
AUTOPSY_ENABLED = os.environ.get("AUTOPSY_ENABLED", "true").lower() == "true"
AUTOPSY_TIME_IST = os.environ.get("AUTOPSY_TIME_IST", "23:45")

# Whether to call AI exit advisor for open trades during each scan
AI_EXIT_ADVISOR_ENABLED = (
    os.environ.get("AI_EXIT_ADVISOR_ENABLED", "false").lower() == "true"
)

# Disable LLM enrichment entirely when quota is exhausted or to reduce API calls
# Set to True to skip all Gemini/Groq/OpenRouter calls
DISABLE_LLM_ENRICHMENT = (
    os.environ.get("DISABLE_LLM_ENRICHMENT", "false").lower() == "true"
)

# Cap completion tokens — prevents OpenRouter 402 "can only afford N" on default 65k max_tokens
LLM_MAX_TOKENS_LIVE = int(os.environ.get("LLM_MAX_TOKENS_LIVE", "4096"))
LLM_MAX_TOKENS_FORMATTING = int(os.environ.get("LLM_MAX_TOKENS_FORMATTING", "1024"))
LLM_MAX_TOKENS_EOD = int(os.environ.get("LLM_MAX_TOKENS_EOD", "4096"))

# ── MCX Commodity Confidence Floor ───────────────────────────────────────────────────────────────────────────────────
# MCX OI data is thinner than NSE index — a 10-contract CE spike can look
# significant on a percentage basis but carries little actual market conviction.
# Set a higher minimum confidence for MCX trades to filter out low-signal setups.
# 72 chosen: above the NSE core floor (70) but below reversal threshold (75),
# ensuring MCX entries require meaningful OI confluence without being too restrictive.
MCX_MIN_CONFIDENCE = int(os.environ.get("MCX_MIN_CONFIDENCE", "72"))
MCX_SYMBOLS = frozenset({"NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"})

# ── Decision Pipeline Settings ────────────────────────────────────────────────────────────────────────────────────────
PIPELINE_SHORT_CIRCUIT = os.environ.get("PIPELINE_SHORT_CIRCUIT", "false").lower() == "true"
ENTRY_QUALITY_MIN_SCORE_TF = int(os.environ.get("ENTRY_QUALITY_MIN_SCORE_TF", "40"))
TREND_ALIGNMENT_MIN_SCORE_TF = int(os.environ.get("TREND_ALIGNMENT_MIN_SCORE_TF", "35"))
DECISION_AUDIT_ENABLED = os.environ.get("DECISION_AUDIT_ENABLED", "true").lower() == "true"
DECISION_AUDIT_RETENTION_DAYS = int(os.environ.get("DECISION_AUDIT_RETENTION_DAYS", "90"))

# ── NATURALGAS strategy ──
NG_STRATEGY_ENABLED = _optional_env("NG_STRATEGY_ENABLED", "false").lower() == "true"
NG_FUT_ONLY = True                                             # hard, not configurable
PARITY_MAX_STALENESS_SEC = 300
PARITY_DEV_ENTRY_PCT = 0.45        # placeholder; overwritten by §5 calibration
PARITY_DEV_MAX_ENTRY_PCT = 2.0      # max safe deviation; > 2% indicates roll/shock, not mean-reversion
PARITY_DEV_STOP_MULT = 2.0         # stop = entry deviation × this
MAX_NG_PARITY_SL_POINTS = 5.0      # hard ceiling on stop loss in points (prevents 20-30 pt blowouts)
MIN_NG_PARITY_SL_POINTS = 1.5      # floor on stop loss in points
NG_MIN_DTE_ENTRY = 3               # block new parity entries when DTE <= 3 (rollover / tender period)
PARITY_FORCE_FLAT_IST = "17:30"
MOMENTUM_ENTRY_START_IST = "18:00"
MOMENTUM_NO_ENTRY_AFTER_IST = "23:00"
NG_WEEKEND_FLAT = True             # no NG position past Fri 23:00
EIA_MIN_SURPRISE_BCF = 15
EIA_NO_TRADE_BAND_BCF = 5
EIA_TIME_STOP_IST = "21:30"
NG_MAX_POSITIONS = 1               # one NG position at a time, all regimes
NG_RISK_PCT_PER_TRADE = 2          # % of capital

# ── Weather Intelligence (Phase 5) ────────────────────────────────────────────
WEATHER_SIGNAL_ENABLED = _optional_env("WEATHER_SIGNAL_ENABLED", "true").lower() == "true"
WEATHER_Z_SIGNAL = float(_optional_env("WEATHER_Z_SIGNAL", "1.5"))
WEATHER_Z_PARITY_GUARD = float(_optional_env("WEATHER_Z_PARITY_GUARD", "2.0"))
WEATHER_SIGNAL_MAX_AGE_H = float(_optional_env("WEATHER_SIGNAL_MAX_AGE_H", "4.0"))
WEATHER_PARITY_LOCKOUT_MIN = float(_optional_env("WEATHER_PARITY_LOCKOUT_MIN", "60.0"))
