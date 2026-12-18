"""Stock Futures Trade Executor (Paper & Live).
Implements Sections 6.1, 6.2, 6.6 & Tasks 12, 13:
- Paper execution: fills at 09:30 quote +/- (half spread + 1 tick) with exact accounting costs.
- Live execution: strict validation, marketable limit, fill verification, GTT-OCO placement,
  and emergency flatten on protection failure.
"""

from __future__ import annotations

import json
import logging
import math
import uuid
from dataclasses import asdict
from datetime import datetime, timezone, timedelta
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from config.stockfut_loader import load_stockfut_config
from src.engine.accounting import calculate_transaction_costs
from src.engine.broker_gate import authorize_broker_execution
from src.engine.capital_allocator import split_lots
from src.fetchers.kite_fetcher import get_kite_data_client
from src.models.schema import (
    close_stockfut_trade,
    get_pending_stockfut_orders,
    get_stockfut_trade_by_id,
    insert_stockfut_order_intent,
    insert_stockfut_trade,
    log_stockfut_decision,
    update_stockfut_order_intent,
    update_stockfut_trade,
    update_stockfut_watchlist_status,
)
from src.stockfut.exits import ExitDecision, resolve_trade_atr
from src.stockfut.portfolio_risk import is_halted
from src.stockfut.setups import WatchRow

log = logging.getLogger("stockfut.executor")
IST = timezone(timedelta(hours=5, minutes=30))


def is_current_futures_quote(quote: Dict[str, Any]) -> bool:
    stamp = quote.get("timestamp")
    if not stamp:
        return False
    try:
        asof = datetime.fromisoformat(str(stamp))
    except (TypeError, ValueError):
        return False
    if asof.tzinfo is None:
        asof = asof.replace(tzinfo=IST)
    return -5 <= (datetime.now(IST) - asof).total_seconds() <= 60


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

            update_stockfut_trade(trade_id, updates, asof=now_iso)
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
        self.entry_preflight_rejection: Optional[str] = None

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
                        if math.isfinite(t_val) and t_val > 0:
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
            quantities = []
            for p in pos_data["net"]:
                if (
                    str(p.get("exchange", "")).upper() == "NFO"
                    and str(p.get("tradingsymbol", "")).upper() == ts_upper
                    and str(p.get("product", "")).upper() == "NRML"
                ):
                    quantities.append(int(p["quantity"]))
            return quantities[0] if len(quantities) == 1 else None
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
        save_ids: Optional[Callable[[List[str]], None]] = None,
    ) -> List[str]:
        from src.engine.live_trading import place_kite_gtt

        gtt_auth = authorize_broker_execution(
            symbol, operation="GTT_PROTECTION", scan_context={"strategy": "STOCKFUT", "asset_class": "STOCKFUT"}
        )
        if not gtt_auth.is_authorized and not shadow_mode:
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
                    if save_ids:
                        save_ids(gtt_ids)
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
                    if save_ids:
                        save_ids(gtt_ids)
                elif not shadow_mode:
                    raise RuntimeError("T2 GTT placement returned empty ID")
        except Exception:
            if gtt_ids and self._cancel_gtts(kite, gtt_ids, shadow_mode=shadow_mode, symbol=symbol):
                if save_ids:
                    save_ids([])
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
        self, kite: Any, gtt_ids: List[str], shadow_mode: bool, symbol: str = "",
        *, cancel_working: bool = False,
    ) -> bool:
        from src.engine.live_trading import cancel_kite_gtt

        if not gtt_ids:
            return True
        cancel_auth = authorize_broker_execution(
            symbol or "STOCKFUT",
            operation="GTT_PROTECTION",
            scan_context={"strategy": "STOCKFUT", "asset_class": "STOCKFUT"},
        )
        if not cancel_auth.is_authorized and not shadow_mode:
            log.warning("[%s] GTT cancel blocked by broker_gate: %s", symbol or "STOCKFUT", cancel_auth.reason)
            return False

        cancelled = True
        for gid in gtt_ids:
            if gid.startswith("sh-gtt-"):
                continue
            try:
                state = "active" if shadow_mode else self._gtt_cancel_state(kite, gid, cancel_working)
                if state == "unknown" or (state == "active" and not cancel_kite_gtt(kite, gid, shadow_mode=shadow_mode)):
                    cancelled = False
            except Exception as e:
                log.warning("Failed cancelling GTT %s: %s", gid, e)
                cancelled = False
        return cancelled

    @classmethod
    def _gtt_cancel_state(cls, kite: Any, gid: str, cancel_working: bool) -> str:
        try:
            record = kite.get_gtt(int(gid) if gid.isdigit() else gid)
        except Exception as exc:
            if getattr(exc, "code", None) in (404, 410):
                return "done"
            raise
        if not isinstance(record, dict):
            return "unknown"
        state = str(record.get("status") or "").lower()
        if state in ("active", "disabled", "expired", "cancelled", "rejected", "deleted"):
            return "active" if state == "active" else "done"
        if state != "triggered":
            return "unknown"
        matched = False
        for order in record.get("orders") or []:
            result = (order or {}).get("result") or {}
            order_result = result.get("order_result") or {}
            oid = order_result.get("order_id")
            if oid:
                matched = True
                history = kite.order_history(oid)
                if not history:
                    return "unknown"
                status = history[-1].get("status")
                if cancel_working and status in ("OPEN", "TRIGGER PENDING", "VALIDATION PENDING"):
                    status, _ = cls._cancel_pending_order(kite, oid, shadow_mode=False)
                    latest = kite.order_history(oid)
                    if not latest or latest[-1].get("filled_quantity") != 0:
                        return "unknown"
                if status not in ("COMPLETE", "CANCELLED", "REJECTED"):
                    return "unknown"
            elif order_result.get("status") == "failed":
                matched = True
            elif result:
                return "unknown"
        return "done" if matched else "unknown"

    def _protect_trade(
        self, kite: Any, trade: Dict[str, Any], last_price: float, shadow_mode: bool
    ) -> bool:
        trade_id = int(trade["id"])
        lot_size = int(trade["lot_size"])
        lots, remainder = divmod(int(trade["remaining_qty"]), lot_size)
        if not lots or remainder:
            log.critical("Cannot protect non-lot-aligned STOCKFUT position #%d", trade_id)
            return False
        t1_lots = min(lots, int(trade["t1_lots"])) if trade["status"] == "OPEN" else 0
        try:
            self._place_protection_gtts(
                kite=kite, symbol=trade["symbol"], tradingsymbol=trade["tradingsymbol"],
                exit_tx_type="SELL" if trade["side"] == "LONG" else "BUY",
                sl=float(trade["sl"]), t1=float(trade["t1"]), t2=float(trade["t2"]),
                t1_lots=t1_lots, t2_lots=lots - t1_lots, lot_size=lot_size,
                last_price=last_price, atr_est=resolve_trade_atr(trade), shadow_mode=shadow_mode,
                save_ids=lambda ids: update_stockfut_trade(trade_id, {"gtt_ids": ids}),
            )
        except Exception:
            log.exception("Could not protect STOCKFUT trade #%d", trade_id)
            return False
        return True

    def _submit(
        self, kite: Any, *, symbol: str, tradingsymbol: str, side: str,
        quantity: int, lot_size: int, price: float, shadow_mode: bool,
        recovery: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        from src.engine.live_trading import confirm_order_fill, place_kite_order

        tag = "SF" + uuid.uuid4().hex[:18]
        intent = {
            "intent_id": tag, "order_tag": tag, "symbol": symbol,
            "tradingsymbol": tradingsymbol, "side": side, "quantity": quantity,
            "order_type": "LIMIT", "price": price,
        }
        if not shadow_mode and not insert_stockfut_order_intent({
            **intent, "status": "RECOVERY_PENDING", "recovery": recovery,
        }):
            return None
        try:
            oid = place_kite_order(
                kite, symbol=symbol, exchange="NFO", tradingsymbol=tradingsymbol,
                transaction_type=side, quantity=quantity, shadow_mode=shadow_mode,
                expected_price=price, tick_size=self._resolve_tick_size(tradingsymbol),
                lot_size=lot_size, stockfut_order_tag=tag,
                stockfut_entry_limit=price if recovery["kind"] == "ENTRY" else None,
            )
            if not shadow_mode:
                update_stockfut_order_intent(tag, "RECOVERY_PENDING", broker_order_id=oid)
            status, _ = confirm_order_fill(kite, oid, shadow_mode=shadow_mode)
            if shadow_mode:
                return {"order_id": oid, "qty": quantity, "price": price, "intent_id": None}
            if status == "PENDING":
                status, _ = self._cancel_pending_order(kite, oid, shadow_mode=False)
            return self._read_terminal_order(kite, {**intent, "broker_order_id": oid}, status)
        except Exception:
            log.exception("[%s] STOCKFUT order %s requires reconciliation", symbol, tag)
            return None

    @staticmethod
    def _read_terminal_order(
        kite: Any, intent: Dict[str, Any], confirmed_status: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        oid = intent.get("broker_order_id")
        tag = str(intent["intent_id"])
        if not oid:
            matches = [
                o for o in kite.orders()
                if o.get("tag") == tag and o.get("exchange") == "NFO"
                and o.get("product") == "NRML" and o.get("tradingsymbol") == intent["tradingsymbol"]
                and o.get("transaction_type") == intent["side"] and o.get("order_id")
            ]
            if len(matches) != 1:
                return None
            oid = str(matches[0]["order_id"])
            update_stockfut_order_intent(tag, "RECOVERY_PENDING", broker_order_id=oid)
        history = kite.order_history(oid) or []
        if not history:
            return None
        last = history[-1]
        status = last.get("status") or confirmed_status
        if status not in ("COMPLETE", "CANCELLED", "REJECTED"):
            return None
        if "filled_quantity" not in last:
            return None
        qty = int(last["filled_quantity"])
        price = float(last.get("average_price") or 0)
        if qty < 0 or qty > int(intent["quantity"]) or (qty and price <= 0):
            return None
        if status == "COMPLETE" and qty != int(intent["quantity"]):
            return None
        if not qty:
            update_stockfut_order_intent(tag, status)
        fill_time = last.get("exchange_update_timestamp") or last.get("exchange_timestamp")
        timestamp = datetime.fromisoformat(str(fill_time)) if fill_time else None
        if timestamp and timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=IST)
        return {"order_id": oid, "qty": qty, "price": price, "intent_id": tag, "time": timestamp, "status": status}

    def recover_orders(self, kite: Any, asof: datetime) -> Set[str]:
        """Apply terminal fills before position reconciliation. Quarantine uncertain contracts."""
        blocked: Set[str] = set()
        for order in get_pending_stockfut_orders():
            tsym = str(order["tradingsymbol"])
            try:
                fill = self._read_terminal_order(kite, order)
                if fill is None:
                    blocked.add(tsym)
                    continue
                if not fill["qty"]:
                    continue
                context = json.loads(order["recovery_json"])
                if context["kind"] == "ENTRY":
                    self._apply_entry_fill(
                        kite, WatchRow(**context["row"]), fill, datetime.fromisoformat(context["time"]),
                        context["order_tag"], shadow_mode=False,
                    )
                else:
                    trade = get_stockfut_trade_by_id(context["trade_id"])
                    if not trade or trade["status"] not in ("OPEN", "PARTIAL"):
                        blocked.add(tsym)
                        continue
                    self._apply_exit_fill(
                        kite, trade, ExitDecision(**context["decision"]), fill, fill.get("time") or asof,
                        shadow_mode=False,
                    )
            except Exception:
                blocked.add(tsym)
                log.exception("[%s] STOCKFUT order %s recovery failed", tsym, order["intent_id"])
        return blocked | {str(o["tradingsymbol"]) for o in get_pending_stockfut_orders()}

    def _projected_margin_rejection(self, kite: Any, row: WatchRow, price: float) -> Optional[str]:
        """Check shared equity funds against this exact NRML order before submission."""
        try:
            order = {
                "exchange": "NFO",
                "tradingsymbol": row.tradingsymbol,
                "transaction_type": "BUY" if row.side == "LONG" else "SELL",
                "variety": "regular",
                "product": "NRML",
                "order_type": "LIMIT",
                "quantity": row.lots * row.lot_size,
                "price": price,
                "trigger_price": 0,
            }
            estimate, = kite.order_margins([order])
            required = float(estimate["total"])
            charges = float((estimate.get("charges") or {}).get("total", 0))
            funds = kite.margins("equity")
            available = float(funds["net"])
            debits = float(funds["utilised"]["debits"])
            minimum = float(self.cfg.get("margin_headroom_min_pct", 0.20))
            if not all(math.isfinite(value) for value in (required, charges, available, debits, minimum)):
                return "MARGIN_PREFLIGHT_INVALID"
            if required <= 0 or charges < 0 or not 0 <= minimum <= 1:
                return "MARGIN_PREFLIGHT_INVALID"
            remaining = available - required - charges
            total = available + max(0.0, debits)
            if remaining < 0 or total <= 0:
                return "PROJECTED_MARGIN_INSUFFICIENT"
            headroom = remaining / total
            if headroom < minimum:
                return f"PROJECTED_MARGIN_HEADROOM_BREACH ({headroom:.1%} < {minimum:.1%})"
        except Exception as exc:
            log.warning("[%s] Stock futures margin preflight failed: %s", row.symbol, type(exc).__name__)
            return "MARGIN_PREFLIGHT_UNAVAILABLE"
        return None

    def enter(
        self, row: WatchRow, quote: Dict[str, Any], asof: Optional[datetime] = None,
        order_tag: Optional[str] = None, *, expected_mode: Optional[str] = None,
    ) -> Optional[int]:
        self.entry_preflight_rejection = None
        context = {"strategy": "STOCKFUT", "asset_class": "STOCKFUT", "expiry": row.expiry}
        auth = authorize_broker_execution(row.symbol, operation="ENTRY", scan_context=context)
        if not auth.is_authorized and not auth.is_shadow:
            self.entry_preflight_rejection = auth.reason
            return None
        shadow_mode = bool(auth.is_shadow)
        if expected_mode is not None and expected_mode != ("SHADOW" if shadow_mode else "LIVE"):
            self.entry_preflight_rejection = "ENTRY_MODE_CHANGED"
            return None
        kite = self._get_kite()
        price = float(quote.get("ask" if row.side == "LONG" else "bid") or quote.get("price") or 0)
        if not math.isfinite(price) or price <= 0 or (not kite and not shadow_mode):
            return None
        if not shadow_mode:
            # Never round through the executable price used by the risk check.
            tick = self._resolve_tick_size(row.tradingsymbol)
            if not math.isclose(round(price / tick) * tick, price, rel_tol=0.0, abs_tol=1e-7):
                self.entry_preflight_rejection = "ENTRY_LIMIT_NOT_TICK_ALIGNED"
                return None
            self.entry_preflight_rejection = self._projected_margin_rejection(kite, row, price)
            if self.entry_preflight_rejection:
                return None
            halted, reason = is_halted("LIVE")
            auth = authorize_broker_execution(row.symbol, operation="ENTRY", scan_context=context)
            if halted or not auth.is_authorized or auth.is_shadow:
                self.entry_preflight_rejection = reason if halted else (auth.reason or "ENTRY_MODE_CHANGED")
                return None
        now = asof or datetime.now(IST)
        fill = self._submit(
            kite, symbol=row.symbol, tradingsymbol=row.tradingsymbol,
            side="BUY" if row.side == "LONG" else "SELL", quantity=row.lots * row.lot_size,
            lot_size=row.lot_size, price=price, shadow_mode=shadow_mode,
            recovery={"kind": "ENTRY", "row": asdict(row), "time": now.isoformat(), "order_tag": order_tag},
        )
        if not fill or not fill["qty"]:
            return None
        return self._apply_entry_fill(kite, row, fill, now, order_tag, shadow_mode)

    def _apply_entry_fill(
        self, kite: Any, row: WatchRow, fill: Dict[str, Any], now: datetime,
        order_tag: Optional[str], shadow_mode: bool,
    ) -> Optional[int]:
        lots = fill["qty"] // row.lot_size
        t1_lots, t2_lots = split_lots(lots)
        mode = "SHADOW" if shadow_mode else "LIVE"
        trade = {
            "symbol": row.symbol, "tradingsymbol": row.tradingsymbol, "expiry": row.expiry,
            "side": row.side, "lots": lots, "lot_size": row.lot_size,
            "entry_price": fill["price"], "entry_time": (fill.get("time") or now).isoformat(), "sl": row.sl,
            "initial_sl": row.sl, "t1": row.t1, "t2": row.t2, "t1_lots": t1_lots,
            "t2_lots": t2_lots, "remaining_qty": fill["qty"], "gtt_ids": [],
            "status": "OPEN", "snapshot_id": row.snapshot_id, "mode": mode,
            "order_tag": order_tag or f"SF_{mode}_{row.symbol}",
        }
        trade_id = insert_stockfut_trade(trade, order_intent_id=fill["intent_id"])
        trade["id"] = trade_id
        if not self._protect_trade(kite, trade, fill["price"], shadow_mode):
            log.critical("[%s] STOCKFUT protection failed for #%d", row.symbol, trade_id)
            if not shadow_mode and self.apply_exit(
                trade_id, ExitDecision("EMERGENCY_FLATTEN", "EXIT_ALL", lots), {"price": fill["price"]}, now,
            ):
                return None
        log_stockfut_decision(
            kind=f"{mode}_ENTRY", symbol=row.symbol,
            payload={"trade_id": trade_id, "broker_order_id": fill["order_id"],
                     "fill_price": fill["price"], "lots": lots, "order_tag": trade["order_tag"]},
            snapshot_id=row.snapshot_id,
        )
        return trade_id

    def apply_exit(
        self, trade_id: int, decision: ExitDecision, quote: Dict[str, Any],
        asof: Optional[datetime] = None,
    ) -> bool:
        trade = get_stockfut_trade_by_id(trade_id)
        if not trade or trade["status"] not in ("OPEN", "PARTIAL"):
            return False
        if decision.action not in ("TIGHTEN_SL", "PARTIAL_T1", "EXIT_ALL"):
            return False
        symbol = str(trade["symbol"])
        tsym = str(trade["tradingsymbol"])
        shadow_mode = trade["mode"] == "SHADOW"
        if not shadow_mode:
            auth = authorize_broker_execution(
                symbol, operation="EXIT",
                scan_context={"strategy": "STOCKFUT", "asset_class": "STOCKFUT", "expiry": trade["expiry"]},
            )
            if not auth.is_authorized or any(o["symbol"] == symbol for o in get_pending_stockfut_orders()):
                return False
        kite = self._get_kite()
        remaining = int(trade["remaining_qty"])
        lot_size = int(trade["lot_size"])
        side = "SELL" if trade["side"] == "LONG" else "BUY"
        expected_qty = remaining if side == "SELL" else -remaining
        if not shadow_mode and self._get_live_broker_position_qty(kite, tsym) != expected_qty:
            return False
        old_ids = self._parse_gtt_ids(trade.get("gtt_ids"))
        if not self._cancel_gtts(kite, old_ids, shadow_mode, symbol, cancel_working=decision.action == "EXIT_ALL"):
            return False
        update_stockfut_trade(trade_id, {"gtt_ids": []})
        if not shadow_mode and self._get_live_broker_position_qty(kite, tsym) != expected_qty:
            return False
        price = float(quote.get("bid" if side == "SELL" else "ask") or quote.get("price") or trade["entry_price"])
        if decision.action == "TIGHTEN_SL":
            tightened = {**trade, "sl": self._tighten_sl_monotonically(trade["side"], trade["sl"], decision.new_sl)}
            if self._protect_trade(kite, tightened, price, shadow_mode):
                update_stockfut_trade(trade_id, {"sl": tightened["sl"]})
                return True
            return False
        quantity = min(remaining, decision.lots * lot_size) if decision.action == "PARTIAL_T1" else remaining
        if quantity <= 0:
            return False
        fill = self._submit(
            kite, symbol=symbol, tradingsymbol=tsym, side=side, quantity=quantity,
            lot_size=lot_size, price=price, shadow_mode=shadow_mode,
            recovery={"kind": "EXIT", "trade_id": trade_id, "decision": asdict(decision)},
        )
        if (
            not shadow_mode and decision.action == "EXIT_ALL"
            and decision.rule in {"HARD_STOP", "GAP_THROUGH", "EXPIRY", "EMERGENCY_FLATTEN"}
            and fill and not fill["qty"] and fill.get("status") == "CANCELLED"
        ):
            client = self._kite_client or get_kite_data_client()
            try:
                fresh = (client.get_futures_quotes([tsym]) or {}).get(tsym) or {}
                fresh_price = float(fresh.get("bid" if side == "SELL" else "ask") or 0)
            except Exception as exc:
                log.warning("[%s] Could not refresh failed exit quote: %s", symbol, type(exc).__name__)
                fresh, fresh_price = {}, 0.0
            if (
                is_current_futures_quote(fresh) and math.isfinite(fresh_price) and fresh_price > 0
                and self._get_live_broker_position_qty(kite, tsym) == expected_qty
                and not any(o["symbol"] == symbol for o in get_pending_stockfut_orders())
                and authorize_broker_execution(
                    symbol, operation="EXIT",
                    scan_context={"strategy": "STOCKFUT", "asset_class": "STOCKFUT", "expiry": trade["expiry"]},
                ).is_authorized
            ):
                price = fresh_price
                fill = self._submit(
                    kite, symbol=symbol, tradingsymbol=tsym, side=side, quantity=quantity,
                    lot_size=lot_size, price=price, shadow_mode=False,
                    recovery={"kind": "EXIT", "trade_id": trade_id, "decision": asdict(decision)},
                )
        if not fill:
            log.critical("[%s] Stock futures exit for #%d requires order reconciliation", symbol, trade_id)
            return False
        if not fill["qty"]:
            if (shadow_mode or self._get_live_broker_position_qty(kite, tsym) == expected_qty):
                self._protect_trade(kite, trade, price, shadow_mode)
            log.warning("[%s] Stock futures exit for #%d completed with no fill", symbol, trade_id)
            return False
        return self._apply_exit_fill(kite, trade, decision, fill, fill.get("time") or asof or datetime.now(IST), shadow_mode)

    def _apply_exit_fill(
        self, kite: Any, trade: Dict[str, Any], decision: ExitDecision,
        fill: Dict[str, Any], asof: datetime, shadow_mode: bool,
    ) -> bool:
        trade_id = int(trade["id"])
        lot_size = int(trade["lot_size"])
        quantity, exit_price = fill["qty"], fill["price"]
        remaining = int(trade["remaining_qty"]) - quantity
        if remaining < 0:
            log.critical("Exit fill exceeds STOCKFUT trade #%d remaining quantity", trade_id)
            return False
        entry = float(trade["entry_price"])
        side = str(trade["side"])
        costs = calculate_transaction_costs(
            option_type="FUT", side=side, entry_premium=0.0, exit_premium=0.0,
            entry_underlying=entry, exit_underlying=exit_price, lot_size=lot_size,
            lots=max(1, quantity // lot_size), symbol=trade["symbol"],
        )
        gross = float(trade.get("gross_pnl") or 0) + (exit_price - entry) * quantity * (1 if side == "LONG" else -1)
        costs += float(trade.get("tx_costs") or 0)
        net = gross - costs
        risk = abs(entry - float(trade["initial_sl"])) * int(trade["lots"]) * lot_size
        if not remaining:
            close_stockfut_trade(
                trade_id, exit_price, asof.isoformat(), decision.rule, round(net, 2),
                round(net / risk, 2) if risk else 0.0, round(gross, 2), round(costs, 2),
                order_intent_id=fill["intent_id"],
            )
            return True
        t1_completed = decision.action == "PARTIAL_T1" and quantity == decision.lots * lot_size
        sl = self._tighten_sl_monotonically(side, float(trade["sl"]), decision.new_sl) if t1_completed else trade["sl"]
        updates = {
            "remaining_qty": remaining, "status": "PARTIAL" if t1_completed else trade["status"],
            "sl": sl, "gtt_ids": [], "pnl": round(net, 2), "gross_pnl": round(gross, 2),
            "tx_costs": round(costs, 2),
        }
        update_stockfut_trade(trade_id, updates, order_intent_id=fill["intent_id"], asof=asof.isoformat())
        expected_qty = remaining if side == "LONG" else -remaining
        if shadow_mode or self._get_live_broker_position_qty(kite, str(trade["tradingsymbol"])) == expected_qty:
            self._protect_trade(kite, {**trade, **updates}, exit_price, shadow_mode)
        return True


def journal_row(row: WatchRow, outcome: str, reason: str = "") -> None:
    """Record journal entry and update watchlist status."""
    log_stockfut_decision(
        kind="JOURNAL",
        symbol=row.symbol,
        payload={"outcome": outcome, "reason": reason, "planned_entry": row.planned_entry},
        snapshot_id=row.snapshot_id,
    )
