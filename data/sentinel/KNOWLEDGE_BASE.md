# Scan Sentinel operator guide

Use the **Scan Sentinel Diagnostics** panel on `/ops` to find the affected symbol, scan time in IST, rule IDs and snapshot ID. Compare the scan with the incident before drawing conclusions. A later successful scan can clear current health while an older incident remains visible.

## What the evidence means

- `src/engine/pipeline.py` reports the validated signal chain. On MCX rollover this can be the next expiry while the engine monitors an existing position in the current contract. Match the signal expiry, instrument and strike before comparing prices.
- The OI engine supplies direction. A single-leg verdict supplies proposed execution details. Use the trade decision and recorded trade mode to distinguish a proposal, a blocked entry and a fill. A blocked decision, NO_TRADE, paper position or shadow order alone gives no evidence of a live broker fill.
- CORE_TFSS, TFSS and multi-leg strategies can sell premium. Direction alone does not identify which leg was bought or sold. Check the book and its legs. For an execution dispute, inspect the broker gate, order records and fills separately. Sentinel has no order authority.
- The decision matrix, entry filters, preflight margin check and broker authorization can reject a plan intentionally. The 3H reversal check governs entry timing. The 1H check governs exits. Never infer direction or a conflict by comparing these candles.
- Focused entries favor NIFTY/SENSEX credit structures with defensive delta bands. Scan-based same-day-expiry entries are blocked. NG EIA paper entries are bounded while live EIA routing requires a verified execution plan. Existing positions retain exit monitoring.
- AI may veto or tighten an independently approved trade. Daily provider reservations can exhaust the LLM budget before actual billing reaches the cap. Broker sessions require manual login and a broker-whitelisted static egress IP for orders.
- The 08:45 IST Kite readiness check reports whether the session is available. If a login is needed, use Broker Console → Login Kite. The scheduler checks again until 09:15 IST and requests the MCX, NFO and BFO catalogs once the session is verified. Reported counts can include cached instruments.
- A positive-expectancy rejection means a new option entry lacks qualifying strategy-matched evidence. Qualification requires at least 30 out-of-sample trades, profit factor of at least 1.2 and positive net P&L after fees. Synthetic option replay is diagnostic. Check the broker authorization reason before attributing a rejected entry to the global broker switch. StockFut uses its separate entry and portfolio checks.
- The live per-symbol lot setting is a ceiling. Capital, stop risk or Kite basket margin can reduce the allowable size to zero. A zero allowance blocks entry before any leg is submitted.
- The snapshot ID originates in `src/models/scan_snapshot.py`. Match it to the single-leg or multi-leg record where available. Failures before snapshot creation may have no ID. Symbol and time alone do not establish a trade match.
- Conditional Premium Strangle (CPS) keeps a separate cycle and fill journal for each option symbol in `conditional_premium_cycles`. Check the symbol's CPS toggle, preferred mode and Execution Target in the Trading Cockpit. Paper entries require an eligible route, a range regime and usable quotes for both legs of the spread. FINNIFTY and CRUDEOIL build their own scan history when opted in. New Live entries are disabled. Existing broker cycles keep their exit route. Before intervening on an unresolved order, match the Kite tag in the persisted intent to Kite's order history.
- The report counts option rows. Calls and puts at one strike can occupy two rows. Missing quotes count toward zero LTP or OI. Missing lots, Greeks, margin, confidence and IV timestamps are unknown. Never substitute zero for these fields.
- For stock futures, compare the active and shadow `SCAN_COUNTS` events by side and rejection reason. Shadow scan counts reflect a separate threshold policy. An eligible candidate still requires fresh entry data, portfolio clearance and projected NRML margin headroom. A drawdown halt persists by execution mode and blocks entries while protective exits remain eligible.
- StockFut depth failures at 09:30 IST can retry at 12:20 IST. Check the `STOCKFUT DEPTH` log for quote time, required quantity, top-of-book size, usable size within the spread limits and entry limit price. For `BROKER_SYNC_FAILED`, check the same run for the mismatched contract, database quantity, broker quantity and product before attributing the failure to the candidate.
- The 09:30 StockFut routine reconciles confirmed broker exits before checking live entry positions. `Unconfirmed exit fills` means the broker position changed but its linked terminal orders do not prove the exact reduction. The discrepancy remains visible and blocks live entries while the position check disagrees. `RECONCILE_AUTO_CLOSE` lists the fills newly booked at close.

## Rule reference

Use the exact rule ID as the citation. Report the observed values and identify any additional evidence needed. Keep the measured condition separate from its possible cause.

| Rule | Observation and next check |
| --- | --- |
| R1_PREMIUM_IS_UNDERLYING | Target premium lies within 5% of spot. Verify the target units against the verdict. Explicit spot or underlying targets are excluded. |
| R2_HIGH_ERROR_RATE | At least three errors on the processing thread or in supplied scan metadata. Check symbol-specific logs at scan time before naming an exception. |
| R3_DEAD_OPTION_CHAIN | A failed fetch or empty chain for an option entry is critical. A warning means more than 80% of over ten rows lack a nonzero LTP. Inspect source, expiry and liquidity. |
| R4_SLOW_SCAN | Over 90 seconds elapsed since prefetch began, including queue time. Check provider latency and serialized work. |
| R5_OPTION_TYPE_MISMATCH | Review a non-index directional call or put mapping. A short call or short put can be intentional. Check side and strategy. |
| R6_PREMIUM_OUT_OF_BOUNDS | Option entry premium exceeds ₹5,000. Check units and the quoted contract. |
| R7_EXPIRED_CONTRACT | Expiry predates the IST scan date. Same-day expiry is valid for this check. |
| R8_INVERSE_TARGET_SL | Check premium ordering. A bought option expects target above entry and stop below. A sold option reverses this order. Exclude spot stops, futures and ambiguous directional legs. |
| R9_ZERO_SPOT_PRICE | Missing, invalid or non-positive underlying. Check the raw quote and fallback history. |
| R10_PIPELINE_CRASH | Unhandled prefetch or processing failure. Locate the matching traceback before assigning a cause. |
| R11_EXTREME_STRIKE_DISTANCE | Strike differs from spot by over 40%. Verify the contract text. Informational only. |
| R12_ZERO_OI_DOMINANCE | More than 85% of over ten rows have zero or missing OI. Compare the same expiry across sources. |
| R13_CROSS_EXPIRY_STRIKE_MISMATCH | Resolved contract and signal expiries differ. Check the matched option row and rollover. |
| R14_LOT_SIZE_ZERO_OR_NEGATIVE | An entry has an explicitly non-positive lot count. Verify sizing. A tranche index identifies a scaling step. |
| R15_MARGIN_EXCEEDS_CAPITAL | Reported margin exceeds twice the available capital. Check the actual margin response before asserting a rejection. |
| R17_CONFIDENCE_BELOW_THRESHOLD | Entry confidence below 50%. This diagnostic threshold does not replace strategy-specific entry gates. |
| R18_IV_PERCENTILE_MISSING_OR_STALE | A supplied IV percentile timestamp is over seven days old. Check the history source. |
| R19_MCX_AFTER_CUTOFF_TIME | Entry intent for an expiring MCX contract at or after 20:00 IST. Check the signal expiry and blocked status. Exits follow separate guards. |
| R21_GREEKS_CALCULATION_FAILED | Measured delta, theta and vega are all below 0.01 in absolute value. Check strike selection, IV, time to expiry and liquidity. |
| R23_STALE_UNDERLYING_PRICE | Four matching market-hour prices within 0.001 on the same date and expiry, excluding fallback data. Compare source timestamps. Unchanged prices alone cannot prove a feed outage. |
| R24_DATA_REJECTED | The legitimacy gate rejected the chain before processing. Inspect the score and reported issues in the pipeline log. |

## Session context

Use the recorded IST timestamp and the contract under review. `config/holidays.py` and `src/engine/time_guards.py` provide calendar and close information. Session availability does not imply entry permission.

- NSE/BSE F&O monitoring starts at 09:15. Under the revised schedule the close is 15:45, or 15:30 for the expiring index contract. The same-day entry guard starts at 14:00. The pre-open auction is outside continuous trading.
- MCX monitoring starts at 09:00. The close helper accounts for US daylight saving time. The expiry-day entry cutoff is independent of the session close.
- The dashboard marks scans stale after twice the configured NSE or MCX scan interval. Off-session gaps and intentional entry blocks are expected.

## Incident and action semantics

1. `data/sentinel/latest.jsonl` holds the latest published scan per symbol. `/api/sentinel-runs` adds session context. The health key is `sentinel_<symbol>`. Critical rules mark it DOWN, warnings mark it DEGRADED and informational findings leave it OK.
2. The bot database stores flagged scans in `sentinel_scan_runs`. Full report mode also records clean scans. Test reports are excluded. A slow scan alone and information-only findings do not create incidents.
3. `sentinel_incidents` stores assessments, triggered rules and snapshot provenance. `/api/sentinel-incidents` returns the latest 50. RULES indicates a deterministic report, including early failures and unavailable AI. AI indicates an assessment via the sentinel_diagnostic route in `src/engine/llm_enrichment.py`. Severity comes from the strongest rule.
4. The pipeline queues a Telegram notification. Queue acceptance does not confirm delivery. Ops Agent P13 tracks incident IDs in its local activity log. In protective mode it can notify Discord, try Telegram when queuing failed and use the fallback channel for critical incidents.
5. Recommend ALERT_ONLY when the cause is uncertain. Optional local actions require enabled healing and a critical diagnosis. CLEAR_CACHE removes the symbol's cached single-leg verdict. FORCE_RESCAN marks a pending request. SKIP_TRADE and PAUSE_SYMBOL stamp scan health. A successful local action is evidence only of that change. Never claim a rescan ran, a symbol stopped, an order was prevented or a position closed without separate confirmation.

## Direct Kite and cutoff diagnostics

- `EIA release schedule unavailable` blocks new Natural Gas entries when the cached schedule cannot be read. A missing optional override uses the calendar schedule. An invalid RBI announcement time blocks new BANKNIFTY entries. Event-data failures leave protective exits eligible under the normal session rules.

- Manage Direct Kite Positions tracks broker positions individually. Automatic standalone exits require an ID in `direct_kite_standalone_exit_trade_ids`. Confirmed manual option books use a separate ownership record and the shared exit evaluator. Their live gate defaults off. Missing fills hold the remaining legs and preserve protection.
- P09 checks live Natural Gas exposure at 19:40–19:59 IST on Thursday. Its restricted exit path can act on a verified, unambiguous bot-owned position. Direct Kite, mixed ownership and unresolved fills require operator review.
- P10 reports residual live exposure outside the Friday carry exemption once the affected market is closed. The revised NSE/BSE window is 15:47–16:00 IST. P10 reports the exposure for review without submitting post-close orders.
