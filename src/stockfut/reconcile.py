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
import math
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
    get_recorded_stockfut_fill_ids,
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
    unresolved_protection_failures: List[Dict[str, Any]] = field(default_factory=list)
    is_clean: bool = True
    summary: str = "CLEAN"


@dataclass(frozen=True)
class _ExitFill:
    gtt_id: str
    order_id: str
    quantity: int
    price: float
    timestamp: Optional[datetime]
    broker_trade_id: str = ""


def _exit_totals(
    trade: Dict[str, Any], fills: List[_ExitFill]
) -> Tuple[float, float, List[Dict[str, Any]]]:
    entry = float(trade["entry_price"])
    side = str(trade["side"]).upper()
    direction = 1 if side in ("LONG", "BUY") else -1
    exit_side = "SELL" if direction == 1 else "BUY"
    lot_size = int(trade["lot_size"])
    already_booked = int(trade["lots"]) * lot_size - int(trade["remaining_qty"])
    entry_charged = already_booked > 0
    gross = float(trade.get("gross_pnl") or 0.0)
    fees = float(trade.get("tx_costs") or 0.0)
    fill_records: List[Dict[str, Any]] = []
    for fill in fills:
        fill_gross = direction * (fill.price - entry) * fill.quantity
        fill_fee = calculate_transaction_costs(
            option_type="FUT", side=side, entry_premium=0.0, exit_premium=0.0,
            entry_underlying=entry, exit_underlying=fill.price,
            lot_size=lot_size, lots=fill.quantity // lot_size, symbol=trade["symbol"],
            include_entry_brokerage=not entry_charged,
        )
        entry_charged = True
        gross += fill_gross
        fees += fill_fee
        fill_records.append({
            "broker_order_id": fill.order_id,
            "broker_trade_id": fill.broker_trade_id,
            "gtt_id": fill.gtt_id,
            "side": exit_side,
            "quantity": fill.quantity,
            "price": fill.price,
            "fill_time": fill.timestamp.isoformat() if fill.timestamp else None,
            "gross_pnl": round(fill_gross, 2),
            "charges": round(fill_fee, 2),
        })
    return gross, fees, fill_records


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

    def reconcile(self, auto_fix_db: bool = True, *, exits_only: bool = False) -> ReconcileReport:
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
                LiveExecutor(kite_client=self.kite_client).recover_orders(k, datetime.now(IST), exits_only=exits_only)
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
                    fills, consumed = self._match_exit_fills(
                        k, trade, gids, gtt_by_id, int(trade["remaining_qty"]),
                    )
                    if not fills:
                        continue
                    remaining_gids = [gid for gid in gids if gid not in consumed]
                    if not lex_flat._cancel_gtts(k, remaining_gids, shadow_mode=False, symbol=str(trade["symbol"])):
                        continue
                    if lex_flat._get_live_broker_position_qty(k, tsym) != 0:
                        continue
                    total_gross, total_tx, fill_records = _exit_totals(trade, fills)
                    total_net = total_gross - total_tx
                    entry_px = float(trade["entry_price"])
                    quantity = int(trade["lots"]) * int(trade["lot_size"])
                    direction = 1 if str(trade["side"]).upper() in ("LONG", "BUY") else -1
                    exit_px = round(entry_px + direction * total_gross / quantity, 2)
                    total_initial_risk = abs(entry_px - float(trade["initial_sl"])) * quantity
                    exit_time = max((fill.timestamp for fill in fills if fill.timestamp), default=datetime.now(IST))
                    close_stockfut_trade(
                        trade_id=trade["id"],
                        exit_price=exit_px,
                        exit_time=exit_time.isoformat(),
                        exit_reason="RECONCILE_BROKER_FLAT",
                        pnl=round(total_net, 2),
                        pnl_r=round(total_net / total_initial_risk, 2) if total_initial_risk > 0 else 0.0,
                        gross_pnl=round(total_gross, 2),
                        tx_costs=round(total_tx, 2),
                        fills=fill_records,
                    )
                    log_stockfut_decision(
                        kind="RECONCILE_AUTO_CLOSE",
                        symbol=trade["symbol"],
                        payload={
                            "trade_id": trade["id"], "reason": "Broker position flat",
                            "exit_price": exit_px, "pnl": round(total_net, 2),
                            "fills": [
                                {"order_id": f.order_id, "quantity": f.quantity, "price": f.price}
                                for f in fills
                            ],
                        },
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
            if exits_only and b_qty >= db_qty:
                continue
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

                    fill_records: List[Dict[str, Any]] = []
                    if b_qty < db_qty:
                        booked_qty = db_qty - b_qty
                        fills, consumed = self._match_exit_fills(k, trade, gids, gtt_by_id, booked_qty)
                        if not fills:
                            continue
                        fill_px = sum(f.price * f.quantity for f in fills) / booked_qty
                        tot_g, tot_t, fill_records = _exit_totals(trade, fills)
                        gids = [gid for gid in gids if gid not in consumed]
                        updates.update(
                            gross_pnl=round(tot_g, 2), tx_costs=round(tot_t, 2),
                            pnl=round(tot_g - tot_t, 2), gtt_ids=gids,
                        )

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
                        # Book the reduction and remove its completed triggers before rearming.
                        fill_time = max((f.timestamp for f in fills if f.timestamp), default=datetime.now(IST))
                        update_stockfut_trade(
                            trade["id"], updates, asof=fill_time.isoformat(), fills=fill_records
                        )
                        log.info(
                            "[RECONCILE] Booked exit fills for #%d (%s): %s",
                            trade["id"], tsym, [(f.order_id, f.quantity, f.price) for f in fills],
                        )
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
                        eff_gids = new_gtts
                        if gtt_err:
                            failure = {
                                "symbol": trade["symbol"],
                                "tradingsymbol": tsym,
                                "trade_id": trade["id"],
                                "reason": gtt_err,
                                "db_sl": eff_sl,
                                "db_qty": eff_qty,
                                "gtt_ids": eff_gids,
                            }
                            report.gtt_mismatches.append(failure)
                            report.unresolved_protection_failures.append(failure)
                    else:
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
                            report.unresolved_protection_failures.append({
                                "symbol": trade["symbol"],
                                "tradingsymbol": tsym,
                                "trade_id": trade["id"],
                                "reason": gtt_err,
                                "db_sl": eff_sl,
                                "db_qty": eff_qty,
                                "gtt_ids": new_gtts,
                            })
                            log.critical("[RECONCILE] Failed syncing GTTs for #%d (%s): %s", trade["id"], tsym, gtt_err)
                    else:
                        report.unresolved_protection_failures.append({
                            "symbol": trade["symbol"],
                            "tradingsymbol": tsym,
                            "trade_id": trade["id"],
                            "reason": mismatch,
                            "db_sl": eff_sl,
                            "db_qty": eff_qty,
                            "gtt_ids": eff_gids,
                        })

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

    @classmethod
    def _match_exit_fills(
        cls, kite: Any, trade: Dict[str, Any], gids: List[str], cache: Dict[str, Dict[str, Any]], quantity: int,
    ) -> Tuple[List[_ExitFill], set[str]]:
        """Match terminal broker order fills to the exact reduction in the position."""
        fills: Dict[str, _ExitFill] = {}
        lot_size = int(trade["lot_size"])
        tsym = str(trade["tradingsymbol"])
        is_long = str(trade["side"]).upper() in ("LONG", "BUY")
        exit_side = "SELL" if is_long else "BUY"
        unverified_trigger = False
        if quantity <= 0 or lot_size <= 0:
            return [], set()
        recorded_order_ids = get_recorded_stockfut_fill_ids(int(trade["id"]))
        for gid in gids:
            gtt = cls._fetch_gtt_record(kite, gid, cache) or {}
            if str(gtt.get("status") or "").lower() != "triggered":
                continue
            cond = gtt.get("condition") if isinstance(gtt.get("condition"), dict) else {}
            if str(cond.get("tradingsymbol") or "").upper() != tsym.upper():
                unverified_trigger = True
                continue
            if cond.get("exchange") is not None and str(cond.get("exchange")).upper() != "NFO":
                unverified_trigger = True
                continue
            for order in gtt.get("orders") or []:
                if not isinstance(order, dict):
                    unverified_trigger = True
                    continue
                oid = ((order.get("result") or {}).get("order_result") or {}).get("order_id")
                if not oid or str(oid) in fills or str(oid) in recorded_order_ids:
                    continue
                try:
                    history = kite.order_history(oid) or []
                    last = history[-1] if history else {}
                    if last.get("status") not in ("COMPLETE", "CANCELLED", "REJECTED"):
                        unverified_trigger = True
                        continue
                    if (
                        str(last.get("tradingsymbol") or "").upper() != tsym.upper()
                        or str(last.get("exchange") or "").upper() != "NFO"
                        or str(last.get("product") or "").upper() != "NRML"
                        or str(last.get("transaction_type") or "").upper() != exit_side
                    ):
                        unverified_trigger = True
                        continue
                    size = last.get("filled_quantity")
                    if size == 0 and last["status"] != "COMPLETE":
                        continue
                    price = float(last.get("average_price") or 0.0)
                    if type(size) is not int or size <= 0 or size % lot_size or not math.isfinite(price) or price <= 0:
                        unverified_trigger = True
                        continue
                    stamp = last.get("exchange_update_timestamp") or last.get("exchange_timestamp")
                    timestamp = datetime.fromisoformat(str(stamp)) if stamp else None
                    if timestamp and timestamp.tzinfo is None:
                        timestamp = timestamp.replace(tzinfo=IST)
                    broker_tid = str(last.get("trade_id") or "")
                    fills[str(oid)] = _ExitFill(gid, str(oid), size, price, timestamp, broker_tid)
                except Exception as exc:
                    unverified_trigger = True
                    log.warning("[RECONCILE] Could not verify GTT exit order %s for %s: %s", oid, tsym, exc)

        candidates = list(fills.values())
        observed = sum(f.quantity for f in candidates)
        if recorded_order_ids:
            if not unverified_trigger and observed == quantity:
                return candidates, {f.gtt_id for f in candidates}
            log.warning(
                "[RECONCILE] Unconfirmed exit fills for #%d (%s): required_qty=%d observed_qty=%d",
                trade["id"], tsym, quantity, observed,
            )
            return [], set()

        already_booked = int(trade["lots"]) * lot_size - int(trade["remaining_qty"])
        entry = float(trade["entry_price"])
        direction = 1 if is_long else -1
        prior_gross = float(trade.get("gross_pnl") or 0.0)
        candidate_gross = sum(direction * (f.price - entry) * f.quantity for f in candidates)
        could_be_old = already_booked == observed and math.isclose(
            candidate_gross, prior_gross, rel_tol=0.0, abs_tol=0.01,
        )
        if could_be_old and trade.get("updated_at"):
            try:
                updated_at = datetime.fromisoformat(str(trade["updated_at"]))
                if updated_at.tzinfo is None:
                    updated_at = updated_at.replace(tzinfo=timezone.utc)
                could_be_old = not all(f.timestamp and f.timestamp > updated_at for f in candidates)
            except ValueError:
                pass
        if not unverified_trigger and observed == quantity and not could_be_old:
            return candidates, {f.gtt_id for f in candidates}

        # Older partial rows can still reference the already-booked GTT.
        # Discard an earlier prefix only when its quantity and gross match the ledger.
        if (
            not unverified_trigger and already_booked > 0 and observed == already_booked + quantity
            and all(f.timestamp for f in candidates)
        ):
            ordered = sorted(candidates, key=lambda f: f.timestamp or datetime.min.replace(tzinfo=IST))
            booked_qty = 0
            booked_gross = 0.0
            for index, fill in enumerate(ordered[:-1]):
                booked_qty += fill.quantity
                booked_gross += direction * (fill.price - entry) * fill.quantity
                if (
                    booked_qty == already_booked and fill.timestamp != ordered[index + 1].timestamp
                    and math.isclose(booked_gross, prior_gross, rel_tol=0.0, abs_tol=0.01)
                ):
                    return ordered[index + 1:], {f.gtt_id for f in candidates}

        log.warning(
            "[RECONCILE] Unconfirmed exit fills for #%d (%s): required_qty=%d observed_qty=%d",
            trade["id"], tsym, quantity, observed,
        )
        return [], set()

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
        require_verified_protection: bool = False,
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
            if require_verified_protection:
                condition = rec.get("condition") or {}
                if (
                    str(condition.get("tradingsymbol") or "").upper() != tsym
                    or str(condition.get("exchange") or "").upper() != "NFO"
                ):
                    return f"GTT_INSTRUMENT_UNVERIFIED:{gid}"
                orders = rec.get("orders") or []
                qty = cls._gtt_order_qty(rec)
                exit_side = "SELL" if is_long else "BUY"
                if qty <= 0 or len(orders) != 2 or any(
                    not isinstance(order, dict)
                    or int(order.get("quantity") or 0) != qty
                    or str(order.get("product") or "").upper() != "NRML"
                    or str(order.get("transaction_type") or "").upper() != exit_side
                    for order in orders
                ):
                    return f"GTT_ORDERS_UNVERIFIED:{gid}"
                prices = cls._extract_gtt_sl_target(rec, is_long)
                if any(price is None or not math.isfinite(price) or price <= 0 for price in prices):
                    return f"GTT_PRICES_UNVERIFIED:{gid}"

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
        if not is_shadow and lex._get_live_broker_position_qty(k, tsym) != (eff_qty if is_long else -eff_qty):
            return gids, "POSITION_CHANGED_AFTER_GTT_CANCEL"
        update_stockfut_trade(trade["id"], {"gtt_ids": []})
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
