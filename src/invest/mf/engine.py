"""Active Mutual Fund virtual book engine (evaluation, monthly review, switches, stops)."""

from __future__ import annotations

import logging
from datetime import date
from typing import Any, Callable

from src.invest.core.alerts import format_decision_alert
from src.invest.core.costs_tax import calc_mf_buy_charges, is_lot_exit_load_free
from src.invest.core.ledger import InvestLedger
from src.invest.core.regime import RegimeState, update_regime_state
from src.invest.core.thesis import InvestThesisVerdict
from src.invest.core.tranche import TrancheState, evaluate_tranche_allowance
from src.invest.core.types import DecisionType, MFSchemeMeta, NavPoint
from src.invest.data.interfaces import CashRateSource, IndexSource, MFMetaSource, MFNavSource, NewsSource
from src.invest.mf.allocation import compute_category_targets
from src.invest.mf.scoring import RankedFund, compute_momentum_score, filter_eligible_funds, rank_funds_in_category

log = logging.getLogger("invest.mf.engine")
BOOK = "MF"


class MFBookEngine:
    """Deterministic active MF book runner operating solely on isolated invest_* tables."""

    def __init__(
        self,
        ledger: InvestLedger,
        nav_source: MFNavSource,
        meta_source: MFMetaSource,
        index_source: IndexSource,
        cash_rate_source: CashRateSource,
        rules: dict[str, Any],
        alert_fn: Callable[[str], bool] | None = None,
        news_source: NewsSource | None = None,
        thesis_fn: Callable[..., InvestThesisVerdict] | None = None,
    ) -> None:
        self.ledger = ledger
        self.nav_source = nav_source
        self.meta_source = meta_source
        self.index_source = index_source
        self.cash_rate_source = cash_rate_source
        self.rules = rules
        self.alert_fn = alert_fn
        self.news_source = news_source
        self.thesis_fn = thesis_fn

    def record_underperformance_streak(self, scheme_code: str, streak: int) -> None:
        self.ledger.set_mf_streak(BOOK, scheme_code, max(0, int(streak)))

    def _data_sources_map(self) -> dict[str, str]:
        return {
            "nav": self.nav_source.source_name,
            "meta": self.meta_source.source_name,
            "index": self.index_source.source_name,
            "cash_rate": self.cash_rate_source.source_name,
        }

    def _emit_alert(self, text: str) -> None:
        if self.alert_fn is None:
            return
        try:
            self.alert_fn(text)
        except Exception as exc:
            log.warning("MF alert dispatch failed: %s", exc)

    def _latest_nav(self, scheme_code: str, as_of: date) -> float | None:
        pts = self.nav_source.get_nav_history(scheme_code, as_of=as_of)
        return pts[-1].nav if pts else None

    def _group_values(self, meta_by_code: dict[str, MFSchemeMeta], as_of: date) -> tuple[dict[str, float], float]:
        group_vals: dict[str, float] = {}
        total = 0.0
        for lot in self.ledger.get_open_lots(BOOK):
            nav = self._latest_nav(lot.instrument, as_of)
            val = lot.qty_remaining * (nav if nav is not None else lot.unit_cost)
            grp = meta_by_code[lot.instrument].group if lot.instrument in meta_by_code else lot.category
            group_vals[grp] = group_vals.get(grp, 0.0) + val
            total += val
        return group_vals, total

    def _group_momentum_and_navs(
        self,
        eligible: list[MFSchemeMeta],
        as_of: date,
    ) -> tuple[dict[str, float], dict[str, list[NavPoint]]]:
        bands = self.rules["mf"]["bands"]
        group_scores: dict[str, float] = {}
        group_nav_proxy: dict[str, list[NavPoint]] = {}
        for grp, cfg in bands.items():
            cats = set(cfg.get("categories", []))
            members = [s for s in eligible if s.category in cats]
            if not members:
                continue
            member_scores: list[float] = []
            proxy_pts: list[NavPoint] = []
            for s in members:
                pts = self.nav_source.get_nav_history(s.scheme_code, as_of=as_of)
                ms = compute_momentum_score(pts)
                if ms is not None:
                    member_scores.append(ms)
                    if len(pts) > len(proxy_pts):
                        proxy_pts = pts
            if member_scores:
                group_scores[grp] = sum(member_scores) / len(member_scores)
                group_nav_proxy[grp] = proxy_pts
        return group_scores, group_nav_proxy

    def _passes_timing(self, pts: list[NavPoint]) -> tuple[bool, str]:
        if len(pts) < 200:
            return False, "insufficient_history"
        close = pts[-1].nav
        dma200 = sum(p.nav for p in pts[-200:]) / 200.0
        dma20 = sum(p.nav for p in pts[-20:]) / 20.0
        high_6m = max(p.nav for p in pts[-126:]) if len(pts) >= 126 else max(p.nav for p in pts)
        drawdown = (high_6m - close) / high_6m if high_6m > 0 else 0.0
        mf_cfg = self.rules["mf"]
        pb_min = float(mf_cfg.get("pullback_min_pct", 0.03))
        pb_max = float(mf_cfg.get("pullback_max_pct", 0.10))
        if close > dma200 and pb_min <= drawdown <= pb_max:
            return True, f"pullback_{drawdown*100:.1f}%"
        if close > dma200 and close < dma20:
            return True, "below_20dma_above_200dma"
        return False, "timing_not_met"

    def _best_fund_for_group(
        self,
        group: str,
        eligible: list[MFSchemeMeta],
        bench_pts: list[NavPoint],
        as_of: date,
    ) -> list[RankedFund]:
        cats = set(self.rules["mf"]["bands"][group].get("categories", []))
        combined: list[RankedFund] = []
        weights = self.rules["mf"].get("scoring_weights")
        for cat in cats:
            combined.extend(rank_funds_in_category(cat, eligible, self.nav_source, bench_pts, as_of, weights=weights))
        return sorted(combined, key=lambda r: r.score, reverse=True)

    def _update_regime(self, as_of: date, bench_pts: list[NavPoint]) -> bool:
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

    def _check_drawdown_stops(
        self,
        all_meta: dict[str, MFSchemeMeta],
        as_of: date,
    ) -> list[dict[str, Any]]:
        stop_pp = float(self.rules["mf"].get("drawdown_stop_pp", 0.10))
        decisions: list[dict[str, Any]] = []
        open_by_inst: dict[str, float] = {}
        for lot in self.ledger.get_open_lots(BOOK):
            open_by_inst[lot.instrument] = open_by_inst.get(lot.instrument, 0.0) + lot.qty_remaining

        for inst, qty in open_by_inst.items():
            meta = all_meta.get(inst)
            if not meta:
                continue
            pts = self.nav_source.get_nav_history(inst, as_of=as_of)
            if len(pts) < 127:
                continue
            fund_6m = (pts[-1].nav / pts[-127].nav) - 1.0
            peers = [m for m in all_meta.values() if m.category == meta.category]
            peer_6m: list[float] = []
            for p in peers:
                ppts = self.nav_source.get_nav_history(p.scheme_code, as_of=as_of)
                if len(ppts) >= 127:
                    peer_6m.append((ppts[-1].nav / ppts[-127].nav) - 1.0)
            if not peer_6m:
                continue
            peer_6m.sort()
            median_6m = peer_6m[len(peer_6m) // 2]
            if (median_6m - fund_6m) > stop_pp:
                reason = f"drawdown_stop: trailed category median by {(median_6m - fund_6m)*100:.1f}pp over 6M"
                d_id = self.ledger.log_decision(
                    BOOK, DecisionType.SELL, inst, "DRAWDOWN_STOP", reason,
                    {"fund_6m": fund_6m, "median_6m": median_6m}, as_of,
                    data_sources=self._data_sources_map(),
                )
                res = self.ledger.execute_sell(BOOK, inst, qty, pts[-1].nav, as_of, d_id, unlocked_only=False)
                decisions.append({"decision_id": d_id, "decision_type": DecisionType.SELL.value, "instrument": inst, "rule": "DRAWDOWN_STOP", **res})
        return decisions

    def run_monthly_review(self, as_of: date) -> list[dict[str, Any]]:
        """Run monthly category rebalance trims and unlocked-lot fund switches (capped at 4)."""
        initial_cash = float(self.rules.get("initial_capital", 10_000_000.0))
        self.ledger.ensure_book(BOOK, start_date=as_of, initial_cash=initial_cash)
        all_meta_list = self.meta_source.list_schemes()
        all_meta = {s.scheme_code: s for s in all_meta_list}
        eligible = filter_eligible_funds(all_meta_list, as_of=as_of, cfg=self.rules["mf"])
        bench_pts = self.index_source.get_series("NIFTY500", as_of=as_of)
        regime_on = self._update_regime(as_of, bench_pts)
        group_scores, _ = self._group_momentum_and_navs(eligible, as_of)
        targets = compute_category_targets(group_scores, regime_on=regime_on, cfg=self.rules["mf"])

        decisions = self._check_drawdown_stops(all_meta, as_of)
        cap = int(self.rules["mf"].get("monthly_trade_cap", 4))
        actions_taken = 0

        # 1. Rebalance trims (most overweight first, >5pp above target, unlocked lots only)
        group_vals, holdings_val = self._group_values(all_meta, as_of)
        book = self.ledger.get_book(BOOK)
        equity = float(book["cash"]) + holdings_val
        drift_pp = float(self.rules["mf"].get("rebalance_drift_pp", 0.05))
        overweights = []
        for grp, tgt in targets.items():
            cur_w = (group_vals.get(grp, 0.0) / equity) if equity > 0 else 0.0
            if (cur_w - tgt) > drift_pp:
                overweights.append((cur_w - tgt, grp, tgt, cur_w))
        overweights.sort(reverse=True)

        for drift, grp, tgt, cur_w in overweights:
            if actions_taken >= cap:
                break
            trim_inr = drift * equity
            for lot in self.ledger.get_open_lots(BOOK):
                if trim_inr <= 0 or actions_taken >= cap:
                    break
                meta = all_meta.get(lot.instrument)
                if not meta or meta.group != grp or not is_lot_exit_load_free(lot, as_of):
                    continue
                nav = self._latest_nav(lot.instrument, as_of)
                if not nav:
                    continue
                qty_to_sell = min(lot.qty_remaining, trim_inr / nav)
                d_id = self.ledger.log_decision(
                    BOOK, DecisionType.SELL, lot.instrument, "REBALANCE_TRIM",
                    f"{grp} {cur_w*100:.1f}% vs target {tgt*100:.1f}%",
                    {"group": grp, "cur_w": cur_w, "target": tgt}, as_of,
                    data_sources=self._data_sources_map(),
                )
                res = self.ledger.execute_sell(BOOK, lot.instrument, qty_to_sell, nav, as_of, d_id, unlocked_only=True)
                if res["qty_sold"] > 0:
                    trim_inr -= res["gross_proceeds"]
                    actions_taken += 1
                    decisions.append({"decision_id": d_id, "decision_type": DecisionType.SELL.value, "instrument": lot.instrument, "rule": "REBALANCE_TRIM", **res})

        # 2. Switch underperformers (3 consecutive reviews outside top quartile, unlocked lots only)
        req_streak = int(self.rules["mf"].get("switch_underperform_reviews", 3))
        hurdle = float(self.rules["mf"].get("switch_hurdle_pp", 0.01))
        held_codes = sorted({l.instrument for l in self.ledger.get_open_lots(BOOK)})
        for code in held_codes:
            if actions_taken >= cap:
                break
            meta = all_meta.get(code)
            if not meta:
                continue
            ranked = self._best_fund_for_group(meta.group, eligible, bench_pts, as_of)
            if len(ranked) < 2:
                continue
            top_n = max(1, len(ranked) // 4)
            top_quartile_codes = {r.meta.scheme_code for r in ranked[:top_n]}
            if code in top_quartile_codes:
                self.ledger.set_mf_streak(BOOK, code, 0)
                continue
            streak = self.ledger.get_mf_streak(BOOK, code) + 1
            self.ledger.set_mf_streak(BOOK, code, streak)
            if streak < req_streak:
                continue
            runner_up = ranked[0]
            held_rank = next((r for r in ranked if r.meta.scheme_code == code), None)
            if held_rank is None or runner_up.meta.scheme_code == code:
                continue
            unlocked_lots = [l for l in self.ledger.get_open_lots(BOOK, code) if is_lot_exit_load_free(l, as_of)]
            if not unlocked_lots:
                continue
            nav = self._latest_nav(code, as_of)
            if not nav:
                continue
            unlocked_qty = sum(l.qty_remaining for l in unlocked_lots)
            est_tax_pct = max(0.0, (nav - unlocked_lots[0].unit_cost) / nav) * float(self.rules["costs_tax"].get("equity_ltcg_rate", 0.125))
            if (runner_up.return_1y - held_rank.return_1y) > (est_tax_pct + hurdle):
                d_id = self.ledger.log_decision(
                    BOOK, DecisionType.SELL, code, "FUND_SWITCH",
                    f"Outside top quartile {streak} reviews; switching unlocked lots to {runner_up.meta.scheme_code}",
                    {"held_1y": held_rank.return_1y, "runner_up_1y": runner_up.return_1y, "streak": streak},
                    as_of, data_sources=self._data_sources_map(),
                )
                res = self.ledger.execute_sell(BOOK, code, unlocked_qty, nav, as_of, d_id, unlocked_only=True)
                if res["qty_sold"] > 0:
                    actions_taken += 1
                    decisions.append({"decision_id": d_id, "decision_type": DecisionType.SELL.value, "instrument": code, "rule": "FUND_SWITCH", **res})
        return decisions

    def run_daily_evaluation(self, as_of: date, force_monthly: bool = False) -> list[dict[str, Any]]:
        """Daily EOD MF book evaluation: cash accrual, regime, stops, and tranche deployment."""
        initial_cash = float(self.rules.get("initial_capital", 10_000_000.0))
        self.ledger.ensure_book(BOOK, start_date=as_of, initial_cash=initial_cash)
        decisions: list[dict[str, Any]] = []

        cash_rate = self.cash_rate_source.get_annual_rate(as_of)
        if cash_rate is None:
            cash_rate = float(self.rules.get("cash_rate_fallback_annual", 0.065))
        self.ledger.accrue_daily_cash_return(BOOK, annual_rate=cash_rate, as_of=as_of)

        all_meta_list = self.meta_source.list_schemes()
        all_meta = {s.scheme_code: s for s in all_meta_list}
        eligible = filter_eligible_funds(all_meta_list, as_of=as_of, cfg=self.rules["mf"])
        bench_pts = self.index_source.get_series("NIFTY500", as_of=as_of)
        if not bench_pts:
            self.ledger.log_decision(BOOK, DecisionType.SKIP, "NIFTY500", "MISSING_DATA", "Index data missing", {}, as_of, data_sources=self._data_sources_map())
            return decisions

        regime_on = self._update_regime(as_of, bench_pts)
        if force_monthly or as_of.day == 1:
            decisions.extend(self.run_monthly_review(as_of))
        else:
            decisions.extend(self._check_drawdown_stops(all_meta, as_of))

        group_scores, group_nav_proxy = self._group_momentum_and_navs(eligible, as_of)
        targets = compute_category_targets(group_scores, regime_on=regime_on, cfg=self.rules["mf"])
        group_vals, holdings_val = self._group_values(all_meta, as_of)
        book = self.ledger.get_book(BOOK)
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

        if allowance.allowed and targets:
            equity_groups = [g for g in targets if g != "GOLD"]
            sorted_eq = sorted(equity_groups, key=lambda g: group_scores.get(g, -999.0), reverse=True)
            top_half = set(sorted_eq[: max(1, (len(sorted_eq) + 1) // 2)])

            candidates: list[tuple[float, str, float]] = []
            for grp, tgt in targets.items():
                cur_w = (group_vals.get(grp, 0.0) / equity) if equity > 0 else 0.0
                gap = tgt - cur_w
                if gap <= 1e-4:
                    continue
                b_min = float(self.rules["mf"]["bands"][grp].get("min", 0.0))
                below_band_min = cur_w < b_min - 1e-6
                # Exempt band_min shortfalls from top-half momentum filter (prevents deadlock)
                if grp != "GOLD" and not below_band_min:
                    if not regime_on or grp not in top_half:
                        continue
                candidates.append((gap, grp, b_min))

            candidates.sort(reverse=True)
            for gap, grp, _ in candidates:
                if not allowance.accelerated:
                    ok_timing, t_reason = self._passes_timing(group_nav_proxy.get(grp, []))
                    if not ok_timing:
                        self.ledger.log_decision(
                            BOOK, DecisionType.SKIP, grp, "TIMING_FILTER", t_reason,
                            {"group": grp, "gap": gap}, as_of, data_sources=self._data_sources_map(),
                        )
                        continue
                ranked = self._best_fund_for_group(grp, eligible, bench_pts, as_of)
                if not ranked:
                    continue
                pick = ranked[0].meta
                if self.ledger.is_vetoed(BOOK, pick.scheme_code, as_of):
                    continue
                nav = self._latest_nav(pick.scheme_code, as_of)
                if not nav:
                    continue
                free_cash = float(book["cash"])
                buy_gross = allowance.amount
                charges = calc_mf_buy_charges(buy_gross, self.rules["costs_tax"])
                if buy_gross + charges > free_cash:
                    stamp_pct = float(self.rules["costs_tax"].get("mf_stamp_duty_pct", 0.00005))
                    buy_gross = round((free_cash / (1.0 + stamp_pct)) - 0.01, 2)
                    charges = calc_mf_buy_charges(buy_gross, self.rules["costs_tax"])
                if buy_gross <= 0 or buy_gross + charges > free_cash:
                    continue
                reason = f"{grp} gap {gap*100:.1f}pp, score {ranked[0].score:.2f}"
                buy_inputs = {"group": grp, "gap": gap, "score": ranked[0].score, "accelerated": allowance.accelerated}
                llm_thesis: str | None = None
                if self.thesis_fn is not None:
                    verdict = self.thesis_fn(
                        BOOK, pick.name, "OPPORTUNITY", buy_inputs,
                        as_of=as_of, news_source=self.news_source,
                    )
                    if verdict.decision == "VETO":
                        v_reason = verdict.veto_reason.value if verdict.veto_reason else "other"
                        d_id = self.ledger.log_decision(
                            BOOK, DecisionType.VETO, pick.scheme_code, "LLM_VETO", verdict.thesis or v_reason,
                            buy_inputs, as_of, data_sources=self._data_sources_map(),
                            llm_thesis=verdict.thesis or None, veto_reason=v_reason,
                        )
                        self.ledger.record_veto(
                            BOOK, pick.scheme_code, v_reason, as_of,
                            cooldown_days=int(self.rules.get("veto_cooldown_days", 30)),
                            decision_id=d_id,
                        )
                        decisions.append({"decision_id": d_id, "decision_type": DecisionType.VETO.value, "instrument": pick.scheme_code, "group": grp, "rule": "LLM_VETO", "veto_reason": v_reason})
                        break
                    llm_thesis = verdict.thesis or None
                d_id = self.ledger.log_decision(
                    BOOK, DecisionType.BUY, pick.scheme_code, "OPPORTUNITY", reason,
                    buy_inputs,
                    as_of, data_sources=self._data_sources_map(), llm_thesis=llm_thesis,
                )
                buy_res = self.ledger.execute_buy(
                    BOOK, pick.scheme_code, pick.category, pick.tax_category,
                    buy_gross, nav, as_of, d_id,
                    charges=charges, exit_load_pct=pick.exit_load_pct, exit_load_days=pick.exit_load_days,
                )
                decisions.append({
                    "decision_id": d_id,
                    "decision_type": DecisionType.BUY.value,
                    "instrument": pick.scheme_code,
                    "group": grp,
                    "rule": "OPPORTUNITY",
                    **buy_res,
                })
                alert = format_decision_alert(
                    BOOK, DecisionType.BUY, pick.scheme_code, allowance.amount, buy_res["qty"], nav,
                    reason, llm_thesis, holdings_val + allowance.amount, equity,
                )
                self._emit_alert(alert)
                break  # One tranche per evaluation cycle

        # Record equity curve snapshot
        group_vals, holdings_val = self._group_values(all_meta, as_of)
        book_end = self.ledger.get_book(BOOK)
        self.ledger.record_equity_point(
            BOOK, as_of, float(book_end["cash"]), holdings_val,
            float(book_end["cash_return_accrued"]), float(book_end["tax_paid"]),
            benchmark_value=bench_pts[-1].nav,
        )
        return decisions
