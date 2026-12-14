# Investments Module — Design

Status: draft for approval · Date: 2026-12-10 · Owner: repo owner (self-use)

## 1. Intent and why

NSEBOT today is an intraday options/futures trading bot. The owner wants a separate,
slow-horizon **idea generator**: the bot runs two virtual ₹1 Cr portfolios — one of
**stocks**, one of **mutual funds** — each with its own investment logic, decision log
and track record. The owner studies the books and, when a call looks worth backing,
places the order **manually** at their broker. The bot never places orders.

The owner's investing style: **fundamentally good stocks with price momentum**, active
rather than buy-and-forget ("long term only looks theoretically good in today's dynamic
markets"). The mutual fund book should also be **active**. Exact rules were left to the
designer; the rules below are the designer's calls and are all config values.

## 2. Goals, non-goals, anti-goals

**Goals**
- Two independent virtual books (stocks, MF), ₹1 Cr each, judged separately against their own benchmarks.
- Capital is deployed in **5% tranches (₹5L initially), only when an opportunity is found** — never lump sum.
- If a book is still largely idle after **3 months**, deployment speeds up (rules in §5.4).
- Every decision (buy, sell, skip, veto) is logged with its inputs and a plain-English reason.
- Telegram alert per actionable decision + a monthly summary; an `/invest` dashboard page.
- Realistic simulation: brokerage, STT, stamp duty, exit loads, capital gains tax.
- A backtest exists as a sanity check, run before the forward book is trusted.

**Non-goals**
- No broker orders, no Kite order/GTT/MF order APIs, no SIP management.
- No intraday logic, no F&O, no leverage.
- No recommendations for anyone but the owner.
- No sector/thematic funds, no ELSS (3-year lock-in blocks switching), no regular plans.

**Anti-goals** (would be a failure even if it "works")
- The LLM picking stocks or funds. Deterministic rules decide; the LLM explains and may veto.
- Look-ahead or survivorship bias making the backtest look better than reality.
- So many trades a month that copying them by hand is impractical or tax-wasteful.
- Any coupling to the options paper book, live trading, or `broker_gate` safety paths.
- Scraping a source whose terms forbid automated access (NSE website terms forbid it).

## 3. Constraints

- Lives in this repo, Python, SQLite (WAL) via `src/models/schema.py` migrations (`CREATE TABLE` DDL only in `_MIGRATIONS` from `M164+`; all invest queries/ledger logic live inside `src/invest/`), FastAPI dashboard (`dashboard_server.py`), APScheduler jobs via `src/scheduler/job_runner.py`. No Streamlit.
- Engine math is authoritative; LLM output can only add a thesis or veto (same principle as `_enforce_engine_alignment`, without coupling to F&O verdict schemas).
- Runs only on trading days via a shared `is_trading_day()` helper (decoupled from `src/stockfut/`, sourced from `config/holidays.py`); no weekend alerts.
- **Data sources are not chosen yet** (see §8). Every source sits behind an interface with a fixture implementation, so the whole system runs and is tested before any real source is wired in. Any real source must be licensed or explicitly permit automated personal use.
- Separate ledger tables from `paper_trades`, `live_trades`, `multi_leg_trades`.

## 4. Approaches

| | Approach | Trade-off |
|---|---|---|
| **A (chosen)** | New `src/invest/` package: thin shared core (books, ledger, tranche engine, cost/tax sim, alerts) + `stocks/` and `mf/` strategy subpackages, each with its own tranche pool and benchmark. | Slightly more upfront structure than stocks-only; keeps the two ideas cleanly separate without duplicate code. |
| B | Stocks only now, MF later as a separate project. | Fastest to a working book; ledger shaped around stocks and likely reworked for MF (exit loads, units, NAV). |
| C | Generic pluggable strategy framework first. | Over-engineered for two strategies. Rejected. |

The owner handed the "how" to the designer; **A is the designer's call**. `src/stockfut/`
is the structural model (universe → features → setups → executor → jobs), but no code is
shared with it: stockfut is futures/leverage logic.

## 5. Shared core

### 5.1 Books
Two books: `STOCKS` and `MF`. Each starts with ₹1,00,00,000 cash on a configured start
date. Book state: cash, holdings (tax lots), realized P&L, tax paid, equity curve.

### 5.2 Ledger
Tax-lot accounting (FIFO), because capital gains depend on each lot's holding period.
Every transaction records: book, instrument, side, qty/units, price/NAV, charges,
exit load, tax, decision id. Dividends (stocks) are credited to cash; MF are growth
plans only (no dividend handling). Corporate actions adjust lots via a placeholder
source (§8): **splits** adjust quantity/cost while preserving the original acquisition
date; **bonus issues** create a separate tax lot dated on the bonus allotment date.

### 5.3 Idle cash
Undeployed cash accrues a liquid-fund return daily (rate from a placeholder source;
fallback: a fixed config rate). Shown separately so "cash return" isn't mistaken for skill.
Cash **is** the parking bucket in both books: there is no separate liquid/arbitrage holding
to model. When an alert says "move to cash", the owner parks the real money in a
liquid or arbitrage fund of their choice. **Deployed %** = holdings value / book equity.

### 5.4 Tranche engine
- Tranche size: **5% of book equity** (₹5,00,000 on the initial ₹1 Cr book). If free cash < target tranche size, tranche = free cash, provided free cash ≥ ₹2,50,000.
- Pace (normal): max **2 tranches per week per book**.
- **Acceleration** (designer's definition of "still idle"): if ≥ 90 calendar days since book start **and** deployed < 50% of book equity → accelerated mode: entry-timing requirement dropped (§6.4, §7.4), pace max **3 per week**. Exits accelerated mode when deployed ≥ 80%.
- Acceleration **never** relaxes the quality gate, momentum rank, or market regime filter. In a prolonged bear regime the book stays in cash — intended.
- Sale proceeds return to the cash pool and are redeployed as tranches through the same rules.

### 5.5 Market regime (shared signal)
Regime is **OFF** when the Nifty 500 index closes below its 200-day moving average for
5 consecutive sessions; back **ON** after 5 consecutive closes above. (Confirmation
window avoids whipsaw.) Each book reacts in its own way (§6.5, §7.5).

### 5.6 Costs and tax (all config values, verify current rates at build time)
- Stocks: brokerage ₹0 delivery (configurable), STT 0.1% buy and sell, stamp duty 0.015% on buy, exchange + SEBI + GST charges, DP charge per sell scrip. Simulated fill = next session open + 0.10% slippage.
- MF: direct plans, stamp duty 0.005% on purchase, exit load per scheme (§8), fill at the next available NAV (cut-off simplified).
- Tax: equity STCG 20% (< 12 months), equity LTCG 12.5% above ₹1.25L exemption per financial year, applied **per book** (designer's call: each book is judged as if it were the owner's only investment). Gold ETFs/MFs follow current capital-gains rules (12.5% LTCG above 12m/24m respectively, slab rate below); specified debt/liquid funds (>65% debt) are taxed at the owner's configured income slab (default 30%). To handle same-FY capital loss set-offs (§13) accurately, each book maintains a running per-FY realized gain/loss and exemption ledger: YTD tax liability is recomputed on each sale and only the **delta** is debited or credited to book cash.

### 5.7 LLM role
New `invest_thesis` path in `src/invest/` reusing the LLM transport/routing layer from
`src/engine/llm_enrichment.py` (not its F&O `_enforce_engine_alignment` path). Input: the engine's
decision plus its data. Output: a short thesis, or a **veto** with a reason from a fixed
list (governance/fraud, regulatory action, earnings-quality red flag, pending litigation,
manager/mandate change for funds, other-with-text). A vetoed instrument is not
re-proposed for 30 days. LLM failure = no thesis, decision still stands (fail-open for
explanation only; it can never create a buy).

### 5.8 Decision log and provenance
Every evaluation writes a decision row: book, type (BUY/SELL/SKIP/VETO/HOLD), instrument,
rule that fired, numeric inputs, data-source versions, LLM thesis/veto, and an input
hash following the `src/models/scan_snapshot.py` pattern.

### 5.9 Config
One JSON file `config/invest_rules.json` holding every threshold in this document, loaded
with fail-closed code defaults, following the `config/decision_matrix_loader.py` pattern.
Book on/off switches live in `config/runtime_config.py`.

## 6. Stock book — "quality momentum"

### 6.1 Universe
Nifty 500 constituents (point-in-time list, §8). Excluded:
- 20-day average traded value < ₹5 Cr
- under ASM/GSM surveillance
- promoter pledge > 25% of promoter holding

A holding that leaves the Nifty 500 is a **mandatory exit** at the next monthly review
(subject to §6.5 tax deferral).

### 6.2 Quality gate (refreshed when new quarterly results are available)
Non-financial companies must pass all:
- 3-year average ROCE > 15%
- Debt / equity < 1
- Operating cash flow positive in each of the last 3 financial years
- 3-year PAT CAGR > 0 and trailing-12-month EPS > 0

Banks / NBFCs: ROA ≥ 1%, gross NPA ≤ 5%, net NPA ≤ 2%.
Other financials (insurers, AMCs, exchanges, brokers): 3-year average ROE ≥ 15%; no D/E test.

**Point-in-time rule:** a result is usable only from its **filing date**, never its period-end date.

### 6.3 Momentum rank (monthly, first trading day)
For quality-passed stocks above their 200-day average:
`score = average( r(12-1) / vol12 , r(6-1) / vol6 )`
where `r(12-1)` is the 12-month return excluding the latest month, `r(6-1)` likewise for 6 months, and `vol12` / `vol6` are the annualized stds of daily returns over 12 and 6 months respectively. Rank descending.

### 6.4 Entry ("opportunity")
A stock is an opportunity on a daily end-of-day check when:
- it is in the current **top 20** by rank, regime is ON, it is not already held, and the book holds < 20 stocks;
- sector weight after purchase ≤ 25% of book equity;
- **timing** (dropped in accelerated mode), either:
  - **pullback:** close within 2% of its 20-day average while above its 50-day average; or
  - **breakout:** close above its 20-day high on volume ≥ 1.5× its 20-day average.

One tranche = one position. If several qualify the same day, best rank first, within pace limits.

### 6.5 Exits
- **Rank buffer:** sold when monthly rank falls below **40** (or it fails the 200-day-average filter).
- **Quality fail:** sold when it fails the gate on new results.
- **Safety stop:** close ≥ 25% below its highest close since entry (checked daily on EOD data).
- **Regime OFF:** sell lowest-ranked holdings (by latest monthly rank, or current momentum score if added mid-month) until `holdings_value / book_equity ≤ 50%` (proceeds update cash after each sale); no new entries until ON.
- **Tax deferral:** a rank-buffer or regime exit within 30 days of a lot turning 12 months old is deferred until it qualifies for LTCG. Safety-stop and quality-fail exits are never deferred.

### 6.6 Benchmark
Nifty 500 Total Return Index (source §8).

## 7. Mutual fund book — "active category rotation, friction-aware"

### 7.1 Universe
Direct-plan, growth-option, open-ended schemes in: Large Cap, Large & Mid Cap, Flexi Cap,
Mid Cap, Small Cap, Nifty 50 index, Nifty Next 50 index, a momentum index fund, Gold.
(Liquid/arbitrage parking is modelled as cash, §5.3.) Because AMFI classifies index/gold
schemes generically under Index Funds / FoFs, `MFNavSource` / `MFMetaSource` map each scheme
to a strategy category tag (`NIFTY50_INDEX`, `NEXT50_INDEX`, `MOMENTUM_INDEX`, `GOLD`).
Filters: fund age ≥ 3 years; AUM ≥ ₹1,000 Cr (small cap ≥ ₹2,000 Cr);
current fund manager tenure ≥ 2 years (index schemes exempt).

### 7.2 Category allocation (monthly)
Each equity category gets a momentum score = average of its 3, 6 and 12-month returns
(category benchmark index or category-median NAV). Target weights tilt toward higher
scores within bands:

| Category | Band |
|---|---|
| Large Cap + Nifty 50 / Next 50 index | 20–60% |
| Flexi Cap + Large & Mid Cap | 10–40% |
| Mid Cap | 0–30% |
| Small Cap | 0–25% |
| Momentum index | 0–15% |
| Gold | 0–10% |
| Cash (parking) | remainder |

**Weight formula** (designer's call):
1. Rank the six groups above (excluding cash) by momentum score; convert to a percentile `p` in [0, 1] (best = 1).
2. Raw target per group = `band_min + p × (band_max − band_min)`.
3. Equity budget `E` = 90% of book equity when regime ON, 50% when OFF (gold counts inside `E`).
4. If the raw targets sum above `E`, shrink each group's amount above its `band_min` proportionally until the sum equals `E`. If they sum below `E`, keep them as they are.
5. Cash target = 100% − sum of group targets (always ≥ 10%).

Within a group that holds two category types (e.g. Large Cap + index funds), the tranche goes to whichever single fund scores best across both (§7.3).

### 7.3 Fund selection within a category (monthly)
Score = 40% consistency (share of rolling 1-year windows over 3 years beating category
median) + 25% downside capture vs category benchmark (lower is better) + 20% 6-month
return rank + 15% expense ratio (lower better). Top fund is
the target; runner-up is tracked. Index and Gold categories pick on tracking error + expense ratio.

### 7.4 Entry ("opportunity")
A tranche goes to the category with the largest gap below its target weight, provided:
- the category's momentum score is in the top half of equity categories (**exempt if the group is currently below its `band_min` floor**, avoiding a minimum-weight deadlock) and regime is ON (gold exempt from the regime rule);
- **timing** (dropped in accelerated mode): the category has pulled back 3–10% from its 6-month high **or** closed below its 20-day average while still above its 200-day average.

The tranche buys that category's top fund.

### 7.5 Exits and switches
- **Switch** to the runner-up when the held fund has been outside its category's top quartile for 3 consecutive monthly reviews **and** the runner-up's trailing 1-year return exceeds the held fund's by more than (estimated tax + exit load on the sale, as % of value) + 1 percentage point. Only lots past their exit-load window are switched (oldest first); any remaining locked lots stay until their window clears.
- **Drawdown stop** (ignores exit load): held fund trails its category median by > 10 percentage points over 6 months.
- **Rebalancing:** underweight groups are filled by new tranches. At the monthly review, a group more than **5 percentage points above its target** is trimmed back to target, selling only units past their exit-load window, oldest lots first.
- **Regime OFF:** the equity budget drops to 50% (§7.2), so groups become overweight and are trimmed by the rule above. Proceeds go to cash.
- **Monthly trade cap:** at most **4 sells/switches** from each monthly review (drawdown stops excluded; most-overweight first, the rest wait a month). Tranche **buys** are not counted here; they are limited by the pace rule (§5.4).

### 7.6 Benchmark
Weighted blend of each held category's benchmark index at the book's actual weights,
plus a plain Nifty 500 TRI line for comparison.

## 8. Data sources — PLACEHOLDERS

Each is an interface in `src/invest/data/` with a **fixture implementation** (static
sample data in `tests/fixtures/invest/`) so the system is buildable and testable now.
Real providers are wired in later, one at a time, after terms are verified.

| Interface | Needed fields | Cadence | Free / Public-Permitted Plan |
|---|---|---|---|
| `PriceSource` (stocks) | daily OHLCV, adjusted for corporate actions | daily | **Forward only (`KiteDataClient`):** `get_historical_candles` (split/bonus-adjusted, **no** dividend adjustment or delisted stocks — unsuitable alone for unbiased backtesting). |
| `IndexSource` | Nifty 500 price + TRI, category benchmark indices | daily | **Free/permitted:** Kite `NIFTY 500` spot for §5.5 200DMA regime; AMFI/MFapi.in Direct-Growth Index & Gold MF NAVs as TRI-equivalent benchmarks (`niftyindices.com` forbids automated scraping). |
| `UniverseSource` | point-in-time Nifty 500 constituents, sector | monthly | **Manual monthly CSV:** downloaded manually from `niftyindices.com` into `data/invest/` (automated scraping prohibited by NSE/NiftyIndices terms). |
| `FundamentalsSource` | ROCE, D/E, OCF, PAT, EPS, ROA, ROE, GNPA, NNPA, **filing date** | quarterly | **Unresolved on free tier:** NSE scraping and Screener.in scraping are prohibited by terms; NSE Data & Analytics 2GB free tier is academic-only. Requires manual quarterly import, a future BSE XBRL parser, or a paid/licensed feed. |
| `SurveillanceSource` | ASM/GSM list, promoter pledge % | weekly | **BSE public / manual CSV:** low-rate personal fetch of BSE public disclosures or manual weekly CSV (NSE scraping prohibited). |
| `CorporateActionSource` | splits, bonus, dividends | daily | **BSE public flat files:** daily BSE Corporate Actions / BhavCopy CSVs (personal non-commercial use, low-rate; manual fallback). |
| `MFNavSource` | daily NAV history per scheme, scheme category | daily | **Sorted (free & permitted):** AMFI `NAVAll.txt` (daily) + `MFapi.in` (historical NAV backfill), both permitted for personal tracking. |
| `MFMetaSource` | expense ratio, AUM, exit load schedule, manager + tenure | monthly | **Partial free + curated JSON:** AMFI publishes Scheme Master, TER, and AAUM reports; exit-load schedules & manager tenure live in a curated monthly `config/mf_universe_meta.json` (no single free AMFI flat file has both). |
| `CashRateSource` | liquid fund daily return | daily | **Sorted (free & permitted):** AMFI/MFapi.in Direct-Growth Liquid/Overnight MF NAV daily return (fallback: fixed config rate). |
| `NewsSource` | company/fund news for LLM red flags | on decision | **Free RSS / low-volume:** per-instrument Google News RSS (plus optional Firecrawl query) invoked only on final BUY candidates (~2–3/week). |

Data failures are fail-closed: a missing input produces a SKIP decision with reason, never a guessed value.

## 9. Schedule (IST, trading days only)

| Job | Time | Book |
|---|---|---|
| EOD data refresh | 18:30 | both |
| Daily evaluation (entries, safety stops) + alerts | 19:00 | both |
| Monthly rank / allocation review + monthly sheet | first trading day, 19:30 | both |
| Quarterly fundamentals refresh | daily check for new filings, 20:00 | stocks |

Registered via a `register_invest_jobs(scheduler)` function, mirroring `register_stockfut_jobs`.

## 10. Outputs

**Telegram alert** (via `src/alerts/telegram_dispatcher.send_text`), one per actionable decision:
```
📈 INVEST · STOCKS · BUY
<SYMBOL> · ₹5,00,000 · ~<qty> sh @ ≈<price>
Why: rank 7/20, ROCE 24%, D/E 0.2, pullback to 20DMA
Thesis: <LLM 2-3 lines>
Book: ₹62L deployed / ₹1.04 Cr equity · tranche 12/20
```
Plus a monthly summary per book: holdings, trades this month, returns vs benchmark, cash.

**`/invest` dashboard page** with Stocks and MF tabs, following `theme.css`:
```
[ Stocks | Mutual Funds ]
Equity ₹1.04 Cr  ·  vs Nifty 500 TRI +3.2%  ·  Deployed 62%  ·  Mode: normal
[ equity curve vs benchmark ]
Holdings: name · entry · qty · P&L · days held · rank · next action
Decisions: date · type · instrument · rule · reason · thesis/veto
```

## 11. Backtest

`scripts/invest_backtest.py` replays the same engine code over history using the data
interfaces. Mandatory honesty rules:
- point-in-time universe and fundamentals (filing dates); without them, results are labelled **biased** on the report;
- same costs, tax and pace rules as the forward book;
- report CAGR, max drawdown, turnover, trades/month, and comparison to benchmark.

It is a sanity check. The forward virtual book is the real track record.

## 12. Build order

1. Core (ledger, tranche engine, cost/tax, regime, decision log, config) + MF book on fixture data, then wire real **MF** sources (`MFNavSource` via AMFI/MFapi.in + `CashRateSource` + curated `MFMetaSource`) so the MF virtual book can go live first.
2. Stock book on fixture data + alerts.
3. `/invest` dashboard page.
4. Backtest script (MF backtest can run on `MFapi.in` history; Stock backtest stays labelled **biased** until PIT fundamentals & delisted universe exist).
5. Wire Stock real data sources (`KiteDataClient`, BSE corporate actions, manual Nifty 500 CSV, and `FundamentalsSource` once a compliant free/paid source is chosen).

## 13. Left to the builder

Table schemas and migration numbering; module/file layout inside `src/invest/`; fixture
contents; exact Telegram formatting; dashboard API shapes; test structure (targeted test
files, no full-suite runs); how category benchmark indices map to categories once a
source exists.

Also builder-level calls already settled: the LLM veto applies to buys only (never to
stops or exits); "per week" means a calendar week (Mon–Sun); capital losses are set off
per current law within each book; SKIP rows are logged only for candidates that otherwise
qualified; all invest jobs ship **disabled** until a real data source is wired in.

## 14. Designer's calls to review

Everything numeric in §5–§7 (thresholds, bands, weights, pace, the 50% idle definition,
5-day regime confirmation, 25% stop, rank-40 buffer, 30-day tax deferral, per-book tax
exemption, 4-trade monthly cap) is a designer default and lives in `config/invest_rules.json`.
