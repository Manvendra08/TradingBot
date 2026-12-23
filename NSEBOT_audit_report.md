# NSEBOT / TradingBot — Security & Reliability Audit

**Repo:** https://github.com/Manvendra08/TradingBot (public)
**Commit audited:** `a73d17b` (HEAD at time of clone, 2026-12-19)
**Scope:** ~331 Python files / ~90k LOC in `src/`, plus `dashboard_server.py` (7,071 lines), `ops_agent.py`, `emergency_flat.py`, Chrome extensions (`GenTOTP`, `chrome_extension`), config, scheduler, git history.
**Method:** Static review of the live-order path, risk gates, auth/authz, secret handling, CORS/CSRF surface, data-integrity paths, and repo hygiene. No live credentials were used; no orders were placed.

---

## Executive Summary

**Verdict: DO NOT enable live trading in the current state.**

The trading engine itself shows unusually mature safety engineering for a personal bot — fail-closed broker gates, pre-order dedup keys, circuit breakers, encrypted token storage, prompt-injection sanitization. The code has clearly been through several audit/fix cycles (FIX #13, A11, A15, P2-9, BUG-H03… markers everywhere), and the repo's own `OVERALL_VERDICT.md` already says "HIGH RISK — DO NOT ENABLE LIVE BROKERAGE."

**However, this audit found credential leaks and access-control holes that the prior self-audits missed — and one of them requires action today, independent of whether the bot ever trades live:**

> 🔴 **Your Zerodha and Shoonya TOTP 2FA seeds are committed in plaintext to a public GitHub repo** (`GenTOTP/vault_data.json`), together with the vault password (`<REDACTED_WEAK_PASSWORD>`). Anyone on the internet can generate valid 2FA codes for both broker accounts right now. **Reset 2FA on both brokers immediately.**

### Findings at a glance

| # | Severity | Finding |
|---|----------|---------|
| C1 | 🔴 CRITICAL | Broker TOTP 2FA seeds + vault password committed to public repo |
| C2 | 🔴 CRITICAL | Hardcoded default API key for the LLM gateway, in public repo |
| C3 | 🔴 CRITICAL | Committed runtime config disables dashboard auth + wildcard CORS → any website can drive your trading dashboard |
| H1 | 🟠 HIGH | Empty-credential auth bypass when dashboard env vars are unset |
| H2 | 🟠 HIGH | "Gemini Spark" setups bypass **every** risk check in the shared paper/live risk engine |
| H3 | 🟠 HIGH | Exit/SL polling named `every_2_min` actually runs every **15 minutes** |
| H4 | 🟠 HIGH | Unauthenticated extension bridge with `Access-Control-Allow-Origin: *` → trading-signal poisoning from any website |
| H5 | 🟠 HIGH | Extremely aggressive live sizing config, one toggle away from active |
| M1 | 🟡 MEDIUM | ~30 unauthenticated GET endpoints leak live positions/P&L cross-origin |
| M2 | 🟡 MEDIUM | `/internal/reauth` unauthenticated; "internal only" not enforced |
| M3 | 🟡 MEDIUM | GenTOTP local design defeats its own encryption (hardcoded pw, no presence check, web-accessible vault) |
| M4 | 🟡 MEDIUM | Supply chain: unpinned deps, unofficial git dependency, plaintext TV credentials |
| M5 | 🟡 MEDIUM | Stale/misleading docs (admin/admin defaults documented but removed; wrong schedules) |
| M6 | 🟡 MEDIUM | Repo hygiene: runtime state, agent configs, scratch scripts, sheet IDs committed |
| M7 | 🟡 MEDIUM | 110 test files but no CI enforcing them |

---

## 🔴 CRITICAL

### C1 — Broker 2FA TOTP seeds leaked in public repo

**Where:** `GenTOTP/vault_data.json` (committed; present in git history)

The file contains, in **plaintext**:
- Zerodha TOTP secret (`"id": "zerodha-main"`, 32-char base32 seed)
- Shoonya TOTP secret (`"id": "shoonya-main"`, 32-char base32 seed)
- `"cached_pw": "<REDACTED>"` — the vault master password
- `"require_pw": false` — no password prompt before autofill

The extension's crypto library (`GenTOTP/lib/vault.js`) is actually well-built (PBKDF2 310k iterations, AES-256-GCM), but it's irrelevant: `GenTOTP/lib/store.js:23` seeds the vault from this plaintext JSON with `masterPw = "<REDACTED>"` hardcoded as the default. The encryption protects nothing when the plaintext and the password ship together.

**Impact:** TOTP is the second factor on your broker logins. Anyone with these seeds can generate valid 2FA codes indefinitely. Combined with a password leak (phishing, reuse — and `<REDACTED_WEAK_PASSWORD>` suggests weak password habits), this is full account takeover: positions, funds withdrawal to mapped accounts, margin abuse.

**Aggravating factor:** `GenTOTP/manifest.json` declares `vault_data.json` as a `web_accessible_resources` for `<all_urls>` — any website can fetch the vault file straight out of the installed extension (`chrome-extension://<id>/vault_data.json`), no repo access needed.

**Fix (today, in this order):**
1. **Reset 2FA on Zerodha Kite and Shoonya now** (deregister TOTP, re-enroll with a new seed). Treat both old seeds as permanently burned.
2. Change any account password that is `<REDACTED_WEAK_PASSWORD>` or resembles it.
3. Make the repo **private** immediately (stops new exposure; history still contains the seeds).
4. Purge history: `git filter-repo --path GenTOTP/vault_data.json --invert-paths`, force-push, and remember forks/clones/caches may persist — rotation (step 1) is the only real remedy.
5. Remove `vault_data.json` from the extension's seed flow and from `web_accessible_resources`. Require a real master password at setup; never cache it in plaintext (`gentop_cached_pw` in `chrome.storage.local` is readable by any code with extension storage access).

### C2 — Hardcoded LLM gateway key in public repo

**Where:** `dashboard_server.py:6950–6960`

```python
expected_key = os.environ.get("ANTIGRAVITY_GATEWAY_KEY", "<REDACTED_HARDCODED_KEY>")
if token != expected_key:  # also: non-constant-time comparison
```

The `/v1/chat/completions` proxy to Antigravity Cloud Code falls back to a **guessable, committed default key**. Anyone who can reach the dashboard (see C3/H4 for how "localhost" doesn't save you) can spend your LLM quota/credits with a key that's literally in the public repo.

**Fix:** Remove the default entirely — refuse to serve the endpoint if `ANTIGRAVITY_GATEWAY_KEY` is unset. Use `secrets.compare_digest`. Rotate the key.

### C3 — Auth disabled in committed config + wildcard CORS = drive-by trading control

**Where:**
- `data/runtime_config.json` (committed): `"dashboard_auth_enabled": false`
- `dashboard_server.py:159–169`: `authenticate()` returns `"anonymous"` when that flag is false
- `dashboard_server.py:239–246`:

```python
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True,
                   allow_methods=["*"], allow_headers=["*"])
```

The dashboard binds to `127.0.0.1` by default — good — but that does **not** protect you from the browser. With this CORS policy, **any website you visit** can make cross-origin requests to `http://127.0.0.1:8080` from your own browser and read the responses. With auth disabled (as shipped in the committed runtime config), that means any webpage can:

- `POST /api/broker/killswitch` — flip your kill switch either way
- `POST /api/settings`, `/api/runtime` — change lot sizes, capital per trade, enable symbols, **turn off shadow mode**
- `POST /api/multi_leg_trades/{ref}/close`, `DELETE /api/paper_trades` — close/delete trades
- `POST /api/broker_config`, `/api/broker/auto_login`, `/api/broker/logout` — manipulate broker sessions
- `POST /api/decision_matrix` — rewrite the trading decision rules

This is a complete remote-control surface for a real-money trading system, reachable by any malicious ad or compromised site while the dashboard runs.

**Fix:**
1. Ship `dashboard_auth_enabled: true` (and treat `false` as dev-only, refused when `HOST != 127.0.0.1` — the startup *warning* at line 100 exists but only logs).
2. Remove the CORS middleware entirely (same-origin dashboard needs none), or allowlist explicit origins. Never `*` + credentials on a control surface.
3. Add CSRF tokens (or at minimum an `Origin`/`Sec-Fetch-Site` check) to all state-changing endpoints.
4. Don't commit live runtime config — commit `runtime_config.example.json` only (it already exists).

---

## 🟠 HIGH

### H1 — Empty-credential authentication bypass

**Where:** `dashboard_server.py:180–186`, `config/settings.py:262–265`

```python
correct_username = secrets.compare_digest(credentials.username or "", DASHBOARD_USERNAME or "")
correct_password = secrets.compare_digest(credentials.password or "", DASHBOARD_PASSWORD or "")
```

`DASHBOARD_USERNAME`/`DASHBOARD_PASSWORD` default to `None` when unset. If auth is enabled but the env vars are missing, sending `Authorization: Basic base64(":")` (empty username, empty password) makes both comparisons `compare_digest("", "") → True`. **Auth passes with empty credentials.**

The settings comment claims "the dashboard will refuse to start if either is absent" (FIX #13) — **no such startup check exists** in `dashboard_server.py`. The admin/admin defaults were removed, but the replacement is bypassable.

**Fix:** At startup, if `dashboard_auth_enabled` and either credential is unset/empty → `sys.exit(1)` with a clear message. In `authenticate()`, reject empty credentials explicitly before comparing.

### H2 — Gemini Spark setups bypass ALL risk checks

**Where:** `src/engine/risk_engine.py` (~line 113), inside `_check_risk_limits_for_table()` — the shared core of both `check_risk_limits()` (paper) **and `check_live_risk_limits()` (live)**:

```python
gemini_autonomous_setups = {"GEMINI_SPARK", "GEMINIAI", "GEMINI_AI"}
if setup_type and str(setup_type).upper() in gemini_autonomous_setups:
    return True, "OK (Gemini Spark autonomous execution)", "OK"
```

This returns **before** every check: daily loss cap, max open positions, per-symbol/day limits, loss cooldown, consecutive-loss circuit breaker, 0DTE cutoff, NG position limits. Gemini trades are also excluded from the open-position counts (`setup_type != 'GeminiAI'` filters), so they consume no quota.

Mitigating facts (verified): the Gemini Spark feed (`src/engine/gemini_spark_feed.py`) is documented and implemented as **paper-only**, and live entry paths pass internal strategy names, not sheet-supplied strings. The broker gate (kill switch/shadow/pause) still applies separately.

**Why it's still HIGH:** the bypass lives in the *live* risk function too. The feed is driven by an external Google Sheet (IDs committed in `runtime_config.json`) polled every 20s via an Apps Script bridge — an external write surface into your trading system. The moment anyone wires Gemini setups to live execution (or a setup_type string reaches the live path from external data), every risk limit is silently off. "Autonomous = no limits" is exactly the failure mode that blows up accounts.

**Fix:** Delete the early-return. If Gemini needs different quotas, give it *its own* limits (cap positions, daily loss, cooldown) — never zero. Add a regression test asserting `check_live_risk_limits("NIFTY", setup_type="GEMINI_SPARK")` enforces the daily-loss cap.

### H3 — Stop-loss/exit polling runs every 15 minutes, not 2

**Where:** `src/scheduler/job_runner.py:2879–2888`

```python
# 7. Live Positions & Natural Gas Exit Check Loop (Runs every 900 seconds)
if time.time() - last_ng_exit_check >= 900:
    ...
    from src.engine.live_trading import check_all_live_exits_every_2_min
```

The function name promises 2-minute exit checks; the scheduler runs it every **900 s**. The docstring inside the function even says "every 15 minutes." For 0DTE options and NATURALGAS, 15 minutes between bot-side SL/target checks is an eternity — premiums can move 30–50% in that window.

Mitigation: broker-side GTT orders (`place_kite_gtt`) trigger at the exchange without the bot. But if a GTT placement fails or is pending (`_bg_pending_gtt_placer` retries exist precisely because this happens), the position is unprotected until the next 15-minute poll.

**Fix:** Either run the loop at the promised 120 s (or faster for 0DTE), or rename everything to reflect reality and add an alert whenever a live position lacks a confirmed broker-side protective order. Verify GTT coverage on every entry fill, not asynchronously later.

### H4 — Unauthenticated extension bridge with wildcard CORS

**Where:** `src/extension_bridge.py:148–162` (`localhost:8765`)

`POST /ingest` and `/ingest/snapshot` accept option-chain snapshots and alerts with **no authentication**, and the handler sends `Access-Control-Allow-Origin: *` with `do_OPTIONS` allowing POST+JSON from any origin. Any website can:

- Inject **fabricated option-chain snapshots** into your DB → poison anomaly detection, intelligence summaries, and the signals the trading pipeline consumes
- Fire fake CRITICAL alerts → Telegram/Discord spam, alert fatigue
- Read `/health` and pause/resume processing via `/control/*`

This is a data-integrity attack on the inputs of a trading system — subtler than stealing keys, but it can manufacture the conditions your strategies trade on.

**Fix:** Require a shared secret header (generated at install, stored in the extension) on all ingest/control endpoints; validate `Origin` against the extension ID (`chrome-extension://…`); drop the wildcard CORS headers.

### H5 — Live sizing config is one toggle from very aggressive

**Where:** `data/runtime_config.json` (committed)

- `live_capital_per_trade_inr: 1,000,000` (₹10 lakh **per trade**)
- `live_max_capital_utilisation_pct: 95`
- `live_symbol_lots`: NIFTY 10, BANKNIFTY 10, SENSEX 10
- `live_max_daily_loss_rupees: 200,000`
- `direct_kite_default_sl_pct: 75` (stop-loss at 75% of premium — i.e., tolerate losing ¾ of an option's value)

Currently safe: `live_shadow_mode: true` and `trading_paused: true`, and the broker gate fails closed. But flipping two booleans in the dashboard (which C3 makes possible from any website) activates this sizing. Note also: the broker-gate daily-loss lockout sums **realized** P&L only; open-position MTM is included in `risk_engine` but only refreshed by the 15-minute loop (H3), so intraday drawdown can overshoot the cap between polls.

**Fix:** Before any live session: capital/trade ≤ 1–2% of account, daily loss cap ≤ 2–3%, utilization ≤ 50%, SL logic reviewed (75% premium SL on long options is not risk control, it's hope). Add a config sanity validator that refuses live mode when sizing exceeds declared account bounds.

---

## 🟡 MEDIUM

### M1 — Unauthenticated read endpoints + CORS leak your portfolio
~30 GET routes have no `Depends(authenticate)`: `/api/live_trades`, `/api/open_orders`, `/api/portfolio_metrics`, `/api/risk_metrics`, `/api/paper_trades`, `/api/decisions`, `/api/ai/*`… With `allow_origins=["*"]`, any website can read your live positions, P&L, and strategy decisions from your browser. **Fix:** put `authenticate` on everything except `/health` and static assets; remove wildcard CORS (see C3).

### M2 — `/internal/reauth` unauthenticated
`dashboard_server.py:4879` — comment says "internal network only," but nothing enforces it; it's reachable cross-origin like everything else. It triggers Shoonya re-authentication (headless login). **Fix:** require the dashboard credentials or a local-only token; check `request.client.host in {"127.0.0.1", "::1"}`.

### M3 — GenTOTP design defeats 2FA locally
Even after C1 rotation: hardcoded default master password, `require_pw: false`, plaintext `cached_pw` in `chrome.storage.local`, and autofill with no user presence means any malware (or anyone at your desk) gets broker 2FA silently. The point of 2FA is a *separate* factor — this extension collapses it into the same machine, unlocked. **Fix:** require the master password per session (no plaintext caching), remove the default password, remove `web_accessible_resources`, consider keeping TOTP on your phone instead.

### M4 — Dependency supply chain
`requirements.txt`: all ranges (`>=`), no lockfile → non-reproducible builds. `tvdatafeed @ git+https://github.com/rongardF/tvdatafeed.git` installs from an unofficial personal repo (no PyPI release integrity, mutable HEAD) and handles your TradingView username/password in plaintext env vars. **Fix:** pin exact versions + hash-locked requirements (`pip-compile --generate-hashes`); vendor or fork tvdatafeed at a reviewed commit; prefer the exchange-native data sources you already built (Shoonya).

### M5 — Misleading documentation
- `.env.example` still says dashboard "Defaults to 'admin' / 'admin'" — removed in code (FIX #13), but the doc trains users to expect weak defaults.
- `check_all_live_exits_every_2_min` name/docstring/schedule disagree (H3).
- `requirements.txt` header contains a hardcoded `C:\Users\manve\Downloads\...` path; `.bat` files hardcode your Python path.
**Fix:** sync docs with code; use `%~dp0`-relative paths and `python` from PATH/venv.

### M6 — Repo hygiene / external write surfaces
Committed: `data/runtime_config.json` (live state), `nifty_fut_live_signal.json`, firecrawl EOD reports, Google Sheet IDs, `.claude/`, `.gemini/`, `.kilo/`, `.superpowers/`, `_agent/`, `scratch/`, a dozen root-level `check_*.py`/`query_*.py` scripts, and several prior audit reports. The Google Sheets + Apps Script bridge is an **external write path into your trading system** — anyone with edit access to those sheets (or a compromised Google account) controls the Gemini feed. **Fix:** commit examples only; lock sheet sharing to your account; move scratch tooling to `tools/`; keep agent configs out of the public repo.

### M7 — No CI
110 test files and a sensible `pytest.ini`, but `.github/` contains only agent instructions — no workflows. Nothing runs the tests on push. **Fix:** add a GitHub Action running `pytest` (with `NSEBOT_TEST=1`) on every push/PR; add a secrets scanner (gitleaks/trufflehog) — it would have caught C1.

---

## ✅ What's genuinely well done

Credit where due — these are patterns many production bots lack:

- **Fail-closed broker gate** (`broker_gate.py`): config-load failure, kill-switch read failure, and expectancy-gate errors all *block* trading; protective exits correctly bypass pause but never bypass kill switches.
- **Duplicate-order prevention**: canonical `signal_key` reserved in DB *before* sending the order (live_trading.py:2538), atomic GTT claims (B22 fix).
- **Risk engine**: IST-aligned day boundaries, daily cap includes open MTM, per-symbol cooldown, account-level consecutive-loss circuit breaker, 0DTE entry cutoff, SQL table-name allowlists (P2-9).
- **Order placement**: marketable limits anchored to best bid/ask, tick-size alignment, refuses orders with no valid price, NRML/MIS consistency fix for GTTs.
- **Secret storage at runtime**: broker tokens Fernet-encrypted, key file gitignored; no `.env` ever committed; Kite postbacks verified with HMAC-style checksum + `hmac.compare_digest`.
- **Prompt-injection defense**: `_sanitize_news_text()` neutralizes hostile scraped headlines before LLM interpolation (llm_enrichment.py:634+).
- **`emergency_flat.py`**: restricted to cancel+close only, dry-run mode, no entry code path.
- **Startup reconciliation** of multileg books, orphan-GTT cleanup, token-expiry-with-open-positions alerts, ops agent with incident playbooks and escalation.

---

## Remediation roadmap

### Today (before anything else)
1. **Rotate Zerodha + Shoonya TOTP 2FA** (C1). Change weak/reused passwords.
2. Make the repo private; then purge `GenTOTP/vault_data.json` from history (C1).
3. Set `dashboard_auth_enabled: true`, set strong dashboard credentials, remove wildcard CORS (C3, H1, M1).
4. Remove the hardcoded gateway key default; rotate it (C2).

### This week
5. Fix empty-credential bypass + add the promised startup refusal (H1).
6. Delete the Gemini risk bypass; give it bounded quotas instead (H2).
7. Add auth + origin validation to the extension bridge (H4).
8. Fix exit-loop cadence or rename + add unprotected-position alerts (H3).
9. Add CI with pytest + gitleaks (M7); pin dependencies (M4).
10. Stop committing runtime state; lock down the Google Sheets (M6).

### Before ANY live session
11. Re-size capital config to sane risk percentages; add a live-mode config sanity validator (H5).
12. Verify broker-side GTT protection is confirmed on every entry fill.
13. Run a full shadow-mode week with the fixed gates and confirm kill-switch/pause behavior end-to-end.
14. Re-run the test suite in CI and add regression tests for every finding above.

---

*Note: the repo already contains several self-audits (`OVERALL_VERDICT.md`, `nsebot_comprehensive_audit_report.md`, `NSEBOT-review.md`) that reached a similar "not live-ready" verdict on architecture grounds. This audit confirms that verdict and adds the credential leaks (C1, C2), the CORS/CSRF control surface (C3), the empty-credential bypass (H1), and the exit-cadence mismatch (H3), which those documents do not cover.*
