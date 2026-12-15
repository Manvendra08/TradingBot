"""Stock Futures Trade Executor (Paper & Live).
Implements Sections 6.1, 6.2, 6.6 & Tasks 12, 13:
- Paper execution: fills at 09:30 quote +/- (half spread + 1 tick) with exact accounting costs.
- Live execution: strict validation, marketable limit, fill verification, GTT-OCO placement,
  and emergency flatten on protection failure.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

from config.stockfut_loader import load_stockfut_config
from src.engine.accounting import calculate_transaction_costs
from src.engine.broker_gate import authorize_broker_execution
from src.engine.capital_allocator import split_lots
from src.fetchers.kite_fetcher import get_kite_data_client
from src.models.schema import (
    close_stockfut_trade,
    get_stockfut_trade_by_id,
    insert_stockfut_order_intent,
    insert_stockfut_trade,
    log_stockfut_decision,
    update_stockfut_order_intent,
    update_stockfut_trade,
    update_stockfut_watchlist_status,
)
from src.stockfut.exits import ExitDecision
from src.stockfut.setups import WatchRow

log = logging.getLogger("stockfut.executor")
IST = timezone(timedelta(hours=5, minutes=30))


class PaperExecutor:
    """Executes paper swing trades for stock futures with realistic friction."""

    def __init__(self, cfg: Optional[Dict[str, Any]] = None):
        self.cfg = cfg or load_stockfut_config()

    def enter(
        self,
        row: WatchRow,
        quote: Dict[str, Any],
        asof: Optional[datetime] = None,
        order_tag: Optional[str] = None,
    ) -> Optional[int]:
        """
        Execute paper entry at 09:30 quote +/- (half spread + 1 tick).
        """
        now_dt = asof or datetime.now(IST)
        now_iso = now_dt.isoformat()

        ltp = float(quote.get("price") or 0.0)
        bid = float(quote.get("bid") or ltp)
        ask = float(quote.get("ask") or ltp)
        tick = 0.05

        if ltp <= 0:
            log.warning("[%s] Invalid quote price in paper enter; skipping", row.symbol)
            return None

        # Half spread + 1 tick slippage
        half_spread = max(0.0, (ask - bid) / 2.0) if ask >= bid else 0.05
        slippage = half_spread + tick

        if row.side == "LONG":
            fill_price = round(ltp + slippage, 2)
        else:
            fill_price = round(ltp - slippage, 2)

        t1_lots, t2_lots = split_lots(row.lots)
        total_qty = row.lots * row.lot_size

        trade_data = {
            "symbol": row.symbol,
            "tradingsymbol": row.tradingsymbol,
            "expiry": row.expiry,
            "side": row.side,
            "lots": row.lots,
            "lot_size": row.lot_size,
            "entry_price": fill_price,
            "entry_time": now_iso,
            "sl": row.sl,
            "initial_sl": row.sl,
            "t1": row.t1,
            "t2": row.t2,
            "t1_lots": t1_lots,
            "t2_lots": t2_lots,
            "remaining_qty": total_qty,
            "gtt_ids": [],
            "status": "OPEN",
            "snapshot_id": row.snapshot_id,
            "mode": "PAPER",
            "order_tag": order_tag or f"SF_PAPER_{row.symbol}",
        }

        try:
            trade_id = insert_stockfut_trade(trade_data)
            log.info(
                "[%s] Paper trade #%d entered (%s): %s %d lots @ ₹%.2f (SL: ₹%.2f, T1: ₹%.2f, T2: ₹%.2f)",
                row.symbol, trade_id, trade_data["order_tag"], row.side, row.lots, fill_price, row.sl, row.t1, row.t2,
            )
            log_stockfut_decision(
                kind="PAPER_ENTRY",
                symbol=row.symbol,
                payload={
                    "trade_id": trade_id,
                    "fill_price": fill_price,
                    "lots": row.lots,
                    "order_tag": trade_data["order_tag"],
                },
                snapshot_id=row.snapshot_id,
            )
            return trade_id
        except Exception as e:
            log.error("Failed inserting paper trade for %s: %s", row.symbol, e)
            return None

    def apply_exit(
        self,
        trade_id: int,
        decision: ExitDecision,
        quote: Dict[str, Any],
        asof: Optional[datetime] = None,
    ) -> bool:
        """
        Apply exit decision to an open paper trade.
        Returns True if the trade was updated/closed, False if skipped.
        """
        trade = get_stockfut_trade_by_id(trade_id)
        if not trade or trade.get("status") not in ("OPEN", "PARTIAL"):
            return False

        now_dt = asof or datetime.now(IST)
        now_iso = now_dt.isoformat()

        ltp = float(quote.get("price") or 0.0)
        if ltp <= 0:
            return False
        bid = float(quote.get("bid") or ltp)
        ask = float(quote.get("ask") or ltp)
        tick = 0.05
        half_spread = max(0.0, (ask - bid) / 2.0) if ask >= bid else 0.05
        slippage = half_spread + tick

        side = str(trade.get("side", "LONG")).upper()
        # On exit, long sells at bid/minus slippage, short buys at ask/plus slippage
        if side == "LONG":
            exit_price = round(ltp - slippage, 2)
        else:
            exit_price = round(ltp + slippage, 2)

        entry_price = float(trade["entry_price"])
        lot_size = int(trade["lot_size"])
        initial_sl = float(trade.get("initial_sl") or trade["sl"])
        initial_risk_per_share = abs(entry_price - initial_sl)

        if decision.action == "PARTIAL_T1":
            # Book T1 lots
            curr_remaining_qty = int(trade["remaining_qty"])
            booked_lots = min(int(decision.lots or 1), max(1, curr_remaining_qty // max(1, lot_size)))
            booked_qty = min(curr_remaining_qty, booked_lots * lot_size)
            if booked_qty <= 0:
                return False
            new_remaining_qty = max(0, curr_remaining_qty - booked_qty)

            tx_costs = calculate_transaction_costs(
                option_type="FUT",
                side=side,
                entry_premium=0.0,
                entry_underlying=entry_price,
                exit_premium=0.0,
                exit_underlying=exit_price,
                lot_size=lot_size,
                lots=booked_lots,
                symbol=trade["symbol"],
            )
            gross = (exit_price - entry_price) * booked_qty if side == "LONG" else (entry_price - exit_price) * booked_qty
            total_gross = float(trade.get("gross_pnl", 0.0)) + gross
            total_tx = float(trade.get("tx_costs", 0.0)) + tx_costs
            total_net = total_gross - total_tx

            if new_remaining_qty <= 0:
                total_initial_risk = initial_risk_per_share * int(trade["lots"]) * lot_size
                pnl_r = round(total_net / total_initial_risk, 2) if total_initial_risk > 0 else 0.0
                close_stockfut_trade(
                    trade_id=trade_id,
                    exit_price=exit_price,
                    exit_time=now_iso,
                    exit_reason=decision.rule,
                    pnl=round(total_net, 2),
                    pnl_r=pnl_r,
                    gross_pnl=round(total_gross, 2),
                    tx_costs=round(total_tx, 2),
                )
                return True

            updates = {
                "remaining_qty": new_remaining_qty,
                "status": "PARTIAL",
                "gross_pnl": total_gross,
                "tx_costs": total_tx,
                "pnl": total_net,
            }
            if decision.new_sl:
                updates["sl"] = decision.new_sl

            update_stockfut_trade(trade_id, updates)
            log.info(
                "[%s] Trade #%d T1 partial booked: %d lots @ ₹%.2f, new SL: ₹%.2f",
                trade["symbol"], trade_id, booked_lots, exit_price, decision.new_sl or trade["sl"],
            )
            return True

        elif decision.action == "EXIT_ALL":
            close_lots = max(1, int(trade["remaining_qty"]) // lot_size)
            close_qty = int(trade["remaining_qty"])
            if close_qty <= 0:
                return False

            tx_costs = calculate_transaction_costs(
                option_type="FUT",
                side=side,
                entry_premium=0.0,
                entry_underlying=entry_price,
                exit_premium=0.0,
                exit_underlying=exit_price,
                lot_size=lot_size,
                lots=close_lots,
                symbol=trade["symbol"],
            )
            gross = (exit_price - entry_price) * close_qty if side == "LONG" else (entry_price - exit_price) * close_qty
            total_gross = float(trade.get("gross_pnl", 0.0)) + gross
            total_tx = float(trade.get("tx_costs", 0.0)) + tx_costs
            total_net = total_gross - total_tx

            # Compute net R multiple
            total_initial_risk = initial_risk_per_share * int(trade["lots"]) * lot_size
            pnl_r = round(total_net / total_initial_risk, 2) if total_initial_risk > 0 else 0.0

            close_stockfut_trade(
                trade_id=trade_id,
                exit_price=exit_price,
                exit_time=now_iso,
                exit_reason=decision.rule,
                pnl=round(total_net, 2),
                pnl_r=pnl_r,
                gross_pnl=round(total_gross, 2),
                tx_costs=round(total_tx, 2),
            )
            log.info(
                "[%s] Trade #%d closed via %s: Exit ₹%.2f, Net P&L: ₹%.2f (%.2fR)",
                trade["symbol"], trade_id, decision.rule, exit_price, total_net, pnl_r,
            )
            return True
        elif decision.action == "TIGHTEN_SL" and decision.new_sl:
            update_stockfut_trade(trade_id, {"sl": decision.new_sl})
            return True
        return False


class LiveExecutor:
    """Executes live NRML stock futures trades on Kite with OCO GTT SL/T1/T2 protection."""

    def __init__(self, cfg: Optional[Dict[str, Any]] = None, kite_client: Any = None):
        self.cfg = cfg or load_stockfut_config()
        self._kite_client = kite_client
        self._tick_cache: Dict[str, float] = {}

    def _get_kite(self):
        client = self._kite_client or get_kite_data_client()
        return getattr(client, "kite", None) if client else None

    def _resolve_tick_size(self, tradingsymbol: str) -> float:
        """Resolve contract tick size from cached NFO instruments (fallback 0.05)."""
        ts_upper = str(tradingsymbol or "").upper().strip()
        if ts_upper in self._tick_cache:
            return self._tick_cache[ts_upper]
        tick = 0.05
        try:
            client = self._kite_client or get_kite_data_client()
            if client and hasattr(client, "get_instruments"):
                for inst in client.get_instruments("NFO"):
                    if str(inst.get("tradingsymbol", "")).upper() == ts_upper:
                        t_val = float(inst.get("tick_size") or 0.05)
                        if t_val > 0:
                            tick = t_val
                        break
        except Exception as e:
            log.debug("Tick size lookup failed for %s: %s", ts_upper, e)
        self._tick_cache[ts_upper] = tick
        return tick

    @staticmethod
    def _get_live_broker_position_qty(kite: Any, tradingsymbol: str) -> Optional[int]:
        """Return signed NFO broker net quantity for tradingsymbol, or None if unavailable/malformed."""
        if not kite or not hasattr(kite, "positions"):
            return None
        try:
            pos_data = kite.positions()
            if not isinstance(pos_data, dict) or not isinstance(pos_data.get("net"), list):
                return None
            ts_upper = str(tradingsymbol or "").upper().strip()
            for p in pos_data["net"]:
                if (
                    str(p.get("exchange", "")).upper() == "NFO"
                    and str(p.get("tradingsymbol", "")).upper() == ts_upper
                ):
                    return int(p.get("quantity", 0) or 0)
            return 0
        except Exception as e:
            log.warning("Failed checking broker position qty for %s: %s", tradingsymbol, e)
            return None

    @staticmethod
    def _parse_gtt_ids(raw: Any) -> List[str]:
        if isinstance(raw, list):
            return [str(x) for x in raw if x]
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [str(x) for x in parsed if x]
            except Exception:
                return []
        return []

    @staticmethod
    def _get_order_fill_details(
        kite: Any, order_id: str, fallback_price: float, shadow_mode: bool
    ) -> Tuple[int, float]:
        """Return (filled_quantity, average_price) from Kite order_history."""
        if shadow_mode or not kite or not order_id:
            return 0, round(fallback_price, 2)
        try:
            hist = kite.order_history(order_id)
            if hist:
                last = hist[-1]
                f_qty = int(last.get("filled_quantity") or 0)
                avg = float(last.get("average_price") or 0.0)
                return f_qty, round(avg if avg > 0 else fallback_price, 2)
        except Exception as e:
            log.warning("Could not read fill details for order %s: %s", order_id, e)
        return 0, round(fallback_price, 2)

    @classmethod
    def _get_fill_price(cls, kite: Any, order_id: str, fallback: float, shadow_mode: bool) -> float:
        _, avg = cls._get_order_fill_details(kite, order_id, fallback, shadow_mode=shadow_mode)
        return avg

    def _place_protection_gtts(
        self,
        kite: Any,
        symbol: str,
        tradingsymbol: str,
        exit_tx_type: str,
        sl: float,
        t1: float,
        t2: float,
        t1_lots: int,
        t2_lots: int,
        lot_size: int,
        last_price: float,
        atr_est: float,
        shadow_mode: bool,
    ) -> List[str]:
        from src.engine.live_trading import place_kite_gtt

        gtt_auth = authorize_broker_execution(
            symbol, operation="GTT_PROTECTION", scan_context={"strategy": "STOCKFUT", "asset_class": "STOCKFUT"}
        )
        if not gtt_auth.is_authorized and not gtt_auth.is_shadow:
            raise RuntimeError(f"GTT authorization denied: {gtt_auth.reason}")
        if gtt_auth.is_shadow:
            shadow_mode = True

        tick_size = self._resolve_tick_size(tradingsymbol)
        sl_buf = max(tick_size, float(self.cfg.get("gtt_sl_limit_buffer_atr", 0.3)) * max(atr_est, 1.0))
        tgt_buf = max(tick_size, 0.10)
        is_sell_exit = exit_tx_type.upper() == "SELL"
        sl_limit = max(tick_size, sl - sl_buf) if is_sell_exit else (sl + sl_buf)
        t1_limit = max(tick_size, t1 - tgt_buf) if is_sell_exit else (t1 + tgt_buf)
        t2_limit = max(tick_size, t2 - tgt_buf) if is_sell_exit else (t2 + tgt_buf)

        gtt_ids: List[str] = []
        try:
            if t1_lots > 0 and t1 > 0:
                gid1 = place_kite_gtt(
                    kite,
                    symbol=symbol,
                    exchange="NFO",
                    tradingsymbol=tradingsymbol,
                    transaction_type=exit_tx_type,
                    quantity=t1_lots * lot_size,
                    trigger_values=[sl, t1],
                    limit_prices=[sl_limit, t1_limit],
                    last_price=last_price,
                    shadow_mode=shadow_mode,
                    tick_size=tick_size,
                )
                if gid1:
                    gtt_ids.append(str(gid1))
                elif not shadow_mode:
                    raise RuntimeError("T1 GTT placement returned empty ID")

            if t2_lots > 0 and t2 > 0:
                gid2 = place_kite_gtt(
                    kite,
                    symbol=symbol,
                    exchange="NFO",
                    tradingsymbol=tradingsymbol,
                    transaction_type=exit_tx_type,
                    quantity=t2_lots * lot_size,
                    trigger_values=[sl, t2],
                    limit_prices=[sl_limit, t2_limit],
                    last_price=last_price,
                    shadow_mode=shadow_mode,
                    tick_size=tick_size,
                )
                if gid2:
                    gtt_ids.append(str(gid2))
                elif not shadow_mode:
                    raise RuntimeError("T2 GTT placement returned empty ID")
        except Exception:
            if gtt_ids:
                self._cancel_gtts(kite, gtt_ids, shadow_mode=shadow_mode, symbol=symbol)
            raise

        if not gtt_ids and not shadow_mode:
            raise RuntimeError("No GTT IDs returned from Kite")
        return gtt_ids

    @staticmethod
    def _cancel_pending_order(kite: Any, order_id: str, shadow_mode: bool) -> Tuple[str, str]:
        """Cancel a still-working order after confirmation timeout and return final (status, msg)."""
        if shadow_mode or not kite or not order_id:
            return "SHADOW" if shadow_mode else "REJECTED", "Skipped"
        try:
            kite.cancel_order(variety=kite.VARIETY_REGULAR, order_id=order_id)
        except Exception as e:
            log.warning("cancel_order failed for %s: %s", order_id, e)
        try:
            from src.engine.live_trading import confirm_order_fill
            return confirm_order_fill(kite, order_id, shadow_mode=False)
        except Exception as e:
            return "PENDING", str(e)

    @staticmethod
    def _tighten_sl_monotonically(side: str, current_sl: float, candidate_sl: Optional[float]) -> float:
        """Ensure runner SL updates never loosen an existing stop."""
        if not candidate_sl or candidate_sl <= 0:
            return current_sl
        if current_sl <= 0:
            return round(float(candidate_sl), 2)
        is_long = str(side).upper() in ("LONG", "BUY")
        tightened = max(current_sl, float(candidate_sl)) if is_long else min(current_sl, float(candidate_sl))
        return round(tightened, 2)

    @staticmethod
    def _resolve_triggered_gtt_price(
        kite: Any,
        gtt_ids: List[str],
        fallback: float,
        gtt_cache: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> float:
        """Inspect GTTs for triggered & filled order average_price (qty-weighted if >1); else fallback."""
        if not kite or not gtt_ids or (not gtt_cache and not hasattr(kite, "get_gtt")):
            return round(fallback, 2)
        total_val = 0.0
        total_wt = 0.0
        for gid in gtt_ids:
            try:
                g = gtt_cache.get(str(gid)) if gtt_cache else None
                if g is None and hasattr(kite, "get_gtt"):
                    g = kite.get_gtt(int(gid) if str(gid).isdigit() else gid)
                if not isinstance(g, dict):
                    continue
                if str(g.get("status", "")).lower() != "triggered":
                    continue
                for o in g.get("orders") or []:
                    oid = (((o or {}).get("result") or {}).get("order_result") or {}).get("order_id")
                    if oid and hasattr(kite, "order_history"):
                        hist = kite.order_history(oid) or []
                        if hist and isinstance(hist[-1], dict):
                            avg = hist[-1].get("average_price")
                            if isinstance(avg, (int, float)) and float(avg) > 0:
                                raw_qty = hist[-1].get("filled_quantity") or (o or {}).get("quantity") or 1
                                wt = float(raw_qty) if isinstance(raw_qty, (int, float)) and float(raw_qty) > 0 else 1.0
                                total_val += float(avg) * wt
                                total_wt += wt
            except Exception:
                continue
        if total_wt > 0:
            return round(total_val / total_wt, 2)
        return round(fallback, 2)

    def _cancel_gtts(
        self, kite: Any, gtt_ids: List[str], shadow_mode: bool, symbol: str = ""
    ) -> None:
        from src.engine.live_trading import cancel_kite_gtt

        cancel_auth = authorize_broker_execution(
            symbol or "STOCKFUT",
            operation="GTT_CANCEL",
            scan_context={"strategy": "STOCKFUT", "asset_class": "STOCKFUT"},
        )
        if not cancel_auth.is_authorized and not cancel_auth.is_shadow:
            log.warning("[%s] GTT cancel blocked by broker_gate: %s", symbol or "STOCKFUT", cancel_auth.reason)
            return
        if cancel_auth.is_shadow:
            shadow_mode = True

        for gid in gtt_ids:
            try:
                cancel_kite_gtt(kite, gid, shadow_mode=shadow_mode)
            except Exception as e:
                log.warning("Failed cancelling GTT %s: %s", gid, e)

    def enter(
        self,
        row: WatchRow,
        quote: Dict[str, Any],
        asof: Optional[datetime] = None,
        order_tag: Optional[str] = None,
    ) -> Optional[int]:
        """Place NRML futures entry order via broker_gate + attach OCO GTT SL/T1/T2."""
        from src.engine.live_trading import confirm_order_fill, place_kite_order

        auth = authorize_broker_execution(
            row.symbol,
            operation="ENTRY",
            scan_context={"strategy": "STOCKFUT", "asset_class": "STOCKFUT", "expiry": row.expiry},
        )
        if not auth.is_authorized and not auth.is_shadow:
            log.warning("[%s] LiveExecutor entry blocked by broker_gate: %s", row.symbol, auth.reason)
            return None

        shadow_mode = bool(auth.is_shadow)
        kite = self._get_kite()
        if not kite and not shadow_mode:
            log.error("[%s] Kite client unavailable for LiveExecutor entry; failing closed", row.symbol)
            return None

        ltp = float(quote.get("price") or 0.0)
        if ltp <= 0:
            log.warning("[%s] Invalid LTP in LiveExecutor.enter; skipping", row.symbol)
            return None

        now_dt = asof or datetime.now(IST)
        now_iso = now_dt.isoformat()
        t1_lots, t2_lots = split_lots(row.lots)
        total_qty = row.lots * row.lot_size
        is_long = row.side.upper() == "LONG"
        entry_tx = "BUY" if is_long else "SELL"
        exit_tx = "SELL" if is_long else "BUY"
        client_oid = f"SF_{row.symbol}_{uuid.uuid4().hex[:8]}"
        tag = order_tag or f"SF_LIVE_{row.symbol}"

        insert_stockfut_order_intent({
            "intent_id": client_oid,
            "order_tag": tag,
            "symbol": row.symbol,
            "tradingsymbol": row.tradingsymbol,
            "side": entry_tx,
            "quantity": total_qty,
            "order_type": "LIMIT",
            "price": ltp,
            "status": "PENDING",
        })

        tick_size = self._resolve_tick_size(row.tradingsymbol)
        try:
            order_id = place_kite_order(
                kite,
                symbol=row.symbol,
                exchange="NFO",
                tradingsymbol=row.tradingsymbol,
                transaction_type=entry_tx,
                quantity=total_qty,
                shadow_mode=shadow_mode,
                expected_price=ltp,
                tick_size=tick_size,
                lot_size=row.lot_size,
                best_bid=quote.get("bid"),
                best_ask=quote.get("ask"),
            )
            b_status, b_msg = confirm_order_fill(kite, order_id, shadow_mode=shadow_mode)
            if b_status == "PENDING" and not shadow_mode:
                log.warning("[%s] LiveExecutor entry order %s timed out PENDING; cancelling to prevent orphan fill", row.symbol, order_id)
                b_status, b_msg = self._cancel_pending_order(kite, order_id, shadow_mode=False)
        except Exception as e:
            update_stockfut_order_intent(client_oid, status="FAILED", rejection_reason=str(e))
            log.error("[%s] LiveExecutor entry order failed: %s", row.symbol, e)
            return None

        actual_lots = row.lots
        if b_status not in ("COMPLETE", "SHADOW"):
            filled_qty, avg_px = self._get_order_fill_details(
                kite, order_id, ltp, shadow_mode=shadow_mode
            )
            if not shadow_mode and filled_qty > 0:
                actual_lots = max(1, filled_qty // max(1, row.lot_size))
                t1_lots, t2_lots = split_lots(actual_lots)
                total_qty = filled_qty
                fill_price = avg_px
                update_stockfut_order_intent(
                    client_oid,
                    status="PARTIAL",
                    broker_order_id=order_id,
                    rejection_reason=f"PARTIAL_FILL_{filled_qty}:{b_msg}",
                )
                log.warning(
                    "[%s] Entry order %s partially filled %d/%d; managing & protecting filled qty",
                    row.symbol, order_id, filled_qty, row.lots * row.lot_size,
                )
            else:
                update_stockfut_order_intent(client_oid, status=b_status, broker_order_id=order_id, rejection_reason=b_msg)
                log.warning("[%s] LiveExecutor entry order %s not filled (%s: %s)", row.symbol, order_id, b_status, b_msg)
                return None
        else:
            fill_price = self._get_fill_price(kite, order_id, ltp, shadow_mode=shadow_mode)
            update_stockfut_order_intent(client_oid, status=b_status, broker_order_id=order_id)

        # Attach OCO GTT protection (SL/T1 + SL/T2); emergency flatten on failure
        atr_est = float(row.atr or abs(row.planned_entry - row.sl) or 1.0)
        try:
            gtt_ids = self._place_protection_gtts(
                kite=kite,
                symbol=row.symbol,
                tradingsymbol=row.tradingsymbol,
                exit_tx_type=exit_tx,
                sl=row.sl,
                t1=row.t1,
                t2=row.t2,
                t1_lots=t1_lots,
                t2_lots=t2_lots,
                lot_size=row.lot_size,
                last_price=fill_price,
                atr_est=atr_est,
                shadow_mode=shadow_mode,
            )
        except Exception as gtt_exc:
            log.critical("[%s] GTT protection failed after fill (%s); triggering EMERGENCY FLATTEN!", row.symbol, gtt_exc)
            if not shadow_mode:
                try:
                    flat_id = place_kite_order(
                        kite,
                        symbol=row.symbol,
                        exchange="NFO",
                        tradingsymbol=row.tradingsymbol,
                        transaction_type=exit_tx,
                        quantity=total_qty,
                        shadow_mode=False,
                        expected_price=fill_price,
                        tick_size=tick_size,
                        lot_size=row.lot_size,
                    )
                    flat_status, flat_msg = confirm_order_fill(kite, flat_id, shadow_mode=False)
                    if flat_status == "PENDING":
                        flat_status, flat_msg = self._cancel_pending_order(kite, flat_id, shadow_mode=False)
                    if flat_status != "COMPLETE":
                        update_stockfut_order_intent(
                            client_oid,
                            status="UNPROTECTED_FLATTEN_FAILED",
                            rejection_reason=f"{flat_status}: {flat_msg}",
                        )
                        log.critical(
                            "[%s] EMERGENCY FLATTEN NOT COMPLETE (%s: %s) for qty=%d!",
                            row.symbol, flat_status, flat_msg, total_qty,
                        )
                except Exception as flat_exc:
                    update_stockfut_order_intent(
                        client_oid,
                        status="UNPROTECTED_FLATTEN_FAILED",
                        rejection_reason=str(flat_exc),
                    )
                    log.critical("[%s] EMERGENCY FLATTEN FAILED: %s", row.symbol, flat_exc)
            return None

        mode_label = "SHADOW" if shadow_mode else "LIVE"
        tag = order_tag or f"SF_{mode_label}_{row.symbol}"
        trade_data = {
            "symbol": row.symbol,
            "tradingsymbol": row.tradingsymbol,
            "expiry": row.expiry,
            "side": row.side,
            "lots": actual_lots,
            "lot_size": row.lot_size,
            "entry_price": fill_price,
            "entry_time": now_iso,
            "sl": row.sl,
            "initial_sl": row.sl,
            "t1": row.t1,
            "t2": row.t2,
            "t1_lots": t1_lots,
            "t2_lots": t2_lots,
            "remaining_qty": total_qty,
            "gtt_ids": gtt_ids,
            "status": "OPEN",
            "snapshot_id": row.snapshot_id,
            "mode": mode_label,
            "order_tag": tag,
        }
        trade_id = insert_stockfut_trade(trade_data)
        log.info(
            "[%s] %s trade #%d entered (%s): %s %d lots @ ₹%.2f | GTTs=%s",
            row.symbol, mode_label, trade_id, tag, row.side, row.lots, fill_price, gtt_ids,
        )
        log_stockfut_decision(
            kind=f"{mode_label}_ENTRY",
            symbol=row.symbol,
            payload={
                "trade_id": trade_id,
                "broker_order_id": order_id,
                "fill_price": fill_price,
                "lots": row.lots,
                "gtt_ids": gtt_ids,
                "order_tag": tag,
            },
            snapshot_id=row.snapshot_id,
        )
        return trade_id

    def apply_exit(
        self,
        trade_id: int,
        decision: ExitDecision,
        quote: Dict[str, Any],
        asof: Optional[datetime] = None,
    ) -> bool:
        """Execute broker exit or GTT update for an open LIVE/SHADOW trade.
        Returns True if the trade was updated or closed, False otherwise.
        """
        from src.engine.live_trading import confirm_order_fill, place_kite_order

        trade = get_stockfut_trade_by_id(trade_id)
        if not trade or trade.get("status") not in ("OPEN", "PARTIAL"):
            return False

        symbol = str(trade["symbol"])
        trade_mode = str(trade.get("mode") or "LIVE").upper()
        shadow_mode = trade_mode == "SHADOW"

        if not shadow_mode:
            auth = authorize_broker_execution(
                symbol, operation="EXIT", scan_context={"strategy": "STOCKFUT", "asset_class": "STOCKFUT"}
            )
            if not auth.is_authorized:
                log.warning("[%s] LiveExecutor exit blocked by broker_gate (%s); keeping real trade #%d OPEN", symbol, auth.reason, trade_id)
                return False
        kite = self._get_kite()
        if not kite and not shadow_mode:
            log.error("[%s] Kite client unavailable for LiveExecutor.apply_exit #%d", symbol, trade_id)
            return False

        now_dt = asof or datetime.now(IST)
        now_iso = now_dt.isoformat()
        ltp = float(quote.get("price") or 0.0)
        side = str(trade.get("side", "LONG")).upper()
        exit_tx = "SELL" if side == "LONG" else "BUY"
        entry_price = float(trade["entry_price"])
        lot_size = int(trade["lot_size"])
        initial_sl = float(trade.get("initial_sl") or trade["sl"])
        initial_risk_per_share = abs(entry_price - initial_sl)
        old_gtts = self._parse_gtt_ids(trade.get("gtt_ids"))

        if decision.action == "TIGHTEN_SL" and decision.new_sl:
            self._cancel_gtts(kite, old_gtts, shadow_mode=shadow_mode)
            rem_lots = max(1, int(trade["remaining_qty"]) // lot_size)
            try:
                new_gtts = self._place_protection_gtts(
                    kite=kite,
                    symbol=symbol,
                    tradingsymbol=trade["tradingsymbol"],
                    exit_tx_type=exit_tx,
                    sl=decision.new_sl,
                    t1=float(trade["t1"]) if trade.get("status") == "OPEN" else 0.0,
                    t2=float(trade["t2"]),
                    t1_lots=int(trade.get("t1_lots") or 0) if trade.get("status") == "OPEN" else 0,
                    t2_lots=rem_lots if trade.get("status") == "PARTIAL" else int(trade.get("t2_lots") or rem_lots),
                    lot_size=lot_size,
                    last_price=ltp or entry_price,
                    atr_est=initial_risk_per_share or 1.0,
                    shadow_mode=shadow_mode,
                )
            except Exception as g_exc:
                log.critical("[%s] Failed placing tightened SL GTT for #%d (%s)", symbol, trade_id, g_exc)
                update_stockfut_trade(trade_id, {"sl": decision.new_sl, "gtt_ids": []})
                return True
            update_stockfut_trade(trade_id, {"sl": decision.new_sl, "gtt_ids": new_gtts})
            return True

        if decision.action not in ("PARTIAL_T1", "EXIT_ALL"):
            return False

        qty_to_close = (decision.lots * lot_size) if decision.action == "PARTIAL_T1" else int(trade["remaining_qty"])
        if qty_to_close <= 0:
            return False

        if not shadow_mode:
            broker_qty = self._get_live_broker_position_qty(kite, str(trade["tradingsymbol"]))
            if broker_qty is None:
                log.warning(
                    "[%s] LiveExecutor aborting %s for #%d: broker position qty unavailable",
                    symbol, decision.rule, trade_id,
                )
                return False
            if broker_qty is not None:
                same_dir = (side == "LONG" and broker_qty > 0) or (side == "SHORT" and broker_qty < 0)
                if broker_qty == 0 or not same_dir:
                    log.warning(
                        "[%s] LiveExecutor skipping %s for #%d: broker already flat/opposite (qty=%d); syncing DB",
                        symbol, decision.rule, trade_id, broker_qty,
                    )
                    self._cancel_gtts(kite, old_gtts, shadow_mode=False)
                    close_qty = int(trade["remaining_qty"])
                    close_lots = max(1, close_qty // max(1, lot_size))
                    resolved_exit_px = self._resolve_triggered_gtt_price(kite, old_gtts, ltp or entry_price)
                    tx_costs = calculate_transaction_costs(
                        option_type="FUT",
                        side=side,
                        entry_premium=0.0,
                        entry_underlying=entry_price,
                        exit_premium=0.0,
                        exit_underlying=resolved_exit_px,
                        lot_size=lot_size,
                        lots=close_lots,
                        symbol=symbol,
                    ) if close_qty > 0 else 0.0
                    gross = (
                        (resolved_exit_px - entry_price) * close_qty
                        if side == "LONG"
                        else (entry_price - resolved_exit_px) * close_qty
                    ) if close_qty > 0 else 0.0
                    total_gross = float(trade.get("gross_pnl", 0.0)) + gross
                    total_tx = float(trade.get("tx_costs", 0.0)) + tx_costs
                    total_net = total_gross - total_tx
                    total_initial_risk = initial_risk_per_share * int(trade["lots"]) * lot_size
                    pnl_r = round(total_net / total_initial_risk, 2) if total_initial_risk > 0 else 0.0
                    close_stockfut_trade(
                        trade_id=trade_id,
                        exit_price=resolved_exit_px,
                        exit_time=now_iso,
                        exit_reason=f"RECONCILE_FLAT_{decision.rule}",
                        pnl=round(total_net, 2),
                        pnl_r=pnl_r,
                        gross_pnl=round(total_gross, 2),
                        tx_costs=round(total_tx, 2),
                    )
                    return True

                abs_b_qty = abs(broker_qty)
                if decision.action == "PARTIAL_T1":
                    t2_target_qty = max(0, int(trade.get("t2_lots") or 0) * lot_size)
                    if t2_target_qty > 0 and abs_b_qty <= t2_target_qty:
                        log.info(
                            "[%s] LiveExecutor #%d T1 already booked on broker (rem=%d); updating runner SL GTT only",
                            symbol, trade_id, abs_b_qty,
                        )
                        self._cancel_gtts(kite, old_gtts, shadow_mode=False)
                        booked_qty = max(0, int(trade["remaining_qty"]) - abs_b_qty)
                        booked_lots = max(1, booked_qty // max(1, lot_size)) if booked_qty > 0 else 0
                        t1_px = self._resolve_triggered_gtt_price(kite, old_gtts, ltp or float(trade.get("t1") or entry_price))
                        t1_tx = calculate_transaction_costs(
                            option_type="FUT",
                            side=side,
                            entry_premium=0.0,
                            entry_underlying=entry_price,
                            exit_premium=0.0,
                            exit_underlying=t1_px,
                            lot_size=lot_size,
                            lots=booked_lots,
                            symbol=symbol,
                        ) if booked_qty > 0 else 0.0
                        t1_gross = (
                            (t1_px - entry_price) * booked_qty
                            if side == "LONG"
                            else (entry_price - t1_px) * booked_qty
                        ) if booked_qty > 0 else 0.0

                        new_sl = self._tighten_sl_monotonically(side, float(trade["sl"]), decision.new_sl)
                        rem_lots = max(0, abs_b_qty // lot_size)
                        try:
                            new_gtts = self._place_protection_gtts(
                                kite=kite,
                                symbol=symbol,
                                tradingsymbol=trade["tradingsymbol"],
                                exit_tx_type=exit_tx,
                                sl=new_sl,
                                t1=0.0,
                                t2=float(trade["t2"]),
                                t1_lots=0,
                                t2_lots=rem_lots,
                                lot_size=lot_size,
                                last_price=ltp or entry_price,
                                atr_est=initial_risk_per_share or 1.0,
                                shadow_mode=False,
                            ) if rem_lots > 0 else []
                        except Exception as g_exc:
                            log.critical("[%s] Runner GTT placement failed after broker T1 partial for #%d: %s", symbol, trade_id, g_exc)
                            new_gtts = []
                        total_gross = float(trade.get("gross_pnl", 0.0)) + t1_gross
                        total_tx = float(trade.get("tx_costs", 0.0)) + t1_tx
                        update_stockfut_trade(trade_id, {
                            "remaining_qty": abs_b_qty,
                            "status": "PARTIAL",
                            "sl": new_sl,
                            "gtt_ids": new_gtts,
                            "gross_pnl": round(total_gross, 2),
                            "tx_costs": round(total_tx, 2),
                            "pnl": round(total_gross - total_tx, 2),
                        })
                        return True
                qty_to_close = min(qty_to_close, abs_b_qty)

        self._cancel_gtts(kite, old_gtts, shadow_mode=shadow_mode)
        tick_size = self._resolve_tick_size(str(trade["tradingsymbol"]))

        def _rearm_on_abort() -> None:
            if shadow_mode:
                return
            try:
                b_qty = self._get_live_broker_position_qty(kite, str(trade["tradingsymbol"]))
                if b_qty is not None and b_qty != 0:
                    rem_lots_cur = max(1, abs(b_qty) // max(1, lot_size))
                    is_open_state = str(trade.get("status", "OPEN")).upper() == "OPEN"
                    t1_l = min(int(trade.get("t1_lots") or 0), rem_lots_cur) if is_open_state else 0
                    t2_l = max(0, rem_lots_cur - t1_l)
                    rearmed = self._place_protection_gtts(
                        kite=kite,
                        symbol=symbol,
                        tradingsymbol=trade["tradingsymbol"],
                        exit_tx_type=exit_tx,
                        sl=float(trade["sl"]),
                        t1=float(trade["t1"]) if (is_open_state and t1_l > 0) else 0.0,
                        t2=float(trade["t2"]),
                        t1_lots=t1_l,
                        t2_lots=t2_l,
                        lot_size=lot_size,
                        last_price=ltp or entry_price,
                        atr_est=initial_risk_per_share or 1.0,
                        shadow_mode=False,
                    )
                    update_stockfut_trade(trade_id, {"gtt_ids": rearmed})
            except Exception as rearm_err:
                log.critical("[%s] Failed re-arming GTT after aborted exit #%d: %s", symbol, trade_id, rearm_err)

        try:
            oid = place_kite_order(
                kite,
                symbol=symbol,
                exchange="NFO",
                tradingsymbol=trade["tradingsymbol"],
                transaction_type=exit_tx,
                quantity=qty_to_close,
                shadow_mode=shadow_mode,
                expected_price=ltp or entry_price,
                tick_size=tick_size,
                lot_size=lot_size,
                best_bid=quote.get("bid"),
                best_ask=quote.get("ask"),
            )
            b_status, b_msg = confirm_order_fill(kite, oid, shadow_mode=shadow_mode)
            if b_status == "PENDING" and not shadow_mode:
                log.warning("[%s] Exit order %s timed out PENDING; cancelling and rechecking", symbol, oid)
                b_status, b_msg = self._cancel_pending_order(kite, oid, shadow_mode=False)
        except Exception as e:
            log.error("[%s] LiveExecutor exit order failed for #%d: %s", symbol, trade_id, e)
            _rearm_on_abort()
            return False

        if b_status not in ("COMPLETE", "SHADOW"):
            log.warning("[%s] LiveExecutor exit order %s not filled (%s: %s)", symbol, oid, b_status, b_msg)
            _rearm_on_abort()
            return False

        exit_price = self._get_fill_price(kite, oid, ltp or entry_price, shadow_mode=shadow_mode)
        close_lots = max(1, qty_to_close // lot_size)
        tx_costs = calculate_transaction_costs(
            option_type="FUT",
            side=side,
            entry_premium=0.0,
            entry_underlying=entry_price,
            exit_premium=0.0,
            exit_underlying=exit_price,
            lot_size=lot_size,
            lots=close_lots,
            symbol=symbol,
        )
        gross = (exit_price - entry_price) * qty_to_close if side == "LONG" else (entry_price - exit_price) * qty_to_close

        if decision.action == "PARTIAL_T1":
            new_rem_qty = max(0, int(trade["remaining_qty"]) - qty_to_close)
            total_gross = float(trade.get("gross_pnl", 0.0)) + gross
            total_tx = float(trade.get("tx_costs", 0.0)) + tx_costs
            total_net = total_gross - total_tx
            if new_rem_qty <= 0:
                total_initial_risk = initial_risk_per_share * int(trade["lots"]) * lot_size
                pnl_r = round(total_net / total_initial_risk, 2) if total_initial_risk > 0 else 0.0
                close_stockfut_trade(
                    trade_id=trade_id,
                    exit_price=exit_price,
                    exit_time=now_iso,
                    exit_reason=decision.rule,
                    pnl=round(total_net, 2),
                    pnl_r=pnl_r,
                    gross_pnl=round(total_gross, 2),
                    tx_costs=round(total_tx, 2),
                )
                return True

            new_sl = self._tighten_sl_monotonically(side, float(trade["sl"]), decision.new_sl)
            rem_lots = max(0, new_rem_qty // lot_size)
            try:
                new_gtts = self._place_protection_gtts(
                    kite=kite,
                    symbol=symbol,
                    tradingsymbol=trade["tradingsymbol"],
                    exit_tx_type=exit_tx,
                    sl=new_sl,
                    t1=0.0,
                    t2=float(trade["t2"]),
                    t1_lots=0,
                    t2_lots=rem_lots,
                    lot_size=lot_size,
                    last_price=exit_price,
                    atr_est=initial_risk_per_share or 1.0,
                    shadow_mode=shadow_mode,
                ) if rem_lots > 0 else []
            except Exception as g_exc:
                log.critical("[%s] Runner GTT placement failed after T1 partial for #%d: %s", symbol, trade_id, g_exc)
                new_gtts = []
            update_stockfut_trade(trade_id, {
                "remaining_qty": new_rem_qty,
                "status": "PARTIAL",
                "sl": new_sl,
                "gtt_ids": new_gtts,
                "gross_pnl": round(total_gross, 2),
                "tx_costs": round(total_tx, 2),
                "pnl": round(total_net, 2),
            })
            return True
        else:
            total_gross = float(trade.get("gross_pnl", 0.0)) + gross
            total_tx = float(trade.get("tx_costs", 0.0)) + tx_costs
            total_net = total_gross - total_tx
            total_initial_risk = initial_risk_per_share * int(trade["lots"]) * lot_size
            pnl_r = round(total_net / total_initial_risk, 2) if total_initial_risk > 0 else 0.0
            close_stockfut_trade(
                trade_id=trade_id,
                exit_price=exit_price,
                exit_time=now_iso,
                exit_reason=decision.rule,
                pnl=round(total_net, 2),
                pnl_r=pnl_r,
                gross_pnl=round(total_gross, 2),
                tx_costs=round(total_tx, 2),
            )
            return True


def journal_row(row: WatchRow, outcome: str, reason: str = "") -> None:
    """Record journal entry and update watchlist status."""
    log_stockfut_decision(
        kind="JOURNAL",
        symbol=row.symbol,
        payload={"outcome": outcome, "reason": reason, "planned_entry": row.planned_entry},
        snapshot_id=row.snapshot_id,
    )
