"""Stock book ('Quality Momentum') deterministic engine (§6)."""

from __future__ import annotations

import logging
from datetime import date
from typing import Any, Callable

from src.invest.core.alerts import format_decision_alert
from src.invest.core.costs_tax import lot_holding_days
from src.invest.core.ledger import InvestLedger
from src.invest.core.regime import RegimeState, update_regime_state
from src.invest.core.thesis import InvestThesisVerdict
from src.invest.core.tranche import TrancheState, evaluate_tranche_allowance
from src.invest.core.types import DecisionType, TaxCategory
from src.invest.data.interfaces import CashRateSource, IndexSource, NewsSource
from src.invest.stocks.momentum import RankedStock, rank_stocks
from src.invest.stocks.quality import evaluate_quality_gate
from src.invest.stocks.types import (
    OhlcvBar,
    StockFundamentalsSource,
    StockPriceSource,
    StockSurveillanceSource,
    StockUniverseSource,
)
from src.invest.stocks.universe import filter_stock_universe

log = logging.getLogger("invest.stocks.engine")
BOOK = "STOCKS"
NON_DEFERRABLE_RULES = {"SAFETY_STOP", "QUALITY_FAIL"}


def _calc_stock_buy_charges(gross: float, cfg: dict[str, Any]) -> float:
    brok = float(cfg.get("stock_brokerage_pct", 0.0))
    stt = float(cfg.get("stock_stt_pct", 0.001))
    stamp = float(cfg.get("stock_stamp_duty_buy_pct", 0.00015))
    return round(gross * (brok + stt + stamp), 2)


def _calc_stock_sell_charges(gross: float, cfg: dict[str, Any]) -> float:
    brok = float(cfg.get("stock_brokerage_pct", 0.0))
    stt = float(cfg.get("stock_stt_pct", 0.001))
    return round(gross * (brok + stt), 2)


class StockBookEngine:
    """Isolated virtual ₹1 Cr Stock book operating strictly on invest_* tables."""

    def __init__(
        self,
        ledger: InvestLedger,
        price_source: StockPriceSource,
        universe_source: StockUniverseSource,
        fundamentals_source: StockFundamentalsSource,
        surveillance_source: StockSurveillanceSource,
        index_source: IndexSource,
        cash_rate_source: CashRateSource,
        rules: dict[str, Any],
        alert_fn: Callable[[str], bool] | None = None,
        news_source: NewsSource | None = None,
        thesis_fn: Callable[..., InvestThesisVerdict] | None = None,
    ) -> None:
        self.ledger = ledger
        self.price_source = price_source
        self.universe_source = universe_source
        self.fundamentals_source = fundamentals_source
        self.surveillance_source = surveillance_source
        self.index_source = index_source
        self.cash_rate_source = cash_rate_source
        self.rules = rules
        self.alert_fn = alert_fn
        self.news_source = news_source
        self.thesis_fn = thesis_fn
        self._last_rankings: dict[str, RankedStock] = {}

    def record_high_water_mark(self, symbol: str, price: float) -> None:
        self.ledger.set_stock_hwm(BOOK, symbol, price)

    def _data_sources_map(self) -> dict[str, str]:
        return {
            "price": self.price_source.source_name,
            "universe": self.universe_source.source_name,
            "fundamentals": self.fundamentals_source.source_name,
            "surveillance": self.surveillance_source.source_name,
            "index": self.index_source.source_name,
            "cash_rate": self.cash_rate_source.source_name,
        }

    def is_tax_deferred(self, symbol: str, as_of: date, rule: str) -> bool:
        if rule in NON_DEFERRABLE_RULES:
            return False
        ltcg_days = int(self.rules.get("costs_tax", {}).get("equity_ltcg_days", 365))
        window = int(self.rules.get("stocks", {}).get("tax_deferral_window_days", 30))
        lots = self.ledger.get_open_lots(BOOK, symbol)
        for lot in lots:
            held = lot_holding_days(lot, as_of)
            if (ltcg_days - window) <= held < ltcg_days:
                return True
        return False

    def _passes_timing(self, bars: list[OhlcvBar]) -> tuple[bool, str]:
        if len(bars) < 51:
            return False, "insufficient_history"
        closes = [b.close for b in bars]
        close = closes[-1]
        dma20 = sum(closes[-20:]) / 20.0
        dma50 = sum(closes[-50:]) / 50.0
        band = float(self.rules["stocks"].get("pullback_dma20_band_pct", 0.02))
        if close > dma50 and dma20 > 0 and abs(close - dma20) / dma20 <= band:
            return True, "pullback_20dma"
        prev_20_high = max(b.high for b in bars[-21:-1])
        avg_vol_20 = sum(b.volume for b in bars[-21:-1]) / 20.0
        vol_mult = float(self.rules["stocks"].get("breakout_volume_mult", 1.5))
        if close > prev_20_high and avg_vol_20 > 0 and bars[-1].volume >= avg_vol_20 * vol_mult:
            return True, "breakout_20d_high"
        return False, "timing_not_met"

    def _holdings_and_sectors(self, as_of: date) -> tuple[dict[str, float], dict[str, float], float]:
        by_sym: dict[str, float] = {}
        by_sector: dict[str, float] = {}
        total = 0.0
        for lot in self.ledger.get_open_lots(BOOK):
            bars = self.price_source.get_history(lot.instrument, as_of)
            px = bars[-1].close if bars else lot.unit_cost
            val = lot.qty_remaining * px
            by_sym[lot.instrument] = by_sym.get(lot.instrument, 0.0) + val
            by_sector[lot.category] = by_sector.get(lot.category, 0.0) + val
            total += val
        return by_sym, by_sector, total

    def check_safety_stops(
        self,
        as_of: date,
        price_override: dict[str, float] | None = None,
    ) -> list[dict[str, Any]]:
        stop_dd = float(self.rules["stocks"].get("safety_stop_drawdown_pct", 0.25))
        qty_by_sym: dict[str, float] = {}
        for lot in self.ledger.get_open_lots(BOOK):
            qty_by_sym[lot.instrument] = qty_by_sym.get(lot.instrument, 0.0) + lot.qty_remaining

        decisions: list[dict[str, Any]] = []
        for sym, qty in qty_by_sym.items():
            if price_override and sym in price_override:
                close = price_override[sym]
            else:
                bars = self.price_source.get_history(sym, as_of)
                if not bars:
                    continue
                close = bars[-1].close
            self.record_high_water_mark(sym, close)
            hwm = self.ledger.get_stock_hwm(BOOK, sym)
            if hwm > 0 and (hwm - close) / hwm >= stop_dd:
                reason = f"safety_stop: close {close:.2f} is {(hwm - close)/hwm*100:.1f}% below peak {hwm:.2f}"
                d_id = self.ledger.log_decision(
                    BOOK, DecisionType.SELL, sym, "SAFETY_STOP", reason,
                    {"close": close, "high_water_mark": hwm}, as_of,
                    data_sources=self._data_sources_map(),
                )
                charges = _calc_stock_sell_charges(qty * close, self.rules.get("costs_tax", {}))
                res = self.ledger.execute_sell(BOOK, sym, qty, close, as_of, d_id, charges=charges, unlocked_only=False)
                decisions.append({"decision_id": d_id, "decision_type": DecisionType.SELL.value, "instrument": sym, "rule": "SAFETY_STOP", **res})
        return decisions

    def _update_regime(self, bench_pts: list[Any]) -> bool:
        book = self.ledger.get_book(BOOK)
        window = int(self.rules["regime"].get("sma_window", 200))
        confirm = int(self.rules["regime"].get("confirm_sessions", 5))
        if len(bench_pts) < window:
            return bool(book["regime_is_on"])
        dma200 = sum(p.nav for p in bench_pts[-window:]) / window
        new_state = update_regime_state(
            RegimeState(
                is_on=bool(book["regime_is_on"]),
                below_streak=int(book["regime_below_streak"]),
                above_streak=int(book["regime_above_streak"]),
            ),
            close=bench_pts[-1].nav,
            dma200=dma200,
            confirm_sessions=confirm,
        )
        self.ledger.update_book_flags(
            BOOK,
            regime_is_on=new_state.is_on,
            regime_below_streak=new_state.below_streak,
            regime_above_streak=new_state.above_streak,
        )
        return new_state.is_on

    def _refresh_rankings(self, as_of: date) -> tuple[list[RankedStock], dict[str, str], dict[str, list[OhlcvBar]], set[str]]:
        constituents = self.universe_source.list_constituents(as_of)
        sector_map = {c.symbol: c.sector for c in constituents}
        in_index = {c.symbol for c in constituents if c.in_nifty500}
        surv_map = {}
        adv_map = {}
        bars_map: dict[str, list[OhlcvBar]] = {}
        for c in constituents:
            if not c.in_nifty500:
                continue
            st = self.surveillance_source.get_status(c.symbol, as_of)
            if st is None:
                continue
            surv_map[c.symbol] = st
            bars = self.price_source.get_history(c.symbol, as_of)
            if bars:
                bars_map[c.symbol] = bars
                tail = bars[-20:]
                adv_map[c.symbol] = sum(b.close * b.volume for b in tail) / len(tail)

        kept = filter_stock_universe(constituents, surv_map, adv_map, self.rules["stocks"])
        quality_bars: dict[str, list[OhlcvBar]] = {}
        q_cfg = self.rules["stocks"].get("quality", {})
        for entry in kept:
            snap = self.fundamentals_source.get_latest_filing(entry.symbol, as_of)
            ok, _ = evaluate_quality_gate(snap, as_of=as_of, cfg=q_cfg)
            if ok and entry.symbol in bars_map:
                quality_bars[entry.symbol] = bars_map[entry.symbol]
        ranked = rank_stocks(quality_bars)
        self._last_rankings = {r.symbol: r for r in ranked}
        return ranked, sector_map, bars_map, in_index

    def run_daily_evaluation(self, as_of: date, force_monthly: bool = False) -> list[dict[str, Any]]:
        initial_cash = float(self.rules.get("initial_capital", 10_000_000.0))
        self.ledger.ensure_book(BOOK, start_date=as_of, initial_cash=initial_cash)
        decisions: list[dict[str, Any]] = []

        cash_rate = self.cash_rate_source.get_annual_rate(as_of)
        if cash_rate is None:
            cash_rate = float(self.rules.get("cash_rate_fallback_annual", 0.065))
        self.ledger.accrue_daily_cash_return(BOOK, annual_rate=cash_rate, as_of=as_of)

        bench_pts = self.index_source.get_series("NIFTY500", as_of=as_of)
        if not bench_pts:
            self.ledger.log_decision(BOOK, DecisionType.SKIP, "NIFTY500", "MISSING_DATA", "Index missing", {}, as_of, data_sources=self._data_sources_map())
            return decisions
        regime_on = self._update_regime(bench_pts)

        decisions.extend(self.check_safety_stops(as_of))
        ranked, sector_map, bars_map, in_index = self._refresh_rankings(as_of)

        # Monthly exits (rank buffer / quality fail / left Nifty 500)
        if force_monthly or as_of.day == 1:
            exit_rank_min = int(self.rules["stocks"].get("exit_rank_min", 40))
            q_cfg = self.rules["stocks"].get("quality", {})
            held_qty: dict[str, float] = {}
            for lot in self.ledger.get_open_lots(BOOK):
                held_qty[lot.instrument] = held_qty.get(lot.instrument, 0.0) + lot.qty_remaining

            for sym, qty in held_qty.items():
                bars = bars_map.get(sym) or self.price_source.get_history(sym, as_of)
                if not bars:
                    continue
                close = bars[-1].close
                snap = self.fundamentals_source.get_latest_filing(sym, as_of)
                q_ok, q_reason = evaluate_quality_gate(snap, as_of=as_of, cfg=q_cfg)
                rule: str | None = None
                if not q_ok:
                    rule = "QUALITY_FAIL"
                elif sym not in in_index:
                    rule = "LEFT_NIFTY500"
                elif sym not in self._last_rankings or self._last_rankings[sym].rank > exit_rank_min:
                    rule = "RANK_BUFFER"
                if rule and not self.is_tax_deferred(sym, as_of, rule=rule):
                    d_id = self.ledger.log_decision(
                        BOOK, DecisionType.SELL, sym, rule, f"exit: {rule} ({q_reason})",
                        {"close": close}, as_of, data_sources=self._data_sources_map(),
                    )
                    charges = _calc_stock_sell_charges(qty * close, self.rules.get("costs_tax", {}))
                    res = self.ledger.execute_sell(BOOK, sym, qty, close, as_of, d_id, charges=charges, unlocked_only=False)
                    decisions.append({"decision_id": d_id, "decision_type": DecisionType.SELL.value, "instrument": sym, "rule": rule, **res})

        # Regime OFF trims lowest-ranked holdings sequentially until equity <= 50%
        by_sym, by_sector, holdings_val = self._holdings_and_sectors(as_of)
        book = self.ledger.get_book(BOOK)
        equity = float(book["cash"]) + holdings_val
        if not regime_on and equity > 0:
            cap_pct = float(self.rules["stocks"].get("regime_off_equity_cap_pct", 0.50))
            if (holdings_val / equity) > cap_pct:
                ordered_held = sorted(
                    by_sym.keys(),
                    key=lambda s: self._last_rankings[s].rank if s in self._last_rankings else 9999,
                    reverse=True,
                )
                for sym in ordered_held:
                    if (holdings_val / equity) <= cap_pct:
                        break
                    if self.is_tax_deferred(sym, as_of, rule="REGIME_OFF"):
                        continue
                    qty = sum(l.qty_remaining for l in self.ledger.get_open_lots(BOOK, sym))
                    bars = bars_map.get(sym) or self.price_source.get_history(sym, as_of)
                    if not bars or qty <= 0:
                        continue
                    close = bars[-1].close
                    d_id = self.ledger.log_decision(
                        BOOK, DecisionType.SELL, sym, "REGIME_OFF", "Regime OFF trim to 50%",
                        {"close": close, "deployed_pct": holdings_val / equity}, as_of, data_sources=self._data_sources_map(),
                    )
                    charges = _calc_stock_sell_charges(qty * close, self.rules.get("costs_tax", {}))
                    res = self.ledger.execute_sell(BOOK, sym, qty, close, as_of, d_id, charges=charges, unlocked_only=False)
                    holdings_val = max(0.0, holdings_val - res["gross_proceeds"])
                    decisions.append({"decision_id": d_id, "decision_type": DecisionType.SELL.value, "instrument": sym, "rule": "REGIME_OFF", **res})

        # Daily entry opportunity
        book = self.ledger.get_book(BOOK)
        by_sym, by_sector, holdings_val = self._holdings_and_sectors(as_of)
        equity = float(book["cash"]) + holdings_val
        allowance = evaluate_tranche_allowance(
            TrancheState(
                as_of=as_of,
                book_start=date.fromisoformat(str(book["start_date"])),
                book_equity=equity,
                free_cash=float(book["cash"]),
                holdings_value=holdings_val,
                tranches_this_week=self.ledger.count_tranches_in_week(BOOK, as_of),
                in_accelerated_mode=bool(book["in_accelerated_mode"]),
            ),
            self.rules["tranche"],
        )
        self.ledger.update_book_flags(BOOK, in_accelerated_mode=allowance.accelerated)

        max_holdings = int(self.rules["stocks"].get("max_holdings", 20))
        entry_rank_max = int(self.rules["stocks"].get("entry_rank_max", 20))
        max_sector_pct = float(self.rules["stocks"].get("max_sector_weight_pct", 0.25))
        slippage = float(self.rules.get("costs_tax", {}).get("stock_slippage_pct", 0.001))

        if regime_on and allowance.allowed and len(by_sym) < max_holdings:
            for item in ranked:
                if item.rank > entry_rank_max:
                    break
                sym = item.symbol
                if sym in by_sym or self.ledger.is_vetoed(BOOK, sym, as_of):
                    continue
                sector = sector_map.get(sym, "UNKNOWN")
                if equity > 0 and (by_sector.get(sector, 0.0) + allowance.amount) / equity > max_sector_pct:
                    self.ledger.log_decision(
                        BOOK, DecisionType.SKIP, sym, "SECTOR_CAP", f"{sector} > {max_sector_pct*100:.0f}%",
                        {"sector": sector}, as_of, data_sources=self._data_sources_map(),
                    )
                    continue
                bars = bars_map.get(sym, [])
                if not allowance.accelerated:
                    ok_timing, t_reason = self._passes_timing(bars)
                    if not ok_timing:
                        self.ledger.log_decision(
                            BOOK, DecisionType.SKIP, sym, "TIMING_FILTER", t_reason,
                            {"rank": item.rank}, as_of, data_sources=self._data_sources_map(),
                        )
                        continue
                fill_px = round(bars[-1].close * (1.0 + slippage), 4)
                free_cash = float(book["cash"])
                buy_gross = allowance.amount
                charges = _calc_stock_buy_charges(buy_gross, self.rules.get("costs_tax", {}))
                if buy_gross + charges > free_cash:
                    ct = self.rules.get("costs_tax", {})
                    fee_rate = (
                        float(ct.get("stock_brokerage_pct", 0.0))
                        + float(ct.get("stock_stt_pct", 0.001))
                        + float(ct.get("stock_stamp_duty_buy_pct", 0.00015))
                    )
                    buy_gross = round((free_cash / (1.0 + fee_rate)) - 0.01, 2)
                    charges = _calc_stock_buy_charges(buy_gross, ct)
                if buy_gross <= 0 or buy_gross + charges > free_cash:
                    continue
                reason = f"rank {item.rank}/{len(ranked)}, sector {sector}"
                buy_inputs = {"rank": item.rank, "score": item.score, "fill_px": fill_px, "accelerated": allowance.accelerated, "sector": sector}
                llm_thesis: str | None = None
                if self.thesis_fn is not None:
                    verdict = self.thesis_fn(
                        BOOK, sym, "OPPORTUNITY", buy_inputs,
                        as_of=as_of, news_source=self.news_source,
                    )
                    if verdict.decision == "VETO":
                        v_reason = verdict.veto_reason.value if verdict.veto_reason else "other"
                        d_id = self.ledger.log_decision(
                            BOOK, DecisionType.VETO, sym, "LLM_VETO", verdict.thesis or v_reason,
                            buy_inputs, as_of, data_sources=self._data_sources_map(),
                            llm_thesis=verdict.thesis or None, veto_reason=v_reason,
                        )
                        self.ledger.record_veto(
                            BOOK, sym, v_reason, as_of,
                            cooldown_days=int(self.rules.get("veto_cooldown_days", 30)),
                            decision_id=d_id,
                        )
                        decisions.append({"decision_id": d_id, "decision_type": DecisionType.VETO.value, "instrument": sym, "rule": "LLM_VETO", "veto_reason": v_reason})
                        break
                    llm_thesis = verdict.thesis or None
                d_id = self.ledger.log_decision(
                    BOOK, DecisionType.BUY, sym, "OPPORTUNITY", reason,
                    buy_inputs,
                    as_of, data_sources=self._data_sources_map(), llm_thesis=llm_thesis,
                )
                buy_res = self.ledger.execute_buy(
                    BOOK, sym, sector, TaxCategory.EQUITY, buy_gross, fill_px, as_of, d_id, charges=charges,
                )
                self.record_high_water_mark(sym, bars[-1].close)
                decisions.append({"decision_id": d_id, "decision_type": DecisionType.BUY.value, "instrument": sym, "rule": "OPPORTUNITY", **buy_res})
                if self.alert_fn:
                    try:
                        self.alert_fn(
                            format_decision_alert(
                                BOOK, DecisionType.BUY, sym, allowance.amount, buy_res["qty"], fill_px,
                                reason, llm_thesis, holdings_val + allowance.amount, equity,
                            )
                        )
                    except Exception as exc:
                        log.warning("Stock alert failed: %s", exc)
                break

        by_sym, _, holdings_val = self._holdings_and_sectors(as_of)
        book_end = self.ledger.get_book(BOOK)
        self.ledger.record_equity_point(
            BOOK, as_of, float(book_end["cash"]), holdings_val,
            float(book_end["cash_return_accrued"]), float(book_end["tax_paid"]),
            benchmark_value=bench_pts[-1].nav,
        )
        return decisions
