# NSEBOT | Code and trading logic review

14 December 2026 · Local dev branch at cd521e77, including uncommitted stock futures changes

**Recommendation — Keep real entries paused.** The highest risks are broker exposure disappearing from the local ledger and repeat orders after an uncertain fill. The fixes below fit a single-user process with SQLite. No additional services are needed.

This was a static review of selected execution, scheduler, risk, reconciliation and replay paths. No tests were run. No production host, broker account or open positions were inspected. Findings describe possible code outcomes. They do not establish that any trade was affected. All file locations are relative to the repo root. The checks below are proposed regression cases.

Local settings in `data/runtime_config.json` show trading paused and shadow mode enabled. MULTILEG and NG_PARITY are enabled. TFSS, TIMEFRAME and live stock futures are disabled. Paper stock futures are enabled. A mode switch does not establish whether earlier real positions are still open.

## Critical findings

### 1. Panic can report success while exposure remains

`src/engine/live_trading.py:2774–2866` only appends placement exceptions to `failed_orders`. No Kite client, failed positions fetch, an empty response, or a returned order ID followed by rejection can all lead to unconditional closure of every open single-leg and multi-leg parent row. This also touches paper books and leaves child legs and the stock futures ledger inconsistent. The routine acts on all account positions and active GTTs, including manual ones.

**Fix and check** — Pause new entries immediately. Track broker actions per instrument, reconcile pending orders and fills, and close only confirmed quantities. Report unresolved positions prominently. Simulate an unavailable client and a returned ID followed by rejection. Both must leave affected positions visible. [Kite order semantics](https://kite.trade/docs/connect/v3/orders/)

### 2. An empty snapshot can erase real positions on startup or during reconciliation

`main.py:147` calls `src/engine/multileg_startup.py:195–200,239–251,276–291`. Missing net positions become an empty map and each absent symbol gets quantity zero. The routine closes legs and then the parent. The empty-response protection in `src/engine/live_trading.py:3013–3024` does not cover this path.

`src/stockfut/reconcile.py:102–114,134–159,188–197` can additionally cancel protective GTTs and record a synthetic exit from an absent symbol. Startup and periodic jobs both enable automatic fixes.

**Fix and check** — Share a snapshot validator. Treat missing, malformed or unexpectedly empty data as unknown. Require explicit flat quantity or corroborating executions before closing or removing protection. Exercise an empty snapshot followed by a healthy snapshot showing an open position. [Kite positions](https://kite.trade/docs/connect/v3/portfolio/)

### 3. Changing shadow mode can reverse the meaning of an exit

`src/scheduler/job_runner.py:290,323,420–429,575,735–743,1262–1288` selects open rows and passes the current global flag to `src/engine/live_trading.py:1010–1019,1061–1078,1100–1117,1164–1172`. A real position can receive a simulated exit. In the other direction a simulated position can generate a real order when no matching broker row is found. `src/stockfut/executor.py:675–680,872–900` also permits simulated closure of a real position after switching to shadow.

**Fix and check** — Persist the origin of every trade. A shadow trade must never send an order. A real trade denied broker access must remain visible with a blocked-exit alert. Exercise both mode transitions on poll, expiry and Friday paths. The real-leg guard in `src/engine/multileg_live_trading.py:1044–1062` is a useful starting point.

### 4. Uncertain or partial fills can lead to duplicate exits

`src/engine/live_trading.py:1112–1155` and `src/engine/multileg_live_trading.py:1272–1327` skip quantity reconciliation when the first terminal result is CANCELLED. A two-lot exit with one lot filled can be retried for two lots. The single-leg path can also reopen a trade after a cancellation error and failed history lookup. `src/engine/live_trading.py:946–957,1098–1100` suppresses GTT cancellation errors and proceeds with a separate exit.

**Fix and check** — Always consume filled quantity, average price and outstanding orders. Preserve partial realized P&L. Keep an uncertain order pending until reconciled. A one-lot partial fill followed by cancellation must leave only one lot eligible for retry. Also simulate a triggered GTT with a still-working child order. [Kite execution fields](https://kite.trade/docs/connect/v3/orders/)

### 5. Restart recovery checks the wrong order

`src/models/schema.py:2427–2478` imports a client getter absent from `src/services/zerodha_auth.py`. The caught import failure lets recovery reopen stale claims without verification. Correcting the import alone would query the entry order ID saved at `src/engine/live_trading.py:1786`. The exit ID at line 1100 is never persisted there. The completed branch also calls `.get()` on a SQLite Row.

**Fix and check** — Save a distinct exit intent before submission and an exit order ID immediately after acceptance. Recover using the correct side, contract, quantity and fill. Simulate a crash immediately before submission and immediately after a fill. Neither case should create a second live exit.

### 6. TFSS can record a hedge that failed and close only in SQLite

Disabled locally. `src/engine/tfss_execution.py:805–836,863–901` places the short first, discards the wing fill result and can record the wing as COMPLETE even when resolution failed. A wing exception after the short fills returns before recording the short. A pending short is left without cancellation or tracking. Shadow rows also receive COMPLETE and TRIGGERED_CORE, allowing them into live loss calculations.

The live monitor at lines 661–663 routes portfolio, Friday, delta, target and reversal exits through lines 288–312 and 365–416. That helper calls the database closer directly. It sends no offsetting order. The Friday branch also uses a fixed 15:35 cutoff. The scheduler now intentionally retains limited-loss option positions during the Friday sweep, while undefined-risk short premium remains subject to the close.

**Fix and check** — Reuse the multi-leg lifecycle for protection, fills, rollback and short-first exits. Set explicit mode and use the shared session clock. Reject a wing, interrupt persistence, and trigger a stop with a rejected close. The database must continue to reflect actual exposure.

### 7. TIMEFRAME bypasses authorization and checks a different duplicate key

Disabled locally. `src/engine/live_trading.py:1827–1840,2067–2085,2267–2285` checks local flags but submits without the central entry authorization. An exit-only invocation at `src/engine/pipeline.py:1624–1638` can reach entry logic. The entry also requires 1H candles, contrary to the independent timeframe rule.

`src/engine/decision_pipeline.py:1019–1039` checks a key without the `:live` suffix used at `src/engine/live_trading.py:2172`. The broker submission precedes the unique insert at lines 2394–2402. A repeated eligible signal can therefore produce a real fill followed by DEDUP_SKIPPED.

**Fix and check** — Make exit-only explicit, enforce the central gate and reserve one canonical key before placing orders. Replay a profitable position on the same 3H candle twice. Also verify that a valid 3H reversal is independent of missing 1H entry data.

## High-priority business logic and accounting

| Finding | Evidence and consequence | Correction and regression case |
|---|---|---|
| 8. Safety checks can fail open | `src/engine/broker_gate.py:67–83,208–215` continues after a kill-switch read failure and counts a failed stock futures loss query as zero. `src/engine/multileg_live_trading.py:2205–2251` allows zero or negative free margin and skips a failed basket check. | Block new real entries when required inputs are unavailable. Keep protective exits independent. Simulate a failed query, zero available margin and a basket timeout. Each must prevent leg one. |
| 9. Stock futures loss limits are inactive | `config/stockfut.json:13–16` defines daily, weekly, consecutive-loss and drawdown limits. `src/stockfut/jobs.py:230–279` calls `check_entry`, which omits those checks. No production callers were found for the loss helpers in `src/stockfut/portfolio_risk.py:146–163`. They also divide by 100 although the config uses fractions. The separate broker-wide rupee cap does not implement these limits. | Use one explicit unit and compute per-mode limits before both entry windows. Check equity of ₹100,000 with a 0.02 fraction. The threshold should be ₹2,000. Verify three losses block the next entry while exits remain available. |
| 10. Friday sweep misses stock futures | `src/scheduler/job_runner.py:313–333,2138–2142` covers three other ledgers and omits stock futures. `src/stockfut/jobs.py:1050,1105–1178` allows stops, targets and expiry with no Friday close job. The current policy intentionally exempts limited-loss options through `src/scheduler/job_runner.py:64–92,391–505`, while undefined-risk option books remain subject to the sweep. | Add OPEN and PARTIAL stock futures to the Friday sweep without changing the limited-loss option exemption. Use remaining quantity and verified broker fills. Keep short strangles, short straddles, custom books, futures and short single-leg options in the mandatory close set. |
| 11. Natural gas parity HOLD can reach generic live entry | `src/engine/ng_parity_strategy.py:105–106,129–135,177–185,225` holds for weak or expanding deviations and sizes paper positions using the broker switch. `src/engine/pipeline.py:1646–1659` skips blocked results but lets NG_PARITY HOLD through to the generic planner at `src/engine/live_trading.py:1559–1585`. | Share a typed strategy decision for both modes. Require an explicit parity signal and carry its side, instrument and risk levels into execution. A generic positive verdict must never override a parity HOLD. Size paper independently. |
| 12. Direct reconciliation conflates expiries | `src/engine/live_trading.py:2937–2952,3007–3010,3040–3049` omits expiry in the single-leg lookup and truncates strikes. Another expiry with the same strike and side can mask a closed contract. | Match the resolved instrument, exchange and product. Check two expiries of the same strike with only one still held. |
| 13. Stock futures spread filter accepts missing depth | Uncommitted `src/stockfut/setups.py:289–290,331–333,429–430` accepts crossed quotes and replaces missing or zero prices with the last traded price. Two absent sides become a zero spread. | Make invalid depth retryable. Require finite positive bid and ask with ask at least bid. Check both morning and midday. |

## Replay validity

**14. Look-ahead and omitted entry-day stops.** `src/stockfut/replay.py:228–254,383–451` processes the completed day's high, low and close before simulating morning entries. This can free a position slot in the morning using an afternoon exit. New positions then skip that day's exit evaluation. Separate opening gaps, entry decisions and subsequent price movement chronologically. With daily data, document ambiguous intraday order and use a conservative convention. Check a full portfolio that loses a position only in the afternoon.

**15. Gap losses are understated.** `src/stockfut/exits.py:127–158` checks the day's extremes before the open. With valid daily bars, a long opening below its stop already has a low below that stop. Replay at `src/stockfut/replay.py:255–260` fills HARD_STOP at the stop, making GAP_THROUGH unreachable for that case. A carried long with stop 95 and open 90 is credited 95. Evaluate opening gaps first and use the opening price with a stated slippage assumption. Mirror for shorts.

## Practical first change

Keep the existing SQLite and scheduler. Reuse the atomic exit claim and short-first ordering already present. Add durable intent and fill records keyed by trade, mode, contract and action. Let broker verification drive the remaining quantity and realized P&L. Use one reconciliation routine from startup, polling, manual close and panic. Preserve the Friday policy implemented in `src/scheduler/job_runner.py` where long vanilla options and defined-risk books can remain open, then add a separate verified Friday square-off for OPEN and PARTIAL stock futures. Run the failure cases above with a fake broker before enabling the affected live paths.
