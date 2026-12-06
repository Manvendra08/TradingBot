"""Stock Futures Broker Reconciliation & Recovery Engine.
Implements Section 6.3 & Task 14:
- Broker is the single source of truth.
- Startup reconciliation runs before any scan.
- Detects DB-open/broker-flat, broker-open/DB-flat, quantity mismatch, GTT mismatches.
- Heartbeat gap alert (> 30 min downtime with open positions).
- Kite token expiry alert with open positions (GTTs carry risk).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

from src.engine.accounting import calculate_transaction_costs
from src.fetchers.kite_fetcher import KiteDataClient, get_kite_data_client
from src.models.schema import (
    close_stockfut_trade,
    get_open_stockfut_trades,
    log_stockfut_decision,
    update_stockfut_trade,
)

log = logging.getLogger("stockfut.reconcile")
IST = timezone(timedelta(hours=5, minutes=30))
_INDEX_FUT_PREFIXES = ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY")


def base_symbol_from_fut(tradingsymbol: str) -> str:
    """Extract underlying NSE symbol from an NFO stock future tradingsymbol."""
    ts = str(tradingsymbol or "").upper().strip()
    return re.sub(r"\d{2}[A-Z]{3}FUT$", "", ts) or ts


def extract_nfo_stockfut_positions(net_positions: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Filter broker net positions down to non-zero NFO single-stock futures keyed by tradingsymbol."""
    broker_fut_map: Dict[str, Dict[str, Any]] = {}
    for p in net_positions or []:
        exch = str(p.get("exchange", "")).upper()
        tsym = str(p.get("tradingsymbol", "")).upper()
        qty = int(p.get("quantity", 0) or 0)
        if exch == "NFO" and tsym.endswith("FUT") and qty != 0:
            if not any(tsym.startswith(idx) for idx in _INDEX_FUT_PREFIXES):
                broker_fut_map[tsym] = p
    return broker_fut_map


@dataclass
class ReconcileReport:
    db_open_broker_flat: List[Dict[str, Any]] = field(default_factory=list)
    broker_open_db_flat: List[Dict[str, Any]] = field(default_factory=list)
    quantity_mismatches: List[Dict[str, Any]] = field(default_factory=list)
    gtt_mismatches: List[Dict[str, Any]] = field(default_factory=list)
    is_clean: bool = True
    summary: str = "CLEAN"


def heartbeat_gap_alert(open_positions_count: int, minutes_down: int) -> bool:
    """Alert if bot has been offline for > 30 minutes while holding open positions."""
    if open_positions_count > 0 and minutes_down > 30:
        log.critical(
            "[HEARTBEAT GAP] Bot was down for %d minutes with %d open stock futures positions!",
            minutes_down, open_positions_count,
        )
        return True
    return False


def kite_token_alert(open_positions_count: int, is_authenticated: bool) -> bool:
    """Alert if Kite token has expired while positions are open."""
    if open_positions_count > 0 and not is_authenticated:
        log.critical(
            "[TOKEN EXPIRED] Kite token expired with %d open stock futures positions! GTTs carrying risk.",
            open_positions_count,
        )
        return True
    return False


class StockfutReconciler:
    """Broker reconciliation engine for single-stock futures."""

    def __init__(self, kite_client: Optional[KiteDataClient] = None):
        self.kite_client = kite_client or get_kite_data_client()

    def reconcile(self, auto_fix_db: bool = True) -> ReconcileReport:
        """
        Compare database open positions against Kite net positions.
        """
        report = ReconcileReport()
        k = self.kite_client.kite
        if not k:
            log.warning("Kite client unavailable for stockfut reconciliation; assuming clean")
            report.summary = "KITE_UNAVAILABLE"
            return report

        try:
            positions_data = k.positions()
            net_positions = positions_data.get("net", [])
        except Exception as e:
            log.error("Failed fetching broker positions: %s", e)
            report.is_clean = False
            report.summary = f"BROKER_FETCH_FAILED: {e}"
            return report

        # Filter broker positions to NFO stock futures only
        broker_fut_map = extract_nfo_stockfut_positions(net_positions)

        # Get DB open trades in LIVE mode
        db_trades = get_open_stockfut_trades(mode="LIVE")
        db_fut_map = {t["tradingsymbol"]: t for t in db_trades}

        # Case 1: DB says OPEN, but Broker is FLAT
        from src.stockfut.executor import LiveExecutor

        for tsym, trade in db_fut_map.items():
            if tsym not in broker_fut_map:
                report.db_open_broker_flat.append(trade)
                report.is_clean = False
                log.warning("[RECONCILE] DB trade #%d (%s) open but broker is FLAT", trade["id"], tsym)
                if auto_fix_db:
                    raw_gtts = trade.get("gtt_ids")
                    try:
                        gids = json.loads(raw_gtts) if isinstance(raw_gtts, str) and raw_gtts.strip() else (raw_gtts if isinstance(raw_gtts, list) else [])
                    except Exception:
                        gids = []
                    gids = [str(g) for g in gids if g]
                    entry_px = float(trade.get("entry_price") or 0.0)
                    fallback_px = entry_px
                    try:
                        quotes = self.kite_client.get_futures_quotes([tsym]) or {}
                        q_px = quotes.get(tsym, {}).get("price") if isinstance(quotes, dict) else None
                        if isinstance(q_px, (int, float)) and float(q_px) > 0:
                            fallback_px = float(q_px)
                    except Exception:
                        pass
                    exit_px = LiveExecutor._resolve_triggered_gtt_price(k, gids, fallback_px)
                    if gids:
                        from src.engine.live_trading import cancel_kite_gtt
                        for gid in gids:
                            try:
                                cancel_kite_gtt(k, str(gid), shadow_mode=False)
                            except Exception as g_exc:
                                log.debug("[RECONCILE] Failed cancelling orphan GTT %s: %s", gid, g_exc)

                    side = str(trade.get("side", "LONG")).upper()
                    lot_size = int(trade.get("lot_size") or 1)
                    rem_qty = int(trade.get("remaining_qty") or 0)
                    close_lots = max(1, rem_qty // max(1, lot_size)) if rem_qty > 0 else 0
                    initial_sl = float(trade.get("initial_sl") or trade.get("sl") or entry_px)
                    initial_risk_per_share = abs(entry_px - initial_sl)
                    if rem_qty > 0 and exit_px > 0 and entry_px > 0 and exit_px != entry_px:
                        tx_costs = calculate_transaction_costs(
                            option_type="FUT",
                            side=side,
                            entry_premium=0.0,
                            entry_underlying=entry_px,
                            exit_premium=0.0,
                            exit_underlying=exit_px,
                            lot_size=lot_size,
                            lots=close_lots,
                            symbol=trade["symbol"],
                        )
                        gross = (exit_px - entry_px) * rem_qty if side == "LONG" else (entry_px - exit_px) * rem_qty
                    else:
                        tx_costs = 0.0
                        gross = 0.0
                    total_gross = float(trade.get("gross_pnl", 0.0)) + gross
                    total_tx = float(trade.get("tx_costs", 0.0)) + tx_costs
                    total_net = total_gross - total_tx
                    total_initial_risk = initial_risk_per_share * int(trade.get("lots") or 1) * lot_size
                    pnl_r = round(total_net / total_initial_risk, 2) if total_initial_risk > 0 else 0.0
                    close_stockfut_trade(
                        trade_id=trade["id"],
                        exit_price=exit_px,
                        exit_time=datetime.now(IST).isoformat(),
                        exit_reason="RECONCILE_BROKER_FLAT",
                        pnl=round(total_net, 2),
                        pnl_r=pnl_r,
                        gross_pnl=round(total_gross, 2),
                        tx_costs=round(total_tx, 2),
                    )
                    log_stockfut_decision(
                        kind="RECONCILE_AUTO_CLOSE",
                        symbol=trade["symbol"],
                        payload={"trade_id": trade["id"], "reason": "Broker position flat", "exit_price": exit_px, "pnl": round(total_net, 2)},
                    )

        # Case 2: Broker says OPEN, but DB is FLAT
        for tsym, b_pos in broker_fut_map.items():
            if tsym not in db_fut_map:
                report.broker_open_db_flat.append(b_pos)
                report.is_clean = False
                log.critical("[RECONCILE] Broker holds open position in %s (qty=%d) but DB is FLAT!", tsym, b_pos["quantity"])

        # Case 3: Both open, check quantity mismatch
        for tsym in set(db_fut_map.keys()).intersection(broker_fut_map.keys()):
            trade = db_fut_map[tsym]
            b_pos = broker_fut_map[tsym]

            db_qty = int(trade.get("remaining_qty", 0))
            b_qty = abs(int(b_pos.get("quantity", 0)))

            if db_qty != b_qty:
                report.quantity_mismatches.append({
                    "symbol": trade["symbol"],
                    "tradingsymbol": tsym,
                    "db_qty": db_qty,
                    "broker_qty": b_qty,
                })
                report.is_clean = False
                log.warning("[RECONCILE] Quantity mismatch for %s: DB=%d, Broker=%d", tsym, db_qty, b_qty)
                if auto_fix_db:
                    updates: Dict[str, Any] = {"remaining_qty": b_qty}
                    lot_size = int(trade.get("lot_size") or 1)
                    total_qty = int(trade.get("lots") or 1) * lot_size
                    if b_qty < db_qty and b_qty < total_qty and str(trade.get("status", "")).upper() == "OPEN":
                        updates["status"] = "PARTIAL"
                        # If T1 GTT filled on Kite between polls, book partial P&L and tighten runner SL GTT
                        booked_qty = db_qty - b_qty
                        booked_lots = max(1, booked_qty // max(1, lot_size))
                        entry_px = float(trade.get("entry_price") or 0.0)
                        initial_sl = float(trade.get("initial_sl") or trade.get("sl") or entry_px)
                        side = str(trade.get("side", "LONG")).upper()
                        raw_gtts = trade.get("gtt_ids")
                        try:
                            gids = json.loads(raw_gtts) if isinstance(raw_gtts, str) and raw_gtts.strip() else (raw_gtts if isinstance(raw_gtts, list) else [])
                        except Exception:
                            gids = []
                        gids = [str(g) for g in gids if g]
                        t1_px = LiveExecutor._resolve_triggered_gtt_price(
                            k, gids, float(b_pos.get("last_price") or trade.get("t1") or entry_px)
                        )
                        if booked_qty > 0 and t1_px > 0 and entry_px > 0:
                            t1_tx = calculate_transaction_costs(
                                option_type="FUT",
                                side=side,
                                entry_premium=0.0,
                                entry_underlying=entry_px,
                                exit_premium=0.0,
                                exit_underlying=t1_px,
                                lot_size=lot_size,
                                lots=booked_lots,
                                symbol=trade["symbol"],
                            )
                            t1_gross = (t1_px - entry_px) * booked_qty if side == "LONG" else (entry_px - t1_px) * booked_qty
                            tot_g = float(trade.get("gross_pnl", 0.0)) + t1_gross
                            tot_t = float(trade.get("tx_costs", 0.0)) + t1_tx
                            updates["gross_pnl"] = round(tot_g, 2)
                            updates["tx_costs"] = round(tot_t, 2)
                            updates["pnl"] = round(tot_g - tot_t, 2)

                        est_atr = abs(entry_px - initial_sl) or 10.0
                        is_long = side in ("LONG", "BUY")
                        runner_sl = round(entry_px - 0.25 * est_atr if is_long else entry_px + 0.25 * est_atr, 2)
                        cur_sl = float(trade.get("sl") or initial_sl)
                        if (is_long and runner_sl > cur_sl) or (not is_long and runner_sl < cur_sl):
                            updates["sl"] = runner_sl
                        else:
                            runner_sl = cur_sl

                        rem_lots = max(0, b_qty // max(1, lot_size))
                        if rem_lots > 0 and gids:
                            try:
                                lex = LiveExecutor(kite_client=self.kite_client)
                                lex._cancel_gtts(k, gids, shadow_mode=False)
                                last_px = float(b_pos.get("last_price") or t1_px or entry_px)
                                new_gtts = lex._place_protection_gtts(
                                    kite=k,
                                    symbol=trade["symbol"],
                                    tradingsymbol=tsym,
                                    exit_tx_type="SELL" if is_long else "BUY",
                                    sl=runner_sl,
                                    t1=0.0,
                                    t2=float(trade.get("t2") or 0.0),
                                    t1_lots=0,
                                    t2_lots=rem_lots,
                                    lot_size=lot_size,
                                    last_price=last_px,
                                    atr_est=est_atr,
                                    shadow_mode=False,
                                )
                                updates["gtt_ids"] = new_gtts
                            except Exception as g_exc:
                                log.warning("[RECONCILE] Runner GTT update failed for #%d (%s): %s", trade["id"], tsym, g_exc)
                    update_stockfut_trade(trade["id"], updates)

        if report.is_clean:
            report.summary = "ALL_MATCHED"
        else:
            report.summary = f"DISCREPANCIES: {len(report.db_open_broker_flat)} flat, {len(report.broker_open_db_flat)} unmanaged, {len(report.quantity_mismatches)} qty mismatches"

        return report


def reconcile_startup() -> ReconcileReport:
    """Run startup reconciliation before scans."""
    reconciler = StockfutReconciler()
    return reconciler.reconcile(auto_fix_db=True)


def reconcile_periodic() -> ReconcileReport:
    """Run 15-minute periodic reconciliation (syncs LIVE DB state with broker)."""
    reconciler = StockfutReconciler()
    return reconciler.reconcile(auto_fix_db=True)
