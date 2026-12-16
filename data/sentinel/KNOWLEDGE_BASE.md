# NSEBOT Architecture — Scan Sentinel Knowledge Base

## 1. Core Pipeline Flow
1. **Option Chain Fetching (`src.fetchers.router`)**: Cascading multi-source fetch with Zerodha Kite (`kite`) as the primary fetcher across all symbols (NSE, BSE, and MCX), followed by `niftytrader`, `shoonya`, `sensibull`, `dhan_headless`, `nse_public`, and `moneycontrol`. Returns immediately on primary success (12s deadline) or falls back to secondary sources.
2. **Anomaly Detection (`src.engine.anomaly_detector`)**: Computes OI, PCR, Max Pain, support/resistance walls, volume anomalies, and checks fake LTP / Zero OI triggers.
3. **Engine-Aligned LLM Enrichment (`src.engine.llm_enrichment`)**: High-priority LLM chain led by **Antigravity Direct** (Gemini 3.8 Flash High via standalone Google CloudCode SSE bridge, bypassing OmniRouter) with secondary fallback to OmniRouter proxy models, Groq, Gemini, OpenCode Zen, NVIDIA NIM, and OpenRouter. Provides execution context without overriding engine direction. Fast failover (12s–25s) with 10-minute provider failure cooldown (30s for Antigravity 429s).
4. **Strategy Execution (`src.engine.strategy_registry`, `src.stockfut.jobs`)**: Executes options strategy runners (`MULTILEG`, `CORE`, `TIMEFRAME`, `TFSS`, `NG_PARITY`, `NG_MOMENTUM`, `NG_EVENT`), alongside the automated NSE Stock Futures swing execution system (`src.stockfut`).
5. **Risk Engine Guardrails (`src.engine.risk_engine`)**: Evaluates capital limits, max open trades, symbol-level TFSS combined net delta cap (0.60), dynamic TFSS book margin scaling up to 40% of total portfolio capital (`get_tfss_max_book_margin()`), and 0.03-delta disaster tail wings.
6. **Persistence & Position Tracking (`src.models.schema`)**: WAL-mode SQLite database with `BEGIN IMMEDIATE` transaction locks and lock retries.
7. **Structured Alerting (`src.alerts.digest`, `src.alerts.futures_digest`)**: Formats Telegram alerts verified strictly against committed database trades (`paper_trades`/`live_trades`/`multi_leg_trades`/`stockfut_trades`).
8. **Scheduler (`src.scheduler.job_runner.start_scheduler`)**: Main loop ticks every 10s, dispatches interval-driven scans per market class. **Mandatory final scan** at market close (15:38 IST NSE/BSE, 23:30/23:55 IST MCX) via `_maybe_market_close_scan()`, guaranteed to run regardless of configured scan frequency, scheduled 2 minutes before exchange close to allow order execution for adjustments. Uses per-class/date dedup tracker (`_last_market_close_scan_tracker`) to prevent duplicate scans within the same trading session.

---

## 2. Active Operational Failure Modes & Self-Healing Guardrails

### F1: Fake Option Premium (P0-CRITICAL)
- **Symptom:** Target/SL premium within 5% of underlying spot price.
- **Root Cause:** Illiquid or untraded options return spot price as LTP.
- **Self-Heal:** Flag verdict as `INVALID`, block trade execution in `trade_decision.py`.

### F2: Option Type Inversion / CE-PE Mismatch (P0-CRITICAL)
- **Symptom:** `GO_SHORT` with CE or `GO_LONG` with PE instrument.
- **Root Cause:** LLM output inversion or prompt parsing confusion.
- **Self-Heal:** `_enforce_engine_alignment()` auto-corrects LLM side to match OI direction. If unresolvable, blocks trade.

### F3: Pipeline Re-entrancy & Concurrency Locks (P0-CRITICAL)
- **Symptom:** Concurrent pipeline runs attempt duplicate trade entries.
- **Root Cause:** Overlapping scan intervals when previous tick stalls.
- **Self-Heal:** Non-blocking `_PIPELINE_LOCK = threading.Lock()` at pipeline start skips overlapping ticks cleanly.

### F4: SQLite Database Lock Contention (P1-HIGH)
- **Symptom:** `sqlite3.OperationalError: database is locked` during concurrent scan and position sync writes.
- **Root Cause:** Python `sqlite3` implicit DEFERRED transactions deadlocking during lock escalation.
- **Self-Heal:** `get_conn()` uses `isolation_level=None` with explicit `BEGIN IMMEDIATE` for write operations, 60s busy timeout, WAL mode, and a 5-attempt backoff retry loop.

### F5: Fetcher Degradation, MCX Priority & Fast Dual-Fetch Failover (P1-HIGH)
- **Symptom:** Primary fetcher hangs or fails (e.g. Shoonya timeout on MCX or Dhan timeout).
- **Resolution & Priority Cascade:** 
  1. Zerodha Kite has full verified MCX permissions (NCO, MCX, NFO, NSE, BSE, CDS, BFO). It provides 60+ real-time option strikes, Black-Scholes Greeks, 5-level depth, and native historical candles.
  2. _priority_for in router.py and config/settings.py routes MCX commodities (NATURALGAS, CRUDEOIL, GOLD, SILVER) strictly as:
     - **Primary:** kite (Zerodha Kite Connect)
     - **Fallback 1:** shoonya (Shoonya Finvasia)
     - **Fallback 2:** dhan_commodity (Dhan ScanX API)
     - **Fallback 3:** moneycontrol (Web scraper fallback)
  3. live_trading.py queries kite.ltp directly for all MCX: keys with automated failover to the router cascade.

### F6: Multi-Leg Expiry Filter & CMP Inflation (P0-CRITICAL)
- **Symptom:** Dashboard and paper trading show massive bloated CMPs (e.g. ₹500–790 on OTM options with entry premiums of ₹30–100), distorting open position PnL by lakhs.
- **Root Cause:** Live PnL enrichment queries (`_enrich_open_trades_with_live_pnl` in `dashboard_server.py` and `_calc_multileg_pnl` in `src/engine/multileg_paper_trading.py`) fell back to unfiltered option chain snapshot queries (`WHERE symbol=? AND strike=? AND option_type=?` WITHOUT filtering by `expiry`), selecting next-month expiry options (e.g., 2026-09-29 vs 2026-08-25) which have massive time value.
- **Self-Heal:** Enforce strict `expiry=?` filtering in option snapshot queries for both multi-leg and single-leg trades. Remove cross-expiry fallback queries completely.
- **Caveat — Shoonya Sequential Call Avalanche:** Shoonya `fetch_option_chain()` makes 3–4 sequential API calls (`_search_scrip`, `_get_quotes`, `_get_option_chain` + per-strike fallbacks), each with 6s timeout + 1 retry. Worst-case wall time (~22.5s+) exceeds the router's 12s deadline. The `0.1s` fallback timeout when the primary source succeeds can also produce false "fetch failed/timed out" warnings. Session-quota re-login (Playwright OAuth, 60–75s) guarantees a timeout if it triggers during a fetch cycle. No per-source timeout configuration exists — all Shoonya timeouts are hardcoded.

### F127: Direct Kite Manual Trade Auto-Reconciliation Fix (P0-CRITICAL)
- **Issue**: `sync_open_positions_with_kite()` in [live_trading.py](file:///c:/Users/manve/Downloads/NSEBOT/src/engine/live_trading.py#L1990) auto-adopted active Zerodha positions into `live_trades` table as `setup_type='DIRECT_KITE'`. However, when those manual positions were closed on Zerodha, DB rows remained in `status='OPEN'`, causing stale positions (`SENSEX 75500 PE`, `NATURALGAS 285 PE/290 PE/290 CE/FUT`) to persist under `🤖 BOT LIVE TRADES` on the Broker Console page.
- **Fix**: Added automated position reconciliation to `sync_open_positions_with_kite()` in [live_trading.py](file:///c:/Users/manve/Downloads/NSEBOT/src/engine/live_trading.py#L2045) — whenever an adopted `DIRECT_KITE` trade is no longer active in Zerodha's `net_positions`, it is automatically set to `status='CLOSED'`, `reason='Closed on Kite'` in SQLite DB. Reconciled and closed all stale DB rows.

### F128: Shoonya API Rate Limit (10 req/s User Cap) Fix (P0-CRITICAL)
- **Issue**: High-cadence option chain fetches (e.g., `SENSEX26AUG` option chain resolution) burst >10 requests per second to `api.shoonya.com/NorenWClientAPI/GetQuotes`, triggering HTTP 400 errors: `{"stat":"Not_Ok","emsg":"Invalid Input : Order Recieved 11 in a current second exceeds Limit 10 for user"}`.
- **Fix**: Implemented thread-safe sliding window rate limiter (`_throttle_rate_limit()` capping requests at max 8 req/sec) and added automatic 1.15s backoff retries on `exceeds Limit` responses in [shoonya_fetcher.py](file:///c:/Users/manve/Downloads/NSEBOT/src/fetchers/shoonya_fetcher.py#L585).

### F129: Dynamic Delta Rebalancing (0.50 Threshold) & 35% Time-Decay Profit Target (P1-HIGH)
- **Issue**: Single-trade pipeline guard prevented entering/rolling opposite strangle legs when an open trade drifted ITM, leaving tested legs exposed to unhedged directional losses. Time-decay targets were also taking profits too late or unevenly.
- **Fix**:
  1. Updated [config/trend_following_short_strangle.py](file:///c:/Users/manve/Downloads/NSEBOT/config/trend_following_short_strangle.py#L60) with `REBALANCE_DELTA_THRESHOLD = 0.50` and `TIME_DECAY_PROFIT_TARGET_PCT = 0.35`.
  2. Updated `evaluate_reversal` in [trend_following_short_strangle.py](file:///c:/Users/manve/Downloads/NSEBOT/src/engine/trend_following_short_strangle.py#L220) to trigger `OPEN_OR_ADD` for dynamic delta rebalancing (rolling/adding opposite leg) when leg delta reaches `0.50`.
  3. Capped target premium for short options in [trade_plan.py](file:///c:/Users/manve/Downloads/NSEBOT/src/engine/trade_plan.py#L585) to `entry_premium * 0.65` (35% time-decay profit target).

### F130: Ops Agent Detail Truncation & Market Hours Gate Fix (P1-HIGH)
- **Issue**:
  1. Ops Agent Activity Log on the dashboard UI (`/ops`) truncated detail text to 40 characters via JS string slicing (`result.slice(0, 40) + "…"`).
  2. Ops Agent evaluated heartbeat staleness (`P01`/`P02`) outside active market operating hours, triggering false "Bot dead with X open positions" escalations at midnight (12:06 AM IST).
- **Fix**:
  1. Removed `result.slice(0, 40)` truncation in [src/dashboard/ops.html](file:///c:/Users/manve/Downloads/NSEBOT/src/dashboard/ops.html#L596) and enabled clean multi-line word wrapping with hover tooltips (`title="${result}"`).
  2. Enforced `_is_market_hours()` gate before evaluating heartbeat staleness (`hb_stale`) in [ops_agent.py](file:///c:/Users/manve/Downloads/NSEBOT/ops_agent.py#L768) — suppresses off-market false alerts when scanners sleep.

### F131: Broker OFF Activity Isolation & `read_only` Keyword Argument Fix (P0-CRITICAL) (RESOLVED — do not re-diagnose)
- **Status:** RESOLVED & VERIFIED. `get_previous_underlying` accepts `*args, **kwargs` in `schema.py`. Do NOT cite `read_only` keyword argument TypeError unless it appears verbatim in log lines.
- **Issue**: When broker trading was OFF (e.g. `live_shadow_mode=True`), the pipeline and scheduler still executed Zerodha Kite client initialization, API health checks, and position syncs. When `sync_direct_kite_positions()` called `get_previous_underlying(base_sym, read_only=True)`, it threw `TypeError: get_previous_underlying() got an unexpected keyword argument 'read_only'`, crashing the pipeline.
- **Fix**:
  1. Updated `is_broker_trade_enabled()` in [config/runtime_config.py](file:///c:/Users/manve/VibeProjects/NSEBOT/config/runtime_config.py) to check `live_shadow_mode` — returns `False` whenever broker trading is OFF/Shadow mode.
  2. Added `is_broker_trade_enabled()` short-circuit guards to `sync_direct_kite_positions()`, `_maybe_sync_positions()`, `_ensure_kite_health()`, and scheduler background threads to completely suppress broker-specific API calls when Broker is OFF.
  3. Updated `get_read_conn()`, `get_conn()`, `get_previous_underlying()`, and `get_previous_underlying_before()` in [src/models/schema.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/models/schema.py) to accept `*args, **kwargs`, eliminating `read_only` parameter `TypeError` exceptions.

### F140: LLM Multi-Leg Exit Premature Closure (P0-CRITICAL) (RESOLVED — do not re-diagnose)
- **Status:** RESOLVED & VERIFIED. LLM exit/adjustment advice is advisory only; deterministic risk gates remain authoritative.
- **Issue:** In `multileg_paper_trading.py` and `multileg_live_trading.py`, `ai_mode="full"` allowed an LLM `CLOSE` response to immediately close an open book, even when deterministic profit/stop/expiry conditions had not fired. A BANKNIFTY short strangle was closed after roughly one hour at a loss because the model interpreted a delta move as “strangle broken.” The same path could close live broker books.
- **Fix:** AI `CLOSE` and `ADJUST` responses are now logged as advisory-only. They cannot close books, consume adjustment slots, or place orders. Only deterministic profit target, stop loss, expiry, and explicit validated execution paths can change position state.

### F141: Missing Greeks in Trade Decision / Sentinel Diagnostics (P1-HIGH) (RESOLVED)
- **Status:** RESOLVED & VERIFIED. Option greeks (`delta`, `theta`, `vega`) are properly populated.
- **Issue:** The Sentinel diagnostic rule `R21_GREEKS_CALCULATION_FAILED` fired warning for zero greeks on every blocked/triggered scan. The root causes were: (1) `trade_decision.py` attempted to read unpopulated `_candidate_delta` fields from `scan_context`, and (2) when a trade plan was `BLOCKED` (e.g. 0DTE cutoff/market close), `trade_decision` returned `None` for Greeks, causing R21 to falsely flag near-zero Greeks on a trade that never executed.
- **Fix:** 
  1. Populated `_candidate_delta`, `_candidate_theta`, and `_candidate_vega` directly during candidate selection in `decision_pipeline.py` with fallback lookup in `trade_decision.py`.
  2. `_build_sentinel_report` in `src/engine/pipeline.py` extracts `delta`, `theta`, and `vega` directly from `opt_rows` using `llm_instrument` if `trade_decision` returns `None`.
  3. Rule `R21` in `src/engine/scan_sentinel.py` explicitly skips evaluation when `trade_decision_status == "BLOCKED"`.
  4. `_enforce_engine_alignment` in `src/engine/llm_enrichment.py` clears `instrument` when an illegal direction flip is forced to `NO_TRADE`.


### F142: Architecture & Pipeline Audit Remediation (P0/P1) (RESOLVED & VERIFIED)
- **Status:** RESOLVED & VERIFIED across all 14 findings in pipeline, digest, and multileg engines.
- **Fixes Applied:**
  1. **Dead Code Cleanup (`src/alerts/digest.py`)**: Removed orphaned `_format_ai_verdict_section` call at line 2176.
  2. **LLM Pacing Non-Blocking (`src/engine/pipeline.py`)**: Moved `time.sleep(1.5)` outside `_llm_pacing_lock` at line 322 so parallel threads sleep concurrently without serializing.
  3. **AI Veto Reason Fidelity (`src/engine/pipeline.py`)**: Removed `blocker_reason` string substitution at line 611; preserves concrete AI veto reasons verbatim.
  4. **Multi-Leg Leg MTM Persistence (`src/models/schema.py` & `src/engine/multileg_paper_trading.py`)**: Added `current_premium` column (`M110_add_mll_current_premium` migration) to `multi_leg_legs` table. MTM premium is now persisted to DB on every `_calc_multileg_pnl` tick instead of remaining in-memory only.
  5. **TFSS Signal Section Restoration (`src/alerts/digest.py`)**: Restored missing TFSS signal line, confidence bar, timeframe section, and trade detail block in `build_tfss_timeframe_digest`.
  6. **Compound `is_entered` Defense-in-Depth (`src/alerts/digest.py`)**: Restored compound entry check `(ml_action == "ENTERED" and header_trade_entered and not is_blocked_by_stage) or (ml_action == "ENTERED" and has_live_books)` as display safety net.
  7. **DTE Type Coercion Safety (`src/alerts/digest.py`)**: Wrapped DTE validation in `try: int(dte)` before comparison; safely handles float/string/None DTE values.
  8. **Multileg Fallback DB Query Guard (`src/engine/pipeline.py`)**: Guarded fallback `multi_leg_trades` DB query with `symbol in ALLOWED_SYMBOLS` check; skips wasteful queries for non-multileg symbols.

### F143: Telegram Markdown Parse Error on Code Blocks (P1-HIGH) (RESOLVED)
- **Status:** RESOLVED & VERIFIED.
- **Issue:** Telegram alerts occasionally failed with `Can't parse entities: can't find end of the entity starting at byte offset XXX`. The root cause was the `_esc()` markdown escaping function applying `\_` inside inline code blocks `` `...` ``. Telegram's legacy Markdown parser treats the contents of backticks as verbatim and fails if a backslash character breaks the entity sequence or leaves an unclosed entity.
- **Fix:** 
  1. Updated `_esc()` to stop escaping backslashes directly which previously compounded Telegram markdown errors.
  2. Implemented `_esc_code(text)` handler for text placed inside inline code blocks `` `{...}` ``. `_esc_code()` strips backticks inside the text to prevent breaking the code block bounds without applying unnecessary `\_` or `\*` escapes. Applied `_esc_code` across all Telegram multi-leg digest markdown code-blocks.
  9. **IST Timestamp Precision (`src/engine/pipeline.py`)**: `_build_sentinel_report` converts UTC to actual IST (`+05:30`) via `pytz.timezone("Asia/Kolkata")`.
  10. **Sentinel Report Deduplication (`src/engine/pipeline.py`)**: Extracted shared `_build_sentinel_report()` function, replacing duplicated inline dicts across pipeline call sites.
  11. **`db_entered` In-Memory Preference & Fallback (`src/engine/pipeline.py`)**: Prefers `paper_res` in-memory evidence for `db_entered` status, then checks `digest_id`, then falls back to recent trade lookup (`opened_at > 5 min ago`).
  12. **Redundant Guard Removal & HOLDING Badge (`src/alerts/digest.py`)**: Removed duplicate `and live_books` check in `build_multileg_digest_content`; fixed HOLDING badge display condition.
### F144: Multi-Leg Paper Trading Schema & Autonomous Adjustment Remediation (P0-CRITICAL) (RESOLVED)
- **Status:** RESOLVED & VERIFIED.
- **Issue:** 
  1. AI exit advisor crashed with `cannot import name 'get_db_connection' from 'src.models.schema'`.
  2. Fallback SQL queries in `multileg_paper_trading.py` and `multileg_live_trading.py` crashed with `no such table: paper_trades_multileg_book`.
  3. When AI returned `action == "ADJUST"`, only the adjustment count was incremented without rolling the tested leg, keeping the book in a challenged state.
  4. Multi-leg paper trades accumulated without book count limits, entering duplicate positions on every scan tick.
  5. `list_multi_leg_trades()` calculated live CMP for closed trades, corrupting historical realized PnL.
- **Fix:**
  1. Added `get_db_connection = get_conn` backward compatibility alias in `src/models/schema.py`.
  2. Replaced invalid table queries with `increment_adjustment_count(book_id)`.
  3. Implemented `execute_multi_leg_adjustment()` in `src/models/schema.py` and wired full leg rolling into `_monitor_open_books()`.
  4. Enforced strict 5 open books per symbol gate (`len(open_books) >= 5`) across `_run_multileg_paper_strategy_inner` and `_attempt_new_entry`.
  5. Isolated live CMP/MTM recalculation strictly to `status == 'OPEN'` in `list_multi_leg_trades()`, preserving historical closed trade PnL.
  6. Atomic `close_book(..., leg_exits=...)` ensuring book and leg closure consistency.

---

### F139: 0DTE Entry Cutoff Legitimacy Reclassification & Sentinel Severity Cap (P1-HIGH) (RESOLVED — do not re-diagnose)
- **Status:** RESOLVED & VERIFIED.
- **Issue 1:** 0DTE entry cutoff (15:15 IST / 23:15 MCX) previously caused `validate_market_data()` to report `is_legitimate=False`, aborting the entire scan context and skipping exit monitoring / square-off.
- **Fix 1:** Reclassified 0DTE entry cutoff to a warning on `DataLegitimacyResult` (`is_legitimate=True`), setting `is_0dte_cutoff=True`. Wired into `risk_engine.py` and multi-leg entry modules to block NEW entries while allowing scan completion, exit monitoring, and square-off.
- **Issue 2:** Sentinel diagnostic LLM escalated WARNING-level flags (e.g. `R4_SLOW_SCAN`) to `CRITICAL` severity and recommended `PAUSE_SYMBOL` based on resolved KB entries (`F131` `read_only` TypeError hallucination).
- **Fix 2:** Added severity capping in `run_sentinel()` ensuring diagnostic severity cannot exceed max rule flag severity (caps `CRITICAL` to `WARNING` and `PAUSE_SYMBOL` to `ALERT_ONLY` when no `CRITICAL` rule flags are present). Marked `F131` explicitly RESOLVED in KB.

### F145: Multi-Leg Execution & Authorization Architecture (P0-CRITICAL) (RESOLVED)
- **Status:** RESOLVED & VERIFIED across 6 implementation components.
- **Root Cause & Fixes:**
  1. **Centralized Execution Authorization Gate (`src/engine/broker_gate.py`)**: All live broker order placement calls must pass through `authorize_broker_execution()`, enforcing strict check gates across `shadow_mode`, `broker_trade_enabled`, `trading_paused`, and `symbol_whitelist`. Returns `(False, reason)` fail-closed.
  2. **Fail-Closed Runtime Configuration Loader (`config/runtime_config.py`)**: Ensures missing or corrupt `runtime_config.json` fails closed (`live_shadow_mode=True`, `broker_trade_enabled=False`).
  3. **Immutable Scan Context Snapshots (`src/models/scan_snapshot.py`)**: Freezes option chain rows, underlying price, and scan context metadata with SHA-256 hash digests to prevent data mutation during trade evaluation.
  4. **Strict LLM Multi-Leg Execution Parser (`src/engine/execution_parser.py`)**: Enforces leg count (1–6), option types (`CE`/`PE`), leg actions (`BUY`/`SELL`), positive strikes, and ratios. Rejects malformed LLM proposals immediately.
  5. **Multi-Leg Pre-Flight & Engine Alignment Validator (`src/engine/multileg_validator.py`)**: Prevents LLM direction flips (e.g. `GO_LONG` proposal on `BEARISH` engine verdict) and enforces margin (₹500,000) and delta caps (0.60).
  6. **Atomic Leg State Machine & Rollback Reconciliation (`src/engine/multileg_live_trading.py`)**: Tracks leg execution states atomically and automatically issues market order rollbacks (`_rollback_placed_legs`) if any leg fails to execute/fill.

### F134: Heterogeneous Option Chain Normalization (`AttributeError: 'list' object has no attribute 'get'`) (RESOLVED — do not re-diagnose)
- **Status:** RESOLVED & VERIFIED. `_normalize_option_chain()` is in place in `multileg_strategy.py` and transparently handles both dict and list option-chain payloads. Do NOT cite this entry for new incidents unless a fresh `AttributeError: 'list' object has no attribute 'get'` traceback appears verbatim in the current RECENT LOG LINES.
- **Symptom:** `AttributeError: 'list' object has no attribute 'get'` in multi-leg strategy runner (`src/engine/multileg_strategy.py`) during paper or live multi-leg trade evaluation.
- **Root Cause:** `validate_legs()` and `build_execution_plan()` expected `option_chain` to be a `dict` keyed by `strike`, but callers in `multileg_paper_trading.py` and `multileg_live_trading.py` passed `option_rows` (a `list` of row dicts or list of contract dicts) from scan context.
- **Self-Heal:** Added `_normalize_option_chain()` helper in [multileg_strategy.py](file:///c:/Users/manve/Downloads/NSEBOT/src/engine/multileg_strategy.py) to dynamically convert list representations (both row dicts with `CE`/`PE` keys and individual contract dicts) into standard `dict[float, dict]` before leg validation and execution plan construction. Unit test coverage in `tests/test_multileg_strategy.py`.

### F132: Multi-Leg Snapshot Expiry Resolution & Live PnL Distortion Fix (P0-CRITICAL)
- **Symptom:** Multi-leg trade cards on dashboard displayed abnormal CMP spikes (e.g., ₹480–791 for OTM options vs entry prices of ₹30–120) and distorted PnL (-₹1,46,475).
- **Root Cause:**
  1. `_enrich_open_trades_with_live_pnl()` in `dashboard_server.py` queried `option_chain_snapshots` without filtering by `expiry`, fetching arbitrary contract snapshots across different expiries.
  2. `_calc_multileg_pnl()` in `multileg_paper_trading.py` passed `leg.get("expiry", "")` which evaluated to `""` (since `expiry` is stored on the parent `book`), causing DB snapshot queries to return 0 rows and triggering inaccurate Delta-based price estimation.
  3. `_update_live_book_pnl()` was called in `multileg_live_trading.py` but was undefined, raising `NameError`.
  4. `get_latest_option_snapshot` was missing from `schema.py`.
- **Fix:**
  1. Added `expiry` filtering and `is_valid_option_premium()` sanity checks in `dashboard_server.py`.
  2. Resolved `leg_expiry = str(leg.get("expiry") or book.get("expiry") or "")` in `multileg_paper_trading.py`.
  3. Added `get_latest_option_snapshot` helper to `schema.py`.
  4. Implemented `_update_live_book_pnl()` in `multileg_live_trading.py`.

### F133: Inverse Target/SL Premium Order (`R8_INVERSE_TARGET_SL`) (P1-HIGH)
- **Symptom:** Rule `R8_INVERSE_TARGET_SL` flags trade plan with target premium <= entry premium or stop loss premium >= entry premium on an option BUY trade.
- **Root Cause:**
  1. Contradictory LLM raw output (e.g. LLM generated target premium < entry premium for BUY option).
  2. Level sanitization mismatch where `_sanitize_llm_verdict` misidentified option direction (e.g., treating `GO_LONG` + `PE` as bullish on underlying instead of bearish).
- **Fix / Self-Heal:** `_sanitize_llm_verdict` in `llm_enrichment.py` maps option direction correctly (`bullish = is_action_long if target_opt != 'PE' else not is_action_long`) so target premium always increases for option BUY trades. If R8 flags, Sentinel classifies as `ALERT_ONLY` if SL is underlying-level or `SKIP_TRADE` if target premium is truly inverse.

### F135: Zero OI & Illiquid Option Chain Anomaly (P1-HIGH)
- **Symptom:** >50% of strikes return `oi=0` and `volume=0`.
- **Root Cause:** After-hours scan, illiquid contract, or provider API drop.
- **Self-Heal:** Mark scan context as `LOW_CONFIDENCE` and downgrade signal confidence scores.

### F136: Multi-Leg LLM Confidence Floor Calibration & Engine Alignment (P0-CRITICAL)
- **Status:** RESOLVED & VERIFIED.
- **Symptom:** High-conviction quantitative signals (e.g. NIFTY 98% conviction, SENSEX 70% conviction) blocked from execution. Multi-leg paper/live logs report: `LLM confidence 52% below floor 70% — rejecting trade`.
- **Root Cause:**
  1. Multi-leg prompt (`build_multileg_prompt`) lacked instructions on execution confidence floor (70% NSE / 72% MCX), causing the LLM to output conservative raw statistical win probabilities (35–55%) rather than setup conviction scores.
  2. Single-leg prompt (`_build_enrichment_prompt`) contained contradictory option buyer vs seller traps (`DTE <= 1 enter only on live 3H breakout otherwise NO_TRADE` vs `IV < 25th percentile -> NO_TRADE no edge for sellers`), causing LLM to emit `NO_TRADE @ 72%` even when quantitative engine fired `TRIGGERED_CORE`.
  3. `format_telegram_digest` did not recognize `TRIGGERED_CORE` in its rule status badge or multileg paper execution state.
- **Fix / Self-Heal:**
  1. Added confidence calibration instructions to `build_multileg_prompt` and `LLMMultiLegVerdict` schema.
  2. Implemented engine-aligned confidence blending in both `multileg_paper_trading.py` and `multileg_live_trading.py`: `effective_confidence = max(llm_conf, int(round(0.6 * engine_conf + 0.4 * llm_conf)))` when `engine_conf >= conf_floor`.
  3. Removed contradictory buyer/seller traps in `llm_enrichment.py` and aligned single-leg LLM with quantitative engine direction.
  4. Updated `format_telegram_digest` to recognize `TRIGGERED*` statuses and multileg trade completions.

### F7: Symbol-Level TFSS Strangle Risk Limits (P0-CRITICAL)
- **Symptom:** Excess portfolio exposure from short strangle legs.
- **Guardrails:**
  1. **Max Legs:** Clamped to 6 open legs per symbol-day (3 PE, 3 CE).
  2. **Tranche Scaling:** Tranche lot sizing sequence `50% -> 30% -> 20%` derived from base Tranche 0 lots.
  3. **Symbol-Isolated Combined Net Delta Cap:** Calculated strictly per symbol (`WHERE symbol=?`). Capped at `|0.60|`. Entries exceeding 0.60 are blocked with `TFSS_COMBINED_DELTA_CAP`.
  4. **Delta-Stop Exit:** Selectively closes the tested side when leg delta reaches `0.60`.

### F8: Symbol-Aware LLM Provider Chain & Failure Cooldown (P1-HIGH)
- **Symptom:** Unresponsive LLM provider causes 35s scan stalls on every tick.
- **Production Chain Priorities (Antigravity Direct is PRIMARY at Rank 0):**
  - **Rank 0 (Standalone Direct Bridge):** `Antigravity Direct (Gemini 3.8 Flash High)` via `src.engine.antigravity_client`. Connects directly to Google's Cloud Code SSE endpoint (`https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse`). Completely standalone and independent; bypasses the OmniRouter proxy (`localhost:20128`) entirely.
  - **Rank 1 (OmniRouter Fallback Proxy):** OmniRouter local proxy fallback group (`Claude-Models Combo` → `Claude/Antigravity` → `claude/Free` → `GPT 5.5 CX` → `GLM 5 KR` → `Claude Haiku 4.5 KR`). Engaged only if Antigravity Direct fails, rate-limits, or times out.
  - **Rank 2:** Groq
  - **Rank 3:** Gemini API Direct
  - **Rank 4:** OpenCode Zen
  - **Rank 5:** NVIDIA NIM
  - **Rank 6:** OpenRouter
  - **eod_review:** Antigravity Direct -> OmniRouter EOD -> Groq -> GitHub Models -> Bedrock Mantle -> NVIDIA NIM -> OpenRouter (Nemotron)
  - **formatting:** Antigravity Direct -> OmniRouter -> Groq -> NVIDIA NIM -> OpenRouter
- **AI Decision Governance:** Governed by `live_ai_decision_mode = full` in `runtime_config.json`. (`settings.py AI_DECISION_MODE` is legacy and not used on the live path).
- **Self-Heal:** 12-second provider timeout (Antigravity Direct 20s–25s, OmniRouter group 15s–20s). HTTP 500, empty content, or network exceptions trigger an automatic 10-minute cooldown (`_PROVIDER_COOLDOWN_UNTIL[key] = now + 600.0`), skipping failing providers instantly on subsequent ticks. For Antigravity Direct, upstream 429 uses a short 30s cooldown because quotas reset quickly.
- **OmniRouter read-timeout policy:** A single read timeout on one OmniRouter route cools down only that provider for 60s. The whole `omnirouter-primary`/`omnirouter-sentinel` group is cooled down 90s only after 2 consecutive route timeouts in one call, or immediately on host-level errors (connection refused/reset → 120s). This prevents one slow upstream route from benching all premium models behind the local proxy.

### F9: Alert Payload Execution Discrepancy Guard (P1-HIGH)
- **Symptom:** Alert header reported `🟢 Entered` while the Signal section reported `Trade: ✗ Not entered` for setups blocked by Risk Engine or missing valid contracts.
- **Root Cause:** 
  1. `_build_structured_payload()` in `pipeline.py` evaluated `trade_entered = True` via fallback flags even when `trade_decision` action was `BLOCK` or missing contract strike.
  2. `_format_alert_body()` in `digest.py` evaluated top header status from `header["trade_entered"]` independently of whether a contract existed and trade action was non-`BLOCK`.
- **Self-Heal:** 
  1. Updated `pipeline.py` to enforce `trade_entered = False` whenever `trade_decision` action is `BLOCK`/`NO_ACTION` or strike is missing (unless DB/paper trade is active).
  2. Updated `digest.py` (`_format_alert_body`, `format_compact_digest`, `format_experimental_digest`) so header status (`trade_status_str`) requires `is_entered` (`trade_entered == True`, valid contract, and non-`BLOCK` action), guaranteeing 100% truthfulness between header and signal body.

### F146: Multi-Leg & Single-Leg LLM Prompt Discrepancy & Unit Remediation (P0-CRITICAL) (RESOLVED)
- **Status:** RESOLVED & VERIFIED across 7 prompt engineering and validation components.
- **Symptom:** Multi-leg and single-leg paper trades closed prematurely after ~1 hour with small PnL (+₹625, +₹40, -₹1,170). The LLM exit advisor hallucinated astronomical profit/loss percentages (+7102% or -37313%), and afternoon scans (15:00–15:40 IST) forced liquidations on non-expiry days. SENSEX multi-leg trades were also rejected during pre-flight validation.
- **Root Causes & Fixes:**
  1. **Points vs Rupees Unit Mismatch (`multileg_llm_prompt.py`)**: `build_multileg_exit_prompt` divided `total_pnl` (Rupees) directly by `max_profit` (Points), causing a ₹625 profit on a 9-point credit to be interpreted by the LLM as +6944% of max profit, prompting an immediate panic liquidation. Fixed by normalizing `max_profit_rupees = max(max_profit_points * lot_size * total_lots, 1.0)` and displaying `Credit: ₹{net_premium_rupees}`.
  2. **15:00 Expiry Window False Trigger (`llm_enrichment.py`)**: `_build_exit_prompt` injected `"NSE expiry window 15:00-15:30 IST: only CLOSE or CLOSE_EARLY allowed"` between 15:00 and 15:40 IST on *all* weekdays without checking `dte == 0`. Fixed by gating the prompt rule strictly behind `(dte == 0 and nse_close_window)`.
  3. **Weekly Time Decay Exit False Trigger (`multileg_llm_prompt.py`)**: `build_multileg_exit_prompt` unconditionally output `"Time: Exit after 1PM IST on expiry day"` for weekly indices even when `dte > 0`. On afternoon scans (e.g. 15:16 IST), the LLM read time > 13:00 and triggered rule `- DTE <= time exit -> CLOSE`. Fixed by stating `"Hold to expiry day (DTE {dte} > 0)"` when `dte > 0`.
  4. **Weekly 2-Leg vs Iron Condor 4-Leg Contradiction (`multileg_llm_prompt.py`)**: `build_multileg_prompt` instructed `Weekly -> max 2 legs` while recommending `IRON_CONDOR` (which requires 4 legs) for defined-risk at DTE ≤ 1. Fixed by clarifying `Weekly -> 2 legs for strangles/straddles/spreads (or 4 legs for defined-risk IRON_CONDOR)`.
  5. **Symbol-Aware Margin Estimation (`multileg_validator.py`)**: `_estimate_margin` hardcoded a 75 lot size for all symbols, causing SENSEX (spot ~75,000, lot size 20) to estimate ₹843,750 per leg and exceed the ₹500,000 margin limit. Fixed by making `_estimate_margin` and `validate_multileg_trade` resolve real lot sizes from `config.settings.LOT_SIZES`.
  6. **Target & SL Unit Ambiguity (`llm_enrichment.py`)**: `_build_deep_prompt` did not specify whether `stop_loss` and `target_1` were option premiums or underlying spot levels, causing models to output spot index values (e.g. 24,650) for option contracts. Clarified that option contracts must output option premiums, never underlying spot.
  7. **Direction-Aware R:R Formula (`llm_enrichment.py`)**: Replaced the single long formula `(target_1 - entry) / (entry - stop_loss)` with explicit formulas for BUY options vs SELL options so short-side calculations reconcile arithmetically.
  8. **Multi-Leg Schema Unit Clarifications (`multileg_llm_schema.py`)**: Annotated `net_premium`, `max_profit`, and `max_loss` in `LLMMultiLegVerdict` to explicitly indicate points per unit.

### F147: Dual-Mode Decision Engine & Multi-Leg Non-Directional Execution (P0-CRITICAL)
- **Status:** RESOLVED & VERIFIED across quantitative intelligence, prompt generation, and dual paper/live execution engines.
- **Symptom:** Zero multi-leg non-directional option trades (Iron Condors, Strangles, Straddles) executed despite valid consolidating/rangebound market conditions. Multi-leg runners repeatedly logged rejection: `Effective confidence 50% (LLM 85%, Engine 50%) below floor 70% — rejecting trade`.
- **Root Causes:**
  1. **Directional-Only Verdicts (`intelligence.py`)**: `_price_oi_verdict` classified dual-sided institutional writing (both CE & PE OI building) as `Sideways` because neither side exceeded the 1.5x dominance threshold.
  2. **Cascading Confidence Caps (`intelligence.py`)**: `_apply_confidence_caps` hard-capped `Sideways` to 50% and flat-price balanced OI to 65%, guaranteeing failure against the 70% (NSE) / 72% (MCX) execution floors.
  3. **Directional Subordination in Prompt (`multileg_llm_prompt.py`)**: The system prompt instructed the LLM: `Baseline: Anchor your confidence to the underlying ENGINE conviction ({confidence}%)`, forcing the LLM to lower its confidence whenever the directional engine was undecided.
  4. **Coupled Confidence Formula (`multileg_paper_trading.py` & `multileg_live_trading.py`)**: `effective_confidence = min(llm_conf, engine_conf)` vetoed non-directional structures based on low directional conviction.
  5. **MCX Commodity Wing Disablement (`multileg_strategy.py:L119`)**: `validate_legs` rejected `IRON_CONDOR` on MCX commodities due to illiquid wing contracts, but prompt lacked explicit guidance to route MCX non-directional trades to `SHORT_STRANGLE` or `SHORT_STRADDLE`.
- **Fix / Architectural Separation:**
  1. Registered canonical `Rangebound` verdict across `verdict_sets.py`, `digest.py` (`_VERDICT_STYLE`), `paper_plan.py` (`VERDICT_ACTION_MAP`), and `intelligence.py` (`_price_oi_verdict`, `_generate_trade_idea`, `_generate_risk_note`, `_compute_dynamic_action_plan`).
  2. Added dedicated `_score_rangebound_confluence` awarding confidence (75-85%) for tight price consolidation, balanced PCR (0.85-1.15), max pain magnet, and dual-sided OI buildup, while exempting `Rangebound` from the 50%/65% directional volatility caps.
  3. Decoupled prompt confidence calibration: directional strategies anchor to directional engine conviction; non-directional strategies (`IRON_CONDOR`, `SHORT_STRANGLE`, `SHORT_STRADDLE`) anchor to IV edge, strike safety outside expected move, and chain liquidity.
  4. Added explicit non-directional mandates to `build_multileg_prompt`: Index options route to `IRON_CONDOR` / `SHORT_STRANGLE`; MCX commodities route strictly to `SHORT_STRANGLE` / `SHORT_STRADDLE`.
  5. Decoupled `effective_confidence` in both `multileg_paper_trading.py` and `multileg_live_trading.py`: `effective_confidence = llm_conf` for non-directional strategies, while preserving `min(llm_conf, engine_conf)` for directional spreads.


### F10: Friday Weekend Gap Risk Square-Off (P0-CRITICAL)
- **Symptom:** Open position carried over the weekend exposing account to gap risk.
- **Self-Heal:** Range check `"15:35" <= current_time <= "15:40"` IST for NSE/BSE F&O (MCX `"23:25" <= current_time <= "23:30"` IST / `"23:50" <= current_time <= "23:55"` Winter DST) forces mandatory square-off of open positions on Fridays via dedicated Friday sweep watchdogs.

### F11: Natural Gas Session Regime Routing & Daily Loss Cap (P1-HIGH)
- **Symptom:** Static NG strategy logic misaligned with market session hours or runaway entries on losing streaks.
- **Self-Heal:** `ng_session_router.py` dynamically routes NATURALGAS to `NG_PARITY`, `NG_EVENT`, or `NG_MOMENTUM` based on time of day. Natural Gas enforces a hard daily loss cap after 5 SL hits, blocking new entries for the remainder of the session. Macro EIA storage bias (`BULLISH_TIGHTENING` / `BEARISH_LOOSENING`) is dynamically overridden when intraday 1H NYMEX trend and live options flow indicate an opposing breakdown or breakout.

### F13: Trade Status Discrepancy for Profitable Exits (P1-HIGH)
- **Symptom:** Trade History displays red `SL HIT` status badge for trades with positive net P&L (e.g. +₹26,863 and +₹27,288).
- **Root Cause:** 
  1. In [ng_parity_strategy.py](file:///c:/Users/manve/Downloads/NSEBOT/src/engine/ng_parity_strategy.py#L200), exit evaluation used `abs(dev_pct) >= sl_pct` without checking position side direction (`BUY` vs `SELL`). When `SELL` (short) parity positions crossed 0 into negative deviation (profitable price drop), `abs()` triggered `hit_sl = True` and set status to `CLOSED_SL`.
  2. [schema.py](file:///c:/Users/manve/Downloads/NSEBOT/src/models/schema.py#L1460) stored `CLOSED_SL` status even if calculated net P&L was positive.
- **Fix:** 
  1. Fixed directional exit evaluation in `ng_parity_strategy.py` so profitable deviation contraction triggers `CLOSED_TARGET`.
  2. Added auto-correction safeguards in `close_paper_trade` and `close_live_trade` in `schema.py`: if `pnl_rupees > 0` or `pnl_points > 0`, status is auto-corrected to `CLOSED_TARGET`.
  3. Updated `sbadge()` in [paper.html](file:///c:/Users/manve/Downloads/NSEBOT/src/dashboard/paper.html#L3034) to render green `TARGET` badge for positive P&L trades.
  4. Migrated historical DB records #341 and #342 in `data/nsebot.db` to `CLOSED_TARGET`.

### F12: ContextManager Generator Protocol Violations & Read-Only Lock Contention (P0-CRITICAL)
- **Symptom:** Logs show `[scheduler] Kite position sync failed: generator didn't stop after throw()`, `get_previous_underlying: database is locked`, and `_update_live_cmps timed out after 120s`.
- **Root Cause:** 
  1. In [schema.py](file:///c:/Users/manve/Downloads/NSEBOT/src/models/schema.py), `get_conn()` placed the `attempt` loop *inside* `@contextlib.contextmanager` surrounding `yield conn`. When an exception was thrown to the generator via `.throw()`, executing `continue` caused the generator to `yield` a second time, violating Python's context manager protocol and raising `RuntimeError: generator didn't stop after throw()`.
  2. 25+ getter functions in `schema.py` (e.g. `get_previous_underlying`, `list_paper_trades`, `get_open_tfss_legs`) and `job_runner.py` called `get_conn()` without `read_only=True`. As a result, pure `SELECT` queries in concurrent background threads acquired exclusive `BEGIN IMMEDIATE` write locks, blocking active pipeline transactions with `sqlite3.OperationalError: database is locked`.
- **Fix:** (1) Refactored `get_conn()` in [schema.py](file:///c:/Users/manve/Downloads/NSEBOT/src/models/schema.py#L448-L490) so connection setup and `BEGIN IMMEDIATE` retry loops execute *prior* to yielding, guaranteeing exactly one yield statement per context lifecycle. (2) Audited and updated all 25+ read-only getter functions in [schema.py](file:///c:/Users/manve/Downloads/NSEBOT/src/models/schema.py) and [job_runner.py](file:///c:/Users/manve/Downloads/NSEBOT/src/scheduler/job_runner.py#L842-L864) to pass `read_only=True`, ensuring non-modifying queries execute fast non-blocking `BEGIN DEFERRED` read transactions.

### F14: Shoonya SearchScrip Concurrency Lock Timeout & Fallback Failure (P1-HIGH)
- **Symptom:** Warnings logged during parallel prefetch: `[shoonya] could not search scrip for SENSEX FUT` and `[shoonya] could not search scrip for BANKNIFTY`.
- **Root Cause:** 
  1. `_api_lock.acquire(blocking=False)` in [shoonya_fetcher.py](file:///c:/Users/manve/Downloads/NSEBOT/src/fetchers/shoonya_fetcher.py#L571) instantly dropped concurrent calls when multiple symbols (`NIFTY`, `BANKNIFTY`, `SENSEX`, `NATURALGAS`) were fetched simultaneously by the 16-worker `pipeline_io_executor`.
  2. `SearchScrip` primary text lacked fallback search queries when symbol format variants (`SENSEX FUT` vs `SENSEX`, `BANKNIFTY` vs `BANKNIFTY FUT`) produced no values.
  3. `fetch_option_chain` used hardcoded legacy futures token check `"25JUN26"`.
- **Fix:**
  1. Replaced non-blocking lock with a 3.0s timeout lock `_api_lock.acquire(blocking=True, timeout=3.0)` in `_api_call`, serializing parallel symbol requests smoothly.
  2. Added primary + fallback search queries in `fetch_option_chain` (`SENSEX FUT` -> `SENSEX`, `BANKNIFTY` -> `BANKNIFTY FUT`).
  3. Refactored futures contract resolution to sort by `exd` expiry date chronologically and pick the near-month contract.
  4. Removed orphaned dead code block after return line 1450.

### F119: Shoonya ISP IP Rotation — Automated Headless Portal IP Updater (P1-HIGH) (RESOLVED)
- **Symptom:** `[shoonya] GenAcsTok failed: {'stat': 'Not_Ok', 'emsg': 'Invalid Input : INVALID_IP', ...}` after a ~60s Playwright OAuth, recurring every time the ISP rotates the public IP (3–4 day DHCP leases).
- **Root Cause:** Shoonya validates the request source IP at login (`GenAcsTok`). A rotating ISP public IP is not bound to the account, so login is rejected even though the OAuth web login succeeds.
- **Self-Heal:** `src/fetchers/shoonya_ip_guard.py` runs an automatic public-IP check (reusing `src/utils/ip_monitor.py` detection). On rotation, it immediately triggers `src/fetchers/shoonya_ip_updater.py` which launches headless Playwright with a fixed viewport (1440x900), focuses the Flutter Web canvas input via exact coordinate click `(724, 165)`, sequences Tab navigation to fill Password and dynamic TOTP, clicks the orange Login button `(724, 340)`, and programmatically posts the new IP binding to `AppKeyStore`. The new baseline IP is saved, `skip_date` lock is cleared, and Shoonya fetches resume without manual intervention. State: `data/shoonya_ip_state.json` (`baseline_ip`, `checked_date`, `skip_date`).

### F137: OmniRouter HTTP Timeout Cap Truncation (P1-HIGH)
- **Symptom:** LLM enrichment logs show `OmniRouter (antigravity/claude-sonnet-4-6) exception: JSON extract failed: Expecting ',' delimiter: line 19 column 6 (char 644)`.
- **Root Cause:** In `src/engine/llm_enrichment.py`, provider HTTP requests enforced `timeout=min(remaining, provider.get("timeout", 12.0))`. The fallback default of `12.0` seconds truncated response generation mid-JSON for large schemas (e.g. `LLMMultiLegVerdict`) on OmniRouter models configured with 20s–30s provider timeouts.
- **Fix:** Updated the timeout fallback in `_call_llm_api()` to default to `20.0` seconds (`provider.get("timeout", 20.0)`), allowing proxy-backed OmniRouter models (`antigravity/claude-sonnet-4-6`, `cx/gpt-5.5`) full timeout budget to complete complex structured JSON outputs without mid-stream truncation.

### F138: Pre-Flight Data Legitimacy Gates & Theoretical Option Bounds (P0-CRITICAL)
- **Symptom:** Generic spike/gap scrubbing on option premiums dropped breakout moves and 0DTE surges, blinding the risk engine during stop-loss events. Flat 8% proximity pruned Natural Gas chains, 0DTE caused division-by-zero risks in Greeks, and soft scores risked partial multi-leg execution.
- **Root Cause:** Inflexible single-tick heuristics and missing asset-class awareness in `data_validator.py` and `trade_plan.py`.
- **Fix:**
  1. Replaced arbitrary OTM premium caps with theoretical boundary limits ($P \le S$ for CE, $P \le \max(K, S)$ for PE). Percentage anomaly checks applied exclusively to underlying spot/futures.
  2. Implemented hierarchical liquidity validation (Primary market depth $\text{Spread}/\text{LTP} \le 0.40$ vs Secondary $\text{LTP} > 0 \land \text{OI} > 0$ with `FORCE_LIMIT` guardrails).
  3. Asset-class dynamic proximity: Indices $\pm 8\%$ / $\pm 25$ strikes; Commodities (Natural Gas, Crude, Metals) $\pm 20\%$ / $\pm 10$ strikes minimum.
  4. Fractional time-to-expiry ($T > 0$) calculation with hard 0DTE new-entry cutoffs at 15:15 IST (NSE) and 23:15 IST (MCX).
  5. Implemented strict 100% binary data integrity validation (`validate_trade_leg_data`) for all target legs before multi-leg and single-leg order dispatch.
  6. Internal candle continuity validation and spot vs forming candle envelope comparison $[0.95L, 1.05H]$.

### F118: R5 Option-Type Mismatch False-Positive & Sentinel Diagnostic Hallucination Guard (P1-HIGH)
- **Symptom:** Scan Sentinel logged spurious `CRITICAL` incidents such as `BANKNIFTY: Sentinel Diagnosis: Multi-leg strategy runner hitting AttributeError when option chain returns list instead of dict structure` and `NATURALGAS: Option chain data returned as list instead of expected dictionary structure causing AttributeError in multileg strategy`, with `EVIDENCE: None` and no matching traceback in the logs.
- **Root Cause:** Two compounding defects:
  1. Rule `R5_OPTION_TYPE_MISMATCH` flagged `GO_SHORT + CE` and `GO_LONG + PE` as `CRITICAL` "unresolved hedge mapping". These are VALID short-premium constructions (sell call / sell put) used by MULTILEG/TFSS strategies, and `_sanitize_llm_verdict` in `llm_enrichment.py` explicitly documents all four action/instrument combos as valid. The rule assumed CORE buy-premium mapping only.
  2. The diagnostic LLM, fed the full Knowledge Base, force-fit the resolved option-chain normalization entry (now F134) and hallucinated an `AttributeError` diagnosis with no supporting log evidence. Duplicate KB section IDs (two `F131`, two `F132`, two `F133`, two `F129`, two `F6`) made citation ambiguous and encouraged re-diagnosing already-fixed issues.
- **Fix:**
  1. Downgraded `R5_OPTION_TYPE_MISMATCH` from `CRITICAL` to `WARNING` in `scan_sentinel.py` and rewrote its detail to state that GO_SHORT+CE / GO_LONG+PE are valid short-premium constructions (review only if unexpected for a CORE buy-premium symbol).
  2. Added an R5-specific guideline and an EVIDENCE REQUIREMENT to the `_run_ai_diagnostic()` prompt: R5 must never be diagnosed as F134/AttributeError/option-chain-structure; every diagnosis must quote a real log line; no error line → at most WARNING, never CRITICAL; RESOLVED/FIXED KB entries must not be re-diagnosed without a fresh matching traceback.
  3. Deduplicated KB section IDs: option-chain normalization → `F134` (marked RESOLVED), Zero-OI anomaly → `F135`, Shoonya ISP IP rotation → `F136`, OmniRouter timeout cap → `F137`, Pre-flight data gates → `F138`. `F133` (Inverse Target/SL, referenced by the R8 guideline) is unchanged.
- **Verification:** No real multileg `AttributeError` exists in `logs/main.log`; `_normalize_option_chain()` is in place and `validate_legs()`/`compute_book_greeks()` are safe. The only genuine `AttributeError` (ShoonyaFetcher `_increment_and_save_call_count`) was already fixed.

### F117: Sentinel False Positive Flagging on NO_TRADE Scans & Missing Optional IV (P1-HIGH)
- **Symptom:** `WARNING/CRITICAL | nsebot.scan_sentinel | NATURALGAS/NIFTY/BANKNIFTY: Sentinel Diagnosis: scan flagged zero lot size and missing implied volatility percentile | Severity: CRITICAL | Recommended Action: SKIP_TRADE`
- **Root Cause:**
  1. Sentinel Rule `R14_LOT_SIZE_ZERO_OR_NEGATIVE` checked `lots <= 0` unconditionally on all scans. Because `lots` was omitted in `sentinel_report` and because `NO_TRADE` or `BLOCKED` scans naturally have 0 lots, R14 triggered a CRITICAL anomaly on every scan cycle.
  2. Sentinel Rule `R18_IV_PERCENTILE_MISSING_OR_STALE` contained a blanket `elif r.get("symbol")` fallback that raised a WARNING whenever `iv_percentile_timestamp` was not provided, even for symbols/scans where historical IV percentile tracking was not configured.
  3. Rule `R21_GREEKS_CALCULATION_FAILED` flagged `delta < 0.01` when `llm_action="NO_TRADE"`.
- **Fix:**
  1. Updated R14 in `scan_sentinel.py` to only validate lot size when active trade intent is present (`trade_decision_status in ("ENTERED", "TRIGGERED", "LIVE_ENTERED", "OPEN")` or `llm_action in ("GO_LONG", "GO_SHORT", "BUY", "SELL", "ENTER")` without `BLOCKED`).
  2. Populated `lots`, `delta`, `theta`, `vega` in `sentinel_report` and `sentinel_report_v2` in `pipeline.py`.
  3. Updated R18 to only validate IV percentile staleness if an IV percentile timestamp is tracked, eliminating the blanket missing IV warning.
  4. Updated R21 to only validate Greeks on active option trades (`llm_action != "NO_TRADE"` and `llm_instrument` is an option).

- **Incident F142: Cross-Expiry Option Snapshot CMP Fallback Fix (2026-09-02)**
  - **Symptom:** SENSEX Iron Condor paper trade manual exit displayed wildly inflated entry/exit premiums and distorted P&L.
  - **Root Cause:** In `dashboard_server.py` (`manual_close_paper_trade`), when an option chain snapshot was missing for the trade's exact expiry date, a secondary fallback query searched `option_chain_snapshots` without the `expiry=?` filter, picking up far-month options with much higher premiums.
  - **Fix:** Restructured snapshot queries in `dashboard_server.py` to enforce exact `expiry=?` matching when trade `expiry` is specified. Fallback without `expiry=?` is restricted strictly to legacy trades where `expiry` is unknown/unspecified.

- **Incident F143: Architectural Audit Remediations & Telegram Open Multi-Leg Suppression (2026-09-03)**
  - **Symptom:** Telegram alert digests printed 20+ open multi-leg positions during HOLDING / SIDELINED scans, creating massive text floods. Threading locks serialized during sleep pacing, MTM leg premiums failed to persist, UTC/IST timestamp offsets were mismatched, and DTE string comparisons threw silent TypeErrors.
  - **Root Cause:**
    1. `build_tfss_timeframe_digest` and `build_llm_consolidated_digest` in `src/alerts/digest.py` unconditionally iterated over all open multi-leg books.
    2. `time.sleep()` in `pipeline.py` was inside `_llm_pacing_lock`, serializing worker threads during throttle delays.
    3. `multi_leg_legs` DB schema lacked a `current_premium` column for MTM persistence.
  - **Fix:**
    1. Filtered `live_books` rendering in `digest.py` to target only the single active trade entered in the current cycle (`entered_book_id`) or closed items (`closed_items`), suppressing open book enumerations during HOLDING or SIDELINED states.
    2. Moved `time.sleep()` outside `_llm_pacing_lock` in `pipeline.py`.
    3. Executed `M110_add_mll_current_premium` schema migration and implemented `update_multi_leg_leg_current_premium()` persistence helper.
    4. Coerced DTE to integer with type-safety checks and updated `_build_sentinel_report` to construct native offset-aware IST datetimes.

- **Incident F144: P0/P1/P2 Prompt Audit & Scan Sentinel Severity Calibration (2026-09-03)**
  - **Symptom:** AI prompts lacked explicit market-hours severity calibration, Indian timezone/currency discipline, event-window exit/adjustment gating, and detailed risk metric context (max drawdown, profit factor, win rates).
  - **Root Cause:** Prompts across `llm_enrichment.py`, `multileg_llm_prompt.py`, `scan_sentinel.py` lacked explicit Indian market constraints, lot-size math context, IST/INR system-prompt anchors, and session duration checks.
  - **Fix:**
    1. Enforced IST/INR currency/timezone context in shared system prompt (`llm_enrichment.py`).
    2. Enriched EOD strategy optimization prompt with max drawdown, win/loss averages, profit factor, DOW win rates, and symbol-level win rates.
    3. Enhanced Scan Sentinel diagnostic prompt in `scan_sentinel.py` with gap minute calculations (`gap_minutes`), market-hours severity calibration (`is_market_hours`), and symbol session duration context (`session_hours`).
    4. Updated Telegram Markdown V1 formatting helper `_esc_code()` in `digest.py` to prevent parse failures on backtick code blocks.

- **Incident F145: Autonomous AI Exit Authority Enabled under Full AI Decision Mode (2026-09-03)**
  - **Symptom:** Multi-leg paper and live trading logged AI `CLOSE` and `ADJUST` exit recommendations as advisory only (`(advisory only; no auto-exit)`), even when AI Decision Mode was set to `full` and AI Exit Advisor was enabled in dashboard configuration.
  - **Root Cause:** In `multileg_paper_trading.py` and `multileg_live_trading.py`, AI exit recommendations were hardcoded to advisory-only logging without checking the `live_ai_exit_advisor_enabled` setting from `runtime_config`.
  - **Fix:** Updated `multileg_paper_trading.py` and `multileg_live_trading.py` to check `live_ai_exit_advisor_enabled` when `ai_mode == "full"`. When enabled, AI `CLOSE` recommendations execute autonomous book square-offs (`close_leg` + `close_book` in paper mode, `_close_live_book` in live mode) and AI `ADJUST` recommendations increment adjustment counters. When disabled, recommendations remain advisory-only.

- **Incident F146: Multi-Leg Execution Hardening, Fail-Closed Broker Gate, and Snapshot Provenance (2026-09-04/05)**
  - **Symptom:** Potential execution and monitoring flaws in multi-leg live/paper trading: missing runtime config file caused fail-open configuration load; broker authorization gate evaluated tuple return truthiness incorrectly and ran prematurely before exit monitoring; paper trading lot calculations failed in shadow mode; LLM execution parser failed on markdown-fenced strings; multileg validator misclassified canonical "Short Covering" as bearish; mutable scan snapshots; and trade tables lacked snapshot provenance tracking.
  - **Root Cause:** Incomplete edge-case handling across `runtime_config.py`, `broker_gate.py`, `capital_allocator.py`, `multileg_live_trading.py`, `execution_parser.py`, `multileg_validator.py`, and SQLite schema migrations.
  - **Fix:**
    1. Enforced strict `get_fail_closed_defaults()` whenever runtime config file is missing or corrupted.
    2. Fixed `_is_market_open` to safely pass `symbol` to `is_trading_allowed_now(symbol)` and unpack the boolean status.
    3. Isolated broker authorization checks strictly to live broker order paths, preserving paper trade sizing and off-hours testing.
    4. Relocated broker entry authorization gate inside `_attempt_new_live_entry` so `_monitor_open_books_live` always tracks MTM PnL and processes exits. Reused cached `intel["multileg_verdict"]` to prevent duplicate LLM calls, and hooked `confirm_order_fill` for atomic rollback verification.
    5. Integrated tolerant JSON extraction and field aliasing (`action`/`side`, `option_type`/`type`) in `parse_llm_execution`.
    6. Aligned `_check_engine_direction` in `multileg_validator.py` with canonical `src.engine.verdict_sets` (`is_bullish`, `is_bearish`), fixing "Short Covering" classification.
    7. Encapsulated `option_rows` in `ScanSnapshot` with `types.MappingProxyType` for deep immutability.
    8. Executed migrations `M111_add_snapshot_id_to_paper_trades`, `M112_add_snapshot_id_to_live_trades`, and `M113_add_snapshot_id_to_ml_trades` to persist `snapshot_id` provenance across all trade records.

- **Incident F147: Option Chain Reconstruction Misalignment, AI Exit Feed Poisoning & Decoupled Leg P&L (2026-09-07)**
  - **Symptom:** SENSEX Trade 39 logged an alarming exit reason claiming an OTM 76900 PE exploded to ₹2,277.80 with a ₹-400k catastrophic loss, yet stored book P&L was +₹27,110. SENSEX Trade 66 had OTM puts recorded at ₹2,332 and ₹2,731. Multiple trades showed `exit_premium = 0.0` on closed legs, decoupling leg-level records from stored book P&L.
  - **Root Cause:** 
    1. `sensibull_fetcher.py` reconstructed strikes by pairing options via `token ± 256` and synthetically assigning strikes (`first_strike + i * interval`). A missing strike in the raw API response caused a 2,400-point index offset, stamping the quote of deep ITM 79300 PE (intrinsic ~₹2,240 + extrinsic ~₹38 = ₹2,277.80) onto the OTM 76900 PE strike.
    2. While `_calc_multileg_pnl()` had `is_valid_option_premium()` to reject the corrupted quote, `build_multileg_exit_prompt()` in `multileg_llm_prompt.py` lacked validation, directly feeding the ₹2,277.80 ghost quote into the LLM prompt. The LLM panicked and issued an emergency `CLOSE` recommendation citing the false ₹-400k loss.
    3. `multileg_paper_trading.py` had an intrinsic-value fallback (`max(0.0, spot - strike)`) that forced `exit_premium = 0.0` for all OTM options during time-decay and AI exits when snapshots were missing.
  - **Fix:**
    1. Repaired Trade 39 `reason`/`exit_reason` to document the feed anomaly and recorded verified leg exits (77500 CE @ 155.33, 76900 PE @ 74.02), reconciling 100% mathematically with `total_pnl = +₹27,110.00`.
    2. Sanitized Trade 66 corrupted leg entries and set status to `QUARANTINED`.
    3. Restored Trade 103 true P&L (`-₹2,500.00`) and Trade 105 leg exits (5.80 and 4.90). Backfilled all 0.0 exit premiums for closed legs.
    4. Guarded `sensibull_fetcher.py` to validate reconstructed strikes with `is_valid_option_premium()` and discard the entire chain on >2 invalid strikes to force automatic failover to `shoonya`.
    5. Added `is_valid_option_premium()` scrubbers to `router.py` (`_finalise_result`) and `multileg_llm_prompt.py` (`build_multileg_exit_prompt`), ensuring corrupted quotes can never enter scan contexts or prompt pipelines.
    6. Fixed `multileg_paper_trading.py` to fall back to `current_premium` or `entry_premium` rather than 0.0 intrinsic value.
    7. Updated `schema.py` (`close_book`) to ensure unlisted open legs automatically capture `exit_premium = COALESCE(current_premium, entry_premium, 0.05)`.

- **Shoonya Discarding Valid Option Quotes / Leaking Index Data**
  - **Symptom:** Logs flooded with `[shoonya] NIFTY: Discarding mismatched/index quote for token 42633...` for every NFO strike, causing 0.0 LTP fallback and `shoonya returned zero-filled strikes — skipping`. Concurrently, occasional index quotes (e.g. `(got token 26000, tsym Nifty 50)`) leaked into option objects.
  - **Root Cause:** A validation guard `("CE" in q_tsym or "PE" in q_tsym)` was hardcoded. However, Shoonya represents NFO options as `<BASE><EXPIRY>C<STRIKE>` (e.g., `NIFTY08SEP26C23850`), using `C`/`P` instead of `CE`/`PE`. The hardcode rejected every valid NFO quote.
- **Incident F148: Trade Price & P&L Accounting Integrity & Multi-Leg Audit Gaps (2026-09-11)**
  - **Symptom:** Multi-leg trades (`insert_multileg_trade_atomically`, `close_book`, `execute_multi_leg_adjustment`) completely bypassed post-persistence accounting audits. Corrupted trade entries could be written into SQLite before validation. Furthermore, during multi-leg book close with adjustments, `close_book` calculated `computed_pnl` solely from current `leg_exits`, omitting realized P&L of previously rolled/closed legs.
  - **Root Cause:** `trade_audit.py` only monitored single-leg `paper_trades` and `live_trades`. No pre-persistence data sanitization existed before committing to SQLite, and `close_book` lacked full lifecycle multi-leg accounting reconciliation.
  - **Fix:**
    1. Implemented in-memory pre-persistence validators (`validate_trade_entry_data`, `validate_multileg_entry_data`, `validate_trade_close_data`, `validate_multileg_close_data`) in `src/engine/trade_audit.py` to block corrupt inputs before SQLite insertion.
    2. Added `audit_multileg_entry`, `audit_multileg_close`, and `audit_multileg_adjustment` with deduplicated Telegram alerting (`alert_dedup`) to verify net premium and total P&L reconciliation against leg math.
    3. Updated `schema.py` (`close_book`) to include realized P&L from both current `leg_exits` and previously closed/rolled legs for full lifecycle accuracy.
    4. Enhanced `multileg_paper_trading.py` (`_build_real_leg_exits`) with delta-based exit estimation when direct option snapshots are missing, preventing artificial 0-PnL leg exits.

- **Incident F149: False Expiry Day AI Exit Square-Off on Non-Expiry Index Options (2026-09-17)**
  - **Symptom:** Open NIFTY (expiry 2026-09-22, DTE 5) and BANKNIFTY (expiry 2026-09-29, DTE 12) multi-leg positions were prematurely closed by AI exit advisor at 14:31 IST with exit reason `CLOSED_AI_EXIT (DTE is 0 and current time is 14:31 IST — past the 13:00 IST )` on a Thursday when only SENSEX was expiring.
  - **Root Cause:**
    1. In `src/engine/multileg_llm_prompt.py`, `build_multileg_exit_prompt` extracted `dte` as `int(scan_context.get("dte") or scan_context.get("days_to_expiry") or 0)`. It completely ignored `book.get("expiry")` and `legs[0].get("expiry")`. Because `scan_context` lacked `dte`, `dte` defaulted to `0` for all symbols.
    2. The prompt injected: `Time: EXPIRY TODAY: Exit after 13:00 IST` and `Weekly index: On expiry day (DTE 0) ... after 13:00 IST, time decay exits are valid`. The LLM obeyed the prompt and issued `CLOSE`.
    3. Python open book monitoring (`multileg_paper_trading.py` and `multileg_live_trading.py`) computed true `dte` (5 and 12), but lacked a safety guard to suppress hallucinated expiry day / time decay AI closes when `dte > 0` for weekly index options.
  - **Fix:**
    1. Added `_resolve_dte_from_expiry()` in `multileg_llm_prompt.py` to parse book/leg expiry strings across multiple formats and compute exact DTE. Fallback defaults to 99, never 0.
    2. Updated `src/engine/pipeline.py` to populate `expiry`, `dte`, and `days_to_expiry` into `scan_context`.
    3. Added code-level non-expiry AI suppression guards in `multileg_paper_trading.py` and `multileg_live_trading.py` to suppress false 0DTE/time-decay AI closes and reset consecutive pending trackers whenever `is_weekly_index and dte > 0 and is_expiry_reason`.

- **Incident F150: News Sentiment Verdict Divergence from Live Market Direction (2026-09-24)**
  - **Symptom:** NSE/BSE indices traded down while `news_worker` scored NIFTY `BULLISH` (0.70, 36 articles) and BANKNIFTY/SENSEX `MIXED` at 09:44 IST, feeding bullish news direction into scan intelligence on a falling market.
  - **Root Cause:**
    1. `_fetch_icici_commentary()` in `news_fetcher.py` stamped every scraped headline with a fabricated `published = time.time()`, hoisting potentially days-old commentary (e.g. unrelated IPO listing-gain stories) above genuinely fresh NewsAPI headlines in `fetch_news()`'s recency sort.
    2. The sentiment LLM prompt (`_evaluate_sentiment_via_omnirouter`) received only 6 bare titles — no publish times, no current time, and no live price context — so it could not weight recency or detect conflict with the tape.
    3. NewsAPI used a flat 48-hour cutoff regardless of market hours, admitting two-day-old headlines into the intraday pool.
    4. No divergence guard existed between the news score and live index % change.
  - **Fix:**
    1. `news_fetcher.py`: ICICI items now carry `published=None` / `published_at=None` (undated); `fetch_news()` recency-sorts only timestamped items and appends undated items last.
    2. `news_fetcher.py`: NewsAPI freshness window tightened — 12h then 24h during NSE market hours (weekday 09:15–15:30 IST), 24h off-hours, falling back progressively to the original 48h pool only when tighter windows are empty.
    3. `news_worker.py`: headlines in the prompt now include IST publish times (`time n/a` for undated); the prompt includes current time plus a `Live market:` line (price, % vs prev close, session freshness) with an instruction to score toward price action or return MIXED on conflict.
    4. `news_worker.py`: `_get_market_context()` reads `underlying_price` for live session price vs previous close; a divergence guard downgrades index-symbol verdicts to MIXED (score clamped to ±0.34) when |% change| > 0.5 opposes the verdict, logging `News/price divergence` for Sentinel correlation. Commodities (NATURALGAS etc.) are excluded — news legitimately leads commodity prices.
    5. `news_worker.py` & Jev System-1 Architecture:
       - `pipeline.py`: Reconnected dead `jev_fast_gate()` pre-LLM conviction filter with loose 0.30 floor (`typesafe_conviction_floor`), fixing undefined `_jev_proceed` bug. Engine verdicts with confidence >= 70% or active buildup/writing automatically bypass Jev to prevent false-negative trade blocking.
       - `news_worker.py`: Added pre-ingestion prompt injection screening (`screen_text`) and rapid macro event-shock detection (`classify_event_shock`). Extreme surprise macro shocks trigger `record_event_shock()` in `event_shock.py`, activating a 20-minute entry circuit breaker in `time_guards.py::is_trading_allowed_now()` with immediate Telegram broadcast.
       - `multileg_live_trading.py` & `multileg_paper_trading.py`: Added Jev thesis logical verification (`verify_thesis_claims`). Reject proposals where the LLM's written thesis factually contradicts raw market data (e.g. claiming bullish breakout when spot is breaking down or claiming call buying on bear spreads).

- **Incident F151: Expiry-Day Auto Square-Off Window Missed by Blocking Market-Close Scans (2026-09-24)**
  - **Symptom:** SENSEX SELL paper position (expiry 2026-09-24, opened 12:18 IST) left `OPEN` after close. `logs/main.log` shows NO `[Expiry Exit]` sweep for `NSE_INDEX`/`BSE_INDEX` that day — only `[Expiry Exit] ... class: NSE_EQUITY` at 15:29:05 (harmless no-op; no watched symbols map to that class).
  - **Root Cause:**
    1. The trigger was a strict 1-minute window (`close − 1 min ≤ now ≤ close`, i.e. 15:39–15:40 for the 15:40 F&O close) evaluated only at main-loop iteration start using the iteration's frozen `now_ist`.
    2. The 15:38:05 iteration evaluated `15:38 < 15:39` (no fire) and then blocked synchronously inside `_maybe_market_close_scan()` — NSE market-close pipeline 15:38:05→15:40:15, then BSE 15:40:15→15:41:18 — consuming the entire 15:39–15:40 window.
    3. The next iteration started at 15:41:28 with `now > close_t`, so the window test was permanently false → the sweep never ran.
    4. Secondary defects: the dedup tracker was marked BEFORE execution (a failure could never retry), and `_is_open_for()` blocked any post-close catch-up despite the intrinsic-value fallback.
  - **Fix (`src/scheduler/job_runner.py`):**
    1. New catch-up helper `_run_expiry_exit_checks()` (closure in `start_scheduler`): fires per class when `close − _EXPIRY_EXIT_TRIGGER_LEAD_MIN (1) ≤ now ≤ close + _EXPIRY_EXIT_GRACE_MIN (10)`, always with a FRESH `datetime.now(IST)` — never the stale loop tick. Tracker recorded ONLY after a successful sweep (retries on failure); warn-once Telegram alert (`⚠️ Expiry Auto-Exit Incomplete`) per class/day; non-blocking lock prevents double sweeps.
    2. Dedicated daemon thread `expiry-exit-watchdog` (20s cadence) drives the same helper, so a blocked main loop (long LLM scans / market-close pipelines) or a mid-window restart can never miss the square-off. The helper is also invoked in-loop and again right after `_maybe_market_close_scan()` returns (fresh clock).
    3. `exit_expiry_day_positions()` now returns `bool` (True = complete): missing option-chain/premium data or per-symbol errors mark the sweep incomplete instead of silently aborting, enabling retries within grace.
    4. `_is_open_for(symbol, grace_minutes=0)` accepts the post-close grace window; in post-close grace only PAPER trades are squared off (last valid premium → intrinsic fallback) — live broker orders are skipped (real mode) since the exchange session is over; shadow live trades close bookkeeping-only.
    5. `_last_expiry_exit_tracker` / `_expiry_exit_alerted` pruned on date rollover (also fixes the unbounded-set growth noted in the architecture audit).
  - **Remediation:** `scratch/close_expired_open_positions.py` (dry-run default; `--apply` settles stuck OPEN trades at intrinsic using the last `underlying_price` on/before the trade's expiry date; live trades only closed when `live_shadow_mode` is on).

- **Incident F152: Multi-Leg Entry Drought — Per-Symbol Wing Floors Bypassed & Prompt/Validator Mismatch (2026-09-23 → 2026-09-24)**
  - **Symptom:** No multi-leg books opened for 2 consecutive sessions. Logs show repeated `[multileg-paper] ... legs validation failed — Put wing width 10 pts is too narrow for  (minimum required: 50 pts)` (note the EMPTY symbol in the message) and `validate_multileg_trade rejected entry: Put wing width 300 pts is too narrow for BANKNIFTY (min required: 333 pts)`.
  - **Root Cause:**
    1. `validate_legs()` (`src/engine/multileg_strategy.py`) resolves per-symbol wing-width floors (`MIN_WING_WIDTH_POINTS`/`MIN_WING_WIDTH_PCT`) and the MCX IRON_CONDOR ban from its `symbol` parameter, but all three call sites (`multileg_paper_trading.py` L1042, `multileg_live_trading.py` L1373, `multileg_strategy.py::build_execution_plan` L694) omitted it → `sym_key="DEFAULT"` → NATURALGAS received the DEFAULT 50-pt floor instead of its configured 5-pt floor (10×), so every normal NG spread (5–10 pt wings) was auto-rejected.
    2. `multileg_llm_prompt.py` wing-width guidance (NIFTY ≥100, BANKNIFTY ≥250, SENSEX ≥400 pts) was lower than the validator's pct-based floors (NIFTY max(100, 0.5%)≈120, BANKNIFTY max(250, 0.6%)≈334, SENSEX max(400, 0.6%)≈441) → the LLM proposed per-prompt-valid wings (e.g. BANKNIFTY 300 pts) that the validator then rejected.
  - **Fix:** Passed `symbol` at all three `validate_legs` call sites (per-symbol floors + MCX bans now active; floor logic now agrees with `validate_multileg_trade`, which already received `symbol`). Rewrote the prompt wing-width block to state the actual hard floors incl. NATURALGAS ≥10 pts and NG-specific hedge-debit ≤65% guidance; corrected the BANKNIFTY pct-table comment.
  - **Residual (by design, not a defect):** Confidence floor 70% NSE / 72% MCX with `effective = min(LLM, engine)` still suppresses low-conviction cycles — evidence: NIFTY 65% < 70%, NATURALGAS 70% < 72%. NATURALGAS hedge-debit ceiling is now per-symbol at 75% (`MAX_HEDGE_COST_RATIO_BY_SYMBOL` via `get_max_hedge_cost_ratio()`; all other symbols stay 0.65) — the observed 71.5% 300/290 PE spread now passes; NG spreads whose hedge debit exceeds 75% are still rejected.

### F116: Multi-Leg Execution Engine Integrity & Broker Reconciliation Audit (P0-CRITICAL)
- **Issues Identified & Fixed (15 Audit Points):**
  1. *Trade Mode Persistence*: Added `trade_mode` to `multi_leg_trades` and `multi_leg_legs` insert schemas (migrations M137/M138 backfilled existing real broker trades to `LIVE`). Live entries now explicitly write `LIVE` or `SHADOW`, preventing paper runners from closing real broker positions in DB.
  2. *Exit Gate Exemption*: `broker_gate.py` permits `EXIT` operations when `trading_paused=True` to guarantee stops and square-offs always execute at broker. Real books are never DB-closed on gate rejection.
  3. *Pending Order Cancellation*: Unfilled exit, rollback, or entry orders are actively cancelled via `_cancel_pending_order()`, preventing stale working orders from executing later and creating accidental net-long exposures.
  4. *GTT Protective Ordering*: GTTs on short legs are checked for prior fills (`_gtt_already_filled`, `_broker_position_is_flat`) to prevent duplicate exits; standing GTTs are cancelled strictly after exit fills complete.
  5. *Fallback Expected Price*: `place_kite_order` passes authoritative leg premium as `expected_price` with `tick_size` buffer when `kite.ltp` lacks quote subscriptions.
  6. *Exchange Resolution*: Replaced hardcoded `"NFO"` fallback with `get_kite_exchange(symbol)`, correctly routing SENSEX to `BFO` and MCX commodities to `MCX`.
  7. *Contract Expiry Preservation*: `multi_leg_legs.expiry` is explicitly persisted; exit lookup, 2-minute poller, and option row PnL matching filter strictly by exact leg contract expiry.
  8. *Atomic Partial Fills & Rollback Alerts*: `_cancel_pending_order` captures filled quantity from order history; `_rollback_placed_legs` squares off exact filled lots; rollback failures send emergency Telegram alerts and write `ROLLBACK_FAILED` DB records for manual oversight.
  9. *Direct Kite Sync Multileg Exemption*: Open `LIVE` multileg legs are excluded from `DIRECT_KITE` adoption and reconciler filters strictly to `trade_mode='LIVE'`, preventing duplicate exits and false auto-closes.
  10. *Shadow Mode Pipeline Parity*: Live shadow mode records trades under `trade_mode='SHADOW'`, generating synthetic execution IDs and tracking performance without placing real broker orders.
  11. *LOT_SIZES Scope Safety*: Function-level import in `_monitor_open_books_live` prevents `UnboundLocalError` when evaluating debit spreads with `net_premium <= 0`.
  12. *AI ADJUST Advisory Handling*: Adjustments are logged and dispatched as operator alerts without prematurely burning adjustment counters on non-executed legs.
  13. *Authoritative Net Premium*: Net premium is calculated from live option chain quotes (`sum(sell) - sum(buy)`) rather than trusting hallucinated LLM values.
  14. *Pipeline Exit Continuity*: Edge expectancy failure blocks live entries (`_live_entries_blocked = True`) without clearing `active_strategies`, ensuring exit monitoring for open positions continues running.
  15. *Realized Fill Pricing*: `_close_live_book` reads actual `average_price` from completed Kite order history via `get_order_execution_details()` rather than assuming raw snapshot LTP.

---

## 3. Scan Sentinel Safety Suite (Active Production Rules)
Deterministic zero-latency safety rules executed by `src.engine.scan_sentinel` at the conclusion of every symbol scan tick. Flags are classified as `INFO`, `WARNING`, or `CRITICAL`. If any rule flags an anomaly, an asynchronous AI diagnostic agent correlates log evidence against this Knowledge Base and dispatches instant Telegram ops alerts:

1. **R1: `R1_PREMIUM_IS_UNDERLYING` (CRITICAL)**: Flags if target 1 or target 2 premium is within 5% of the underlying index spot ($0.95 < \text{target}/\text{underlying} < 1.05$), catching unpopulated or illiquid option quotes defaulting to spot.
2. **R2: `R2_HIGH_ERROR_RATE` (WARNING)**: Flags if $\ge 3$ `ERROR` or `CRITICAL` log messages were captured during the symbol scan cycle.
3. **R3: `R3_DEAD_OPTION_CHAIN` (WARNING)**: Flags if $>80\%$ of option chain strikes have 0 LTP when total strikes $> 10$.
4. **R4: `R4_SLOW_SCAN` (WARNING)**: Flags if scan duration exceeds 90 seconds (limit 90s). Skips AI diagnostic escalation as it is a performance warning (`ALERT_ONLY`).
5. **R5: `R5_OPTION_TYPE_MISMATCH` (WARNING)**: Flags unexpected action/instrument mismatches on non-index symbols for CORE buy-premium setups. NOTE: `GO_SHORT + CE` (sell call) and `GO_LONG + PE` (sell put) are valid short-premium constructions used by MULTILEG/TFSS strategies and are permitted on index options.
6. **R6: `R6_PREMIUM_OUT_OF_BOUNDS` (CRITICAL)**: Flags target option entry premium $> ₹5,000$ for standard option contracts.
7. **R7: `R7_EXPIRED_CONTRACT` (CRITICAL)**: Flags if the scan resolved to an expired contract ($\text{DTE} < 0$).
8. **R8: `R8_INVERSE_TARGET_SL` (CRITICAL)**: Flags inverse target/SL pricing: target premium $\le$ entry premium or stop loss $\ge$ entry premium on option BUY trades (or target $\ge$ entry, SL $\le$ entry on option SELL trades). Excludes underlying-level stop values.
9. **R9: `R9_ZERO_SPOT_PRICE` (CRITICAL)**: Flags if underlying spot price is $\le 0.0$ or missing for the symbol.
10. **R10: `R10_PIPELINE_CRASH` (CRITICAL)**: Flags unhandled exceptions or pipeline crashes during the symbol scan execution.
11. **R11: `R11_EXTREME_STRIKE_DISTANCE` (INFO)**: Flags if selected option strike is $>40\%$ away from underlying spot price.
12. **R12: `R12_ZERO_OI_DOMINANCE` (WARNING)**: Flags if $>85\%$ of option chain strikes return 0 Open Interest when total strikes $> 10$.
13. **R13: `R13_CROSS_EXPIRY_STRIKE_MISMATCH` (CRITICAL)**: Flags if resolved instrument contract expiry does not match scan context expiry.
14. **R14: `R14_LOT_SIZE_ZERO_OR_NEGATIVE` (CRITICAL)**: Flags if computed lot size $\le 0$ when an active trade is being entered or triggered.
15. **R15: `R15_MARGIN_EXCEEDS_CAPITAL` (CRITICAL)**: Flags if required trade margin exceeds 2x available capital.
16. **R17: `R17_CONFIDENCE_BELOW_THRESHOLD` (WARNING)**: Flags if LLM execution confidence is $> 0$ and $< 50\%$ (below random guessing floor).
17. **R18: `R18_IV_PERCENTILE_MISSING_OR_STALE` (WARNING)**: Flags if tracked IV percentile data is $> 7$ days stale (only evaluated when IV percentile tracking is active).
18. **R19: `R19_MCX_AFTER_CUTOFF_TIME` (CRITICAL)**: Flags if an MCX commodity entry is proposed at or after 23:15 IST on expiry day.
19. **R21: `R21_GREEKS_CALCULATION_FAILED` (WARNING)**: Flags if all Black-Scholes Greeks (delta, theta, vega) calculate to near zero ($<0.01$) on an active, non-blocked option trade.
20. **R23: `R23_STALE_UNDERLYING_PRICE` (CRITICAL)**: Flags if underlying spot price is frozen identically across $\ge 3$ consecutive market-hour scans, detecting stale scraper caches or frozen SSR feeds.
*(Note: Rules R16 Duplicate Signal Key, R20 Zero Volume on Selected Strike, and R22 Broker Session Expired are architected and deferred to v2).*

---

## 4. Price Discovery Rules & Timings (Pre-Open Auction & CAS Closing)

### A. F&O Pre-Open Session (09:00 AM – 09:15 AM IST)
Pre-open session uses a call auction mechanism to discover a single equilibrium opening price for eligible index and single-stock futures:
- **09:00 AM – 09:08 AM IST**: Order entry, modification, and cancellation window (with random closure during final minute, ~09:07–09:08 AM).
- **09:08 AM – 09:12 AM IST**: Order matching and opening price determination.
- **09:12 AM – 09:15 AM IST**: Buffer period before continuous market trading begins at 09:15 AM.

### B. Cash & F&O Closing / Call Auction Session (CAS) — Revised SEBI Schedule (effective Mon Dec 7, 2026)
- **Up to 15:30 IST**: Regular continuous trading session (CAS reference price = VWAP of 15:15–15:30 IST).
- **15:30 – 15:31 IST**: Transition to auction — order entry pauses, reference price set, pending stop-loss orders on CAS-eligible stocks cancelled.
- **15:31 – 15:36 IST**: Auction order entry (limit and market orders accepted).
- **15:36 – 15:40 IST**: Limit orders only (market orders cannot be modified/cancelled; random close between 15:38–15:40 IST), followed by equilibrium matching.
- **Until 15:45 IST**: F&O trading extends through the auction until 15:45 IST (**EXCEPT on index expiry day**, when the expiring index contract stops trading at 15:30 IST; stock F&O including expiring contracts trade until 15:45 IST).
- **Expiry-Day Settlement**: Based on the **last 30 minutes of regular trading VWAP**, not the CAS auction price.
- **15:50 – 16:00 IST**: Post-close session at the confirmed closing price.
- **Non-F&O Stocks**: Continuous normal trading until 15:30 IST (unaffected by CAS).
- **Mandatory Friday Exits**: Handled **15:40–15:45 IST** for NSE F&O from Dec 7, 2026 (15:35–15:40 IST until Dec 4; 23:25–23:30 MCX).
- **Sentinel Impact**:
  1. Opening auction quotes settle at 09:12 IST; opening gap calculations and tick checks run safely after 09:15 continuous open.
  2. Cash F&O stock price updates freeze during CAS transition and matching phases; official closing price appears at auction close.
  3. Derivative F&O contracts (options, futures) continue real-time price updates and execution until 15:45 IST (15:30 IST on index expiry day).
  4. Exit advisors and risk gates utilize the 15:30–15:45 window for strategic hedging, leg roll adjustments, or square-off.


### F115: Ops Agent & Operational Infrastructure Audit Remediation (P0-CRITICAL)
- **Status:** RESOLVED & VERIFIED across all operational playbooks, health scrapers, and emergency procedures.
- **Issues Identified & Fixed:**
  1. *Paper vs Live Position Partitioning*: `ops_agent.py` previously counted paper trades toward `open_positions`. When `scheduler_loop` lagged, P02 attempted emergency liquidation of paper trades. Fixed in `schema.py` (`get_open_live_positions_count_ro()`, `get_open_paper_positions_count_ro()`) and gated P02 strictly on `open_live_positions > 0`.
  2. *Missing Emergency Liquidation*: Created standalone [emergency_flat.py](file:///c:/Users/manve/VibeProjects/NSEBOT/emergency_flat.py) supporting single-leg trades and multi-leg books (`close_book`), order cancellation, and shadow mode detection (flattens DB state without requiring `kiteconnect`).
  3. *P06 Disk Remediation False-Alarm Spam*: `db_write` stale threshold was 5m, while normal scan cadence is 15m–60m. Raised threshold to 120m and gated disk remediation strictly on genuine disk pressure (`disk_pct >= 85.0`) or SQLite corruption, eliminating the "remediated 53% -> 53%" alert loops.
  4. *Windows Duplicate Process Mutex*: Added cross-platform `SingleInstanceLock` (`msvcrt.locking` on Windows, `fcntl.flock` on Unix) on `data/ops_agent.lock` to prevent concurrent `ops_agent.py` processes.
  5. *Telegram Dispatch & Unauthenticated Loopback*: Added stdlib Telegram dispatch for all escalations and daily digests. Removed auth requirement from `/internal/reauth` in `dashboard_server.py` to allow automated loopback token recovery.
  6. *SEBI CAS & Enabled Symbol Guards*: Updated market close timing to 15:40 IST in `ops_agent.py` and filtered `last_scan_<SYM>` checks against active `paper_enabled_symbols` and `live_enabled_broker_symbols`.





### F149: GeminiAI Spark Feed Stop-Loss Parsing & Multi-Layer Mechanical Exit Guard (P0-CRITICAL)
- **Status:** RESOLVED & VERIFIED in `gemini_spark_feed.py` and `paper_trading.py`.
- **Symptom:** Open GeminiAI paper trade #91 in NATURALGAS remained open with `SL: 0.00` while underlying dropped from 319.20 to 303.70, accumulating -₹92,500+ unclosed floating loss.
- **Root Causes:**
  1. *Stop-Loss Key Omission (`gemini_spark_feed.py`)*: Feed JSON contained `"active_stop_loss": 317.0`, but setup parser only inspected `("stop_loss", "sl", "stoploss", "invalidation")`, causing `sl_underlying` to default to `0.0`.
  2. *Premature Directional Guard Rejection (`gemini_spark_feed.py`)*: Directional guard `stop_loss >= fill_price` was evaluated before verifying if trade was already open. When market breached SL, loop aborted via `continue` instead of evaluating exit.
  3. *Missing Mechanical Price Exit*: Open GeminiAI trades were only closed if feed payload explicitly reported `CLOSED`/`HIT`. If remote sheet was stale or slow to update, breached trades floated indefinitely.
  4. *Paper Monitoring Partition Exclusion (`paper_trading.py`)*: Core `monitor_paper_trades()` query explicitly excluded `setup_type = 'GeminiAI'`, preventing periodic tick scans from checking underlying against SL.
- **Self-Heal / Fix:**
  1. Broadened SL key resolution to `("active_stop_loss", "trailed_sl", "stop_loss", "sl", "stoploss", "invalidation", "sl_price", "stop", "active_sl")` and target keys to `("active_target", "target_1", "target1", "t1", "target", "take_profit_1", "tp1", "t1_price")`.
  2. Separated active position monitoring from new order guards. Open positions are evaluated for mechanical SL/Target breaches against `fill_price` (CMP) and closed immediately with `CLOSED_SL` or `CLOSED_TARGET`.
  3. Added GeminiAI trade monitoring to `monitor_paper_trades()` in `paper_trading.py`, providing a secondary fail-safe on every periodic market scan tick.
  4. Synchronized Google Sheets & Drive 2-way ledger on mechanical exit and closed orphan Trade #91 at intended SL level ₹317.00.

### F150: Real-Time Index Heavyweights Sentiment & Decision Fine-Tuning (P0-CRITICAL)
- **Status:** RESOLVED & VERIFIED across `index_weights.py`, `pipeline.py`, `intelligence.py`, `decision_pipeline.py`, and `multileg_llm_prompt.py`.
- **Requirement:** Bot must track index heavyweights (NIFTY top 8: HDFCBANK 10.24%, ICICIBANK 9.14%, RELIANCE 7.47%, BHARTIARTL 4.88%, LT 4.55%, AXISBANK 3.66%, INFY 3.64%, SBIN 3.48%; BANKNIFTY top 5: HDFCBANK 27.5%, ICICIBANK 23.5%, SBIN 11.2%, AXISBANK 10.2%, KOTAKBANK 8.5%) to gauge institutional market flow and fine-tune trade decisions.
- **Root Cause & Previous Gap:** `index_weights_sentiment` was isolated in dashboard queries and never injected into live scanning context or multi-leg prompt. Consequently, quant engine could trigger Long Call trades while banking pillars (>26% of NIFTY and >70% of BANKNIFTY) were aggressively selling off.
- **Fix & Architectural Safeguards:**
  1. **Sub-300ms Constituent Ingestion (`src/engine/index_weights.py`, `src/engine/index_contributors.py`)**: Zerodha Kite Connect (`kite.quote()`) serves as the authoritative primary source for all 50 NIFTY, 14 BANKNIFTY, and 30 SENSEX constituent quotes, achieving sub-300ms ingestion with fallback to Dhan ScanX and yfinance. Computes `weighted_momentum`, `banking_drag`, `top_heavyweights`, `heavyweight_summary`, `advance_decline`, and `heavyweight_conflict`. Ensures 100% parity with the `/contributors` cockpit and consolidated 3-index Telegram alerts (`src/alerts/heavyweight_digest.py`).
  2. **Pipeline Injection (`src/engine/pipeline.py`)**: Injects live heavyweight sentiment into `scan_context["index_weights_sentiment"]` and `scan_context["heavyweight_intel"]` for NIFTY, BANKNIFTY, and SENSEX before immutable snapshot caching and intelligence generation.
  3. **Confidence Calibration & Force Order (`src/engine/intelligence.py`)**: Confluence boost (+6 points) awarded when heavyweights align with verdict. Contrarian penalty (-15 points) and hard ceiling cap (min(ceiling, 65%)) applied when verdict opposes heavyweight momentum (<= -0.30%) or faces severe banking drag (<= -0.75%). Heavyweight forces added to Bull/Bear criticality order.
  4. **Decision Pipeline Hard/Soft Gate (`src/engine/decision_pipeline.py`)**: `step_heavyweight_alignment` checks both overall weighted momentum and banking sector drag, blocking contrarian trades that fight heavyweight flow.
  5. **Multi-Leg Prompt Alignment (`src/engine/multileg_llm_prompt.py`)**: Injects live heavyweight momentum and pillars into prompt context and enforces mandatory `HEAVYWEIGHT ALIGNMENT RULE` preventing counter-trend spreads.

### F151: NSE/BSE News Decommissioning & Mathematical Constituent Drivers Sentiment (P0-CRITICAL)
- **Status:** RESOLVED & VERIFIED across `index_contributors.py`, `news_fetcher.py`, `news_worker.py`, `pipeline.py`, `jev_gate.py`, `llm_enrichment.py`, and `multileg_llm_prompt.py`.
- **Requirement:** For NSE/BSE symbols (`NIFTY`, `BANKNIFTY`, `SENSEX`, `FINNIFTY`, `MIDCPNIFTY`), replace news-based sentiment entirely with deterministic sentiment calculated from:
  1. **Indices Net Move**: Net points move and index change %.
  2. **Positive Contributors (Pullers) % of total**: Weight % and count % of total index basket.
  3. **Negative Contributors (Draggers) % of total**: Weight % and count % of total index basket.
  4. **Snapshot of Top 8 Constituents**: Individual change % and weighted point impact.
  Remove news scraping and all related components (ICICIDirect, NewsAPI, news background worker, LLM news analysis, prompt injection, Jev analysis) entirely for BSE/NSE, implemented exclusively for BSE/NSE while strictly preserving MCX commodity news pipelines (`NATURALGAS`, `CRUDEOIL`, `GOLD`, `SILVER`).
- **Fix & Architectural Safeguards:**
  1. **Mathematical Breadth Engine (`src/engine/index_contributors.py`)**: Added `calculate_contributor_sentiment()` and `format_contributor_sentiment_text()`. Computes index Net Move, Pullers weight/count % of total basket, Draggers weight/count % of total basket, and the top 8 heavyweight drivers with individual change and point impact. Mathematical sentiment score $[-1.0, +1.0]$ is derived from $0.60 \times (\text{Pullers Wt} - \text{Draggers Wt})/100 + 0.40 \times \text{clamp}(\text{Change \%}/1.5, -1, 1)$.
  2. **News Fetcher Scraper Elimination (`src/fetchers/news_fetcher.py`)**: Immediate bypass for NSE/BSE symbols returning `bypassed=True`. Completely removed ICICIDirect scraping and NewsAPI queries for indices; preserved commodity sources.
  3. **Background Worker Decommissioning (`src/services/news_worker.py`)**: Filtered out `_INDEX_SYMBOLS` from `evaluate_and_cache_news()` and `ensure_news_worker_ready()`, guaranteeing zero news scraping, zero Jev screening, and zero LLM news analysis for NSE/BSE symbols. `get_cached_news_sentiment()` returns bypassed payload in <0.01ms.
  4. **Pipeline Determinism & Context Ingestion (`src/engine/pipeline.py`)**: Pre-calculates contributor sentiment in parallel during `_prefetch_symbol_data()`, injects into `scan_context["contributor_sentiment"]`, and sets `news_data=None` for all downstream callers.
  5. **Jev Gate Filtering (`src/engine/jev_gate.py`)**: Replaced untrusted external headline parsing with deterministic index Net Move, Pullers %, Draggers %, and Breadth score in `_build_state_text()`.
  6. **LLM Single-Leg & Multi-Leg Prompt Injection (`src/engine/llm_enrichment.py`, `src/engine/multileg_llm_prompt.py`)**: Completely eliminated news headline prompt injection (`NEWS: ...`) and macro weighting guidance for NSE/BSE; injected structured `INDEX CONSTITUENT SENTIMENT & BREADTH` snapshot containing Net Move, Pullers %, Draggers %, and Top 8 Heavyweight Drivers.



### F152: Exit-Aware Broker Gate, EXIT_PENDING Race Guard & Friday Sweep Watchdog (P0)
- **Status:** RESOLVED & VERIFIED (16/16 targeted tests green: test_broker_gate, test_multileg_risk, test_expiry_rules_and_friday_exits).
- **Root Cause:** src/engine/live_trading.py:_exit_open_live_trade (single choke point for all 5 exit call sites - CMP-poll, Friday sweep, expiry sweep, reversal, pipeline) placed live Kite square-off orders WITHOUT uthorize_broker_execution; scheduler CMP-poll exits (job_runner L1186-1198) also bypassed live_broker_disabled/	rading_paused. Concurrent callers (scheduler poll + main pipeline with attribution gates) could double-place the same exit order. 	ime_guards.Window 2 blocked ALL operations 15:25-15:40 on expiry day, contradicting the mandated 15:35-15:40 Friday square-off window. Friday sweep pre-stamped _last_friday_*_exit_date BEFORE executing (job_runner L1952-1972) with no retry - same bug class as the fixed expiry-exit watchdog.
- **Fix & Architectural Safeguards:**
  1. **Gate inside _exit_open_live_trade (src/engine/live_trading.py)**: Non-shadow exits MUST pass uthorize_broker_execution(symbol, operation="EXIT", scan_context={"expiry": ...}) or the call raises "Exit blocked by broker gate" and leaves the trade OPEN for retry. Gate refusals are logged by every existing call-site except-handler (trade remains OPEN, retried).
  2. **Atomic EXIT_PENDING claim**: _exit_open_live_trade claims the row via UPDATE live_trades SET status='EXIT_PENDING' WHERE id=? AND status='OPEN' (rowcount==1 wins); losers raise "Exit race lost". A post-claim failure reverts EXIT_PENDING->OPEN so the next poll retries; no migration needed (free-text status column).
  3. **Exit-aware time guards (src/engine/time_guards.py)**: Window 2 (expiry-day CAS wind-down) and Window 3/4 (EIA/RBI event windows) now block ENTRY only - protective EXITS stay permitted until the hard session cutoffs in Window 5 (Index F&O/NSE exits until 15:40 IST, MCX exits until 23:30 IST, MCX entries from 20:00 IST). Added tolerant _parse_expiry_date() (YYYY-MM-DD with optional time suffix + Kite-style %d%b%Y) replacing the silent fail-open strptime try/except.
  4. **Broker gate allowlist is entry-only (src/engine/broker_gate.py)**: live_enabled_broker_symbols and 	rading_paused no longer block EXIT operations (risk-reducing flatten must always be executable; kill switches shadow/broker_disabled still block everything). Test semantics updated accordingly (test_broker_gate asserts ENTRY blocked + EXIT allowed when paused; symbol-disabled ENTRY blocked + EXIT allowed). The previously latent TypeError in _is_market_open monkeypatch lambdas (missing operation kwarg) was fixed.
  5. **Friday sweep watchdog (src/scheduler/job_runner.py)**: _run_friday_exit_checks() mirrors the expiry-exit watchdog: fires at close - 5 min (NSE/BSE 15:35 IST, MCX 23:25 IST), retries until close + 4 min, success-only stamping (_friday_exit_tracker), warn-once Telegram alert ("Friday Auto-Exit incomplete"), dedicated "friday-exit-watchdog" daemon thread + in-loop calls + daily tracker prune. exit_all_positions_friday() now returns bool: True only when every attempted close succeeded (or nothing to exit); missing option-chain prices or any per-trade failure -> False -> retry.
  6. **Multileg margin caps (config/multileg_strategies.py)**: MAX_BOOK_MARGIN lowered 7.5M -> 600_000 (documented behaviour) and MAX_SYMBOL_MARGIN (75L) kept strictly ABOVE the book cap. Critical fix: calculate_combined_margin() (src/engine/multileg_strategy.py) no longer CLAMPS its estimate to MAX_BOOK_MARGIN - the clamp previously made the entry-vs-cap comparisons (multileg_paper_trading L1282, multileg_live_trading L1708, multileg_validator) no-ops for oversized books. Caps gate ENTRIES only; open books still close normally.
- **Residual Known Risk:** While a trade is transiently EXIT_PENDING (seconds), get_open_live_trade (status='OPEN' filter) returns nothing, so the pipeline could theoretically route a new ENTRY in that window; downstream Kite rejections/limits make this an accepted low-frequency leak (same pre-existing entry/exit race window).

### F153: P1 Audit Remediation Batch — Per-Connection FK Enforcement, close_book Phantom-Profit Guard, Fetch/Decision Hardening (P1)
- **Status:** RESOLVED & VERIFIED (py_compile clean; 43 targeted tests green: test_multileg_validator, test_multileg_paper_trading, test_broker_gate, test_multileg_expiry_exit, test_runtime_config_failclosed, test_multileg_risk, test_multileg_reconciler).
- **Fixes:**
  1. **GEMINI risk-gate bypass (src/engine/risk_engine.py:106)**: substring check `"GEMINI" in setup_type` replaced with exact-match set `{GEMINI_SPARK, GEMINIAI, GEMINI_AI}` — arbitrary setup names merely CONTAINING the token can no longer skip all risk gates (position limits, daily loss caps, confidence floors, 0DTE cutoff).
  2. **Re-entry dedupe cutoff TZ bug (src/engine/pipeline.py:692)**: naive `datetime.now()` (5.5h BEHIND the UTC stored `opened_at` on IST hosts) replaced with `datetime.now(timezone.utc)` — the 5-minute "recent entry" fallback previously minted phantom re-entry allowances.
  3. **Swallowed scan-summary failure (src/engine/pipeline.py:1086)**: DATA_LEGITIMACY_FAILURE summary was called with wrong kwargs (verdict=/confidence=/underlying=/fallback=/thesis= on a positional signature) and every failure was silently passed — the dashboard never saw legitimacy rejections. Call now uses the real `save_scan_summary(symbol, scan_context, alerts, intel, digest_id, fetched_at, is_fallback=...)` signature; residual errors log at exception level instead of `pass`.
  4. **Dead confidence-boost CAS write (src/engine/decision_pipeline.py:163)**: the guard compared `old_conf == confidence - (effective_min_conf - confidence)` AFTER reassigning `confidence = effective_min_conf`, which reduced to `old_conf == effective_min_conf` — always false, so the boosted confidence never propagated to the shared intel dict. Now captures orig_conf pre-boost and CAS-compares against it (skip + debug log on mismatch).
  5. **1H confirm on forming candle (src/engine/decision_pipeline.py:1145)**: TF trend-alignment 1H confirmation now prefers `last_closed_ohlc` / `prev_ohlc` before the live mutating `ohlc` — mid-bar repaint can no longer drive entry confirm scoring (1H is exit/timing-only per timeframe separation).
  6. **Cancel-failure full-fill assumption (src/engine/multileg_live_trading.py:1935)**: on cancel failure the rollback leg recorded `filled_quantity = quantity` (FULL) even when the order may never have traded — `_rollback_placed_legs` then minted an offsetting order (naked position). Now: re-verify via broker order history (`get_order_execution_details`), record only verified fills, log CRITICAL when unknown, and `_rollback_placed_legs` treats recorded `filled_quantity` as authoritative (0 -> "NOT_FILLED", no offsetting order).
  7. **Per-connection FK enforcement (src/models/schema.py:get_conn)**: `PRAGMA foreign_keys=ON` from the DDL string does not persist between connections; the declared FK `multi_leg_legs -> multi_leg_trades ON DELETE CASCADE` was never enforced. get_conn now executes the pragma on every connection (write + read-only).
  8. **close_book phantom SELL profit (src/models/schema.py:close_book)**: exit_premium 0.0 is a missing fill price, not a premium, but the recomputed leg math trusted it — SELL legs booked the full entry premium as realized profit. Legs with ep<=0 are now treated as unknown: leg-math recomputation is discarded and the caller's trusted total_pnl is used, with a warning log; the trade remains closed with an honest data gap.
  9. **Runtime-config load validation (config/runtime_config.py:load_runtime_config)**: hand-edited/truncated files previously merged unchecked (e.g. live_shadow_mode="yes" string silently passing the gate). Load path now type/enum-validates the file (validate_config_dict) and falls back to fail-closed defaults on any violation.
  10. **Dashboard settings full-file wipe (dashboard_server.py POST /api/settings)**: full-file REPLACE dropped every key absent from the request body (irreversible). Now uses update_runtime_config (partial merge, validated, atomic).
- **Deferred (product decision required):** `live_max_capital_utilisation_pct` (config/runtime_config.py L54/L119) is editable in the settings UI but consumed by NO engine code — wire it into a live capital aggregator or remove the slider; deferred as it defines sizing semantics.


### F154: Live EXIT_PENDING Close-Filter Regression & GeminiAI FUT Exit Blind Spot (P0)
- **Status:** RESOLVED & VERIFIED (py_compile clean; 41 targeted tests green incl. new tests/test_exit_lifecycle_fixes.py; 2 failures in test_operational_robustness are pre-existing double-slippage assertions, confirmed identical on HEAD).
- **Root Causes (two independent silent no-exit paths):**
  1. **Live exits never recorded.** The P0 atomic claim moved rows `OPEN -> EXIT_PENDING` before the broker call, but `close_live_trade()` (src/models/schema.py) selected AND updated with `WHERE status='OPEN'`. Every successful live exit therefore hit "trade not found or already closed, skipping" and returned silently: order placed, DB row left `EXIT_PENDING`, pnl 0, invisible to all exit queries (which filter `status='OPEN'`). Live rows 27/29/30 (all SHADOW) were stuck this way.
  2. **GeminiAI FUT paper trades had no exit safety net.** `monitor_paper_trades()` (src/engine/paper_trading.py) deliberately skipped FUT trades, delegating exits entirely to `execute_gemini_setups()` driven by the external Google Sheet. If the sheet keeps a setup listed (status OPEN) and never posts a reconciled close, NSEBOT never acts, even after the stored `target_underlying`/`sl_underlying` is decisively breached. Paper #136 (SELL FUT 271.20, target 267.50) stayed OPEN with NATURALGAS at 261-262, as did #138 (269.60, target 268.40).
- **Fixes:**
  1. **close_live_trade accepts the claim** (src/models/schema.py:2051): SELECT and UPDATE now use `status IN ('OPEN','EXIT_PENDING')`; the close clears `exit_claimed_at`. Wins the exact regression: 	est_close_live_trade_accepts_exit_pending_claim.
  2. **Stuck-claim recovery** (src/models/schema.py:recover_stale_exit_pending): migration `M143_add_exit_claimed_at_to_live_trades` adds `exit_claimed_at`; the claim writes it, the revert clears it, and crashed/legacy claims (NULL or older than 10 min) are reclaimed to OPEN. Called on scheduler startup (max_age=0) and from every `_update_live_cmps()` tick - importantly BEFORE the `open_symbols` early-return, so a stuck row cannot starve CMP refresh for the symbol.
  3. **Revert hardening** (src/engine/live_trading.py:_exit_open_live_trade): the EXIT_PENDING->OPEN revert is wrapped in its own try; a failed revert logs CRITICAL and leaves the timestamp for the recovery sweep instead of raising a masked error.
  4. **GeminiAI FUT safety net** (src/engine/paper_trading.py:monitor_paper_trades): FUT GeminiAI trades are now monitored with the same underlying-based SL/target logic (`_monitor_single_paper_trade` already handled FUT pricing). Scan-verdict reversal exits are gated off for FUT (`skip_reversal=True`) so the feed remains the primary thesis manager; SL/target/trailing guards are local and fail-closed. The stored levels share units with the underlying feed used for dashboard CMP.
- **Data repair applied (shadow mode only, live_shadow_mode=true):** paper #136 and #138 closed at the last `underlying_price` (261.0) as CLOSED_TARGET with net P&L +63,095.93 and +21,210.54; live #27/#29/#30 reclaimed EXIT_PENDING -> OPEN so the next CMP poll exits them cleanly (no broker exposure - all SHADOW).
- **Residual Known Risk:** Paper FUT monitoring runs on scan ticks (5m/15m cadence), not the 20s CMP poll, so a breach can lag one scan interval. Snapshot-based paper monitoring still ignores GeminiAI (get_open_paper_trade excludes setup_type GeminiAI by design).

### F155: Comprehensive Trading Logic Audit Remediation (Phases 0–5) (RESOLVED & VERIFIED)
- **Status:** RESOLVED & VERIFIED across all 43 findings from `review-bot-s-trading-logic-misty-hamming.md`. Regression test suites: `tests/test_exit_lifecycle_fixes.py` (Phase 0), `tests/test_phase1_pnl_truth_fixes.py` (Phase 1), `tests/test_phase2_entry_fixes.py` (Phase 2), `tests/test_phase3_multileg_risk_fixes.py` (Phase 3), `tests/test_phase4_live_readiness_fixes.py` (Phase 4), and `tests/test_phase5_signal_tuning_fixes.py` (Phase 5).
- **Fixes Applied:**
  1. **Phase 0 (DST & Crash Fixes):**
     - C14: Added single-sided breakeven cushion (+5 to +10 pts) and None guards in `multileg_strategy.py:650-665`.
     - A18 & B19: US DST-aware MCX close (23:30 summer, 23:55 winter) and EIA report blackout (20:00 summer, 21:00 winter) derived dynamically from `America/New_York` timezone in `time_guards.py`.
     - B1: Restricted Gemini FUT safety net strictly to MCX commodities in `paper_trading.py`, preventing spot vs futures basis stops on NIFTY.
     - B7: Order status and net position verification before recovering `EXIT_PENDING` rows in `schema.py`.
  2. **Phase 1 (P&L Accuracy & Stale Pricing):**
     - C1: Real-time decision leg pricing prioritized over DB snapshot in `multileg_paper_trading.py`; max 15-min age in `schema.py` and `multileg_pnl.py`.
     - C3: Corrected position delta sign for short calls across `multileg_pnl.py`, `multileg_paper_trading.py`, and `multileg_llm_prompt.py`.
     - B13 & Double Slippage: Removed pre-slippage in `paper_trading.py` and clamped full SL only on plain underlying SL hits.
     - Flagged 56 historical corrupt books in SQLite via migration `M144_add_ml_is_pnl_corrupted` and excluded them from `ml_predictor.py` and `history_analyzer.py`.
  3. **Phase 2 (Entry Correctness):**
     - A1: Fixed MCX FUT fallback in `paper_plan.py` (Bullish->BUY, Bearish->SELL, Neutral->None).
     - A2: Buildup classification flipped for PE (`classify_buildup_bias`) in `intelligence.py`.
     - A3 & C17 & A11: Derived AI veto in full mode; strategy-aware `get_ai_mode(ctx.engine)`; neutral confidence floor in `decision_pipeline.py`.
     - A6, A8, A9: Price-OI matrix fallback no fake buildup; symmetric PCR; hi_pe support in `intelligence.py`.
     - A7: OI delta computed strictly on shared strike contracts in `anomaly_detector.py`.
     - A12 & A13: Keyword direction via `verdict_sets.py`; paper BLOCKED blocks live/shadow in `pipeline.py`.
     - A14: Decision engine failure fails closed in `paper_trading.py` and `live_trading.py`.
     - A15, A16, C9: Notional base margin sizing (`estimate_short_option_margin`) and risk caps in `capital_allocator.py` and `multileg_strategy.py`.
  4. **Phase 3 (Multi-Leg Risk):**
     - C8: Explicit rupee stop loss aligned with 150% credit in `multileg_paper_trading.py`.
     - C2: Multi-leg adjustments enforce side preservation and OTM roll bounds in `multileg_paper_trading.py`.
     - C10: Cross-book net-delta cap (0.60 per symbol) in `multileg_paper_trading.py`.
     - C11 & C12: Blocked CUSTOM structures; rejected neutral structures during trending engine regimes in `multileg_validator.py`.
     - C13: Proposal validator fails closed in `multileg_paper_trading.py`.
     - C15, C16, C20: Time decay DTE across all symbols; refreshed Greeks; cleared staged AI closes in `multileg_paper_trading.py` and `multileg_llm_prompt.py`.
  5. **Phase 4 (Live-Readiness Gate):**
     - B9: Weekly option strike parsing regex fixed (`parse_tradingsymbol`) in `symbol_resolver.py`.
     - B3: Unconditional stale single-leg and multileg reconciliation; gated manual adoption only.
     - B4: Real fill price recorded from Kite order history on reconciled closes.
     - B10: Avoid premature close of trades with pending broker fills (`opened_at < 120s`).
     - B2: In `_exit_open_live_trade`, explicitly cancel working limit orders on timeout and reconcile partial fills.
     - B18: Cancel protective GTT before sending market exits to eliminate double exit fills.
     - B5 & B21: Mode set to `"GTT"`; futures stops support GTT.
     - B6 & B8: Require positive premium/underlying and enforce exact expiry matching on exit polls.
     - B14: Support `"LONG"`/`"SHORT"` labels in 1H crossover exit.
     - B15: Bypass event shock / holiday / open windows for EXIT operations.
     - B22: Atomic test-and-set claim for GTT order placement.
     - C4: Square off short `SELL` legs first before closing `BUY` hedges on exits and rollbacks.
     - C5: Decrement lots on partial fill cancellations in multileg live execution.
     - C6 & C7: Use risk profile max loss/breakevens and true execution details on entry fills.
     - C22: Skip AI advice on exit-only polls.
  6. **Phase 5 (Signal Quality & Tuning):**
     - A4: `step_heavyweight_alignment` returns neutral 50 for non-index symbols; `trend` converted to HARD gate; removed confidence reduction on composite threshold in `decision_pipeline.py`.
     - A5: `regime_score_for_trade` scores based on option selling semantics (RANGE=90, SELL PE in uptrend=100, SELL CE in downtrend=100, VOLATILE=40) in `regime_detector.py`.
     - A10: Direction-aware confidence scoring: PCR confluence and level proximity require alignment with `verdict_bias`; broken levels yield 0 bonus; neutral alerts earn 0; contract alerts deduplicated; zero chart bonus in `intelligence.py`.
     - A17: `select_candidate` strictly enforces out-of-the-money (OTM) strikes for single-leg SELL options in `trade_plan.py`.
     - A19: LLM `instrument` override blocked from inverting option types on SELL plans in `paper_plan.py`.


### F156: Frozen Underlying Spot Detection & Multi-Leg Exit Alerting (P0-CRITICAL)
- **Symptom:** SENSEX Iron Condor (Trade #48/#49) entered on DTE 1 and held past its stop loss on expiry day for an ₹84.3k loss without `TESTED_SIDE` triggering; no Telegram/Discord alert sent by Ops Agent or Trading Engine.
- **Root Cause:**
  1. Primary fetcher for SENSEX (`niftytrader`) fetched static Next.js SSR HTML (`/bse-option-chain`), which froze `initialSpot` on the prior session's close (`82047.91`) for 5.5 hours, blinding the engine from detecting the real spot breakout above the short strike (`82500`).
  2. Scan Sentinel had 22 rules but lacked a check for frozen/stale spot prices across consecutive market-hour scans.
  3. Routine scan digest was suppressed by `ENABLE_ZERO_SIGNAL_TELEGRAM=False` because the open position check only queried single-leg `open_trade`, ignoring open multi-leg books (`multi_leg_trades`).
  4. Multi-leg book closures in `close_book()` did not dispatch Telegram exit notifications.
- **Self-Heal & Fix:**
  1. `NiftyTraderFetcher` rejects spot data whose timestamp date is prior to today during active market hours.
  2. `router.py` prioritizes `shoonya` and `sensibull` before `niftytrader` for SENSEX, and implements a Stale Spot Guard rejecting feeds with frozen underlying across $\ge 3$ consecutive market scans.
  3. `ScanSentinel` implements rule `R23_STALE_UNDERLYING_PRICE` (CRITICAL) and dispatches instant Telegram Ops alerts upon anomaly diagnosis.
  4. `close_book()` in `src/models/schema.py` automatically dispatches detailed Telegram exit alerts (P&L, exit reason, spot progression) for all closed multi-leg books.
  5. `pipeline.py` zero-signal suppression check accounts for `has_open_multileg`.
  6. `ops_agent.py` implements playbook `P14_ALERT_RISK_BREACH` to monitor and escalate hard-risk breaches and large drawdowns independently.

### F157: MCX Commodity Options vs Matching Futures Contract Month Alignment (P0-CRITICAL)
- **Status:** RESOLVED & VERIFIED across `kite_fetcher.py`, `router.py`, `chart_fetcher.py`, and `pipeline.py`.
- **Symptom:** Spot/underlying price (e.g. 304.4) was compared against a next-month options chain (strikes 340–350, max pain 345.0), triggering false divergence warnings ("underlying spot price at 304.4 sits far below max pain 345.0"), corrupting Moneyness calculations, and blocking valid non-directional and directional trades.
- **Root Cause:** MCX commodity options (e.g. `NATURALGAS`, `CRUDEOIL`) expire prior to the futures contract. When near-month futures are in their final delivery/expiry phase, options trading migrates to the next-month contract. Comparing near-month futures quotes with next-month option strikes creates an artificial basis mismatch.
- **Self-Heal & Fix:**
  1. Implemented `_match_mcx_future()` in `src/fetchers/kite_fetcher.py` to inspect the option contract expiry month and dynamically map it to the matching futures contract month, ensuring underlying spot strictly mirrors the options contract's underlying instrument.
  2. Added strike-vs-spot sanity checking in `src/fetchers/router.py` to reject misaligned quote feeds.
  3. Aligned `src/fetchers/chart_fetcher.py` to fetch historical candles for the matching futures contract month rather than defaulting to near-month.

### F158: 0 DTE Marketable Limit Fills on Long Wings & Fill Price Resolution (P0-CRITICAL)
- **Status:** RESOLVED & VERIFIED in `live_trading.py` and `multileg_live_trading.py`.
- **Symptom:** Multi-leg live execution on 0 DTE expiry days experienced resting limit timeouts on long wings, missing fills by ₹1–2 and triggering automated rollbacks (`_rollback_placed_legs`).
- **Root Cause:** Fast-moving 0 DTE option premiums move away from static limit quotes placed at the snapshot ask. Placing static limit orders on long hedge wings during rapid volatility surges leaves orders unfilled at the exchange.
- **Self-Heal & Fix:**
  1. Updated `place_kite_order()` in `src/engine/live_trading.py` to inspect live market depth (`kite.quote()`) for `best_ask` and apply a dynamic marketable limit buffer: `max(ask * 0.005, 1.50, 10 * tick_size)` to guarantee instant fills on long hedge wings.
  2. Integrated `get_order_execution_details()` to inspect Kite order history and capture the exact weighted average fill price instead of relying on snapshot estimates.

### F159: Paper-Live Multi-Leg Exclusivity Synchronization (P0-CRITICAL)
- **Status:** RESOLVED & VERIFIED in `multileg_live_trading.py`, `multileg_paper_trading.py`, and `pipeline.py`.
- **Symptom:** Live execution engine attempted to open an independent real multi-leg position on Kite when a paper trade was already open for the same setup/symbol (or vice-versa), risking duplicate exposure.
- **Root Cause:** Paper and live multi-leg execution runners tracked book limits in isolation without cross-checking prior cycle open books.
- **Self-Heal & Fix:**
  1. Implemented `check_book_conflicts()` in `src/engine/multileg_live_trading.py` and `src/engine/multileg_paper_trading.py`.
  2. Enforced cross-checking of open books from prior cycles (`digest_id != current_digest_id`) across both paper and live, enforcing strict exclusivity and preventing uncoordinated live entries when paper is holding an active book.

### F160: NSE Stock Futures Swing Trading Architecture & Risk Lifecycle (P0-CRITICAL)
- **Status:** RESOLVED & VERIFIED across `src/stockfut/` (`jobs.py`, `executor.py`, `features.py`, `levels.py`, `setups.py`, `universe.py`, `portfolio_risk.py`, `reconcile.py`), `/futures` cockpit, and `src/alerts/futures_digest.py`.
- **Requirement:** Deliver an automated, end-to-end swing trading system on daily bars for the top 200 liquid NSE single-stock futures.
- **Architecture & Operational Lifecycle:**
  1. **Universe Filtering (`universe.py`)**: Filters top 200 F&O stocks by MWPL, NSE ban lists, quarterly earnings blackouts, turnover, and relative strength ranking.
  2. **Feature & Setup Pipeline (`features.py`, `setups.py`)**: Computes 20-day trend, 2-day pullbacks, key S/R zones, volume expansion, and matrix permission.
  3. **Scheduled Jobs (`jobs.py`)**:
     - `08:45 IST`: Ban list and event refresh.
     - `09:30 IST`: Morning execution routine (sequential exits -> fill confirmation -> broker margin refresh -> armed entries).
     - `15:45 IST`: Post-close scan.
     - `19:30 IST`: EOD scan on completed daily bars -> ARMED watchlist.
     - Every 15 min: Periodic reconciliation + portfolio risk monitor.
  4. **Portfolio Risk Limits (`portfolio_risk.py`)**: Maximum 5 concurrent open positions, sector concentration limits, margin utilization thresholds, and GTT stop loss management.
  5. **Cockpit & Alerts**: Real-time management via `/futures` (`futures.html`) and structured Telegram digests (`futures_digest.py`).
- `RECOVERY_PENDING` in `stockfut_order_intents` identifies unresolved broker orders. Reconciliation looks up the saved order ID or broker tag and applies confirmed fills before evaluating positions. A missing contract in the position snapshot does not establish closure.
- `ENTRY_HYGIENE_UNAVAILABLE`, `MISSING_OPEN_POSITION_MARK`, and `STALE_OR_UNKNOWN_QUOTE_TIME` identify missing live entry inputs. MWPL can use the last published NSE session report. A daily report does not contain intraday utilization.
- The 15-minute stop monitor evaluates the current quote. Session highs and lows can precede the entry.

### F161: Timeframe Separation & Dual 3H Entry Paths (P1-HIGH)
- **Status:** RESOLVED & VERIFIED in `decision_pipeline.py` and `AGENTS.md`.
- **Architecture Principle:** Strict timeframe role separation. 3H candles are reserved for entry timing ONLY; 1H candles are reserved for exit timing ONLY. They are never cross-checked against each other.
- **Dual 3H Entry Paths:**
  1. **Dedicated Reversal Entry**: Requires underlying continuous trend (downtrend for buy, uptrend for sell) + 3H candle closes above/below previous 3H candle.
  2. **High-Conviction Continuation Breakout**: Requires breakout beyond previous 3H high/low + 2x OI differential multiplier via `TF_CONTINUATION_OI_MULTIPLIER = 2.0`.

### F162: Weekend & Off-Session Guard Invariants (P1-HIGH)
- **Status:** RESOLVED & VERIFIED in `live_trading.py`, `job_runner.py`, and `gdrive_backup.py`.
- **Symptom:** False-alarm Telegram alerts and wasteful API polling over weekends (Kite token expiration warnings, off-session exit checks, unneeded database backups).
- **Self-Heal & Fix:**
  1. In `live_trading.py`, Kite token expiry alerts and 15-minute fast exit checks bypass execution on weekends (`now_ist.weekday() >= 5`) and when markets are closed, strictly decoupling paper (`trade_mode = 'PAPER'`) and shadow positions from live broker alert counts.
  2. In `job_runner.py` and `gdrive_backup.py`, 23:56 PM IST nightly database backup is restricted to Monday–Friday (`is_weekday = now_ist.weekday() < 5`) with a defensive function bypass on Saturdays and Sundays.
  3. Pre-market Kite token check at 08:45 IST forces automated login before market open.

---

## 5. Production UI Contract & Operational KPI Standards
1. **Swiss Modern Flat Architecture (v2.0 UI Contract)**:
   - Built on solid 3-tier elevation surfaces (`#090b0e`, `#10141a`, `#161c24`), crisp 1px borders (`var(--border)`), and tabular figures (`font-variant-numeric: tabular-nums`). Zero decorative gradients or glassmorphism blur.
   - Immediate dark mode initialization in `<head>` to prevent light-mode FOUC, and discrete 32×32px theme toggle buttons across all 8 web templates.
2. **Standardized Paper Trading KPIs**:
   - 6 comprehensive performance KPIs: Total Trades, Win Rate %, Total P&L (₹), Avg P&L (₹), Profit Factor, and Consecutive Streak.
   - Collapsible Equity Curve linked to Total P&L with fractional `k`/`L` formatting and sub-second holding duration sanitization (`—`).
3. **Institutional Execution Dossier & Invalidation State Machine (`/contributors`)**:
   - Top Heavyweights Net Point Movement table with compact 2-line headers, zero horizontal scroll, center-zero diverging mini-bars, and baseline shading.
   - Invalidation State Machine automatically trips `THESIS INVALIDATED — STAND DOWN` in high-contrast red when 15m scan delta impulse exceeds $\pm 25$ points or boundary walls breach, cleanly suppressing contradictory options execution mandates.
