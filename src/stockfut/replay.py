"""Stock Futures Replay & Backtesting Engine.
Implements Section 3 & Task 11:
- Operates on daily bars without lookahead.
- Entry at next day's open + spread & drift slippage.
- If day's range contains both SL and Target, assumes STOP HIT FIRST.
- Gaps beyond SL fill at open, not at SL.
- Calculates exact Indian derivative friction via src.engine.accounting.
- Reports expectancy in R, net-positive win rate, per-side stats, worst gap loss, and funnel.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

_IST = timezone(timedelta(hours=5, minutes=30))

from config.holidays import NSE_STATIC_BY_YEAR
from config.stockfut_loader import (
    get_stockfut_risk_budget_fraction,
    load_stockfut_config,
    load_stockfut_sectors,
)
from src.engine.accounting import calculate_transaction_costs
from src.engine.capital_allocator import calculate_future_lots, split_lots
from src.engine.trade_plan import calculate_future_sl_target
from src.stockfut.exits import evaluate_future_exit
from src.stockfut.features import compute_atr, compute_ema, compute_features, market_regime, merge_combined_oi
from src.stockfut.levels import build_zones, prior_thesis_level
from src.stockfut.portfolio_risk import check_entry
from src.stockfut.setups import (
    bias_label,
    build_watchlist,
    calculate_setup_score,
    estimated_trade_cost,
    is_daily_reversal,
    matrix_permission,
    open_check,
    stock_bias,
    WatchRow,
)
from src.stockfut.universe import Contract

log = logging.getLogger("stockfut.replay")


def _replay_contract_expiry(scan_date: str) -> str:
    """Use historical monthly expiry rules when a contract master is unavailable."""
    from calendar import monthrange
    from datetime import date, timedelta
    from config.holidays import get_nse_holidays

    day = date.fromisoformat(scan_date[:10])

    def _monthly(y: int, m: int) -> date:
        expiry = date(y, m, monthrange(y, m)[1])
        weekday = 1 if (y, m) >= (2025, 9) else 3
        expiry -= timedelta(days=(expiry.weekday() - weekday) % 7)
        holidays = get_nse_holidays(y)
        while expiry.weekday() >= 5 or expiry in holidays:
            expiry -= timedelta(days=1)
        return expiry

    expiry = _monthly(day.year, day.month)
    if day >= expiry:
        year, month = (day.year + 1, 1) if day.month == 12 else (day.year, day.month + 1)
        expiry = _monthly(year, month)
    return expiry.isoformat()


def _historical_sessions(start: date, end: date) -> int:
    """Use the bundled exchange calendar without refreshing it over the network."""
    n = 0
    day = start + timedelta(days=1)
    while day <= end:
        if day.weekday() < 5 and day not in NSE_STATIC_BY_YEAR.get(day.year, ()):
            n += 1
        day += timedelta(days=1)
    return n


def aggregate_nse_3h_sessions(candles_60m: List[Dict[str, Any]]) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """
    Aggregate NSE 60-minute candles by date into two session 3H buckets:
    - "morning": 09:15-12:15 IST (bars starting at hour 9, 10, 11)
    - "afternoon": 12:15-15:15 IST (bars starting at hour 12, 13, 14)
    """
    by_date_buckets: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    for c in candles_60m:
        dt_val = c.get("date")
        if isinstance(dt_val, str):
            try:
                dt_obj = datetime.fromisoformat(dt_val.replace("Z", "+00:00"))
            except Exception:
                continue
        elif isinstance(dt_val, datetime):
            dt_obj = dt_val
        else:
            continue

        if dt_obj.tzinfo is not None:
            dt_obj = dt_obj.astimezone(_IST)
        d_str = dt_obj.strftime("%Y-%m-%d")
        hr = dt_obj.hour

        bucket = "morning" if 9 <= hr <= 11 else ("afternoon" if 12 <= hr <= 14 else None)
        if not bucket:
            continue
        by_date_buckets.setdefault(d_str, {}).setdefault(bucket, []).append(c)

    out: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for d_str, buckets in by_date_buckets.items():
        out[d_str] = {}
        for bname, bars in buckets.items():
            if not bars:
                continue
            out[d_str][bname] = {
                "open": float(bars[0]["open"]),
                "high": max(float(b["high"]) for b in bars),
                "low": min(float(b["low"]) for b in bars),
                "close": float(bars[-1]["close"]),
                "volume": sum(float(b.get("volume", 0)) for b in bars),
            }
    return out


@dataclass
class ReplayTrade:
    symbol: str
    side: str
    entry_date: str
    exit_date: str
    entry_price: float
    exit_price: float
    lots: int
    lot_size: int
    sl: float
    t1: float
    t2: float
    exit_rule: str
    gross_pnl: float
    net_pnl: float
    tx_costs: float
    pnl_r: float
    days_held: int


@dataclass
class ReplayReport:
    total_trades: int = 0
    wins: int = 0
    losses: int = 0
    net_positive_rate: float = 0.0
    expectancy_r: float = 0.0
    gross_pnl: float = 0.0
    net_pnl: float = 0.0
    total_costs: float = 0.0
    max_drawdown: float = 0.0
    worst_single_gap_loss: float = 0.0
    long_stats: Dict[str, Any] = field(default_factory=dict)
    short_stats: Dict[str, Any] = field(default_factory=dict)
    funnel: Dict[str, int] = field(default_factory=dict)
    trades: List[ReplayTrade] = field(default_factory=list)


@dataclass(frozen=True)
class HistoricalFuture:
    tradingsymbol: str
    expiry: date
    lot_size: int
    daily: List[Dict[str, Any]]


@dataclass(frozen=True)
class HistoricalReplayData:
    """Daily cash, contract and regime snapshots captured independently of replay."""

    index: List[Dict[str, Any]]
    vix: List[Dict[str, Any]]
    cash: Dict[str, List[Dict[str, Any]]]
    futures: Dict[str, List[HistoricalFuture]]
    regimes: Dict[str, str] = field(default_factory=dict)
    exclusions: Dict[str, List[str]] = field(default_factory=dict)
    mwpl: Dict[str, Dict[str, float]] = field(default_factory=dict)
    auxiliary_oi: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)

    @classmethod
    def from_records(
        cls, records: Dict[str, Any], exclusions: Optional[Dict[str, List[str]]] = None,
    ) -> HistoricalReplayData:
        def candles(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            return sorted(
                ({**row, "date": date.fromisoformat(str(row["date"])[:10]).isoformat()} for row in rows),
                key=lambda row: row["date"],
            )

        cash: Dict[str, List[Dict[str, Any]]] = {}
        futures: Dict[str, List[HistoricalFuture]] = {}
        auxiliary_oi: Dict[str, List[Dict[str, Any]]] = {}
        reserved = {"index", "vix", "dates", "mwpl"}
        for symbol, item in records.items():
            if symbol in reserved:
                continue
            cash[symbol] = candles(item["cash"])
            if "contracts" in item:
                futures[symbol] = [
                    HistoricalFuture(
                        contract["tradingsymbol"], date.fromisoformat(contract["expiry"]),
                        int(contract["lot_size"]), candles(contract["daily"]),
                    )
                    for contract in item["contracts"]
                ]
            else:
                # Older captures have metadata for the near leg only. The
                # second leg can corroborate OI, but is never traded by proxy.
                expiry = date.fromisoformat(item["expiry"])
                legs = item["fut"]
                futures[symbol] = [HistoricalFuture(
                    f"{symbol}:{expiry}", expiry, int(item["lot"]), candles(legs[0]),
                )] if legs else []
                if len(legs) > 1:
                    auxiliary_oi[symbol] = candles(legs[1])
            futures[symbol].sort(key=lambda contract: contract.expiry)
            if any(c.lot_size <= 0 for c in futures[symbol]):
                raise ValueError(f"Invalid futures lot size for {symbol}")
        index = candles(records["index"])
        if not index or not cash or not any(futures.values()):
            raise ValueError("Historical replay requires index, cash and futures candles")
        return cls(
            index=index, vix=candles(records.get("vix", [])), cash=cash, futures=futures,
            regimes=records.get("dates", {}), exclusions=exclusions or {},
            mwpl=records.get("mwpl", {}), auxiliary_oi=auxiliary_oi,
        )


class ReplayEngine:
    """Deterministic Replay Engine for Stock Futures."""

    def __init__(self, cfg: Optional[Dict[str, Any]] = None, capital: float = 10000000.0, gap_slippage_bps: float = 5.0):
        self.cfg = cfg or load_stockfut_config()
        self.capital = capital
        self.gap_slippage_bps = float(gap_slippage_bps)
        self.sector_map = load_stockfut_sectors()

    @staticmethod
    def _close_pos_record(
        pos: Dict[str, Any],
        exit_p: float,
        exit_date: str,
        d_idx: int,
        exit_rule: str,
    ) -> ReplayTrade:
        pos_lots = pos["remaining_lots"]
        size = pos["lot_size"]
        entry_p = pos["entry_price"]
        side = pos["side"]
        sym = pos["symbol"]

        gross_pnl = (exit_p - entry_p) * size * pos_lots if side == "LONG" else (entry_p - exit_p) * size * pos_lots
        tx = calculate_transaction_costs(
            option_type="FUT",
            side=side,
            entry_premium=0.0,
            entry_underlying=entry_p,
            exit_premium=0.0,
            exit_underlying=exit_p,
            lot_size=size,
            lots=pos_lots,
            symbol=sym,
            entry_date=date.fromisoformat(pos["entry_date"]),
            exit_date=date.fromisoformat(exit_date),
            include_entry_brokerage=pos.get("status") != "PARTIAL",
        )
        net_pnl = gross_pnl - tx
        initial_risk = pos["sl_distance"] * size * pos_lots
        pnl_r = round(net_pnl / initial_risk, 2) if initial_risk > 0 else 0.0
        return ReplayTrade(
            symbol=sym,
            side=side,
            entry_date=pos["entry_date"],
            exit_date=exit_date,
            entry_price=entry_p,
            exit_price=exit_p,
            lots=pos_lots,
            lot_size=size,
            sl=pos["sl"],
            t1=pos["t1"],
            t2=pos["t2"],
            exit_rule=exit_rule,
            gross_pnl=round(gross_pnl, 2),
            net_pnl=round(net_pnl, 2),
            tx_costs=round(tx, 2),
            pnl_r=pnl_r,
            days_held=d_idx - pos["entry_idx"],
        )

    @staticmethod
    def _prepare_day_features(
        symbol_daily_data: Dict[str, List[Dict[str, Any]]],
        index_daily: Optional[List[Dict[str, Any]]],
        curr_date: str,
    ) -> Tuple[str, Dict[str, Tuple[List[Dict[str, Any]], Dict[str, Any]]]]:
        """Compute market regime and cross-universe features up to `curr_date` without lookahead."""
        idx_slice: List[Dict[str, Any]] = []
        regime = "NEUTRAL"
        if index_daily:
            idx_slice = [b for b in index_daily if b["date"] <= curr_date]
            if len(idx_slice) >= 50:
                regime = market_regime(index_daily=idx_slice)

        histories: Dict[str, List[Dict[str, Any]]] = {}
        univ_20d_rets: List[float] = []
        for sym, bars in symbol_daily_data.items():
            h = [b for b in bars if b["date"] <= curr_date]
            if len(h) < 25:
                continue
            histories[sym] = h
            c0, c1 = float(h[-20]["close"]), float(h[-1]["close"])
            univ_20d_rets.append((c1 - c0) / c0 * 100.0 if c0 > 0 else 0.0)

        out: Dict[str, Tuple[List[Dict[str, Any]], Dict[str, Any]]] = {}
        for sym, h in histories.items():
            feat = compute_features(
                sym,
                h,
                index_daily=idx_slice or None,
                universe_20d_returns=univ_20d_rets or None,
            )
            if feat:
                out[sym] = (h, feat)
        return regime, out

    def _step_exits(
        self,
        open_positions: List[Dict[str, Any]],
        symbol_daily_data: Dict[str, List[Dict[str, Any]]],
        curr_date: str,
        prev_date: str,
        d_idx: int,
        trades: List[ReplayTrade],
        phase: str = "ALL",
        skip_entered_today: bool = False,
        historical: Optional[HistoricalReplayData] = None,
        previous_regime: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        remaining_positions: List[Dict[str, Any]] = []
        try:
            now_dt = datetime.strptime(curr_date, "%Y-%m-%d").replace(
                hour=9 if phase == "OPEN" else 15,
                minute=30 if phase == "OPEN" else 25,
                tzinfo=_IST,
            )
        except Exception:
            now_dt = None

        slip = max(0.0, self.gap_slippage_bps) / 10000.0

        for pos in open_positions:
            sym = pos["symbol"]
            sym_bars = symbol_daily_data.get(pos.get("tradingsymbol", sym), [])
            curr_bar = next((b for b in sym_bars if b["date"] == curr_date), None)
            thesis_bars = historical.cash.get(sym, []) if historical else sym_bars
            prev_bar = next((b for b in thesis_bars if b["date"] == prev_date), None)

            if not curr_bar:
                remaining_positions.append(pos)
                continue

            entered_today = pos.get("entry_date") == curr_date
            if phase == "OPEN":
                # Only evaluate opening gap-through SL and prior-day THESIS_BREAK before morning entries.
                if entered_today:
                    remaining_positions.append(pos)
                    continue
                open_px = float(curr_bar["open"])
                market_snapshot = {
                    "price": open_px,
                    "open": open_px,
                    "high": open_px,
                    "low": open_px,
                    "atr": pos["atr"],
                }
                history = [bar for bar in thesis_bars if bar["date"] <= prev_date]
                dec = evaluate_future_exit(
                    trade=pos,
                    market=market_snapshot,
                    last_daily_bar=prev_bar,
                    daily_support_level=prior_thesis_level(
                        history, str(pos["side"]), compute_atr(history[:-1], 14) or pos["atr"]
                    ),
                    now=now_dt,
                    cfg=self.cfg,
                    **({"session_counter": _historical_sessions, "regime": previous_regime} if historical else {}),
                )
                open_rules = (
                    ("GAP_THROUGH", "THESIS_BREAK", "TRAIL", "TIME_STOP", "EXPIRY", "HARD_STOP")
                    if historical else ("GAP_THROUGH", "THESIS_BREAK")
                )
                if dec and dec.action == "EXIT_ALL" and dec.rule in open_rules:
                    is_long = str(pos.get("side", "LONG")).upper() == "LONG"
                    exit_p = open_px * (1.0 - slip if is_long else 1.0 + slip)
                    trades.append(self._close_pos_record(pos, exit_p, curr_date, d_idx, dec.rule))
                else:
                    if historical and dec and dec.action == "TIGHTEN_SL" and dec.new_sl:
                        pos["sl"] = dec.new_sl
                    remaining_positions.append(pos)
                continue

            # phase == "EOD" or "ALL"
            if entered_today and skip_entered_today:
                remaining_positions.append(pos)
                continue

            bar_for_eval = curr_bar
            open_px = float(bar_for_eval.get("open", curr_bar["open"]))
            market_snapshot = {
                "price": float(bar_for_eval.get("close", curr_bar["close"])),
                "open": float(pos["entry_price"]) if entered_today else open_px,
                "high": float(bar_for_eval.get("high", curr_bar["high"])),
                "low": float(bar_for_eval.get("low", curr_bar["low"])),
                "atr": pos["atr"],
            }
            dec = evaluate_future_exit(
                trade=pos,
                market=market_snapshot,
                last_daily_bar=None if (phase == "EOD" or entered_today) else prev_bar,
                now=now_dt,
                cfg=self.cfg,
                evaluate_gap=not entered_today,
                **({"session_counter": _historical_sessions} if historical else {}),
            )
            if dec and dec.action == "EXIT_ALL":
                if dec.rule == "GAP_THROUGH":
                    is_long = str(pos.get("side", "LONG")).upper() == "LONG"
                    exit_p = open_px * (1.0 - slip if is_long else 1.0 + slip)
                elif dec.rule == "HARD_STOP":
                    exit_p = pos["sl"]
                elif dec.rule == "T2_HIT":
                    exit_p = pos["t2"]
                else:
                    exit_p = float(bar_for_eval.get("close", curr_bar["close"]))
                trades.append(self._close_pos_record(pos, exit_p, curr_date, d_idx, dec.rule))
            elif dec and dec.action == "PARTIAL_T1":
                t1_lots = int(pos.get("t1_lots") or 1)
                t1_rec = {**pos, "remaining_lots": t1_lots, "lots": t1_lots}
                trades.append(self._close_pos_record(t1_rec, pos["t1"], curr_date, d_idx, "T1_HIT"))
                pos["status"] = "PARTIAL"
                pos["remaining_lots"] = pos["t2_lots"]
                pos["remaining_qty"] = pos["t2_lots"] * pos["lot_size"]
                if dec.new_sl:
                    pos["sl"] = dec.new_sl
                remaining_positions.append(pos)
            elif dec and dec.action == "TIGHTEN_SL":
                if dec.new_sl:
                    pos["sl"] = dec.new_sl
                remaining_positions.append(pos)
            else:
                remaining_positions.append(pos)
        return remaining_positions

    def _build_report(self, trades: List[ReplayTrade], funnel: Dict[str, int]) -> ReplayReport:
        total = len(trades)
        wins = sum(1 for t in trades if t.net_pnl > 0)
        losses = sum(1 for t in trades if t.net_pnl <= 0)
        win_rate = (wins / total * 100.0) if total > 0 else 0.0
        exp_r = (sum(t.pnl_r for t in trades) / total) if total > 0 else 0.0
        gross = sum(t.gross_pnl for t in trades)
        net = sum(t.net_pnl for t in trades)
        costs = sum(t.tx_costs for t in trades)

        equity_curve = [self.capital]
        for t in trades:
            equity_curve.append(equity_curve[-1] + t.net_pnl)
        peak = self.capital
        max_dd = 0.0
        for eq in equity_curve:
            if eq > peak:
                peak = eq
            dd = peak - eq
            if dd > max_dd:
                max_dd = dd

        gap_losses = [t.net_pnl for t in trades if t.exit_rule == "GAP_THROUGH"]
        worst_gap = min(gap_losses) if gap_losses else 0.0

        long_trades = [t for t in trades if t.side == "LONG"]
        short_trades = [t for t in trades if t.side == "SHORT"]

        def side_stats(sub: List[ReplayTrade]) -> Dict[str, Any]:
            c = len(sub)
            w = sum(1 for t in sub if t.net_pnl > 0)
            return {
                "trades": c,
                "win_rate": round(w / c * 100.0, 1) if c > 0 else 0.0,
                "expectancy_r": round(sum(t.pnl_r for t in sub) / c, 2) if c > 0 else 0.0,
                "net_pnl": round(sum(t.net_pnl for t in sub), 2),
            }

        return ReplayReport(
            total_trades=total,
            wins=wins,
            losses=losses,
            net_positive_rate=round(win_rate, 1),
            expectancy_r=round(exp_r, 3),
            gross_pnl=round(gross, 2),
            net_pnl=round(net, 2),
            total_costs=round(costs, 2),
            max_drawdown=round(max_dd, 2),
            worst_single_gap_loss=round(worst_gap, 2),
            long_stats=side_stats(long_trades),
            short_stats=side_stats(short_trades),
            funnel=funnel,
            trades=trades,
        )

    def _build_historical_scan(
        self, data: HistoricalReplayData, day: str, open_symbols: set[str],
    ) -> Tuple[str, List[WatchRow]]:
        today = date.fromisoformat(day)
        start = (today - timedelta(days=120)).isoformat()
        index = [b for b in data.index if start <= b["date"] <= day]
        contracts: List[Contract] = []
        history: Dict[str, List[Dict[str, Any]]] = {}
        basis: Dict[str, float] = {}
        combined: Dict[str, List[Optional[int]]] = {}
        daily_exclusions = set(data.exclusions.get(day, []))
        daily_mwpl = data.mwpl.get(day, {})
        min_sessions = int(self.cfg.get("min_sessions_to_expiry_near", 1))
        min_oi = float(self.cfg.get("min_oi_value_cr", 50)) * 10_000_000
        mwpl_max = float(self.cfg.get("mwpl_max_pct", 80))
        whitelist = {s.upper() for s in self.cfg.get("whitelist", [])}

        for sym, futures in data.futures.items():
            if (sym in daily_exclusions or daily_mwpl.get(sym, 0) >= mwpl_max
                    or (whitelist and sym.upper() not in whitelist)):
                continue
            cash = [bar for bar in data.cash[sym] if start <= bar["date"] <= day]
            if len(cash) < 25 or cash[-1]["date"] != day:
                continue
            # Contract chains in a snapshot can include contracts first listed
            # after this scan date. Only consider contracts that traded by day.
            active = [
                future for future in futures
                if future.expiry >= today and future.daily and future.daily[0]["date"] <= day
            ]
            if not active:
                continue
            selected = next(
                (
                    f for f in active
                    if (
                        f.expiry >= today
                        if min_sessions <= 0
                        else (f.expiry > today and max(0, _historical_sessions(today, f.expiry) - 1) >= min_sessions)
                    )
                ),
                None,
            )
            if selected is None:
                continue
            sessions = _historical_sessions(today, selected.expiry)
            futures_close = next((bar for bar in reversed(selected.daily) if bar["date"] == day), None)
            if not futures_close:
                continue
            close = float(futures_close["close"])
            cash_close = float(cash[-1]["close"])
            if close <= 0 or cash_close <= 0 or float(futures_close.get("oi") or 0) * close < min_oi:
                continue
            contracts.append(Contract(sym, selected.tradingsymbol, selected.expiry.isoformat(), selected.lot_size, sessions))
            history[sym] = cash
            basis[sym] = round(close - cash_close, 2)
            legs = [future.daily for future in active[:2]]
            if len(legs) == 1 and sym in data.auxiliary_oi:
                legs.append(data.auxiliary_oi[sym])
            combined[sym] = merge_combined_oi(cash, legs) if len(legs) == 2 else [None] * len(cash)

        from src.stockfut.features import build_sector_peer_returns

        peer_returns = build_sector_peer_returns(history, self.sector_map)
        returns = [
            (float(bars[-1]["close"]) / float(bars[-20]["close"]) - 1.0) * 100.0
            for bars in history.values() if float(bars[-20]["close"]) > 0
        ]
        features = {}
        for sym, cash in history.items():
            feat = compute_features(
                sym, cash, index_daily=index, universe_20d_returns=returns,
                combined_oi_daily=combined[sym], sector_peer_return_20d=peer_returns.get(sym),
            )
            if feat:
                features[sym] = feat
        vix = [b for b in data.vix if b["date"] <= day][-2:]
        vix_close = vix[-1]["close"] if vix and vix[-1]["date"] == day else None
        vix_change = None
        if vix_close is not None and len(vix) == 2 and vix[0]["close"] > 0:
            vix_change = (vix_close / vix[0]["close"] - 1.0) * 100.0
        above = sum(feat["close"] > feat["ema50"] for feat in features.values())
        regime = data.regimes.get(day) or market_regime(
            index_daily=index,
            universe_breadth_pct_above_ema50=(above / len(features) * 100.0) if features else None,
            vix_value=vix_close,
            vix_change_pct=vix_change,
        )
        return regime, build_watchlist(
            universe=contracts,
            features_map=features,
            zones_map={sym: build_zones(history[sym], atr=feat["atr14"]) for sym, feat in features.items()},
            regime=regime,
            asof_date=day,
            cfg=self.cfg,
            capital=self.capital,
            daily_candles_map=history,
            live_basis_map=basis,
            exclude_symbols=open_symbols,
            persist=False,
        )

    def _fill_open_rows(
        self, rows: List[WatchRow], bars: Dict[str, List[Dict[str, Any]]], day: str,
        idx: int, positions: List[Dict[str, Any]], funnel: Dict[str, int],
        historical: Optional[HistoricalReplayData] = None,
    ) -> None:
        cap = self.capital * get_stockfut_risk_budget_fraction(self.cfg) * float(self.cfg.get("max_risk_multiplier", 1.25))
        trading_day = date.fromisoformat(day)
        min_sessions = int(self.cfg.get("min_sessions_to_expiry_near", 1))
        for row in rows:
            key = row.tradingsymbol if historical else row.symbol
            bar = next((b for b in bars.get(key, []) if b["date"] == day), None)
            if not bar:
                continue
            if historical and (
                row.symbol in historical.exclusions.get(day, [])
                or any(pos["symbol"] == row.symbol for pos in positions)
                or _historical_sessions(trading_day, date.fromisoformat(row.expiry)) < min_sessions
            ):
                continue
            price = float(bar["open"])
            quote = {"price": price, "bid": price - 0.05, "ask": price + 0.05}
            atr = float(row.atr or abs(row.planned_entry - row.sl))
            ok, _ = open_check(
                row, quote=quote, atr=atr, cfg=self.cfg,
                max_drift_atr=float(self.cfg.get("entry_max_drift_atr", 0.6)),
                max_spread_pct=float(self.cfg.get("max_spread_pct", 0.10)),
                hard_max_spread_pct=float(self.cfg.get("hard_max_spread_pct", 0.20)),
                max_spread_sl_ratio=float(self.cfg.get("max_spread_sl_ratio", 0.10)),
                min_r_multiple=float(self.cfg.get("open_min_r_multiple", self.cfg.get("midday_min_r_multiple", 1.25))),
                asof=None if historical else trading_day, min_sessions_near=min_sessions,
                mwpl_dict=historical.mwpl.get(day) if historical else None,
                mwpl_max=float(self.cfg.get("mwpl_max_pct", 80)),
            )
            if not ok:
                continue
            funnel["open_check_pass"] += 1
            fill = quote["ask"] if row.side == "LONG" else quote["bid"]
            sl_dist = abs(fill - row.sl)
            risk = sl_dist * row.lots * row.lot_size + estimated_trade_cost(row, fill, row.sl)
            if risk > cap:
                continue
            candidate = dict(symbol=row.symbol, side=row.side, lots=row.lots, lot_size=row.lot_size, entry_price=fill)
            ok, _ = check_entry(
                candidate, positions, equity=self.capital, cfg=self.cfg, sector_map=self.sector_map,
                respect_halts=False,
            )
            if not ok:
                continue
            t1_lots, t2_lots = split_lots(row.lots)
            positions.append(dict(
                **candidate, tradingsymbol=key, expiry=row.expiry, entry_date=day, entry_time=day,
                entry_idx=idx, remaining_lots=row.lots, t1_lots=t1_lots, t2_lots=t2_lots,
                remaining_qty=row.lots * row.lot_size, sl=row.sl, t1=row.t1, t2=row.t2,
                sl_distance=sl_dist, atr=atr, status="OPEN",
            ))
            funnel["filled"] += 1
            if historical:
                funnel[f"filled_{row.side.lower()}"] += 1

    def run_historical(
        self, data: HistoricalReplayData, start: Optional[str] = None, end: Optional[str] = None,
    ) -> ReplayReport:
        """Run an offline, next-session futures replay on dated snapshots."""
        start = start or min(data.regimes, default=data.index[0]["date"])
        end = end or data.index[-1]["date"]
        days = sorted({bar["date"] for bar in data.index if start <= bar["date"] <= end})
        if not days:
            raise ValueError("The replay dates do not overlap the index history")
        execution_bars = {
            contract.tradingsymbol: contract.daily
            for futures in data.futures.values() for contract in futures
        }
        scan_days = data.regimes.keys() if data.regimes else set(days)
        positions: List[Dict[str, Any]] = []
        trades: List[ReplayTrade] = []
        armed: List[WatchRow] = []
        funnel = dict(scans=0, selected_long=0, selected_short=0,
                      open_check_pass=0, filled=0, filled_long=0, filled_short=0, end_marks=0)
        prev = days[0]
        regime = None
        for idx, day in enumerate(days):
            positions = self._step_exits(
                positions, execution_bars, day, prev, idx, trades, phase="OPEN",
                historical=data, previous_regime=regime,
            )
            self._fill_open_rows(armed, execution_bars, day, idx, positions, funnel, historical=data)
            positions = self._step_exits(
                positions, execution_bars, day, prev, idx, trades, phase="EOD", historical=data,
            )
            armed = []
            if day in scan_days:
                regime, armed = self._build_historical_scan(data, day, {p["symbol"] for p in positions})
                funnel["scans"] += 1
                for row in armed:
                    funnel[f"selected_{row.side.lower()}"] += 1
            prev = day
        for pos in positions:
            last = next(
                b for b in reversed(execution_bars[pos["tradingsymbol"]]) if b["date"] <= days[-1]
            )
            trades.append(self._close_pos_record(pos, float(last["close"]), days[-1], len(days) - 1, "END_MARK"))
            funnel["end_marks"] += 1
        return self._build_report(trades, funnel)

    def run_replay(
        self,
        symbol_daily_data: Dict[str, List[Dict[str, Any]]],
        lot_sizes: Dict[str, int],
        index_daily: Optional[List[Dict[str, Any]]] = None,
        start_idx: int = 60,
    ) -> ReplayReport:
        """
        Run backtest across all symbols using available daily bars.
        start_idx: number of initial bars used for warmup (EMA/ADX/Zones).
        """
        all_dates = set()
        for bars in symbol_daily_data.values():
            for b in bars:
                all_dates.add(b["date"])
        sorted_dates = sorted(list(all_dates))

        if len(sorted_dates) <= start_idx:
            return ReplayReport()

        trades: List[ReplayTrade] = []
        open_positions: List[Dict[str, Any]] = []

        funnel = {
            "scanned": 0,
            "armed": 0,
            "geometry_pass": 0,
            "open_check_pass": 0,
            "filled": 0,
        }

        budget_pct = get_stockfut_risk_budget_fraction(self.cfg) * 100
        max_risk_mult = float(self.cfg.get("max_risk_multiplier", 1.25))
        min_sl_atr = float(self.cfg.get("sl_atr_min", 0.55))
        max_sl_atr = float(self.cfg.get("sl_atr_max", 2.0))
        opp_buf = self.cfg.get("opposing_zone_atr_buffer")
        target_r_ratio = float(self.cfg.get("target_r_ratio", 1.4))

        armed_queue: List[WatchRow] = []

        # Step through daily sessions
        for d_idx in range(start_idx, len(sorted_dates)):
            curr_date = sorted_dates[d_idx]
            prev_date = sorted_dates[d_idx - 1]

            # 1. MORNING (09:30): Check opening gaps & prior-day thesis breaks BEFORE morning entries
            open_positions = self._step_exits(
                open_positions, symbol_daily_data, curr_date, prev_date, d_idx, trades, phase="OPEN"
            )

            self._fill_open_rows(armed_queue, symbol_daily_data, curr_date, d_idx, open_positions, funnel)

            # Clear single-shot armed queue
            armed_queue = []

            # 2b. INTRADAY / EOD: Evaluate stops and targets for ALL open positions including entry-day entries
            open_positions = self._step_exits(
                open_positions, symbol_daily_data, curr_date, prev_date, d_idx, trades, phase="EOD"
            )

            # 3. EVENING (19:30): Run EOD Scan on completed daily bars
            regime, day_features = self._prepare_day_features(symbol_daily_data, index_daily, curr_date)

            for sym, (history, feat) in day_features.items():
                funnel["scanned"] += 1
                lot_size = lot_sizes.get(sym, 1)
                atr = float(feat["atr14"])

                zones = build_zones(history, atr=atr)
                if not zones:
                    continue

                b_score = stock_bias(feat)
                b_lbl = bias_label(b_score)
                perm = matrix_permission(b_lbl, regime, cfg=self.cfg)
                if not perm:
                    continue
                side, min_score = perm
                score = calculate_setup_score(feat, b_lbl, regime, cfg=self.cfg)
                if score < min_score:
                    continue

                rev = is_daily_reversal(side=side, daily=history, zones=zones, atr=atr, oi_flow_20d=feat["oi_flow_20d"])
                if not rev:
                    continue
                funnel["armed"] += 1

                entry_p = float(history[-1]["close"])
                plan = calculate_future_sl_target(
                    entry=entry_p,
                    side=side,
                    zones=zones,
                    atr=atr,
                    target_r_ratio=target_r_ratio,
                    min_sl_atr=min_sl_atr,
                    max_sl_atr=max_sl_atr,
                    opposing_zone_atr_buffer=opp_buf,
                )
                if not plan:
                    continue
                funnel["geometry_pass"] += 1

                lots = int(self.cfg.get("min_lots", 2))
                risk_safe_lots, skip = calculate_future_lots(
                    sl_distance=plan["sl_distance"],
                    lot_size=lot_size,
                    capital=self.capital,
                    budget_pct=budget_pct,
                    min_lots=lots,
                    max_risk_mult=max_risk_mult,
                )
                if skip or lots > risk_safe_lots:
                    continue

                armed_queue.append(
                    WatchRow(
                        scan_date=curr_date,
                        scan_time="19:30:00",
                        symbol=sym,
                        tradingsymbol=f"{sym}FUT",
                        expiry=str(history[-1].get("expiry") or _replay_contract_expiry(curr_date))[:10],
                        side=side,
                        bias=b_lbl,
                        score=score,
                        planned_entry=entry_p,
                        sl=plan["sl"],
                        t1=plan["t1"],
                        t2=plan["t2"],
                        lots=lots,
                        lot_size=lot_size,
                        r_multiple=plan["r_t1"],
                        atr=round(atr, 2),
                    )
                )

        return self._build_report(trades, funnel)

    def run_replay_3h_ab(
        self,
        symbol_daily_data: Dict[str, List[Dict[str, Any]]],
        symbol_60m_data: Dict[str, List[Dict[str, Any]]],
        lot_sizes: Dict[str, int],
        index_daily: Optional[List[Dict[str, Any]]] = None,
        start_idx: int = 30,
        midday_min_r: float = 1.3,
    ) -> Dict[str, Any]:
        """
        A/B comparison on identical history:
        - Strategy A: existing 19:30 daily ARMED -> 09:30 next-day entry (`run_replay`).
        - Strategy B: 19:30 CANDIDATE (bias/regime ok) -> 12:20 morning 3H (09:15-12:15) zone reversal entry.
        """
        report_a = self.run_replay(
            symbol_daily_data=symbol_daily_data,
            lot_sizes=lot_sizes,
            index_daily=index_daily,
            start_idx=start_idx,
        )

        all_dates = sorted({b["date"] for bars in symbol_daily_data.values() for b in bars})
        if len(all_dates) <= start_idx:
            report_b = ReplayReport()
            return {
                "strategy_a": report_a,
                "strategy_b": report_b,
                "delta_expectancy_r": 0.0,
                "b_beats_a": False,
                "drift_missed_by_a": 0,
            }

        bars_3h_map = {sym: aggregate_nse_3h_sessions(bars) for sym, bars in symbol_60m_data.items()}
        trades_b: List[ReplayTrade] = []
        open_positions: List[Dict[str, Any]] = []
        candidates: List[Dict[str, Any]] = []
        funnel_b = {"scanned": 0, "candidate": 0, "triggered_3h": 0, "geometry_pass": 0, "filled": 0}
        budget_pct = get_stockfut_risk_budget_fraction(self.cfg) * 100
        max_risk_mult = float(self.cfg.get("max_risk_multiplier", 1.25))
        min_sl_atr = float(self.cfg.get("sl_atr_min", 0.55))
        max_sl_atr = float(self.cfg.get("sl_atr_max", 2.0))
        opp_buf = self.cfg.get("opposing_zone_atr_buffer")

        for d_idx in range(start_idx, len(all_dates)):
            curr_date = all_dates[d_idx]
            prev_date = all_dates[d_idx - 1]
            open_positions = self._step_exits(
                open_positions, symbol_daily_data, curr_date, prev_date, d_idx, trades_b, phase="OPEN"
            )

            # 12:20 IST: Evaluate yesterday's CANDIDATE names against today's morning 3H bar
            open_syms = {p["symbol"] for p in open_positions}
            for cand in candidates:
                sym = cand["symbol"]
                if sym in open_syms:
                    continue
                day_3h = bars_3h_map.get(sym, {}).get(curr_date, {})
                morning_3h = day_3h.get("morning")
                if not morning_3h:
                    continue

                atr = cand["atr"]
                zones = cand["zones"]
                side = cand["side"]
                ema20 = cand["ema20"]
                touch_buf = 0.3 * atr
                h3, l3, c3 = morning_3h["high"], morning_3h["low"], morning_3h["close"]
                rng3 = h3 - l3
                if rng3 <= 0:
                    continue

                if side == "LONG":
                    levels = [z.high for z in zones if z.kind == "SUPPORT"] + ([ema20] if ema20 > 0 else [])
                    touched = any(abs(l3 - lvl) <= touch_buf or (l3 <= lvl <= h3) for lvl in levels)
                    reversed_ok = ((c3 - l3) / rng3) >= 0.65
                else:
                    levels = [z.low for z in zones if z.kind == "RESISTANCE"] + ([ema20] if ema20 > 0 else [])
                    touched = any(abs(h3 - lvl) <= touch_buf or (l3 <= lvl <= h3) for lvl in levels)
                    reversed_ok = ((c3 - l3) / rng3) <= 0.35

                if not (touched and reversed_ok):
                    continue
                funnel_b["triggered_3h"] += 1

                plan = calculate_future_sl_target(
                    entry=c3,
                    side=side,
                    zones=zones,
                    atr=atr,
                    target_r_ratio=midday_min_r,
                    min_sl_atr=min_sl_atr,
                    max_sl_atr=max_sl_atr,
                    opposing_zone_atr_buffer=opp_buf,
                )
                if not plan:
                    continue
                funnel_b["geometry_pass"] += 1

                lot_size = cand["lot_size"]
                lots = int(self.cfg.get("min_lots", 2))
                risk_safe_lots, skip = calculate_future_lots(
                    sl_distance=plan["sl_distance"],
                    lot_size=lot_size,
                    capital=self.capital,
                    budget_pct=budget_pct,
                    min_lots=lots,
                    max_risk_mult=max_risk_mult,
                )
                if skip or lots > risk_safe_lots:
                    continue

                c_dict = {"symbol": sym, "side": side, "lots": lots, "lot_size": lot_size, "entry_price": c3}
                passed_risk, _ = check_entry(
                    c_dict, open_positions, equity=self.capital, cfg=self.cfg, sector_map=self.sector_map,
                    respect_halts=False,
                )
                if not passed_risk:
                    continue

                t1_lots, t2_lots = split_lots(lots)
                new_pos = {
                    "symbol": sym,
                    "side": side,
                    "expiry": _replay_contract_expiry(curr_date),
                    "entry_date": curr_date,
                    "entry_time": curr_date,
                    "entry_idx": d_idx,
                    "entry_price": c3,
                    "lots": lots,
                    "remaining_lots": lots,
                    "lot_size": lot_size,
                    "t1_lots": t1_lots,
                    "t2_lots": t2_lots,
                    "remaining_qty": lots * lot_size,
                    "sl": plan["sl"],
                    "t1": plan["t1"],
                    "t2": plan["t2"],
                    "sl_distance": plan["sl_distance"],
                    "atr": atr,
                    "status": "OPEN",
                }
                # Evaluate afternoon 3H bar on entry day honestly so afternoon SL/T1 hits are captured
                aft_3h = day_3h.get("afternoon")
                if aft_3h:
                    dec_aft = evaluate_future_exit(
                        trade=new_pos,
                        market={
                            "price": aft_3h["close"],
                            "open": aft_3h["open"],
                            "high": aft_3h["high"],
                            "low": aft_3h["low"],
                            "atr": atr,
                        },
                        now=datetime.fromisoformat(curr_date).replace(hour=15, minute=25, tzinfo=_IST),
                        cfg=self.cfg,
                        evaluate_gap=False,
                    )
                    if dec_aft and dec_aft.action == "EXIT_ALL":
                        if dec_aft.rule == "GAP_THROUGH":
                            exit_p = aft_3h["open"]
                        elif dec_aft.rule == "HARD_STOP":
                            exit_p = new_pos["sl"]
                        elif dec_aft.rule == "T2_HIT":
                            exit_p = new_pos["t2"]
                        else:
                            exit_p = aft_3h["close"]
                        trades_b.append(self._close_pos_record(new_pos, exit_p, curr_date, d_idx, dec_aft.rule))
                        funnel_b["filled"] += 1
                        continue
                    if dec_aft and dec_aft.action == "PARTIAL_T1":
                        t1_rec = {**new_pos, "remaining_lots": t1_lots, "lots": t1_lots}
                        trades_b.append(self._close_pos_record(t1_rec, new_pos["t1"], curr_date, d_idx, "T1_HIT"))
                        new_pos["status"] = "PARTIAL"
                        new_pos["remaining_lots"] = t2_lots
                        new_pos["remaining_qty"] = t2_lots * lot_size
                        if dec_aft.new_sl:
                            new_pos["sl"] = dec_aft.new_sl
                open_positions.append(new_pos)
                open_syms.add(sym)
                funnel_b["filled"] += 1

            open_positions = self._step_exits(
                open_positions,
                symbol_daily_data,
                curr_date,
                prev_date,
                d_idx,
                trades_b,
                phase="EOD",
                skip_entered_today=True,
            )

            # 19:30 EOD: Select tomorrow's CANDIDATE pool
            candidates = []
            regime, day_features = self._prepare_day_features(symbol_daily_data, index_daily, curr_date)

            for sym, (history, feat) in day_features.items():
                funnel_b["scanned"] += 1
                atr = float(feat["atr14"])
                zones = build_zones(history, atr=atr)
                if not zones:
                    continue
                b_score = stock_bias(feat)
                b_lbl = bias_label(b_score)
                perm = matrix_permission(b_lbl, regime, cfg=self.cfg)
                if not perm:
                    continue
                side, _ = perm
                closes_list = [float(b["close"]) for b in history]
                ema20 = compute_ema(closes_list, 20)[-1] if len(closes_list) >= 20 else 0.0
                funnel_b["candidate"] += 1
                candidates.append({
                    "symbol": sym,
                    "side": side,
                    "atr": atr,
                    "zones": zones,
                    "ema20": ema20,
                    "lot_size": lot_sizes.get(sym, 1),
                })

        report_b = self._build_report(trades_b, funnel_b)
        delta_exp = round(report_b.expectancy_r - report_a.expectancy_r, 3)
        missed_a = max(0, report_a.funnel.get("geometry_pass", 0) - report_a.funnel.get("open_check_pass", 0))
        return {
            "strategy_a": report_a,
            "strategy_b": report_b,
            "delta_expectancy_r": delta_exp,
            "b_beats_a": report_b.total_trades > 0 and delta_exp > 0.0 and report_b.net_pnl > report_a.net_pnl,
            "drift_missed_by_a": missed_a,
        }
