"""Stock Futures Broker Reconciliation & Recovery Engine.
Implements Section 6.3 & Task 14:
- Broker is the single source of truth.
- Startup reconciliation runs before any scan.
- Detects DB-open/broker-flat, broker-open/DB-flat, quantity mismatch, GTT mismatches.
- Heartbeat gap alert (> 30 min downtime with open positions).
- Kite token expiry alert with open positions (GTTs carry risk).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

from config.stockfut_loader import load_stockfut_config
from src.engine.accounting import calculate_transaction_costs
from src.fetchers.kite_fetcher import KiteDataClient, get_kite_data_client
from src.models.schema import (
    close_stockfut_trade,
    get_open_stockfut_trades,
    log_stockfut_decision,
    update_stockfut_trade,
)
from config.runtime_config import load_runtime_config
from src.stockfut.executor import LiveExecutor
from src.stockfut.exits import resolve_trade_atr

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
        auto_fix_db = auto_fix_db and not load_runtime_config().get("live_shadow_mode", True)
        k = self.kite_client.kite
        if not k:
            log.warning("Kite client unavailable for stockfut reconciliation; assuming clean")
            report.summary = "KITE_UNAVAILABLE"
            return report

        try:
            pending_contracts = (
                LiveExecutor(kite_client=self.kite_client).recover_orders(k, datetime.now(IST))
                if auto_fix_db else set()
            )
            positions_data = k.positions()
        except Exception as e:
            log.error("Failed fetching broker positions: %s", e)
            report.is_clean = False
            report.summary = f"BROKER_FETCH_FAILED: {e}"
            return report

        # Get DB open trades in LIVE mode before validating snapshot emptiness
        db_trades = get_open_stockfut_trades(mode="LIVE")
        db_fut_map = {t["tradingsymbol"]: t for t in db_trades}

        from src.engine.live_trading import is_valid_positions_snapshot
        snap_ok, snap_reason = is_valid_positions_snapshot(
            positions_data,
            has_open_db_positions=bool(db_trades),
            kite=k,
            sleep_s=0.0,
        )
        if not snap_ok:
            log.warning("[RECONCILE] Invalid/empty Kite positions snapshot (%s) — aborting reconciliation", snap_reason)
            report.is_clean = False
            report.summary = f"UNRELIABLE_SNAPSHOT: {snap_reason}"
            return report
        net_positions = positions_data.get("net", [])
        if pending_contracts:
            report.is_clean = False
            log.warning("[RECONCILE] Unresolved STOCKFUT orders for %s", ", ".join(sorted(pending_contracts)))

        # Filter broker positions to NFO stock futures only
        broker_fut_map = extract_nfo_stockfut_positions(net_positions)
        flat_contracts = {
            str(p["tradingsymbol"]).upper() for p in net_positions
            if p.get("exchange") == "NFO" and p.get("product") == "NRML"
            and p.get("quantity") == 0
        }

        # Case 1: DB says OPEN, but Broker is FLAT

        # Snapshot Kite GTTs once when available to resolve fills and verify SL/target sync
        gtt_by_id: Dict[str, Dict[str, Any]] = {}
        has_gtt_snapshot = False
        if hasattr(k, "get_gtts"):
            try:
                raw_gtts_list = k.get_gtts()
                if isinstance(raw_gtts_list, list):
                    has_gtt_snapshot = True
                    for g in raw_gtts_list:
                        if isinstance(g, dict) and g.get("id") is not None:
                            gtt_by_id[str(g.get("id"))] = g
            except Exception as g_list_exc:
                log.warning("[RECONCILE] Failed fetching Kite GTT list: %s", g_list_exc)

        for tsym, trade in db_fut_map.items():
            if tsym in pending_contracts:
                report.is_clean = False
                continue
            if tsym not in broker_fut_map:
                report.db_open_broker_flat.append(trade)
                report.is_clean = False
                log.warning("[RECONCILE] Open DB trade #%d (%s) missing from nonzero broker positions", trade["id"], tsym)
                if auto_fix_db and tsym in flat_contracts:
                    lex_flat = LiveExecutor(kite_client=self.kite_client)
                    if lex_flat._get_live_broker_position_qty(k, tsym) != 0:
                        continue
                    gids = LiveExecutor._parse_gtt_ids(trade.get("gtt_ids"))
                    if not lex_flat._cancel_gtts(k, gids, shadow_mode=False, symbol=str(trade["symbol"])):
                        continue
                    entry_px = float(trade.get("entry_price") or 0.0)
                    fallback_px = entry_px
                    try:
                        quotes = self.kite_client.get_futures_quotes([tsym]) or {}
                        q_px = quotes.get(tsym, {}).get("price") if isinstance(quotes, dict) else None
                        if isinstance(q_px, (int, float)) and float(q_px) > 0:
                            fallback_px = float(q_px)
                    except Exception:
                        pass
                    exit_px = LiveExecutor._resolve_triggered_gtt_price(
                        k, gids, fallback_px, gtt_cache=gtt_by_id
                    )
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

        # Case 3: Both open — sync quantity, T1 partial fills, tightened runner SL, and GTT protection
        lex: Optional[LiveExecutor] = None
        for tsym in set(db_fut_map.keys()).intersection(broker_fut_map.keys()):
            if tsym in pending_contracts:
                report.is_clean = False
                continue
            trade = db_fut_map[tsym]
            b_pos = broker_fut_map[tsym]
            if b_pos.get("product") != "NRML":
                report.is_clean = False
                continue

            db_qty = int(trade.get("remaining_qty", 0))
            b_qty = abs(int(b_pos.get("quantity", 0)))
            lot_size = int(trade.get("lot_size") or 1)
            total_qty = int(trade.get("lots") or 1) * lot_size
            side = str(trade.get("side", "LONG")).upper()
            is_long = side in ("LONG", "BUY")
            if (int(b_pos["quantity"]) > 0) != is_long:
                report.is_clean = False
                log.critical("[RECONCILE] Opposite broker position for %s", tsym)
                continue
            entry_px = float(trade.get("entry_price") or 0.0)
            initial_sl = float(trade.get("initial_sl") or trade.get("sl") or entry_px)
            cur_sl = float(trade.get("sl") or initial_sl)
            cur_status = str(trade.get("status") or "OPEN").upper()
            gids = LiveExecutor._parse_gtt_ids(trade.get("gtt_ids"))

            eff_status = cur_status
            eff_sl = cur_sl
            eff_qty = db_qty
            eff_gids = gids
            needs_gtt_resync = False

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
                    if lex is None:
                        lex = LiveExecutor(kite_client=self.kite_client)
                    if lex._get_live_broker_position_qty(k, tsym) != int(b_pos["quantity"]):
                        continue
                    updates: Dict[str, Any] = {"remaining_qty": b_qty}
                    eff_qty = b_qty

                    if b_qty < db_qty:
                        booked_qty = db_qty - b_qty
                        booked_lots = max(1, booked_qty // max(1, lot_size))
                        fallback_fill = float(
                            b_pos.get("last_price")
                            or (trade.get("t1") if cur_status == "OPEN" else trade.get("t2"))
                            or entry_px
                        )
                        fill_px = LiveExecutor._resolve_triggered_gtt_price(
                            k, gids, fallback_fill, gtt_cache=gtt_by_id
                        )
                        if booked_qty > 0 and fill_px > 0 and entry_px > 0:
                            p_tx = calculate_transaction_costs(
                                option_type="FUT",
                                side=side,
                                entry_premium=0.0,
                                entry_underlying=entry_px,
                                exit_premium=0.0,
                                exit_underlying=fill_px,
                                lot_size=lot_size,
                                lots=booked_lots,
                                symbol=trade["symbol"],
                            )
                            p_gross = (fill_px - entry_px) * booked_qty if is_long else (entry_px - fill_px) * booked_qty
                            tot_g = float(trade.get("gross_pnl", 0.0)) + p_gross
                            tot_t = float(trade.get("tx_costs", 0.0)) + p_tx
                            updates["gross_pnl"] = round(tot_g, 2)
                            updates["tx_costs"] = round(tot_t, 2)
                            updates["pnl"] = round(tot_g - tot_t, 2)

                        if b_qty < total_qty and cur_status == "OPEN":
                            t1_target = float(trade.get("t1") or 0.0)
                            sl_side_fill = (
                                (fill_px <= cur_sl or (t1_target > entry_px and fill_px < entry_px))
                                if is_long
                                else (fill_px >= cur_sl or (0 < t1_target < entry_px and fill_px > entry_px))
                            )
                            if sl_side_fill:
                                log.warning(
                                    "[RECONCILE] #%d (%s) partial fill at %.2f was adverse/SL-side (SL=%.2f, entry=%.2f); keeping OPEN without T1 SL tightening",
                                    trade["id"], tsym, fill_px, cur_sl, entry_px,
                                )
                            else:
                                updates["status"] = "PARTIAL"
                                eff_status = "PARTIAL"
                                est_atr = resolve_trade_atr(trade)
                                buffer = float(load_stockfut_config().get("runner_sl_entry_buffer_atr", 0.25)) * est_atr
                                raw_runner_sl = round(
                                    entry_px - buffer if is_long else entry_px + buffer,
                                    2,
                                )
                                tightened = LiveExecutor._tighten_sl_monotonically(side, cur_sl, raw_runner_sl)
                                if tightened != cur_sl:
                                    updates["sl"] = tightened
                                    eff_sl = tightened
                        needs_gtt_resync = True

                    if needs_gtt_resync:
                        last_px = float(b_pos.get("last_price") or fill_px or entry_px)
                        new_gtts, gtt_err = self._rearm_trade_gtts(
                            lex=lex,
                            k=k,
                            trade=trade,
                            tsym=tsym,
                            gids=gids,
                            gtt_by_id=gtt_by_id,
                            eff_status=eff_status,
                            eff_sl=eff_sl,
                            eff_qty=eff_qty,
                            last_px=last_px,
                        )
                        updates["gtt_ids"] = new_gtts
                        eff_gids = new_gtts
                        if gtt_err:
                            report.gtt_mismatches.append({
                                "symbol": trade["symbol"],
                                "tradingsymbol": tsym,
                                "trade_id": trade["id"],
                                "reason": gtt_err,
                                "db_sl": eff_sl,
                                "db_qty": eff_qty,
                                "gtt_ids": eff_gids,
                            })
                    update_stockfut_trade(trade["id"], updates)

            # Verify GTT protection & tightened SL alignment even when DB & broker quantities match
            if not needs_gtt_resync:
                if lex is None:
                    lex = LiveExecutor(kite_client=self.kite_client)
                tick_size = lex._resolve_tick_size(tsym)
                mismatch = self._check_gtts_sync(
                    k=k,
                    gids=eff_gids,
                    tsym=tsym,
                    eff_status=eff_status,
                    eff_sl=eff_sl,
                    t2=float(trade.get("t2") or 0.0),
                    eff_qty=eff_qty,
                    is_long=is_long,
                    tick_size=tick_size,
                    gtt_by_id=gtt_by_id,
                    has_gtt_snapshot=has_gtt_snapshot,
                )
                if mismatch:
                    report.gtt_mismatches.append({
                        "symbol": trade["symbol"],
                        "tradingsymbol": tsym,
                        "trade_id": trade["id"],
                        "reason": mismatch,
                        "db_sl": eff_sl,
                        "db_qty": eff_qty,
                        "gtt_ids": eff_gids,
                    })
                    report.is_clean = False
                    log.warning("[RECONCILE] GTT mismatch for #%d (%s): %s", trade["id"], tsym, mismatch)
                    if auto_fix_db:
                        last_px = float(b_pos.get("last_price") or entry_px)
                        new_gtts, gtt_err = self._rearm_trade_gtts(
                            lex=lex,
                            k=k,
                            trade=trade,
                            tsym=tsym,
                            gids=eff_gids,
                            gtt_by_id=gtt_by_id,
                            eff_status=eff_status,
                            eff_sl=eff_sl,
                            eff_qty=eff_qty,
                            last_px=last_px,
                        )
                        update_stockfut_trade(trade["id"], {"gtt_ids": new_gtts})
                        if gtt_err:
                            log.critical("[RECONCILE] Failed syncing GTTs for #%d (%s): %s", trade["id"], tsym, gtt_err)

        if report.is_clean:
            report.summary = "ALL_MATCHED"
        else:
            report.summary = (
                f"DISCREPANCIES: {len(report.db_open_broker_flat)} flat, "
                f"{len(report.broker_open_db_flat)} unmanaged, "
                f"{len(report.quantity_mismatches)} qty mismatches"
            )
            if report.gtt_mismatches:
                report.summary += f", {len(report.gtt_mismatches)} gtt mismatches"

        return report

    @staticmethod
    def _fetch_gtt_record(
        k: Any, gid: str, gtt_by_id: Dict[str, Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        if gid in gtt_by_id:
            return gtt_by_id[gid]
        if hasattr(k, "get_gtt"):
            try:
                g = k.get_gtt(int(gid) if str(gid).isdigit() else gid)
                if isinstance(g, dict):
                    return g
            except Exception:
                return None
        return None

    @staticmethod
    def _gtt_order_qty(g: Dict[str, Any]) -> int:
        for o in g.get("orders") or []:
            if isinstance(o, dict) and o.get("quantity") is not None:
                try:
                    q = int(o["quantity"])
                    if q > 0:
                        return q
                except (TypeError, ValueError):
                    pass
        return 0

    @staticmethod
    def _extract_gtt_sl_target(g: Dict[str, Any], is_long: bool) -> Tuple[Optional[float], Optional[float]]:
        trig_vals = (g.get("condition") or {}).get("trigger_values") or []
        if not isinstance(trig_vals, list) or len(trig_vals) < 2:
            return None, None
        try:
            v0, v1 = float(trig_vals[0]), float(trig_vals[1])
        except (TypeError, ValueError):
            return None, None
        lo, hi = min(v0, v1), max(v0, v1)
        return (lo, hi) if is_long else (hi, lo)

    @classmethod
    def _check_gtts_sync(
        cls,
        k: Any,
        gids: List[str],
        tsym: str,
        eff_status: str,
        eff_sl: float,
        t2: float,
        eff_qty: int,
        is_long: bool,
        tick_size: float,
        gtt_by_id: Dict[str, Dict[str, Any]],
        has_gtt_snapshot: bool,
    ) -> Optional[str]:
        """Return mismatch reason if live GTTs disagree with DB SL/qty/status, else None."""
        records: Dict[str, Optional[Dict[str, Any]]] = {
            gid: cls._fetch_gtt_record(k, gid, gtt_by_id) for gid in gids
        }
        has_visibility = has_gtt_snapshot or any(rec is not None for rec in records.values())
        if not has_visibility:
            return None

        if not gids:
            return "MISSING_DB_GTT_IDS"

        for gid, rec in records.items():
            if rec is None:
                return f"GTT_NOT_FOUND:{gid}"
            g_stat = str(rec.get("status") or "").lower()
            if g_stat != "active":
                return f"GTT_NOT_ACTIVE:{gid}:{g_stat or 'unknown'}"

        if eff_status == "PARTIAL" and len(gids) != 1:
            return f"PARTIAL_EXPECTED_SINGLE_GTT:{len(gids)}"

        protected_qty = sum(cls._gtt_order_qty(rec) for rec in records.values() if rec)
        if protected_qty > 0 and eff_qty > 0 and protected_qty != eff_qty:
            return f"GTT_QTY_MISMATCH:{protected_qty}!={eff_qty}"

        tol = max(0.15, 2.0 * max(0.05, tick_size))
        for rec in records.values():
            if not rec:
                continue
            g_sl, g_tgt = cls._extract_gtt_sl_target(rec, is_long=is_long)
            if g_sl is not None and eff_sl > 0 and abs(g_sl - eff_sl) > tol:
                return f"GTT_SL_OUT_OF_SYNC:{g_sl:.2f}!={eff_sl:.2f}"
            if eff_status == "PARTIAL" and g_tgt is not None and t2 > 0 and abs(g_tgt - t2) > tol:
                return f"GTT_T2_OUT_OF_SYNC:{g_tgt:.2f}!={t2:.2f}"

        return None

    @staticmethod
    def _rearm_trade_gtts(
        lex: Any,
        k: Any,
        trade: Dict[str, Any],
        tsym: str,
        gids: List[str],
        gtt_by_id: Dict[str, Dict[str, Any]],
        eff_status: str,
        eff_sl: float,
        eff_qty: int,
        last_px: float,
    ) -> Tuple[List[str], Optional[str]]:
        """Cancel stale/orphaned GTTs for tsym and place fresh aligned OCO GTTs when bracket is valid."""
        to_cancel = list(dict.fromkeys(str(g) for g in gids if g))
        is_shadow = str(trade.get("mode") or "").upper() == "SHADOW"
        lot_size = int(trade.get("lot_size") or 1)
        rem_lots, odd_qty = divmod(eff_qty, lot_size)
        if rem_lots <= 0 or odd_qty:
            return gids, "INVALID_PROTECTION_QUANTITY"

        side = str(trade.get("side", "LONG")).upper()
        is_long = side in ("LONG", "BUY")
        exit_tx = "SELL" if is_long else "BUY"
        t1 = float(trade.get("t1") or 0.0)
        t2 = float(trade.get("t2") or 0.0)
        atr_est = resolve_trade_atr(trade)

        def _brackets(tgt: float) -> bool:
            if eff_sl <= 0 or tgt <= 0 or last_px <= 0:
                return False
            return (eff_sl < last_px < tgt) if is_long else (tgt < last_px < eff_sl)

        if eff_status == "PARTIAL":
            if not _brackets(t2):
                log.critical(
                    "[RECONCILE] Skipping runner GTT for #%d (%s): last_px=%.2f outside [sl=%.2f, t2=%.2f]",
                    trade["id"], tsym, last_px, eff_sl, t2,
                )
                return gids, "PRICE_OUTSIDE_RUNNER_GTT_BRACKET"
            t1_arg, t2_arg, t1_l, t2_l = 0.0, t2, 0, rem_lots
        else:
            raw_t1_l = int(trade.get("t1_lots") or (rem_lots // 2))
            t1_l = min(raw_t1_l, rem_lots) if _brackets(t1) else 0
            t2_l = max(0, rem_lots - t1_l) if _brackets(t2) else 0
            if t1_l == 0 and t2_l == 0:
                log.critical(
                    "[RECONCILE] Skipping OPEN GTT for #%d (%s): last_px=%.2f outside SL/target bracket (sl=%.2f, t1=%.2f, t2=%.2f)",
                    trade["id"], tsym, last_px, eff_sl, t1, t2,
                )
                return gids, "PRICE_OUTSIDE_GTT_BRACKET"
            if t1_l + t2_l < rem_lots:
                t1_l = rem_lots
            t1_arg, t2_arg = t1, t2

        if to_cancel and not lex._cancel_gtts(
            k, to_cancel, shadow_mode=is_shadow, symbol=str(trade.get("symbol") or "")
        ):
            return gids, "GTT_CANCEL_UNCONFIRMED"
        update_stockfut_trade(trade["id"], {"gtt_ids": []})
        if not is_shadow and lex._get_live_broker_position_qty(k, tsym) != (eff_qty if is_long else -eff_qty):
            return [], "POSITION_CHANGED_AFTER_GTT_CANCEL"
        saved_ids: List[str] = []

        def save_ids(ids: List[str]) -> None:
            saved_ids[:] = ids
            update_stockfut_trade(trade["id"], {"gtt_ids": ids})

        try:
            new_gtts = lex._place_protection_gtts(
                kite=k,
                symbol=trade["symbol"],
                tradingsymbol=tsym,
                exit_tx_type=exit_tx,
                sl=eff_sl,
                t1=t1_arg,
                t2=t2_arg,
                t1_lots=t1_l,
                t2_lots=t2_l,
                lot_size=lot_size,
                last_price=last_px,
                atr_est=atr_est,
                shadow_mode=is_shadow,
                save_ids=save_ids,
            )
            return new_gtts, None
        except Exception as g_exc:
            log.warning("[RECONCILE] Runner GTT update failed for #%d (%s): %s", trade["id"], tsym, g_exc)
            return saved_ids, f"GTT_PLACE_FAILED:{g_exc}"


def reconcile_startup() -> ReconcileReport:
    """Run startup reconciliation before scans."""
    reconciler = StockfutReconciler()
    return reconciler.reconcile(auto_fix_db=True)


def reconcile_periodic() -> ReconcileReport:
    """Run 15-minute periodic reconciliation (syncs LIVE DB state with broker)."""
    reconciler = StockfutReconciler()
    return reconciler.reconcile(auto_fix_db=True)
