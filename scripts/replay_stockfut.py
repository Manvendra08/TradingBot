"""CLI Runner for Stock Futures Historical Replay."""

from __future__ import annotations

import argparse
from copy import deepcopy
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config.stockfut_loader import load_stockfut_config
from src.fetchers.kite_fetcher import get_kite_data_client
from src.stockfut.replay import HistoricalReplayData, ReplayEngine
from src.stockfut.setups import countertrend_config
from src.stockfut.universe import UniverseBuilder

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("replay_stockfut")
IST = timezone(timedelta(hours=5, minutes=30))


def run_live_3h_ab(capital: float, days: int, max_symbols: int) -> None:
    """Fetch cash daily + 60m candles from Kite and compare Strategy A (09:30) vs B (12:20 3H)."""
    cfg = load_stockfut_config()
    client = get_kite_data_client()
    now_dt = datetime.now(IST)
    universe = UniverseBuilder(cfg=cfg, kite_client=client).build_universe(asof=now_dt.date(), capital=capital)
    if max_symbols > 0:
        universe = universe[:max_symbols]

    from_day = now_dt - timedelta(days=max(120, days + 90))
    from_60m = now_dt - timedelta(days=days)
    nifty_tok = client.resolve_instrument_token("NIFTY") or 256265
    def _fmt_date(val) -> str:
        return val.strftime("%Y-%m-%d") if hasattr(val, "strftime") else str(val)[:10]

    index_daily = [
        {**b, "date": _fmt_date(b["date"])}
        for b in client.get_historical_candles(nifty_tok, interval="day", from_date=from_day, to_date=now_dt)
    ]

    daily_map = {}
    h60_map = {}
    lot_sizes = {}
    for c in universe:
        tok = client.resolve_instrument_token(c.symbol)
        if not tok:
            continue
        d_bars = client.get_historical_candles(tok, interval="day", from_date=from_day, to_date=now_dt)
        m_bars = client.get_historical_candles(tok, interval="60minute", from_date=from_60m, to_date=now_dt)
        if not d_bars or not m_bars:
            continue
        daily_map[c.symbol] = [{**b, "date": _fmt_date(b["date"])} for b in d_bars]
        h60_map[c.symbol] = m_bars
        lot_sizes[c.symbol] = c.lot_size
        time.sleep(0.05)

    res = ReplayEngine(cfg=cfg, capital=capital).run_replay_3h_ab(
        symbol_daily_data=daily_map,
        symbol_60m_data=h60_map,
        lot_sizes=lot_sizes,
        index_daily=index_daily,
        start_idx=max(30, len(index_daily) - days),
    )
    a, b = res["strategy_a"], res["strategy_b"]
    log.info(
        "Strategy A (09:30): trades=%d, win=%.1f%%, exp=%.3fR, net=₹%.0f, drift_missed=%d",
        a.total_trades, a.net_positive_rate, a.expectancy_r, a.net_pnl, res["drift_missed_by_a"],
    )
    log.info(
        "Strategy B (12:20 3H): trades=%d, win=%.1f%%, exp=%.3fR, net=₹%.0f | b_beats_a=%s (Δ=%.3fR)",
        b.total_trades, b.net_positive_rate, b.expectancy_r, b.net_pnl, res["b_beats_a"], res["delta_expectancy_r"],
    )


def run_historical_comparison(
    candles: Path, exclusions: Path | None, capital: float, start: str | None, end: str | None,
) -> None:
    """Compare policies on the same recorded historical tape using no broker calls."""
    with candles.open(encoding="utf-8-sig") as stream:
        records = dict(json.loads(line) for line in stream if line.strip())
    excluded = json.loads(exclusions.read_text(encoding="utf-8-sig")) if exclusions else None
    data = HistoricalReplayData.from_records(records, exclusions=excluded)
    current = load_stockfut_config()
    previous = deepcopy(current)
    for label, regime in (("BULL", "RISK_OFF"), ("BEAR", "RISK_ON")):
        previous["matrix_permissions"][label][regime] = None
        direction = "SHORT" if label == "BEAR" else "LONG"
        previous["matrix_permissions"]["STRONG_" + label][regime] = {"side": direction, "min_score": 80}
    policies = {
        "prior_thresholds": previous,
        "active_90": current,
        "shadow": countertrend_config(current),
        **{f"active_90_drift_{drift:.2f}": {**current, "entry_max_drift_atr": drift} for drift in (0.30, 0.45, 0.60)
           if drift != current.get("entry_max_drift_atr")},
    }
    if data.mwpl:
        policies.update(
            {f"active_90_mwpl_{threshold:.0f}": {**current, "mwpl_max_pct": threshold}
             for threshold in (70.0, 80.0) if threshold != current.get("mwpl_max_pct")}
        )

    for policy, cfg in policies.items():
        result = ReplayEngine(cfg=cfg, capital=capital).run_historical(data, start=start, end=end)
        print(json.dumps({
            "policy": policy,
            **result.funnel,
            "net_pnl": result.net_pnl,
            "transaction_costs": result.total_costs,
            "realized_drawdown_including_end_marks": result.max_drawdown,
            "long_net_pnl": result.long_stats.get("net_pnl", 0.0),
            "short_net_pnl": result.short_stats.get("net_pnl", 0.0),
        }))

    log.info(
        "Replay inputs: %d symbols, %d recorded regimes, VIX=%s, MWPL=%s, "
        "exclusions=%s, capital=%.0f. Entry uses a next-session open and a synthetic tick spread. "
        "No order book, midday retry, broker margin, or live loss-limit simulation.",
        len(data.cash), len(data.regimes), bool(data.vix), bool(data.mwpl), bool(exclusions), capital,
    )
    if data.auxiliary_oi:
        log.info("Some later contracts supply OI only because their expiry and lot size were not archived")
    if not data.mwpl:
        log.info("MWPL sensitivity was skipped because the capture has no historical MWPL")


def main() -> None:
    parser = argparse.ArgumentParser(description="Stock Futures Replay Harness")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--history", type=Path, help="Replay a JSONL capture with index and per-symbol futures history")
    mode.add_argument("--ab-3h", action="store_true", help="Run 60d Kite cash 60m A/B test (09:30 vs 12:20 3H)")
    parser.add_argument("--exclusions", type=Path, help="Optional historical date-to-symbol exclusions JSON")
    parser.add_argument("--capital", type=float, help="Initial capital in INR")
    parser.add_argument("--start", type=str, help="Start date (YYYY-MM-DD)")
    parser.add_argument("--end", type=str, help="End date (YYYY-MM-DD)")
    parser.add_argument("--days", type=int, default=60, help="Lookback days for --ab-3h")
    parser.add_argument("--max-symbols", type=int, default=40, help="Max symbols for --ab-3h (0=all)")
    args = parser.parse_args()
    capital = args.capital if args.capital is not None else float(load_stockfut_config()["capital_reference"])
    if capital <= 0:
        parser.error("--capital must be positive")

    if args.ab_3h:
        run_live_3h_ab(capital=capital, days=args.days, max_symbols=args.max_symbols)
        return

    try:
        for value in (args.start, args.end):
            if value:
                datetime.strptime(value, "%Y-%m-%d")
        run_historical_comparison(args.history, args.exclusions, capital, args.start, args.end)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        parser.error(f"Invalid replay input: {exc}")


if __name__ == "__main__":
    main()
