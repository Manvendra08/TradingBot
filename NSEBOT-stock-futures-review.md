# NSEBOT stock futures strategy review

## Assessment

The strategy has a coherent research design. It screens liquid contracts after the close, ranks candidates by trend and market context, looks for reversals near support or resistance, and checks candidates again before entry. Zone-based stops, two profit targets and a midday retry are worth retaining. The review found enough issues in signal selection, order handling and replay to recommend paper validation before enabling live stock futures.

This is a synthesis of the earlier static review. The local SQLite copy inspected at the time had no stock futures records, so observed win rate, expectancy, drawdown and live fill quality were unavailable. The earlier numerical ratings were engineering judgments.

## Trade discovery

| Finding | Recommendation |
|---|---|
| The setup score awards points to any OI buildup, including buildup against the proposed direction. The five-day OI feature is read but unused in the score. | Score OI relative to LONG or SHORT. For LONG, long buildup and short covering are supportive. Short buildup and long unwinding are adverse. Mirror for SHORT. Compare a five-day confirmation rule with the existing twenty-day signal in replay. |
| Sector relative strength falls back to NIFTY relative strength, which can turn one reading into two votes. | Use distinct stock-versus-index and stock-versus-sector inputs. Treat missing sector data explicitly. Evaluate sector-versus-index alignment separately. |
| Cash candles define price levels, while execution uses a specific futures contract. The scanner does not pass the futures basis into the watchlist builder. | Apply a timestamp-aligned basis from the chosen contract to the planned entry, zones, stop and targets. Recheck the resulting geometry against the executable quote. |
| The OI calculation receives a single selected contract even though the feature is described as combined OI. Rollover can distort directional readings. | Align near- and next-month observations by trading date. Build the OI signal independently of contract selection. |
| A candle can qualify by closing in the upper or lower 35% of its range even when candle direction does not confirm the reversal. | Keep the zone-touch rule. Test whether candle direction, rejection strength, prior move and volume improve out-of-sample results before changing thresholds. |

## Entry, risk and broker execution

1. Apply a common preflight at 09:30 and 12:20. Check refreshed bans, events, MWPL, contract eligibility, current regime, usable two-sided depth and margin headroom. Missing or invalid inputs should produce an explicit hold or retry reason for a live entry. The midday path already includes more checks than the morning path.
2. Recalculate reward-to-risk and rupee exposure from an executable price. Include contract lot size, planned stop, spread, and estimated costs. For a long planned at ₹1,000 with a ₹980 stop and ₹1,030 target, a fill at ₹1,010 lowers reward-to-risk from 1.50R to 0.67R.
3. Enforce the configured daily loss, weekly loss, consecutive-loss and drawdown limits in both entry windows. Normalize units before wiring the limits in. The reviewed config uses fractions such as 0.02 for 2%, while the daily and weekly helper functions divide their inputs by 100. Evaluate limits per execution mode and preserve the ability to execute protective exits.
4. Reconcile actual broker quantities for partial, cancelled and uncertain orders. Verify emergency flatten fills, track protective GTTs as each is created, and reconcile orphan protection after a failure. Verify confirmed remaining quantity before retrying a close. [Kite order lifecycle](https://kite.trade/docs/connect/v3/orders/)
5. Keep stock futures on the normal stop, target and expiry schedule through Friday. The later policy correction supersedes the earlier recommendation to add a mandatory Friday stock futures sweep.

## Replay and validation

- Process the session in timestamp order. Morning decisions should see opening information available at that time. Subsequent bars should include stops or targets reached on the entry day.
- Model overnight gaps at the opening executable price with a stated slippage assumption. Check opening gaps before intraday stop touches. State the convention used when daily bars leave stop and target ordering ambiguous.
- Match the live watchlist gates, expiry selection and sizing. The reviewed daily replay uses dynamic lots, a fixed expiry and a fixed candidate score, while scheduled trading uses fixed lots subject to a risk cap.
- Include realistic spread, slippage, transaction costs, and rollovers. Report filled trades, rejection reasons, net expectancy, drawdown, and results by side and regime. Validate signal changes out of sample and compare replay fills with paper fills before enabling live execution.

## Scoring model to evaluate

| Factor | Proposed weight |
|---|---:|
| Daily trend and strength | 20 |
| Relative strength versus NIFTY | 15 |
| Sector strength and alignment | 15 |
| Directional OI confirmation | 20 |
| Reversal quality | 15 |
| Volume participation | 10 |
| Market regime alignment | 5 |

The earlier proposal used 85–100 for high priority, 75–84 for eligibility, 65–74 for watchlist only, and below 65 for rejection. These are research candidates. Compare them with the existing bias-by-regime matrix before adopting any thresholds.

## Rollout order

1. Keep stock futures changes in a dedicated series, separate from the urgent OCI MULTILEG safety work and existing unrelated edits.
2. Fix broker quantity reconciliation and protective-order handling. Unify entry validation and enforce the configured portfolio limits.
3. Correct the data inputs and replay before comparing ranking or reversal changes.
4. Run paper validation with the actual scheduled entry windows and execution assumptions. Use observed results to decide whether to enable live trading.
