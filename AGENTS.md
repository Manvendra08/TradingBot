# Agent Rules
- **ALWAYS use Skills and MCPs by default wherever applicable**
## Strict Graft Rule

- **ALWAYS use Graft wherever applicable**:
  - Symbol & Architecture Lookup: use `graft ask "<query>"`, `graft callers <symbol>`, or `graft skeleton <file>` for instant symbol, method, and architecture lookups instead of broad greps or reading whole files.
  - Large Codebase Exploration: run `graft build` if the AST index needs generating or refreshing ($0, local AST).
  - Blast Radius & Caller Verification: before editing or removing shared APIs, functions, or schemas, use `graft callers <symbol>` or `graft trace_calls <symbol>` to verify all downstream consumers.
  - Report Graft token savings and percentage at the end of turns (e.g. `🌱 graft saved ~N tokens (X%) this turn`).
  - Report Ponytail token savings (anti-bloat, minimal diffs, zero filler) at the end of turns (e.g. `✂️ ponytail saved ~M tokens (Y%) this turn`).

## Response Style

- Be concise. No filler.
- Do not restate the prompt unless ambiguity is risky.
- Prefer dense bullets, tables, or code over padded prose.
- Summarize resolved context instead of repeating history.

## Current repo shape

- Main app entry: `python main.py`
- One-shot scan: `python main.py --now`
- Dashboard server: `python dashboard_server.py` (FastAPI — serving on `http://localhost:8080`)
  - Main Cockpit & Option Chain: `http://localhost:8080/`
  - Paper Trading: `http://localhost:8080/paper`
  - Broker Console: `http://localhost:8080/broker`
  - Underlying Exposure & Greeks: Only renders symbols with multileg positions (≥2 open legs from `/api/live_trades` OR present in `/api/multi_leg_trades` with `trade_mode != PAPER`). Single-leg stock futures and commodity positions are excluded.
  - AI Insights & Decision Audit: `http://localhost:8080/ai`
  - Contributors & Heavyweights: `http://localhost:8080/contributors`
  - Market Summary Memorandum: `http://localhost:8080/report`
  - Settings & Strategy Cockpit: `http://localhost:8080/settings`
  - Ops Monitor & Sentinel: `http://localhost:8080/ops`
  - Stock Futures: `http://localhost:8080/futures`
  - EOD Market Intelligence: `http://localhost:8080/eod`
  - Long-Term Invest (MF + Quality-Momentum Stocks): `http://localhost:8080/invest`
- Active scan interval options: `5m`, `15m`, `30m`, `1H`, `3H`, `1D`
- Live option-chain output is limited to ATM +/- 10 strikes
- Dashboard "Recent Intelligence" section:
  - NATURALGAS: TradingView 24h news + direction scoring
  - NIFTY/BANKNIFTY: ScanX heatmap + combined direction (OI + 1H/3H sentiments)
  - Fallback 1H/3H sentiment generator from local underlying_price history
- Contributors & Top Heavyweights:
  - Consolidated 3-index Telegram alert per scan cycle (`/hw`, `/heavyweights`, `/contributors`) via [heavyweight_digest.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/alerts/heavyweight_digest.py)
  - Dedicated Contributors page: `http://localhost:8080/contributors`
  - **Top Heavyweights Net Point Movement Table:** Compact 2-line headers (`13:17 BASE`, `13:47 Δ`, etc.) with zero horizontal scroll (all 11 columns fit cleanly on 1920px); center-zero diverging mini-bars (red growing left, green growing right); visually shaded baseline column.
  - **Institutional Execution Dossier:** State machine automatically trips `THESIS INVALIDATED — STAND DOWN` in high-contrast red when 15m scan delta impulse exceeds ±25 pts or boundaries breach; surfaces tripped condition with exact root cause; parses LLM prop desk synthesis cleanly into status badges.
- Paper trading dashboard:
  - Bloomberg/TradingView-inspired professional UI with Swiss Modern Flat Architecture
  - 6 comprehensive KPIs: total trades, win rate, P&L, avg P&L, profit factor, streak
  - Collapsible Equity Curve (linked to Total P&L) initialized in collapsed mode with dynamic "view curve ▾" / "hide curve ▴" toggle, precision-aware dynamic Y-axis tick formatting (`maxTicksLimit: 6`, fractional `k`/`L`), and sub-second holding duration sanitization (`—`)
  - Symbol performance breakdown (win rate, avg P&L, total P&L per symbol)
  - Trade duration tracking (human-readable format)
  - Responsive design (desktop/tablet/mobile)
- Production Cloud Host (OCI):
  - Oracle Cloud Infrastructure Ubuntu instance (`<OCI_HOST>`, configured locally via SSH config / env — never commit host IPs)
  - Continuous execution managed via systemd: `nsebot.service` (scheduler & engine) and `nsebot-dashboard.service` (dashboard on port 8080)
  - Fast-forward remote deployment via `git pull origin dev` + `sudo systemctl restart nsebot.service nsebot-dashboard.service`
  - Automated weekend guards: Token expiry alerts and 23:56 PM IST database backups automatically silenced on Saturdays & Sundays. Paper and shadow trades decoupled from live broker alert counts.
- Keep docs aligned with the live FastAPI dashboard, not older Streamlit references
- News sources: ICICIDirect + NewsAPI for NIFTY/BANKNIFTY; TradingView for MCX (Way2Wealth removed)
- Multi-leg execution engine: [multileg_live_trading.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/multileg_live_trading.py) & [multileg_paper_trading.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/multileg_paper_trading.py) supporting Iron Condor, Strangles, Straddles, Spreads, and Jade Lizards
- **Pre-Flight Kite Basket Margin Check:** [multileg_live_trading.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/multileg_live_trading.py) resolves instruments and calls `kite.basket_order_margins()` with `consider_positions=True` before Leg 1; aborts with `BLOCKED_MARGIN` if required margin exceeds available free margin, preventing wasted BUY+SELL roundtrips.
- Centralized Fail-Closed Broker Gate: [broker_gate.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/broker_gate.py) gates all live Kite orders (shadow mode, broker disabled, trading paused, market hours) while decoupling paper lot sizing
- Fail-Closed Runtime Config: [runtime_config.py](file:///c:/Users/manve/VibeProjects/NSEBOT/config/runtime_config.py) provides safe fallback defaults and atomic file persistence
- Immutable Scan Snapshots: [scan_snapshot.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/models/scan_snapshot.py) with SHA-256 data hashing and `MappingProxyType` immutability; `snapshot_id` provenance tracked in `paper_trades`, `live_trades`, and `multi_leg_trades`
- Strict LLM Execution Parser & Validator: [execution_parser.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/execution_parser.py) and [multileg_validator.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/multileg_validator.py) enforce 1-6 legs, strike bounds, and alignment with canonical engine verdicts
- Sequential Leg Fills & Atomic Rollback: Live orders verify fills with `confirm_order_fill()`; on partial failure, `_rollback_placed_legs()` flattens open positions immediately

## Timeframe Role Separation (strict — do not cross-use)

- **3H candles**: entry timing ONLY — evaluates reversal entries strictly against an established opposite multi-bar trend (LONG only after an established downtrend + green 3H candle closing above previous 3H close; SHORT only after an established uptrend + red 3H candle closing below previous 3H close). Continuation breakouts without an opposite prior trend are blocked. Never used for general trend/signal generation.
- **1H candles**: exit timing ONLY — strategy-level exit trigger. Never used for entries, trend, or signal generation.
- 3H and 1H are **NOT** cross-checked against each other. They serve independent, non-overlapping functions.

## New Price Discovery Rules & Timings (SEBI/NSE Mandate)

All bot decision paths, time guards, and LLM reasoning engines MUST adhere strictly to these timings and rules:

### F&O Pre-Open Session (09:00 AM – 09:15 AM IST)
Pre-open session uses a call auction mechanism to discover a single equilibrium opening price for eligible index and single-stock futures:
- **09:00 AM – 09:08 AM IST**: Order entry, modification, and cancellation window (with random closure during the final minute, around 09:07–09:08 AM).
- **09:08 AM – 09:12 AM IST**: Order matching and opening price determination.
- **09:12 AM – 09:15 AM IST**: Buffer period before continuous market trading begins at 09:15 AM.

### Cash & F&O Closing / Call Auction Session (CAS) — Revised SEBI Schedule (Circular HO/47/11/11(3)2025-MRD-POD2/I/23843/2026)
- **Until Friday, Dec 4, 2026 (Current Timings):**
  - Regular cash trading for F&O-eligible stocks ends at **15:15 IST**; CAS runs **15:15–15:35 IST**; F&O contracts trade until **15:40 IST**; Friday exits handled **15:35–15:40 IST**.
- **From Monday, Dec 7, 2026 (Revised Timings):**
  - **Up to 15:30 IST**: Regular continuous trading session (CAS reference price = VWAP of 15:15–15:30 IST).
  - **15:30 – 15:31 IST**: Transition to auction — order entry pauses, reference price set, pending stop-loss orders on CAS-eligible stocks cancelled.
  - **15:31 – 15:36 IST**: Auction order entry (limit and market orders accepted).
  - **15:36 – 15:40 IST**: Limit orders only (market orders cannot be modified/cancelled; random close between 15:38–15:40 IST), followed by equilibrium matching.
  - **Until 15:45 IST**: F&O trading extends through the auction until **15:45 IST** (**EXCEPT on index expiry day**, when the **expiring index contract stops trading at 15:30 IST**; stock F&O including expiring contracts trade until 15:45 IST).
  - **Expiry-Day Settlement**: Based on the **last 30 minutes of regular trading VWAP**, not the CAS auction price.
  - **15:50 – 16:00 IST**: Post-close session at the confirmed closing price.
  - **Non-F&O Stocks**: Continuous normal trading until 15:30 IST (unaffected by CAS).
  - **Mandatory Friday Exits**: Handled **15:40–15:45 IST** for NSE F&O from Dec 7, 2026 (15:35–15:40 IST until Dec 4; 23:25–23:30 MCX).

## AI / LLM state (v3.0)

- `live_ai_decision_mode = full` (default in `runtime_config.json`; governs live AI decisions). NOTE: `settings.py AI_DECISION_MODE` (env `AI_DECISION_MODE`, default `empirical`) is legacy and NOT used by the live decision path.
- LLM enrichment is **engine-aligned**: OI engine decides direction; LLM provides execution detail only
- **NSE/BSE Primary LLM Chain:** Antigravity Direct (Gemini 3.8 Flash High via standalone Google CloudCode bridge) → OmniRouter (Claude-Models Combo → Claude/Antigravity → claude/Free → GPT 5.5 CX → KR Models) → Groq → Gemini → OpenCode Zen → NVIDIA NIM → OpenRouter.
- **MCX Primary LLM Chain:** Antigravity Direct (Gemini 3.8 Flash High via standalone Google CloudCode bridge) → OmniRouter (Claude-Models Combo → Claude/Antigravity → claude/Free → GPT 5.5 CX → KR Models) → Groq → Gemini → OpenCode Zen → NVIDIA NIM → OpenRouter.
- Multi-Leg entry advisor is skipped when open books for the symbol >= 5; exit advisor monitors existing open books
- Chart conflict (1H vs 3H): NO penalty for OI-based trades; a 1H opposing a completed 3H = entry timing signal
- MCX confidence floor: 72% for NATURALGAS/CRUDEOIL/GOLD/SILVER (vs 70% NSE)
- JSON parse hardening: `_extract_json()` handles fences, prose wrappers, control chars — eliminates per-cycle OpenRouter parse failures
- HOLDING alerts now show position age (`entered 47m ago`) to disambiguate from new signals
- **Deterministic Decision Matrix (v2.0 Enforce Mode):** Operating under `"mode": "enforce"` in [decision_matrix.json](file:///c:/Users/manve/VibeProjects/NSEBOT/config/decision_matrix.json) with `"delta_profile": "aggressive"`, `"zero_dte.block_all_entries": true`, and `"credit_rules.reject_below_ratio": 0.18`. Allowed structures are strictly bounded by direction × IV percentile bucket; LLMs cannot select structures outside the regime cell. Note: `load_decision_matrix(path=...)` accepts a config file path (never a symbol string).
- **Weekly NIFTY/SENSEX Income Condor Fallback:** Configured under `overrides.weekly_income_condor` in [decision_matrix.json](file:///c:/Users/manve/VibeProjects/NSEBOT/config/decision_matrix.json) (`enabled: true`, `symbols: ["NIFTY", "SENSEX"]`, DTE `2–7`, short delta `0.15–0.25`, `min_credit_ratio: 0.18`, `allow_next_expiry_on_0dte: true`) and built via `build_weekly_income_condor_verdict()` in [multileg_strategy.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/multileg_strategy.py). Fires only as a fallback when LLM returns `None`/`NO_TRADE` (or on 0DTE cutoff using the pre-fetched next weekly expiry chain exposed in [pipeline.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/pipeline.py) — never enters 0DTE). Skips duplicate open `IRON_CONDOR` books and flows through all standard validation, margin, risk, and broker gates.
- **AI Exit Auto-Exits & Defensive Rollover Gating:** Autonomous AI exits (`CLOSED_AI_EXIT`) and leg adjustments (`ADJUST`) are gated by [exit_evaluator.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/exit_evaluator.py). AI `CLOSE` is restricted to tightening conditions ($\ge 30\%$ credit profit or $\le -50\%$ stop loss ratio). Paper `ADJUST` rolls are additionally authorized when any near-money short leg hits `exits.tested_side.adjust_delta_trigger` (`0.32`, below the `0.48` full-book exit trigger) and can only roll further OTM without inverting the long wing. Live `ADJUST` rolls remain alert-only pending an atomic 2-leg live roll/rollback protocol.
- **TFSS Standalone Multi-Tranche Volatility Harvesting (v5.0):** Decoupled standalone execution system in [tfss_execution.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/tfss_execution.py) (`sid == "TFSS"`). Supports paper and live/shadow execution grouped via `leg_group_id` (`{symbol}:{today_date}:TFSS`). Supports up to 6 open legs (3 per side) per symbol-day. Tranche scaling is active (`ENABLE_TFSS_TRANCHE_SCALING = True`, `[0.50, 0.30, 0.20]`) with trend persistence verification (3 of 5 scans). Risk Engine dynamically scales margin cap to 40% of total portfolio capital (`get_tfss_max_book_margin()`) and enforces net delta cap (0.60). Selective delta-stop exits (`HARD_STOP_DELTA = 0.50`) close the tested side selectively, leaving the profitable decaying opposite side active. Paired with 0.03-delta disaster tail-risk crash wings.

## Token Efficiency

- Keep only active task context, unresolved decisions, and hard constraints.
- Reference existing files or prior context instead of re-pasting.
- Compress tool output before using it.
- Match response length to task complexity.

## Browser Automation

Use `agent-browser` for browser automation in this workspace.

Primary workflow:

1. `agent-browser open <url>`
2. `agent-browser snapshot -i`
3. Interact with refs like `@e1`, `@e2` via `click`, `fill`, `type`, `get text`
4. Re-run `snapshot -i` after page changes
5. Use `screenshot` when visual confirmation matters
6. Close sessions with `agent-browser close`

Rules:

- Prefer snapshot refs over CSS selectors.
- Use `agent-browser --help` for command discovery.
- If `agent-browser` is not on PATH in PowerShell, use:
  - `C:\Users\manve\AppData\Roaming\npm\agent-browser.cmd`
- Ensure write permissions on `C:\Users\manve\.agent-browser` (grant CodexSandboxUsers Modify access if needed)
- Validated: NATURALGAS news section, NIFTY/BANKNIFTY heatmap sections working correctly

## Planning & Execution Rules

- Do NOT create `implementation_plan.md` or `walkthrough.md` documents.
- Do NOT run tests (e.g., pytest) unless the user explicitly approves.

Follow below instructions before starting work:

1. **NO GUESSING** — If I lack information or a library function is uncertain, do not invent syntax. State clearly what is missing.

2. **THINK BEFORE WRITING** — Wrap step-by-step logic, edge-case analysis, and architectural plan in `<thinking>` tags before outputting code.

3. **VERIFY EXAMPLES** — Ensure all code snippets use exact syntax of the specific version requested. Never mix versions.

4. **TYPE SAFETY** — Always write strictly typed code with explicit error handling and input validation.

5. **NO SHORTCUTS** — Provide full, runnable code blocks. No placeholders like `// implement here`.

6. **Use required MCP** before starting any work.

7. **Review previous code line-by-line** for deprecated methods, unhandled edge cases, or logic bugs before fixing.
8. **Update KNOWLEDGE_BASE.md**: Update `data/sentinel/KNOWLEDGE_BASE.md` only for **major changes/fixes** in the app or when changes are relevant to **Sentinel scan diagnostics**. Do not update for routine architecture/pipeline changes.

## Key Architectural Decisions (NSEBOT)

- **Schema Migrations:** Managed inside `_MIGRATIONS` in [schema.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/models/schema.py) up to **M190** (`M177–M185` isolated `invest_*` tables, `M190_create_conditional_premium_cycles`). SQLite uses WAL (Write-Ahead Logging) mode with `timeout=60.0` to safely handle concurrent, multi-threaded engine and dashboard server writes.
- **Fail-Closed Broker & Time Guard Invariants:** All live Kite order actions are strictly authorized via [broker_gate.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/broker_gate.py) (`authorize_broker_execution`). Paper trading calculations remain completely decoupled from broker gate states. [time_guards.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/time_guards.py) fails closed for entries on unreadable EIA cache (`cache_invalid=True`), event-shock lookup errors, and invalid `rbi_announcement_time` (preserving `EXIT` bypass).
- **Deterministic Decision Matrix (v2.0 Enforce Mode):** Driven by [decision_matrix.json](file:///c:/Users/manve/VibeProjects/NSEBOT/config/decision_matrix.json) and [decision_matrix.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/decision_matrix.py). Permitted options structures (Iron Condor, Short Strangle, Bull Put Spread, Bear Call Spread, Jade Lizard) are strictly determined by direction and IV percentile volatility bucket. Validator rejects proposals outside the cell. Always call `load_decision_matrix()` with no symbol argument.
- **Delta Profiles & Candidate Strike Pre-Filtering:** `delta_profile` defaults to `"aggressive"` in both [decision_matrix.json](file:///c:/Users/manve/VibeProjects/NSEBOT/config/decision_matrix.json) and [decision_matrix_loader.py](file:///c:/Users/manve/VibeProjects/NSEBOT/config/decision_matrix_loader.py). In [multileg_strategy.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/multileg_strategy.py) (`get_candidate_strikes`), candidate strikes are pre-filtered against `danger_ceiling_short` (e.g. >0.32 or >0.25 delta), completely preventing danger ceiling rejections.
- **Hedge Drag Ceiling & Credit-to-Width:** `MAX_HEDGE_COST_RATIO` in [multileg_strategies.py](file:///c:/Users/manve/VibeProjects/NSEBOT/config/multileg_strategies.py) is calibrated to `0.60` for indices (`0.55` for Natural Gas). `MIN_CREDIT_TO_WIDTH_RATIO` and `credit_rules.reject_below_ratio` are aligned at `0.18` (half-size at `0.22`, full-size at `0.30`).
- **Non-Directional Confidence Decoupling & Directional Blending:** In [multileg_paper_trading.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/multileg_paper_trading.py) and [multileg_live_trading.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/multileg_live_trading.py), non-directional structures (`IRON_CONDOR`, `SHORT_STRANGLE`, `SHORT_STRADDLE`) use `llm_conf` directly so neutral/low-conviction OI scans are not falsely blocked. Directional spreads blend `0.35 * engine + 0.65 * llm` when `engine_conf >= 60` and `llm_conf >= conf_floor`; otherwise they clamp to `min(llm_conf, engine_conf)`.
- **Accounting Parity (Net-of-Cost MTM P&L):** Both [dashboard_server.py](file:///c:/Users/manve/VibeProjects/NSEBOT/dashboard_server.py) and [schema.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/models/schema.py) compute open multi-leg MTM P&L via `calculate_book_pnl(..., deduct_transaction_costs=True)`, exposing `gross_pnl_rupees` and `estimated_transaction_costs` and preserving explicit `0.0` exit premiums.
- **Isolated Long-Term Investing Module (`src/invest/`):** Separate MF + quality-momentum stock ledger (`core`, `data`, `mf`, `stocks`) backed by migrations `M177–M185` and surfaced at `http://localhost:8080/invest`.
- **Strategy Routing & Models:** Plumbed dynamically via [strategy_registry.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/strategy_registry.py). Custom session overrides redirect `NATURALGAS` to specialized strategies (`NG_PARITY`, `NG_EVENT`, `NG_MOMENTUM`) based on time/regime rather than standard `CORE` logic.
- **Multi-Leg & TFSS Option Execution:** Multi-leg strategies and TFSS are executed with strict leg validation, margin checks, net delta caps (`0.60`), and atomic database operations (`insert_multileg_trade_atomically`, `close_book`, `execute_multi_leg_adjustment`). Live execution features sequential Kite fills and automatic rollback (`_rollback_placed_legs`).
- **Exit Logic Precedents & Safe Leg Ordering:**
  1. *Priority Map:* Evaluated via [exit_evaluator.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/exit_evaluator.py): `HARD_STOP` $\to$ `TESTED_DELTA` $\to$ `PROFIT_TARGET` $\to$ `TIME_DECAY` $\to$ `CAS_CLOSE` $\to$ `FRIDAY_CLOSE` $\to$ `AI_TIGHTEN`.
  2. *AI Tightening Authority:* AI closes only fire on true tightening conditions ($\ge 30\%$ credit profit or $\le -50\%$ stop loss ratio). Premature closes are deterministically blocked.
  3. *Safe Leg Ordering:* Short sold legs are closed first via `order_legs_for_exit()` to immediately release SPAN margin and eliminate naked risk before long hedges are closed.
  4. *Mechanical Exits:* Checked continuously on every scan tick (based on SL/Target premium thresholds, trailing stops, or time-of-day guards).
  5. *Friday Exits:* Mandatory square-off is executed between 15:35–15:40 IST (NSE F&O close; 23:25–23:30 MCX) to avoid weekend gap risks.
  6. *Daily Loss Cap:* Natural Gas blocks new entries for the day after 5 SL hits.
- **Top Heavyweights Net Impact & Contributors Parity:** [heavyweight_digest.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/alerts/heavyweight_digest.py) generates a single consolidated 3-index Telegram alert per scan during market hours (09:15–15:40 IST). Parity maintained with the Contributors page on the FastAPI dashboard.
- **OCI Production Cloud Architecture:** Running 24/7 on a private Ubuntu OCI instance (`<OCI_HOST>`) via dual systemd units: `nsebot.service` (trading scheduler/engine) and `nsebot-dashboard.service` (dashboard server). Remote updates are deployed via `git pull origin dev` followed by service restarts.
- **ML Predictor Quality Gate & Retraining Loop:** Configured with `ml_predictor_mode = shadow` in `data/runtime_config.json`. The sample qualification threshold is set to `MIN_SAMPLES_FOR_LIVE = 250` (samples > 200, CV AUC > 0.68). Multi-leg trade closures (`close_book()` in [schema.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/models/schema.py)) automatically trigger model retraining events.
- **Natural Gas EIA Macro Stance Dynamic Override:** While weekly EIA storage stance (`BULLISH_TIGHTENING` / `BEARISH_LOOSENING`) provides macro direction in [ng_momentum_strategy.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/ng_momentum_strategy.py), intraday price trend (NYMEX 1H breakdown) and OI conviction (`Call Writing`, `Short Buildup`) override stale EIA bias to permit short momentum entries.
- **Shadow Mode Pipeline Decoupling:** [pipeline.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/pipeline.py) invokes live shadow trading when `live_shadow_mode=True`, completely decoupled from whether live broker order execution (`is_broker_trade_enabled()`) is enabled.
- **Multi-Leg Risk Profile & Stop-Loss Calculation:** For undefined-risk short straddles/strangles, max loss is computed based on strategy stop-loss thresholds rather than arbitrary `underlying * 0.5`, eliminating false trade rejections in [multileg_strategy.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/multileg_strategy.py) and [entry_quality.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/entry_quality.py).
- **Secondary Chain Fetcher Fallbacks & Shoonya/MCX Stability:** Option chain fallback router in [router.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/fetchers/router.py) integrates [niftytrader_fetcher.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/fetchers/niftytrader_fetcher.py). [shoonya_fetcher.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/fetchers/shoonya_fetcher.py) guards bulk fetching against interpreter shutdown concurrency faults and sets `_session_invalidated_date` on `INVALID_IP` to stop repeated headless Chromium OAuth launches. [decision_matrix.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/decision_matrix.py) and [ng_momentum_strategy.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/ng_momentum_strategy.py) use `yfinance` `period="1mo"` for `NG=F`/`CL=F` 1H bars.
- **Swiss Modern Flat Architecture (v2.0 UI Contract):** Built strictly on solid 3-tier elevation surfaces (`#090b0e`, `#10141a`, `#161c24`), crisp 1px borders (`var(--border)`), tabular numbers (`font-variant-numeric: tabular-nums`), and zero decorative gradients or glassmorphism blurs. Dark mode initialized immediately in `<head>` to prevent light-mode FOUC, and `.theme-toggle-btn` standardized to discrete 32×32px buttons across all 8 web templates.
- **Institutional Execution Dossier & Invalidation State Machine:** In [contributors.html](file:///c:/Users/manve/VibeProjects/NSEBOT/src/dashboard/contributors.html), the dossier continuously monitors heavyweights point velocity. When the 15-minute scan delta impulse exceeds ±25 pts or boundary walls breach, it automatically trips `THESIS INVALIDATED — STAND DOWN` in high-contrast red, displays the tripped condition and root cause, and suppresses contradictory options execution mandates.
- **Broker Console Multileg-Aware Aggregation:** [broker.html](file:///c:/Users/manve/VibeProjects/NSEBOT/src/dashboard/broker.html) renders Underlying Exposure & Greeks cards for any underlying with ≥2 open legs (from `/api/live_trades`) or present in `window._brokerMultilegSymbols` (from `/api/multi_leg_trades` with `trade_mode != PAPER`). Single-leg stock futures and commodity positions are excluded.
- **Weekend & Market Session Guard Invariants:** In [live_trading.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/engine/live_trading.py), Kite token expiry alerts and 15-minute fast exit checks bypass execution on weekends (`now_ist.weekday() >= 5`) and when markets are closed, strictly decoupling paper (`trade_mode = 'PAPER'`) and shadow positions from live broker alert counts. In [job_runner.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/scheduler/job_runner.py) and [gdrive_backup.py](file:///c:/Users/manve/VibeProjects/NSEBOT/src/utils/gdrive_backup.py), the 23:56 PM IST nightly database backup is restricted to Monday–Friday (`is_weekday = now_ist.weekday() < 5`) with a defensive function bypass on Saturdays and Sundays.
