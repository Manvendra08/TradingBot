"""
Data Pipeline Orchestrator v2.11-safe-io
fetch → detect → dedup → digest → alert

Safe parallelism branch goals:
- Single-flight run_pipeline lock (fail-closed on duplicate ticks)
- Bounded parallel fetch only, serialized commit boundary
- Intra-symbol parallel chart/news I/O with deadlines
- Async LLM default with frozen deterministic v1 decision
- NSE news bypass at deterministic input stage
- IP refresh off critical path
"""

import logging
import re
import threading
import time
from concurrent.futures import Future, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any

import pytz

from config.settings import WATCH_SYMBOLS, get_symbol_thresholds, LLM_ENRICHMENT_ASYNC, MAX_ANOMALIES_PER_SYMBOL, ANOMALY_MIN_SEVERITY
from config.settings import DISABLE_LLM_ENRICHMENT as _DISABLE_LLM_ENV
from config.runtime_config import CPS_SYMBOLS
from src.alerts.dedup import is_duplicate, record_alert, should_send_zero_signal
from src.alerts.digest import build_digest, synthesize_market_insight, format_options_insight
# Enforces edge_health check pipeline integration rule
from src.alerts.telegram_dispatcher import send_text, send_text_and_return_id, edit_message_text, send_digest_with_details
from src.engine.anomaly_detector import detect_anomalies
from src.engine.intelligence import generate_intelligence_structured
from src.engine.paper_trading import _invalidate_pattern_cache
from src.engine.pipeline_concurrency import single_flight_gate, serialized_commit_gate, pipeline_io_executor
from src.engine.provider_parallel import run_with_deadline
from src.engine.runtime_caches import (
    KITE_HEALTH_TTL_S,
    POSITION_RECONCILE_TTL_S,
    kite_health_cache,
    position_sync_cache,
    position_sync_dirty_state,
)
from src.engine.scan_cache import update_scan_snapshot
from src.engine.scan_summary import save_scan_summary
from src.fetchers.chart_fetcher import get_chart_fetcher
from src.fetchers.router import fetch_option_chain
from src.intelligence.history_analyzer import IST_OFFSET, get_analyzer
from src.models.schema import (
    get_previous_underlying,
    get_previous_underlying_for_expiry,
    insert_alert,
    insert_snapshots,
    insert_underlying_price,
    mark_telegram_sent,
)
from src.utils.ip_monitor import check_ip_changed

log = logging.getLogger(__name__)

IST = pytz.timezone("Asia/Kolkata")
NSE_NEWS_BYPASS_SYMBOLS = {"NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY", "MIDCPNIFTY"}
_CLEANUP_DATES: set[str] = set()
_llm_pacing_lock = threading.Lock()
_HAS_CHECKED_STARTUP_NEWS: bool = False

def _process_symbol(*args, **kwargs):
    # Backward compatibility alias for _process_prefetched_symbol in test mocks
    return _process_prefetched_symbol(*args, **kwargs)



def _refresh_ip_async() -> None:
    try:
        res = check_ip_changed()
        if res:
            old_ip, new_ip = res
            send_text(
                f"🌐 **ISP IP Address Changed**\nOld: `{old_ip}`\nNew: `{new_ip}`\n\nPlease review broker allowlist settings if applicable."
            )
            # Also trigger Shoonya IP guard with the known new IP so it
            # attempts the headless portal update immediately (mid-day change)
            try:
                from src.fetchers.shoonya_ip_guard import run_daily_ip_check
                guard_result = run_daily_ip_check(known_new_ip=new_ip, force_rerun=True)
                if guard_result.get("reason") == "ip_auto_updated":
                    log.info("[pipeline] Shoonya IP auto-updated via mid-day guard trigger")
                elif guard_result.get("skip"):
                    log.warning("[pipeline] Shoonya IP guard skipped after mid-day change: %s", guard_result.get("reason"))
            except Exception as guard_exc:
                log.warning("Shoonya IP guard mid-day trigger failed: %s", guard_exc)
    except Exception as exc:
        log.warning("Async IP refresh failed: %s", exc)


def _maybe_sync_positions(force_reason: str | None = None) -> None:
    from config.runtime_config import is_broker_trade_enabled
    if not is_broker_trade_enabled():
        return
    dirty, reason = position_sync_dirty_state.consume()
    if force_reason:
        dirty = True
        reason = force_reason
    heartbeat = position_sync_cache.get("heartbeat")
    if not dirty and heartbeat:
        return
    try:
        from src.engine.live_trading import sync_direct_kite_positions
        sync_direct_kite_positions()
        position_sync_dirty_state.clear()
        position_sync_cache.put("heartbeat", {"reason": reason}, POSITION_RECONCILE_TTL_S)
        log.info("Position sync completed: %s", reason)
    except Exception:
        position_sync_dirty_state.mark_dirty("sync_failed")
        log.exception("Direct Kite position synchronization failed")


def _ensure_kite_health() -> None:
    from config.runtime_config import is_broker_trade_enabled
    if not is_broker_trade_enabled():
        return
    cached = kite_health_cache.get("session_ok")
    if cached:
        return
    try:
        from src.engine.live_trading import get_kite_client
        kite = get_kite_client()
        if kite is None:
            raise RuntimeError("kite client unavailable")
        kite_health_cache.put("session_ok", True, KITE_HEALTH_TTL_S)
    except Exception:
        kite_health_cache.invalidate("session_ok")
        try:
            from src.services.zerodha_auto_login import auto_login_kite
            result = auto_login_kite(force=False)
            if result.get("success"):
                kite_health_cache.put("session_ok", True, KITE_HEALTH_TTL_S)
            else:
                log.warning("Kite auto-login failed: %s", result.get("message", ""))
        except Exception:
            kite_health_cache.invalidate("session_ok")
            log.exception("Kite connectivity check failed")


def _ensure_shoonya_session() -> None:
    """Pre-warm the Shoonya OAuth session before the fetch deadline clock starts.

    login() holds a cross-process FileLock during Playwright (~25-35 s).  If we
    call it inside the 30 s option_chain deadline window it almost always times
    out on the first cold-start scan.  Calling it here — synchronously, before
    prefetch futures are submitted — guarantees the token is on disk by the time
    shoonya_fetcher.fetch_option_chain() runs, so the fetch itself stays fast.
    """
    try:
        from src.fetchers.shoonya_fetcher import get_shoonya_fetcher
        fetcher = get_shoonya_fetcher()
        # _load_cached_token refreshes from disk; if token is already valid,
        # login() returns immediately (no Playwright, no lock wait).
        fetcher._load_cached_token()
        if fetcher.access_token:
            try:
                from src.models.schema import stamp_health
                stamp_health("shoonya_session", "OK", "session_ready")
            except Exception:
                pass
            return

        if not fetcher.access_token:
            # If fetcher is already logging in, don't launch another thread
            if getattr(fetcher, "_is_logging_in", False):
                log.info("[pipeline] Shoonya login already in progress — skipping duplicate trigger")
                return

            log.info("[pipeline] Shoonya session not ready — warming up before fetch deadline starts")
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                fetcher._is_logging_in = True
                future = executor.submit(fetcher.login)
                try:
                    # Allow up to 35s for full Playwright launch + TOTP flow without premature timeout
                    ok = future.result(timeout=35.0)
                except concurrent.futures.TimeoutError:
                    log.warning("[pipeline] Shoonya login timed out after 35s — falling back to dhan_commodity")
                    ok = False
                finally:
                    fetcher._is_logging_in = False

            if ok:
                log.info("[pipeline] Shoonya session ready")
                try:
                    from src.models.schema import stamp_health
                    stamp_health("shoonya_session", "OK", "session_ready")
                except Exception as exc:
                    # Health stamp failure is non-fatal but worth a debug line
                    # so a misconfigured DB doesn't get silently masked.
                    log.debug("[pipeline] stamp_health(shoonya_session, OK) failed: %s", exc)
            else:
                log.warning("[pipeline] Shoonya login failed — fetcher will fall back to dhan_commodity")
                try:
                    from src.models.schema import stamp_health
                    stamp_health("shoonya_session", "DOWN", "login_failed")
                except Exception as exc:
                    log.debug("[pipeline] stamp_health(shoonya_session, DOWN) failed: %s", exc)
    except Exception as exc:
        log.warning("[pipeline] _ensure_shoonya_session error (non-fatal): %s", exc)


def _prefetch_symbol_data(symbol: str, fetched_at: str) -> dict:
    packet = {"symbol": symbol, "fetched_at": fetched_at, "start_time": time.time()}
    oc = run_with_deadline("option_chain", lambda: fetch_option_chain(symbol))
    packet["option_chain_result"] = oc
    if symbol in CPS_SYMBOLS:
        packet["cps_chain_at"] = datetime.now(timezone.utc)
    if not oc.ok or not oc.data:
        return packet

    oc_data = oc.data
    underlying = oc_data.get("underlying_price")

    # Accumulate next expiry options data when current expiry DTE is < 2 days (or < 5 days for MCX symbols)
    expiry = oc_data.get("expiry")
    if expiry:
        try:
            exp_date = datetime.strptime(expiry, "%Y-%m-%d").date()
            today = datetime.now(IST).date()
            dte = (exp_date - today).days
            is_mcx = symbol.upper().strip().split()[0] in {"NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"}
            threshold = 5 if is_mcx else 2

            if 0 <= dte < threshold:
                all_exps = sorted(list(set(oc_data.get("all_expiries", []))))
                future_exps = [e for e in all_exps if datetime.strptime(e, "%Y-%m-%d").date() > exp_date]
                if future_exps:
                    next_exp = future_exps[0]
                    packet["next_expiry_future"] = pipeline_io_executor.submit(
                        lambda: run_with_deadline(
                            "next_option_chain",
                            lambda: fetch_option_chain(symbol, expiry=next_exp)
                        )
                    )
                    log.info("[pipeline] %s | DTE is %d (< %d days). Submitting parallel fetch for next expiry %s",
                             symbol, dte, threshold, next_exp)
        except Exception as e:
            log.warning("[pipeline] %s | Failed to schedule next expiry pre-fetch: %s", symbol, e)

    chart_future = pipeline_io_executor.submit(
        lambda: run_with_deadline(
            "chart",
            lambda: get_chart_fetcher().fetch(
                symbol,
                reference_price=underlying,
                target_expiry=expiry,
            ) or {},
            timeout_s=25.0
        )
    )

    from src.services.news_worker import get_cached_news_sentiment
    cached_news = get_cached_news_sentiment(symbol)
    packet["news_result"] = {"ok": True, "data": cached_news, "bypassed": False}

    is_index = symbol.upper().strip().split()[0] in NSE_NEWS_BYPASS_SYMBOLS
    if is_index:
        try:
            from src.engine.index_contributors import calculate_contributor_sentiment
            packet["contributor_sentiment"] = calculate_contributor_sentiment(symbol)
        except Exception as cs_err:
            log.debug("[pipeline] %s | Contributor sentiment prefetch failed: %s", symbol, cs_err)
            packet["contributor_sentiment"] = None
    else:
        packet["contributor_sentiment"] = None

    # BUG-H06 FIX: Safe dict conversion for chart_result - evaluate chart first
    chart_result = chart_future.result()
    if hasattr(chart_result, '__dict__'):
        packet["chart_result"] = chart_result.__dict__
    elif isinstance(chart_result, dict):
        packet["chart_result"] = chart_result
    else:
        packet["chart_result"] = {"ok": True, "data": chart_result}

    packet["oc_data"] = oc_data
    return packet


def get_eligible_symbols(symbols: list[str] | None = None, is_test: bool = False) -> list[str]:
    """Check eligible symbols list to be scanned.
    Use the regular watchlist plus configured CPS routes and active CPS cycles.
    """
    if symbols is not None and is_test:
        return list(symbols)
    from config.runtime_config import get_symbol_execution_target, load_runtime_config
    from src.engine.conditional_premium_strangle import scan_symbols as cps_scan_symbols
    cfg = load_runtime_config()
    paper_symbols = set(cfg.get("paper_enabled_symbols") or [])
    live_symbols = set(cfg.get("live_enabled_broker_symbols") or [])
    target_symbols = {
        s for s in WATCH_SYMBOLS
        if get_symbol_execution_target(s, cfg) in ("both", "paper", "broker")
    } if isinstance(cfg.get("symbol_execution_targets"), dict) and cfg.get("symbol_execution_targets") else set()
    configured_eligible = paper_symbols | live_symbols | target_symbols
    if not configured_eligible:
        configured_eligible = set(WATCH_SYMBOLS)
    eligible_universe = [s for s in WATCH_SYMBOLS if s in configured_eligible]
    if not eligible_universe:
        eligible_universe = list(WATCH_SYMBOLS)
    eligible_universe = list(dict.fromkeys([*eligible_universe, *cps_scan_symbols(cfg)]))

    if symbols is not None:
        return [s for s in symbols if s in eligible_universe]
    return list(eligible_universe)


def run_pipeline(symbols: list[str] | None = None, force: bool = False, is_test: bool = False) -> None:
    symbols = get_eligible_symbols(symbols, is_test=is_test)
    fetched_at = datetime.now(timezone.utc).isoformat()

    global _HAS_CHECKED_STARTUP_NEWS
    with single_flight_gate.acquire_or_skip("run_pipeline") as acquired:
        if not acquired:
            return

        # On fresh start/restart, ensure news worker has evaluated if last run was > 60m ago
        if not _HAS_CHECKED_STARTUP_NEWS:
            _HAS_CHECKED_STARTUP_NEWS = True
            try:
                from src.services.news_worker import ensure_news_worker_ready
                ensure_news_worker_ready(max_age_seconds=3600)
            except Exception as nw_exc:
                log.warning("[pipeline] Startup news check encountered exception: %s", nw_exc)

        log.info("Pipeline run started | %s | symbols=%s | force=%s | is_test=%s", fetched_at, symbols, force, is_test)
        pipeline_io_executor.submit(_refresh_ip_async)

        if not is_test:
            _maybe_sync_positions()
            _ensure_kite_health()
            _ensure_shoonya_session()  # warm Shoonya token before fetch deadline clock starts

        futures = {pipeline_io_executor.submit(_prefetch_symbol_data, symbol, fetched_at): symbol for symbol in symbols}
        prefetched = []
        for fut in as_completed(futures):
            try:
                prefetched.append(fut.result())
            except Exception as exc:
                symbol = futures[fut]
                log.exception("Prefetch stage failed for %s", symbol)
                if not is_test:
                    _report_scan_failure({"symbol": symbol, "fetched_at": fetched_at}, "CRASHED", type(exc).__name__)

        # BUG-H07 FIX: Safe sorted() key with fallback for normalized symbols
        symbols_list = list(symbols)
        for packet in sorted(prefetched, key=lambda x: symbols_list.index(x["symbol"]) if x["symbol"] in symbols_list else 999):
            try:
                from src.engine.scan_sentinel import ScanRunRecorder

                with ScanRunRecorder(packet["symbol"], metadata_only=True) as recorder:
                    packet["_scan_errors"] = recorder.errors
                    packet["_scan_warnings"] = recorder.warnings
                    _process_prefetched_symbol(packet, is_test=is_test)
                if not is_test and not packet.get("_scan_failed"):
                    try:
                        from src.models.schema import stamp_health
                        stamp_health(f"last_scan_{packet['symbol']}", "OK", f"scan_ok fetched_at={fetched_at}")
                    except Exception:
                        log.warning("%s: Could not stamp scan health", packet["symbol"], exc_info=True)
            except Exception as exc:
                log.exception("Unhandled pipeline error for %s", packet.get("symbol"))
                if not is_test:
                    _report_scan_failure(packet, "CRASHED", type(exc).__name__)

        log.info("Pipeline run complete | %s", fetched_at)
        if not is_test:
            try:
                from config.symbol_classes import is_market_open
                if any(is_market_open(idx) for idx in ("NIFTY", "BANKNIFTY", "SENSEX")):
                    from src.alerts.heavyweight_digest import record_and_dispatch_heavyweights
                    pipeline_io_executor.submit(record_and_dispatch_heavyweights)
            except Exception as hw_exc:
                log.warning("[pipeline] Heavyweights snapshot submission failed: %s", hw_exc)


def _async_llm_enrich_and_edit(
    symbol: str,
    intel: dict,
    scan_context: dict,
    new_alerts: list,
    news_data: dict | None,
    fetched_at: str,
    digest_id: str,
    message_id: int,
    dedup_suppressed: int,
    intel_text_base: str,
) -> Any:
    """
    Background task to fetch LLM verdict and edit digest message.
    Runs after digest v1 is sent; edits message with v2 containing thesis.
    """
    llm_verdict = None
    try:
        from src.engine.llm_enrichment import get_llm_verdict

        time.sleep(1.5)  # Pacing delay to avoid Groq TPM limits
        with _llm_pacing_lock:
            llm_verdict = get_llm_verdict(
                symbol,
                intel,
                scan_context,
                alerts=new_alerts,
                news_data=news_data,
                open_trade=None,
            )
            
        if not llm_verdict:
            log.debug("%s: async LLM returned no verdict", symbol)
            return

        log.info(
            "%s: async LLM verdict — %s (%d%%) risk=%s",
            symbol,
            llm_verdict.action,
            llm_verdict.confidence,
            llm_verdict.risk_rating,
        )

        intel_v2 = generate_intelligence_structured(
            symbol,
            new_alerts,
            scan_context=scan_context,
            ai_verdict=llm_verdict,
        )
        intel_text_v2 = intel_v2.get("telegram_text", intel_text_base) if intel_v2 else intel_text_base

        action_emoji = {
            "GO_LONG": "🟢",
            "GO_SHORT": "🔴",
            "NO_TRADE": "⚪",
        }.get(getattr(llm_verdict, "action", "NO_TRADE"), "❓")
        risk_emoji = {"LOW": "🟢", "MEDIUM": "🟡", "HIGH": "🔴"}.get(
            getattr(llm_verdict, "risk_rating", "MEDIUM"), "❓"
        )
        m_name = getattr(llm_verdict, "model_name", None) or ""
        m_tag = f" [{m_name}]" if m_name else ""
        thesis_line = f"\n\n{action_emoji} *AI Trade Plan*{m_tag} ({llm_verdict.action}, {llm_verdict.confidence}%)\n"
        thesis_line += f"📋 *Contract:* `{llm_verdict.instrument}`\n"
        thesis_line += f"🎯 *Entry:* {llm_verdict.entry_trigger}\n"
        thesis_line += f"💰 *Premium:* {llm_verdict.entry_premium_range}\n"
        thesis_line += f"🛑 *SL:* {llm_verdict.stop_loss}\n"
        thesis_line += f"🎯 *T1:* {llm_verdict.target_1} | *T2:* {llm_verdict.target_2}\n"
        thesis_line += f"📊 *R:R:* {llm_verdict.risk_reward} | {risk_emoji} *Risk:* {llm_verdict.risk_rating}\n"
        thesis_line += f"💡 *Thesis:* {llm_verdict.thesis}\n"
        thesis_line += f"⚠️ *Invalidation:* {llm_verdict.invalidation}\n"
        if llm_verdict.catalyst and llm_verdict.catalyst != "No major catalyst":
            thesis_line += f"📅 *Catalyst:* {llm_verdict.catalyst}\n"

        intel_text_v2 += thesis_line

        structured_payload = _build_structured_payload(
            symbol, fetched_at, scan_context, intel, llm_verdict,
            news_data=news_data, open_trade=None, digest_id=digest_id,
        )

        _, digest_msg_v2 = build_digest(
            symbol=symbol,
            alerts=new_alerts,
            fetched_at=fetched_at,
            scan_context=scan_context,
            intelligence_text=intel_text_v2,
            paper_trade_status=None,
            live_trade_status=None,
            llm_verdict=llm_verdict,
            structured_payload=structured_payload,
            digest_id=digest_id,
        )

        if edit_message_text(message_id, digest_msg_v2):
            log.info("%s: async LLM digest v2 edit successful", symbol)
        else:
            log.debug("%s: async LLM digest v2 edit failed, sending follow-up", symbol)
            send_text(f"🔄 *Updated analysis for {symbol}:*\n\n{thesis_line}")

    except Exception as e:
        log.warning("%s: async LLM enrichment thread failed: %s", symbol, e)
    return llm_verdict


def _report_scan_failure(packet: dict, status: str, reason: str) -> None:
    """Cover exits before the normal report, without sending raw exception payloads."""
    from src.engine.scan_sentinel import run_sentinel
    from src.models.schema import stamp_health

    packet["_scan_failed"] = True
    symbol = packet["symbol"]
    try:
        stamp_health(f"last_scan_{symbol}", "DOWN", f"{status}: {reason}")
    except Exception:
        log.warning("%s: Failed to stamp scan failure", symbol, exc_info=True)
    try:
        oc = packet.get("oc_data") or {}
        pipeline_io_executor.submit(run_sentinel, {
            "symbol": symbol, "status": status, "trade_decision_status": status,
            "trade_decision_reason": reason, "source": oc.get("source", "failed"),
            "expiry": oc.get("expiry"), "snapshot_id": packet.get("snapshot_id"),
            "timestamp_ist": datetime.now(IST).isoformat(), "fetched_at": packet.get("fetched_at"),
            "scan_duration_ms": max(0, int((time.time() - packet.get("start_time", time.time())) * 1000)),
            "errors": [reason], "total_strikes": len(oc.get("strikes") or []),
            "is_test": False,
        })
    except Exception:
        log.exception("%s: Sentinel failure submission failed", symbol)


def _schedule_sentinel(enrichment: Future | None, **fields: Any) -> None:
    """Dispatch once, whether enrichment succeeds, fails, or is cancelled."""
    from src.engine.scan_sentinel import run_sentinel

    def submit_report(future: Future | None = None) -> None:
        try:
            if future is not None and not future.cancelled() and future.exception() is None:
                fields["llm_verdict"] = future.result() or fields["llm_verdict"]
            pipeline_io_executor.submit(run_sentinel, _build_sentinel_report(**fields))
        except Exception:
            log.exception("%s: Sentinel submission failed", fields["symbol"])

    if enrichment is None:
        submit_report()
    else:
        enrichment.add_done_callback(submit_report)


def _build_sentinel_report(
    symbol: str,
    *,
    scan_duration_ms: int,
    opt_rows: list[dict],
    underlying_price: float,
    expiry: str,
    source: str,
    llm_verdict: Any,
    intel: dict | None,
    scan_context: dict | None,
    is_test: bool,
    warnings: list,
    errors: list,
    fetcher_errors: list,
    snapshot_id: str | None = None,
) -> dict:
    """Capture the signal contract and only measured values from the decision and verdict."""
    from src.engine.scan_sentinel import _number, _option_contract

    ctx = scan_context or {}
    td = (intel or {}).get("trade_decision") or ctx.get("trade_decision") or {}
    ts_ist = ctx.get("_sentinel_timestamp") or datetime.now(IST).isoformat()

    def verdict(key: str) -> Any:
        return llm_verdict.get(key) if isinstance(llm_verdict, dict) else getattr(llm_verdict, key, None)

    def premium(key: str) -> float | None:
        text = str(verdict(key) or "").replace(",", "")
        if re.search(r"\b(underlying|spot|index)\b", text, re.IGNORECASE):
            return None
        match = re.search(r"\d+(?:\.\d+)?", text)
        return _number(match.group()) if match else None

    contract = _option_contract(str(verdict("instrument") or ""))
    greeks = {key: _number(td.get(key)) for key in ("delta", "theta", "vega")}
    resolved_expiry = td.get("resolved_expiry")
    if contract:
        strike, side = contract
        if ((td.get("strike") is not None and _number(td["strike"]) != strike)
                or (td.get("option_side") and td["option_side"] != side)):
            greeks = dict.fromkeys(greeks)
            resolved_expiry = None
        for row in opt_rows:
            if _number(row.get("strike")) == strike and str(row.get("option_type")).upper() == side:
                resolved_expiry = resolved_expiry or row.get("expiry")
                for key, value in greeks.items():
                    if value is None:
                        greeks[key] = _number(row.get(key))
                break

    return {
        "symbol": symbol,
        "timestamp_ist": ts_ist,
        "scan_duration_ms": scan_duration_ms,
        "underlying_price": _number(underlying_price) or 0.0,
        "expiry": expiry or "",
        "source": source or "unknown",
        "total_strikes": len(opt_rows),
        "zero_ltp_strikes": sum(1 for row in opt_rows if not _number(row.get("ltp"))),
        "zero_oi_strikes": sum(1 for row in opt_rows if not _number(row.get("oi"))),
        "llm_action": verdict("action"),
        "llm_instrument": verdict("instrument"),
        "llm_confidence": _number(verdict("confidence")),
        "llm_entry_premium": premium("entry_premium_range"),
        "llm_target_1": premium("target_1"),
        "llm_target_2": premium("target_2"),
        "llm_stop_loss": premium("stop_loss"),
        "trade_decision_status": td.get("status"),
        "trade_decision_reason": td.get("reason"),
        "execution_source": td.get("execution_source"),
        "lots": td.get("lots"),
        "margin_req": td.get("margin_req"),
        "available_capital": td.get("available_capital"),
        "iv_percentile_timestamp": ctx.get("iv_percentile_timestamp"),
        "resolved_expiry": resolved_expiry,
        "fetched_at": ctx.get("fetched_at"),
        "is_fallback": ctx.get("is_fallback", False),
        **greeks,
        "warnings": [w for w in (warnings or []) if w],
        "errors": [e for e in (errors or []) if e],
        "fetcher_errors": list(fetcher_errors or []),
        "option_premium_used": premium("entry_premium_range"),
        "snapshot_id": snapshot_id or ctx.get("snapshot_id"),
        "log_lines": [],
        "is_test": is_test,
        "status": "COMPLETED",
    }


def _build_structured_payload(symbol: str, fetched_at: str, scan_context: dict, intel: dict, llm_verdict: Any, news_data: dict | None = None, open_trade: dict | None = None, exit_advice: Any = None, digest_id: str | None = None, timeframe_res: dict | None = None) -> dict:
    td = (intel or {}).get("trade_decision") or {}
    
    # 1. Header
    try:
        dt = datetime.fromisoformat(fetched_at or "").astimezone(timezone.utc)
        dt = dt.astimezone(IST)
        ts = dt.strftime("%H:%M IST")
    except Exception:
        ts = "N/A"

    trade_entered = bool((intel or {}).get("trade_entered"))
    
    # Check actual database trade status for paper/live trades
    tf_entered = timeframe_res and isinstance(timeframe_res, dict) and timeframe_res.get("action") == "EXECUTED"
    paper_res = (intel or {}).get("paper_res") if isinstance(intel, dict) else None
    paper_opened = isinstance(paper_res, dict) and paper_res.get("action") in ("OPENED", "EXECUTED", "ENTERED")
    
    multileg_payload = None
    if isinstance(paper_res, dict):
        p_act = str(paper_res.get("action") or "").upper()
        # Only populate multileg_payload if it is genuinely a MULTILEG / TFSS strategy
        strat_type = str(paper_res.get("strategy_type") or "").upper()
        is_ml_strat = (
            strat_type in (
                "TFSS", "MULTILEG", "IRON_CONDOR", "SHORT_STRANGLE",
                "SHORT_STRADDLE", "BEAR_CALL_SPREAD", "BULL_PUT_SPREAD",
                "JADE_LIZARD",
            )
            or bool(paper_res.get("legs"))
            or bool(paper_res.get("decision_stage"))
            or bool(paper_res.get("live_books"))
            or "book_id" in paper_res
        )

        if is_ml_strat:
            closed_items = paper_res.get("closed") or ([paper_res] if p_act == "CLOSED" else [])
            multileg_payload = {
                "action": p_act or "NONE",
                "decision_stage": paper_res.get("decision_stage"),
                "trade_id": paper_res.get("trade_id"),
                "book_id": paper_res.get("book_id"),
                "strategy_type": paper_res.get("strategy_type"),
                "legs": paper_res.get("legs") or [],
                "net_premium": paper_res.get("net_premium"),
                "margin": paper_res.get("margin"),
                "margin_cap": paper_res.get("margin_cap"),
                "net_delta": paper_res.get("net_delta"),
                "delta_cap": paper_res.get("delta_cap"),
                "confidence": paper_res.get("confidence"),
                "entry_quality": paper_res.get("entry_quality"),
                "quality_reasons": paper_res.get("quality_reasons") or [],
                "risk_profile": paper_res.get("risk_profile") or {},
                "book_greeks": paper_res.get("book_greeks") or {},
                "exit_plan": paper_res.get("exit_plan") or {},
                "adjustment_plan": paper_res.get("adjustment_plan"),
                "entry_rationale": paper_res.get("entry_rationale"),
                "thesis": paper_res.get("thesis"),
                "reason": paper_res.get("reason"),
                "live_books": paper_res.get("live_books") or [],
                "closed_items": closed_items,
                "ai_exit_advice": paper_res.get("ai_exit_advice"),
                "ai_model_name": paper_res.get("ai_model_name"),
                "live_res": (intel or {}).get("live_res"),
            }

    # Fallback: only query the DB when the symbol *could* have multileg books.
    # Without this guard the query runs for every watched symbol that didn't
    # produce a multileg_payload this cycle (e.g. MIDCPNIFTY which is not in
    # ALLOWED_SYMBOLS), wasting a DB round-trip per scan cycle.
    if not multileg_payload or not multileg_payload.get("live_books"):
        try:
            from config.multileg_strategies import ALLOWED_SYMBOLS
        except ImportError:
            ALLOWED_SYMBOLS = set()
        if symbol in ALLOWED_SYMBOLS:
            try:
                from src.models.schema import get_open_books_for_symbol
                ml_books = get_open_books_for_symbol(symbol)
                if ml_books:
                    if not multileg_payload:
                        multileg_payload = {
                            "action": "HOLD",
                            "decision_stage": "BOOK_MONITOR",
                            "live_books": ml_books,
                            "reason": f"Holding {len(ml_books)} active multi-leg book(s)",
                        }
                    else:
                        multileg_payload["live_books"] = ml_books
            except Exception as exc:
                log.warning("[pipeline] Fallback open-book lookup failed for %s: %s", symbol, exc)
    actual_lots = 1
    db_entered = False
    # Prefer in-memory evidence from the runner before falling back to a
    # digest_id-keyed DB lookup. Some runners (e.g. multileg) return the
    # trade_id and lots directly in paper_res; others store the trade under
    # a different digest_id than the one we have. Both fallbacks below
    # cover the most common cases.
    if isinstance(paper_res, dict):
        pr_action = str(paper_res.get("action") or "").upper()
        if pr_action in ("ENTERED", "OPENED", "EXECUTED", "ENTERED_TFSS", "ENTERED_TFSS_LIVE") and (
            paper_res.get("trade_id") or paper_res.get("short_trade_id")
        ):
            db_entered = True
            # multileg/TFSS runner returns total_lots, lots, or short_trade_id; fall back.
            lots_from_res = paper_res.get("total_lots") or paper_res.get("lots")
            if lots_from_res:
                try:
                    actual_lots = int(lots_from_res)
                except (TypeError, ValueError):
                    actual_lots = 1
    if not db_entered and digest_id:
        from src.models.schema import get_conn
        try:
            with get_conn() as conn:
                # Check paper trades
                row = conn.execute("SELECT lots FROM paper_trades WHERE digest_id=?", (digest_id,)).fetchone()
                if row:
                    db_entered = True
                    actual_lots = row[0]
                else:
                    # Check live trades
                    row_live = conn.execute("SELECT lots FROM live_trades WHERE digest_id=?", (digest_id,)).fetchone()
                    if row_live:
                        db_entered = True
                    else:
                        # Check multi-leg trades
                        row_ml = conn.execute("SELECT id FROM multi_leg_trades WHERE digest_id=?", (digest_id,)).fetchone()
                        if row_ml:
                            db_entered = True
                        else:
                            # Final fallback: any trade opened for this symbol
                            # in the last 5 minutes. Covers runners that wrote
                            # a different digest_id than the one passed in.
                            # opened_at is stored ISO8601 UTC (schema contract);
                            # a naive local wall-clock cutoff is 5.5h behind on
                            # IST hosts and minted phantom re-entry allowances.
                            cutoff = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
                            row_recent = conn.execute(
                                "SELECT 1 FROM paper_trades WHERE symbol=? AND opened_at > ? "
                                "UNION SELECT 1 FROM live_trades WHERE symbol=? AND opened_at > ? "
                                "UNION SELECT 1 FROM multi_leg_trades WHERE symbol=? AND opened_at > ? "
                                "LIMIT 1",
                                (symbol, cutoff, symbol, cutoff, symbol, cutoff),
                            ).fetchone()
                            if row_recent:
                                db_entered = True
        except Exception as e:
            log.debug("Error checking actual trade for digest_id %s: %s", digest_id, e)
    
    is_decision_blocked = td.get("action") in ("BLOCK", "NO_ACTION", None) or not td.get("strike")
    if is_decision_blocked and not (db_entered or tf_entered or paper_opened):
        trade_entered = False
    else:
        trade_entered = db_entered or tf_entered or paper_opened or bool((intel or {}).get("trade_entered"))
    
    from config.settings import DEFAULT_LOTS_PER_TRADE
    base_lots = DEFAULT_LOTS_PER_TRADE
    if not db_entered:
        actual_lots = base_lots * td.get("tranche_count", 1) if td.get("tranche_count") else base_lots

    exp_val = scan_context.get("expiry") or scan_context.get("expiry_date")
    dte_val = scan_context.get("dte")
    if dte_val is None and exp_val:
        try:
            exp_dt = datetime.strptime(str(exp_val).strip(), "%Y-%m-%d").date()
            today_dt = datetime.now(IST).date()
            dte_val = max(0, (exp_dt - today_dt).days)
        except Exception:
            pass

    ai_model_name = getattr(llm_verdict, "model_name", None) if llm_verdict else None

    # Use LLM confidence when available (it's what drives trade decisions),
    # fall back to rule engine confidence
    llm_conf = None
    if llm_verdict:
        llm_conf = getattr(llm_verdict, "confidence", None) if hasattr(llm_verdict, "confidence") else (
            llm_verdict.get("confidence") if isinstance(llm_verdict, dict) else None
        )

    spot_val = scan_context.get("underlying") or scan_context.get("underlying_price") or 0.0

    header = {
        "symbol": symbol,
        "scan_time": ts,
        "expiry": exp_val,
        "dte": dte_val,
        "underlying": spot_val,
        "spot": spot_val,
        "market_regime": scan_context.get("market_regime") or "UNKNOWN",
        "confidence": llm_conf or (intel or {}).get("confidence", 0),
        "trade_entered": trade_entered,
        "ai_model_name": ai_model_name,
        "live_res": (intel or {}).get("live_res"),
    }

    is_timeframe = td.get("execution_source") == "TIMEFRAME"
    
    blocker_reason = None
    if not trade_entered:
        if isinstance(paper_res, dict) and paper_res.get("reason"):
            blocker_reason = paper_res.get("reason")
        elif td.get("reason"):
            # Pass through the concrete rule-engine / decision-pipeline reason
            # (e.g. "Confidence 58% below threshold 72%", "AI decision mode 'full'
            # — veto", "Marginal setup: conf=68, eq=65"). The specific gate that
            # fired is what the trader needs to see — substituting it with a
            # generic message hides actionable diagnostic context.
            blocker_reason = str(td.get("reason"))
        elif llm_verdict and getattr(llm_verdict, "action", None) == "NO_TRADE":
            blocker_reason = "AI Multi-Leg: Low conviction / Sidelined"

    # TFSS vs TIMEFRAME routing
    tfss = {
        "core_origin_verdict": td.get("core_verdict_family", "N/A"),
        "tfss_bias": td.get("normalized_tfss_bias", "N/A"),
        "action": td.get("action", "BLOCK") if trade_entered else "BLOCK",
        "execution_side": td.get("option_side", "N/A"),
        "trade_entered": trade_entered,
        "contract": f"{symbol} {td.get('strike')} {td.get('option_side')}" if td.get("strike") else None,
        "delta": td.get("delta"),
        "premium": td.get("premium"),
        "qty": actual_lots,
        "tranche_index": td.get("tranche_index"),
        "exit_reduce": "N/A",
        "existing_position": "N/A",
        "primary_reason": blocker_reason if not trade_entered else td.get("reason", "N/A"),
        "why": [],
        "blockers": [blocker_reason] if (blocker_reason and not is_timeframe) else [],
        "primary_trigger": "None",
        "also_eligible_triggers": td.get("also_eligible_triggers", [])
    }
    
    if timeframe_res and isinstance(timeframe_res, dict):
        tf_act = timeframe_res.get("action", "NO_SIGNAL")
        if tf_act in ("SKIPPED_TIMEFRAME_BOUNDARY", "SKIPPED_MARKET_CLOSED", "NO_SIGNAL"):
            tf_act_clean = "NO_SIGNAL"
        elif "BLOCKED" in str(tf_act):
            tf_act_clean = "BLOCK"
        elif tf_act == "EXECUTED":
            tf_act_clean = "ENTER"
        else:
            tf_act_clean = tf_act

        tf_trade = timeframe_res.get("trade") or {}
        tf_sig = timeframe_res.get("signal") or tf_trade.get("verdict_label") or timeframe_res.get("verdict_label") or "N/A"
        tf_dir = timeframe_res.get("direction") or tf_trade.get("side") or tf_sig
        tf_contract = timeframe_res.get("contract")
        if not tf_contract and tf_trade:
            stk = tf_trade.get("strike")
            ot = tf_trade.get("option_type")
            tf_contract = f"{symbol} {stk} {ot}" if stk else "N/A"

        timeframe = {
            "signal": tf_sig,
            "direction": tf_dir,
            "action": tf_act_clean,
            "setup": timeframe_res.get("setup_type", "TIMEFRAME"),
            "contract": tf_contract or "N/A",
            "primary_reason": timeframe_res.get("reason", "No active signal (3H breakout pending)"),
            "why": [],
            "blockers": timeframe_res.get("blockers") or ([timeframe_res.get("reason")] if tf_act_clean == "BLOCK" and timeframe_res.get("reason") else [])
        }
    elif is_timeframe:
        timeframe = {
            "signal": td.get("verdict_family", "N/A"),
            "direction": td.get("direction", "N/A"),
            "action": td.get("action", "BLOCK"),
            "setup": td.get("setup_type", "3H Breakout"),
            "contract": f"{symbol} {td.get('strike')} {td.get('option_side')}" if td.get("strike") else "N/A",
            "primary_reason": td.get("reason", "N/A"),
            "why": [],
            "blockers": [td.get("reason")] if td.get("status") == "BLOCKED" else []
        }
    else:
        timeframe = {
            "signal": "N/A",
            "direction": "N/A",
            "action": "NO_SIGNAL",
            "setup": "N/A",
            "contract": "N/A",
            "primary_reason": "No active signal (3H breakout pending)",
            "why": [],
            "blockers": []
        }
    
    if is_timeframe:
        tfss["action"] = "BLOCK"
        tfss["trade_entered"] = False
        tfss["contract"] = None
        
    ai_thesis = ""
    llm_thesis = getattr(llm_verdict, "thesis", "") if llm_verdict else ""
    if not llm_thesis and isinstance(paper_res, dict) and paper_res.get("thesis"):
        llm_thesis = paper_res.get("thesis")
    if llm_thesis:
        ai_thesis += llm_thesis
    else:
        insight = synthesize_market_insight(
            scan_context,
            verdict_label=(intel or {}).get("verdict_label"),
            bias=(intel or {}).get("bias") or scan_context.get("tfss_bias"),
            confidence=(intel or {}).get("confidence", 0),
            news_data=news_data,
            open_trade=open_trade,
        )
        if insight:
            ai_thesis += ("\n\n" if ai_thesis else "") + insight
    if not ai_thesis:
        ai_thesis = "No thesis generated."

    if not multileg_payload:
        strat_choice = "NO_TRADE"
        conf_val = None
        if llm_verdict:
            strat_choice = getattr(llm_verdict, "strategy_type", None) or getattr(llm_verdict, "strategy", None) or "NO_TRADE"
            conf_val = getattr(llm_verdict, "confidence", None)
        multileg_payload = {
            "action": "NONE",
            "decision_stage": "RISK_GATE" if blocker_reason else "LLM_STRUCTURE_SELECTION",
            "strategy_type": strat_choice,
            "reason": blocker_reason or "No valid edge / Sidelined",
            "confidence": conf_val or (intel or {}).get("confidence", 0),
            "thesis": getattr(llm_verdict, "thesis", "") if llm_verdict else "",
            "ai_model_name": getattr(llm_verdict, "model_name", None) if llm_verdict else None,
            "live_books": [],
            "closed_items": [],
        }

    if multileg_payload:
        ml_act = str(multileg_payload.get("action") or "").upper()
        has_live_books = bool(multileg_payload.get("live_books"))
        # ENTERED propagates trade_entered so the digest is emitted and the
        # 30-min dedup slot is taken. HOLD/MONITORED ride the dedup window —
        # we attach multileg for the digest builder but do NOT force a send,
        # otherwise every 5-min scan would re-emit a non-informative HOLDING
        # message and burn the dedup slot on no new information.
        tfss["multileg"] = multileg_payload
        tfss["contract"] = f"{symbol} {multileg_payload.get('strategy_type') or 'MULTILEG'}"
        if ml_act == "ENTERED":
            tfss["action"] = "ENTER"
            tfss["trade_entered"] = True
            header["trade_entered"] = True
        elif has_live_books or ml_act in ("HOLD", "MONITORED"):
            tfss["action"] = "HOLD"

    mcx_macro = None
    if any(m in symbol.upper() for m in ("NATURALGAS", "CRUDEOIL", "GOLD", "SILVER")):
        if "NATURALGAS" in symbol.upper():
            try:
                from src.engine.ng_macro_context import get_active_ng_macro_context
                mcx_macro = get_active_ng_macro_context()
            except Exception:
                pass

    return {
        "header": header,
        "tfss": tfss,
        "timeframe": timeframe,
        "multileg": multileg_payload,
        "quant_inputs": _build_quant_inputs(symbol, scan_context, intel, news_data),
        "positions": {},
        "global_risk": {},
        "options_insight": format_options_insight(scan_context, symbol),
        "ai_thesis": ai_thesis,
        "ai_model_name": ai_model_name,
        "exit_advice": exit_advice,
        "news_data": news_data,
        "mcx_macro": mcx_macro,
        "matrix_shadow": (intel or {}).get("matrix_shadow") or scan_context.get("matrix_shadow"),
    }


def _build_quant_inputs(symbol: str, scan_context: dict, intel: dict, news_data: dict | None) -> dict:
    """Quant engine readings the LLM consumed as input for its structure choice.

    These are analytical inputs only — they no longer represent a directional
    trade signal, since MULTILEG owns the trade decision.
    """
    ctx = scan_context or {}
    chart = ctx.get("chart_indicators") or {}
    if not any(str(k).lower() in {"1h", "3h", "1d"} for k in chart.keys()):
        target = str(symbol).upper().strip()
        for key, value in chart.items():
            if isinstance(value, dict) and str(key).upper().strip().startswith(target):
                chart = value
                break

    option_rows = ctx.get("option_rows") or []
    atm_strike = float(ctx.get("atm_strike") or 0.0)
    atm_iv = 0.0
    ivs: list[float] = []
    for row in option_rows:
        iv = float(row.get("iv") or 0.0)
        stk = float(row.get("strike") or 0.0)
        # Scrub unphysical or extreme outlier IVs (e.g. 1.0% or 300% model artifacts)
        if iv < 3.0 or iv > 250.0:
            continue
        # Focus on liquid strikes near ATM (+- 20%) to prevent wing noise
        if atm_strike > 0 and abs(stk - atm_strike) / atm_strike > 0.20:
            continue
        ivs.append(iv)
        if atm_strike and abs(stk - atm_strike) < 0.01 and atm_iv == 0.0:
            atm_iv = iv

    if atm_iv == 0.0 and atm_strike:
        for row in option_rows:
            stk = float(row.get("strike") or 0.0)
            if abs(stk - atm_strike) < 0.01:
                cand_iv = float(row.get("iv") or 0.0)
                if cand_iv > 0:
                    atm_iv = cand_iv
                    break

    return {
        "oi_verdict": (intel or {}).get("verdict_label"),
        "oi_confidence": (intel or {}).get("confidence", 0),
        "pcr": ctx.get("pcr"),
        "max_pain": ctx.get("max_pain"),
        "support": ctx.get("support"),
        "resistance": ctx.get("resistance"),
        "ce_oi_change": ctx.get("ce_oi_change"),
        "pe_oi_change": ctx.get("pe_oi_change"),
        "atm_iv": atm_iv,
        "iv_low": min(ivs) if ivs else 0.0,
        "iv_high": max(ivs) if ivs else 0.0,
        "regime": ctx.get("market_regime"),
        "chart_1h": ((chart.get("1h") or {}).get("sentiment") or "NEUTRAL"),
        "chart_3h": ((chart.get("3h") or {}).get("sentiment") or "NEUTRAL"),
        "news_direction": (news_data or {}).get("current_news_direction"),
        "news_count": (news_data or {}).get("count_24h"),
        "contributor_direction": (ctx.get("contributor_sentiment") or {}).get("direction"),
        "contributor_score": (ctx.get("contributor_sentiment") or {}).get("sentiment_score"),
        "net_points": (ctx.get("contributor_sentiment") or {}).get("net_move", {}).get("net_points"),
        "ng_regime": ctx.get("ng_regime"),
        "ng_dev_pct": ctx.get("ng_dev_pct"),
    }


def _process_prefetched_symbol(packet: dict, is_test: bool = False) -> None:
    symbol = packet["symbol"]
    fetched_at = packet["fetched_at"]
    oc_result = packet.get("option_chain_result")
    if not oc_result or not oc_result.ok or not packet.get("oc_data"):
        log.error("No data for %s — skipping", symbol)
        if not is_test:
            from config.symbol_classes import is_market_open
            if is_market_open(symbol):
                _report_scan_failure(packet, "FETCH_FAILED", "No usable option chain from any fetcher")
            else:
                packet["_scan_failed"] = True
                log.info("[pipeline] Market closed for %s — suppressing off-market fetcher failure alert", symbol)
        return

    oc_data = packet["oc_data"]
    chart_payload = packet.get("chart_result", {})
    if chart_payload.get("ok"):
        oc_data["chart_indicators"] = chart_payload.get("data") or {}
    else:
        oc_data["chart_indicators"] = {}

    news_payload = packet.get("news_result", {})
    news_data = None if news_payload.get("bypassed") else news_payload.get("data")

    prev_row = get_previous_underlying(symbol)
    prev_price = prev_row["price"] if prev_row else None
    underlying = oc_data.get("underlying_price")
    is_fallback = False
    if underlying is None:
        underlying = prev_price or 0.0
        oc_data["underlying_price"] = underlying
        is_fallback = True

    current_expiry_oc_data = oc_data
    current_expiry_str = current_expiry_oc_data.get("expiry")
    if current_expiry_oc_data.get("strikes") and current_expiry_str:
        for r in current_expiry_oc_data["strikes"]:
            r["expiry"] = current_expiry_str

    target_signal_oc_data = current_expiry_oc_data
    is_mcx = symbol.upper().strip().split()[0] in {"NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"}

    if is_mcx and current_expiry_str:
        try:
            exp_date = datetime.strptime(current_expiry_str, "%Y-%m-%d").date()
            today_date = datetime.now(IST).date()
            dte = (exp_date - today_date).days

            if dte == 0:  # Expiry day for MCX symbol
                log.info("[pipeline] %s | Expiry day (DTE=0) for MCX commodity. Using next expiry for new trades while preserving current expiry for open trades...", symbol)
                next_oc_data = None
                next_exp_future = packet.get("next_expiry_future")
                if next_exp_future:
                    try:
                        res = next_exp_future.result()
                        if res and getattr(res, "ok", False) and getattr(res, "data", None):
                            next_oc_data = res.data
                    except Exception as ex:
                        log.warning("[pipeline] %s | Failed retrieving next_expiry_future: %s", symbol, ex)

                if not next_oc_data:
                    all_exps = sorted(list(set(current_expiry_oc_data.get("all_expiries", []))))
                    future_exps = [e for e in all_exps if datetime.strptime(e, "%Y-%m-%d").date() > exp_date]
                    if future_exps:
                        next_exp = future_exps[0]
                        res = fetch_option_chain(symbol, expiry=next_exp)
                        if res:
                            next_oc_data = res

                if next_oc_data and next_oc_data.get("strikes"):
                    log.info("[pipeline] %s | Successfully set MCX expiry day signal target to next expiry %s (monitoring current expiry %s)",
                             symbol, next_oc_data.get("expiry"), current_expiry_str)
                    target_signal_oc_data = next_oc_data
                    target_signal_oc_data["is_expiry_swap"] = True
                    target_signal_oc_data["prev_expiry"] = current_expiry_str
                    target_signal_oc_data["prev_expiry_underlying"] = current_expiry_oc_data.get("underlying_price")
                    packet["oc_data"] = next_oc_data
                    oc_data = next_oc_data
                    if "chart_indicators" not in target_signal_oc_data:
                        target_signal_oc_data["chart_indicators"] = current_expiry_oc_data.get("chart_indicators") or {}
                    for r in target_signal_oc_data["strikes"]:
                        r["expiry"] = target_signal_oc_data.get("expiry")
        except Exception as e:
            log.warning("[pipeline] %s | MCX expiry day next option chain swap failed: %s", symbol, e)

    # ── Pre-Flight Market Data Legitimacy Gate ──
    from src.engine.data_validator import validate_market_data
    target_prev_price = prev_price
    if target_signal_oc_data.get("is_expiry_swap"):
        # Resolve baseline price specifically for the new expiry contract to prevent false spot jump rejection
        target_prev_price = get_previous_underlying_for_expiry(
            symbol, target_signal_oc_data.get("expiry"), fetched_at
        )

    legitimacy = validate_market_data(
        symbol=symbol,
        oc_data=target_signal_oc_data,
        chart_payload=chart_payload,
        prev_price=target_prev_price,
    )
    if not legitimacy.is_legitimate:
        log.warning(
            "[pipeline] %s | ⛔ DATA LEGITIMACY GATE REJECTED (score=%d/100, issues=%s) — aborting calculation/LLM to prevent false signals",
            symbol,
            legitimacy.score,
            legitimacy.issues,
        )
        try:
            save_scan_summary(
                symbol,
                {"underlying": legitimacy.underlying_price or prev_price or 0.0},
                [],  # no anomaly analysis was possible on rejected data
                {"verdict_label": "DATA_LEGITIMACY_FAILURE", "confidence": 0},
                "",
                fetched_at,
                is_fallback=True,
            )
        except Exception:
            log.exception(
                "[pipeline] %s | failed to record DATA_LEGITIMACY_FAILURE scan summary — dashboard will not show this rejection",
                symbol,
            )
        if not is_test:
            _report_scan_failure(packet, "DATA_REJECTED", f"Legitimacy score {legitimacy.score}: {str(legitimacy.issues)[:300]}")
        return

    # Use sanitized strikes from validator
    if legitimacy.cleaned_strikes:
        target_signal_oc_data["strikes"] = legitimacy.cleaned_strikes

    alerts, scan_context = detect_anomalies(
        target_signal_oc_data,
        fetched_at,
        chart_indicators=target_signal_oc_data.get("chart_indicators"),
        override_thresholds=get_symbol_thresholds(symbol),
    )
    scan_context["option_rows"] = list(target_signal_oc_data.get("strikes") or [])
    scan_context["source"] = target_signal_oc_data.get("source", "unknown")
    scan_context["oc_data"] = target_signal_oc_data
    scan_context["current_expiry"] = current_expiry_str
    scan_context["current_expiry_option_rows"] = list(current_expiry_oc_data.get("strikes") or [])
    scan_context["data_legitimacy"] = legitimacy.to_dict()
    scan_context["is_0dte_cutoff"] = getattr(legitimacy, "is_0dte_cutoff", False)

    # Expose already-scheduled next-expiry chain to multileg weekly income fallback
    # (reused below during snapshot accumulation so no duplicate fetch occurs).
    _nxt_fut = packet.get("next_expiry_future")
    if _nxt_fut is not None:
        try:
            _nxt_res = _nxt_fut.result()
            _nxt_oc = _nxt_res.data if (_nxt_res and getattr(_nxt_res, "ok", False)) else None
            if _nxt_oc and _nxt_oc.get("strikes"):
                packet["_next_expiry_oc"] = _nxt_oc
                scan_context["next_expiry"] = _nxt_oc.get("expiry")
                scan_context["next_expiry_option_rows"] = list(_nxt_oc.get("strikes") or [])
        except Exception as _nxt_err:
            log.debug("[pipeline] %s | next_expiry_future unavailable for weekly fallback: %s", symbol, _nxt_err)

    try:
        from src.engine.regime_detector import detect_market_regime
        detected_regime = detect_market_regime(symbol)
        scan_context["market_regime"] = detected_regime
        scan_context["regime"] = detected_regime
    except Exception:
        log.debug("%s: regime detection failed gracefully", symbol)

    if symbol in CPS_SYMBOLS and not is_test:
        from src.engine.conditional_premium_strangle import run_cycle

        cps_context = {
            **scan_context, "underlying_price": current_expiry_oc_data.get("underlying_price"),
            "oc_data": current_expiry_oc_data,
            "market_regime": "" if is_fallback else scan_context.get("market_regime"),
        }
        run_cycle(cps_context, packet.get("cps_chain_at") or fetched_at, symbol=symbol)
        if symbol not in WATCH_SYMBOLS:
            # CPS-only scans still supply history to the regime detector.
            intel = generate_intelligence_structured(symbol, alerts, scan_context=scan_context)
            save_scan_summary(symbol, scan_context, alerts, intel, "", fetched_at, is_fallback=is_fallback)
            return

    exp_str = scan_context.get("expiry") or current_expiry_str
    if exp_str:
        try:
            exp_dt = datetime.strptime(str(exp_str).strip(), "%Y-%m-%d").date()
            today_dt = datetime.now(IST).date()
            scan_context["dte"] = max(0, (exp_dt - today_dt).days)
        except Exception:
            pass

    # Inject NG parity + weather context for NATURALGAS scans
    if symbol.upper().startswith("NATURALGAS"):
        try:
            from src.engine.parity_engine import get_parity_state
            underlying_px = float(target_signal_oc_data.get("underlying_price") or scan_context.get("underlying_price") or 0.0)
            if underlying_px > 0:
                parity = get_parity_state(underlying_px)
                if parity:
                    scan_context["ng_regime"] = getattr(parity, "regime", "UNKNOWN")
                    scan_context["ng_fv"] = getattr(parity, "fair_value", 0.0)
                    scan_context["ng_dev_pct"] = getattr(parity, "dev_pct", 0.0)
                    scan_context["ng_mcx_src"] = getattr(parity, "mcx_src", "")
                    scan_context["ng_fx_src"] = getattr(parity, "fx_src", "")
                    scan_context["ng_nymex_src"] = getattr(parity, "nymex_src", "")
        except Exception:
            log.debug("%s: parity injection failed gracefully", symbol)

        try:
            from src.fetchers.weather_fetcher import get_weather_signal
            wsig = get_weather_signal()
            if wsig:
                scan_context["weather_signal"] = wsig
                scan_context["weather_direction"] = wsig.get("direction", "neutral")
                scan_context["weather_z"] = wsig.get("zscore", 0.0)
                scan_context["weather_gulf_storm"] = wsig.get("gulf_storm_active", False)
        except Exception:
            log.debug("%s: weather signal injection failed gracefully", symbol)

    # Inject index heavyweights sentiment for NIFTY / BANKNIFTY / SENSEX scans
    if symbol.upper() in ("NIFTY", "BANKNIFTY", "SENSEX"):
        try:
            from src.engine.index_weights import calculate_index_momentum
            ws = calculate_index_momentum(symbol)
            if ws:
                scan_context["index_weights_sentiment"] = ws
                scan_context["heavyweight_intel"] = ws
        except Exception as exc:
            log.debug("%s: index weights injection failed gracefully: %s", symbol, exc)

    # Inject contributor sentiment for NSE/BSE symbols (replacing news)
    if symbol.upper().strip().split()[0] in NSE_NEWS_BYPASS_SYMBOLS:
        cs = packet.get("contributor_sentiment")
        if not cs:
            try:
                from src.engine.index_contributors import calculate_contributor_sentiment
                cs = calculate_contributor_sentiment(symbol)
            except Exception as cs_err:
                log.debug("%s: contributor sentiment injection failed gracefully: %s", symbol, cs_err)
                cs = None
        if cs:
            scan_context["contributor_sentiment"] = cs

    # Inject previous trading day's close and day-over-day price change across all symbols (NSE/BSE & MCX)
    try:
        prev_close = oc_data.get("prev_close")
        if not prev_close or float(prev_close) <= 0:
            cs_obj = scan_context.get("contributor_sentiment") or {}
            prev_close = cs_obj.get("prev_close")
        if (not prev_close or float(prev_close) <= 0) and not scan_context.get("is_expiry_swap"):
            try:
                today_start_utc = (
                    (datetime.now(timezone.utc) + IST_OFFSET)
                    .replace(hour=0, minute=0, second=0, microsecond=0)
                    - IST_OFFSET
                ).isoformat()
                with get_conn(read_only=True) as conn:
                    row_prev_day = conn.execute(
                        "SELECT price FROM underlying_price WHERE symbol = ? AND fetched_at < ? ORDER BY fetched_at DESC LIMIT 1",
                        (symbol, today_start_utc),
                    ).fetchone()
                    if row_prev_day and row_prev_day["price"]:
                        prev_close = float(row_prev_day["price"])
            except Exception:
                pass
        if prev_close and float(prev_close) > 0 and underlying and float(underlying) > 0:
            pc_val = float(prev_close)
            day_pts = round(float(underlying) - pc_val, 2)
            day_pct = round((day_pts / pc_val) * 100.0, 2)
            scan_context["prev_close"] = round(pc_val, 2)
            scan_context["day_change_points"] = day_pts
            scan_context["day_change_pct"] = day_pct
    except Exception as dc_err:
        log.debug("%s: day change calculation skipped gracefully: %s", symbol, dc_err)

    try:
        update_scan_snapshot(symbol, scan_context)
    except Exception:
        log.debug("%s: scan snapshot caching failed gracefully", symbol)

    sev_order = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
    min_sev = sev_order.get(ANOMALY_MIN_SEVERITY, 1)
    alerts = [a for a in alerts if sev_order.get(a.get("severity", "LOW"), 2) <= min_sev]
    if len(alerts) > MAX_ANOMALIES_PER_SYMBOL:
        alerts = sorted(alerts, key=lambda a: sev_order.get(a.get("severity", "LOW"), 2))[:MAX_ANOMALIES_PER_SYMBOL]

    new_alerts = [a for a in alerts if not is_duplicate(a)]
    dedup_suppressed = max(0, len(alerts) - len(new_alerts))

    intel = generate_intelligence_structured(symbol, new_alerts, scan_context=scan_context)
    intel_text = intel.get("telegram_text", "") if intel else f"⚠️ Intelligence generation failed for {symbol}"

    if intel:
        try:
            analyzer = get_analyzer()
            ist_hour = (datetime.now(timezone.utc) + IST_OFFSET).hour
            intel["trade_dna"] = analyzer.get_trade_dna_match({
                "symbol": symbol,
                "verdict_label": intel.get("verdict_label"),
                "confidence": intel.get("confidence", 0),
                "ist_hour": ist_hour,
            })
        except Exception:
            log.debug("%s: Trade DNA lookup failed gracefully", symbol)

        try:
            from src.intelligence.ml_predictor import get_predictor

            # Extract real DTE, RSI_1H, and RSI_3H features
            dte = intel.get("days_to_expiry")
            if dte is None or dte < 0:
                exp_str = scan_context.get("expiry")
                if exp_str:
                    try:
                        exp_date = datetime.strptime(exp_str, "%Y-%m-%d").date()
                        today_date = (datetime.now(timezone.utc) + IST_OFFSET).date()
                        dte = max(0, (exp_date - today_date).days)
                    except Exception:
                        dte = None

            chart_indicators = scan_context.get("chart_indicators") or {}
            raw_rsi_1h = (chart_indicators.get("1h") or {}).get("rsi")
            rsi_1h = float(raw_rsi_1h) if raw_rsi_1h is not None else None

            raw_rsi_3h = (chart_indicators.get("3h") or {}).get("rsi")
            rsi_3h = float(raw_rsi_3h) if raw_rsi_3h is not None else None

            ml_prediction = get_predictor().predict({
                "symbol": symbol,
                "confidence": intel.get("confidence", 0),
                "verdict_label": intel.get("verdict_label"),
                "price_change_pct": scan_context.get("price_change_pct"),
                "pcr": scan_context.get("pcr"),
                "ce_oi_change": scan_context.get("ce_oi_change"),
                "pe_oi_change": scan_context.get("pe_oi_change"),
                "underlying": scan_context.get("underlying"),
                "support": scan_context.get("support"),
                "resistance": scan_context.get("resistance"),
                "max_pain": scan_context.get("max_pain"),
                "chart_conflict": intel.get("chart_conflict"),
                "days_to_expiry": dte,
                "rsi_1h": rsi_1h,
                "rsi_3h": rsi_3h,
                "regime": scan_context.get("market_regime"),
                "opened_at": scan_context.get("fetched_at"),
            })
            if ml_prediction:
                intel["ml_prediction"] = {
                    "success_probability": ml_prediction.success_probability,
                    "confidence_level": ml_prediction.confidence_level,
                    "top_factors": ml_prediction.top_factors,
                    "model_version": ml_prediction.model_version,
                    "training_samples": ml_prediction.training_samples,
                }
        except Exception:
            log.debug("%s: ML prediction failed gracefully", symbol)

    try:
        from src.models.scan_snapshot import create_scan_snapshot
        snapshot = create_scan_snapshot(
            symbol=symbol,
            underlying=float(scan_context.get("underlying", 0.0)),
            expiry=str(scan_context.get("expiry") or current_expiry_str or ""),
            option_rows=scan_context.get("option_rows", []),
            engine_verdict=str((intel or {}).get("verdict_label", "NEUTRAL")),
            engine_confidence=int((intel or {}).get("confidence", 0)),
            atm_strike=float(scan_context.get("atm_strike", 0.0)),
            data_legitimacy_score=int(legitimacy.score if hasattr(legitimacy, "score") else 100),
            intel=intel or {},
        )
        packet["snapshot_id"] = snapshot.snapshot_id
        scan_context["snapshot_id"] = snapshot.snapshot_id
        scan_context["_snapshot"] = snapshot
    except Exception:
        log.exception("%s: Failed to create scan snapshot", symbol)

    from config.runtime_config import load_runtime_config
    rconf = load_runtime_config()
    llm_async = rconf.get("llm_enrichment_async", False)
    llm_verdict = None
    open_trade = None
    _jev_proceed = True

    try:
        from src.models.schema import get_open_paper_trade
        open_trade = get_open_paper_trade(symbol)
        if open_trade:
            open_trade = dict(open_trade)
    except Exception:
        log.debug("%s: could not fetch open trade", symbol)

    deterministic_v1 = {
        "symbol": symbol,
        "intel": intel,
        "trade_decision": (intel or {}).get("trade_decision"),
        "engine_confidence": (intel or {}).get("confidence", 0),
        "news_used": False if news_payload.get("bypassed") else bool(news_data),
    }

    intel_text_base = intel_text
    exit_advice = None
    if not _DISABLE_LLM_ENV:
        if open_trade:
            try:
                from src.engine.llm_enrichment import get_exit_advice
                exit_advice = get_exit_advice(symbol, open_trade, scan_context, news_data=news_data)
                if exit_advice:
                    ea_action = getattr(exit_advice, "action", "")
                    ea_urgency = getattr(exit_advice, "urgency", "")
                    ea_reasoning = getattr(exit_advice, "reasoning", "")
                    intel_text += f"\n\n🚨 *AI EXIT ADVICE:* {ea_action} (Urgency: {ea_urgency})\n💡 *Reason:* {ea_reasoning}\n"
            except Exception:
                log.exception("%s: AI exit advice failed gracefully", symbol)
        elif intel:
            ai_mode = rconf.get("live_ai_decision_mode", "advisory")
            should_run_sync = (not llm_async) or (ai_mode == "full")
            try:
                from config.runtime_config import is_broker_trade_enabled
            except Exception:
                is_broker_trade_enabled = lambda: False
            if is_broker_trade_enabled():
                should_run_sync = True

            # ── Fast System-1 Pre-LLM Gate (Jev) ──────────────────────────
            # Pure cost & noise filter: skips heavy LLM calls on dead-market chop
            # without ever vetoing valid quantitative engine signals.
            _jev_proceed = True
            try:
                from src.engine.jev_gate import jev_fast_gate
                _jev_res = jev_fast_gate(symbol, scan_context, intel, news_data)
                _jev_proceed = _jev_res.proceed
                if not _jev_proceed:
                    log.info(
                        "[pipeline] %s: Jev System-1 gate reported low conviction (%.2f) — skipping heavy LLM enrichment",
                        symbol, _jev_res.conviction,
                    )
            except Exception as _jev_err:
                log.debug("[pipeline] %s: Jev fast gate error: %s — proceeding with LLM", symbol, _jev_err)
                _jev_proceed = True

            # ── Deterministic Engine System-1 Gate ────────────────────────
            # Skip heavy single-leg LLM enrichment on un-tradeable noise / low conviction chop
            _engine_verdict = str((intel or {}).get("verdict_label") or "").strip()
            _engine_conf = int((intel or {}).get("confidence") or 0)
            _is_low_conviction = _engine_verdict == "Low Conviction" or _engine_conf < 50

            if not should_run_sync:
                intel_text += "\n💡 *Thesis:* ⏳ Pending async analysis...\n"
            elif not _jev_proceed:
                intel_text += f"\n💡 *Thesis:* Low conviction ({_engine_verdict or 'Flat'}) — LLM skipped\n"
            elif _is_low_conviction:
                log.info(
                    "%s: Quant engine reports %s (%d%%) — skipping heavy single-leg LLM enrichment",
                    symbol, _engine_verdict or "Low Conviction", _engine_conf,
                )
            else:
                try:
                    from src.engine.llm_enrichment import get_llm_verdict
                    llm_verdict = get_llm_verdict(symbol, intel, scan_context, alerts=new_alerts, news_data=news_data, open_trade=None)
                    if llm_verdict:
                        intel_text += f"\n\n💡 *Thesis:* {getattr(llm_verdict, 'thesis', '')}\n"
                        try:
                            from src.engine.trade_decision import make_trade_decision
                            refreshed_td = make_trade_decision(symbol, intel, scan_context, ai_verdict=llm_verdict)
                            if refreshed_td and isinstance(intel, dict):
                                intel["trade_decision"] = refreshed_td
                                scan_context["trade_decision"] = refreshed_td
                                deterministic_v1["trade_decision"] = refreshed_td
                        except Exception as td_err:
                            log.debug("%s: could not refresh trade_decision with llm_verdict: %s", symbol, td_err)
                except Exception:
                    log.exception("%s: AI enrichment failed gracefully", symbol)


    # Phase 1: Decision Matrix shadow evaluation hook
    matrix_shadow = None
    try:
        from config.decision_matrix_loader import get_matrix_mode
        if get_matrix_mode() != "off":
            from src.engine.decision_matrix import evaluate_matrix_decision
            matrix_shadow = evaluate_matrix_decision(symbol, intel, scan_context)
            if isinstance(intel, dict):
                intel["matrix_shadow"] = matrix_shadow
            if isinstance(scan_context, dict):
                scan_context["matrix_shadow"] = matrix_shadow
    except Exception as m_err:
        log.debug("%s: decision matrix shadow evaluation failed gracefully: %s", symbol, m_err)

    import uuid
    scan_digest_id = str(uuid.uuid4())[:8]

    # Pre-fetch multi-leg verdict for MULTILEG strategy symbols to avoid
    # single-leg/multi-leg schema mismatch and ensure the LLM verdict
    # is available when the runner executes.
    multileg_verdict = None
    # Multi-leg evaluates both directional and neutral structures (Iron Condors/Strangles);
    # do not block multi-leg on directional Jev System-1 chop gate.
    if not is_test:
        try:
            from src.engine.strategy_registry import active_strategies_for
            if "MULTILEG" in active_strategies_for(symbol):
                from src.engine.llm_enrichment import get_multileg_verdict
                multileg_verdict = get_multileg_verdict(
                    symbol=symbol,
                    intel=intel,
                    scan_context=scan_context,
                    alerts=new_alerts,
                    news_data=news_data,
                    open_books=None,  # will be fetched inside if needed
                )
                if multileg_verdict and isinstance(intel, dict):
                    intel["multileg_verdict"] = multileg_verdict
        except Exception:
            log.exception("%s: Multi-leg pre-fetch failed gracefully", symbol)

    with serialized_commit_gate.section(f"commit:{symbol}"):
        timeframe_res = None
        if not is_test:
            try:
                from src.engine.paper_trading import monitor_paper_trades
                monitor_paper_trades(symbol, scan_context)

                from src.engine.strategy_registry import (
                    active_strategies_for,
                    get_runner,
                    is_strategy_enabled_for_paper,
                    is_strategy_enabled_for_live,
                    get_strategy_execution_mode,
                )
                try:
                    from src.engine.direct_kite_book_exit import monitor_books

                    monitor_books(symbol, scan_context, intel)
                except Exception:
                    log.warning("%s: Direct Kite book monitor failed", symbol, exc_info=True)
                active_strategies = active_strategies_for(symbol)
                try:
                    from config.runtime_config import is_broker_trade_enabled
                except Exception:
                    is_broker_trade_enabled = lambda: False
                _live_entries_blocked = False
                if is_broker_trade_enabled() and any(is_strategy_enabled_for_live(s, symbol) for s in active_strategies):
                    from config.runtime_config import is_expectancy_gate_enforced
                    if not is_expectancy_gate_enforced():
                        log.warning("%s: positive expectancy gate bypassed (enforce_expectancy_gate=False)", symbol)
                    else:
                        _edge_ok = True
                        _edge_reason = ""
                        try:
                            from src.engine.replay_backtester import verify_positive_expectancy
                            _res = verify_positive_expectancy(symbol)
                            if _res.get("passed") is not True:
                                _edge_ok = False
                                _edge_reason = _res.get("reason") or "Positive expectancy not verified"
                        except Exception as _exc:
                            _edge_ok = False
                            _edge_reason = f"Edge validation error: {_exc}"
                        if not _edge_ok:
                            # Block NEW live entries only — paper runners and exit monitoring
                            # of already-open books must keep running.
                            log.error("%s: blocking new live entries — %s", symbol, _edge_reason)
                            _live_entries_blocked = True
                for sid in active_strategies:
                    runner = get_runner(sid)
                    if runner is None:
                        continue
                    # Pass multi-leg verdict for MULTILEG; single-leg for others
                    ai_verdict_for_runner = multileg_verdict if sid == "MULTILEG" else llm_verdict

                    strat_paper_on = is_strategy_enabled_for_paper(sid, symbol)
                    strat_live_on = is_strategy_enabled_for_live(sid, symbol)

                    # Paper execution: run full runner if paper is enabled, else monitor exits only
                    if strat_paper_on:
                        res = runner(symbol, scan_context, scan_digest_id, intel, ai_verdict=ai_verdict_for_runner)
                    else:
                        log.info("%s: %s paper entries disabled (execution_mode=%s)", symbol, sid, get_strategy_execution_mode(sid, symbol))
                        if sid in ("MULTILEG", "TFSS"):
                            try:
                                res = runner(symbol, scan_context, scan_digest_id, intel, ai_verdict=None, exit_check=True)
                            except Exception:
                                res = None
                        else:
                            res = None

                    if sid == "TIMEFRAME":
                        timeframe_res = res
                    else:
                        if isinstance(intel, dict) and res:
                            intel["paper_res"] = res

                    # Live/shadow trading: run when real broker is enabled OR live shadow mode is active
                    live_or_shadow_enabled = False
                    try:
                        from config.runtime_config import is_broker_trade_enabled, load_runtime_config
                        cfg = load_runtime_config()
                        if not bool(cfg.get("live_broker_disabled", False)):
                            live_or_shadow_enabled = is_broker_trade_enabled() or bool(cfg.get("live_shadow_mode", False))
                    except Exception:
                        live_or_shadow_enabled = False

                    if live_or_shadow_enabled and not strat_live_on:
                        # Live disabled for this strategy: only monitor exits on already-open live books
                        log.info("%s: %s live entries disabled (execution_mode=%s)", symbol, sid, get_strategy_execution_mode(sid, symbol))
                        if sid in ("CORE", "NG_MOMENTUM", "NG_PARITY", "NG_EVENT", "TIMEFRAME"):
                            if sid == "TIMEFRAME":
                                from src.models.schema import get_open_live_timeframe_trades
                                has_open_live = bool(get_open_live_timeframe_trades(symbol))
                            else:
                                from src.models.schema import get_open_live_trade
                                has_open_live = bool(get_open_live_trade(symbol))
                            if has_open_live:
                                exit_intel = dict(intel) if isinstance(intel, dict) else {}
                                exit_intel["is_exit_poll"] = True
                                exit_intel["trade_decision"] = {"status": "BLOCKED", "reason": "STRATEGY_EXIT_ONLY"}
                                if sid == "TIMEFRAME":
                                    from src.engine.live_trading import run_live_timeframe_strategy
                                    run_live_timeframe_strategy(symbol, scan_context, scan_digest_id, exit_intel, ai_verdict=None)
                                else:
                                    from src.engine.live_trading import run_live_trading
                                    run_live_trading(symbol, scan_context, scan_digest_id, exit_intel, ai_verdict=None)
                        if sid == "MULTILEG":
                            try:
                                from src.engine.multileg_live_trading import run_multileg_live_strategy
                                run_multileg_live_strategy(symbol, scan_context, scan_digest_id, intel, ai_verdict=None, exit_check=True)
                            except Exception:
                                log.exception("%s: live/shadow multileg exit monitoring failed", symbol)
                        elif sid == "TFSS":
                            try:
                                from src.engine.tfss_execution import run_live_tfss_strategy
                                run_live_tfss_strategy(symbol, scan_context, scan_digest_id, intel, ai_verdict=None, exit_check=True)
                            except Exception:
                                log.exception("%s: live/shadow TFSS exit monitoring failed", symbol)
                        continue

                    if live_or_shadow_enabled and sid == "MULTILEG" and (
                        ai_verdict_for_runner is None or _live_entries_blocked
                    ):
                        # No verdict / edge gate: never skip exit monitoring of open live books.
                        try:
                            from src.engine.multileg_live_trading import run_multileg_live_strategy
                            run_multileg_live_strategy(symbol, scan_context, scan_digest_id, intel, ai_verdict=None, exit_check=True)
                        except Exception:
                            log.exception("%s: live/shadow multileg exit monitoring failed", symbol)
                    elif live_or_shadow_enabled and sid == "TFSS" and _live_entries_blocked:
                        try:
                            from src.engine.tfss_execution import run_live_tfss_strategy
                            run_live_tfss_strategy(symbol, scan_context, scan_digest_id, intel, ai_verdict=None, exit_check=True)
                        except Exception:
                            log.exception("%s: live/shadow TFSS exit monitoring failed", symbol)
                    elif live_or_shadow_enabled and (_live_entries_blocked or (sid not in ("TIMEFRAME", "TFSS") and ai_verdict_for_runner is None)):
                        # Keep exit monitoring alive for already-open single-leg live/shadow trades even when entries are blocked.
                        if sid in ("CORE", "NG_MOMENTUM", "NG_PARITY", "NG_EVENT", "TIMEFRAME"):
                            try:
                                if sid == "TIMEFRAME":
                                    from src.models.schema import get_open_live_timeframe_trades
                                    has_open_live = bool(get_open_live_timeframe_trades(symbol))
                                else:
                                    from src.models.schema import get_open_live_trade
                                    has_open_live = bool(get_open_live_trade(symbol))
                                if has_open_live:
                                    exit_only_intel = dict(intel) if isinstance(intel, dict) else {}
                                    exit_only_intel["is_exit_poll"] = True
                                    exit_only_intel["trade_decision"] = {"status": "BLOCKED", "reason": "EXIT_CHECK_ONLY"}
                                    if sid == "TIMEFRAME":
                                        from src.engine.live_trading import run_live_timeframe_strategy
                                        run_live_timeframe_strategy(symbol, scan_context, scan_digest_id, exit_only_intel, ai_verdict=None)
                                    else:
                                        from src.engine.live_trading import run_live_trading
                                        run_live_trading(symbol, scan_context, scan_digest_id, exit_only_intel, ai_verdict=None)
                            except Exception:
                                log.exception("%s: exit-only live monitoring failed for %s", symbol, sid)
                        log.debug("%s: skipping %s live/shadow entry (verdict unavailable or edge gate)", symbol, sid)
                    elif live_or_shadow_enabled:
                        # A12 FIX: Obey specialized strategy gates and synchronization from the paper runner.
                        # Never skip exit monitoring on open live books even when new entries are skipped.
                        if strat_paper_on and isinstance(res, dict):
                            act = str(res.get("action") or "").upper()
                            if act.startswith("BLOCKED") or act == "CONFLICT":
                                log.info("%s: skipping %s live/shadow entry — paper runner was %s (%s)", symbol, sid, act, res.get("reason"))
                                if sid == "MULTILEG":
                                    try:
                                        from src.engine.multileg_live_trading import run_multileg_live_strategy
                                        run_multileg_live_strategy(symbol, scan_context, scan_digest_id, intel, ai_verdict=None, exit_check=True)
                                    except Exception:
                                        log.exception("%s: live/shadow multileg exit monitoring failed", symbol)
                                elif sid == "TFSS":
                                    try:
                                        from src.engine.tfss_execution import run_live_tfss_strategy
                                        run_live_tfss_strategy(symbol, scan_context, scan_digest_id, intel, ai_verdict=None, exit_check=True)
                                    except Exception:
                                        log.exception("%s: live/shadow TFSS exit monitoring failed", symbol)
                                continue
                            if sid == "MULTILEG" and act in ("HOLD", "HOLDING"):
                                from src.engine.multileg_live_trading import _open_live_books
                                open_live = _open_live_books(symbol)
                                if not open_live and (res.get("live_books") or []):
                                    log.info("%s: paper holding active book(s) while live has 0 books — allowing live runner to evaluate exits/entries independently", symbol)
                        if sid in ("CORE", "NG_MOMENTUM", "NG_PARITY", "NG_EVENT"):
                            live_intel = intel
                            if sid == "NG_EVENT":
                                from src.models.schema import get_open_live_trade
                                if get_open_live_trade(symbol):
                                    from src.engine.live_trading import run_live_trading
                                    exit_intel = dict(intel) if isinstance(intel, dict) else {}
                                    exit_intel["is_exit_poll"] = True
                                    exit_intel["trade_decision"] = {"status": "BLOCKED", "reason": "NG_EVENT_EXIT_ONLY"}
                                    run_live_trading(symbol, scan_context, scan_digest_id, exit_intel, ai_verdict=None)
                                continue
                            if sid == "NG_PARITY":
                                from src.engine.ng_parity_strategy import evaluate_ng_parity_signal
                                parity_sig = res if (isinstance(res, dict) and res.get("action")) else evaluate_ng_parity_signal(symbol, scan_context)
                                p_act = str((parity_sig or {}).get("action") or "").upper()
                                if p_act not in ("EXECUTED", "ENTER"):
                                    log.info(
                                        "%s: skipping NG_PARITY live/shadow entry — parity signal=%s (%s)",
                                        symbol,
                                        p_act or "NONE",
                                        (parity_sig or {}).get("reason"),
                                    )
                                    try:
                                        from src.models.schema import get_open_live_trade
                                        if get_open_live_trade(symbol):
                                            from src.engine.live_trading import run_live_trading
                                            exit_only_intel = dict(intel) if isinstance(intel, dict) else {}
                                            exit_only_intel["is_exit_poll"] = True
                                            exit_only_intel["trade_decision"] = {"status": "BLOCKED", "reason": "NG_PARITY_HOLD_EXIT_ONLY"}
                                            run_live_trading(symbol, scan_context, scan_digest_id, exit_only_intel, ai_verdict=None)
                                    except Exception:
                                        log.exception("%s: exit-only live monitoring failed for NG_PARITY", symbol)
                                    continue
                                live_intel = dict(intel) if isinstance(intel, dict) else {}
                                live_intel["ng_parity_signal"] = parity_sig
                            try:
                                from src.engine.live_trading import run_live_trading
                                run_live_trading(symbol, scan_context, scan_digest_id, live_intel, ai_verdict=llm_verdict)
                            except Exception as le:
                                log.exception("%s: live/shadow trading execution failed for %s", symbol, sid)
                        elif sid == "TIMEFRAME":
                            try:
                                from src.engine.live_trading import run_live_timeframe_strategy
                                run_live_timeframe_strategy(symbol, scan_context, scan_digest_id, intel, ai_verdict=llm_verdict)
                            except Exception as le:
                                log.exception("%s: live/shadow timeframe strategy execution failed", symbol)
                        elif sid == "TFSS":
                            try:
                                from src.engine.tfss_execution import run_live_tfss_strategy
                                tfss_live_res = run_live_tfss_strategy(symbol, scan_context, scan_digest_id, intel, ai_verdict=llm_verdict)
                                if isinstance(intel, dict) and tfss_live_res:
                                    intel["live_res"] = tfss_live_res
                            except Exception as le:
                                log.exception("%s: live/shadow TFSS strategy execution failed", symbol)
                        elif sid == "MULTILEG":
                            try:
                                from src.engine.multileg_live_trading import run_multileg_live_strategy
                                ml_live_res = run_multileg_live_strategy(symbol, scan_context, scan_digest_id, intel, ai_verdict=ai_verdict_for_runner)
                                if isinstance(intel, dict) and ml_live_res:
                                    prev_act = str((intel.get("live_res") or {}).get("action") or "").upper()
                                    if prev_act not in ("ENTERED_LIVE", "ENTERED_SHADOW", "ENTERED", "OPENED", "EXECUTED", "ENTERED_TFSS_LIVE"):
                                        intel["live_res"] = ml_live_res
                            except Exception as le:
                                log.exception("%s: live/shadow multileg strategy execution failed", symbol)
                if "TIMEFRAME" not in active_strategies:
                    try:
                        from config.runtime_config import is_broker_trade_enabled, load_runtime_config
                        from src.models.schema import get_open_live_timeframe_trades

                        _tf_cfg = load_runtime_config()
                        _tf_live_on = not bool(_tf_cfg.get("live_broker_disabled", False)) and (
                            is_broker_trade_enabled() or bool(_tf_cfg.get("live_shadow_mode", False))
                        )
                        if _tf_live_on and get_open_live_timeframe_trades(symbol):
                            _tf_exit_intel = dict(intel) if isinstance(intel, dict) else {}
                            _tf_exit_intel["is_exit_poll"] = True
                            _tf_exit_intel["trade_decision"] = {"status": "BLOCKED", "reason": "TIMEFRAME_EXIT_ONLY"}
                            from src.engine.live_trading import run_live_timeframe_strategy
                            run_live_timeframe_strategy(symbol, scan_context, scan_digest_id, _tf_exit_intel, ai_verdict=None)
                    except Exception:
                        log.exception("%s: exit-only live monitoring failed for disabled TIMEFRAME strategy", symbol)
            except Exception:
                position_sync_dirty_state.mark_dirty("broker_action_failed")
                kite_health_cache.invalidate("session_ok")
                log.exception("%s: serialized strategy execution failed", symbol)

        structured_payload = _build_structured_payload(
            symbol, fetched_at, scan_context, intel, llm_verdict,
            news_data=news_data, open_trade=open_trade, exit_advice=exit_advice,
            digest_id=scan_digest_id, timeframe_res=timeframe_res,
        )

        digest_details: dict[str, str] = {}
        from config.symbol_classes import get_symbol_class
        if get_symbol_class(symbol) == "MCX_COMMODITY":
            mcx_multileg = structured_payload["multileg"]
            live_result = (intel or {}).get("live_res") or {}
            mcx_multileg["live_res"] = live_result
            if str(live_result.get("action") or "").upper() in ("ENTERED_LIVE", "ENTERED_SHADOW"):
                structured_payload["header"]["trade_entered"] = True
            if mcx_multileg.get("live_books") or live_result:
                try:
                    from src.models.schema import get_open_books_for_symbol
                    mcx_multileg["live_books"] = get_open_books_for_symbol(symbol)
                except Exception:
                    log.warning("%s: MCX digest could not refresh the open books", symbol, exc_info=True)
        digest_id, digest_msg = build_digest(
            symbol=symbol,
            alerts=new_alerts,
            fetched_at=fetched_at,
            scan_context=scan_context,
            intelligence_text=intel_text,
            paper_trade_status=None,
            live_trade_status=None,
            llm_verdict=llm_verdict,
            exit_advice=exit_advice,
            structured_payload=structured_payload,
            digest_id=scan_digest_id,
            details=digest_details,
        )

        if intel:
            scan_context["trade_decision"] = intel.get("trade_decision")
            scan_context["engine_confidence"] = intel.get("confidence", 0)
            scan_context["deterministic_v1"] = deterministic_v1

        if not is_test:
            try:
                save_scan_summary(
                    symbol,
                    scan_context,
                    new_alerts,
                    intel,
                    digest_id,
                    fetched_at,
                    is_fallback=is_fallback,
                    llm_verdict=llm_verdict,
                )
            except Exception:
                log.exception("%s: scan summary save failed", symbol)

        from config.symbol_classes import is_market_open
        from config.settings import ENABLE_ZERO_SIGNAL_TELEGRAM
        market_is_active = is_market_open(symbol)
        trade_entered = bool((structured_payload or {}).get("header", {}).get("trade_entered"))

        # Check for open multileg books as well as single-leg trades
        has_open_multileg = False
        try:
            from src.models.schema import get_open_books_for_symbol
            has_open_multileg = bool(get_open_books_for_symbol(symbol))
        except Exception:
            pass

        should_send = bool(new_alerts) or (bool(digest_details) and trade_entered)
        _has_exit_event = False
        if digest_details:
            from src.alerts.mcx_digest import mcx_exit_events
            _has_exit_event = bool(mcx_exit_events(structured_payload))
            should_send = should_send or _has_exit_event
        _tg_scan_mode = str(load_runtime_config().get("telegram_scan_alert_mode") or "all_scans").lower().strip()
        if _tg_scan_mode == "trades_only":
            should_send = bool(trade_entered or _has_exit_event)
            if not should_send:
                log.debug("[pipeline] %s: telegram_scan_alert_mode=trades_only — suppressing scan digest (no trade placed)", symbol)
        elif not should_send:
            if not market_is_active:
                log.info("[pipeline] Market closed for %s — suppressing off-market zero-signal digest send", symbol)
                should_send = False
            elif not trade_entered and not open_trade and not has_open_multileg and not exit_advice and not ENABLE_ZERO_SIGNAL_TELEGRAM:
                log.debug("[pipeline] %s: trade not entered & zero alerts & no open books — suppressing routine zero-signal Telegram send", symbol)
                should_send = False
            else:
                diag = (scan_context or {}).get("diagnostics", {})
                max_oi = float(diag.get("max_oi_delta_pct") or 0)
                conf = (intel or {}).get("confidence", 0)
                # Low conviction / neutral scans (<50% conf) without entries or open positions
                # should strictly adhere to the 30-min dedup cooldown rather than firing on tiny 1% delta ticks
                if conf < 50 and not trade_entered and not open_trade and not has_open_multileg:
                    should_send = should_send_zero_signal(symbol)
                elif dedup_suppressed > 0:
                    should_send = should_send_zero_signal(symbol)
                elif max_oi >= 1.0:
                    should_send = True
                else:
                    should_send = should_send_zero_signal(symbol)

        telegram_message_id = None
        _async_llm_pending = False

        if is_test:
            send_text(f"⚠️ **TEST MODE** ⚠️\n\n{digest_msg}")
            sent_digest = False
        else:
            if should_send:
                if digest_details:
                    sent_digest = send_digest_with_details(digest_msg, digest_details)
                elif llm_async and not _DISABLE_LLM_ENV and intel and not open_trade and _jev_proceed:
                    telegram_message_id = send_text_and_return_id(digest_msg)
                    sent_digest = telegram_message_id is not None
                    if sent_digest:
                        _async_llm_pending = True
                else:
                    sent_digest = send_text(digest_msg)
            else:
                sent_digest = False

        enrichment: Future | None = None
        if _async_llm_pending and telegram_message_id is not None:
            # BUG-M11 FIX: Use functools.partial for positional parameter submission
            import functools
            enrichment = pipeline_io_executor.submit(
                functools.partial(
                    _async_llm_enrich_and_edit,
                    symbol, intel, scan_context, new_alerts, news_data,
                    fetched_at, digest_id, telegram_message_id,
                    dedup_suppressed, intel_text_base,
                )
            )

        if not is_test:
            if new_alerts:
                for alert in new_alerts:
                    alert_id = insert_alert(alert)
                    record_alert(alert)
                    if sent_digest:
                        mark_telegram_sent(alert_id)

            pct_chg = None
            price_for_pct = prev_price
            if oc_data.get("is_expiry_swap"):
                price_for_pct = get_previous_underlying_for_expiry(
                    symbol, oc_data.get("expiry"), fetched_at
                )
            if underlying is not None and price_for_pct and price_for_pct != 0:
                pct_chg = round((underlying - price_for_pct) / abs(price_for_pct) * 100, 4)
            insert_underlying_price(symbol, underlying, pct_chg, fetched_at)

            rows = [{
                "fetched_at": fetched_at,
                "symbol": symbol,
                "expiry": oc_data["expiry"],
                "strike": row["strike"],
                "option_type": row["option_type"],
                "ltp": row.get("ltp"),
                "ltp_change_pct": row.get("ltp_change_pct"),
                "oi": row.get("oi"),
                "oi_change_pct": row.get("oi_change_pct"),
                "oi_change": row.get("oi_change"),
                "volume": row.get("volume"),
                "iv": row.get("iv"),
                "bid": row.get("bid"),
                "ask": row.get("ask"),
                "delta": row.get("delta"),
                "underlying_price": underlying,
                "fetcher_source": oc_data.get("source", "unknown"),
            } for row in oc_data["strikes"]]
            insert_snapshots(rows)

            # Insert next expiry snapshots if pre-fetched (DTE < 2 days)
            next_exp_future = packet.get("next_expiry_future")
            if next_exp_future:
                try:
                    next_oc = packet.get("_next_expiry_oc")
                    if next_oc is None:
                        next_oc_res = next_exp_future.result()
                        next_oc = next_oc_res.data if (next_oc_res and next_oc_res.ok) else None
                    if next_oc and next_oc.get("strikes"):
                        next_rows = [{
                            "fetched_at": fetched_at,
                            "symbol": symbol,
                            "expiry": next_oc["expiry"],
                            "strike": r["strike"],
                            "option_type": r["option_type"],
                            "ltp": r.get("ltp"),
                            "ltp_change_pct": r.get("ltp_change_pct"),
                            "oi": r.get("oi"),
                            "oi_change_pct": r.get("oi_change_pct"),
                            "oi_change": r.get("oi_change"),
                            "volume": r.get("volume"),
                            "iv": r.get("iv"),
                            "bid": r.get("bid"),
                            "ask": r.get("ask"),
                            "delta": r.get("delta"),
                            "underlying_price": underlying,
                            "fetcher_source": next_oc.get("source", "unknown"),
                        } for r in next_oc["strikes"]]
                        insert_snapshots(next_rows)
                        log.info("[pipeline] %s | Accumulated next expiry (%s) option chain snapshots (%d rows)",
                                 symbol, next_oc["expiry"], len(next_rows))
                except Exception as e:
                    log.warning("[pipeline] %s | Failed to retrieve/store next expiry option chain: %s", symbol, e)


        
        if is_test:
            return
        try:
            duration = max(1, int((time.time() - packet.get("start_time", time.time())) * 1000))
            context = {**scan_context, "fetched_at": fetched_at, "is_fallback": is_fallback,
                       "_sentinel_timestamp": datetime.now(IST).isoformat()}
            _schedule_sentinel(
                enrichment, symbol=symbol, scan_duration_ms=duration,
                opt_rows=context.get("option_rows") or [],
                underlying_price=target_signal_oc_data.get("underlying_price") or 0.0,
                expiry=target_signal_oc_data.get("expiry") or "",
                source=target_signal_oc_data.get("source") or "unknown",
                llm_verdict=llm_verdict, intel=intel, scan_context=context, is_test=False,
                warnings=context.get("warnings") or packet.get("_scan_warnings") or [],
                errors=context.get("errors") or packet.get("_scan_errors") or [],
                fetcher_errors=context.get("fetcher_errors") or [],
            )
        except Exception:
            log.warning("%s: Scan Sentinel submission failed", symbol, exc_info=True)
