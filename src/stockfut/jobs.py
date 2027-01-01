"""Stock Futures Scheduled Jobs.
Implements Section 3 & Task 15:
- 08:45: Ban list & event refresh
- 09:30: Sequential morning routine:
  1. execute_daily_exits()
  2. await/confirm exit fills
  3. refresh_broker_positions_and_margins()
  4. execute_armed_entries()
- 19:30: EOD scan on completed daily bars -> ARMED watchlist
- Every 15 min: Periodic reconciliation + portfolio risk monitor
- 1-minute GTT watcher (when positions open)
Weekday-only and holiday-aware.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from datetime import date, datetime, time as dt_time, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from config.holidays import get_nse_holidays
from config.runtime_config import (
    is_stockfut_live_enabled,
    is_stockfut_paper_enabled,
    load_runtime_config,
)
from src.engine.capital_allocator import calculate_future_lots
from config.stockfut_loader import (
    get_stockfut_risk_budget_fraction,
    load_stockfut_config,
    load_stockfut_sectors,
    resolve_stockfut_equity,
)
from src.fetchers.kite_fetcher import get_kite_data_client
from src.fetchers.nse_eod_fetcher import fetch_ban_list, fetch_events, fetch_mwpl
from src.alerts.futures_digest import (
    send_eod_watchlist_alert,
    send_morning_execution_alert,
    send_trade_event_alert,
)
from src.models.schema import (
    get_pending_stockfut_orders,
    get_latest_stockfut_decision,
    get_latest_stockfut_watchlist,
    get_open_stockfut_trades,
    get_stockfut_trade_by_id,
    log_stockfut_decision,
    update_stockfut_watchlist_status,
)
from src.stockfut.executor import LiveExecutor, PaperExecutor, is_current_futures_quote as _is_current_futures_quote
from src.stockfut.exits import evaluate_future_exit, resolve_trade_atr
from src.stockfut.features import (
    build_sector_peer_returns, compute_atr, compute_features, market_regime, merge_combined_oi,
)
from src.stockfut.levels import build_zones, prior_thesis_level
from src.stockfut.portfolio_risk import check_entry
from src.stockfut.rejection_audit import archive_rejected_stockfut, rejection_record
from src.stockfut.reconcile import (
    ReconcileReport,
    StockfutReconciler,
    base_symbol_from_fut,
    extract_nfo_stockfut_positions,
    reconcile_periodic,
    reconcile_startup,
)
from src.stockfut.setups import (
    estimated_trade_cost,
    bias_label,
    build_watchlist,
    countertrend_config,
    scan_counts,
    is_daily_reversal,
    is_retryable_skip,
    matrix_permission,
    midday_recheck,
    open_check,
    prepare_entry_quote,
    stock_bias,
    WatchRow,
)
from src.stockfut.universe import UniverseBuilder, count_trading_sessions, parse_date

log = logging.getLogger("stockfut.jobs")
IST = timezone(timedelta(hours=5, minutes=30))
_EXECUTION_LOCK = threading.RLock()


def _resolve_trade_atr(trade: Dict[str, Any]) -> float:
    """Resolve stored ATR for an open trade (delegates to exits.resolve_trade_atr)."""
    return resolve_trade_atr(trade)


def is_weekday(dt: Optional[datetime] = None) -> bool:
    """Return True if Monday through Friday."""
    now_dt = dt or datetime.now(IST)
    return now_dt.weekday() < 5


def is_trading_day(d: Optional[date] = None) -> bool:
    """Return True if date is a weekday and not an NSE trading holiday."""
    target = d or datetime.now(IST).date()
    if target.weekday() >= 5:
        return False
    return target not in get_nse_holidays(target.year)


def prev_trading_date(ref_date: date) -> date:
    """Return the most recent NSE trading session date strictly before ref_date."""
    cur = ref_date - timedelta(days=1)
    for _ in range(15):
        if is_trading_day(cur):
            return cur
        cur -= timedelta(days=1)
    return ref_date - timedelta(days=1)


_LAST_MORNING_REFRESH_STATUS: Dict[str, Any] = {}


def get_last_morning_refresh_status() -> Dict[str, Any]:
    """Return the latest 08:45 IST StockFut morning refresh telemetry."""
    return dict(_LAST_MORNING_REFRESH_STATUS)


def job_stockfut_morning_refresh() -> None:
    """08:45 IST: Refresh ban list, MWPL, and corporate events."""
    if not is_trading_day():
        return
    log.info("[STOCKFUT 08:45] Refreshing NSE ban list, MWPL, and event calendar...")
    try:
        ban = fetch_ban_list()
        mwpl = fetch_mwpl()
        events = fetch_events(days=7)
        _LAST_MORNING_REFRESH_STATUS.clear()
        _LAST_MORNING_REFRESH_STATUS.update(
            {
                "date": datetime.now(IST).strftime("%Y-%m-%d"),
                "ok": True,
                "banned": len(ban),
                "mwpl": len(mwpl),
                "events": len(events),
            }
        )
        log.info("[STOCKFUT 08:45] Refreshed: %d banned, %d MWPL entries, %d events", len(ban), len(mwpl), len(events))
    except Exception as e:
        _LAST_MORNING_REFRESH_STATUS.clear()
        _LAST_MORNING_REFRESH_STATUS.update(
            {
                "date": datetime.now(IST).strftime("%Y-%m-%d"),
                "ok": False,
                "error": str(e),
            }
        )
        log.error("[STOCKFUT 08:45] Morning refresh failed: %s", e)


def _load_execution_contexts(
    client: Any,
    live_on: bool,
    rt_cfg: Dict[str, Any],
    *,
    reconcile_report: Optional[ReconcileReport] = None,
    reconcile_failed: bool = False,
) -> Dict[str, Any]:
    """Load separated PAPER and LIVE/Broker risk & dedupe contexts."""
    all_open = get_open_stockfut_trades()
    paper_open = [t for t in all_open if str(t.get("mode", "")).upper() == "PAPER"]
    is_shadow = bool(rt_cfg.get("live_shadow_mode", True))
    live_mode = "SHADOW" if is_shadow else "LIVE"
    live_open = [t for t in all_open if str(t.get("mode", "")).upper() == live_mode]
    open_paper_symbols: Set[str] = {str(t["symbol"]).upper() for t in paper_open}
    open_live_symbols: Set[str] = {str(t["symbol"]).upper() for t in live_open}
    live_risk_positions: List[Dict[str, Any]] = list(live_open)

    broker_sync_ok = True
    protection_sync_ok = True
    if live_on and not is_shadow:
        if reconcile_failed:
            protection_sync_ok = False
            log.warning("[STOCKFUT] Pre-entry exit reconciliation raised; blocking live entries (fail-closed)")
        elif reconcile_report is not None and reconcile_report.unresolved_protection_failures:
            protection_sync_ok = False
            syms = ", ".join(
                str(f.get("tradingsymbol") or f.get("symbol") or "?")
                for f in reconcile_report.unresolved_protection_failures
            )
            log.warning(
                "[STOCKFUT] Unresolved GTT protection failure(s) for %s; blocking new live entries",
                syms,
            )
        kite = getattr(client, "kite", None) if client else None
        if not kite or not hasattr(kite, "positions"):
            broker_sync_ok = False
            log.warning("[STOCKFUT] Kite client unavailable for broker position sync; blocking live entries (fail-closed)")
        else:
            try:
                from src.engine.live_trading import is_valid_positions_snapshot

                snapshot = kite.positions()
                valid, reason = is_valid_positions_snapshot(snapshot, has_open_db_positions=bool(live_open))
                if not valid:
                    raise ValueError(reason)
                net_positions = snapshot["net"]
                broker_fut_map = extract_nfo_stockfut_positions(net_positions)
                db_live_tsyms = {str(t.get("tradingsymbol", "")).upper() for t in live_open}
                for position in live_open:
                    tsym = str(position.get("tradingsymbol", "")).upper()
                    b_pos = broker_fut_map.get(tsym, {})
                    sign = 1 if position["side"] == "LONG" else -1
                    expected_qty = sign * int(position["remaining_qty"])
                    broker_qty = int(b_pos.get("quantity", 0))
                    if b_pos.get("product") != "NRML" or broker_qty != expected_qty:
                        broker_sync_ok = False
                        log.warning(
                            "[STOCKFUT] Broker position mismatch: trade_id=%s contract=%s "
                            "db_qty=%d broker_qty=%d broker_product=%s; blocking live entries",
                            position.get("id"), tsym, expected_qty, broker_qty, b_pos.get("product") or "missing",
                        )
                if protection_sync_ok and live_open:
                    try:
                        raw_gtts = kite.get_gtts()
                        if not isinstance(raw_gtts, list) or any(
                            not isinstance(g, dict) or g.get("id") is None for g in raw_gtts
                        ):
                            raise ValueError("Invalid broker GTT snapshot")
                        gtt_by_id = {
                            str(g["id"]): g for g in raw_gtts
                            if isinstance(g, dict) and g.get("id") is not None
                        }
                        lex_chk = LiveExecutor(kite_client=client)
                        for position in live_open:
                            tsym = str(position.get("tradingsymbol", "")).upper()
                            mismatch = StockfutReconciler._check_gtts_sync(
                                k=kite,
                                gids=LiveExecutor._parse_gtt_ids(position.get("gtt_ids")),
                                tsym=tsym,
                                eff_status=str(position.get("status") or "OPEN").upper(),
                                eff_sl=float(position.get("sl") or position.get("initial_sl") or 0.0),
                                t2=float(position.get("t2") or 0.0),
                                eff_qty=int(position.get("remaining_qty") or 0),
                                is_long=str(position.get("side") or "LONG").upper() in ("LONG", "BUY"),
                                tick_size=lex_chk._resolve_tick_size(tsym),
                                gtt_by_id=gtt_by_id,
                                has_gtt_snapshot=True,
                                require_verified_protection=True,
                            )
                            if mismatch:
                                protection_sync_ok = False
                                log.warning(
                                    "[STOCKFUT] Open live position %s has unresolved protection mismatch (%s); blocking new live entries",
                                    tsym, mismatch,
                                )
                    except Exception as gtt_exc:
                        protection_sync_ok = False
                        log.warning(
                            "[STOCKFUT] GTT protection verification failed (%s); blocking new live entries (fail-closed)",
                            gtt_exc,
                        )
                for tsym, b_pos in broker_fut_map.items():
                    b_sym = base_symbol_from_fut(tsym)
                    open_live_symbols.add(b_sym)
                    if tsym not in db_live_tsyms:
                        qty = int(b_pos.get("quantity", 0) or 0)
                        px = float(b_pos.get("average_price") or b_pos.get("last_price") or 0.0)
                        live_risk_positions.append({
                            "symbol": b_sym,
                            "side": "LONG" if qty > 0 else "SHORT",
                            "remaining_qty": abs(qty),
                            "entry_price": px,
                            "tradingsymbol": tsym,
                        })
            except Exception as e:
                broker_sync_ok = False
                log.warning("[STOCKFUT] Broker position sync failed (%s); blocking live entries (fail-closed)", e)

    all_open_tsyms = sorted({
        str(t.get("tradingsymbol") or "")
        for t in (paper_open + live_risk_positions)
        if t.get("tradingsymbol")
    })
    open_quotes: Dict[str, Dict[str, Any]] = {}
    if all_open_tsyms:
        try:
            open_quotes = client.get_futures_quotes(all_open_tsyms) or {}
        except Exception:
            open_quotes = {}

    def _calc_unrealized(trades: List[Dict[str, Any]]) -> Optional[float]:
        total = 0.0
        for t in trades:
            ts = str(t.get("tradingsymbol") or "")
            q = open_quotes.get(ts) or {}
            if not _is_current_futures_quote(q):
                return None
            px = float(q.get("price") or 0.0)
            ep = float(t.get("entry_price") or 0.0)
            rem = int(t.get("remaining_qty") or 0)
            if px <= 0 or ep <= 0 or rem <= 0:
                return None
            is_l = str(t.get("side", "LONG")).upper() in ("LONG", "BUY")
            total += (px - ep) * rem if is_l else (ep - px) * rem
        return round(total, 2)

    paper_unrealized_pnl = _calc_unrealized(paper_open)
    live_unrealized_pnl = _calc_unrealized(live_risk_positions)

    return {
        "paper_open": paper_open,
        "live_open": live_open,
        "live_mode": live_mode,
        "open_paper_symbols": open_paper_symbols,
        "open_live_symbols": open_live_symbols,
        "live_risk_positions": live_risk_positions,
        "broker_sync_ok": broker_sync_ok,
        "protection_sync_ok": protection_sync_ok,
        "live_unrealized_pnl": live_unrealized_pnl,
        "paper_unrealized_pnl": paper_unrealized_pnl,
    }


def _prepare_scheduled_entry_quote(
    row: WatchRow, quote: Dict[str, Any], cfg: Dict[str, Any],
) -> Tuple[Dict[str, Any], str]:
    if quote and not _is_current_futures_quote(quote):
        log.info(
            "[STOCKFUT DEPTH] %s %s timestamp=%s result=STALE_OR_UNKNOWN_QUOTE_TIME",
            row.tradingsymbol, row.side, quote.get("timestamp"),
        )
        return {}, "STALE_OR_UNKNOWN_QUOTE_TIME"
    return prepare_entry_quote(
        row, quote,
        max_spread_pct=float(cfg.get("max_spread_pct", 0.10)),
        hard_max_spread_pct=float(cfg.get("hard_max_spread_pct", 0.20)),
        max_spread_sl_ratio=float(cfg.get("max_spread_sl_ratio", 0.10)),
    )


def _execute_candidate_entry(
    row: WatchRow,
    quote: Dict[str, Any],
    cfg: Dict[str, Any],
    equity: float,
    sector_map: Dict[str, str],
    paper_on: bool,
    live_on: bool,
    paper_exec: PaperExecutor,
    live_exec: LiveExecutor,
    ctx: Dict[str, Any],
    window_tag: str,
) -> Tuple[Optional[int], Optional[int], str, str]:
    """Evaluate per-mode risk checks and execute LIVE first; trigger PAPER only if LIVE is off or fails."""
    from src.stockfut.portfolio_risk import check_mode_loss_limits

    sym_upper = row.symbol.upper()
    if equity <= 0:
        return None, None, "CAPITAL_UNAVAILABLE", "CAPITAL_UNAVAILABLE"
    is_long = row.side.upper() in ("LONG", "BUY")
    exec_px = float(quote.get("entry_limit_price") or quote.get("ask" if is_long else "bid") or quote["price"])
    exec_sl_dist = (exec_px - row.sl) if is_long else (row.sl - exec_px)
    exec_risk = exec_sl_dist * row.lots * row.lot_size + estimated_trade_cost(row, exec_px, row.sl)
    hard_risk_cap = (
        equity
        * get_stockfut_risk_budget_fraction(cfg)
        * float(cfg.get("max_risk_multiplier", 1.25))
    )
    if exec_sl_dist <= 0 or hard_risk_cap <= 0 or exec_risk > hard_risk_cap:
        msg = f"EXECUTABLE_RISK_EXCEEDED (₹{exec_risk:,.0f} > ₹{hard_risk_cap:,.0f})"
        return None, None, msg, msg

    c_cand = {
        "symbol": row.symbol,
        "side": row.side,
        "lots": row.lots,
        "lot_size": row.lot_size,
        "entry_price": exec_px,
    }

    live_tid: Optional[int] = None
    live_reason = ""
    if live_on:
        live_mode = ctx.get("live_mode", "LIVE")
        mwpl = ctx.get("entry_mwpl")
        if live_mode == "LIVE" and "entry_mwpl" in ctx and (mwpl is None or sym_upper not in mwpl):
            live_reason = "ENTRY_HYGIENE_UNAVAILABLE"
        elif live_mode == "LIVE" and "entry_mwpl" in ctx and not _is_current_futures_quote(quote):
            live_reason = "STALE_OR_UNKNOWN_QUOTE_TIME"
        elif not ctx["broker_sync_ok"]:
            live_reason = "BROKER_SYNC_FAILED"
        elif not ctx.get("protection_sync_ok", True):
            live_reason = "UNRESOLVED_PROTECTION_FAILURE"
        elif sym_upper in ctx["open_live_symbols"]:
            live_reason = "ALREADY_OPEN_BROKER_OR_DB"
        else:
            ok_loss, rsn_loss = check_mode_loss_limits(
                live_mode, equity=equity, cfg=cfg, unrealized_pnl=ctx.get("live_unrealized_pnl", 0.0)
            )
            if not ok_loss:
                live_reason = rsn_loss
            else:
                ok_l, rsn_l = check_entry(
                    c_cand,
                    ctx["live_risk_positions"],
                    equity=equity,
                    cfg=cfg,
                    sector_map=sector_map,
                    mode=live_mode,
                )
                if ok_l:
                    live_tid = live_exec.enter(
                        row, quote=quote, order_tag=f"SF_LIVE_{window_tag}_{row.symbol}", expected_mode=live_mode,
                    )
                    if live_tid:
                        ctx["open_live_symbols"].add(sym_upper)
                        ctx["live_risk_positions"].append({
                            "symbol": row.symbol,
                            "tradingsymbol": row.tradingsymbol,
                            "side": row.side,
                            "lots": row.lots,
                            "lot_size": row.lot_size,
                            "remaining_qty": row.lots * row.lot_size,
                            "entry_price": exec_px,
                        })
                    else:
                        live_reason = "LIVE_ORDER_OR_GATE_BLOCKED"
                        preflight_reason = getattr(live_exec, "entry_preflight_rejection", None)
                        if isinstance(preflight_reason, str) and preflight_reason:
                            live_reason = preflight_reason
                        if live_mode == "LIVE" and any(
                            o["symbol"] == sym_upper for o in get_pending_stockfut_orders()
                        ):
                            live_reason = "LIVE_ORDER_RECOVERY_PENDING"
                else:
                    live_reason = rsn_l

        if not live_tid and live_reason:
            log.info("[STOCKFUT %s] Live entry skipped for %s: %s", window_tag, row.symbol, live_reason)
            log_stockfut_decision(
                kind="LIVE_SKIP",
                symbol=row.symbol,
                payload={"window": window_tag, "reason": live_reason},
                snapshot_id=row.snapshot_id,
            )

    paper_tid: Optional[int] = None
    paper_reason = ""
    if paper_on and not live_tid and live_reason != "LIVE_ORDER_RECOVERY_PENDING":
        if sym_upper in ctx["open_paper_symbols"]:
            paper_reason = "ALREADY_OPEN"
        else:
            ok_p_loss, rsn_p_loss = check_mode_loss_limits(
                "PAPER", equity=equity, cfg=cfg, unrealized_pnl=ctx.get("paper_unrealized_pnl", 0.0)
            )
            if not ok_p_loss:
                paper_reason = rsn_p_loss
            else:
                ok_p, rsn_p = check_entry(
                    c_cand, ctx["paper_open"], equity=equity, cfg=cfg, sector_map=sector_map, mode="PAPER",
                )
                if ok_p:
                    paper_tid = paper_exec.enter(row, quote=quote, order_tag=f"SF_PAPER_{window_tag}_{row.symbol}")
                    if paper_tid:
                        ctx["open_paper_symbols"].add(sym_upper)
                        ctx["paper_open"].append({
                            "symbol": row.symbol,
                            "side": row.side,
                            "lots": row.lots,
                            "lot_size": row.lot_size,
                            "remaining_qty": row.lots * row.lot_size,
                            "entry_price": exec_px if "entry_limit_price" in quote else float(quote["price"]),
                        })
                    else:
                        paper_reason = "PAPER_ENTRY_FAILED"
                else:
                    paper_reason = rsn_p

    return paper_tid, live_tid, paper_reason, live_reason


def _load_live_hygiene(
    client: Any,
    cfg: Dict[str, Any],
) -> Tuple[Set[str], Dict[str, List[str]], str, Optional[Dict[str, float]]]:
    """Fetch refreshed ban list, event blackouts, live market regime, and MWPL."""
    available = True
    try:
        ban_list = fetch_ban_list(require_current=True)
    except Exception:
        ban_list = set()
        available = False
    try:
        events_dict = fetch_events(days=int(cfg.get("events_blackout_sessions", 7)), require_current=True)
    except Exception:
        events_dict = {}
        available = False
    try:
        mwpl_dict = fetch_mwpl(require_current=True)
    except Exception:
        mwpl_dict = None
    try:
        current_regime = _compute_live_regime(client, require_current=True)
    except (TypeError, ValueError):
        current_regime = ""
        available = False
    return ban_list, events_dict, current_regime, mwpl_dict if available else None



def job_stockfut_morning_execution() -> None:
    """
    09:30 IST: Sequential Morning Routine:
    1. execute_daily_exits()
    2. await/confirm exit fills
    3. refresh positions and margin
    4. execute_armed_entries()
    """
    if not is_trading_day():
        return
    with _EXECUTION_LOCK:
        _run_morning_execution_locked()


def _run_morning_execution_locked() -> None:
    log.info("[STOCKFUT 09:30] Starting morning execution routine...")

    cfg = load_stockfut_config()
    client = get_kite_data_client()
    paper_exec = PaperExecutor(cfg=cfg)
    live_exec = LiveExecutor(cfg=cfg, kite_client=client)
    now_ist = datetime.now(IST)
    today_date = now_ist.date()

    # Step 1: Execute Daily Exits first (routed by trade mode)
    open_trades = get_open_stockfut_trades()
    if open_trades:
        log.info("[STOCKFUT 09:30] Evaluating daily exits for %d open trades...", len(open_trades))
        symbols = [t["tradingsymbol"] for t in open_trades]
        quotes = client.get_futures_quotes(symbols)

        try:
            ban_list = fetch_ban_list()
        except Exception:
            ban_list = set()
        try:
            events_dict = fetch_events(days=1)
        except Exception:
            events_dict = {}
        try:
            current_regime = _compute_live_regime(client)
        except Exception:
            current_regime = None

        for trade in open_trades:
            tsym = trade["tradingsymbol"]
            sym = str(trade["symbol"]).upper()
            q = quotes.get(tsym)
            if not q or float(q.get("price") or 0.0) <= 0.0:
                continue

            ltp = float(q["price"])
            ohlc = q.get("ohlc") or {}
            est_atr = _resolve_trade_atr(trade)

            # Check if trade was opened prior to today before applying today's OHL gap/wick
            entered_prior_day = True
            try:
                if trade.get("entry_time"):
                    entered_prior_day = parse_date(str(trade["entry_time"])) < today_date
            except Exception:
                pass

            market_ctx: Dict[str, Any] = {
                "price": ltp,
                "bid": float(q.get("bid") or ltp),
                "ask": float(q.get("ask") or ltp),
                "atr": est_atr,
            }
            if entered_prior_day and ohlc:
                if float(ohlc.get("open") or 0.0) > 0:
                    market_ctx["open"] = float(ohlc["open"])
                if float(ohlc.get("high") or 0.0) > 0:
                    market_ctx["high"] = float(ohlc["high"])
                if float(ohlc.get("low") or 0.0) > 0:
                    market_ctx["low"] = float(ohlc["low"])

            # Fetch last completed daily cash bar & support/resistance level for THESIS_BREAK / TRAIL / REGIME_TURN
            last_daily_bar: Optional[Dict[str, Any]] = None
            daily_support_level: Optional[float] = None
            try:
                tok = client.resolve_instrument_token(sym)
                if tok:
                    raw_daily = client.get_historical_candles(
                        instrument_token=tok,
                        interval="day",
                        from_date=now_ist - timedelta(days=120),
                        to_date=now_ist,
                    )
                    completed_daily = []
                    for b in raw_daily or []:
                        try:
                            if b.get("date") and parse_date(b["date"]) >= today_date:
                                continue
                        except Exception:
                            pass
                        completed_daily.append(b)
                    if completed_daily:
                        last_daily_bar = completed_daily[-1]
                        bar_atr = compute_atr(completed_daily[:-1], 14) or est_atr
                        daily_support_level = prior_thesis_level(completed_daily, str(trade["side"]), bar_atr)
            except Exception as bar_exc:
                log.debug("[STOCKFUT 09:30] Daily context lookup skipped for %s: %s", sym, bar_exc)

            dec = evaluate_future_exit(
                trade=trade,
                market=market_ctx,
                now=now_ist,
                ban_list=ban_list,
                events_dict=events_dict,
                regime=current_regime,
                last_daily_bar=last_daily_bar,
                daily_support_level=daily_support_level,
                cfg=cfg,
            )
            if dec:
                log.info("[STOCKFUT 09:30] Trade #%d (%s) triggered %s (%s)", trade["id"], tsym, dec.rule, dec.action)
                ex = live_exec if str(trade.get("mode", "")).upper() in ("LIVE", "SHADOW") else paper_exec
                applied = ex.apply_exit(trade["id"], decision=dec, quote=q, asof=now_ist)
                if applied:
                    try:
                        updated = get_stockfut_trade_by_id(trade["id"]) or trade
                        ev_type = "SL_HIT" if dec.rule in ("HARD_STOP", "GAP_THROUGH") else dec.rule
                        payload = {
                            **updated,
                            "direction": updated.get("side", trade.get("side", "")),
                            "realized_pnl": float(updated.get("pnl", 0.0) or 0.0),
                            "exit_price": float(updated.get("exit_price") or ltp),
                        }
                        send_trade_event_alert(ev_type, payload, detail=dec.reason)
                    except Exception as alert_exc:
                        log.warning("[STOCKFUT 09:30] Exit alert failed for #%d: %s", trade["id"], alert_exc)

    # Step 2: Short buffer to allow fills to settle in position book
    time.sleep(2)

    # Step 3: Refresh open positions and execute ARMED entries
    rt_cfg = load_runtime_config()
    if rt_cfg.get("trading_paused", False):
        log.info("[STOCKFUT 09:30] Trading paused in runtime_config; skipping new entries")
        return

    paper_on = is_stockfut_paper_enabled()
    live_on = is_stockfut_live_enabled()
    if not paper_on and not live_on:
        log.info("[STOCKFUT 09:30] Stock Futures paper and live execution disabled; skipping entries")
        return

    pre_entry_report: Optional[ReconcileReport] = None
    pre_entry_reconcile_failed = False
    if live_on and not rt_cfg.get("live_shadow_mode", True):
        # The periodic job yields this window. Sync confirmed exits under the same lock.
        try:
            raw_report = StockfutReconciler(kite_client=client).reconcile(exits_only=True)
            if isinstance(raw_report, ReconcileReport):
                pre_entry_report = raw_report
        except Exception:
            pre_entry_reconcile_failed = True
            log.exception("[STOCKFUT 09:30] Pre-entry exit reconciliation failed")
    ctx = _load_execution_contexts(
        client=client, live_on=live_on, rt_cfg=rt_cfg,
        reconcile_report=pre_entry_report,
        reconcile_failed=pre_entry_reconcile_failed,
    )
    sector_map = load_stockfut_sectors()
    equity = resolve_stockfut_equity(cfg, rt_cfg.get("total_capital"))

    # EOD scans run on Day T (or last trading session); morning execution runs at Day T+1 09:30 IST.
    today_date = datetime.now(IST).date()
    today_str = today_date.strftime("%Y-%m-%d")
    prev_session_str = prev_trading_date(today_date).strftime("%Y-%m-%d")

    watchlist = get_latest_stockfut_watchlist(scan_date=None)
    eligible_armed: List[Dict[str, Any]] = []
    for r in watchlist:
        if r.get("status") != "ARMED":
            continue
        r_scan_date = str(r.get("scan_date") or "")
        if r_scan_date >= prev_session_str:
            eligible_armed.append(r)
        else:
            update_stockfut_watchlist_status(r["id"], status="EXPIRED", skip_reason=f"STALE_SCAN_{r_scan_date}")

    armed_rows = eligible_armed

    if not armed_rows:
        log.info("[STOCKFUT 09:30] No ARMED setups to execute for today (%s, min scan_date=%s)", today_str, prev_session_str)
        return

    log.info("[STOCKFUT 09:30] Evaluating %d ARMED setups...", len(armed_rows))
    min_sessions_near = int(cfg.get("min_sessions_to_expiry_near", 1))
    rollover_map = _resolve_rollover_contracts(armed_rows, today_date, min_sessions_near, client)
    armed_contracts = _collect_quote_contracts(armed_rows, rollover_map)
    ban_list, events_dict, current_regime, mwpl_dict = _load_live_hygiene(client, cfg)
    ctx["entry_mwpl"] = mwpl_dict
    live_quotes = client.get_futures_quotes(armed_contracts)

    fills: List[Dict[str, Any]] = []
    rejections: List[Dict[str, Any]] = []

    def _build_fill_alert(
        row: WatchRow, quote: Dict[str, Any], live_tid: Optional[int], paper_tid: Optional[int]
    ) -> Dict[str, Any]:
        rec_tid = live_tid or paper_tid
        trade_rec = get_stockfut_trade_by_id(rec_tid) if rec_tid else None
        actual_mode = str(
            (trade_rec or {}).get("mode") or (ctx.get("live_mode", "LIVE") if live_tid else "PAPER")
        ).upper()
        return {
            "tradingsymbol": row.tradingsymbol,
            "symbol": row.symbol,
            "direction": row.side,
            "lots": int((trade_rec or {}).get("lots") or row.lots),
            "requested_lots": row.lots,
            "entry_price": float(
                (trade_rec or {}).get("entry_price") or quote.get("entry_limit_price") or quote["price"]
            ),
            "sl_price": float((trade_rec or {}).get("sl") or row.sl),
            "t1_price": float((trade_rec or {}).get("t1") or row.t1),
            "mode": actual_mode,
        }

    transient_quote_prefixes = (
        "INVALID_DEPTH",
        "MISSING_OR_INVALID_DEPTH",
        "INSUFFICIENT_ENTRY_DEPTH",
        "STALE_OR_UNKNOWN_QUOTE_TIME",
        "MISSING_QUOTE",
    )
    deferred_refresh: List[Tuple[Dict[str, Any], WatchRow, float]] = []

    def _try_candidate(r_dict: Dict[str, Any], row: WatchRow, atr: float, q_raw: Dict[str, Any], allow_refresh: bool) -> None:
        quote, open_reason = _prepare_scheduled_entry_quote(row, q_raw, cfg)
        passed_open, open_reason = open_check(
            row,
            quote=quote,
            atr=atr,
            max_drift_atr=float(cfg.get("entry_max_drift_atr", 0.6)),
            max_spread_pct=float(cfg.get("max_spread_pct", 0.10)),
            hard_max_spread_pct=float(cfg.get("hard_max_spread_pct", 0.20)),
            max_spread_sl_ratio=float(cfg.get("max_spread_sl_ratio", 0.10)),
            min_r_multiple=float(cfg.get("open_min_r_multiple", cfg.get("midday_min_r_multiple", 1.25))),
            ban_list=ban_list,
            events_dict=events_dict,
            current_regime=current_regime,
            cfg=cfg,
            mwpl_dict=mwpl_dict,
            mwpl_max=float(cfg.get("mwpl_max_pct", 80.0)),
            asof=today_date,
            min_sessions_near=int(cfg.get("min_sessions_to_expiry_near", 1)),
        ) if quote else (False, open_reason)
        if not passed_open:
            if allow_refresh and str(open_reason or "").upper().startswith(transient_quote_prefixes):
                deferred_refresh.append((r_dict, row, atr))
                return
            next_status = "RETRY" if is_retryable_skip(open_reason) else "SKIPPED"
            update_stockfut_watchlist_status(
                r_dict["id"], status=next_status, skip_reason=open_reason,
                rejection=rejection_record(
                    r_dict, row, "0930", open_reason, live_quotes, raw_quote=q_raw,
                    rollover=rollover_map.get(row.symbol.upper()),
                ),
            )
            suffix = " (RETRY @ 12:20)" if next_status == "RETRY" else ""
            rejections.append({"symbol": row.symbol, "reason": f"{open_reason}{suffix}"})
            return

        paper_tid, live_tid, paper_reason, live_reason = _execute_candidate_entry(
            row=row,
            quote=quote,
            cfg=cfg,
            equity=equity,
            sector_map=sector_map,
            paper_on=paper_on,
            live_on=live_on,
            paper_exec=paper_exec,
            live_exec=live_exec,
            ctx=ctx,
            window_tag="0930",
        )

        if paper_tid or live_tid:
            update_stockfut_watchlist_status(r_dict["id"], status="TRIGGERED")
            fills.append(_build_fill_alert(row, quote, live_tid, paper_tid))
            if live_on and not live_tid and live_reason:
                rejections.append({"symbol": f"{row.symbol} (LIVE)", "reason": live_reason})
        else:
            combined_reason = paper_reason or live_reason or "RISK_SKIPPED"
            if paper_reason and live_reason and paper_reason != live_reason:
                combined_reason = f"PAPER: {paper_reason} | LIVE: {live_reason}"
            retry_candidate = is_retryable_skip(paper_reason) or is_retryable_skip(live_reason)
            next_status = "RETRY" if retry_candidate else "SKIPPED"
            update_stockfut_watchlist_status(
                r_dict["id"], status=next_status, skip_reason=combined_reason,
                rejection=rejection_record(
                    r_dict, row, "0930", combined_reason, live_quotes, raw_quote=q_raw, entry_quote=quote,
                    rollover=rollover_map.get(row.symbol.upper()),
                ),
            )
            suffix = " (RETRY @ 12:20)" if next_status == "RETRY" else ""
            rejections.append({"symbol": row.symbol, "reason": f"{combined_reason}{suffix}"})

    for r_dict in armed_rows:
        row = _watchlist_dict_to_row(r_dict)
        row, roll_skip = _apply_rollover_to_row(row, rollover_map, live_quotes, cfg, equity)
        if roll_skip:
            next_status = "RETRY" if is_retryable_skip(roll_skip) else "SKIPPED"
            update_stockfut_watchlist_status(
                r_dict["id"], status=next_status, skip_reason=roll_skip,
                rejection=rejection_record(
                    r_dict, row, "0930", roll_skip, live_quotes,
                    rollover=rollover_map.get(row.symbol.upper()), rollover_failed=True,
                ),
            )
            suffix = " (RETRY @ 12:20)" if next_status == "RETRY" else ""
            rejections.append({"symbol": row.symbol, "reason": f"{roll_skip}{suffix}"})
            continue
        sym_upper = row.symbol.upper()
        paper_already = (not paper_on) or (sym_upper in ctx["open_paper_symbols"])
        live_already = (not live_on) or (sym_upper in ctx["open_live_symbols"])
        if paper_already and live_already:
            update_stockfut_watchlist_status(
                r_dict["id"], status="SKIPPED", skip_reason="ALREADY_OPEN",
                rejection=rejection_record(
                    r_dict, row, "0930", "ALREADY_OPEN", live_quotes,
                    rollover=rollover_map.get(row.symbol.upper()),
                ),
            )
            rejections.append({"symbol": row.symbol, "reason": "ALREADY_OPEN"})
            continue

        # Open check — use stored ATR from EOD scan; fall back to SL distance
        stored_atr = float(r_dict.get("atr") or 0.0)
        atr = stored_atr if stored_atr > 0 else abs(row.planned_entry - row.sl)
        _try_candidate(r_dict, row, atr, live_quotes.get(row.tradingsymbol) or {}, allow_refresh=True)

    # Single bounded same-window quote refresh for transient 09:30 depth/feed issues
    if deferred_refresh:
        time.sleep(2)
        refresh_tsyms = sorted({row.tradingsymbol for _, row, _ in deferred_refresh})
        refreshed_quotes = client.get_futures_quotes(refresh_tsyms) or {}
        for r_dict, row, atr in deferred_refresh:
            _try_candidate(r_dict, row, atr, refreshed_quotes.get(row.tradingsymbol) or {}, allow_refresh=False)

    try:
        send_morning_execution_alert(today_str, fills, rejections, get_open_stockfut_trades())
    except Exception as e:
        log.warning("[STOCKFUT 09:30] Morning alert failed: %s", e)


def _resolve_rollover_contracts(
    row_dicts: List[Dict[str, Any]],
    today_date: date,
    min_sessions_near: int,
    client: Any,
) -> Dict[str, Dict[str, Any]]:
    """
    When an ARMED/RETRY row's near-month contract has fewer than min_sessions_near
    sessions left, resolve the next eligible monthly expiry contract instead of rejecting.
    """
    if min_sessions_near <= 0:
        return {}
    needing_roll: List[Dict[str, Any]] = []
    for r in row_dicts:
        exp_raw = r.get("expiry")
        if not exp_raw:
            continue
        try:
            if count_trading_sessions(today_date, parse_date(exp_raw)) < min_sessions_near:
                needing_roll.append(r)
        except (ValueError, TypeError):
            continue
    if not needing_roll:
        return {}

    try:
        all_fut = client.list_stock_futures() if hasattr(client, "list_stock_futures") else []
    except Exception as e:
        log.warning("[STOCKFUT ROLLOVER] Failed listing futures contracts: %s", e)
        return {}

    by_sym: Dict[str, List[Tuple[date, Dict[str, Any]]]] = {}
    for c in all_fut or []:
        s = str(c.get("symbol") or "").upper()
        if not s or not c.get("expiry") or not c.get("tradingsymbol"):
            continue
        try:
            exp_d = parse_date(c["expiry"])
        except (ValueError, TypeError):
            continue
        if exp_d > today_date and count_trading_sessions(today_date, exp_d) >= min_sessions_near:
            by_sym.setdefault(s, []).append((exp_d, c))

    rollover: Dict[str, Dict[str, Any]] = {}
    for r in needing_roll:
        sym_u = str(r.get("symbol") or "").upper()
        candidates = sorted(by_sym.get(sym_u, []), key=lambda x: x[0])
        if candidates:
            rollover[sym_u] = candidates[0][1]
    return rollover


def _collect_quote_contracts(
    row_dicts: List[Dict[str, Any]],
    rollover_map: Dict[str, Dict[str, Any]],
) -> List[str]:
    """Collect unique contracts to quote (original + any rolled next-month target)."""
    seen: Set[str] = set()
    contracts: List[str] = []
    for r in row_dicts:
        for tsym in (r.get("tradingsymbol"), (rollover_map.get(str(r.get("symbol") or "").upper()) or {}).get("tradingsymbol")):
            if tsym and tsym not in seen:
                seen.add(tsym)
                contracts.append(tsym)
    return contracts


def _apply_rollover_to_row(
    row: WatchRow,
    rollover_map: Dict[str, Dict[str, Any]],
    live_quotes: Dict[str, Dict[str, Any]],
    cfg: Dict[str, Any],
    equity: float,
) -> Tuple[WatchRow, Optional[str]]:
    """Roll WatchRow onto its resolved next-month contract, preserving SL/Target risk geometry."""
    next_c = rollover_map.get(row.symbol.upper())
    if not next_c:
        return row, None

    old_tsym = row.tradingsymbol
    new_tsym = str(next_c["tradingsymbol"])
    new_expiry = str(next_c["expiry"])
    new_lot_size = int(next_c.get("lot_size") or row.lot_size)

    old_quote = live_quotes.get(old_tsym) or {}
    new_quote = live_quotes.get(new_tsym) or {}
    try:
        old_px = float(old_quote.get("price") or 0.0)
        new_px = float(new_quote.get("price") or 0.0)
    except (TypeError, ValueError, OverflowError):
        old_px = new_px = 0.0
    if (
        not all(math.isfinite(px) and px > 0 for px in (old_px, new_px))
        or not _is_current_futures_quote(old_quote)
        or not _is_current_futures_quote(new_quote)
    ):
        log.warning(
            "[STOCKFUT ROLLOVER] Deferring %s rollover %s -> %s: invalid or stale calendar spread quote",
            row.symbol, old_tsym, new_tsym,
        )
        return row, "ROLLOVER_SPREAD_UNAVAILABLE"
    carry = round(new_px - old_px, 2)

    planned_entry = round(row.planned_entry + carry, 2)
    sl = round(row.sl + carry, 2)
    t1 = round(row.t1 + carry, 2)
    t2 = round(row.t2 + carry, 2)
    lots = row.lots
    if new_lot_size != row.lot_size:
        min_lots = int(cfg.get("min_lots", 2))
        max_lots = int(cfg.get("max_lots", min_lots))
        calc_lots, skip_reason = calculate_future_lots(
            sl_distance=abs(planned_entry - sl),
            lot_size=new_lot_size,
            capital=equity,
            budget_pct=get_stockfut_risk_budget_fraction(cfg) * 100.0,
            min_lots=min_lots,
            max_risk_mult=float(cfg.get("max_risk_multiplier", 1.25)),
        )
        if skip_reason:
            return row, skip_reason
        lots = min(max_lots, calc_lots)

    log.info(
        "[STOCKFUT ROLLOVER] %s rolled %s (%s) -> %s (%s, carry=%+.2f)",
        row.symbol, old_tsym, row.expiry, new_tsym, new_expiry, carry,
    )
    return WatchRow(
        scan_date=row.scan_date,
        scan_time=row.scan_time,
        symbol=row.symbol,
        tradingsymbol=new_tsym,
        expiry=new_expiry,
        side=row.side,
        bias=row.bias,
        score=row.score,
        planned_entry=planned_entry,
        sl=sl,
        t1=t1,
        t2=t2,
        lots=lots,
        lot_size=new_lot_size,
        r_multiple=row.r_multiple,
        status=row.status,
        skip_reason=row.skip_reason,
        snapshot_id=row.snapshot_id,
        atr=row.atr,
        regime=row.regime,
    ), None


def _watchlist_dict_to_row(r_dict: Dict[str, Any]) -> WatchRow:
    """Convert a stockfut_watchlist database row dict to WatchRow."""
    return WatchRow(
        scan_date=r_dict["scan_date"],
        scan_time=r_dict["scan_time"],
        symbol=r_dict["symbol"],
        tradingsymbol=r_dict["tradingsymbol"],
        expiry=r_dict["expiry"],
        side=r_dict["side"],
        bias=r_dict["bias"],
        score=int(r_dict["score"]),
        planned_entry=float(r_dict["planned_entry"]),
        sl=float(r_dict["sl"]),
        t1=float(r_dict["t1"]),
        t2=float(r_dict["t2"]),
        lots=int(r_dict["lots"]),
        lot_size=int(r_dict["lot_size"]),
        r_multiple=float(r_dict["r_multiple"]),
        status=r_dict["status"],
        snapshot_id=r_dict.get("snapshot_id"),
        atr=float(r_dict["atr"]) if r_dict.get("atr") else None,
        regime=str(r_dict.get("regime") or "NEUTRAL"),
    )


def _compute_universe_breadth_pct(features_map: Optional[Dict[str, Dict[str, Any]]]) -> Optional[float]:
    """Percent of universe stocks closing above EMA50."""
    if not features_map:
        return None
    valid = [f for f in features_map.values() if float(f.get("ema50") or 0.0) > 0]
    if not valid:
        return None
    above = sum(1 for f in valid if float(f.get("close") or 0.0) > float(f["ema50"]))
    return round((above / len(valid)) * 100.0, 2)


def _load_latest_eod_breadth(max_age_days: int = 7) -> Optional[float]:
    """Reuse the most recent EOD SCAN_COUNTS breadth_pct so 09:30/12:20 match 19:30 scoring."""
    try:
        rec = get_latest_stockfut_decision("SCAN_COUNTS", "UNIVERSE")
    except Exception as exc:
        log.debug("Failed loading latest EOD breadth: %s", exc)
        return None
    if not rec:
        return None
    payload = rec.get("payload") or {}
    raw = payload.get("breadth_pct")
    if raw is None:
        return None
    try:
        breadth = float(raw)
        scan_date_str = str(payload.get("scan_date") or "")[:10]
        if scan_date_str:
            age_days = (datetime.now(IST).date() - parse_date(scan_date_str)).days
            if age_days > max_age_days or age_days < 0:
                log.debug("Ignoring stale/future EOD breadth from %s (age=%dd)", scan_date_str, age_days)
                return None
    except (TypeError, ValueError):
        return None
    if not math.isfinite(breadth) or not (0.0 <= breadth <= 100.0):
        return None
    return breadth


def _compute_live_regime(
    client: Any,
    nifty_daily: Optional[List[Dict[str, Any]]] = None,
    features_map: Optional[Dict[str, Dict[str, Any]]] = None,
    *,
    require_current: bool = False,
    breadth_pct: Optional[float] = None,
) -> str:
    """Compute current RISK_ON | NEUTRAL | RISK_OFF regime from Nifty, breadth, and India VIX."""
    now_dt = datetime.now(IST)
    if nifty_daily is None:
        try:
            nifty_tok = client.resolve_instrument_token("NIFTY") or 256265
            nifty_daily = client.get_historical_candles(
                nifty_tok, interval="day", from_date=now_dt - timedelta(days=100), to_date=now_dt
            )
        except Exception as e:
            log.debug("Regime Nifty fetch error: %s", e)
            nifty_daily = []

    if features_map:
        breadth = _compute_universe_breadth_pct(features_map)
    elif breadth_pct is not None:
        breadth = breadth_pct
    else:
        breadth = _load_latest_eod_breadth()

    vix_val: Optional[float] = None
    vix_chg: Optional[float] = None
    vix_daily: List[Dict[str, Any]] = []
    try:
        vix_tok = client.resolve_instrument_token("INDIAVIX") or 264969
        vix_daily = client.get_historical_candles(
            vix_tok, interval="day", from_date=now_dt - timedelta(days=10), to_date=now_dt
        ) or []
        if vix_daily:
            vix_val = float(vix_daily[-1]["close"])
            if len(vix_daily) >= 2 and float(vix_daily[-2]["close"]) > 0:
                prev_vix = float(vix_daily[-2]["close"])
                vix_chg = ((vix_val - prev_vix) / prev_vix) * 100.0
    except Exception as e:
        log.debug("Regime VIX fetch error: %s", e)

    if require_current and (
        len(nifty_daily or []) < 50 or not vix_daily or not vix_val or vix_val <= 0
        or str(nifty_daily[-1].get("date") or "")[:10] != now_dt.date().isoformat()
        or str(vix_daily[-1].get("date") or "")[:10] != now_dt.date().isoformat()
    ):
        raise ValueError("Missing current NIFTY or VIX regime data")
    return market_regime(
        index_daily=nifty_daily,
        universe_breadth_pct_above_ema50=breadth,
        vix_value=vix_val,
        vix_change_pct=vix_chg,
    )


def job_stockfut_midday_retry() -> None:
    """
    12:20 IST: Re-evaluate transient 09:30 RETRY setups.
    Validates intraday high/low SL integrity, ban list, regime, SL cushion, and live R >= min_r.
    Unfilled RETRY rows expire after 12:20 to avoid late-day chasing.
    """
    if not is_trading_day():
        return
    with _EXECUTION_LOCK:
        _run_midday_retry_locked()


def _run_midday_retry_locked() -> None:
    rt_cfg = load_runtime_config()
    if rt_cfg.get("trading_paused", False):
        return
    paper_on = is_stockfut_paper_enabled()
    live_on = is_stockfut_live_enabled()
    if not paper_on and not live_on:
        return

    today_date = datetime.now(IST).date()
    today_str = today_date.strftime("%Y-%m-%d")
    prev_session_str = prev_trading_date(today_date).strftime("%Y-%m-%d")

    watchlist = get_latest_stockfut_watchlist(scan_date=None)
    retry_rows: List[Dict[str, Any]] = []
    for r in watchlist:
        if r.get("status") != "RETRY":
            continue
        r_scan_date = str(r.get("scan_date") or "")
        if r_scan_date >= prev_session_str:
            retry_rows.append(r)
        else:
            update_stockfut_watchlist_status(r["id"], status="EXPIRED", skip_reason=f"STALE_RETRY_{r_scan_date}")

    if not retry_rows:
        log.info("[STOCKFUT 12:20] No RETRY setups pending for %s", today_str)
        return

    log.info("[STOCKFUT 12:20] Evaluating %d RETRY setups...", len(retry_rows))
    cfg = load_stockfut_config()
    client = get_kite_data_client()
    paper_exec = PaperExecutor(cfg=cfg)
    live_exec = LiveExecutor(cfg=cfg, kite_client=client)
    sector_map = load_stockfut_sectors()
    equity = resolve_stockfut_equity(cfg, rt_cfg.get("total_capital"))

    ban_list, events_dict, current_regime, mwpl_dict = _load_live_hygiene(client, cfg)

    ctx = _load_execution_contexts(client=client, live_on=live_on, rt_cfg=rt_cfg)
    ctx["entry_mwpl"] = mwpl_dict
    min_sessions_near = int(cfg.get("min_sessions_to_expiry_near", 1))
    rollover_map = _resolve_rollover_contracts(retry_rows, today_date, min_sessions_near, client)
    live_quotes = client.get_futures_quotes(_collect_quote_contracts(retry_rows, rollover_map))
    fills: List[Dict[str, Any]] = []
    rejections: List[Dict[str, Any]] = []

    def _combine_skip_reason(prev: Optional[str], curr: str) -> str:
        prev_s = str(prev or "").strip()
        if not prev_s or prev_s == curr:
            return curr
        if prev_s.startswith("09:30:"):
            return f"{prev_s} | 12:20: {curr}"
        return f"09:30: {prev_s} | 12:20: {curr}"

    for r_dict in retry_rows:
        row = _watchlist_dict_to_row(r_dict)
        row, roll_skip = _apply_rollover_to_row(row, rollover_map, live_quotes, cfg, equity)
        prev_skip = r_dict.get("skip_reason")
        if roll_skip:
            combined = _combine_skip_reason(prev_skip, roll_skip)
            update_stockfut_watchlist_status(
                r_dict["id"], status="EXPIRED", skip_reason=combined,
                rejection=rejection_record(
                    r_dict, row, "1220", roll_skip, live_quotes,
                    rollover=rollover_map.get(row.symbol.upper()), rollover_failed=True,
                ),
            )
            rejections.append({"symbol": row.symbol, "reason": combined})
            continue
        sym_upper = row.symbol.upper()
        paper_already = (not paper_on) or (sym_upper in ctx["open_paper_symbols"])
        live_already = (not live_on) or (sym_upper in ctx["open_live_symbols"])
        if paper_already and live_already:
            combined = _combine_skip_reason(prev_skip, "ALREADY_OPEN")
            update_stockfut_watchlist_status(
                r_dict["id"], status="EXPIRED", skip_reason=combined,
                rejection=rejection_record(
                    r_dict, row, "1220", "ALREADY_OPEN", live_quotes,
                    rollover=rollover_map.get(row.symbol.upper()),
                ),
            )
            rejections.append({"symbol": row.symbol, "reason": combined})
            continue

        quote, mid_reason = _prepare_scheduled_entry_quote(row, live_quotes.get(row.tradingsymbol) or {}, cfg)
        stored_atr = float(r_dict.get("atr") or 0.0)
        atr = stored_atr if stored_atr > 0 else abs(row.planned_entry - row.sl)
        passed_mid, mid_reason = midday_recheck(
            row,
            quote=quote,
            atr=atr,
            max_spread_pct=float(cfg.get("max_spread_pct", 0.10)),
            min_r_multiple=float(cfg.get("midday_min_r_multiple", 1.25)),
            min_sl_atr=float(cfg.get("midday_min_sl_atr", 0.4)),
            ban_list=ban_list,
            events_dict=events_dict,
            current_regime=current_regime,
            cfg=cfg,
            hard_max_spread_pct=float(cfg.get("hard_max_spread_pct", 0.20)),
            max_spread_sl_ratio=float(cfg.get("max_spread_sl_ratio", 0.10)),
            mwpl_dict=mwpl_dict,
            mwpl_max=float(cfg.get("mwpl_max_pct", 80.0)),
            asof=today_date,
            min_sessions_near=int(cfg.get("min_sessions_to_expiry_near", 1)),
        ) if quote else (False, mid_reason)
        if not passed_mid:
            combined = _combine_skip_reason(prev_skip, mid_reason)
            update_stockfut_watchlist_status(
                r_dict["id"], status="EXPIRED", skip_reason=combined,
                rejection=rejection_record(
                    r_dict, row, "1220", mid_reason, live_quotes,
                    rollover=rollover_map.get(row.symbol.upper()),
                ),
            )
            rejections.append({"symbol": row.symbol, "reason": combined})
            continue

        paper_tid, live_tid, paper_reason, live_reason = _execute_candidate_entry(
            row=row,
            quote=quote,
            cfg=cfg,
            equity=equity,
            sector_map=sector_map,
            paper_on=paper_on,
            live_on=live_on,
            paper_exec=paper_exec,
            live_exec=live_exec,
            ctx=ctx,
            window_tag="1220_RETRY",
        )

        if paper_tid or live_tid:
            update_stockfut_watchlist_status(r_dict["id"], status="TRIGGERED")
            rec_tid = live_tid or paper_tid
            trade_rec = get_stockfut_trade_by_id(rec_tid) if rec_tid else None
            actual_mode = str(
                (trade_rec or {}).get("mode") or (ctx.get("live_mode", "LIVE") if live_tid else "PAPER")
            ).upper()
            fills.append({
                "tradingsymbol": row.tradingsymbol,
                "symbol": row.symbol,
                "direction": row.side,
                "lots": int((trade_rec or {}).get("lots") or row.lots),
                "requested_lots": row.lots,
                "entry_price": float(
                    (trade_rec or {}).get("entry_price") or quote.get("entry_limit_price") or quote["price"]
                ),
                "sl_price": float((trade_rec or {}).get("sl") or row.sl),
                "t1_price": float((trade_rec or {}).get("t1") or row.t1),
                "mode": actual_mode,
            })
            if live_on and not live_tid and live_reason:
                rejections.append({"symbol": f"{row.symbol} (LIVE)", "reason": live_reason})
        else:
            curr_reason = paper_reason or live_reason or "RISK_SKIPPED"
            if paper_reason and live_reason and paper_reason != live_reason:
                curr_reason = f"PAPER: {paper_reason} | LIVE: {live_reason}"
            combined = _combine_skip_reason(prev_skip, curr_reason)
            update_stockfut_watchlist_status(
                r_dict["id"], status="EXPIRED", skip_reason=combined,
                rejection=rejection_record(
                    r_dict, row, "1220", curr_reason, live_quotes,
                    rollover=rollover_map.get(row.symbol.upper()), entry_quote=quote,
                ),
            )
            rejections.append({"symbol": row.symbol, "reason": combined})

    try:
        send_morning_execution_alert(
            today_str, fills, rejections, get_open_stockfut_trades(), window_label="12:20 IST RETRY"
        )
    except Exception as e:
        log.warning("[STOCKFUT 12:20] Midday retry alert failed: %s", e)


def _run_eod_scan_pipeline(
    persist: bool = True,
    asof_time: str = "19:30:00",
    drop_reasons: Optional[Dict[str, str]] = None,
) -> Tuple[List[WatchRow], str, str]:
    """Shared universe scan pipeline used by both 15:10 provisional logger and 19:30 EOD scan."""
    if drop_reasons is None:
        drop_reasons = {}
    cfg = load_stockfut_config()
    client = get_kite_data_client()
    builder = UniverseBuilder(cfg=cfg, kite_client=client)

    now_dt = datetime.now(IST)
    asof = now_dt.date()
    asof_str = asof.strftime("%Y-%m-%d")
    equity = resolve_stockfut_equity(cfg, load_runtime_config().get("total_capital"))
    if equity <= 0:
        raise ValueError("Stock futures capital allocation is unavailable")

    futures_quotes_map: Dict[str, Dict[str, Any]] = {}
    fut_by_sym: Dict[str, List[Dict[str, Any]]] = {}
    try:
        all_fut = client.list_stock_futures()
        for c in all_fut:
            s = str(c.get("symbol") or "").upper()
            if s:
                fut_by_sym.setdefault(s, []).append(c)
        for s in fut_by_sym:
            fut_by_sym[s].sort(key=lambda c: str(c.get("expiry") or ""))
        tsyms = [c["tradingsymbol"] for c in all_fut if c.get("tradingsymbol")]
        for idx in range(0, len(tsyms), 200):
            batch = client.get_futures_quotes(tsyms[idx:idx + 200])
            if isinstance(batch, dict):
                futures_quotes_map.update(batch)
    except Exception as q_exc:
        log.debug("[STOCKFUT EOD] Bulk futures quote pre-fetch skipped: %s", q_exc)

    # Post-CAS cash close fix (SEBI CAS: 15:30-15:45, post-close 15:50-16:00)
    # At 19:30 EOD scan, daily candles stop at 15:29 (cash) vs 15:44 (futures).
    # Use bulk kite.quote() last_price (post-CAS settled) when available.
    cash_quotes_map: Dict[str, float] = {}

    universe = builder.build_universe(
        asof=asof,
        capital=equity,
        futures_quotes_map=futures_quotes_map or None,
        check_spread=(asof_time < "15:30:00"),
        drop_reasons=drop_reasons,
    )
    if not universe:
        log_stockfut_decision(
            kind="SCAN_COUNTS", symbol="UNIVERSE",
            payload={"scan_date": asof_str, "scan_time": asof_time,
                     "baseline": scan_counts({}, drop_reasons, [])},
        )
        return [], "NEUTRAL", asof_str

    # Post-CAS cash close fix: fetch bulk cash quotes at/after 15:40 for settled closes
    if asof_time >= "15:40:00":
        try:
            cash_symbols = [c.symbol for c in universe]
            if cash_symbols:
                cash_keys = [f"NSE:{s}" for s in cash_symbols]
                cash_quotes = client.get_market_quotes(cash_keys)
                for s in cash_symbols:
                    q = cash_quotes.get(s.upper()) or cash_quotes.get(f"NSE:{s.upper()}")
                    px = float((q or {}).get("price") or (q or {}).get("last_price") or 0.0)
                    if math.isfinite(px) and px > 0:
                        # Normalized get_market_quotes() returns {"price": last_price} keyed by base symbol
                        cash_quotes_map[s] = px
                log.debug("[STOCKFUT EOD] Fetched %d post-CAS cash quotes", len(cash_quotes_map))
        except Exception as q_exc:
            log.debug("[STOCKFUT EOD] Bulk cash quote fetch skipped: %s", q_exc)

    features_map: Dict[str, Dict[str, Any]] = {}
    zones_map: Dict[str, List[Any]] = {}
    candles_map: Dict[str, List[Dict[str, Any]]] = {}
    from_date = now_dt - timedelta(days=120)

    # Benchmark: Nifty 50 daily candles for relative strength & regime
    nifty_tok = client.resolve_instrument_token("NIFTY") or 256265
    nifty_daily = client.get_historical_candles(nifty_tok, interval="day", from_date=from_date, to_date=now_dt)

    # Pass 1: Collect cash candles, combined near+next futures OI series, basis, and 20-day returns
    raw_stock_data: Dict[str, Dict[str, Any]] = {}
    universe_20d_returns: List[float] = []
    live_basis_map: Dict[str, float] = {}

    for contract in universe:
        sym = contract.symbol
        try:
            token = client.resolve_instrument_token(sym)
            if not token:
                continue
            daily = client.get_historical_candles(
                instrument_token=token,
                interval="day",
                from_date=from_date,
                to_date=now_dt,
            )
            if not daily or len(daily) < 25:
                continue

            sym_contracts = [
                c for c in fut_by_sym.get(sym.upper(), [])
                if c.get("token") and c.get("expiry") and parse_date(c["expiry"]) >= asof
            ][:2]
            contract_candle_lists = [
                client.get_historical_candles(
                    instrument_token=c["token"], interval="day", from_date=from_date, to_date=now_dt,
                ) or []
                for c in sym_contracts
            ]
            oi_series = merge_combined_oi(daily, contract_candle_lists) if len(sym_contracts) == 2 else [None] * len(daily)
            chosen_candles = next(
                (bars for c, bars in zip(sym_contracts, contract_candle_lists) if c["token"] == contract.token),
                [],
            )
            if not chosen_candles and contract.token:
                chosen_candles = client.get_historical_candles(
                    instrument_token=contract.token, interval="day", from_date=from_date, to_date=now_dt,
                ) or []
            cash_close = float(daily[-1].get("close") or 0.0)
            signal_day = str(daily[-1].get("date") or "")[:10]
            fut_close = next(
                (float(b["close"]) for b in reversed(chosen_candles) if str(b.get("date") or "")[:10] == signal_day),
                0.0,
            )
            # Post-CAS cash close override: at/after 15:40, quote last_price is settled CAS close
            # (ohlc.close in quote is PREVIOUS day's close — never use it)
            if asof_time >= "15:40:00" and cash_quotes_map and sym in cash_quotes_map:
                cash_close = cash_quotes_map[sym]
                bar = daily[-1]
                # Keep the signal candle and futures basis on the same closing print.
                daily = [*daily[:-1], {
                    **bar,
                    "close": cash_close,
                    "high": max(float(bar["high"]), cash_close),
                    "low": min(float(bar["low"]), cash_close),
                }]
            if signal_day != asof_str or fut_close <= 0 or cash_close <= 0:
                if drop_reasons is not None:
                    drop_reasons[sym] = "MISSING_ALIGNED_BASIS"
                continue
            basis = round(fut_close - cash_close, 2)
            # Guard against unsettled 15:30 last-tick cash/futures divergence at EOD scan
            if asof_time >= "15:30:00" and contract.tradingsymbol in futures_quotes_map:
                q_ltp = float(futures_quotes_map[contract.tradingsymbol].get("price") or 0.0)
                if q_ltp > 0 and abs(q_ltp - fut_close) / fut_close > 0.0025:
                    log.info(
                        "[%s] EOD futures close mismatch (hist=%.2f vs quote=%.2f); using quote",
                        sym, fut_close, q_ltp,
                    )
                    fut_close = q_ltp
                    basis = round(fut_close - cash_close, 2)
            if len(daily) >= 2:
                prev_day = str(daily[-2].get("date") or "")[:10]
                prev_cash = float(daily[-2].get("close") or 0.0)
                prev_fut = next(
                    (float(b["close"]) for b in reversed(chosen_candles) if str(b.get("date") or "")[:10] == prev_day),
                    0.0,
                )
                if prev_cash > 0 and prev_fut > 0:
                    basis_jump_pct = abs(basis - (prev_fut - prev_cash)) / cash_close * 100.0
                    # 2.0% catches genuinely broken ticks without nuking post-expiry rollover days
                    if basis_jump_pct > 2.0:
                        if drop_reasons is not None:
                            drop_reasons[sym] = f"ANOMALOUS_BASIS_JUMP({basis_jump_pct:.2f}%)"
                        log.warning(
                            "[%s] Skipping EOD setup: anomalous 1-day basis jump %.2f%% (cash=%.2f fut=%.2f prev_basis=%.2f)",
                            sym, basis_jump_pct, cash_close, fut_close, prev_fut - prev_cash,
                        )
                        continue
            live_basis_map[sym] = basis

            closes = [float(b["close"]) for b in daily]
            ret_20d = (closes[-1] - closes[-20]) / closes[-20] * 100.0 if len(closes) >= 20 and closes[-20] > 0 else 0.0
            universe_20d_returns.append(ret_20d)

            raw_stock_data[sym] = {
                "daily": daily,
                "oi_series": oi_series,
                "contract": contract,
            }
            time.sleep(0.03)
        except Exception as e:
            log.debug("[%s] Scan candle fetch error: %s", sym, e)

    # Pass 2: Use aligned peer histories and futures OI for relative strength and scoring.
    sector_returns = build_sector_peer_returns(
        {sym: data["daily"] for sym, data in raw_stock_data.items()}, load_stockfut_sectors(),
    )
    for sym, d in raw_stock_data.items():
        daily = d["daily"]
        oi_series = d["oi_series"]
        candles_map[sym] = daily
        feat = compute_features(
            sym,
            daily,
            index_daily=nifty_daily,
            universe_20d_returns=universe_20d_returns,
            combined_oi_daily=oi_series,
            sector_peer_return_20d=sector_returns.get(sym),
        )
        if not feat:
            continue
        features_map[sym] = feat
        atr = float(feat.get("atr14", 10.0))
        zones_map[sym] = build_zones(daily, atr=atr)

    breadth_pct = _compute_universe_breadth_pct(features_map)
    regime = _compute_live_regime(
        client, nifty_daily=nifty_daily, features_map=features_map, breadth_pct=breadth_pct,
    )
    open_symbols: Set[str] = {str(t["symbol"]).upper() for t in get_open_stockfut_trades()}

    scan_inputs: Dict[str, Any] = dict(
        universe=universe,
        features_map=features_map,
        zones_map=zones_map,
        regime=regime,
        asof_date=asof_str,
        asof_time=asof_time,
        capital=equity,
        daily_candles_map=candles_map,
        live_basis_map=live_basis_map,
        exclude_symbols=open_symbols,
    )
    shadow_drops = drop_reasons.copy()
    top_watchlist = build_watchlist(
        **scan_inputs, cfg=cfg, persist=persist, drop_reasons=drop_reasons,
    )
    try:
        shadow = build_watchlist(
            **scan_inputs, cfg=countertrend_config(cfg), persist=False, drop_reasons=shadow_drops,
        )
        log_stockfut_decision(
            kind="SCAN_COUNTS", symbol="UNIVERSE",
            payload={
                "scan_date": asof_str, "scan_time": asof_time, "regime": regime,
                "breadth_pct": breadth_pct,
                "baseline": scan_counts(features_map, drop_reasons, top_watchlist),
                "countertrend_shadow": scan_counts(features_map, shadow_drops, shadow),
                "shadow_picks": [
                    {"symbol": row.symbol, "side": row.side, "score": row.score} for row in shadow
                ],
            },
        )
    except Exception:
        log.exception("Stock futures scan comparison failed")
    return top_watchlist, regime, asof_str


def job_stockfut_provisional_scan() -> None:
    """15:10 IST: Read-only provisional scan logged for 19:30 confirmation diff telemetry."""
    if not is_trading_day():
        return
    log.info("[STOCKFUT 15:10] Running read-only provisional scan for 19:30 diff telemetry...")
    try:
        picks, regime, asof_str = _run_eod_scan_pipeline(persist=False, asof_time="15:10:00")
        payload = {
            "scan_date": asof_str,
            "regime": regime,
            "count": len(picks),
            "picks": [
                {
                    "symbol": w.symbol,
                    "side": w.side,
                    "score": w.score,
                    "planned_entry": w.planned_entry,
                    "sl": w.sl,
                    "t1": w.t1,
                    "atr": w.atr,
                }
                for w in picks
            ],
        }
        log_stockfut_decision(kind="PROVISIONAL_1510", symbol="UNIVERSE", payload=payload)
        log.info(
            "[STOCKFUT 15:10] Provisional scan logged: %d candidates (regime=%s): %s",
            len(picks), regime, [w.symbol for w in picks],
        )
    except Exception as e:
        log.error("[STOCKFUT 15:10] Provisional scan failed: %s", e)


def job_stockfut_eod_scan() -> None:
    """19:30 IST: Run EOD scan across universe, generate ARMED watchlist, and diff 15:10 telemetry."""
    if not is_trading_day():
        return
    log.info("[STOCKFUT 19:30] Running EOD Stock Futures Scan...")
    try:
        eod_drops: Dict[str, str] = {}
        top_watchlist, regime, asof_str = _run_eod_scan_pipeline(
            persist=True, asof_time="19:30:00", drop_reasons=eod_drops
        )
        log.info(
            "[STOCKFUT 19:30] Scan complete: %d ARMED setups armed for tomorrow (regime=%s)",
            len(top_watchlist), regime,
        )

        # Log 15:10 provisional vs 19:30 bhavcopy agreement telemetry if a 15:10 log ran today
        try:
            prov = get_latest_stockfut_decision("PROVISIONAL_1510", symbol="UNIVERSE")
            prov_payload = (prov or {}).get("payload") or {}
            if prov_payload.get("scan_date") == asof_str:
                prov_map = {p["symbol"]: p.get("side") for p in prov_payload.get("picks", [])}
                eod_map = {w.symbol: w.side for w in top_watchlist}
                confirmed = sorted(s for s, sd in prov_map.items() if eod_map.get(s) == sd)
                invalidated = sorted(s for s in prov_map if s not in confirmed)
                invalidated_reasons = {s: eod_drops.get(s.upper(), "UNKNOWN") for s in invalidated}
                new_at_eod = sorted(s for s in eod_map if s not in prov_map)
                fail_pct = round((len(invalidated) / len(prov_map)) * 100.0, 1) if prov_map else 0.0
                log_stockfut_decision(
                    kind="PROVISIONAL_DIFF_1930",
                    symbol="UNIVERSE",
                    payload={
                        "scan_date": asof_str,
                        "provisional_regime": prov_payload.get("regime"),
                        "eod_regime": regime,
                        "provisional_count": len(prov_map),
                        "confirmed_count": len(confirmed),
                        "invalidated_count": len(invalidated),
                        "invalidated_pct": fail_pct,
                        "confirmed_symbols": confirmed,
                        "invalidated_symbols": invalidated,
                        "invalidated_reasons": invalidated_reasons,
                        "new_at_eod_symbols": new_at_eod,
                    },
                )
                log.info(
                    "[STOCKFUT 19:30] Provisional 15:10 vs 19:30 diff: %d/%d confirmed, %d invalidated (%.1f%%) %s",
                    len(confirmed), len(prov_map), len(invalidated), fail_pct,
                    invalidated_reasons if invalidated_reasons else "",
                )
        except Exception as e:
            log.debug("[STOCKFUT 19:30] Provisional diff logging error: %s", e)

        try:
            wl_dicts = [
                {
                    "symbol": w.symbol,
                    "direction": w.side,
                    "setup": w.bias,
                    "score": w.score,
                    "trigger_price": w.planned_entry,
                    "sl_price": w.sl,
                    "t1_price": w.t1,
                    "t2_price": w.t2,
                    "risk_per_lot": (w.planned_entry - w.sl if w.side == "LONG" else w.sl - w.planned_entry) * w.lot_size,
                    "lot_size": w.lot_size,
                    "lots": w.lots,
                    "status": w.status,
                }
                for w in top_watchlist
            ]
            send_eod_watchlist_alert(asof_str, regime, wl_dicts)
        except Exception as e:
            log.warning("[STOCKFUT 19:30] EOD watchlist alert failed: %s", e)
    except Exception as e:
        log.error("[STOCKFUT 19:30] EOD scan failed: %s", e)


def _evaluate_intraday_paper_exits(now_dt: Optional[datetime] = None) -> None:
    """
    Evaluate opening gaps and quote-only exits for managed stock futures positions.
    Daily-bar exits (THESIS_BREAK, TRAIL, REGIME_TURN, TIME_STOP) stay at 09:30 IST.
    """
    now_ist = now_dt or datetime.now(IST)
    t_now = now_ist.time()
    close_cutoff = dt_time(15, 45) if now_ist.date() >= date(2026, 12, 7) else dt_time(15, 30)
    if t_now < dt_time(9, 15) or t_now > close_cutoff:
        return

    open_trades = get_open_stockfut_trades()
    if not open_trades:
        return

    symbols = sorted({str(t["tradingsymbol"]) for t in open_trades if t.get("tradingsymbol")})
    if not symbols:
        return

    try:
        client = get_kite_data_client()
        quotes = client.get_futures_quotes(symbols)
    except Exception as e:
        log.warning("[STOCKFUT INTRADAY] Quote fetch failed: %s", e)
        return

    if not quotes:
        return

    cfg = load_stockfut_config()
    paper_exec = PaperExecutor(cfg=cfg)
    live_exec = LiveExecutor(cfg=cfg, kite_client=client)
    allowed_rules = {"HARD_STOP", "GAP_THROUGH", "T1_HIT", "T2_HIT", "EXPIRY"}

    for trade in open_trades:
        tsym = str(trade.get("tradingsymbol", ""))
        q = quotes.get(tsym)
        if not q or float(q.get("price") or 0.0) <= 0.0:
            continue
        if trade.get("mode") == "LIVE" and not _is_current_futures_quote(q):
            continue

        ltp = float(q["price"])
        est_atr = _resolve_trade_atr(trade)
        intraday_market = {
            "price": ltp,
            "bid": float(q.get("bid") or ltp),
            "ask": float(q.get("ask") or ltp),
            "atr": est_atr,
        }
        entry_day = str(trade.get("entry_time") or "")[:10]
        if t_now < dt_time(9, 29) and entry_day and entry_day < now_ist.date().isoformat():
            opening_price = float((q.get("ohlc") or {}).get("open") or 0)
            if opening_price > 0:
                intraday_market["open"] = opening_price
        dec = evaluate_future_exit(
            trade=trade, market=intraday_market, now=now_ist, cfg=cfg, evaluate_gap="open" in intraday_market
        )
        if not dec or dec.rule not in allowed_rules:
            continue

        log.info(
            "[STOCKFUT INTRADAY] Trade #%d (%s) triggered %s (%s) @ ₹%.2f",
            trade["id"], tsym, dec.rule, dec.action, ltp,
        )
        ex = live_exec if str(trade.get("mode", "")).upper() in ("LIVE", "SHADOW") else paper_exec
        applied = ex.apply_exit(trade["id"], decision=dec, quote=q, asof=now_ist)

        if applied:
            try:
                updated = get_stockfut_trade_by_id(trade["id"]) or trade
                ev_type = "SL_HIT" if dec.rule in ("HARD_STOP", "GAP_THROUGH") else dec.rule
                payload = {
                    **updated,
                    "direction": updated.get("side", trade.get("side", "")),
                    "realized_pnl": float(updated.get("pnl", 0.0) or 0.0),
                    "exit_price": float(updated.get("exit_price") or ltp),
                }
                send_trade_event_alert(ev_type, payload, detail=dec.reason)
            except Exception as e:
                log.warning("[STOCKFUT INTRADAY] Exit alert failed for #%d: %s", trade["id"], e)


def job_stockfut_reconcile() -> None:
    """Broker reconciliation and intraday exit monitor."""
    if not is_trading_day():
        return
    now_ist = datetime.now(IST)
    # Yield the 09:30 execution window so morning exits/entries never race with 15m reconcile
    if now_ist.hour == 9 and 29 <= now_ist.minute <= 32:
        return
    with _EXECUTION_LOCK:
        reconcile_periodic()
        _evaluate_intraday_paper_exits(now_dt=now_ist)


def register_stockfut_jobs(scheduler: Any) -> None:
    """
    Register all stock futures cron/interval jobs with APScheduler.
    Called once during startup in job_runner.py.
    """
    if scheduler is None:
        log.warning("Scheduler not provided to register_stockfut_jobs")
        return

    # 1. 08:45 Morning Refresh (Mon-Fri)
    scheduler.add_job(
        job_stockfut_morning_refresh,
        "cron",
        hour=8,
        minute=45,
        day_of_week="mon-fri",
        id="stockfut_morning_refresh",
        replace_existing=True,
    )

    # 2. 09:30 Morning Execution Routine (Mon-Fri)
    scheduler.add_job(
        job_stockfut_morning_execution,
        "cron",
        hour=9,
        minute=30,
        day_of_week="mon-fri",
        id="stockfut_morning_execution",
        replace_existing=True,
    )

    # 3. 12:20 Midday Retry Routine for transient 09:30 RETRY rows (Mon-Fri)
    scheduler.add_job(
        job_stockfut_midday_retry,
        "cron",
        hour=12,
        minute=20,
        day_of_week="mon-fri",
        id="stockfut_midday_retry_1220",
        replace_existing=True,
    )

    # 4. 15:10 Provisional Scan (read-only telemetry for 19:30 agreement tracking)
    scheduler.add_job(
        job_stockfut_provisional_scan,
        "cron",
        hour=15,
        minute=10,
        day_of_week="mon-fri",
        id="stockfut_provisional_scan_1510",
        replace_existing=True,
    )

    # 5. Evening EOD Scan on final settlement bhavcopy (Mon-Fri at 19:30 IST)
    scheduler.add_job(
        job_stockfut_eod_scan,
        "cron",
        hour=19,
        minute=30,
        day_of_week="mon-fri",
        id="stockfut_eod_scan_evening",
        replace_existing=True,
    )

    # Capture expiry-day candles while the exact contract remains in Kite's master.
    scheduler.add_job(
        archive_rejected_stockfut,
        "cron",
        hour="16,21",
        minute=20,
        timezone=IST,
        id="stockfut_rejection_archive",
        replace_existing=True,
        max_instances=1,
    )

    # Check the first continuous quotes after the pre-open auction.
    scheduler.add_job(
        job_stockfut_reconcile,
        "cron",
        hour=9,
        minute=16,
        day_of_week="mon-fri",
        id="stockfut_reconcile_open_0916",
        replace_existing=True,
    )

    # Regular reconciliation throughout the session.
    scheduler.add_job(
        job_stockfut_reconcile,
        "cron",
        minute="*/15",
        hour="9-15",
        day_of_week="mon-fri",
        id="stockfut_reconcile_15m",
        replace_existing=True,
    )

    log.info("Registered all stock futures scheduled jobs with APScheduler")
