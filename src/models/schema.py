"""
SQLite schema + lightweight data-access helpers.
Tables:
  option_chain_snapshots  — raw per-strike OC data, 15-min cadence
  underlying_price        — spot price per symbol per snapshot
  anomaly_alerts          — fired alert log
  alert_dedup             — deduplication tracker

B8 fix: scan_summaries gains is_fallback column; stale-price rows tagged at insert.
B10 fix: insert_paper_trade uses INSERT OR IGNORE on signal_key to prevent duplicate
         trade rows on pipeline retry after crash.
P3 fix (#14): get_today_scan_count() now uses IST midnight (UTC+05:30) as the
  day boundary instead of UTC midnight. A trade at 00:30 UTC (06:00 IST) on a
  new IST calendar day was previously counted in the prior day's quota.

Autopsy fix 4: close_paper_trade() and close_live_trade() now deduct
  transaction costs before writing pnl_rupees. Costs are modelled per
  instrument class via _calc_transaction_costs():
    Options: STT 0.0625% of sell-side turnover + ₹20 brokerage + ₹5 exchange
    Futures: STT 0.01% of sell-side turnover  + ₹20 brokerage + ₹5 exchange
  gross_pnl_rupees (pre-cost) is preserved in memory so callers can log it;
  pnl_rupees written to DB is always the net (post-cost) figure.
  The schema does NOT add a gross_pnl_rupees column to avoid a migration — the
  column can be added later when historical comparison is required.
"""

import contextlib
import json
import logging
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from config.settings import DB_PATH, LOT_SIZES

log = logging.getLogger(__name__)

_IST = timezone(timedelta(hours=5, minutes=30))

DDL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS option_chain_snapshots (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    fetched_at      TEXT NOT NULL,          -- ISO8601 UTC
    symbol          TEXT NOT NULL,
    expiry          TEXT NOT NULL,          -- YYYY-MM-DD
    strike          REAL NOT NULL,
    option_type     TEXT NOT NULL,          -- CE | PE
    ltp             REAL,
    ltp_change_pct  REAL,
    oi              INTEGER,
    oi_change_pct   REAL,
    oi_change       INTEGER,
    volume          INTEGER,
    iv              REAL,
    bid             REAL,
    ask             REAL,
    delta           REAL,
    underlying_price REAL,
    fetcher_source  TEXT                    -- dhan | nse_public | upstox
);

CREATE INDEX IF NOT EXISTS idx_oc_symbol_time
    ON option_chain_snapshots (symbol, fetched_at);
CREATE INDEX IF NOT EXISTS idx_oc_strike_type
    ON option_chain_snapshots (symbol, strike, option_type, fetched_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_oc_snap
    ON option_chain_snapshots (fetched_at, symbol, expiry, strike, option_type);

CREATE TABLE IF NOT EXISTS underlying_price (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    fetched_at  TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    price       REAL NOT NULL,
    pct_change  REAL                        -- vs previous snapshot
);

CREATE INDEX IF NOT EXISTS idx_up_symbol_time
    ON underlying_price (symbol, fetched_at);

CREATE TABLE IF NOT EXISTS anomaly_alerts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    fired_at        TEXT NOT NULL,
    symbol          TEXT NOT NULL,
    alert_type      TEXT NOT NULL,
    strike          REAL,
    option_type     TEXT,
    expiry          TEXT,
    detail_json     TEXT,
    telegram_sent   INTEGER DEFAULT 0,
    severity        TEXT    DEFAULT 'LOW',   -- HIGH | MEDIUM | LOW
    digest_id       TEXT                     -- groups alerts fired in same scan
);

CREATE TABLE IF NOT EXISTS alert_dedup (
    dedup_key       TEXT PRIMARY KEY,
    last_fired_at   TEXT NOT NULL,
    severity        TEXT DEFAULT 'LOW'
);

CREATE TABLE IF NOT EXISTS snapshot_baseline (
    symbol          TEXT PRIMARY KEY,
    last_symbol_at  TEXT NOT NULL           -- ISO UTC timestamp of last symbol switch
);

CREATE TABLE IF NOT EXISTS paper_trades (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    opened_at           TEXT NOT NULL,
    closed_at           TEXT,
    symbol              TEXT NOT NULL,
    expiry              TEXT,
    verdict_label       TEXT,
    side                TEXT DEFAULT 'BUY',
    option_type         TEXT NOT NULL,      -- CE | PE | FUT
    strike              REAL,
    entry_underlying    REAL NOT NULL,      -- spot/futures price at entry
    exit_underlying     REAL,               -- spot/futures price at exit
    entry_premium       REAL,               -- option premium at entry (for options)
    exit_premium        REAL,               -- option premium at exit (for options)
    sl_underlying       REAL,               -- SL in underlying terms
    initial_sl_underlying REAL,       -- Initial SL at entry (R-multiple baseline)
    config_version      INTEGER,            -- Decision matrix config version
    target_underlying   REAL,               -- Target in underlying terms
    sl_premium          REAL,               -- SL in premium terms (for options)
    target_premium      REAL,               -- Target in premium terms (for options)
    lots                INTEGER DEFAULT 1,  -- number of lots traded
    pnl_points          REAL DEFAULT 0,     -- P&L in points (legacy)
    pnl_rupees          REAL DEFAULT 0,     -- P&L in ₹ net of transaction costs
    status              TEXT NOT NULL,      -- OPEN | CLOSED_TARGET | CLOSED_SL | CLOSED_MANUAL
    reason              TEXT,                -- entry reason (decision_reason at open time)
    exit_reason         TEXT,                -- exit reason (set at close)
    digest_id           TEXT,
    signal_key          TEXT UNIQUE,
    pyramid_level       INTEGER DEFAULT 1,
    max_favorable_r     REAL DEFAULT 0,
    trade_status        TEXT DEFAULT 'TRIGGERED_CORE',
    setup_type          TEXT,
    decision_reason     TEXT,
    confidence_score    INTEGER,
    entry_quality_score INTEGER,
    trend_alignment_score INTEGER,
    regime_score        INTEGER,
    entry_dev_pct       REAL,
    leg_group_id        TEXT,
    tranche_index       INTEGER DEFAULT 0,
    snapshot_id         TEXT,
    ai_model_name       TEXT
);

CREATE INDEX IF NOT EXISTS idx_paper_symbol_status
    ON paper_trades (symbol, status, opened_at);

CREATE TABLE IF NOT EXISTS sentinel_scan_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    symbol TEXT NOT NULL,
    source TEXT,
    underlying_price REAL,
    expiry TEXT,
    total_strikes INTEGER,
    zero_ltp_strikes INTEGER,
    zero_oi_strikes INTEGER,
    llm_action TEXT,
    llm_instrument TEXT,
    snapshot_id TEXT,
    flags TEXT,
    flag_count INTEGER DEFAULT 0,
    report_mode TEXT
);

CREATE TABLE IF NOT EXISTS sentinel_incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    symbol TEXT NOT NULL,
    severity TEXT NOT NULL,
    summary TEXT NOT NULL,
    root_cause TEXT NOT NULL,
    recommended_action TEXT NOT NULL,
    action_executed INTEGER DEFAULT 0,
    diagnostics_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scan_summaries (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol                 TEXT NOT NULL,
    expiry                 TEXT,
    fetched_at             TEXT NOT NULL,
    digest_id              TEXT,
    underlying             REAL,
    atm_strike             REAL,
    total_ce_oi            INTEGER,
    total_pe_oi            INTEGER,
    ce_oi_change           INTEGER,
    pe_oi_change           INTEGER,
    pcr                    REAL,
    max_pain               REAL,
    support                REAL,
    resistance             REAL,
    verdict_label          TEXT,
    confidence             INTEGER,
    candle_1h              TEXT,
    candle_3h              TEXT,
    top_signal_type        TEXT,
    top_signal_strike      REAL,
    top_signal_option_type TEXT,
    top_signal_severity    TEXT,
    top_signal_oi_pct      REAL,
    trend_bias             TEXT,
    trend_strength         INTEGER,
    market_regime          TEXT,
    is_fallback            INTEGER DEFAULT 0,  -- B8: 1 when underlying is a stale fallback value
    created_at             TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_scan_summaries_symbol_time
    ON scan_summaries (symbol, fetched_at DESC);

CREATE TABLE IF NOT EXISTS broker_configs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    api_key             TEXT,
    api_secret          TEXT,
    access_token        TEXT,
    request_token       TEXT,
    totp_secret         TEXT,
    kill_switch_active  INTEGER DEFAULT 0,
    last_login_date     TEXT
);

CREATE TABLE IF NOT EXISTS live_trades (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    opened_at           TEXT NOT NULL,
    closed_at           TEXT,
    symbol              TEXT NOT NULL,
    expiry              TEXT,
    verdict_label       TEXT,
    side                TEXT DEFAULT 'BUY',
    option_type         TEXT NOT NULL,      -- CE | PE | FUT
    strike              REAL,
    entry_underlying    REAL NOT NULL,      -- spot/futures price at entry
    exit_underlying     REAL,               -- spot/futures price at exit
    entry_premium       REAL,               -- option premium at entry (for options)
    exit_premium        REAL,               -- option premium at exit (for options)
    sl_underlying       REAL,               -- SL in underlying terms
    initial_sl_underlying REAL,       -- Initial SL at entry (R-multiple baseline)
    config_version      INTEGER,            -- Decision matrix config version
    target_underlying   REAL,               -- Target in underlying terms
    sl_premium          REAL,               -- SL in premium terms (for options)
    target_premium      REAL,               -- Target in premium terms (for options)
    lots                INTEGER DEFAULT 1,  -- number of lots traded
    pnl_points          REAL DEFAULT 0,
    pnl_rupees          REAL DEFAULT 0,     -- net of transaction costs
    status              TEXT NOT NULL,      -- OPEN | CLOSED_TARGET | CLOSED_SL | CLOSED_MANUAL | SHADOW | REJECTED
    reason              TEXT,
    digest_id           TEXT,
    signal_key          TEXT UNIQUE,
    pyramid_level       INTEGER DEFAULT 1,
    max_favorable_r     REAL DEFAULT 0,
    broker_order_id     TEXT,
    exit_order_id       TEXT,
    gtt_order_id        TEXT,
    broker_status       TEXT,               -- OPEN, REJECTED, COMPLETE, CANCELLED
    broker_message      TEXT,
    exit_mode           TEXT,               -- GTT | POLL
    trade_status        TEXT DEFAULT 'TRIGGERED_CORE',
    trade_mode          TEXT DEFAULT 'LIVE', -- LIVE | SHADOW
    setup_type          TEXT,
    decision_reason     TEXT,
    confidence_score    INTEGER,
    entry_quality_score INTEGER,
    trend_alignment_score INTEGER,
    regime_score        INTEGER,
    entry_dev_pct       REAL,
    snapshot_id         TEXT,
    ai_model_name       TEXT
);

CREATE INDEX IF NOT EXISTS idx_live_symbol_status
    ON live_trades (symbol, status, opened_at);

CREATE INDEX IF NOT EXISTS idx_live_trades_status
    ON live_trades (status);

CREATE INDEX IF NOT EXISTS idx_live_trades_status_setup_type
    ON live_trades (status, setup_type);

CREATE TABLE IF NOT EXISTS daily_equity_peaks (
    date            TEXT NOT NULL,
    mode            TEXT NOT NULL,
    peak_equity     REAL NOT NULL,
    PRIMARY KEY (date, mode)
);

-- AI Intelligence: pattern insights cache (Phase 1)
CREATE TABLE IF NOT EXISTS ai_pattern_insights (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern_name    TEXT NOT NULL,
    pattern_type    TEXT NOT NULL,
    sample_size     INTEGER,
    win_rate        REAL,
    avg_pnl         REAL,
    best_conditions TEXT,
    recommendation  TEXT,
    discovered_at   TEXT DEFAULT CURRENT_TIMESTAMP,
    expires_at      TEXT
);

CREATE TABLE IF NOT EXISTS decision_audit (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp       TEXT NOT NULL,
    engine          TEXT NOT NULL,       -- CORE_OI | TIMEFRAME
    symbol          TEXT NOT NULL,
    direction       TEXT,                -- LONG | SHORT | NULL
    action          TEXT NOT NULL,       -- TRADE | SKIP
    signal_score    REAL,
    rule_passed     INTEGER,
    ai_score        REAL,
    ai_agrees       INTEGER,
    entry_quality   REAL,
    trend_score     REAL,
    regime_score    REAL,
    risk_passed     INTEGER,
    risk_sub_check  TEXT,
    block_step      TEXT,                -- First failing step name (NULL if TRADE)
    block_reason    TEXT,
    trail_json      TEXT,                -- Full list[StepResult] as JSON
    trade_id        INTEGER,             -- FK to paper_trades.id (NULL if SKIP)
    bar_end_utc     TEXT,
    scan_fetched_at TEXT,
    -- TFSS v4 audit fields (plan §4.9)
    core_origin_verdict    TEXT,          -- Original Core verdict (e.g. GO_LONG, Long Buildup)
    core_execution_intent  TEXT,          -- TFSS resolved side (SELL_PE / SELL_CE / empty)
    primary_trigger        TEXT,          -- Selected exit trigger
    persistence_source     TEXT,          -- native_5scan / empty
    persistence_agreeing_count INTEGER,   -- 3-5 agreeing scans
    composite_score        REAL,          -- Tiered Gates composite score
    composite_threshold    REAL           -- Tiered Gates effective threshold
);

CREATE INDEX IF NOT EXISTS idx_da_symbol_ts ON decision_audit(symbol, timestamp);
CREATE INDEX IF NOT EXISTS idx_da_action ON decision_audit(action, engine);

CREATE TABLE IF NOT EXISTS ng_parity_log (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,             -- IST ISO
    nymex_last REAL, usdinr REAL, fair_value REAL,
    mcx_last REAL, dev_pct REAL,
    nymex_age_sec INTEGER, fx_age_sec INTEGER, mcx_age_sec INTEGER,
    mcx_src TEXT, fx_src TEXT, nymex_src TEXT,
    regime TEXT,                  -- PARITY/MOMENTUM/EVENT/BLOCKED
    valid INTEGER
);

CREATE TABLE IF NOT EXISTS eia_consensus (
    report_date TEXT PRIMARY KEY, -- Thursday date
    consensus_bcf REAL,           -- expected build(+)/draw(-)
    actual_bcf REAL,              -- filled post-release
    surprise_bcf REAL,
    five_year_avg_bcf REAL,       -- 5-year average injection/draw for the week
    five_year_total_bcf REAL,     -- 5-year average total working gas level
    surplus_vs_5yr_bcf REAL,      -- actual inventory minus 5-year average
    surplus_vs_5yr_pct REAL,      -- percentage difference vs 5-year average
    total_storage_bcf REAL,       -- total working gas in storage (Lower 48)
    year_ago_bcf REAL,            -- inventory level one year ago
    pct_change_yrago REAL,        -- percentage change vs year ago
    prior_week_revised_bcf REAL,  -- revised delta for prior week if any
    prior_week_revision_flag INTEGER DEFAULT 0,
    seasonal_regime TEXT,         -- INJECTION / WITHDRAWAL / SHOULDER
    macro_stance TEXT,            -- BULLISH_TIGHTENING / BEARISH_LOOSENING / NEUTRAL_BALANCED
    stance_summary TEXT,          -- Executive fundamental summary persisting between releases
    key_levels_json TEXT,         -- Fibonacci & technical resistance/support levels
    valid_until TEXT,             -- Validity window ending at next Thursday release
    fetched_at TEXT, source TEXT
);

CREATE TABLE IF NOT EXISTS ng_weather_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,                   -- IST ISO
    source TEXT NOT NULL,               -- open-meteo-gfs / open-meteo-ecmwf / nws
    hdd_15d REAL,                       -- population-weighted 15-day HDD sum
    cdd_15d REAL,                       -- population-weighted 15-day CDD sum
    delta_hdd REAL,                     -- revision vs previous run (same source)
    delta_cdd REAL,
    zscore REAL,                        -- revision z vs trailing 30 runs (seasonal-aware)
    gulf_storm_active INTEGER,          -- 1 = active Gulf tropical system
    valid INTEGER                       -- 1 = successful fetch
);

CREATE INDEX IF NOT EXISTS idx_nwr_ts ON ng_weather_runs(ts);
CREATE INDEX IF NOT EXISTS idx_nwr_source_ts ON ng_weather_runs(source, ts DESC);

CREATE TABLE IF NOT EXISTS fii_positioning (
    report_date TEXT PRIMARY KEY, -- YYYY-MM-DD
    fii_index_long INTEGER,
    fii_index_short INTEGER,
    client_index_long INTEGER,
    client_index_short INTEGER,
    dii_cash_net REAL,
    fii_cash_net REAL,
    fetched_at TEXT
);

CREATE TABLE IF NOT EXISTS multi_leg_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_ref INTEGER,
    symbol TEXT NOT NULL,
    structure TEXT NOT NULL,
    net_premium REAL,
    margin_req REAL,
    total_pnl REAL,
    opened_at TEXT,
    closed_at TEXT,
    status TEXT DEFAULT 'OPEN',
    reason TEXT,
    profit_factor REAL,
    snapshot_id TEXT,
    book_id TEXT,
    strategy_type TEXT,
    expiry TEXT,
    entry_underlying REAL,
    exit_underlying REAL,
    net_delta REAL,
    net_theta REAL,
    net_vega REAL,
    max_profit REAL,
    max_loss REAL,
    breakeven_upper REAL,
    breakeven_lower REAL,
    profit_target_pct REAL,
    stop_loss_pct REAL,
    time_decay_exit_dte INTEGER,
    adjustment_count INTEGER DEFAULT 0,
    confidence_score INTEGER,
    entry_quality_score INTEGER,
    digest_id TEXT,
    ai_model_name TEXT,
    entry_reason TEXT,
    exit_reason TEXT,
    trade_mode TEXT DEFAULT 'PAPER',
    structural_invalidation_spot REAL,
    initial_sl_underlying REAL,
    config_version INTEGER,
    is_pnl_corrupted INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS multi_leg_legs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id INTEGER NOT NULL,
    side TEXT NOT NULL,
    lots INTEGER NOT NULL,
    strike REAL NOT NULL,
    option_type TEXT NOT NULL,
    entry_premium REAL,
    exit_premium REAL,
    delta REAL,
    theta REAL,
    vega REAL,
    iv REAL,
    rationale TEXT,
    status TEXT DEFAULT 'OPEN',
    closed_at TEXT,
    exit_reason TEXT,
    broker_order_id TEXT,
    exit_order_id TEXT,
    current_premium REAL,
    gtt_order_id TEXT,
    book_id TEXT,
    leg_group_id TEXT,
    expiry TEXT,
    trade_mode TEXT DEFAULT 'PAPER',
    snapshot_id TEXT,
    FOREIGN KEY (trade_id) REFERENCES multi_leg_trades(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_mll_trade_id ON multi_leg_legs (trade_id);

-- OPS Agent: health state tracking (separate read path for ops_agent.py)
CREATE TABLE IF NOT EXISTS health_state (
    key         TEXT PRIMARY KEY,       -- component name
    status      TEXT,                   -- OK | DEGRADED | DOWN
    detail      TEXT,
    updated_at  TEXT                    -- IST ISO
);

-- ── ADR-007 v2 Schema Tables ──────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS shadow_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    symbol TEXT, engine TEXT,                 -- CORE_OI / TIMEFRAME
    rule_action TEXT, rule_block_reason TEXT,
    old_ai_would_boost INTEGER,               -- OLD rule: ai_agrees & conf>=80
    ai_bias TEXT, ai_conf INTEGER, ai_veto_flag INTEGER, ai_veto_reason TEXT,
    empirical_n INTEGER, empirical_winrate REAL, empirical_avg_pnl REAL,
    final_action TEXT, setup_type TEXT,
    outcome_pnl REAL, outcome_filled_at TEXT  -- backfilled on close/expiry
);
CREATE INDEX IF NOT EXISTS idx_shadow_decisions_symbol_ts ON shadow_decisions (symbol, ts);

CREATE TABLE IF NOT EXISTS shadow_predictions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL, symbol TEXT,
    model_version TEXT, p_success REAL,
    features_json TEXT,                        -- Phase-0 roadmap dependency
    decision_id INTEGER,                       -- FK -> shadow_decisions
    outcome INTEGER                            -- backfilled: 1 win / 0 loss
);
CREATE INDEX IF NOT EXISTS idx_shadow_predictions_symbol_ts ON shadow_predictions (symbol, ts);

CREATE TABLE IF NOT EXISTS trade_autopsies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id INTEGER, ts TEXT,
    reasons_held INTEGER, primary_failure TEXT, note TEXT,
    llm_model TEXT,
    source_table TEXT DEFAULT 'paper_trades'
);
CREATE INDEX IF NOT EXISTS idx_trade_autopsies_trade_id ON trade_autopsies (trade_id);

CREATE TABLE IF NOT EXISTS scheduler_scan_progress (
    class_key           TEXT NOT NULL,
    trade_date          TEXT NOT NULL,          -- YYYY-MM-DD in IST
    last_interval_idx   INTEGER NOT NULL DEFAULT -1,
    market_close_done   INTEGER NOT NULL DEFAULT 0,
    is_scanning         INTEGER NOT NULL DEFAULT 0,
    scan_started_at     TEXT,                   -- ISO UTC
    updated_at          TEXT NOT NULL,          -- ISO UTC
    PRIMARY KEY (class_key, trade_date)
);

CREATE TABLE IF NOT EXISTS pattern_stats_rollup (
    symbol TEXT, verdict_label TEXT, pcr_regime TEXT,
    n_trades INTEGER, win_rate REAL, avg_pnl REAL,
    computed_at TEXT,
    PRIMARY KEY (symbol, verdict_label, pcr_regime)
);

-- L5 FIX: Track applied schema migrations to avoid re-running every startup
CREATE TABLE IF NOT EXISTS schema_migrations (
    migration_id TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);

-- Top Heavyweights multi-scan history table
CREATE TABLE IF NOT EXISTS heavyweight_scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_time TEXT NOT NULL,
    display_time TEXT NOT NULL,
    index_name TEXT NOT NULL,
    spot_price REAL NOT NULL,
    net_points REAL NOT NULL,
    index_change_pct REAL NOT NULL,
    heavyweights_json TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_heavyweight_scans_idx_time ON heavyweight_scans (index_name, id DESC);

CREATE TABLE IF NOT EXISTS stockfut_trades (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol              TEXT NOT NULL,
    tradingsymbol       TEXT NOT NULL,
    expiry              TEXT NOT NULL,
    side                TEXT NOT NULL,      -- LONG | SHORT
    lots                INTEGER NOT NULL,
    lot_size            INTEGER NOT NULL,
    entry_price         REAL NOT NULL,
    entry_time          TEXT NOT NULL,
    sl                  REAL NOT NULL,
    initial_sl          REAL NOT NULL,
    t1                  REAL NOT NULL,
    t2                  REAL NOT NULL,
    t1_lots             INTEGER NOT NULL,
    t2_lots             INTEGER NOT NULL,
    remaining_qty       INTEGER NOT NULL,
    gtt_ids             TEXT,               -- JSON list of GTT IDs
    status              TEXT DEFAULT 'OPEN', -- OPEN | PARTIAL | CLOSED | CANCELLED
    exit_price          REAL,
    exit_time           TEXT,
    exit_reason         TEXT,
    pnl                 REAL DEFAULT 0.0,
    pnl_r               REAL DEFAULT 0.0,
    gross_pnl           REAL DEFAULT 0.0,
    tx_costs            REAL DEFAULT 0.0,
    snapshot_id         TEXT,
    mode                TEXT DEFAULT 'PAPER', -- PAPER | LIVE | SHADOW
    order_tag           TEXT,
    created_at          TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at          TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS stockfut_watchlist (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_date           TEXT NOT NULL,
    scan_time           TEXT NOT NULL,
    symbol              TEXT NOT NULL,
    tradingsymbol       TEXT NOT NULL,
    expiry              TEXT NOT NULL,
    side                TEXT NOT NULL,
    bias                TEXT NOT NULL,
    score               INTEGER NOT NULL,
    planned_entry       REAL NOT NULL,
    sl                  REAL NOT NULL,
    t1                  REAL NOT NULL,
    t2                  REAL NOT NULL,
    lots                INTEGER NOT NULL,
    lot_size            INTEGER NOT NULL,
    r_multiple          REAL NOT NULL,
    status              TEXT NOT NULL DEFAULT 'ARMED', -- ARMED | TRIGGERED | EXPIRED | CANCELLED | SKIPPED
    skip_reason         TEXT,
    snapshot_id         TEXT,
    atr                 REAL,
    regime              TEXT DEFAULT 'NEUTRAL',
    created_at          TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS stockfut_decisions (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp           TEXT NOT NULL,
    kind                TEXT NOT NULL,
    symbol              TEXT NOT NULL,
    payload_json        TEXT NOT NULL,
    snapshot_id         TEXT,
    created_at          TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS stockfut_order_intents (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_id           TEXT UNIQUE NOT NULL,
    order_tag           TEXT NOT NULL,
    symbol              TEXT NOT NULL,
    tradingsymbol       TEXT NOT NULL,
    side                TEXT NOT NULL,
    quantity            INTEGER NOT NULL,
    order_type          TEXT NOT NULL,
    price               REAL,
    status              TEXT DEFAULT 'PENDING',
    broker_order_id     TEXT,
    rejection_reason    TEXT,
    created_at          TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at          TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS stockfut_fills (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id            INTEGER NOT NULL,
    broker_order_id     TEXT NOT NULL,
    broker_trade_id     TEXT NOT NULL DEFAULT '',
    gtt_id              TEXT,
    side                TEXT NOT NULL,
    quantity            INTEGER NOT NULL,
    price               REAL NOT NULL,
    fill_time           TEXT,
    gross_pnl           REAL DEFAULT 0.0,
    charges             REAL DEFAULT 0.0,
    created_at          TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(trade_id, broker_order_id, broker_trade_id)
);

CREATE INDEX IF NOT EXISTS idx_stockfut_trades_status ON stockfut_trades (status, mode);
CREATE INDEX IF NOT EXISTS idx_stockfut_watchlist_date ON stockfut_watchlist (scan_date, status);
CREATE UNIQUE INDEX IF NOT EXISTS uq_stockfut_watchlist_date_symbol ON stockfut_watchlist (scan_date, symbol);
CREATE INDEX IF NOT EXISTS idx_stockfut_decisions_sym ON stockfut_decisions (symbol, timestamp);
CREATE INDEX IF NOT EXISTS idx_stockfut_fills_trade ON stockfut_fills (trade_id);

"""


@contextlib.contextmanager
def get_read_conn(*args, **kwargs):
    """Read-only context manager with WAL/busy_timeout/retries that does NOT commit on exit."""
    max_attempts = 5
    conn = None
    for attempt in range(max_attempts):
        try:
            conn = sqlite3.connect(DB_PATH, detect_types=sqlite3.PARSE_DECLTYPES, timeout=60.0)
            conn.execute("PRAGMA busy_timeout = 60000")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA query_only = ON")
            conn.row_factory = sqlite3.Row
            break
        except sqlite3.OperationalError as oe:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
                conn = None
            err_msg = str(oe).lower()
            if ("locked" in err_msg or "busy" in err_msg) and attempt < max_attempts - 1:
                time.sleep(0.15 * (attempt + 1))
                continue
            raise
    try:
        yield conn
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


@contextlib.contextmanager
def get_conn(read_only: bool = False, *args, **kwargs):
    max_attempts = 5
    conn = None
    for attempt in range(max_attempts):
        try:
            conn = sqlite3.connect(
                DB_PATH, detect_types=sqlite3.PARSE_DECLTYPES, timeout=60.0, isolation_level=None
            )
            conn.execute("PRAGMA busy_timeout = 60000")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            # The schema's declared FK (multi_leg_legs -> multi_leg_trades, ON
            # DELETE CASCADE) is only ever ENFORCED when this per-connection
            # pragma runs — the DDL-string PRAGMA does not persist.
            conn.execute("PRAGMA foreign_keys = ON")
            conn.row_factory = sqlite3.Row
            if not read_only:
                conn.execute("BEGIN IMMEDIATE")
            break  # Connection and transaction started successfully
        except sqlite3.OperationalError as oe:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
                conn = None
            err_msg = str(oe).lower()
            if ("locked" in err_msg or "busy" in err_msg) and attempt < max_attempts - 1:
                time.sleep(0.15 * (attempt + 1))
                continue
            raise

    try:
        yield conn
        if not read_only:
            try:
                conn.execute("COMMIT")
            except sqlite3.OperationalError as ce:
                if "no transaction is active" not in str(ce).lower():
                    raise
    except Exception:
        if not read_only and conn:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
        raise
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


# Backward-compatible alias
get_db_connection = get_conn


_MIGRATIONS = [
    ("M001_add_ltp_change_pct", "ALTER TABLE option_chain_snapshots ADD COLUMN ltp_change_pct REAL"),
    ("M002_add_oi_change_pct", "ALTER TABLE option_chain_snapshots ADD COLUMN oi_change_pct REAL"),
    ("M003_add_alert_severity", "ALTER TABLE anomaly_alerts ADD COLUMN severity TEXT DEFAULT 'LOW'"),
    ("M004_add_alert_digest_id", "ALTER TABLE anomaly_alerts ADD COLUMN digest_id TEXT"),
    ("M005_add_dedup_severity", "ALTER TABLE alert_dedup    ADD COLUMN severity TEXT DEFAULT 'LOW'"),
    ("M006_add_entry_premium", "ALTER TABLE paper_trades ADD COLUMN entry_premium REAL"),
    ("M007_add_exit_premium", "ALTER TABLE paper_trades ADD COLUMN exit_premium REAL"),
    ("M008_add_sl_premium", "ALTER TABLE paper_trades ADD COLUMN sl_premium REAL"),
    ("M009_add_target_premium", "ALTER TABLE paper_trades ADD COLUMN target_premium REAL"),
    ("M010_add_lots", "ALTER TABLE paper_trades ADD COLUMN lots INTEGER DEFAULT 1"),
    ("M011_add_lot_size", "ALTER TABLE paper_trades ADD COLUMN lot_size INTEGER DEFAULT 1"),
    ("M012_add_pnl_rupees", "ALTER TABLE paper_trades ADD COLUMN pnl_rupees REAL DEFAULT 0"),
    ("M013_add_trade_status", "ALTER TABLE paper_trades ADD COLUMN trade_status TEXT DEFAULT 'TRIGGERED_CORE'"),
    ("M014_add_setup_type", "ALTER TABLE paper_trades ADD COLUMN setup_type TEXT"),
    ("M015_add_decision_reason", "ALTER TABLE paper_trades ADD COLUMN decision_reason TEXT"),
    ("M016_add_confidence_score", "ALTER TABLE paper_trades ADD COLUMN confidence_score INTEGER"),
    ("M017_add_entry_quality_score", "ALTER TABLE paper_trades ADD COLUMN entry_quality_score INTEGER"),
    ("M018_add_trend_alignment_score", "ALTER TABLE paper_trades ADD COLUMN trend_alignment_score INTEGER"),
    ("M019_add_regime_score", "ALTER TABLE paper_trades ADD COLUMN regime_score INTEGER"),
    ("M020_add_signal_key", "ALTER TABLE paper_trades ADD COLUMN signal_key TEXT"),
    ("M021_add_pyramid_level", "ALTER TABLE paper_trades ADD COLUMN pyramid_level INTEGER DEFAULT 1"),
    ("M022_add_max_favorable_r", "ALTER TABLE paper_trades ADD COLUMN max_favorable_r REAL DEFAULT 0"),
    ("M023_add_side", "ALTER TABLE paper_trades ADD COLUMN side TEXT DEFAULT 'BUY'"),
    ("M024_add_is_fallback", "ALTER TABLE scan_summaries ADD COLUMN is_fallback INTEGER DEFAULT 0"),
    ("M025_add_live_trade_status", "ALTER TABLE live_trades ADD COLUMN trade_status TEXT DEFAULT 'TRIGGERED_CORE'"),
    ("M026_add_live_setup_type", "ALTER TABLE live_trades ADD COLUMN setup_type TEXT"),
    ("M027_add_live_decision_reason", "ALTER TABLE live_trades ADD COLUMN decision_reason TEXT"),
    ("M028_add_live_confidence_score", "ALTER TABLE live_trades ADD COLUMN confidence_score INTEGER"),
    ("M029_add_live_entry_quality_score", "ALTER TABLE live_trades ADD COLUMN entry_quality_score INTEGER"),
    ("M030_add_live_trend_alignment_score", "ALTER TABLE live_trades ADD COLUMN trend_alignment_score INTEGER"),
    ("M031_add_live_regime_score", "ALTER TABLE live_trades ADD COLUMN regime_score INTEGER"),
    ("M032_add_paper_expiry", "ALTER TABLE paper_trades ADD COLUMN expiry TEXT"),
    ("M033_add_live_expiry", "ALTER TABLE live_trades ADD COLUMN expiry TEXT"),
    ("M034_add_paper_price_change_pct", "ALTER TABLE paper_trades ADD COLUMN price_change_pct REAL"),
    ("M035_add_paper_pcr", "ALTER TABLE paper_trades ADD COLUMN pcr REAL"),
    ("M036_add_paper_ce_oi_change", "ALTER TABLE paper_trades ADD COLUMN ce_oi_change REAL"),
    ("M037_add_paper_pe_oi_change", "ALTER TABLE paper_trades ADD COLUMN pe_oi_change REAL"),
    ("M038_add_paper_underlying", "ALTER TABLE paper_trades ADD COLUMN underlying REAL"),
    ("M039_add_paper_support", "ALTER TABLE paper_trades ADD COLUMN support REAL"),
    ("M040_add_paper_resistance", "ALTER TABLE paper_trades ADD COLUMN resistance REAL"),
    ("M041_add_paper_max_pain", "ALTER TABLE paper_trades ADD COLUMN max_pain REAL"),
    ("M042_add_paper_days_to_expiry", "ALTER TABLE paper_trades ADD COLUMN days_to_expiry INTEGER"),
    ("M043_add_paper_chart_conflict", "ALTER TABLE paper_trades ADD COLUMN chart_conflict INTEGER"),
    ("M044_add_paper_rsi_1h", "ALTER TABLE paper_trades ADD COLUMN rsi_1h REAL"),
    ("M045_add_paper_rsi_3h", "ALTER TABLE paper_trades ADD COLUMN rsi_3h REAL"),
    ("M046_add_paper_regime", "ALTER TABLE paper_trades ADD COLUMN regime TEXT"),
    ("M047_add_live_price_change_pct", "ALTER TABLE live_trades ADD COLUMN price_change_pct REAL"),
    ("M048_add_live_pcr", "ALTER TABLE live_trades ADD COLUMN pcr REAL"),
    ("M049_add_live_ce_oi_change", "ALTER TABLE live_trades ADD COLUMN ce_oi_change REAL"),
    ("M050_add_live_pe_oi_change", "ALTER TABLE live_trades ADD COLUMN pe_oi_change REAL"),
    ("M051_add_live_underlying", "ALTER TABLE live_trades ADD COLUMN underlying REAL"),
    ("M052_add_live_support", "ALTER TABLE live_trades ADD COLUMN support REAL"),
    ("M053_add_live_resistance", "ALTER TABLE live_trades ADD COLUMN resistance REAL"),
    ("M054_add_live_max_pain", "ALTER TABLE live_trades ADD COLUMN max_pain REAL"),
    ("M055_add_live_days_to_expiry", "ALTER TABLE live_trades ADD COLUMN days_to_expiry INTEGER"),
    ("M056_add_live_chart_conflict", "ALTER TABLE live_trades ADD COLUMN chart_conflict INTEGER"),
    ("M057_add_live_rsi_1h", "ALTER TABLE live_trades ADD COLUMN rsi_1h REAL"),
    ("M058_add_live_rsi_3h", "ALTER TABLE live_trades ADD COLUMN rsi_3h REAL"),
    ("M059_add_live_regime", "ALTER TABLE live_trades ADD COLUMN regime TEXT"),
    ("M060_add_broker_user_id", "ALTER TABLE broker_configs ADD COLUMN user_id TEXT"),
    ("M061_add_broker_password", "ALTER TABLE broker_configs ADD COLUMN password TEXT"),
    ("M062_add_paper_entry_dev_pct", "ALTER TABLE paper_trades ADD COLUMN entry_dev_pct REAL"),
    ("M063_add_live_entry_dev_pct", "ALTER TABLE live_trades ADD COLUMN entry_dev_pct REAL"),
    ("M064_add_core_origin_verdict", "ALTER TABLE decision_audit ADD COLUMN core_origin_verdict TEXT"),
    ("M065_add_core_execution_intent", "ALTER TABLE decision_audit ADD COLUMN core_execution_intent TEXT"),
    ("M066_add_primary_trigger", "ALTER TABLE decision_audit ADD COLUMN primary_trigger TEXT"),
    ("M067_add_persistence_source", "ALTER TABLE decision_audit ADD COLUMN persistence_source TEXT"),
    ("M068_add_persistence_agreeing_count", "ALTER TABLE decision_audit ADD COLUMN persistence_agreeing_count INTEGER"),
    ("M069_add_live_lot_size", "ALTER TABLE live_trades ADD COLUMN lot_size INTEGER DEFAULT 1"),
    ("M070_add_paper_reason", "ALTER TABLE paper_trades ADD COLUMN reason TEXT"),
    ("M071_add_paper_exit_reason", "ALTER TABLE paper_trades ADD COLUMN exit_reason TEXT"),
    ("M072_add_live_exit_reason", "ALTER TABLE live_trades ADD COLUMN exit_reason TEXT"),
    ("M073_add_paper_leg_group_id", "ALTER TABLE paper_trades ADD COLUMN leg_group_id TEXT"),
    ("M074_add_paper_tranche_index", "ALTER TABLE paper_trades ADD COLUMN tranche_index INTEGER DEFAULT 0"),
    ("M075_add_composite_score", "ALTER TABLE decision_audit ADD COLUMN composite_score REAL"),
    ("M076_add_composite_threshold", "ALTER TABLE decision_audit ADD COLUMN composite_threshold REAL"),
    # ── Multi-Leg Strategy migrations (M077-M107) ──────────────────────────
    # Extend multi_leg_trades with missing columns
    ("M077_add_ml_book_id", "ALTER TABLE multi_leg_trades ADD COLUMN book_id TEXT"),
    ("M078_add_ml_strategy_type", "ALTER TABLE multi_leg_trades ADD COLUMN strategy_type TEXT"),
    ("M079_add_ml_expiry", "ALTER TABLE multi_leg_trades ADD COLUMN expiry TEXT"),
    ("M080_add_ml_entry_underlying", "ALTER TABLE multi_leg_trades ADD COLUMN entry_underlying REAL"),
    ("M081_add_ml_exit_underlying", "ALTER TABLE multi_leg_trades ADD COLUMN exit_underlying REAL"),
    ("M082_add_ml_net_delta", "ALTER TABLE multi_leg_trades ADD COLUMN net_delta REAL"),
    ("M083_add_ml_net_theta", "ALTER TABLE multi_leg_trades ADD COLUMN net_theta REAL"),
    ("M084_add_ml_net_vega", "ALTER TABLE multi_leg_trades ADD COLUMN net_vega REAL"),
    ("M085_add_ml_max_profit", "ALTER TABLE multi_leg_trades ADD COLUMN max_profit REAL"),
    ("M086_add_ml_max_loss", "ALTER TABLE multi_leg_trades ADD COLUMN max_loss REAL"),
    ("M087_add_ml_breakeven_upper", "ALTER TABLE multi_leg_trades ADD COLUMN breakeven_upper REAL"),
    ("M088_add_ml_breakeven_lower", "ALTER TABLE multi_leg_trades ADD COLUMN breakeven_lower REAL"),
    ("M089_add_ml_profit_target_pct", "ALTER TABLE multi_leg_trades ADD COLUMN profit_target_pct REAL"),
    ("M090_add_ml_stop_loss_pct", "ALTER TABLE multi_leg_trades ADD COLUMN stop_loss_pct REAL"),
    ("M091_add_ml_time_decay_exit_dte", "ALTER TABLE multi_leg_trades ADD COLUMN time_decay_exit_dte INTEGER"),
    ("M092_add_ml_adjustment_count", "ALTER TABLE multi_leg_trades ADD COLUMN adjustment_count INTEGER DEFAULT 0"),
    ("M093_add_ml_confidence_score", "ALTER TABLE multi_leg_trades ADD COLUMN confidence_score INTEGER"),
    ("M094_add_ml_entry_quality_score", "ALTER TABLE multi_leg_trades ADD COLUMN entry_quality_score INTEGER"),
    ("M095_add_ml_digest_id", "ALTER TABLE multi_leg_trades ADD COLUMN digest_id TEXT"),
    ("M096_add_ml_ai_model_name", "ALTER TABLE multi_leg_trades ADD COLUMN ai_model_name TEXT"),
    # Extend multi_leg_legs with missing columns
    ("M097_add_mll_delta", "ALTER TABLE multi_leg_legs ADD COLUMN delta REAL"),
    ("M098_add_mll_theta", "ALTER TABLE multi_leg_legs ADD COLUMN theta REAL"),
    ("M099_add_mll_vega", "ALTER TABLE multi_leg_legs ADD COLUMN vega REAL"),
    ("M100_add_mll_iv", "ALTER TABLE multi_leg_legs ADD COLUMN iv REAL"),
    ("M101_add_mll_rationale", "ALTER TABLE multi_leg_legs ADD COLUMN rationale TEXT"),
    ("M102_add_mll_status", "ALTER TABLE multi_leg_legs ADD COLUMN status TEXT DEFAULT 'OPEN'"),
    ("M103_add_mll_closed_at", "ALTER TABLE multi_leg_legs ADD COLUMN closed_at TEXT"),
    ("M104_add_mll_exit_reason", "ALTER TABLE multi_leg_legs ADD COLUMN exit_reason TEXT"),
    ("M105_add_mll_broker_order_id", "ALTER TABLE multi_leg_legs ADD COLUMN broker_order_id TEXT"),
    # Extend live_trades with multi-leg columns
    ("M106_add_live_leg_group_id", "ALTER TABLE live_trades ADD COLUMN leg_group_id TEXT"),
    ("M107_add_live_tranche_index", "ALTER TABLE live_trades ADD COLUMN tranche_index INTEGER DEFAULT 0"),
    ("M108_add_ml_entry_reason", "ALTER TABLE multi_leg_trades ADD COLUMN entry_reason TEXT"),
    ("M109_add_ml_exit_reason", "ALTER TABLE multi_leg_trades ADD COLUMN exit_reason TEXT"),
    # M110: live MTM premium per leg — written by _calc_multileg_pnl so the
    # digest (and any DB-driven MTM display) can show current premium for open
    # books. Was previously only set on in-memory dicts and never persisted,
    # making `current_premium` a phantom field on the digest code path that
    # reads from DB (get_open_books_for_symbol).
    ("M110_add_mll_current_premium", "ALTER TABLE multi_leg_legs ADD COLUMN current_premium REAL"),
    # M111-M113: frozen scan snapshot ID linkage for trade context provenance
    ("M111_add_snapshot_id_to_paper_trades", "ALTER TABLE paper_trades ADD COLUMN snapshot_id TEXT"),
    ("M112_add_snapshot_id_to_live_trades", "ALTER TABLE live_trades ADD COLUMN snapshot_id TEXT"),
    ("M113_add_snapshot_id_to_ml_trades", "ALTER TABLE multi_leg_trades ADD COLUMN snapshot_id TEXT"),
    ("M114_add_mll_gtt_order_id", "ALTER TABLE multi_leg_legs ADD COLUMN gtt_order_id TEXT"),
    ("M115_add_ai_model_name_to_paper_trades", "ALTER TABLE paper_trades ADD COLUMN ai_model_name TEXT"),
    ("M116_add_ai_model_name_to_live_trades", "ALTER TABLE live_trades ADD COLUMN ai_model_name TEXT"),
    ("M117_add_mll_book_id", "ALTER TABLE multi_leg_legs ADD COLUMN book_id TEXT"),
    ("M118_add_mll_leg_group_id", "ALTER TABLE multi_leg_legs ADD COLUMN leg_group_id TEXT"),
    ("M119_add_mll_expiry", "ALTER TABLE multi_leg_legs ADD COLUMN expiry TEXT"),
    ("M120_add_ml_trade_mode", "ALTER TABLE multi_leg_trades ADD COLUMN trade_mode TEXT DEFAULT 'PAPER'"),
    ("M121_add_mll_trade_mode", "ALTER TABLE multi_leg_legs ADD COLUMN trade_mode TEXT DEFAULT 'PAPER'"),
    ("M122_create_ml_sync_index", "CREATE INDEX IF NOT EXISTS idx_ml_trade_mode ON multi_leg_trades (trade_mode, status)"),
    # M123-M136: EIA weekly storage macro intelligence & persistent weekly stance
    ("M123_add_eia_five_year_avg_bcf", "ALTER TABLE eia_consensus ADD COLUMN five_year_avg_bcf REAL"),
    ("M124_add_eia_five_year_total_bcf", "ALTER TABLE eia_consensus ADD COLUMN five_year_total_bcf REAL"),
    ("M125_add_eia_surplus_vs_5yr_bcf", "ALTER TABLE eia_consensus ADD COLUMN surplus_vs_5yr_bcf REAL"),
    ("M126_add_eia_surplus_vs_5yr_pct", "ALTER TABLE eia_consensus ADD COLUMN surplus_vs_5yr_pct REAL"),
    ("M127_add_eia_total_storage_bcf", "ALTER TABLE eia_consensus ADD COLUMN total_storage_bcf REAL"),
    ("M128_add_eia_year_ago_bcf", "ALTER TABLE eia_consensus ADD COLUMN year_ago_bcf REAL"),
    ("M129_add_eia_pct_change_yrago", "ALTER TABLE eia_consensus ADD COLUMN pct_change_yrago REAL"),
    ("M130_add_eia_prior_week_revised_bcf", "ALTER TABLE eia_consensus ADD COLUMN prior_week_revised_bcf REAL"),
    ("M131_add_eia_prior_week_revision_flag", "ALTER TABLE eia_consensus ADD COLUMN prior_week_revision_flag INTEGER DEFAULT 0"),
    ("M132_add_eia_seasonal_regime", "ALTER TABLE eia_consensus ADD COLUMN seasonal_regime TEXT"),
    ("M133_add_eia_macro_stance", "ALTER TABLE eia_consensus ADD COLUMN macro_stance TEXT"),
    ("M134_add_eia_stance_summary", "ALTER TABLE eia_consensus ADD COLUMN stance_summary TEXT"),
    ("M135_add_eia_key_levels_json", "ALTER TABLE eia_consensus ADD COLUMN key_levels_json TEXT"),
    ("M136_add_eia_valid_until", "ALTER TABLE eia_consensus ADD COLUMN valid_until TEXT"),
    # M137-M138: Backfill trade_mode='LIVE' for multi-leg trades/legs placed at broker
    ("M137_backfill_ml_live_trade_mode", "UPDATE multi_leg_trades SET trade_mode = 'LIVE' WHERE id IN (SELECT DISTINCT trade_id FROM multi_leg_legs WHERE broker_order_id IS NOT NULL AND broker_order_id != '' AND broker_order_id NOT LIKE 'sh-%') AND (trade_mode IS NULL OR trade_mode = 'PAPER')"),
    ("M138_backfill_mll_live_trade_mode", "UPDATE multi_leg_legs SET trade_mode = 'LIVE' WHERE broker_order_id IS NOT NULL AND broker_order_id != '' AND broker_order_id NOT LIKE 'sh-%' AND (trade_mode IS NULL OR trade_mode = 'PAPER')"),
    # M139: snapshot_id linkage for multi_leg_legs provenance
    ("M139_add_snapshot_id_to_mll", "ALTER TABLE multi_leg_legs ADD COLUMN snapshot_id TEXT"),
    # M140: Mark entry verdict as GeminiAI for Gemini Spark trades
    ("M140_set_gemini_spark_verdict_label", "UPDATE paper_trades SET verdict_label = 'GeminiAI' WHERE setup_type = 'GeminiAI'"),
    # M141-M142: Invalidation spot column and unique constraint on book_id
    ("M141_add_ml_structural_invalidation_spot", "ALTER TABLE multi_leg_trades ADD COLUMN structural_invalidation_spot REAL"),
    ("M142_add_unique_ml_book_id", "CREATE UNIQUE INDEX IF NOT EXISTS uq_ml_book_id ON multi_leg_trades (book_id) WHERE book_id IS NOT NULL"),
    ("M143_add_exit_claimed_at_to_live_trades", "ALTER TABLE live_trades ADD COLUMN exit_claimed_at TEXT"),
    ("M144_add_ml_is_pnl_corrupted", "ALTER TABLE multi_leg_trades ADD COLUMN is_pnl_corrupted INTEGER DEFAULT 0"),
    # M145-M150: Decision matrix parameter freezing and initial SL provenance
    ("M145_add_initial_sl_to_paper_trades", "ALTER TABLE paper_trades ADD COLUMN initial_sl_underlying REAL"),
    ("M146_add_initial_sl_to_live_trades", "ALTER TABLE live_trades ADD COLUMN initial_sl_underlying REAL"),
    ("M147_add_config_version_to_paper_trades", "ALTER TABLE paper_trades ADD COLUMN config_version INTEGER"),
    ("M148_add_config_version_to_live_trades", "ALTER TABLE live_trades ADD COLUMN config_version INTEGER"),
    ("M149_add_config_version_to_ml_trades", "ALTER TABLE multi_leg_trades ADD COLUMN config_version INTEGER"),
    ("M150_add_initial_sl_to_ml_trades", "ALTER TABLE multi_leg_trades ADD COLUMN initial_sl_underlying REAL"),
    ("M151_create_heavyweight_scans", "CREATE TABLE IF NOT EXISTS heavyweight_scans (id INTEGER PRIMARY KEY AUTOINCREMENT, scan_time TEXT NOT NULL, display_time TEXT NOT NULL, index_name TEXT NOT NULL, spot_price REAL NOT NULL, net_points REAL NOT NULL, index_change_pct REAL NOT NULL, heavyweights_json TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP)"),
    ("M152_idx_heavyweight_scans_idx_time", "CREATE INDEX IF NOT EXISTS idx_heavyweight_scans_idx_time ON heavyweight_scans (index_name, id DESC)"),
    ("M153_add_source_table_to_trade_autopsies", "ALTER TABLE trade_autopsies ADD COLUMN source_table TEXT DEFAULT 'paper_trades'"),
    ("M154_create_scheduler_scan_progress", "CREATE TABLE IF NOT EXISTS scheduler_scan_progress (class_key TEXT NOT NULL, trade_date TEXT NOT NULL, last_interval_idx INTEGER NOT NULL DEFAULT -1, market_close_done INTEGER NOT NULL DEFAULT 0, is_scanning INTEGER NOT NULL DEFAULT 0, scan_started_at TEXT, updated_at TEXT NOT NULL, PRIMARY KEY (class_key, trade_date))"),
    ("M155_create_stockfut_trades", "CREATE TABLE IF NOT EXISTS stockfut_trades (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL, tradingsymbol TEXT NOT NULL, expiry TEXT NOT NULL, side TEXT NOT NULL, lots INTEGER NOT NULL, lot_size INTEGER NOT NULL, entry_price REAL NOT NULL, entry_time TEXT NOT NULL, sl REAL NOT NULL, initial_sl REAL NOT NULL, t1 REAL NOT NULL, t2 REAL NOT NULL, t1_lots INTEGER NOT NULL, t2_lots INTEGER NOT NULL, remaining_qty INTEGER NOT NULL, gtt_ids TEXT, status TEXT DEFAULT 'OPEN', exit_price REAL, exit_time TEXT, exit_reason TEXT, pnl REAL DEFAULT 0.0, pnl_r REAL DEFAULT 0.0, gross_pnl REAL DEFAULT 0.0, tx_costs REAL DEFAULT 0.0, snapshot_id TEXT, mode TEXT DEFAULT 'PAPER', order_tag TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)"),
    ("M156_create_stockfut_watchlist", "CREATE TABLE IF NOT EXISTS stockfut_watchlist (id INTEGER PRIMARY KEY AUTOINCREMENT, scan_date TEXT NOT NULL, scan_time TEXT NOT NULL, symbol TEXT NOT NULL, tradingsymbol TEXT NOT NULL, expiry TEXT NOT NULL, side TEXT NOT NULL, bias TEXT NOT NULL, score INTEGER NOT NULL, planned_entry REAL NOT NULL, sl REAL NOT NULL, t1 REAL NOT NULL, t2 REAL NOT NULL, lots INTEGER NOT NULL, lot_size INTEGER NOT NULL, r_multiple REAL NOT NULL, status TEXT NOT NULL DEFAULT 'ARMED', skip_reason TEXT, snapshot_id TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP)"),
    ("M157_create_stockfut_decisions", "CREATE TABLE IF NOT EXISTS stockfut_decisions (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, kind TEXT NOT NULL, symbol TEXT NOT NULL, payload_json TEXT NOT NULL, snapshot_id TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP)"),
    ("M158_create_stockfut_order_intents", "CREATE TABLE IF NOT EXISTS stockfut_order_intents (id INTEGER PRIMARY KEY AUTOINCREMENT, intent_id TEXT UNIQUE NOT NULL, order_tag TEXT NOT NULL, symbol TEXT NOT NULL, tradingsymbol TEXT NOT NULL, side TEXT NOT NULL, quantity INTEGER NOT NULL, order_type TEXT NOT NULL, price REAL, status TEXT DEFAULT 'PENDING', broker_order_id TEXT, rejection_reason TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)"),
    ("M159_idx_stockfut", "CREATE INDEX IF NOT EXISTS idx_stockfut_trades_status ON stockfut_trades (status, mode)"),
    ("M160_dedup_stockfut_watchlist", "DELETE FROM stockfut_watchlist WHERE id NOT IN (SELECT MAX(id) FROM stockfut_watchlist GROUP BY scan_date, symbol)"),
    ("M161_idx_stockfut_watchlist_unique", "CREATE UNIQUE INDEX IF NOT EXISTS uq_stockfut_watchlist_date_symbol ON stockfut_watchlist (scan_date, symbol)"),
    ("M162_add_atr_to_stockfut_watchlist", "ALTER TABLE stockfut_watchlist ADD COLUMN atr REAL"),
    ("M163_add_regime_to_stockfut_watchlist", "ALTER TABLE stockfut_watchlist ADD COLUMN regime TEXT DEFAULT 'NEUTRAL'"),
    # M164-M167: PR1 exit_order_id persistence + persisted trade_mode origin for live_trades
    ("M164_add_exit_order_id_to_live_trades", "ALTER TABLE live_trades ADD COLUMN exit_order_id TEXT"),
    ("M165_add_exit_order_id_to_mll", "ALTER TABLE multi_leg_legs ADD COLUMN exit_order_id TEXT"),
    ("M166_add_trade_mode_to_live_trades", "ALTER TABLE live_trades ADD COLUMN trade_mode TEXT DEFAULT 'LIVE'"),
    ("M167_backfill_live_trades_trade_mode", "UPDATE live_trades SET trade_mode = CASE WHEN UPPER(COALESCE(trade_status,''))='SHADOW' OR UPPER(COALESCE(broker_status,''))='SHADOW' OR COALESCE(broker_order_id,'') LIKE 'sh-%' THEN 'SHADOW' ELSE 'LIVE' END"),
    ("M168_stockfut_order_recovery", "ALTER TABLE stockfut_order_intents ADD COLUMN recovery_json TEXT"),
    ("M169_sentinel_snapshot_id", "ALTER TABLE sentinel_scan_runs ADD COLUMN snapshot_id TEXT"),
    ("M170_direct_kite_books", """CREATE TABLE IF NOT EXISTS direct_kite_books (
        id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, expiry TEXT NOT NULL,
        broker_account TEXT NOT NULL, confirmed_by TEXT NOT NULL, confirmed_at TEXT NOT NULL,
        auto_exit INTEGER NOT NULL CHECK (auto_exit IN (0, 1)), stop_rupees REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'OPEN', exit_reason TEXT, closed_at TEXT, last_evaluation TEXT
    )"""),
    ("M171_direct_kite_book_legs", """CREATE TABLE IF NOT EXISTS direct_kite_book_legs (
        trade_id INTEGER PRIMARY KEY REFERENCES live_trades(id),
        book_id INTEGER NOT NULL REFERENCES direct_kite_books(id),
        exchange TEXT NOT NULL, tradingsymbol TEXT NOT NULL, product TEXT NOT NULL,
        instrument_token INTEGER NOT NULL, option_type TEXT NOT NULL, side TEXT NOT NULL,
        strike REAL NOT NULL, quantity INTEGER NOT NULL, lot_size INTEGER NOT NULL,
        entry_premium REAL NOT NULL, tick_size REAL NOT NULL,
        exit_tag TEXT UNIQUE, exit_order_id TEXT, exit_premium REAL, exit_filled INTEGER NOT NULL DEFAULT 0
    )"""),
    ("M172_direct_kite_books_active_symbol", """CREATE UNIQUE INDEX IF NOT EXISTS ux_direct_kite_book_symbol
        ON direct_kite_books (symbol) WHERE status IN ('OPEN', 'EXIT_PENDING')"""),
    ("M173_direct_kite_book_live_approval_time", "ALTER TABLE direct_kite_books ADD COLUMN live_approved_at TEXT"),
    ("M174_direct_kite_book_live_approval_operator", "ALTER TABLE direct_kite_books ADD COLUMN live_approved_by TEXT"),
    ("M175_create_stockfut_fills", """CREATE TABLE IF NOT EXISTS stockfut_fills (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        trade_id INTEGER NOT NULL,
        broker_order_id TEXT NOT NULL,
        broker_trade_id TEXT NOT NULL DEFAULT '',
        gtt_id TEXT,
        side TEXT NOT NULL,
        quantity INTEGER NOT NULL,
        price REAL NOT NULL,
        fill_time TEXT,
        gross_pnl REAL DEFAULT 0.0,
        charges REAL DEFAULT 0.0,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(trade_id, broker_order_id, broker_trade_id)
    )"""),
    ("M176_idx_stockfut_fills_trade", "CREATE INDEX IF NOT EXISTS idx_stockfut_fills_trade ON stockfut_fills (trade_id)"),
    # M177-M183: Investments Module (isolated virtual books — DDL only; queries live in src/invest/)
    ("M177_create_invest_books", """CREATE TABLE IF NOT EXISTS invest_books (
        book TEXT PRIMARY KEY,
        start_date TEXT NOT NULL,
        initial_cash REAL NOT NULL,
        cash REAL NOT NULL,
        cash_return_accrued REAL NOT NULL DEFAULT 0.0,
        realized_pnl REAL NOT NULL DEFAULT 0.0,
        tax_paid REAL NOT NULL DEFAULT 0.0,
        in_accelerated_mode INTEGER NOT NULL DEFAULT 0,
        regime_is_on INTEGER NOT NULL DEFAULT 1,
        regime_below_streak INTEGER NOT NULL DEFAULT 0,
        regime_above_streak INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL
    )"""),
    ("M178_create_invest_lots", """CREATE TABLE IF NOT EXISTS invest_lots (
        lot_id INTEGER PRIMARY KEY AUTOINCREMENT,
        book TEXT NOT NULL,
        instrument TEXT NOT NULL,
        category TEXT NOT NULL DEFAULT '',
        tax_category TEXT NOT NULL DEFAULT 'EQUITY',
        acquired_date TEXT NOT NULL,
        qty_original REAL NOT NULL,
        qty_remaining REAL NOT NULL,
        unit_cost REAL NOT NULL,
        exit_load_pct REAL NOT NULL DEFAULT 0.0,
        exit_load_days INTEGER NOT NULL DEFAULT 0,
        decision_id INTEGER,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )"""),
    ("M179_create_invest_ledger", """CREATE TABLE IF NOT EXISTS invest_ledger (
        txn_id INTEGER PRIMARY KEY AUTOINCREMENT,
        book TEXT NOT NULL,
        trade_date TEXT NOT NULL,
        instrument TEXT NOT NULL,
        side TEXT NOT NULL,
        qty REAL NOT NULL,
        price REAL NOT NULL,
        gross_amount REAL NOT NULL,
        charges REAL NOT NULL DEFAULT 0.0,
        exit_load REAL NOT NULL DEFAULT 0.0,
        tax_delta REAL NOT NULL DEFAULT 0.0,
        realized_gain REAL NOT NULL DEFAULT 0.0,
        decision_id INTEGER,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )"""),
    ("M180_create_invest_fy_tax_state", """CREATE TABLE IF NOT EXISTS invest_fy_tax_state (
        book TEXT NOT NULL,
        fy_label TEXT NOT NULL,
        eq_stcg REAL NOT NULL DEFAULT 0.0,
        eq_ltcg REAL NOT NULL DEFAULT 0.0,
        gold_stcg REAL NOT NULL DEFAULT 0.0,
        gold_ltcg REAL NOT NULL DEFAULT 0.0,
        debt_gain REAL NOT NULL DEFAULT 0.0,
        tax_booked REAL NOT NULL DEFAULT 0.0,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (book, fy_label)
    )"""),
    ("M181_create_invest_decisions", """CREATE TABLE IF NOT EXISTS invest_decisions (
        decision_id INTEGER PRIMARY KEY AUTOINCREMENT,
        book TEXT NOT NULL,
        decision_date TEXT NOT NULL,
        decision_type TEXT NOT NULL,
        instrument TEXT NOT NULL,
        rule TEXT NOT NULL,
        reason TEXT NOT NULL,
        inputs_json TEXT NOT NULL,
        data_sources_json TEXT NOT NULL DEFAULT '{}',
        llm_thesis TEXT,
        veto_reason TEXT,
        input_hash TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )"""),
    ("M182_create_invest_equity_curve", """CREATE TABLE IF NOT EXISTS invest_equity_curve (
        book TEXT NOT NULL,
        as_of_date TEXT NOT NULL,
        cash REAL NOT NULL,
        holdings_value REAL NOT NULL,
        equity REAL NOT NULL,
        deployed_pct REAL NOT NULL,
        cash_return_cum REAL NOT NULL DEFAULT 0.0,
        tax_paid_cum REAL NOT NULL DEFAULT 0.0,
        benchmark_value REAL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (book, as_of_date)
    )"""),
    ("M183_create_invest_vetoes", """CREATE TABLE IF NOT EXISTS invest_vetoes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        book TEXT NOT NULL,
        instrument TEXT NOT NULL,
        veto_reason TEXT NOT NULL,
        vetoed_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        decision_id INTEGER
    )"""),
    ("M184_create_invest_mf_streaks", """CREATE TABLE IF NOT EXISTS invest_mf_streaks (
        book TEXT NOT NULL,
        scheme_code TEXT NOT NULL,
        underperform_streak INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (book, scheme_code)
    )"""),
    ("M185_create_invest_stock_hwm", """CREATE TABLE IF NOT EXISTS invest_stock_hwm (
        book TEXT NOT NULL,
        symbol TEXT NOT NULL,
        high_water_mark REAL NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (book, symbol)
    )"""),
    ("M190_create_conditional_premium_cycles", """CREATE TABLE IF NOT EXISTS conditional_premium_cycles (
        session_date TEXT NOT NULL,
        symbol TEXT NOT NULL,
        mode TEXT NOT NULL CHECK (mode IN ('paper', 'broker')),
        expiry TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'CLOSED')),
        version INTEGER NOT NULL DEFAULT 0,
        realised_pnl REAL NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL,
        state_json TEXT NOT NULL,
        PRIMARY KEY (session_date, symbol)
    )"""),
    ("M191_stockfut_watchlist_token", "ALTER TABLE stockfut_watchlist ADD COLUMN instrument_token INTEGER"),
    ("M192_stockfut_rejections", """CREATE TABLE IF NOT EXISTS stockfut_rejections (
        id INTEGER PRIMARY KEY,
        watchlist_id INTEGER NOT NULL,
        window TEXT NOT NULL,
        rejected_at TEXT NOT NULL,
        status TEXT NOT NULL,
        reason TEXT NOT NULL,
        track_until TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        UNIQUE (watchlist_id, window)
    )"""),
    ("M193_stockfut_audit_daily", """CREATE TABLE IF NOT EXISTS stockfut_audit_daily (
        tradingsymbol TEXT NOT NULL,
        expiry TEXT NOT NULL,
        session_date TEXT NOT NULL,
        instrument_token INTEGER NOT NULL,
        low REAL NOT NULL,
        high REAL NOT NULL,
        PRIMARY KEY (tradingsymbol, expiry, session_date)
    )"""),
    ("M194_stockfut_audit_evidence", """CREATE TABLE IF NOT EXISTS stockfut_audit_evidence (
        rejection_id INTEGER NOT NULL REFERENCES stockfut_rejections(id),
        session_date TEXT NOT NULL,
        evidence_json TEXT NOT NULL,
        PRIMARY KEY (rejection_id, session_date)
    )"""),
]


def init_db() -> None:
    """Create tables + run safe column migrations. Call on every startup."""
    conn = sqlite3.connect(DB_PATH, detect_types=sqlite3.PARSE_DECLTYPES, timeout=60.0)
    try:
        conn.execute("PRAGMA busy_timeout = 60000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(
                "DELETE FROM stockfut_watchlist WHERE id NOT IN (SELECT MAX(id) FROM stockfut_watchlist GROUP BY scan_date, symbol)"
            )
            conn.commit()
        except sqlite3.OperationalError:
            pass  # Table does not exist yet on clean initialization
        conn.executescript(DDL)
        applied = {
            row["migration_id"]
            for row in conn.execute("SELECT migration_id FROM schema_migrations").fetchall()
        }
        for migration_id, sql in _MIGRATIONS:
            if migration_id not in applied:
                try:
                    conn.execute(sql)
                    conn.execute(
                        "INSERT INTO schema_migrations (migration_id, applied_at) VALUES (?, ?)",
                        (migration_id, datetime.now(timezone.utc).isoformat()),
                    )
                    conn.commit()
                except sqlite3.IntegrityError as ie:
                    log.warning("Migration %s skipped due to integrity constraint: %s", migration_id, ie)
                    conn.execute(
                        "INSERT OR IGNORE INTO schema_migrations (migration_id, applied_at) VALUES (?, ?)",
                        (migration_id, datetime.now(timezone.utc).isoformat()),
                    )
                    conn.commit()
                except sqlite3.OperationalError as e:
                    err_l = str(e).lower()
                    if "duplicate column" not in err_l and "already exists" not in err_l:
                        raise
                    conn.execute(
                        "INSERT OR IGNORE INTO schema_migrations (migration_id, applied_at) VALUES (?, ?)",
                        (migration_id, datetime.now(timezone.utc).isoformat()),
                    )
                    conn.commit()
        try:
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_paper_trades_signal_key ON paper_trades (signal_key) WHERE signal_key IS NOT NULL"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_paper_leg_group ON paper_trades (leg_group_id, status)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_ml_symbol_status ON multi_leg_trades (symbol, status)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_mll_status ON multi_leg_legs (status)"
            )
            conn.commit()
        except sqlite3.OperationalError:
            pass
    finally:
        conn.close()
    log.info("DB initialised at %s", DB_PATH)


def insert_snapshots(rows: list[dict]) -> int:
    if not rows:
        return 0
    sql = """
        INSERT OR REPLACE INTO option_chain_snapshots
            (fetched_at, symbol, expiry, strike, option_type, ltp, ltp_change_pct, oi,
             oi_change_pct, oi_change, volume, iv, bid, ask, delta, underlying_price, fetcher_source)
        VALUES
            (:fetched_at, :symbol, :expiry, :strike, :option_type, :ltp, :ltp_change_pct, :oi,
             :oi_change_pct, :oi_change, :volume, :iv, :bid, :ask, :delta, :underlying_price, :fetcher_source)
    """
    keys = (
        "fetched_at", "symbol", "expiry", "strike", "option_type", "ltp", "ltp_change_pct", "oi",
        "oi_change_pct", "oi_change", "volume", "iv", "bid", "ask", "delta", "underlying_price", "fetcher_source"
    )
    normalized_rows = [{k: r.get(k) for k in keys} for r in rows]
    with get_conn() as conn:
        conn.executemany(sql, normalized_rows)
    return len(rows)


def insert_underlying_price(
    symbol: str, price: float, pct_change: float | None, fetched_at: str
) -> None:
    sql = """
        INSERT INTO underlying_price (fetched_at, symbol, price, pct_change)
        VALUES (?, ?, ?, ?)
    """
    with get_conn() as conn:
        conn.execute(sql, (fetched_at, symbol, price, pct_change))


def insert_alert(alert: dict) -> int:
    sql = """
        INSERT INTO anomaly_alerts
            (fired_at, symbol, alert_type, strike, option_type, expiry,
             detail_json, telegram_sent, severity, digest_id)
        VALUES
            (:fired_at, :symbol, :alert_type, :strike, :option_type, :expiry,
             :detail_json, :telegram_sent,
             :severity, :digest_id)
        RETURNING id
    """
    row_data = {
        **alert,
        "severity": alert.get("severity", "LOW"),
        "digest_id": alert.get("digest_id"),
    }
    with get_conn() as conn:
        row = conn.execute(sql, row_data).fetchone()
        return row["id"]


def mark_telegram_sent(alert_id: int) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE anomaly_alerts SET telegram_sent=1 WHERE id=?", (alert_id,)
        )


def get_previous_snapshot(
    symbol: str, expiry: str, strike: float, option_type: str
) -> dict | None:
    sql = """
        SELECT * FROM option_chain_snapshots
        WHERE symbol=? AND expiry=? AND strike=? AND option_type=?
        ORDER BY fetched_at DESC
        LIMIT 1
    """
    with get_conn(read_only=True) as conn:
        row = conn.execute(sql, (symbol, expiry, strike, option_type)).fetchone()
        return dict(row) if row else None


def get_previous_underlying(symbol: str, *args, **kwargs) -> dict | None:
    sql = """
        SELECT * FROM underlying_price
        WHERE symbol=?
        ORDER BY fetched_at DESC
        LIMIT 1
    """
    with get_conn(read_only=True) as conn:
        row = conn.execute(sql, (symbol,)).fetchone()
        return dict(row) if row else None


def get_previous_underlying_before(symbol: str, fetched_at: str, *args, **kwargs) -> dict | None:
    from config.runtime_config import get_scan_frequency_mcx, get_scan_frequency_nse
    from config.symbol_classes import get_symbol_class

    class_key = get_symbol_class(symbol)
    if class_key == "MCX_COMMODITY":
        freq_min = get_scan_frequency_mcx()
    else:
        freq_min = get_scan_frequency_nse()

    # Parse fetched_at to UTC — always use this as reference, NOT datetime.now()
    try:
        ts = fetched_at.replace("Z", "+00:00")
        curr_dt = datetime.fromisoformat(ts)
        if curr_dt.tzinfo is None:
            curr_dt = curr_dt.replace(tzinfo=timezone.utc)
        else:
            curr_dt = curr_dt.astimezone(timezone.utc)
    except Exception:
        log = logging.getLogger(__name__)
        log.warning(
            "Cannot parse fetched_at=%s — falling back to current time", fetched_at
        )
        curr_dt = datetime.now(timezone.utc)

    target_time = curr_dt - timedelta(minutes=freq_min)
    # Allow ±2x frequency window to find the previous scan's underlying
    window_sec = freq_min * 2 * 60
    window_start = (target_time - timedelta(seconds=window_sec)).isoformat()
    window_end = curr_dt.isoformat()

    sql = """
        SELECT * FROM underlying_price
        WHERE symbol=? AND fetched_at >= ? AND fetched_at < ?
        ORDER BY fetched_at DESC
        LIMIT 20
    """
    with get_conn(read_only=True) as conn:
        rows = conn.execute(sql, (symbol, window_start, window_end)).fetchall()
        if not rows:
            return None

        best_row = None
        min_diff = None
        for r in rows:
            try:
                row_str = r["fetched_at"].replace("Z", "+00:00")
                row_dt = datetime.fromisoformat(row_str)
                if row_dt.tzinfo is None:
                    row_dt = row_dt.replace(tzinfo=timezone.utc)
                else:
                    row_dt = row_dt.astimezone(timezone.utc)

                diff = abs((row_dt - target_time).total_seconds())
                if min_diff is None or diff < min_diff:
                    min_diff = diff
                    best_row = r
            except Exception:
                continue

        # Staleness guard: if the closest row is > 3x frequency away, reject
        if best_row and min_diff is not None and min_diff > freq_min * 3 * 60:
            return None

        return dict(best_row) if best_row else None


def get_previous_underlying_for_expiry(
    symbol: str, expiry: str, fetched_at: str | None = None
) -> float | None:
    """
    Get the most recent underlying price for a specific symbol and contract expiry
    from option_chain_snapshots. This ensures cross-expiry basis differences
    (e.g., rollover contango/backwardation) are never mistaken for price moves.
    """
    if fetched_at:
        sql = """
            SELECT underlying_price FROM option_chain_snapshots
            WHERE symbol=? AND expiry=? AND underlying_price IS NOT NULL AND underlying_price > 0
              AND fetched_at < ?
            ORDER BY fetched_at DESC
            LIMIT 1
        """
        params = (symbol, expiry, fetched_at)
    else:
        sql = """
            SELECT underlying_price FROM option_chain_snapshots
            WHERE symbol=? AND expiry=? AND underlying_price IS NOT NULL AND underlying_price > 0
            ORDER BY fetched_at DESC
            LIMIT 1
        """
        params = (symbol, expiry)

    with get_conn(read_only=True) as conn:
        row = conn.execute(sql, params).fetchone()
        return float(row["underlying_price"]) if row and row["underlying_price"] is not None else None


def get_last_recorded_expiry(
    symbol: str, fetched_at: str | None = None
) -> str | None:
    """
    Get the most recent option contract expiry recorded for symbol.
    Useful for auto-detecting contract expiry rollovers across scans.
    """
    if fetched_at:
        sql = """
            SELECT expiry FROM option_chain_snapshots
            WHERE symbol=? AND expiry IS NOT NULL AND fetched_at < ?
            ORDER BY fetched_at DESC
            LIMIT 1
        """
        params = (symbol, fetched_at)
    else:
        sql = """
            SELECT expiry FROM option_chain_snapshots
            WHERE symbol=? AND expiry IS NOT NULL
            ORDER BY fetched_at DESC
            LIMIT 1
        """
        params = (symbol,)
    with get_conn(read_only=True) as conn:
        row = conn.execute(sql, params).fetchone()
        return str(row["expiry"]) if row and row["expiry"] else None


def get_latest_snapshots_for_symbol(symbol: str, expiry: str) -> list[dict]:
    sql = """
        SELECT * FROM option_chain_snapshots
        WHERE symbol=? AND expiry=? AND fetched_at=(
            SELECT MAX(fetched_at) FROM option_chain_snapshots WHERE symbol=? AND expiry=?
        )
        ORDER BY strike
    """
    with get_conn(read_only=True) as conn:
        rows = conn.execute(sql, (symbol, expiry, symbol, expiry)).fetchall()
        return [dict(r) for r in rows]


def get_prev_snapshots_bulk(
    symbol: str, expiry: str, fetched_at: str | None = None
) -> dict[tuple, dict]:
    """
    Fetch the previous bulk snapshot (option chain) for a symbol/expiry pair.

    BUG-007 FIX: Now accepts an optional `fetched_at` parameter to use as the
    reference time instead of `datetime.now()`. This aligns with the pattern
    in `get_previous_underlying_before()` and prevents noise-suppression
    failures on delayed scan cycles where `now()` drifts from the actual
    scan timestamp.

    Args:
        symbol: Trading symbol (e.g., "NIFTY")
        expiry: Expiry date string
        fetched_at: Optional ISO timestamp to use as reference time.
                   If None, uses datetime.now(timezone.utc).

    Returns:
        Dict mapping (strike, option_type) tuples to snapshot row dicts.
    """
    from config.runtime_config import get_scan_frequency_mcx, get_scan_frequency_nse
    from config.symbol_classes import get_symbol_class

    class_key = get_symbol_class(symbol)
    if class_key == "MCX_COMMODITY":
        freq_min = get_scan_frequency_mcx()
    else:
        freq_min = get_scan_frequency_nse()

    # BUG-007 FIX: Use fetched_at parameter if provided, else fall back to now()
    if fetched_at:
        try:
            ts = fetched_at.replace("Z", "+00:00")
            now_utc = datetime.fromisoformat(ts)
            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=timezone.utc)
            else:
                now_utc = now_utc.astimezone(timezone.utc)
        except Exception:
            log.warning(
                "get_prev_snapshots_bulk: cannot parse fetched_at=%s, falling back to now()",
                fetched_at,
            )
            now_utc = datetime.now(timezone.utc)
    else:
        now_utc = datetime.now(timezone.utc)

    target_time = now_utc - timedelta(minutes=freq_min)

    # Fetch distinct fetched_at values to find the one closest to target_time
    sql_fetched_ats = """
        SELECT DISTINCT fetched_at FROM option_chain_snapshots
        WHERE symbol=? AND expiry=?
        ORDER BY fetched_at DESC
        LIMIT 50
    """
    with get_conn(read_only=True) as conn:
        rows = conn.execute(sql_fetched_ats, (symbol, expiry)).fetchall()
        if not rows:
            return {}

        fetched_ats = []
        for r in rows:
            fetched_at_str = r["fetched_at"]
            try:
                fs = fetched_at_str.replace("Z", "+00:00")
                dt = datetime.fromisoformat(fs)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                else:
                    dt = dt.astimezone(timezone.utc)

                # Ignore snapshots that are too close to 'now' (e.g. less than 5 seconds ago)
                # to prevent picking the current scan if it was already inserted.
                if (now_utc - dt).total_seconds() > 5:
                    fetched_ats.append((fetched_at_str, dt))
            except Exception:
                continue

        if not fetched_ats:
            # All stored snapshots were inserted in the last 5 seconds — no valid baseline.
            return {}

        # Find the fetched_at closest to target_time
        best_fetched_at_str = None
        best_dt = None
        min_diff = None
        for fs, dt in fetched_ats:
            diff = abs((dt - target_time).total_seconds())
            if min_diff is None or diff < min_diff:
                min_diff = diff
                best_fetched_at_str = fs
                best_dt = dt

        # ── Staleness guard ────────────────────────────────────────────────────
        # If the best candidate is older than max_age_minutes, it belongs to a
        # different trading session (e.g. Thursday close vs Monday open).
        # Returning stale baselines causes every OI value to look like a massive
        # spike (+91000%) which floods anomaly detection with false positives.
        # NSE: 4h cap   MCX: 6h cap
        if class_key == "MCX_COMMODITY":
            max_age_minutes = 360  # 6 hours
        else:
            max_age_minutes = 240  # 4 hours

        if best_dt is not None:
            age_minutes = (now_utc - best_dt).total_seconds() / 60
            # Handle cross-session: if best_dt is in the future relative to now_utc
            # (e.g., yesterday's 10:00 UTC vs today's 04:00 UTC), the age is negative
            # which means the baseline belongs to a different trading session.
            if age_minutes < 0 or age_minutes > max_age_minutes:
                import logging as _log

                _log.getLogger(__name__).debug(
                    "[schema] get_prev_snapshots_bulk: %s prev snapshot age=%.0f min "
                    "(> %d min cap or cross-session) — returning empty baseline to suppress cross-session noise",
                    symbol,
                    age_minutes,
                    max_age_minutes,
                )
                return {}

            # Session boundary check: if previous scan and current scan are on different
            # IST calendar days, treat as cross-session to avoid false OI spikes
            # at market open (e.g., yesterday 15:30 vs today 09:30 = different trading day).
            try:
                ist = timezone(timedelta(hours=5, minutes=30))
                now_ist = now_utc.astimezone(ist)
                prev_ist = best_dt.astimezone(ist)
                if now_ist.date() != prev_ist.date():
                    import logging as _log

                    _log.getLogger(__name__).debug(
                        "[schema] get_prev_snapshots_bulk: %s cross-session (prev=%s, now=%s) — "
                        "returning empty baseline",
                        symbol,
                        prev_ist.strftime("%Y-%m-%d %H:%M IST"),
                        now_ist.strftime("%Y-%m-%d %H:%M IST"),
                    )
                    return {}
            except Exception:
                pass

        # Fetch all snapshots matching this best_fetched_at_str
        sql_select = """
            SELECT * FROM option_chain_snapshots
            WHERE symbol=? AND expiry=? AND fetched_at=?
        """
        result_rows = conn.execute(
            sql_select, (symbol, expiry, best_fetched_at_str)
        ).fetchall()
        return {(r["strike"], r["option_type"]): dict(r) for r in result_rows}


def get_latest_option_snapshot(
    symbol: str, expiry: str, strike: float, option_type: str, max_age_minutes: int | None = 15
) -> dict | None:
    """Fetch the most recent option chain snapshot for a specific symbol, expiry, strike, and option_type.

    C1 FIX: Default max_age_minutes=15 prevents stale (yesterday/last week) snapshots from being
    returned when the current chain is missing. Pass None to disable the freshness guard.
    """
    from datetime import datetime, timedelta, timezone

    base_sym = symbol.upper().split()[0] if symbol else ""
    if max_age_minutes is not None:
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)).isoformat()
        sql = """
            SELECT * FROM option_chain_snapshots
            WHERE (symbol=? OR symbol=?) AND expiry=? AND ABS(strike - ?) < 0.01 AND option_type=?
              AND ltp IS NOT NULL AND ltp > 0 AND fetched_at >= ?
            ORDER BY fetched_at DESC LIMIT 1
        """
        params = (symbol, base_sym, expiry, float(strike), str(option_type).upper(), cutoff)
    else:
        sql = """
            SELECT * FROM option_chain_snapshots
            WHERE (symbol=? OR symbol=?) AND expiry=? AND ABS(strike - ?) < 0.01 AND option_type=?
              AND ltp IS NOT NULL AND ltp > 0
            ORDER BY fetched_at DESC LIMIT 1
        """
        params = (symbol, base_sym, expiry, float(strike), str(option_type).upper())
    with get_conn(read_only=True) as conn:
        row = conn.execute(sql, params).fetchone()
        return dict(row) if row else None


def get_latest_n_underlying(symbol: str, n: int = 4) -> list[dict]:
    sql = """
        SELECT * FROM underlying_price WHERE symbol=?
        ORDER BY fetched_at DESC LIMIT ?
    """
    with get_conn(read_only=True) as conn:
        rows = conn.execute(sql, (symbol, n)).fetchall()
        return [dict(r) for r in rows]


def get_latest_n_snapshots(symbol: str, expiry: str, n: int = 3) -> list[list[dict]]:
    times_sql = """
        SELECT DISTINCT fetched_at FROM option_chain_snapshots
        WHERE symbol=? AND expiry=?
        ORDER BY fetched_at DESC LIMIT ?
    """
    with get_conn(read_only=True) as conn:
        times = [r[0] for r in conn.execute(times_sql, (symbol, expiry, n)).fetchall()]
        if not times:
            return []
        placeholders = ",".join("?" * len(times))
        all_rows = conn.execute(
            f"SELECT * FROM option_chain_snapshots "
            f"WHERE symbol=? AND expiry=? AND fetched_at IN ({placeholders}) "
            f"ORDER BY fetched_at DESC, strike",
            (symbol, expiry, *times),
        ).fetchall()

    grouped: dict[str, list[dict]] = {t: [] for t in times}
    for row in all_rows:
        t = row["fetched_at"]
        if t in grouped:
            grouped[t].append(dict(row))
    return [grouped[t] for t in times if grouped[t]]


def get_alert_history(symbol: str | None = None, limit: int = 100) -> list[dict]:
    sql = "SELECT * FROM anomaly_alerts"
    params: list = []
    if symbol:
        sql += " WHERE symbol=?"
        params.append(symbol)
    sql += " ORDER BY fired_at DESC LIMIT ?"
    params.append(limit)
    with get_conn(read_only=True) as conn:
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]


def delete_alerts(symbol: str | None = None) -> int:
    with get_conn() as conn:
        if symbol:
            cur = conn.execute("DELETE FROM anomaly_alerts WHERE symbol=?", (symbol,))
            conn.execute("DELETE FROM alert_dedup WHERE symbol=?", (symbol,))
        else:
            cur = conn.execute("DELETE FROM anomaly_alerts")
            conn.execute("DELETE FROM alert_dedup")
        return cur.rowcount


def get_open_paper_trade(symbol: str) -> dict | None:
    sql = """
        SELECT * FROM paper_trades
        WHERE symbol=? AND status='OPEN' AND (setup_type IS NULL OR (setup_type != 'TIMEFRAME' AND setup_type != 'TFSS' AND setup_type != 'GeminiAI'))
        ORDER BY opened_at DESC
        LIMIT 1
    """
    with get_conn(read_only=True) as conn:
        row = conn.execute(sql, (symbol,)).fetchone()
        return dict(row) if row else None


def get_all_open_paper_trades(symbol: str) -> list[dict]:
    sql = """
        SELECT * FROM paper_trades
        WHERE symbol=? AND status='OPEN'
        ORDER BY opened_at DESC
    """
    with get_conn(read_only=True) as conn:
        rows = conn.execute(sql, (symbol,)).fetchall()
        return [dict(r) for r in rows]


def get_open_timeframe_trades(symbol: str, table: str = "paper_trades") -> list[dict]:
    if table not in ("paper_trades", "live_trades"):
        table = "paper_trades"
    sql = f"""
        SELECT * FROM {table}
        WHERE symbol=? AND status='OPEN' AND setup_type='TIMEFRAME'
        ORDER BY opened_at DESC
    """
    with get_conn(read_only=True) as conn:
        rows = conn.execute(sql, (symbol,)).fetchall()
        return [dict(r) for r in rows]


def get_open_tfss_legs(symbol: str, table: str = "paper_trades") -> list[dict]:
    """All open TFSS legs for symbol, both sides, all tranches."""
    if table not in ("paper_trades", "live_trades"):
        table = "paper_trades"
    sql = f"""
        SELECT * FROM {table}
        WHERE symbol=? AND status='OPEN' AND setup_type='TFSS'
        ORDER BY option_type, tranche_index
    """
    with get_conn(read_only=True) as conn:
        rows = conn.execute(sql, (symbol,)).fetchall()
        return [dict(r) for r in rows]


def get_scan_summary_at_least_1h_old(
    symbol: str, current_fetched_at: str
) -> dict | None:
    try:
        curr_dt = datetime.fromisoformat(current_fetched_at.replace("Z", "+00:00"))
    except Exception:
        return None

    sql = """
        SELECT total_ce_oi, total_pe_oi, fetched_at FROM scan_summaries
        WHERE symbol=?
        ORDER BY fetched_at DESC
        LIMIT 50
    """
    with get_conn(read_only=True) as conn:
        rows = conn.execute(sql, (symbol,)).fetchall()
        for row in rows:
            try:
                row_dt = datetime.fromisoformat(
                    row["fetched_at"].replace("Z", "+00:00")
                )
                if curr_dt - row_dt >= timedelta(hours=1):
                    return dict(row)
            except Exception:
                continue
    return None


def get_today_scan_count(symbol: str, current_fetched_at: str) -> int:
    """
    Return count of scan summaries saved for the current IST calendar day.

    P3 fix (#14): Uses IST midnight as the day boundary (UTC+05:30) instead
    of UTC midnight. Previously a scan at 00:30 UTC (06:00 IST) on a new
    IST calendar day was counted against the prior day's quota because the
    UTC date string was used directly for the LIKE comparison.
    """
    try:
        # Parse fetched_at (may be UTC ISO string with or without Z/offset)
        ts = current_fetched_at.replace("Z", "+00:00")
        dt_utc = datetime.fromisoformat(ts)
        if dt_utc.tzinfo is None:
            dt_utc = dt_utc.replace(tzinfo=timezone.utc)
        dt_ist = dt_utc.astimezone(_IST)
        ist_date_str = dt_ist.strftime("%Y-%m-%d")
    except Exception:
        # Fallback: strip date prefix from raw string (UTC, best-effort)
        ist_date_str = current_fetched_at.split("T")[0]

    # fetched_at is stored as UTC ISO strings; compute IST day window in UTC
    # and query with a BETWEEN so the index on fetched_at is used.
    try:
        ist_midnight = datetime(
            int(ist_date_str[:4]),
            int(ist_date_str[5:7]),
            int(ist_date_str[8:10]),
            tzinfo=_IST,
        )
        window_start_utc = ist_midnight.astimezone(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%S"
        )
        window_end_ist = ist_midnight + timedelta(days=1)
        window_end_utc = window_end_ist.astimezone(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%S"
        )
    except Exception:
        # Fallback to UTC date LIKE (pre-fix behaviour)
        date_str = current_fetched_at.split("T")[0]
        sql = "SELECT COUNT(*) FROM scan_summaries WHERE symbol=? AND fetched_at LIKE ?"
        with get_conn(read_only=True) as conn:
            row = conn.execute(sql, (symbol, f"{date_str}%")).fetchone()
        return row[0] if row else 0

    sql = """
        SELECT COUNT(*) FROM scan_summaries
        WHERE symbol = ?
          AND fetched_at >= ?
          AND fetched_at <  ?
    """
    with get_conn(read_only=True) as conn:
        row = conn.execute(sql, (symbol, window_start_utc, window_end_utc)).fetchone()
    return int(row[0]) if row else 0


def get_scan_summary_n_scans_ago(symbol: str, n: int) -> dict | None:
    """
    Return the scan_summary row at OFFSET n (0-indexed).
    n=0 returns the most recent summary, n=1 returns the 2nd most recent, etc.
    """
    sql = """
        SELECT total_ce_oi, total_pe_oi, fetched_at FROM scan_summaries
        WHERE symbol=?
        ORDER BY fetched_at DESC
        LIMIT 1 OFFSET ?
    """
    with get_conn(read_only=True) as conn:
        row = conn.execute(sql, (symbol, n)).fetchone()
        return dict(row) if row else None


def get_recent_scan_verdicts(symbol: str, limit: int = 50) -> list[dict]:
    """Fetch recent scan verdict labels for a symbol from scan_summaries within the last 24h."""
    sql = """
        SELECT verdict_label FROM scan_summaries
        WHERE symbol = ?
          AND verdict_label IS NOT NULL
          AND fetched_at >= datetime('now', '-24 hours')
        ORDER BY fetched_at DESC
        LIMIT ?
    """
    with get_conn(read_only=True) as conn:
        rows = conn.execute(sql, (symbol, limit)).fetchall()
        return [dict(r) for r in rows]


def get_recent_alerts_for_symbol(symbol: str, limit: int = 50) -> list[dict]:
    """Compatibility alias for get_recent_scan_verdicts (used by trend_analysis)."""
    return get_recent_scan_verdicts(symbol, limit)


def insert_paper_trade(trade: dict) -> int:
    """
    Insert a new paper trade row.
    B10: Uses INSERT OR IGNORE when signal_key is present — safe against
    duplicate rows on pipeline retry after crash. Returns 0 if deduped.
    """
    from config.settings import LOT_SIZES

    signal_key = trade.get("signal_key")
    verb = "INSERT OR IGNORE" if signal_key else "INSERT"

    sql = f"""
        {verb} INTO paper_trades
            (opened_at, symbol, expiry, verdict_label, side, option_type, strike, entry_underlying,
             entry_premium, sl_underlying, sl_premium, target_underlying, target_premium,
             lots, lot_size, status, reason, digest_id,
             trade_status, setup_type, decision_reason,
             confidence_score, entry_quality_score, trend_alignment_score, regime_score,
             signal_key, pyramid_level, max_favorable_r,
             price_change_pct, pcr, ce_oi_change, pe_oi_change, underlying,
             support, resistance, max_pain, days_to_expiry, chart_conflict,
              rsi_1h, rsi_3h, regime, entry_dev_pct, leg_group_id, tranche_index, snapshot_id, ai_model_name, initial_sl_underlying, config_version)
        VALUES
            (:opened_at, :symbol, :expiry, :verdict_label, :side, :option_type, :strike, :entry_underlying,
             :entry_premium, :sl_underlying, :sl_premium, :target_underlying, :target_premium,
             :lots, :lot_size, :status, :reason, :digest_id,
             :trade_status, :setup_type, :decision_reason,
             :confidence_score, :entry_quality_score, :trend_alignment_score, :regime_score,
             :signal_key, :pyramid_level, :max_favorable_r,
             :price_change_pct, :pcr, :ce_oi_change, :pe_oi_change, :underlying,
             :support, :resistance, :max_pain, :days_to_expiry, :chart_conflict,
             :rsi_1h, :rsi_3h, :regime, :entry_dev_pct, :leg_group_id, :tranche_index, :snapshot_id, :ai_model_name, :initial_sl_underlying, :config_version)
        RETURNING id
    """
    row_data = {
        "side": trade.get("side", "BUY"),
        "trade_status": trade.get("trade_status", "TRIGGERED_CORE"),
        "setup_type": trade.get("setup_type"),
        "decision_reason": trade.get("decision_reason"),
        "confidence_score": trade.get("confidence_score"),
        "entry_quality_score": trade.get("entry_quality_score"),
        "trend_alignment_score": trade.get("trend_alignment_score"),
        "regime_score": trade.get("regime_score"),
        "signal_key": signal_key,
        "pyramid_level": trade.get("pyramid_level", 1),
        "max_favorable_r": trade.get("max_favorable_r", 0.0),
        "leg_group_id": trade.get("leg_group_id"),
        "tranche_index": trade.get("tranche_index", 0),
        "snapshot_id": trade.get("snapshot_id"),
        "ai_model_name": trade.get("ai_model_name"),
        "initial_sl_underlying": trade.get("initial_sl_underlying") if trade.get("initial_sl_underlying") is not None else trade.get("sl_underlying"),
        "config_version": trade.get("config_version"),
        "lot_size": trade["lot_size"]
        if "lot_size" in trade
        else LOT_SIZES.get(trade.get("symbol", "").upper(), 1),
        # Phase 0: ML feature columns (captured at trade open time)
        "price_change_pct": trade.get("price_change_pct"),
        "pcr": trade.get("pcr"),
        "ce_oi_change": trade.get("ce_oi_change"),
        "pe_oi_change": trade.get("pe_oi_change"),
        "underlying": trade.get("underlying"),
        "support": trade.get("support"),
        "resistance": trade.get("resistance"),
        "max_pain": trade.get("max_pain"),
        "days_to_expiry": trade.get("days_to_expiry"),
        "chart_conflict": trade.get("chart_conflict"),
        "rsi_1h": trade.get("rsi_1h"),
        "rsi_3h": trade.get("rsi_3h"),
        "regime": trade.get("regime"),
        "entry_dev_pct": trade.get("entry_dev_pct"),
        **{
            k: trade.get(k)
            for k in (
                "opened_at",
                "symbol",
                "expiry",
                "verdict_label",
                "option_type",
                "strike",
                "entry_underlying",
                "entry_premium",
                "sl_underlying",
                "sl_premium",
                "target_underlying",
                "target_premium",
                "lots",
                "status",
                "reason",
                "digest_id",
            )
        },
    }
    from src.engine.trade_audit import validate_trade_entry_data, _alert

    is_valid, rej_reason, issues = validate_trade_entry_data(row_data)
    if not is_valid:
        log.error("insert_paper_trade: rejected invalid trade data: %s (%s)", rej_reason, issues)
        _alert("paper_trades:PRE_REJECT", 0, {"reason": rej_reason, **issues})
        return 0

    with get_conn() as conn:
        row = conn.execute(sql, row_data).fetchone()
    trade_id = int(row["id"]) if row else 0
    if trade_id:
        try:
            from src.engine.trade_audit import audit_trade_entry

            audit_trade_entry("paper_trades", trade_id)
        except Exception:
            log.exception("insert_paper_trade: accounting audit failed for trade %s", trade_id)
    return trade_id


def insert_scan_summary(summary: dict, is_fallback: bool = False) -> None:
    sql = """
        INSERT INTO scan_summaries
            (symbol, expiry, fetched_at, digest_id, underlying, atm_strike,
             total_ce_oi, total_pe_oi, ce_oi_change, pe_oi_change, pcr, max_pain,
             support, resistance, verdict_label, confidence,
             candle_1h, candle_3h, top_signal_type, top_signal_strike,
             top_signal_option_type, top_signal_severity, top_signal_oi_pct,
             trend_bias, trend_strength, market_regime, is_fallback)
        VALUES
            (:symbol, :expiry, :fetched_at, :digest_id, :underlying, :atm_strike,
             :total_ce_oi, :total_pe_oi, :ce_oi_change, :pe_oi_change, :pcr, :max_pain,
             :support, :resistance, :verdict_label, :confidence,
             :candle_1h, :candle_3h, :top_signal_type, :top_signal_strike,
             :top_signal_option_type, :top_signal_severity, :top_signal_oi_pct,
             :trend_bias, :trend_strength, :market_regime, :is_fallback)
    """
    row_data = {**summary, "is_fallback": 1 if is_fallback else 0}
    with get_conn() as conn:
        conn.execute(sql, row_data)


# ── Transaction cost model (Autopsy fix 4) ─────────────────────────────────
# Costs are approximate but directionally correct for NSE/MCX retail accounts:
#   Options: STT 0.0625% on sell-side premium turnover + ₹20 brokerage + ₹5 exchange
#   Futures: STT 0.01%   on sell-side notional turnover + ₹20 brokerage + ₹5 exchange
# These are per-leg figures. Round-trip (entry + exit) costs are 2× this amount.
# Override this function to plug in broker-specific actuals (e.g. Zerodha / Dhan).


def _calc_transaction_costs(
    option_type: str,
    side: str,
    entry_premium: float,
    entry_underlying: float,
    exit_premium: float,
    exit_underlying: float,
    lot_size: int,
    lots: int,
    symbol: str = "",
    *,
    entry_date: date | None = None,
    exit_date: date | None = None,
) -> float:
    """Delegate transaction cost estimates to the centralized accounting engine."""
    from src.engine.accounting import calculate_transaction_costs

    return calculate_transaction_costs(
        option_type=option_type,
        side=side,
        entry_premium=entry_premium,
        entry_underlying=entry_underlying,
        exit_premium=exit_premium,
        exit_underlying=exit_underlying,
        lot_size=lot_size,
        lots=lots,
        symbol=symbol,
        entry_date=entry_date,
        exit_date=exit_date,
    )


def close_paper_trade(
    trade_id: int,
    closed_at: str,
    exit_underlying: float,
    exit_premium: float | None,
    status: str,
    reason: str = "",
) -> None:
    """Close a paper trade and calculate net P&L (post transaction costs)."""
    from config.settings import LOT_SIZES
    from src.engine.trade_audit import validate_trade_close_data

    is_valid, rej_reason = validate_trade_close_data("paper_trades", trade_id, exit_underlying, exit_premium)
    if not is_valid:
        log.error("close_paper_trade: pre-close validation failed for trade %s: %s", trade_id, rej_reason)
        return

    with get_conn() as conn:
        row = conn.execute(
            "SELECT symbol, expiry, option_type, verdict_label, entry_underlying, entry_premium, lots, lot_size, strike, side, setup_type, target_underlying FROM paper_trades WHERE id=? AND status='OPEN'",
            (trade_id,),
        ).fetchone()
        if not row:
            log.debug(
                "close_paper_trade: trade %s not found or already closed, skipping",
                trade_id,
            )
            return

        symbol = row["symbol"]
        expiry = row["expiry"]
        option_type = row["option_type"]
        verdict_label = row["verdict_label"] or ""
        entry_underlying = float(row["entry_underlying"] or 0.0)
        entry_premium = float(row["entry_premium"] or 0.0)
        lots = int(row["lots"] or 1)
        side = row["side"] or "BUY"

        stored_lot_size = row["lot_size"]
        # P0-05 FIX: Extract base symbol for LOT_SIZES lookup (handles "NIFTY 22000 CE 25Jun" format)
        base_symbol = symbol.upper().split()[0] if symbol else symbol.upper()
        lot_size = (
            int(stored_lot_size)
            if stored_lot_size is not None
            else LOT_SIZES.get(base_symbol, 1)
        )

        strike = float(row["strike"] or 0.0)

        if option_type in ("CE", "PE"):
            from src.engine.trade_plan import is_valid_option_premium

            # Validate passed exit_premium
            if exit_premium and (exit_premium <= 0 or not is_valid_option_premium(strike, option_type, exit_premium, exit_underlying)):
                log.warning(
                    "close_paper_trade: trade %s %s %s strike=%.2f exit_premium=%.2f failed sanity check against spot=%.2f — discarding",
                    trade_id, symbol, option_type, strike, exit_premium, exit_underlying
                )
                exit_premium = None

            if (
                entry_premium
                and entry_premium > 0
                and exit_premium
                and exit_premium > 0
            ):
                # Apply realistic premium-dependent slippage (0.5% of premium, min ₹0.05)
                slippage = max(0.05, round(exit_premium * 0.005, 2))
                if side == "SELL":
                    # Buying to close: adverse slippage raises cost
                    final_exit_premium = round(exit_premium + slippage, 2)
                    pnl_points = entry_premium - final_exit_premium
                else:
                    # Selling to close: adverse slippage lowers proceeds
                    final_exit_premium = max(0.05, round(exit_premium - slippage, 2))
                    pnl_points = final_exit_premium - entry_premium
                exit_premium = final_exit_premium
            elif entry_premium and entry_premium > 0:
                estimated_exit = None
                snaps = conn.execute(
                    "SELECT ltp, bid, ask FROM option_chain_snapshots WHERE symbol=? AND expiry=? AND strike=? AND option_type=? AND ltp IS NOT NULL AND ltp > 0 ORDER BY fetched_at DESC LIMIT 10",
                    (symbol.upper(), expiry, strike, option_type),
                ).fetchall()
                for snap_row in snaps:
                    cand_ltp = float(snap_row["ltp"])
                    if is_valid_option_premium(strike, option_type, cand_ltp, exit_underlying):
                        cand_bid = float(snap_row["bid"] or 0.0) if snap_row["bid"] is not None else 0.0
                        cand_ask = float(snap_row["ask"] or 0.0) if snap_row["ask"] is not None else 0.0
                        slippage = max(0.05, round(cand_ltp * 0.005, 2))
                        if side == "SELL":
                            # Buying to close -> Ask mark or LTP + slippage
                            estimated_exit = cand_ask if cand_ask > 0 else round(cand_ltp + slippage, 2)
                        else:
                            # Selling to close -> Bid mark or LTP - slippage
                            estimated_exit = cand_bid if cand_bid > 0 else max(0.05, round(cand_ltp - slippage, 2))
                        break

                if estimated_exit is None:
                    # Delta-underlying movement estimation fallback
                    delta_und = float(exit_underlying) - entry_underlying
                    opt = option_type.upper()
                    if opt == "CE":
                        raw_mon = (float(exit_underlying) - strike) / (float(exit_underlying) * 0.02) if exit_underlying > 0 else 0.0
                        moneyness = max(-1.0, min(1.0, raw_mon))
                        approx_delta = max(0.05, min(0.95, 0.5 + 0.3 * moneyness))
                        estimated_exit = max(0.05, entry_premium + approx_delta * delta_und)
                    else:
                        raw_mon = (strike - float(exit_underlying)) / (float(exit_underlying) * 0.02) if exit_underlying > 0 else 0.0
                        moneyness = max(-1.0, min(1.0, raw_mon))
                        approx_delta = max(0.05, min(0.95, 0.5 + 0.3 * moneyness))
                        estimated_exit = max(0.05, entry_premium - approx_delta * delta_und)
                    log.info(
                        "close_paper_trade: trade %s %s %s strike=%.2f calculated delta-based estimated exit_premium=%.2f (entry=%.2f, delta_spot=%.2f)",
                        trade_id, symbol, option_type, strike, estimated_exit, entry_premium, delta_und
                    )

                exit_premium = round(estimated_exit, 2)
                if side == "SELL":
                    pnl_points = entry_premium - exit_premium
                else:
                    pnl_points = exit_premium - entry_premium
            else:
                pnl_points = 0.0
        else:
            # Futures P&L with target clamping
            # Target limit fill clamping: limit orders fill at target price, not runaway spike ticks
            target_underlying = float(row["target_underlying"] or 0.0) if "target_underlying" in row.keys() else 0.0
            if status == "CLOSED_TARGET" and target_underlying > 0:
                if side == "SELL" and float(exit_underlying) < target_underlying:
                    exit_underlying = target_underlying
                elif side == "BUY" and float(exit_underlying) > target_underlying:
                    exit_underlying = target_underlying

        from src.engine.accounting import calculate_single_trade_pnl
        pnl_points, gross_pnl_rupees, pnl_rupees, tx_cost = calculate_single_trade_pnl(
            option_type=option_type,
            side=side,
            entry_underlying=entry_underlying,
            exit_underlying=float(exit_underlying or 0.0),
            entry_premium=entry_premium,
            exit_premium=float(exit_premium or 0.0),
            lots=lots,
            lot_size=lot_size,
            symbol=symbol,
        )
        log.debug(
            "close_paper_trade id=%s: gross=%.2f tx_cost=%.2f net=%.2f",
            trade_id,
            gross_pnl_rupees,
            tx_cost,
            pnl_rupees,
        )

        if (pnl_rupees > 0 or pnl_points > 0) and status in ("CLOSED_SL", "SL_HIT"):
            log.warning(
                "close_paper_trade id=%s: Auto-correcting status from %s to CLOSED_TARGET (pnl_rupees=%.2f, pnl_points=%.2f)",
                trade_id,
                status,
                pnl_rupees,
                pnl_points,
            )
            status = "CLOSED_TARGET"

        conn.execute(
            """
            UPDATE paper_trades
            SET closed_at=?, exit_underlying=?, exit_premium=?, pnl_points=?, pnl_rupees=?, status=?, exit_reason=?
            WHERE id=? AND status='OPEN'
            """,
            (
                closed_at,
                exit_underlying,
                exit_premium,
                round(pnl_points, 4),
                round(pnl_rupees, 2),
                status,
                reason,
                trade_id,
            ),
        )

    try:
        from src.engine.trade_audit import audit_trade_close

        audit_trade_close("paper_trades", trade_id)
    except Exception:
        log.exception("close_paper_trade: accounting audit failed for trade %s", trade_id)

    # 2-Way Architecture: Feedback to Gemini Spark Shared Ledger if GeminiAI trade
    try:
        if row and row["setup_type"] == "GeminiAI":
            from src.engine.gemini_spark_feed import push_execution_feedback_to_ledger, sync_active_positions_snapshot
            push_execution_feedback_to_ledger("TRADE_CLOSED", {
                "trade_id": trade_id,
                "symbol": symbol,
                "side": row["side"],
                "fill_price": row["entry_underlying"],
                "exit_price": exit_underlying,
                "pnl_rupees": round(pnl_rupees, 2),
                "pnl_points": round(pnl_points, 4),
                "status": status,
                "reason": reason,
            })
            sync_active_positions_snapshot()
    except Exception as e:
        log.debug("close_paper_trade: gemini 2-way feedback skipped/failed: %s", e)



def list_paper_trades(symbol: str | None = None, limit: int = 300) -> list[dict]:
    sql = "SELECT * FROM paper_trades"
    params: list = []
    if symbol:
        sql += " WHERE symbol=?"
        params.append(symbol)
    sql += " ORDER BY opened_at DESC LIMIT ?"
    params.append(limit)
    with get_conn(read_only=True) as conn:
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]


def delete_expired_contracts() -> int:
    """Delete expired contract OI data from DB."""
    from datetime import datetime, timedelta, timezone

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    thirty_days_ago = (datetime.now(timezone.utc) - timedelta(days=30)).strftime(
        "%Y-%m-%d"
    )
    with get_conn() as conn:
        # Log per-symbol/per-expiry breakdown before deleting
        before = conn.execute(
            "SELECT symbol, expiry, COUNT(*) FROM option_chain_snapshots "
            "WHERE expiry < ? GROUP BY symbol, expiry ORDER BY symbol, expiry",
            (today,),
        ).fetchall()
        for sym, exp, cnt in before:
            log.info("[db]  Expired: %-15s expiry %s  (%d rows)", sym, exp, cnt)

        cur1 = conn.execute(
            "DELETE FROM option_chain_snapshots WHERE expiry < ?", (today,)
        )
        cur2 = conn.execute(
            "DELETE FROM scan_summaries WHERE fetched_at < ?", (thirty_days_ago,)
        )
        log.info(
            "[db] Deleted %d expired snapshots and %d expired scan summaries.",
            cur1.rowcount,
            cur2.rowcount,
        )
        return cur1.rowcount + cur2.rowcount


def get_open_live_trade(symbol: str) -> dict | None:
    sql = """
        SELECT * FROM live_trades
        WHERE symbol=? AND status='OPEN' AND (setup_type IS NULL OR (setup_type != 'TIMEFRAME' AND setup_type != 'TFSS' AND setup_type != 'GeminiAI'))
        ORDER BY opened_at DESC
        LIMIT 1
    """
    with get_conn(read_only=True) as conn:
        row = conn.execute(sql, (symbol,)).fetchone()
        return dict(row) if row else None


def get_open_live_timeframe_trades(symbol: str) -> list[dict]:
    sql = """
        SELECT * FROM live_trades
        WHERE symbol=? AND status='OPEN' AND setup_type='TIMEFRAME'
        ORDER BY opened_at DESC
    """
    with get_conn(read_only=True) as conn:
        rows = conn.execute(sql, (symbol,)).fetchall()
        return [dict(r) for r in rows]


def insert_live_trade(trade: dict, conn: sqlite3.Connection | None = None) -> int:
    signal_key = trade.get("signal_key")
    verb = "INSERT OR IGNORE" if signal_key else "INSERT"

    sql = f"""
        {verb} INTO live_trades
            (opened_at, symbol, expiry, verdict_label, side, option_type, strike, entry_underlying,
             entry_premium, sl_underlying, sl_premium, target_underlying, target_premium,
             lots, lot_size, status, reason, digest_id,
             trade_status, trade_mode, setup_type, decision_reason,
             confidence_score, entry_quality_score, trend_alignment_score, regime_score,
             signal_key, pyramid_level, max_favorable_r,
             broker_order_id, exit_order_id, gtt_order_id, broker_status, broker_message, exit_mode,
             price_change_pct, pcr, ce_oi_change, pe_oi_change, underlying,
             support, resistance, max_pain, days_to_expiry, chart_conflict,
              rsi_1h, rsi_3h, regime, entry_dev_pct, leg_group_id, tranche_index, snapshot_id, ai_model_name, initial_sl_underlying, config_version)
        VALUES
            (:opened_at, :symbol, :expiry, :verdict_label, :side, :option_type, :strike, :entry_underlying,
             :entry_premium, :sl_underlying, :sl_premium, :target_underlying, :target_premium,
             :lots, :lot_size, :status, :reason, :digest_id,
             :trade_status, :trade_mode, :setup_type, :decision_reason,
             :confidence_score, :entry_quality_score, :trend_alignment_score, :regime_score,
             :signal_key, :pyramid_level, :max_favorable_r,
             :broker_order_id, :exit_order_id, :gtt_order_id, :broker_status, :broker_message, :exit_mode,
             :price_change_pct, :pcr, :ce_oi_change, :pe_oi_change, :underlying,
             :support, :resistance, :max_pain, :days_to_expiry, :chart_conflict,
             :rsi_1h, :rsi_3h, :regime, :entry_dev_pct, :leg_group_id, :tranche_index, :snapshot_id, :ai_model_name, :initial_sl_underlying, :config_version)
        RETURNING id
    """
    _inferred_mode = (
        "SHADOW"
        if (
            str(trade.get("trade_status") or "").upper() == "SHADOW"
            or str(trade.get("broker_status") or "").upper() == "SHADOW"
            or str(trade.get("broker_order_id") or "").startswith("sh-")
        )
        else "LIVE"
    )
    row_data = {
        "side": trade.get("side", "BUY"),
        "trade_status": trade.get("trade_status", "TRIGGERED_CORE"),
        "trade_mode": str(trade.get("trade_mode") or _inferred_mode).upper(),
        "setup_type": trade.get("setup_type"),
        "decision_reason": trade.get("decision_reason"),
        "confidence_score": trade.get("confidence_score"),
        "entry_quality_score": trade.get("entry_quality_score"),
        "trend_alignment_score": trade.get("trend_alignment_score"),
        "regime_score": trade.get("regime_score"),
        "signal_key": signal_key,
        "pyramid_level": trade.get("pyramid_level", 1),
        "max_favorable_r": trade.get("max_favorable_r", 0.0),
        "broker_order_id": trade.get("broker_order_id"),
        "exit_order_id": trade.get("exit_order_id"),
        "gtt_order_id": trade.get("gtt_order_id"),
        "broker_status": trade.get("broker_status", "OPEN"),
        "broker_message": trade.get("broker_message"),
        "exit_mode": trade.get("exit_mode"),
        "snapshot_id": trade.get("snapshot_id"),
        "ai_model_name": trade.get("ai_model_name"),
        "initial_sl_underlying": trade.get("initial_sl_underlying") if trade.get("initial_sl_underlying") is not None else trade.get("sl_underlying"),
        "config_version": trade.get("config_version"),
        "leg_group_id": trade.get("leg_group_id"),
        "tranche_index": trade.get("tranche_index", 0),
        "lot_size": trade.get("lot_size")
        if trade.get("lot_size") is not None
        else LOT_SIZES.get(trade.get("symbol", "").upper().split()[0], 1),
        # Phase 0: ML feature columns (captured at trade open time)
        "price_change_pct": trade.get("price_change_pct"),
        "pcr": trade.get("pcr"),
        "ce_oi_change": trade.get("ce_oi_change"),
        "pe_oi_change": trade.get("pe_oi_change"),
        "underlying": trade.get("underlying"),
        "support": trade.get("support"),
        "resistance": trade.get("resistance"),
        "max_pain": trade.get("max_pain"),
        "days_to_expiry": trade.get("days_to_expiry"),
        "chart_conflict": trade.get("chart_conflict"),
        "rsi_1h": trade.get("rsi_1h"),
        "rsi_3h": trade.get("rsi_3h"),
        "regime": trade.get("regime"),
        "entry_dev_pct": trade.get("entry_dev_pct"),
        **{
            k: trade.get(k)
            for k in (
                "opened_at",
                "symbol",
                "expiry",
                "verdict_label",
                "option_type",
                "strike",
                "entry_underlying",
                "entry_premium",
                "sl_underlying",
                "sl_premium",
                "target_underlying",
                "target_premium",
                "lots",
                "status",
                "reason",
                "digest_id",
            )
        },
    }
    from src.engine.trade_audit import validate_trade_entry_data, audit_trade_entry, _alert

    is_valid, rej_reason, issues = validate_trade_entry_data(row_data)
    if not is_valid:
        log.error("insert_live_trade: rejected invalid trade data: %s (%s)", rej_reason, issues)
        _alert("live_trades:PRE_REJECT", 0, {"reason": rej_reason, **issues})
        return 0

    if conn is not None:
        row = conn.execute(sql, row_data).fetchone()
        trade_id = int(row["id"]) if row else 0
        if trade_id:
            try:
                audit_trade_entry("live_trades", trade_id)
            except Exception:
                log.exception("insert_live_trade: accounting audit failed for trade %s", trade_id)
        return trade_id
    with get_conn() as conn:
        row = conn.execute(sql, row_data).fetchone()
    trade_id = int(row["id"]) if row else 0
    if trade_id:
        try:
            audit_trade_entry("live_trades", trade_id)
        except Exception:
            log.exception("insert_live_trade: accounting audit failed for trade %s", trade_id)
    return trade_id


def update_live_trade_entry(
    trade_id: int,
    *,
    broker_order_id: str | None = None,
    exit_order_id: str | None = None,
    gtt_order_id: str | None = None,
    broker_status: str | None = None,
    broker_message: str | None = None,
    exit_mode: str | None = None,
    status: str | None = None,
    reason: str | None = None,
    closed_at: str | None = None,
    exit_underlying: float | None = None,
    exit_premium: float | None = None,
    pnl_points: float | None = None,
    pnl_rupees: float | None = None,
    exit_reason: str | None = None,
) -> None:
    updates: list[str] = []
    params: list = []
    def _clean_val(v):
        if v is None:
            return None
        if isinstance(v, dict):
            return str(v.get("trigger_id") or v.get("id") or v.get("order_id") or v)
        if isinstance(v, list):
            return ", ".join(map(str, v))
        return v

    for column, value in (
        ("broker_order_id", _clean_val(broker_order_id)),
        ("exit_order_id", _clean_val(exit_order_id)),
        ("gtt_order_id", _clean_val(gtt_order_id)),
        ("broker_status", _clean_val(broker_status)),
        ("broker_message", _clean_val(broker_message)),
        ("exit_mode", _clean_val(exit_mode)),
        ("status", _clean_val(status)),
        ("reason", _clean_val(reason)),
        ("closed_at", _clean_val(closed_at)),
        ("exit_underlying", exit_underlying),
        ("exit_premium", exit_premium),
        ("pnl_points", round(pnl_points, 4) if pnl_points is not None else None),
        ("pnl_rupees", round(pnl_rupees, 2) if pnl_rupees is not None else None),
        ("exit_reason", _clean_val(exit_reason)),
    ):
        if value is not None:
            updates.append(f"{column}=?")
            params.append(value)

    if not updates:
        return

    params.append(trade_id)
    sql = f"UPDATE live_trades SET {', '.join(updates)} WHERE id=?"
    with get_conn() as conn:
        conn.execute(sql, tuple(params))

    if status and status != "OPEN":
        try:
            from src.engine.trade_audit import audit_trade_close
            audit_trade_close("live_trades", trade_id)
        except Exception:
            pass


def close_live_trade(
    trade_id: int,
    closed_at: str,
    exit_underlying: float,
    exit_premium: float | None,
    status: str,
    reason: str = "",
) -> None:
    """Close a live trade and calculate net P&L (post transaction costs)."""
    from config.settings import LOT_SIZES
    from src.engine.trade_audit import validate_trade_close_data

    is_valid, rej_reason = validate_trade_close_data("live_trades", trade_id, exit_underlying, exit_premium)
    if not is_valid:
        log.error("close_live_trade: pre-close validation failed for trade %s: %s", trade_id, rej_reason)
        return

    with get_conn() as conn:
        # BUG-H04 FIX: Also select lot_size from the database for accurate PnL
        row = conn.execute(
            "SELECT symbol, expiry, option_type, verdict_label, entry_underlying, entry_premium, lots, lot_size, strike, side FROM live_trades WHERE id=? AND status IN ('OPEN','EXIT_PENDING')",
            (trade_id,),
        ).fetchone()
        if not row:
            log.debug(
                "close_live_trade: trade %s not found or already closed, skipping",
                trade_id,
            )
            return

        symbol = row["symbol"]
        expiry = row["expiry"]
        option_type = row["option_type"]
        verdict_label = row["verdict_label"] or ""
        entry_underlying = float(row["entry_underlying"] or 0.0)
        entry_premium = float(row["entry_premium"] or 0.0)
        lots = int(row["lots"] or 1)
        side = row["side"] or "BUY"

        # BUG-H04 FIX: Use stored lot_size from database if available, otherwise fall back to LOT_SIZES
        stored_lot_size = row["lot_size"]
        # P0-05 FIX: Extract base symbol for LOT_SIZES lookup
        base_symbol = symbol.upper().split()[0] if symbol else symbol.upper()
        lot_size = (
            int(stored_lot_size)
            if stored_lot_size is not None
            else LOT_SIZES.get(base_symbol, 1)
        )

        strike = float(row["strike"] or 0.0)

        if option_type in ("CE", "PE"):
            from src.engine.trade_plan import is_valid_option_premium

            # Validate passed exit_premium
            if exit_premium and (exit_premium <= 0 or not is_valid_option_premium(strike, option_type, exit_premium, exit_underlying)):
                log.warning(
                    "close_live_trade: trade %s %s %s strike=%.2f exit_premium=%.2f failed sanity check against spot=%.2f — discarding",
                    trade_id, symbol, option_type, strike, exit_premium, exit_underlying
                )
                exit_premium = None

            if (
                entry_premium
                and entry_premium > 0
                and exit_premium
                and exit_premium > 0
            ):
                if side == "SELL":
                    pnl_points = entry_premium - exit_premium
                else:
                    pnl_points = exit_premium - entry_premium
            elif entry_premium and entry_premium > 0:
                strike = float(row["strike"] or 0.0)
                snap_row = conn.execute(
                    "SELECT ltp FROM option_chain_snapshots WHERE symbol=? AND expiry=? AND strike=? AND option_type=? AND ltp IS NOT NULL AND ltp > 0 ORDER BY fetched_at DESC LIMIT 1",
                    (symbol.upper(), expiry, strike, option_type),
                ).fetchone()
                if snap_row:
                    estimated_exit = float(snap_row["ltp"])
                else:
                    if option_type == "CE":
                        estimated_exit = max(0.0, float(exit_underlying) - strike)
                    else:
                        estimated_exit = max(0.0, strike - float(exit_underlying))
                if side == "SELL":
                    pnl_points = entry_premium - estimated_exit
                else:
                    pnl_points = estimated_exit - entry_premium
                exit_premium = estimated_exit
            else:
                pnl_points = 0.0
        else:
            pass
        from src.engine.accounting import calculate_single_trade_pnl
        pnl_points, gross_pnl_rupees, pnl_rupees, tx_cost = calculate_single_trade_pnl(
            option_type=option_type,
            side=side,
            entry_underlying=entry_underlying,
            exit_underlying=float(exit_underlying or 0.0),
            entry_premium=entry_premium,
            exit_premium=float(exit_premium or 0.0),
            lots=lots,
            lot_size=lot_size,
            symbol=symbol,
        )
        log.debug(
            "close_live_trade id=%s: gross=%.2f tx_cost=%.2f net=%.2f",
            trade_id,
            gross_pnl_rupees,
            tx_cost,
            pnl_rupees,
        )

        if (pnl_rupees > 0 or pnl_points > 0) and status in ("CLOSED_SL", "SL_HIT"):
            log.warning(
                "close_live_trade id=%s: Auto-correcting status from %s to CLOSED_TARGET (pnl_rupees=%.2f, pnl_points=%.2f)",
                trade_id,
                status,
                pnl_rupees,
                pnl_points,
            )
            status = "CLOSED_TARGET"

        conn.execute(
            """
            UPDATE live_trades
            SET closed_at=?, exit_underlying=?, exit_premium=?, pnl_points=?, pnl_rupees=?, status=?, reason=?, exit_claimed_at=NULL
            WHERE id=? AND status IN ('OPEN','EXIT_PENDING')
            """,
            (
                closed_at,
                exit_underlying,
                exit_premium,
                round(pnl_points, 4),
                round(pnl_rupees, 2),
                status,
                reason,
                trade_id,
            ),
        )

    try:
        from src.engine.trade_audit import audit_trade_close

        audit_trade_close("live_trades", trade_id)
    except Exception:
        log.exception("close_live_trade: accounting audit failed for trade %s", trade_id)


def recover_stale_exit_pending(max_age_minutes: int = 10) -> int:
    """Reclaim live trades stuck in EXIT_PENDING back to OPEN.

    A claim is normally reverted when its exit order path fails, but the process
    can die mid-exit (or the revert write itself can fail under lock contention),
    leaving the row permanently invisible to exit logic because every exit query
    filters status='OPEN'. Rows with no claim timestamp predate claim tracking and
    are always recovered; otherwise only claims older than ``max_age_minutes``.

    B7 FIX: Before reviving to OPEN, verifies with the broker whether the exit order
    was actually completed. If the broker order filled, the row is closed with
    the true fill price instead of being resurrected into a double-exit risk.
    """
    from datetime import datetime, timedelta, timezone
    from config.settings import LOT_SIZES

    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)).isoformat()
    recovered: list[int] = []
    with get_conn(read_only=True) as conn:
        rows = conn.execute(
            """
            SELECT id, symbol, trade_mode, trade_status, broker_order_id, exit_order_id,
                   broker_status, lots, lot_size, side, strike, option_type, expiry,
                   exit_premium, entry_underlying, entry_premium, exit_claimed_at
            FROM live_trades
            WHERE status='EXIT_PENDING'
              AND (exit_claimed_at IS NULL OR exit_claimed_at < ?)
            """,
            (cutoff,),
        ).fetchall()
    for raw_row in rows:
            row = dict(raw_row)
            trade_id = int(row["id"])
            broker_order_id = str(row.get("broker_order_id") or "")
            exit_order_id = str(row.get("exit_order_id") or "").strip()
            broker_status = str(row.get("broker_status") or "").upper()
            trade_mode = str(row.get("trade_mode") or "").upper()
            trade_status = str(row.get("trade_status") or "").upper()
            is_shadow = (
                trade_mode == "SHADOW"
                or trade_status == "SHADOW"
                or broker_status == "SHADOW"
                or broker_order_id.startswith("sh-")
            )

            # For real broker trades, never reopen EXIT_PENDING without verifying exit order / position state
            if not is_shadow:
                try:
                    from src.engine.live_trading import get_kite_client, is_valid_positions_snapshot
                    kite = get_kite_client()
                except Exception as ex:
                    log.warning("recover_stale_exit_pending: cannot load Kite client for trade #%d: %s", trade_id, ex)
                    continue

                if not kite:
                    log.warning(
                        "recover_stale_exit_pending: Kite client unavailable for real EXIT_PENDING trade #%d — keeping EXIT_PENDING to prevent duplicate exit",
                        trade_id,
                    )
                    continue

                if exit_order_id and not exit_order_id.startswith("sh-"):
                    try:
                        history = kite.order_history(exit_order_id)
                    except Exception as ex:
                        log.warning(
                            "recover_stale_exit_pending: failed to verify exit_order_id %s for trade #%d: %s — keeping EXIT_PENDING",
                            exit_order_id, trade_id, ex,
                        )
                        continue

                    if not history or not isinstance(history, list):
                        continue

                    last_state = history[-1] or {}
                    o_status = str(last_state.get("status") or "").upper()
                    filled_qty = int(last_state.get("filled_quantity") or 0)
                    fill_price = float(last_state.get("average_price") or 0.0)

                    if o_status == "COMPLETE":
                        close_prem = fill_price or float(row.get("exit_premium") or row.get("entry_premium") or 0.0)
                        close_live_trade(
                            trade_id=trade_id,
                            closed_at=datetime.now(timezone.utc).isoformat(),
                            exit_underlying=float(row.get("entry_underlying") or 0.0),
                            exit_premium=close_prem,
                            status="CLOSED_RECOVERED_FILL",
                            reason="Exit order confirmed filled at broker during EXIT_PENDING recovery",
                        )
                        log.info(
                            "recover_stale_exit_pending: trade #%d exit order %s confirmed COMPLETE at broker — marked closed",
                            trade_id, exit_order_id,
                        )
                        continue

                    if o_status in ("REJECTED", "CANCELLED"):
                        base_sym = str(row.get("symbol") or "").upper().split()[0]
                        lot_sz = int(row.get("lot_size") or 0) or LOT_SIZES.get(base_sym, 1)
                        cur_lots = int(row.get("lots") or 1)
                        filled_lots = filled_qty // max(lot_sz, 1) if filled_qty > 0 else 0
                        rem_lots = max(0, cur_lots - filled_lots)
                        if filled_lots > 0 and rem_lots == 0:
                            close_prem = fill_price or float(row.get("exit_premium") or row.get("entry_premium") or 0.0)
                            close_live_trade(
                                trade_id=trade_id,
                                closed_at=datetime.now(timezone.utc).isoformat(),
                                exit_underlying=float(row.get("entry_underlying") or 0.0),
                                exit_premium=close_prem,
                                status="CLOSED_RECOVERED_FILL",
                                reason=f"Exit order {o_status} after full {filled_qty} qty fill",
                            )
                            continue
                        if filled_lots > 0:
                            with get_conn() as wconn:
                                cur = wconn.execute(
                                    "UPDATE live_trades SET lots=?, status='OPEN', exit_claimed_at=NULL, exit_order_id=NULL WHERE id=? AND status='EXIT_PENDING'",
                                    (rem_lots, trade_id),
                                )
                            if cur.rowcount == 1:
                                recovered.append(trade_id)
                            continue
                        # Zero filled & terminal REJECTED/CANCELLED — safe to revert to OPEN
                    else:
                        # Still working/open at broker — do NOT reopen
                        log.info(
                            "recover_stale_exit_pending: trade #%d exit order %s still %s at broker — keeping EXIT_PENDING",
                            trade_id, exit_order_id, o_status,
                        )
                        continue
                else:
                    # Crashed before exit_order_id was saved — verify position via broker snapshot before reopening
                    try:
                        from src.engine.symbol_resolver import resolve_instrument
                        pos_raw = kite.positions()
                        valid_snap, snap_reason = is_valid_positions_snapshot(
                            pos_raw, has_open_db_positions=True, kite=kite, sleep_s=0.0
                        )
                        if not valid_snap:
                            log.warning(
                                "recover_stale_exit_pending: invalid positions snapshot (%s) for trade #%d with no exit_order_id — keeping EXIT_PENDING",
                                snap_reason, trade_id,
                            )
                            continue
                        resolved = resolve_instrument(
                            str(row.get("symbol") or ""),
                            str(row.get("expiry") or ""),
                            float(row.get("strike") or 0.0),
                            str(row.get("option_type") or "FUT"),
                        )
                        ts = (resolved or {}).get("tradingsymbol")
                        net_list = pos_raw.get("net", [])
                        if ts:
                            matched = next((p for p in net_list if p.get("tradingsymbol") == ts), None)
                            if matched and int(matched.get("quantity") or 0) == 0:
                                close_prem = float(row.get("exit_premium") or row.get("entry_premium") or 0.0)
                                close_live_trade(
                                    trade_id=trade_id,
                                    closed_at=datetime.now(timezone.utc).isoformat(),
                                    exit_underlying=float(row.get("entry_underlying") or 0.0),
                                    exit_premium=close_prem,
                                    status="CLOSED_RECOVERED_FILL",
                                    reason="Position confirmed flat at broker during EXIT_PENDING recovery",
                                )
                                continue
                    except Exception as ex:
                        log.warning(
                            "recover_stale_exit_pending: broker verification failed for trade #%d: %s — keeping EXIT_PENDING",
                            trade_id, ex,
                        )
                        continue

            with get_conn() as wconn:
                cur = wconn.execute(
                    "UPDATE live_trades SET status='OPEN', exit_claimed_at=NULL, exit_order_id=NULL WHERE id=? AND status='EXIT_PENDING'",
                    (trade_id,),
                )
            if cur.rowcount == 1:
                recovered.append(trade_id)

    if recovered:
        log.warning(
            "recover_stale_exit_pending: reclaimed %d stuck EXIT_PENDING live trade(s) -> OPEN: %s",
            len(recovered),
            recovered,
        )
    return len(recovered)


def list_live_trades(symbol: str | None = None, limit: int = 300) -> list[dict]:
    sql = "SELECT * FROM live_trades"
    params: list = []
    if symbol:
        sql += " WHERE symbol=?"
        params.append(symbol)
    sql += " ORDER BY opened_at DESC LIMIT ?"
    params.append(limit)
    with get_conn(read_only=True) as conn:
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]


def get_broker_config() -> dict | None:
    with get_conn(read_only=True) as conn:
        row = conn.execute(
            "SELECT * FROM broker_configs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        config = dict(row)

        # Decrypt api_secret and access_token
        # P0-03 FIX: Raise error if decryption fails — never return encrypted ciphertext as plaintext
        try:
            from src.services.zerodha_auth import _get_fernet

            f = _get_fernet()
            if config.get("api_secret"):
                try:
                    config["api_secret"] = f.decrypt(
                        config["api_secret"].encode("utf-8")
                    ).decode("utf-8")
                except Exception as e:
                    log.error("get_broker_config: api_secret decryption failed — %s", e)
                    return None  # P0-03: Return None instead of encrypted ciphertext
            if config.get("access_token"):
                try:
                    config["access_token"] = f.decrypt(
                        config["access_token"].encode("utf-8")
                    ).decode("utf-8")
                except Exception as e:
                    log.error(
                        "get_broker_config: access_token decryption failed — %s", e
                    )
                    return None  # P0-03: Return None instead of encrypted ciphertext
        except ImportError:
            log.error("get_broker_config: zerodha_auth module not available")
            return None
        except Exception as e:
            log.error("get_broker_config: Fernet initialization failed — %s", e)
            return None
        return config


_BROKER_CONFIG_ALLOWED_COLUMNS = {
    "api_key",
    "api_secret",
    "access_token",
    "request_token",
    "totp_secret",
    "kill_switch_active",
    "last_login_date",
    "user_id",
    "password",
}


def update_broker_config(**kwargs) -> None:
    from src.services.zerodha_auth import encrypt_secret

    kwargs_copy = kwargs.copy()
    for encrypt_key in ("api_secret", "access_token", "password", "totp_secret"):
        if encrypt_key in kwargs_copy and kwargs_copy[encrypt_key]:
            kwargs_copy[encrypt_key] = encrypt_secret(kwargs_copy[encrypt_key])

    safe_kwargs = {k: v for k, v in kwargs_copy.items() if k in _BROKER_CONFIG_ALLOWED_COLUMNS}
    if not safe_kwargs:
        return

    with get_conn() as conn:
        row = conn.execute(
            "SELECT id FROM broker_configs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row:
            broker_id = row["id"]
            sets = [f"{k}=?" for k in safe_kwargs.keys()]
            vals = list(safe_kwargs.values())
            vals.append(broker_id)
            conn.execute(f"UPDATE broker_configs SET {', '.join(sets)} WHERE id=?", tuple(vals))
        else:
            cols = list(safe_kwargs.keys())
            vals = list(safe_kwargs.values())
            placeholders = ", ".join(["?"] * len(cols))
            conn.execute(f"INSERT INTO broker_configs ({', '.join(cols)}) VALUES ({placeholders})", tuple(vals))


def set_kill_switch(active: bool) -> None:
    val = 1 if active else 0
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id FROM broker_configs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE broker_configs SET kill_switch_active=? WHERE id=?",
                (val, row["id"]),
            )
        else:
            conn.execute(
                "INSERT INTO broker_configs (kill_switch_active) VALUES (?)", (val,)
            )

    # Sync runtime_config trading_paused with kill switch state so the
    # single dashboard control is the source of truth for entry blocking.
    try:
        from config.runtime_config import load_runtime_config, save_runtime_config

        cfg = load_runtime_config()
        if cfg.get("trading_paused") != bool(active):
            cfg["trading_paused"] = bool(active)
            save_runtime_config(cfg)
    except Exception as exc:
        log.debug("Failed to sync trading_paused with kill switch: %s", exc)


def insert_ng_parity_log(log_data: dict) -> None:
    """Insert a row into ng_parity_log."""
    db_data = {
        "ts": log_data.get("timestamp") or log_data.get("ts"),
        "nymex_last": log_data.get("nymex_last"),
        "usdinr": log_data.get("usdinr"),
        "fair_value": log_data.get("fair_value"),
        "mcx_last": log_data.get("mcx_last"),
        "dev_pct": log_data.get("dev_pct"),
        "nymex_age_sec": log_data.get("nymex_age_sec"),
        "fx_age_sec": log_data.get("fx_age_sec"),
        "mcx_age_sec": log_data.get("mcx_age_sec"),
        "mcx_src": log_data.get("mcx_src"),
        "fx_src": log_data.get("fx_src"),
        "nymex_src": log_data.get("nymex_src"),
        "valid": 1 if log_data.get("valid") else 0,
        "regime": log_data.get("ng_regime") or log_data.get("regime"),
    }
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO ng_parity_log (
                ts, nymex_last, usdinr, fair_value, mcx_last, dev_pct,
                nymex_age_sec, fx_age_sec, mcx_age_sec, mcx_src, fx_src, nymex_src, valid, regime
            ) VALUES (
                :ts, :nymex_last, :usdinr, :fair_value, :mcx_last, :dev_pct,
                :nymex_age_sec, :fx_age_sec, :mcx_age_sec, :mcx_src, :fx_src, :nymex_src, :valid, :regime
            )
            """,
            db_data,
        )


def has_recent_scan_summary(symbol: str, max_age_minutes: int) -> bool:
    """
    Returns True if the most recent scan_summary for ``symbol`` is at most
    ``max_age_minutes`` old (compared to now in UTC).

    Used by ``main.py --now`` to decide whether to run a dry run (fresh data)
    or a full scan (stale / missing data).
    """
    from datetime import datetime, timedelta, timezone

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)
    cutoff_str = cutoff.isoformat()

    sql = """
        SELECT 1 FROM scan_summaries
        WHERE symbol = ? AND fetched_at >= ?
        LIMIT 1
    """
    with get_conn(read_only=True) as conn:
        row = conn.execute(sql, (symbol, cutoff_str)).fetchone()
        return row is not None


# ── Multi-leg Trades (Iron Condors, etc.) ────────────────────────────────


def insert_multi_leg_trade(trade: dict) -> int:
    """Insert a multi-leg trade and return its id."""
    trade = dict(trade)
    if "entry_reason" not in trade or not trade.get("entry_reason"):
        trade["entry_reason"] = trade.get("reason", "")
    if "exit_reason" not in trade:
        trade["exit_reason"] = None
    if "snapshot_id" not in trade:
        trade["snapshot_id"] = None
    trade["trade_mode"] = str(trade.get("trade_mode") or "PAPER").upper()
    trade.setdefault("structural_invalidation_spot", None)
    trade.setdefault("initial_sl_underlying", trade.get("entry_underlying"))
    trade.setdefault("config_version", None)

    bu = trade.get("breakeven_upper")
    bl = trade.get("breakeven_lower")
    if bu is not None and float(bu) <= 0:
        bu = None
    if bl is not None and float(bl) <= 0:
        bl = None
    if bu is not None and bl is not None and float(bu) < float(bl):
        st = str(trade.get("strategy_type") or trade.get("structure") or "").upper()
        if "PUT" in st:
            bu = None
        elif "CALL" in st:
            bl = None
        else:
            bu, bl = max(float(bu), float(bl)), min(float(bu), float(bl))
    trade["breakeven_upper"] = bu
    trade["breakeven_lower"] = bl

    sql = """
        INSERT INTO multi_leg_trades
            (trade_ref, symbol, structure, net_premium, margin_req, total_pnl,
             opened_at, closed_at, status, reason, entry_reason, exit_reason, profit_factor,
             book_id, strategy_type, expiry, entry_underlying, exit_underlying,
             net_delta, net_theta, net_vega, max_profit, max_loss,
             breakeven_upper, breakeven_lower, profit_target_pct, stop_loss_pct,
             time_decay_exit_dte, adjustment_count, confidence_score,
             entry_quality_score, digest_id, ai_model_name, snapshot_id, trade_mode,
             structural_invalidation_spot)
        VALUES
            (:trade_ref, :symbol, :structure, :net_premium, :margin_req, :total_pnl,
             :opened_at, :closed_at, :status, :reason, :entry_reason, :exit_reason, :profit_factor,
             :book_id, :strategy_type, :expiry, :entry_underlying, :exit_underlying,
             :net_delta, :net_theta, :net_vega, :max_profit, :max_loss,
             :breakeven_upper, :breakeven_lower, :profit_target_pct, :stop_loss_pct,
             :time_decay_exit_dte, :adjustment_count, :confidence_score,
             :entry_quality_score, :digest_id, :ai_model_name, :snapshot_id, :trade_mode,
             :structural_invalidation_spot)
        RETURNING id
    """
    with get_conn() as conn:
        row = conn.execute(sql, trade).fetchone()
        return int(row["id"]) if row else 0


def insert_multi_leg_leg(leg: dict) -> int:
    """Insert a multi-leg leg and return its id."""
    leg = dict(leg)
    leg.setdefault("gtt_order_id", None)
    leg.setdefault("book_id", None)
    leg.setdefault("expiry", None)
    leg["trade_mode"] = str(leg.get("trade_mode") or "PAPER").upper()
    leg.setdefault("current_premium", leg.get("entry_premium"))
    sql = """
        INSERT INTO multi_leg_legs
            (trade_id, side, lots, strike, option_type, entry_premium, exit_premium,
             delta, theta, vega, iv, rationale, status, closed_at, exit_reason, broker_order_id, gtt_order_id,
             book_id, expiry, trade_mode, current_premium)
        VALUES
            (:trade_id, :side, :lots, :strike, :option_type, :entry_premium, :exit_premium,
             :delta, :theta, :vega, :iv, :rationale, :status, :closed_at, :exit_reason, :broker_order_id, :gtt_order_id,
             :book_id, :expiry, :trade_mode, :current_premium)
        RETURNING id
    """
    with get_conn() as conn:
        row = conn.execute(sql, leg).fetchone()
        return int(row["id"]) if row else 0


def insert_multileg_trade_atomically(trade: dict, legs: list[dict]) -> int:
    """Atomic insert of a multi-leg trade + all legs. All-or-nothing."""
    from src.engine.trade_audit import validate_multileg_entry_data, audit_multileg_entry, _alert

    is_valid, rej_reason, issues = validate_multileg_entry_data(trade, legs)
    if not is_valid:
        log.error("insert_multileg_trade_atomically: rejected invalid multileg data: %s (%s)", rej_reason, issues)
        _alert("multi_leg_trades:PRE_REJECT", 0, {"reason": rej_reason, **issues})
        return 0

    trade = dict(trade)
    if "entry_reason" not in trade or not trade.get("entry_reason"):
        trade["entry_reason"] = trade.get("reason", "")
    if "exit_reason" not in trade:
        trade["exit_reason"] = None
    if "snapshot_id" not in trade:
        trade["snapshot_id"] = None
    # trade_mode MUST be persisted: LIVE books saved as the 'PAPER' default were
    # invisible to the live monitor and got closed DB-only by the paper runner.
    trade["trade_mode"] = str(trade.get("trade_mode") or "PAPER").upper()
    trade.setdefault("structural_invalidation_spot", None)
    trade.setdefault("initial_sl_underlying", trade.get("entry_underlying"))
    trade.setdefault("config_version", None)

    bu = trade.get("breakeven_upper")
    bl = trade.get("breakeven_lower")
    if bu is not None and float(bu) <= 0:
        bu = None
    if bl is not None and float(bl) <= 0:
        bl = None
    if bu is not None and bl is not None and float(bu) < float(bl):
        st = str(trade.get("strategy_type") or trade.get("structure") or "").upper()
        if "PUT" in st:
            bu = None
        elif "CALL" in st:
            bl = None
        else:
            bu, bl = max(float(bu), float(bl)), min(float(bu), float(bl))
    trade["breakeven_upper"] = bu
    trade["breakeven_lower"] = bl

    with get_conn() as conn:
        trade_sql = """
            INSERT INTO multi_leg_trades
                (trade_ref, symbol, structure, net_premium, margin_req, total_pnl,
                 opened_at, closed_at, status, reason, entry_reason, exit_reason, profit_factor,
                 book_id, strategy_type, expiry, entry_underlying, exit_underlying,
                 net_delta, net_theta, net_vega, max_profit, max_loss,
                 breakeven_upper, breakeven_lower, profit_target_pct, stop_loss_pct,
                 time_decay_exit_dte, adjustment_count, confidence_score,
                 entry_quality_score, digest_id, ai_model_name, snapshot_id, trade_mode,
                 structural_invalidation_spot, initial_sl_underlying, config_version)
            VALUES
                (:trade_ref, :symbol, :structure, :net_premium, :margin_req, :total_pnl,
                 :opened_at, :closed_at, :status, :reason, :entry_reason, :exit_reason, :profit_factor,
                 :book_id, :strategy_type, :expiry, :entry_underlying, :exit_underlying,
                 :net_delta, :net_theta, :net_vega, :max_profit, :max_loss,
                 :breakeven_upper, :breakeven_lower, :profit_target_pct, :stop_loss_pct,
                 :time_decay_exit_dte, :adjustment_count, :confidence_score,
                 :entry_quality_score, :digest_id, :ai_model_name, :snapshot_id, :trade_mode,
                 :structural_invalidation_spot, :initial_sl_underlying, :config_version)
            RETURNING id
        """
        row = conn.execute(trade_sql, trade).fetchone()
        trade_id = int(row["id"]) if row else 0
        if not trade_id:
            return 0
        leg_sql = """
            INSERT INTO multi_leg_legs
                (trade_id, side, lots, strike, option_type, entry_premium, exit_premium,
                 delta, theta, vega, iv, rationale, status, closed_at, exit_reason, broker_order_id, gtt_order_id,
                 book_id, leg_group_id, expiry, trade_mode, current_premium, snapshot_id)
            VALUES
                (:trade_id, :side, :lots, :strike, :option_type, :entry_premium, :exit_premium,
                 :delta, :theta, :vega, :iv, :rationale, :status, :closed_at, :exit_reason, :broker_order_id, :gtt_order_id,
                 :book_id, :leg_group_id, :expiry, :trade_mode, :current_premium, :snapshot_id)
        """
        for leg in legs:
            leg = dict(leg)
            leg["trade_id"] = trade_id
            leg.setdefault("gtt_order_id", None)
            # Expiry is required so exits/P&L resolve the exact contract, not the nearest one.
            leg["expiry"] = leg.get("expiry") or trade.get("expiry")
            leg["book_id"] = leg.get("book_id") or trade.get("book_id")
            leg.setdefault("leg_group_id", None)
            leg["trade_mode"] = trade["trade_mode"]
            leg.setdefault("current_premium", leg.get("entry_premium"))
            leg.setdefault("snapshot_id", trade.get("snapshot_id"))
            conn.execute(leg_sql, leg)

    if trade_id:
        try:
            audit_multileg_entry(trade_id)
        except Exception:
            log.exception("insert_multileg_trade_atomically: accounting audit failed for trade %s", trade_id)
    return trade_id


def close_multi_leg_trade(
    trade_id: int, closed_at: str, status: str, reason: str, total_pnl: float
) -> None:
    """Close a multi-leg trade."""
    with get_conn() as conn:
        trade = conn.execute("SELECT reason, entry_reason FROM multi_leg_trades WHERE id=?", (trade_id,)).fetchone()
        orig_entry_reason = (trade["entry_reason"] or trade["reason"] or "") if trade else ""
        sql = "UPDATE multi_leg_trades SET closed_at=?, status=?, reason=?, exit_reason=?, entry_reason=?, total_pnl=? WHERE id=?"
        conn.execute(sql, (closed_at, status, reason, reason, orig_entry_reason, total_pnl, trade_id))

    try:
        from src.engine.trade_audit import audit_multileg_close

        audit_multileg_close(trade_id)
    except Exception:
        log.exception("close_multi_leg_trade: accounting audit failed for trade %s", trade_id)


def close_book(
    book_id: str,
    closed_at: str,
    status: str,
    reason: str,
    total_pnl: float | None = None,
    exit_underlying: float | None = None,
    leg_exits: list[dict] | None = None,
    *,
    expected_status: str = "OPEN",
) -> bool:
    """Close all legs in a book and update the trade record in a single atomic WAL transaction."""
    from src.engine.trade_audit import validate_multileg_close_data

    is_valid, rej_reason = validate_multileg_close_data(book_id, exit_underlying, leg_exits)
    if not is_valid:
        log.error("close_book: pre-close validation failed for book %s: %s", book_id, rej_reason)
        return False

    trade_id = None
    trade_meta = {}
    with get_conn() as conn:
        trade = conn.execute(
            "SELECT id, symbol, trade_mode, reason, entry_reason, net_premium, structure, strategy_type, max_loss, entry_underlying FROM multi_leg_trades WHERE book_id=? AND status=?",
            (book_id, expected_status),
        ).fetchone()
        if not trade:
            return False
        trade_id = int(trade["id"])
        trade_meta = dict(trade)
        orig_entry_reason = trade["entry_reason"] or trade["reason"] or ""
        stored_net_premium = float(trade["net_premium"] or 0.0)

        # Always fetch book legs, symbol, and lot_size for P&L math, risk capping, and fee deductions
        legs = conn.execute(
            "SELECT id, side, lots, strike, option_type, entry_premium, exit_premium, status FROM multi_leg_legs WHERE trade_id=?",
            (trade_id,),
        ).fetchall()
        legs_by_id = {int(l["id"]): dict(l) for l in legs}
        if any(int(exit_leg.get("id") or 0) not in legs_by_id for exit_leg in (leg_exits or [])):
            log.error("close_book: refusing exits for legs outside book %s", book_id)
            return False
        symbol_row = conn.execute(
            "SELECT symbol FROM multi_leg_trades WHERE id=?", (trade_id,)
        ).fetchone()
        symbol = (symbol_row["symbol"] if symbol_row else "") or ""
        base_sym = symbol.upper().split()[0] if symbol else ""
        lot_size = LOT_SIZES.get(symbol, LOT_SIZES.get(base_sym, 1))

        # Recompute realized P&L from actual leg exits whenever possible.
        # This makes stored total_pnl match leg math instead of an arbitrary
        # caller-supplied snapshot.
        computed_pnl = None
        if leg_exits:
            computed_pnl = 0.0
            closed_exit_ids = set()
            unknown_exit_leg = False
            for le in leg_exits:
                lid = int(le.get("id") or 0)
                raw_ep = le.get("exit_premium")
                if lid not in legs_by_id:
                    continue
                closed_exit_ids.add(lid)
                l = legs_by_id[lid]
                side = (l.get("side") or "SELL").upper()
                entry_premium = float(l.get("entry_premium") or 0.0)
                lots = int(l.get("lots") or 1)
                # None or negative exit_premium indicates missing/invalid quote;
                # explicit 0.0 is valid worthless OTM expiry settlement.
                if raw_ep is None:
                    unknown_exit_leg = True
                    continue
                ep = float(raw_ep)
                if ep < 0.0:
                    unknown_exit_leg = True
                    continue
                leg_pnl = (entry_premium - ep) if side == "SELL" else (ep - entry_premium)
                computed_pnl += leg_pnl * lot_size * lots

            # Include realized P&L of previously closed/rolled legs and detect omitted OPEN legs
            for lid, l in legs_by_id.items():
                if lid in closed_exit_ids:
                    continue
                if str(l.get("status") or "").upper() == "CLOSED":
                    side = (l.get("side") or "SELL").upper()
                    entry_premium = float(l.get("entry_premium") or 0.0)
                    raw_ep = l.get("exit_premium")
                    lots = int(l.get("lots") or 1)
                    if raw_ep is None or float(raw_ep) < 0.0:
                        unknown_exit_leg = True
                        continue
                    ep = float(raw_ep)
                    leg_pnl = (entry_premium - ep) if side == "SELL" else (ep - entry_premium)
                    computed_pnl += leg_pnl * lot_size * lots
                else:
                    # Partial leg_exits omitted an OPEN leg — avoid partial P&L overwrite
                    unknown_exit_leg = True

            if unknown_exit_leg:
                log.warning(
                    "close_book: book %s has partial/missing leg exit premiums — "
                    "leg-math recomputation discarded; falling back to caller-supplied total_pnl",
                    book_id,
                )
                computed_pnl = None

        struct = str(trade["structure"] or trade["strategy_type"] or "").upper()
        is_defined_risk = any(s in struct for s in ("IRON_CONDOR", "SPREAD", "BULL_PUT_SPREAD", "BEAR_CALL_SPREAD"))
        max_loss_pts = float(trade["max_loss"] or 0.0)

        # Prefer recomputed leg math when available (preserve exact 0.0 breakeven);
        # fall back to caller-supplied total_pnl otherwise.
        book_pnl = computed_pnl if computed_pnl is not None else (total_pnl if total_pnl is not None else 0.0)

        # The defined-risk payoff bound applies to gross P&L. Fees still apply
        # when a book closes at its maximum loss.
        if is_defined_risk and max_loss_pts > 0 and legs_by_id:
            base_lots = min(int(l.get("lots") or 1) for l in legs_by_id.values())
            physical_max_rupees = max_loss_pts * lot_size * base_lots
            if book_pnl < -physical_max_rupees:
                log.warning(
                    "close_book: book %s gross loss %.2f exceeds physical max loss %.2f (structure=%s, max_loss=%.2f pts) — clamping",
                    book_id, book_pnl, physical_max_rupees, struct, max_loss_pts,
                )
                book_pnl = -physical_max_rupees

        # Deduct transaction costs so multileg P&L is net of brokerage, STT, and exchange fees
        entry_und_val = float(trade["entry_underlying"] or exit_underlying or 0.0)
        exit_und_val = float(exit_underlying or entry_und_val or 0.0)
        if legs_by_id:
            total_tx_costs = 0.0
            leg_exits_list = leg_exits or []
            for lid, l in legs_by_id.items():
                l_opt = str(l.get("option_type") or "CE").upper()
                l_side = str(l.get("side") or "SELL").upper()
                l_entry = float(l.get("entry_premium") or 0.0)
                l_exit = None
                for le in leg_exits_list:
                    if int(le.get("id") or 0) == lid:
                        l_exit = le.get("exit_premium")
                        break
                if l_exit is None:
                    l_exit = l.get("exit_premium")
                l_exit_f = float(l_exit) if l_exit is not None else 0.0
                l_lots = int(l.get("lots") or 1)
                total_tx_costs += _calc_transaction_costs(
                    option_type=l_opt,
                    side=l_side,
                    entry_premium=l_entry,
                    entry_underlying=entry_und_val,
                    exit_premium=l_exit_f,
                    exit_underlying=exit_und_val,
                    lot_size=lot_size,
                    lots=l_lots,
                    symbol=symbol,
                )
            book_pnl = float(book_pnl) - total_tx_costs

        trade_sql = (
            "UPDATE multi_leg_trades SET closed_at=?, status=?, reason=?, exit_reason=?, "
            "entry_reason=?, total_pnl=?, exit_underlying=? WHERE id=? AND status=?"
        )
        updated = conn.execute(
            trade_sql,
            (closed_at, status, reason, reason, orig_entry_reason, round(float(book_pnl), 2), float(exit_underlying) if exit_underlying is not None else None, trade_id, expected_status),
        )
        if updated.rowcount != 1:
            return False
        if leg_exits:
            for le in leg_exits:
                lid = le.get("id")
                raw_ep = le.get("exit_premium")
                if lid is None or raw_ep is None:
                    continue
                ep = float(raw_ep)
                conn.execute(
                    "UPDATE multi_leg_legs SET status='CLOSED', closed_at=?, exit_premium=?, exit_reason=? WHERE id=? AND trade_id=?",
                    (closed_at, ep, reason, int(lid), trade_id),
                )
        # Ensure any remaining OPEN legs (either when leg_exits is None or partial) are closed without inventing exit_premium
        conn.execute(
            "UPDATE multi_leg_legs SET status='CLOSED', closed_at=?, exit_reason=? WHERE trade_id=? AND status='OPEN'",
            (closed_at, reason, trade_id),
        )

    if trade_id:
        try:
            from src.engine.trade_audit import audit_multileg_close

            audit_multileg_close(trade_id)
        except Exception:
            log.exception("close_book: accounting audit failed for trade %s", trade_id)

        try:
            from src.scheduler.ml_training_job import on_trade_closed

            on_trade_closed()
        except Exception:
            pass

        # Dispatch Multi-Leg Trade Exit Notification to Telegram
        try:
            from src.alerts.telegram_dispatcher import send_text
            from datetime import datetime, timezone, timedelta
            IST = timezone(timedelta(hours=5, minutes=30))
            now_str = datetime.now(IST).strftime("%H:%M:%S IST")
            t_mode = str(trade_meta.get("trade_mode") or "PAPER").upper()
            t_sym = str(trade_meta.get("symbol") or symbol or "UNKNOWN")
            pnl_val = round(float(book_pnl), 2)
            pnl_emoji = "🟢" if pnl_val >= 0 else "🔴"
            pnl_str = f"+₹{pnl_val:,.2f}" if pnl_val >= 0 else f"-₹{abs(pnl_val):,.2f}"
            entry_und = float(trade_meta.get("entry_underlying") or 0.0)
            exit_und_str = f"{float(exit_underlying):.1f}" if exit_underlying is not None else "N/A"
            strat_str = str(trade_meta.get("strategy_type") or trade_meta.get("structure") or "MULTI_LEG").upper()

            exit_msg = (
                f"🛑 **MULTI-LEG EXIT | {t_sym} | {strat_str}** [{t_mode}]\n\n"
                f"• **Book ID:** `#{book_id}`\n"
                f"• **Exit Reason:** `{reason}`\n"
                f"• **Realized P&L:** {pnl_emoji} **{pnl_str}**\n"
                f"• **Spot:** `{entry_und:.1f}` ➔ `{exit_und_str}`\n"
                f"• **Time:** {now_str}"
            )
            send_text(exit_msg)
        except Exception as _te:
            log.warning("close_book: failed to dispatch exit alert for %s: %s", book_id, _te)
    return True


def close_leg(
    leg_id: int,
    closed_at: str,
    exit_premium: float,
    exit_reason: str,
    exit_order_id: str | None = None,
) -> None:
    """Close a single leg in a multi-leg book."""
    with get_conn() as conn:
        if exit_order_id is not None:
            conn.execute(
                "UPDATE multi_leg_legs SET status='CLOSED', closed_at=?, exit_premium=?, exit_reason=?, exit_order_id=? WHERE id=?",
                (closed_at, exit_premium, exit_reason, exit_order_id, leg_id),
            )
        else:
            conn.execute(
                "UPDATE multi_leg_legs SET status='CLOSED', closed_at=?, exit_premium=?, exit_reason=? WHERE id=?",
                (closed_at, exit_premium, exit_reason, leg_id),
            )


def update_multi_leg_trade_pnl(book_id: str, total_pnl: float) -> None:
    """Update MTM total_pnl for an open multi-leg book in multi_leg_trades."""
    sql = "UPDATE multi_leg_trades SET total_pnl=? WHERE book_id=? AND status='OPEN'"
    with get_conn() as conn:
        conn.execute(sql, (round(float(total_pnl), 2), book_id))


def execute_multi_leg_adjustment(
    book_id: str,
    close_leg_id: int,
    exit_premium: float,
    new_leg: dict,
    new_net_premium: float | None = None,
    close_exit_order_id: str | None = None,
) -> bool:
    """Atomically roll/adjust a leg in a multi-leg book in a single WAL transaction."""
    from datetime import datetime, timezone

    if float(exit_premium) < 0:
        log.error("execute_multi_leg_adjustment: negative exit_premium %.2f for book %s", exit_premium, book_id)
        return False
    if float(new_leg.get("entry_premium") or 0) <= 0 or float(new_leg.get("strike") or 0) <= 0:
        log.error("execute_multi_leg_adjustment: invalid new_leg parameters for book %s: %s", book_id, new_leg)
        return False

    now_iso = datetime.now(timezone.utc).isoformat()
    trade_id = None
    new_leg_dict = dict(new_leg)
    with get_conn() as conn:
        trade = conn.execute(
            "SELECT id, net_premium, trade_mode, expiry, snapshot_id FROM multi_leg_trades WHERE book_id=? AND status='OPEN'",
            (book_id,)
        ).fetchone()
        if not trade:
            return False
        trade_id = int(trade["id"])
        trade_dict = dict(trade)

        # 1. Close tested leg (verify rowcount so missing/already-closed leg aborts atomically)
        close_reason = f"AI_ADJUST_ROLL_TO_{new_leg.get('strike')}_{new_leg.get('option_type')}"
        if close_exit_order_id is not None:
            close_cur = conn.execute(
                "UPDATE multi_leg_legs SET status='CLOSED', closed_at=?, exit_premium=?, exit_reason=?, exit_order_id=? WHERE id=? AND trade_id=? AND status='OPEN'",
                (now_iso, float(exit_premium), close_reason, str(close_exit_order_id), close_leg_id, trade_id)
            )
        else:
            close_cur = conn.execute(
                "UPDATE multi_leg_legs SET status='CLOSED', closed_at=?, exit_premium=?, exit_reason=? WHERE id=? AND trade_id=? AND status='OPEN'",
                (now_iso, float(exit_premium), close_reason, close_leg_id, trade_id)
            )
        if close_cur.rowcount == 0:
            log.warning("execute_multi_leg_adjustment: target leg %s not open for book %s", close_leg_id, book_id)
            return False

        # 2. Insert new replacement leg with full metadata (including gtt_order_id for live SL tracking)
        new_leg_dict["trade_id"] = trade_id
        new_leg_dict.setdefault("exit_premium", 0.0)
        new_leg_dict.setdefault("theta", 0.0)
        new_leg_dict.setdefault("vega", 0.0)
        new_leg_dict.setdefault("iv", 0.0)
        new_leg_dict.setdefault("status", "OPEN")
        new_leg_dict.setdefault("closed_at", None)
        new_leg_dict.setdefault("exit_reason", None)
        new_leg_dict.setdefault("broker_order_id", None)
        new_leg_dict.setdefault("gtt_order_id", None)
        new_leg_dict.setdefault("book_id", book_id)
        new_leg_dict.setdefault("expiry", trade_dict.get("expiry"))
        new_leg_dict.setdefault("current_premium", new_leg_dict.get("entry_premium"))
        new_leg_dict.setdefault("snapshot_id", trade_dict.get("snapshot_id"))
        trade_mode = trade_dict.get("trade_mode") or "PAPER"
        new_leg_dict.setdefault("trade_mode", trade_mode)

        leg_sql = """
            INSERT INTO multi_leg_legs
                (trade_id, side, lots, strike, option_type, entry_premium, exit_premium,
                 delta, theta, vega, iv, rationale, status, closed_at, exit_reason, broker_order_id,
                 gtt_order_id, book_id, expiry, trade_mode, current_premium, snapshot_id)
            VALUES
                (:trade_id, :side, :lots, :strike, :option_type, :entry_premium, :exit_premium,
                 :delta, :theta, :vega, :iv, :rationale, :status, :closed_at, :exit_reason, :broker_order_id,
                 :gtt_order_id, :book_id, :expiry, :trade_mode, :current_premium, :snapshot_id)
        """
        conn.execute(leg_sql, new_leg_dict)

        # 3. Update book adjustment_count and net_premium if supplied
        if new_net_premium is not None:
            conn.execute(
                "UPDATE multi_leg_trades SET adjustment_count = adjustment_count + 1, net_premium=? WHERE id=?",
                (round(float(new_net_premium), 2), trade_id)
            )
        else:
            conn.execute(
                "UPDATE multi_leg_trades SET adjustment_count = adjustment_count + 1 WHERE id=?",
                (trade_id,)
            )

    if trade_id:
        try:
            from src.engine.trade_audit import audit_multileg_adjustment

            audit_multileg_adjustment(trade_id, close_leg_id, new_leg_dict)
        except Exception:
            log.exception("execute_multi_leg_adjustment: audit failed for trade %s", trade_id)
    return True


def list_multi_leg_trades(status_filter: str | None = None, trade_mode_filter: str | None = None) -> list[dict]:
    """List multi-leg trades (from multi_leg_trades table and paper_trades leg_group_id) with live CMPs and P&L.
    
    :param status_filter: 'OPEN', 'CLOSED', or 'ALL' (default None/ALL)
    :param trade_mode_filter: 'PAPER', 'SHADOW', 'LIVE', or None (default None/ALL)
    """
    from config.settings import LOT_SIZES
    from src.engine.accounting import calculate_book_pnl

    result_trades = []
    sf = (status_filter or "ALL").upper().strip()
    tmf = (trade_mode_filter or "").upper().strip()
    
    # 1. Fetch from multi_leg_trades table
    clauses = []
    params = []
    if sf == "OPEN":
        clauses.append("status='OPEN'")
    elif sf == "CLOSED":
        clauses.append("status != 'OPEN'")

    if tmf in ("PAPER", "SHADOW", "LIVE"):
        clauses.append("trade_mode = ?")
        params.append(tmf)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT * FROM multi_leg_trades {where_sql} ORDER BY opened_at DESC"
        
    try:
        with get_read_conn() as conn:
            ml_rows = [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]
            for t in ml_rows:
                legs_sql = "SELECT * FROM multi_leg_legs WHERE trade_id=? ORDER BY strike, option_type"
                legs = [dict(r) for r in conn.execute(legs_sql, (t["id"],)).fetchall()]
                
                symbol = t.get("symbol", "")
                base_sym = symbol.upper().split()[0] if symbol else ""
                lot_size = LOT_SIZES.get(base_sym, 1)
                
                is_open = (t.get("status") == "OPEN")
                
                for leg in legs:
                    stk = leg.get("strike")
                    op_type = leg.get("option_type", "CE")
                    exp = leg.get("expiry") or t.get("expiry")
                    entry_p = float(leg.get("entry_premium") or leg.get("entry_price") or 0.0)
                    leg_status = (leg.get("status") or ("OPEN" if is_open else "CLOSED")).upper()

                    if is_open and leg_status == "CLOSED":
                        continue
                    if not is_open:
                        side = (leg.get("side") or "SELL").upper()
                        lots = int(leg.get("lots") or leg.get("lot_size") or 1)
                        leg_exit_p = leg.get("exit_premium")
                        cmp = float(leg_exit_p) if leg_exit_p is not None else float(leg.get("current_premium") or entry_p)
                        leg["cmp"] = round(cmp, 2)
                        if side == "SELL":
                            leg_pnl = (entry_p - cmp) * lots * lot_size
                        else:
                            leg_pnl = (cmp - entry_p) * lots * lot_size
                        leg["pnl"] = round(leg_pnl, 2)
                        continue

                    cmp = None
                    und_price = 0.0
                    und_row = conn.execute(
                        "SELECT price FROM underlying_price WHERE symbol=? OR symbol=? ORDER BY fetched_at DESC LIMIT 1",
                        (symbol, base_sym)
                    ).fetchone()
                    if und_row:
                        und_price = float(und_row["price"] or 0.0)

                    if op_type in ("CE", "PE") and stk:
                        from src.engine.trade_plan import is_valid_option_premium
                        snap_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
                        if exp:
                            opt_rows = conn.execute(
                                "SELECT ltp, oi, volume FROM option_chain_snapshots WHERE (symbol=? OR symbol=?) AND expiry=? AND ABS(strike - ?) < 0.01 AND option_type=? AND ltp IS NOT NULL AND ltp > 0 AND fetched_at >= ? ORDER BY fetched_at DESC LIMIT 5",
                                (symbol, base_sym, exp, float(stk), op_type, snap_cutoff)
                            ).fetchall()
                        else:
                            opt_rows = conn.execute(
                                "SELECT ltp, oi, volume FROM option_chain_snapshots WHERE (symbol=? OR symbol=?) AND ABS(strike - ?) < 0.01 AND option_type=? AND ltp IS NOT NULL AND ltp > 0 AND fetched_at >= ? ORDER BY fetched_at DESC LIMIT 5",
                                (symbol, base_sym, float(stk), op_type, snap_cutoff)
                            ).fetchall()
                        for opt_row in opt_rows:
                            cand_ltp = float(opt_row["ltp"])
                            if is_valid_option_premium(float(stk), op_type, cand_ltp, und_price):
                                cmp = cand_ltp
                                break
                    
                    if cmp is None and op_type in ("CE", "PE") and stk:
                        # Fallback 1: latest option_chain_snapshots row (e.g. after market close when >15m old)
                        from src.engine.trade_plan import is_valid_option_premium
                        if exp:
                            opt_rows = conn.execute(
                                "SELECT ltp FROM option_chain_snapshots WHERE (symbol=? OR symbol=?) AND expiry=? AND ABS(strike - ?) < 0.01 AND option_type=? AND ltp IS NOT NULL AND ltp > 0 ORDER BY fetched_at DESC LIMIT 3",
                                (symbol, base_sym, exp, float(stk), op_type)
                            ).fetchall()
                        else:
                            opt_rows = conn.execute(
                                "SELECT ltp FROM option_chain_snapshots WHERE (symbol=? OR symbol=?) AND ABS(strike - ?) < 0.01 AND option_type=? AND ltp IS NOT NULL AND ltp > 0 ORDER BY fetched_at DESC LIMIT 3",
                                (symbol, base_sym, float(stk), op_type)
                            ).fetchall()
                        for opt_row in opt_rows:
                            cand_ltp = float(opt_row["ltp"])
                            if is_valid_option_premium(float(stk), op_type, cand_ltp, und_price):
                                cmp = cand_ltp
                                break

                    if cmp is None:
                        # Fallback 2: persisted current_premium on the leg (updated by live/paper monitor)
                        cur_p = float(leg.get("current_premium") or 0.0)
                        if cur_p > 0:
                            cmp = cur_p

                    if cmp is None:
                        # Fallback 3: Delta-based price estimation from underlying movement (never set CMP = spot)
                        entry_und = float(t.get("entry_underlying") or und_price or 0.0)
                        if und_price > 0 and entry_und > 0 and entry_p > 0:
                            und_move = und_price - entry_und
                            raw_d = leg.get("delta")
                            delta = float(raw_d) if raw_d is not None else 0.25
                            delta_sign = abs(delta) if op_type == "CE" else -abs(delta)
                            cmp = max(0.05, round(entry_p + delta_sign * und_move, 2))
                        else:
                            cmp = entry_p
                            
                    leg["cmp"] = round(cmp, 2)
                
                t["legs"] = legs
                if float(t.get("net_premium") or 0.0) <= 0 and legs:
                    sell_entry_sum = sum(float(l.get("entry_premium") or l.get("entry_price") or 0.0) for l in legs if (l.get("side") or "SELL").upper() == "SELL")
                    buy_entry_sum = sum(float(l.get("entry_premium") or l.get("entry_price") or 0.0) for l in legs if (l.get("side") or "SELL").upper() == "BUY")
                    t["net_premium"] = round(sell_entry_sum - buy_entry_sum, 2)

                if is_open and legs:
                    net_pnl, legs = calculate_book_pnl(
                        legs, lot_size, symbol,
                        exit_underlying=float(t.get("entry_underlying") or 0.0),
                        deduct_transaction_costs=True,
                    )
                    gross_pnl = round(sum(leg["pnl"] for leg in legs), 2)
                    t["legs"] = legs
                    t["gross_pnl_rupees"] = gross_pnl
                    t["estimated_transaction_costs"] = round(gross_pnl - net_pnl, 2)
                    t["total_pnl"] = net_pnl
                    open_legs = [l for l in legs if (l.get("status") or "OPEN").upper() != "CLOSED"]
                    sell_cmp_sum = sum(float(l["cmp"]) for l in open_legs if (l.get("side") or "SELL").upper() == "SELL")
                    buy_cmp_sum = sum(float(l["cmp"]) for l in open_legs if (l.get("side") or "SELL").upper() == "BUY")
                    t["cmp"] = round(sell_cmp_sum - buy_cmp_sum, 2)
                result_trades.append(t)
    except Exception as e:
        log.exception("[schema] Error fetching multi_leg_trades: %s", e)
            
    # 2. Fetch TFSS/grouped strangles from paper_trades table by leg_group_id (Only for PAPER mode or ALL)
    if tmf in ("", "PAPER"):
        group_sql = """
        SELECT leg_group_id, symbol, MIN(opened_at) as opened_at, MAX(closed_at) as closed_at,
               COUNT(*) as leg_count,
               SUM(CASE WHEN status='OPEN' THEN 1 ELSE 0 END) as open_legs,
               SUM(pnl_rupees) as total_pnl,
               MAX(setup_type) as setup_type,
               MAX(expiry) as expiry
        FROM paper_trades
        WHERE leg_group_id IS NOT NULL AND leg_group_id != ''
        GROUP BY leg_group_id
        ORDER BY opened_at DESC
        """
        try:
            with get_read_conn() as conn:
                grouped_rows = [dict(r) for r in conn.execute(group_sql).fetchall()]
                existing_refs = {str(t.get("trade_ref") or t.get("id")) for t in result_trades}
                
                for g in grouped_rows:
                    gid = g["leg_group_id"]
                    if gid in existing_refs:
                        continue

                    status = "OPEN" if g["open_legs"] > 0 else "CLOSED"
                    if sf == "OPEN" and status != "OPEN":
                        continue
                    if sf == "CLOSED" and status != "CLOSED":
                        continue

                    legs_sql = "SELECT * FROM paper_trades WHERE leg_group_id=? ORDER BY option_type, strike"
                    p_legs = [dict(r) for r in conn.execute(legs_sql, (gid,)).fetchall()]
                    if not p_legs:
                        continue

                    symbol = g["symbol"]
                    base_sym = symbol.upper().split()[0] if symbol else ""
                    lot_size = LOT_SIZES.get(base_sym, 1)

                    status = "OPEN" if g["open_legs"] > 0 else "CLOSED"
                    net_prem = sum(
                        (float(l.get("entry_premium") or 0.0) * float(l.get("lots") or l.get("lot_size") or 1.0))
                        * (1.0 if (l.get("side") or "SELL").upper() == "SELL" else -1.0)
                        for l in p_legs
                    )
                    
                    formatted_legs = []
                    group_live_pnl = 0.0
                    has_group_live_pnl = False

                    for l in p_legs:
                        stk = l.get("strike")
                        op_type = (l.get("option_type") or "CE").upper()
                        exp = l.get("expiry") or g.get("expiry")
                        side = (l.get("side") or "SELL").upper()
                        entry_p = float(l.get("entry_premium") or 0.0)
                        lots = int(l.get("lots") or l.get("lot_size") or 1)
                        l_size = int(l.get("lot_size") or lot_size)
                        leg_is_open = str(l.get("status") or "OPEN").upper() == "OPEN"

                        if not leg_is_open:
                            leg_exit_p = l.get("exit_premium")
                            cmp_val = round(float(leg_exit_p), 2) if leg_exit_p is not None else entry_p
                            leg_pnl = float(l.get("pnl_rupees") or 0.0)
                            group_live_pnl += leg_pnl
                            formatted_legs.append({
                                "id": l.get("id"),
                                "side": side,
                                "lots": lots,
                                "strike": stk,
                                "option_type": op_type,
                                "entry_premium": entry_p,
                                "exit_premium": l.get("exit_premium"),
                                "cmp": cmp_val,
                                "pnl": round(leg_pnl, 2)
                            })
                            continue

                        cmp = None
                        und_price = 0.0
                        und_row = conn.execute(
                            "SELECT price FROM underlying_price WHERE symbol=? OR symbol=? ORDER BY fetched_at DESC LIMIT 1",
                            (symbol, base_sym)
                        ).fetchone()
                        if und_row:
                            und_price = float(und_row["price"] or 0.0)

                        if op_type in ("CE", "PE") and stk:
                            from src.engine.trade_plan import is_valid_option_premium
                            snap_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
                            if exp:
                                opt_rows = conn.execute(
                                    "SELECT ltp, oi, volume FROM option_chain_snapshots WHERE (symbol=? OR symbol=?) AND expiry=? AND ABS(strike - ?) < 0.01 AND option_type=? AND ltp IS NOT NULL AND ltp > 0 AND fetched_at >= ? ORDER BY fetched_at DESC LIMIT 5",
                                    (symbol, base_sym, exp, float(stk), op_type, snap_cutoff)
                                ).fetchall()
                            else:
                                opt_rows = conn.execute(
                                    "SELECT ltp, oi, volume FROM option_chain_snapshots WHERE (symbol=? OR symbol=?) AND ABS(strike - ?) < 0.01 AND option_type=? AND ltp IS NOT NULL AND ltp > 0 AND fetched_at >= ? ORDER BY fetched_at DESC LIMIT 5",
                                    (symbol, base_sym, float(stk), op_type, snap_cutoff)
                                ).fetchall()
                            for opt_row in opt_rows:
                                cand_ltp = float(opt_row["ltp"])
                                if is_valid_option_premium(float(stk), op_type, cand_ltp, und_price):
                                    cmp = cand_ltp
                                    break

                        if cmp is None:
                            # Delta-based price estimation from underlying movement (never set CMP = spot)
                            entry_und = float(l.get("entry_underlying") or l.get("underlying") or und_price or 0.0)
                            if und_price > 0 and entry_und > 0 and entry_p > 0:
                                und_move = und_price - entry_und
                                raw_d = l.get("delta")
                                delta = float(raw_d) if raw_d is not None else 0.25
                                delta_sign = abs(delta) if op_type == "CE" else -abs(delta)
                                cmp = max(0.05, round(entry_p + delta_sign * und_move, 2))
                            else:
                                cmp = entry_p

                        cmp_val = round(cmp, 2) if cmp is not None else entry_p
                        if cmp is not None:
                            has_group_live_pnl = True
                            if side == "SELL":
                                leg_pnl = (entry_p - cmp) * lots * l_size
                            else:
                                leg_pnl = (cmp - entry_p) * lots * l_size
                            group_live_pnl += leg_pnl
                        else:
                            leg_pnl = float(l.get("pnl_rupees") or 0.0)

                        formatted_legs.append({
                            "id": l.get("id"),
                            "side": side,
                            "lots": lots,
                            "strike": stk,
                            "option_type": op_type,
                            "entry_premium": entry_p,
                            "exit_premium": l.get("exit_premium"),
                            "cmp": cmp_val,
                            "pnl": round(leg_pnl, 2)
                        })

                    ref_id = gid.split(":")[-1] if ":" in gid else gid
                    calc_pnl = round(group_live_pnl, 2) if (has_group_live_pnl or status != "OPEN") else round(g["total_pnl"] or 0.0, 2)
                    sell_cmp_sum = sum(float(f["cmp"]) for f in formatted_legs if f.get("side") == "SELL")
                    buy_cmp_sum = sum(float(f["cmp"]) for f in formatted_legs if f.get("side") == "BUY")
                    group_cmp = round(sell_cmp_sum - buy_cmp_sum, 2)

                    result_trades.append({
                        "id": gid,
                        "trade_ref": ref_id,
                        "symbol": g["symbol"],
                        "expiry": g.get("expiry"),
                        "structure": g["setup_type"] or "TFSS_STRANGLE",
                        "net_premium": round(net_prem, 2),
                        "margin_req": round(net_prem * lot_size * 10, 2),
                        "cmp": group_cmp,
                        "total_pnl": calc_pnl,
                        "opened_at": g["opened_at"],
                        "closed_at": g["closed_at"],
                        "status": status,
                        "reason": p_legs[0].get("exit_reason") if p_legs else None,
                        "legs": formatted_legs
                    })
        except Exception as exc:
            log.exception("[schema] Error building grouped multi-leg trades: %s", exc)

    return result_trades


def get_open_books_for_symbol(symbol: str, trade_mode: str | None = None) -> list[dict]:
    """Get all distinct open books for a symbol, each with its legs.
    
    Args:
        symbol: Trading symbol
        trade_mode: Optional filter - 'PAPER' or 'LIVE'. If None, returns all.
    """
    if trade_mode:
        sql = "SELECT * FROM multi_leg_trades WHERE symbol=? AND status='OPEN' AND trade_mode=? ORDER BY opened_at DESC"
        with get_read_conn() as conn:
            trades = [dict(r) for r in conn.execute(sql, (symbol, trade_mode)).fetchall()]
    else:
        sql = "SELECT * FROM multi_leg_trades WHERE symbol=? AND status='OPEN' ORDER BY opened_at DESC"
        with get_read_conn() as conn:
            trades = [dict(r) for r in conn.execute(sql, (symbol,)).fetchall()]
    for trade in trades:
        trade["legs"] = get_open_book_legs(trade["id"])
    return trades


def get_open_book_legs(trade_id: int) -> list[dict]:
    """Get all open legs for a multi-leg trade."""
    sql = "SELECT * FROM multi_leg_legs WHERE trade_id=? AND status='OPEN' ORDER BY strike, option_type"
    with get_read_conn() as conn:
        return [dict(r) for r in conn.execute(sql, (trade_id,)).fetchall()]


def get_open_book_legs_by_book_id(book_id: str) -> list[dict]:
    """Get all open legs for a book identified by book_id."""
    sql = """
        SELECT l.* FROM multi_leg_legs l
        JOIN multi_leg_trades t ON l.trade_id = t.id
        WHERE t.book_id=? AND l.status='OPEN'
        ORDER BY l.strike, l.option_type
    """
    with get_read_conn() as conn:
        return [dict(r) for r in conn.execute(sql, (book_id,)).fetchall()]


def delete_multi_leg_trade(trade_ref: Any) -> int:
    """Delete a multi-leg trade by book_id, positive id, or non-zero trade_ref (cascade deletes legs),
    or close OPEN TFSS paper_trades matching leg_group_id. Returns affected row count."""
    ref_str = str(trade_ref or "").strip()
    if not ref_str:
        return 0
    clean_ref = ref_str[1:] if ref_str.startswith("#") else ref_str
    if not clean_ref:
        return 0

    is_pos_int = clean_ref.isdigit() and int(clean_ref) > 0
    deleted = 0

    with get_conn() as conn:
        clauses = ["book_id=?"]
        params: list[Any] = [clean_ref]
        if ref_str != clean_ref:
            clauses.append("book_id=?")
            params.append(ref_str)
        if is_pos_int:
            clauses.append("id=?")
            params.append(int(clean_ref))
        # Guard: trade_ref defaults to 0 on new books — never match trade_ref=0
        if clean_ref != "0":
            clauses.append("(trade_ref=? AND trade_ref != 0)")
            params.append(clean_ref)

        where_sql = " OR ".join(clauses)
        matched_rows = conn.execute(
            f"SELECT id FROM multi_leg_trades WHERE {where_sql}", tuple(params)
        ).fetchall()
        matched_ids = [int(r["id"]) for r in matched_rows]
        if matched_ids:
            placeholders = ",".join("?" for _ in matched_ids)
            conn.execute(
                f"DELETE FROM trade_autopsies WHERE source_table='multi_leg_trades' AND trade_id IN ({placeholders})",
                tuple(matched_ids),
            )
            cur = conn.execute(
                f"DELETE FROM multi_leg_trades WHERE id IN ({placeholders})",
                tuple(matched_ids),
            )
            deleted += cur.rowcount

        tfss_cur = conn.execute(
            "UPDATE paper_trades SET status='CLOSED_MANUAL', closed_at=CURRENT_TIMESTAMP, exit_reason='Closed via dashboard' "
            "WHERE (leg_group_id=? OR leg_group_id=?) AND status='OPEN'",
            (ref_str, clean_ref),
        )
        deleted += tfss_cur.rowcount
    return deleted


def update_multi_leg_leg_exit_premium(leg_id: int, exit_premium: float) -> None:
    """Update exit premium for a specific multi-leg leg."""
    sql = "UPDATE multi_leg_legs SET exit_premium=? WHERE id=?"
    with get_conn() as conn:
        conn.execute(sql, (exit_premium, leg_id))


def update_multi_leg_leg_current_premium(leg_id: int, current_premium: float) -> None:
    """Persist live MTM premium for an open leg.

    Called by multileg_paper_trading._calc_multileg_pnl on every MTM pass so the
    digest code path that reads legs from DB (via get_open_books_for_symbol) can
    surface a real current_premium instead of silently falling back to entry.
    Safe to call on closed legs too — the value will simply be ignored by
    consumers that filter status='OPEN'.
    """
    if leg_id is None:
        return
    sql = "UPDATE multi_leg_legs SET current_premium=? WHERE id=?"
    with get_conn() as conn:
        conn.execute(sql, (current_premium, leg_id))


def update_leg_exit(leg_id: int, exit_premium: float, closed_at: str, exit_reason: str) -> None:
    """Update leg exit details."""
    sql = "UPDATE multi_leg_legs SET exit_premium=?, status='CLOSED', closed_at=?, exit_reason=? WHERE id=?"
    with get_conn() as conn:
        conn.execute(sql, (exit_premium, closed_at, exit_reason, leg_id))


def increment_adjustment_count(book_id: str) -> None:
    """Increment the adjustment count for a book."""
    sql = "UPDATE multi_leg_trades SET adjustment_count = adjustment_count + 1 WHERE book_id=?"
    with get_conn() as conn:
        conn.execute(sql, (book_id,))


# ── OPS Agent: Health State Stamps ──────────────────────────────────────────

def stamp_health(key: str, status: str, detail: str = "") -> None:
    """Write a health state row for ops_agent.py to read."""
    now_ist = datetime.now(_IST).isoformat()
    sql = """
        INSERT INTO health_state (key, status, detail, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            status=excluded.status,
            detail=excluded.detail,
            updated_at=excluded.updated_at
    """
    with get_conn() as conn:
        conn.execute(sql, (key, status, detail, now_ist))


def purge_expired_health_stamps() -> None:
    """Purge transient health stamps like rescan_trigger_* older than 24h."""
    try:
        cutoff = (datetime.now(_IST) - timedelta(hours=24)).isoformat()
        with get_conn() as conn:
            conn.execute(
                "DELETE FROM health_state WHERE key LIKE 'rescan_trigger_%' AND updated_at < ?",
                (cutoff,)
            )
    except Exception as e:
        log.debug("purge_expired_health_stamps failed: %s", e)


def read_health_state() -> list[dict]:
    """Read all health state rows (for /health endpoint and ops_agent), filtering expired rescan triggers."""
    cutoff = (datetime.now(_IST) - timedelta(hours=24)).isoformat()
    with get_conn(read_only=True) as conn:
        rows = conn.execute(
            "SELECT * FROM health_state WHERE NOT (key LIKE 'rescan_trigger_%' AND updated_at < ?)",
            (cutoff,)
        ).fetchall()
    return [dict(r) for r in rows]


def read_health_state_ro() -> list[dict]:
    """Read-only health state for ops_agent (separate connection, no WAL lock), filtering expired rescan triggers."""
    try:
        db_uri = Path(DB_PATH).as_uri() + "?mode=ro"
        conn = sqlite3.connect(
            db_uri,
            uri=True,
            detect_types=sqlite3.PARSE_DECLTYPES,
            timeout=5.0,
        )
        conn.row_factory = sqlite3.Row
        cutoff = (datetime.now(_IST) - timedelta(hours=24)).isoformat()
        rows = conn.execute(
            "SELECT * FROM health_state WHERE NOT (key LIKE 'rescan_trigger_%' AND updated_at < ?)",
            (cutoff,)
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def get_open_positions_count() -> int:
    """Count open paper + live positions (including multi-leg)."""
    with get_conn(read_only=True) as conn:
        paper = conn.execute(
            "SELECT COUNT(*) as c FROM paper_trades WHERE status='OPEN'"
        ).fetchone()["c"]
        live = conn.execute(
            "SELECT COUNT(*) as c FROM live_trades WHERE status='OPEN'"
        ).fetchone()["c"]
        try:
            ml = conn.execute(
                "SELECT COUNT(*) as c FROM multi_leg_trades WHERE status='OPEN'"
            ).fetchone()["c"]
        except Exception as e:
            log.debug("get_open_positions_count: multi_leg_trades count failed: %s", e)
            ml = 0
    return paper + live + ml


def get_open_live_positions_count_ro() -> int:
    """Count open live positions (single-leg + multi-leg) using read-only connection."""
    try:
        db_uri = Path(DB_PATH).as_uri() + "?mode=ro"
        conn = sqlite3.connect(
            db_uri,
            uri=True,
            detect_types=sqlite3.PARSE_DECLTYPES,
            timeout=5.0,
        )
        conn.row_factory = sqlite3.Row
        live = conn.execute(
            "SELECT COUNT(*) as c FROM live_trades WHERE status='OPEN'"
        ).fetchone()["c"]
        try:
            ml_live = conn.execute(
                "SELECT COUNT(*) as c FROM multi_leg_trades WHERE status='OPEN' AND UPPER(trade_mode)='LIVE'"
            ).fetchone()["c"]
        except Exception as e:
            log.debug("get_open_live_positions_count_ro: multi_leg_trades count failed: %s", e)
            ml_live = 0
        conn.close()
        return live + ml_live
    except Exception as e:
        log.debug("get_open_live_positions_count_ro: connection failed: %s", e)
        return 0


def get_open_paper_positions_count_ro() -> int:
    """Count open paper positions (single-leg + multi-leg) using read-only connection."""
    try:
        db_uri = Path(DB_PATH).as_uri() + "?mode=ro"
        conn = sqlite3.connect(
            db_uri,
            uri=True,
            detect_types=sqlite3.PARSE_DECLTYPES,
            timeout=5.0,
        )
        conn.row_factory = sqlite3.Row
        paper = conn.execute(
            "SELECT COUNT(*) as c FROM paper_trades WHERE status='OPEN'"
        ).fetchone()["c"]
        try:
            ml_paper = conn.execute(
                "SELECT COUNT(*) as c FROM multi_leg_trades WHERE status='OPEN' AND UPPER(trade_mode)='PAPER'"
            ).fetchone()["c"]
        except Exception as e:
            log.debug("get_open_paper_positions_count_ro: multi_leg_trades count failed: %s", e)
            ml_paper = 0
        conn.close()
        return paper + ml_paper
    except Exception as e:
        log.debug("get_open_paper_positions_count_ro: connection failed: %s", e)
        return 0


def get_open_positions_count_ro() -> int:
    """Count open paper + live positions (including multi-leg) using a read-only connection."""
    return get_open_live_positions_count_ro() + get_open_paper_positions_count_ro()



def get_oldest_open_position_age_min() -> float | None:
    """Return age in minutes of the oldest open position, or None if none open."""
    with get_conn(read_only=True) as conn:
        row = conn.execute(
            """
            SELECT MIN(opened_at) as oldest FROM (
                SELECT opened_at FROM paper_trades WHERE status='OPEN'
                UNION ALL
                SELECT opened_at FROM live_trades WHERE status='OPEN'
                UNION ALL
                SELECT opened_at FROM multi_leg_trades WHERE status='OPEN'
            )
            """
        ).fetchone()
    if not row or not row["oldest"]:
        return None
    try:
        opened = datetime.fromisoformat(row["oldest"].replace("Z", "+00:00"))
        if opened.tzinfo is None:
            opened = opened.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - opened).total_seconds() / 60.0
    except Exception as e:
        log.debug("get_oldest_open_position_age_min: date parse failed: %s", e)
        return None



def stamp_open_positions() -> None:
    """Stamp open_positions health row with count and oldest age."""
    live = get_open_live_positions_count_ro()
    paper = get_open_paper_positions_count_ro()
    total = live + paper
    age = get_oldest_open_position_age_min()
    detail = f"count={total} live={live} paper={paper}"
    if age is not None:
        detail += f" oldest_age={age:.0f}m"
    stamp_health("open_positions", "OK", detail)


# ── Scheduler Scan Progress & Lock Persistence (Audit Item 2) ─────────────────

def get_persisted_scan_progress(class_key: str, trade_date: str) -> dict | None:
    """Retrieve persisted scan interval, market close state, and lock info for a market class on a date."""
    with get_conn(read_only=True) as conn:
        row = conn.execute(
            "SELECT class_key, trade_date, last_interval_idx, market_close_done, is_scanning, scan_started_at, updated_at "
            "FROM scheduler_scan_progress WHERE class_key = ? AND trade_date = ?",
            (class_key, trade_date),
        ).fetchone()
        return dict(row) if row else None


def save_persisted_scan_progress(
    class_key: str,
    trade_date: str,
    last_interval_idx: int | None = None,
    market_close_done: bool | None = None,
    is_scanning: bool | None = None,
) -> None:
    """Persist or update scheduler scan progress for a market class and date."""
    now_utc = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT last_interval_idx, market_close_done, is_scanning, scan_started_at FROM scheduler_scan_progress WHERE class_key = ? AND trade_date = ?",
            (class_key, trade_date),
        ).fetchone()

        cur_idx = row["last_interval_idx"] if row else -1
        cur_close = row["market_close_done"] if row else 0
        cur_scan = row["is_scanning"] if row else 0
        cur_started = row["scan_started_at"] if row else None

        new_idx = max(cur_idx, last_interval_idx) if last_interval_idx is not None else cur_idx
        new_close = 1 if (market_close_done is True or cur_close == 1) else (0 if market_close_done is False else cur_close)
        new_scan = (1 if is_scanning else 0) if is_scanning is not None else cur_scan
        new_started = now_utc if (is_scanning is True and cur_scan == 0) else (None if is_scanning is False else cur_started)

        conn.execute(
            """
            INSERT INTO scheduler_scan_progress (class_key, trade_date, last_interval_idx, market_close_done, is_scanning, scan_started_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(class_key, trade_date) DO UPDATE SET
                last_interval_idx = excluded.last_interval_idx,
                market_close_done = excluded.market_close_done,
                is_scanning = excluded.is_scanning,
                scan_started_at = excluded.scan_started_at,
                updated_at = excluded.updated_at
            """,
            (class_key, trade_date, new_idx, new_close, new_scan, new_started, now_utc),
        )


def acquire_scan_lock(class_key: str, trade_date: str, timeout_sec: int = 600) -> bool:
    """Acquire scan lock for class_key on trade_date. Returns True if acquired, False if another scan is active."""
    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.isoformat()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT is_scanning, scan_started_at FROM scheduler_scan_progress WHERE class_key = ? AND trade_date = ?",
            (class_key, trade_date),
        ).fetchone()

        if row and row["is_scanning"]:
            started_str = row["scan_started_at"]
            if started_str:
                try:
                    started_dt = datetime.fromisoformat(started_str.replace("Z", "+00:00"))
                    if started_dt.tzinfo is None:
                        started_dt = started_dt.replace(tzinfo=timezone.utc)
                    if (now_utc - started_dt).total_seconds() < timeout_sec:
                        return False
                except Exception:
                    pass

        conn.execute(
            """
            INSERT INTO scheduler_scan_progress (class_key, trade_date, last_interval_idx, market_close_done, is_scanning, scan_started_at, updated_at)
            VALUES (?, ?, -1, 0, 1, ?, ?)
            ON CONFLICT(class_key, trade_date) DO UPDATE SET
                is_scanning = 1,
                scan_started_at = excluded.scan_started_at,
                updated_at = excluded.updated_at
            """,
            (class_key, trade_date, now_iso, now_iso),
        )
        return True


def release_scan_lock(class_key: str, trade_date: str) -> None:
    """Release scan lock for class_key on trade_date."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE scheduler_scan_progress
            SET is_scanning = 0, updated_at = ?
            WHERE class_key = ? AND trade_date = ?
            """,
            (now_iso, class_key, trade_date),
        )


# =====================================================================
# Stock Futures Storage Functions (stockfut_*)
# =====================================================================

def insert_stockfut_trade(trade: dict, order_intent_id: str | None = None) -> int:
    """Insert a new stock futures trade, returning its row id."""
    gtt_ids = trade.get("gtt_ids")
    if isinstance(gtt_ids, list):
        gtt_ids = json.dumps(gtt_ids)

    with get_conn() as conn:
        cursor = conn.execute(
            """
            INSERT INTO stockfut_trades (
                symbol, tradingsymbol, expiry, side, lots, lot_size,
                entry_price, entry_time, sl, initial_sl, t1, t2,
                t1_lots, t2_lots, remaining_qty, gtt_ids, status,
                pnl, pnl_r, gross_pnl, tx_costs, snapshot_id, mode, order_tag
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trade["symbol"],
                trade["tradingsymbol"],
                trade["expiry"],
                trade["side"],
                int(trade["lots"]),
                int(trade["lot_size"]),
                float(trade["entry_price"]),
                trade["entry_time"],
                float(trade["sl"]),
                float(trade.get("initial_sl", trade["sl"])),
                float(trade["t1"]),
                float(trade["t2"]),
                int(trade["t1_lots"]),
                int(trade["t2_lots"]),
                int(trade["remaining_qty"]),
                gtt_ids,
                trade.get("status", "OPEN"),
                float(trade.get("pnl", 0.0)),
                float(trade.get("pnl_r", 0.0)),
                float(trade.get("gross_pnl", 0.0)),
                float(trade.get("tx_costs", 0.0)),
                trade.get("snapshot_id"),
                trade.get("mode", "PAPER"),
                trade.get("order_tag"),
            ),
        )
        _finish_stockfut_intent(conn, order_intent_id)
        return int(cursor.lastrowid)


def get_open_stockfut_trades(mode: str | None = None) -> list[dict]:
    """Retrieve all open or partial stock futures trades."""
    with get_read_conn() as conn:
        if mode:
            rows = conn.execute(
                """
                SELECT * FROM stockfut_trades
                WHERE status IN ('OPEN', 'PARTIAL') AND mode = ?
                ORDER BY id ASC
                """,
                (mode,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM stockfut_trades
                WHERE status IN ('OPEN', 'PARTIAL')
                ORDER BY id ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]


def get_stockfut_trade_by_id(trade_id: int) -> dict | None:
    """Retrieve a single stock futures trade by id."""
    with get_read_conn() as conn:
        row = conn.execute("SELECT * FROM stockfut_trades WHERE id = ?", (trade_id,)).fetchone()
        return dict(row) if row else None


def _finish_stockfut_intent(conn: sqlite3.Connection, intent_id: str | None) -> None:
    if intent_id:
        conn.execute(
            "UPDATE stockfut_order_intents SET status='APPLIED', updated_at=CURRENT_TIMESTAMP WHERE intent_id=?",
            (intent_id,),
        )


def get_recorded_stockfut_fill_ids(trade_id: int) -> set[str]:
    """Return broker_order_ids durably recorded for a stock futures trade."""
    with get_read_conn() as conn:
        rows = conn.execute(
            "SELECT broker_order_id FROM stockfut_fills WHERE trade_id = ?",
            (trade_id,),
        ).fetchall()
        return {str(r[0]) for r in rows if r[0]}


def _insert_stockfut_fills(
    conn: sqlite3.Connection, trade_id: int, fills: list[dict] | None
) -> None:
    if not fills:
        return
    for f in fills:
        oid = str(f.get("broker_order_id") or "").strip()
        if not oid:
            continue
        conn.execute(
            """
            INSERT OR IGNORE INTO stockfut_fills (
                trade_id, broker_order_id, broker_trade_id, gtt_id, side,
                quantity, price, fill_time, gross_pnl, charges
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trade_id,
                oid,
                str(f.get("broker_trade_id") or ""),
                str(f.get("gtt_id") or "") or None,
                str(f.get("side") or ""),
                int(f["quantity"]),
                float(f["price"]),
                f.get("fill_time"),
                float(f.get("gross_pnl") or 0.0),
                float(f.get("charges") or 0.0),
            ),
        )


def update_stockfut_trade(
    trade_id: int,
    updates: dict,
    order_intent_id: str | None = None,
    asof: str | None = None,
    fills: list[dict] | None = None,
) -> None:
    """Update arbitrary fields of a stock futures trade."""
    if not updates:
        return
    fields = []
    values = []
    for k, v in updates.items():
        if k == "gtt_ids" and isinstance(v, list):
            v = json.dumps(v)
        fields.append(f"{k} = ?")
        values.append(v)
    values.append(datetime.now(timezone.utc).isoformat())
    values.append(trade_id)
    set_clause = ", ".join(fields)
    with get_conn() as conn:
        if "pnl" in updates:
            _record_stockfut_realized_delta(conn, trade_id, float(updates["pnl"]), asof)
        conn.execute(f"UPDATE stockfut_trades SET {set_clause}, updated_at = ? WHERE id = ?", values)
        _insert_stockfut_fills(conn, trade_id, fills)
        _finish_stockfut_intent(conn, order_intent_id)


def _record_stockfut_realized_delta(
    conn: sqlite3.Connection, trade_id: int, new_pnl: float, asof: str | None
) -> None:
    trade = conn.execute("SELECT symbol, mode, pnl FROM stockfut_trades WHERE id=?", (trade_id,)).fetchone()
    if not trade:
        return
    symbol, mode, pnl = trade
    delta = round(new_pnl - float(pnl or 0), 2)
    if delta:
        conn.execute(
            "INSERT INTO stockfut_decisions (timestamp, kind, symbol, payload_json) VALUES (?, 'REALIZED_PNL', ?, ?)",
            (asof or datetime.now(timezone.utc).isoformat(), symbol,
             json.dumps({"trade_id": trade_id, "mode": mode, "delta": delta})),
        )


def close_stockfut_trade(
    trade_id: int,
    exit_price: float,
    exit_time: str,
    exit_reason: str,
    pnl: float,
    pnl_r: float,
    gross_pnl: float = 0.0,
    tx_costs: float = 0.0,
    order_intent_id: str | None = None,
    fills: list[dict] | None = None,
) -> None:
    """Mark a stock futures trade closed."""
    with get_conn() as conn:
        _record_stockfut_realized_delta(conn, trade_id, pnl, exit_time)
        conn.execute(
            """
            UPDATE stockfut_trades
            SET status = 'CLOSED', remaining_qty = 0, exit_price = ?, exit_time = ?,
                exit_reason = ?, pnl = ?, pnl_r = ?, gross_pnl = ?, tx_costs = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (exit_price, exit_time, exit_reason, pnl, pnl_r, gross_pnl, tx_costs, trade_id),
        )
        _insert_stockfut_fills(conn, trade_id, fills)
        _finish_stockfut_intent(conn, order_intent_id)


def insert_stockfut_watchlist(row: dict) -> int:
    """Insert or update a watchlist row for (scan_date, symbol)."""
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id, status FROM stockfut_watchlist WHERE scan_date = ? AND symbol = ?",
            (row["scan_date"], row["symbol"]),
        ).fetchone()
        if existing:
            row_id = existing["id"]
            if existing["status"] == "ARMED":
                conn.execute(
                    """
                    UPDATE stockfut_watchlist SET
                        scan_time = ?,
                        tradingsymbol = ?,
                        expiry = ?,
                        side = ?,
                        bias = ?,
                        score = ?,
                        planned_entry = ?,
                        sl = ?,
                        t1 = ?,
                        t2 = ?,
                        lots = ?,
                        lot_size = ?,
                        r_multiple = ?,
                        snapshot_id = ?,
                        status = ?,
                        atr = ?,
                        regime = ?,
                        instrument_token = ?
                    WHERE id = ?
                    """,
                    (
                        row["scan_time"],
                        row["tradingsymbol"],
                        row["expiry"],
                        row["side"],
                        row["bias"],
                        int(row["score"]),
                        float(row["planned_entry"]),
                        float(row["sl"]),
                        float(row["t1"]),
                        float(row["t2"]),
                        int(row["lots"]),
                        int(row["lot_size"]),
                        float(row["r_multiple"]),
                        row.get("snapshot_id"),
                        row.get("status", "ARMED"),
                        float(row["atr"]) if row.get("atr") else None,
                        row.get("regime", "NEUTRAL"),
                        row.get("instrument_token"),
                        row_id,
                    ),
                )
            return int(row_id)
        else:
            cursor = conn.execute(
                """
                INSERT INTO stockfut_watchlist (
                    scan_date, scan_time, symbol, tradingsymbol, expiry,
                    side, bias, score, planned_entry, sl, t1, t2, lots,
                    lot_size, r_multiple, status, skip_reason, snapshot_id, atr, regime, instrument_token
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["scan_date"],
                    row["scan_time"],
                    row["symbol"],
                    row["tradingsymbol"],
                    row["expiry"],
                    row["side"],
                    row["bias"],
                    int(row["score"]),
                    float(row["planned_entry"]),
                    float(row["sl"]),
                    float(row["t1"]),
                    float(row["t2"]),
                    int(row["lots"]),
                    int(row["lot_size"]),
                    float(row["r_multiple"]),
                    row.get("status", "ARMED"),
                    row.get("skip_reason"),
                    row.get("snapshot_id"),
                    float(row["atr"]) if row.get("atr") else None,
                    row.get("regime", "NEUTRAL"),
                    row.get("instrument_token"),
                ),
            )
            return int(cursor.lastrowid)


def get_latest_stockfut_watchlist(scan_date: str | None = None) -> list[dict]:
    """Retrieve the latest watchlist rows, deduplicated by symbol."""
    with get_read_conn() as conn:
        if scan_date:
            rows = conn.execute(
                """
                SELECT * FROM stockfut_watchlist
                WHERE scan_date = ?
                AND id IN (
                    SELECT MAX(id) FROM stockfut_watchlist
                    WHERE scan_date = ?
                    GROUP BY symbol
                )
                ORDER BY score DESC
                """,
                (scan_date, scan_date),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM stockfut_watchlist
                WHERE scan_date = (SELECT MAX(scan_date) FROM stockfut_watchlist)
                AND id IN (
                    SELECT MAX(id) FROM stockfut_watchlist
                    WHERE scan_date = (SELECT MAX(scan_date) FROM stockfut_watchlist)
                    GROUP BY symbol
                )
                ORDER BY score DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]


def get_stockfut_watchlist_history(limit: int = 100, status_filter: str | None = None) -> list[dict]:
    """Retrieve historical watchlist rows across all scan dates for rejection pattern analysis."""
    safe_limit = max(1, min(int(limit), 500))
    with get_read_conn() as conn:
        if status_filter and status_filter.upper() == "REJECTED":
            rows = conn.execute(
                """
                SELECT * FROM stockfut_watchlist
                WHERE status IN ('SKIPPED', 'EXPIRED', 'CANCELLED')
                ORDER BY scan_date DESC, score DESC, id DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        elif status_filter and status_filter.upper() != "ALL":
            rows = conn.execute(
                """
                SELECT * FROM stockfut_watchlist
                WHERE status = ?
                ORDER BY scan_date DESC, score DESC, id DESC
                LIMIT ?
                """,
                (status_filter.upper(), safe_limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM stockfut_watchlist
                ORDER BY scan_date DESC, score DESC, id DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        return [dict(r) for r in rows]


def update_stockfut_watchlist_status(
    watchlist_id: int, status: str, skip_reason: str | None = None, *, rejection: dict | None = None
) -> None:
    """Update a watchlist row and journal its rejection in the same transaction."""
    with get_conn() as conn:
        cursor = conn.execute(
            "UPDATE stockfut_watchlist SET status = ?, skip_reason = ? WHERE id = ?",
            (status, skip_reason, watchlist_id),
        )
        if rejection is not None and cursor.rowcount:
            conn.execute(
                """
                INSERT INTO stockfut_rejections
                    (watchlist_id, window, rejected_at, status, reason, track_until, payload_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(watchlist_id, window) DO NOTHING
                """,
                (watchlist_id, rejection["window"], rejection["rejected_at"], status,
                 rejection["reason"], rejection["track_until"], json.dumps(rejection["payload"], default=str)),
            )


def log_stockfut_decision(kind: str, symbol: str, payload: dict, snapshot_id: str | None = None) -> None:
    """Record a decision or skip event in stockfut_decisions."""
    now_iso = datetime.now(timezone.utc).isoformat()
    payload_str = json.dumps(payload, default=str)
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO stockfut_decisions (timestamp, kind, symbol, payload_json, snapshot_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            (now_iso, kind, symbol, payload_str, snapshot_id),
        )


def get_latest_stockfut_decision(kind: str, symbol: str | None = None) -> dict | None:
    """Retrieve the most recent decision record of a given kind."""
    with get_read_conn() as conn:
        if symbol:
            row = conn.execute(
                "SELECT * FROM stockfut_decisions WHERE kind = ? AND symbol = ? ORDER BY id DESC LIMIT 1",
                (kind, symbol),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM stockfut_decisions WHERE kind = ? ORDER BY id DESC LIMIT 1",
                (kind,),
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["payload"] = json.loads(d.get("payload_json") or "{}")
        except Exception:
            d["payload"] = {}
        return d


def insert_stockfut_order_intent(intent: dict) -> int:
    """Insert an order intent before broker dispatch."""
    with get_conn() as conn:
        recovery = intent.get("recovery")
        if recovery is not None:
            if conn.execute(
                "SELECT 1 FROM stockfut_order_intents WHERE symbol=? AND status='RECOVERY_PENDING'",
                (intent["symbol"],),
            ).fetchone():
                return 0
        cursor = conn.execute(
            """
            INSERT INTO stockfut_order_intents (
                intent_id, order_tag, symbol, tradingsymbol, side,
                quantity, order_type, price, status, broker_order_id, rejection_reason, recovery_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                intent["intent_id"],
                intent["order_tag"],
                intent["symbol"],
                intent["tradingsymbol"],
                intent["side"],
                int(intent["quantity"]),
                intent["order_type"],
                float(intent["price"]) if intent.get("price") is not None else None,
                intent.get("status", "PENDING"),
                intent.get("broker_order_id"),
                intent.get("rejection_reason"),
                json.dumps(recovery) if recovery is not None else None,
            ),
        )
        return int(cursor.lastrowid)


def get_pending_stockfut_orders() -> list[dict]:
    with get_read_conn() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT * FROM stockfut_order_intents WHERE status='RECOVERY_PENDING' ORDER BY id"
        )]


def get_stockfut_order_intent(intent_id: str) -> dict | None:
    """Get an order intent by intent_id."""
    with get_read_conn() as conn:
        row = conn.execute(
            "SELECT * FROM stockfut_order_intents WHERE intent_id = ?",
            (intent_id,),
        ).fetchone()
        return dict(row) if row else None


def update_stockfut_order_intent(
    intent_id: str,
    status: str,
    broker_order_id: str | None = None,
    rejection_reason: str | None = None,
) -> None:
    """Update an order intent status."""
    now_iso = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE stockfut_order_intents
            SET status = ?, broker_order_id = COALESCE(?, broker_order_id),
                rejection_reason = COALESCE(?, rejection_reason), updated_at = ?
            WHERE intent_id = ?
            """,
            (status, broker_order_id, rejection_reason, now_iso, intent_id),
        )

