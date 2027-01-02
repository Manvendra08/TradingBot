"""
Scheduler loop — runs pipeline on runtime-configured interval.
Per-symbol market-hours guard: NSE 09:15–15:30 (equity) / 15:40 (F&O), MCX 09:00–23:30.
Force-scan (--now flag) always bypasses the guard.

Phase 2: Weekly ML training job added (Sunday 2 AM IST fallback).
Event-driven triggers (20+ trades, edge health < 60) are wired in pipeline.py.
"""
import logging
import multiprocessing
import socket
import subprocess
import sys
import time
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path

# Set default socket timeout to prevent indefinite socket hangs across network requests
try:
    socket.setdefaulttimeout(60.0)
except Exception:
    pass

import pytz

from config.runtime_config import (
    get_scan_frequency_mcx,
    get_scan_frequency_minutes,
    get_scan_frequency_nse,
    load_runtime_config,
)
from config.settings import FETCH_INTERVAL_MINUTES, WATCH_SYMBOLS
from config.symbol_classes import get_symbol_class, is_market_open, market_window, MARKET_WINDOWS
from src.engine.pipeline import run_pipeline
from src.models.schema import has_recent_scan_summary

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
SCRAPE_RUNNER = ROOT / "tools" / "scrape_dhan_naturalgas.py"

IST = pytz.timezone("Asia/Kolkata")


def _run_kite_premarket_tasks(run_date: str, scheduled_time: str) -> None:
    from src.alerts.telegram_dispatcher import send_text
    from src.engine.live_trading import get_kite_client
    from src.fetchers.kite_fetcher import get_kite_data_client
    from src.models.schema import get_broker_config
    from src.services.zerodha_auth import is_token_valid
    from src.stockfut.jobs import get_last_morning_refresh_status

    def report(kite_status: str, catalog_status: str) -> None:
        stockfut = get_last_morning_refresh_status()
        stockfut_status = "Pending or not configured"
        if stockfut.get("date") == run_date:
            stockfut_status = (
                f"{stockfut.get('banned', 0)} banned, {stockfut.get('mwpl', 0)} MWPL, "
                f"{stockfut.get('events', 0)} events"
                if stockfut.get("ok") else "Refresh failed. See scheduler logs."
            )
        log.info("[scheduler] Pre-market Kite: %s Catalogs: %s", kite_status, catalog_status)
        try:
            send_text(
                f"🌅 *Pre-Market Status* | {run_date} {scheduled_time} IST\n\n"
                f"• *Zerodha Kite Login* — {kite_status}\n"
                f"• *Kite Instrument Catalogs* — {catalog_status}\n"
                f"• *StockFut Refresh (08:45)* — {stockfut_status}"
            )
        except Exception:
            log.exception("[scheduler] Failed to queue pre-market status")

    broker_config = get_broker_config()
    if not broker_config or not broker_config.get("api_key"):
        report("API key missing. Open Broker Console → Change Credentials.", "Waiting for Kite setup")
        return

    # 1. Trigger headless Kite TOTP auto-login when user_id is configured
    kite_login_msg = None
    if broker_config.get("user_id"):
        log.info("[scheduler] Pre-market: triggering headless Kite auto-login (%s IST)", scheduled_time)
        try:
            from src.services.zerodha_auto_login import auto_login_kite

            result = auto_login_kite(force=True)
            if result.get("success"):
                kite_login_msg = result.get("message", "OK")
                log.info("[scheduler] Kite auto-login: %s", kite_login_msg)
            else:
                log.warning("[scheduler] Kite auto-login failed: %s", result.get("message", "unknown error"))
        except Exception as exc:
            log.error("[scheduler] Kite auto-login exception: %s", exc)

    reminded = False
    while True:
        try:
            if is_token_valid() and get_kite_client():
                data_client = get_kite_data_client()
                counts = {segment: len(data_client.get_instruments(segment, force_refresh=True))
                          for segment in ("MCX", "NFO", "BFO")}
                catalog_status = ", ".join(f"{segment} {count}" for segment, count in counts.items())
                status_label = f"OK ({kite_login_msg})" if kite_login_msg else "Session verified"
                report(status_label, f"Instruments available (live or cached): {catalog_status}")
                return
        except Exception:
            log.exception("[scheduler] Pre-market Kite readiness check failed")

        if not reminded:
            status = ("Session could not be verified. Check the Broker Console."
                      if is_token_valid() else "Login required. Open Broker Console → Login Kite.")
            report(status, "Waiting for a verified Kite session")
            reminded = True

        now = datetime.now(IST)
        if now.date().isoformat() != run_date or now.time() >= dt_time(9, 15):
            return
        time.sleep(60)

# ── Expiry-Day Auto-Exit tuning ────────────────────────────────────────────
# The sweep fires at (class close − _EXPIRY_EXIT_TRIGGER_LEAD_MIN) and stays
# eligible for catch-up attempts up to _EXPIRY_EXIT_GRACE_MIN minutes after
# close, so a blocked main loop (LLM-heavy scans, market-close pipelines) or a
# mid-window process restart can never silently miss the square-off.
_EXPIRY_EXIT_TRIGGER_LEAD_MIN = 1
_EXPIRY_EXIT_GRACE_MIN = 10

# Friday weekend-risk square-off (NSE/BSE 15:35 IST, MCX 23:25 IST).
# Fires at (close − _FRIDAY_EXIT_LEAD_MIN) and retries until
# (close + _FRIDAY_EXIT_GRACE_MIN); the date tracker is stamped only on
# success. Mirrors the expiry-exit watchdog pattern.
_FRIDAY_EXIT_LEAD_MIN = 5
_FRIDAY_EXIT_GRACE_MIN = 4

def _is_limited_loss_option_position(position: dict, legs: list[dict] | None = None) -> bool:
    """Return whether a position is structurally safe to carry over Friday."""
    from src.engine.exit_evaluator import is_fully_hedged_limited_loss
    return is_fully_hedged_limited_loss(position, legs=legs)

MAX_CATCHUP_INTERVALS = 3
_ACTIVE_TASKS: dict[str, multiprocessing.Process] = {}
_ACTIVE_TASKS_LOCK = threading.Lock()
_scheduler_restart_requested = False
_scheduler_restart_lock = threading.Lock()
_stockfut_scheduler = None


def request_scheduler_restart() -> None:
    """Request a graceful restart of the scheduler loop."""
    global _scheduler_restart_requested
    with _scheduler_restart_lock:
        _scheduler_restart_requested = True


def is_scheduler_restart_requested() -> bool:
    """Check whether a scheduler restart was requested without clearing the flag."""
    global _scheduler_restart_requested
    with _scheduler_restart_lock:
        return _scheduler_restart_requested


def consume_scheduler_restart_request() -> bool:
    """Check and atomically consume (clear) the scheduler restart request flag."""
    global _scheduler_restart_requested
    with _scheduler_restart_lock:
        requested = _scheduler_restart_requested
        _scheduler_restart_requested = False
        return requested


def reset_scheduler_restart_request() -> None:
    """Explicitly reset the scheduler restart flag."""
    global _scheduler_restart_requested
    with _scheduler_restart_lock:
        _scheduler_restart_requested = False

def touch_heartbeat(detail: str = "running") -> None:
    """Touch the heartbeat file and update scheduler health state."""
    try:
        import tempfile
        from pathlib import Path as _P
        _hb = _P(tempfile.gettempdir()) / "nsebot.heartbeat"
        _hb.write_text(str(int(time.time())))
        from src.models.schema import stamp_health
        stamp_health("scheduler_loop", "OK", detail)
    except Exception:
        pass


def run_with_timeout(func, timeout: int = 600, *args, **kwargs) -> bool:
    """Run a function in a worker process with timeout watchdog while keeping heartbeat fresh.
    Prevents overlapping execution of hung tasks and kills the worker process on timeout.
    Falls back to a daemon thread when the target cannot be pickled.
    """
    func_name = getattr(func, "__name__", "task")
    with _ACTIVE_TASKS_LOCK:
        existing_p = _ACTIVE_TASKS.get(func_name)
        if existing_p and existing_p.is_alive():
            log.warning(
                "Watchdog: task '%s' already has an active worker — skipping overlapping execution",
                func_name,
            )
            return False

        # Check whether `func` can be pickled before spawning a process.
        # Windows `spawn` cannot pickle local functions/methods, so we fall
        # back to a daemon thread in that case to avoid child-process spawn
        # errors and resource-handle leaks during tests.
        use_process = True
        # Avoid fork() deadlocks in multithreaded Linux processes (inherited
        # urllib3/logging/sqlite locks cause 20s TimeoutErrors in child fetchers).
        if (
            threading.active_count() > 1
            and multiprocessing.get_start_method(allow_none=True) in (None, "fork")
        ):
            use_process = False
        if use_process:
            try:
                import pickle
                pickle.dumps(func)
            except Exception:
                use_process = False

        if use_process:
            p = multiprocessing.Process(
                target=func,
                args=args,
                kwargs=kwargs,
                name=f"watchdog-{func_name}",
            )
        else:
            p = threading.Thread(
                target=func,
                args=args,
                kwargs=kwargs,
                daemon=True,
            )
        _ACTIVE_TASKS[func_name] = p
        p.start()

    start_ts = time.monotonic()
    deadline = start_ts + timeout
    while p.is_alive():
        p.join(timeout=max(0.0, min(10.0, deadline - time.monotonic())))
        elapsed = int(time.monotonic() - start_ts)
        touch_heartbeat(f"executing {func_name} ({elapsed}s)")
        if p.is_alive() and time.monotonic() >= deadline:
            log.error(
                "Watchdog: function '%s' timed out after %ds and is hung — terminating %s %s",
                func_name,
                timeout,
                "process" if use_process else "thread",
                p.pid if use_process else p.ident,
            )
            if use_process:
                try:
                    p.terminate()
                    p.join(timeout=5)
                    if p.is_alive():
                        log.warning("Watchdog: process %s did not exit after terminate — forcing kill", p.pid)
                        p.kill()
                        p.join(timeout=5)
                except Exception as exc:
                    log.error("Watchdog: failed to terminate process %s: %s", p.pid, exc)
            # Note: threads cannot be forcefully killed on Windows; we rely on the
            # overlapping-execution guard above to avoid stacking hung threads.
            try:
                from src.models.schema import stamp_health
                stamp_health("scheduler_watchdog", "ERROR", f"Task '{func_name}' timed out after {timeout}s")
            except Exception:
                pass
            with _ACTIVE_TASKS_LOCK:
                if _ACTIVE_TASKS.get(func_name) is p:
                    if p.is_alive():
                        log.warning(
                            "Watchdog: keeping timed-out '%s' (%s %s) registered until it terminates to prevent overlap",
                            func_name,
                            "process" if use_process else "thread",
                            p.pid if use_process else p.ident,
                        )
                    else:
                        _ACTIVE_TASKS.pop(func_name, None)
            return False

    with _ACTIVE_TASKS_LOCK:
        if _ACTIVE_TASKS.get(func_name) is p:
            _ACTIVE_TASKS.pop(func_name, None)
    try:
        from src.models.schema import stamp_health
        stamp_health("scheduler_watchdog", "OK", f"Task '{func_name}' completed normally")
    except Exception:
        pass
    return True


def _get_scan_window_times(class_key: str, now_ist: datetime) -> tuple[datetime, datetime, str, str]:
    """Return (scan_open_time, scan_close_time, open_t_str, close_t_str) for class_key.
    NSE and BSE scan window: 09:15 AM IST to 15:30 IST (equity); NSE F&O extended to 15:40 IST.
    MCX scan window: 09:00 AM IST to 23:30 IST.
    """
    open_t_str, close_t_str, _ = MARKET_WINDOWS.get(class_key, ("09:15", "15:30", [0, 1, 2, 3, 4]))
    if class_key in ("NSE_INDEX", "BSE_INDEX", "NFO"):
        from src.engine.time_guards import get_nse_fno_close_time
        ch, cm = get_nse_fno_close_time(now_ist, is_expiring_index=False)
        close_t_str = f"{ch:02d}:{cm:02d}"
    open_h, open_m = map(int, open_t_str.split(":"))
    close_h, close_m = map(int, close_t_str.split(":"))

    scan_open_time = now_ist.replace(hour=open_h, minute=open_m, second=0, microsecond=0)
    scan_close_time = now_ist.replace(hour=close_h, minute=close_m, second=0, microsecond=0)
    return scan_open_time, scan_close_time, open_t_str, close_t_str
  # max missed intervals to backfill per tick


def _get_required_strikes(symbol: str) -> set[float]:
    """Get strikes from open paper and live trades for a symbol."""
    from src.models.schema import get_conn

    required = set()
    try:
        with get_conn() as conn:
            # Paper trades
            paper_trades = conn.execute(
                "SELECT strike FROM paper_trades WHERE symbol=? AND status='OPEN'",
                (symbol,),
            ).fetchall()
            for row in paper_trades:
                try:
                    if row["strike"] is not None:
                        required.add(float(row["strike"]))
                except (ValueError, TypeError):
                    pass
            # Live trades
            live_trades = conn.execute(
                "SELECT strike FROM live_trades WHERE symbol=? AND status='OPEN'",
                (symbol,),
            ).fetchall()
            for row in live_trades:
                try:
                    if row["strike"] is not None:
                        required.add(float(row["strike"]))
                except (ValueError, TypeError):
                    pass
            # Multi-leg trades
            ml_trades = conn.execute(
                """
                SELECT mll.strike 
                FROM multi_leg_legs mll
                JOIN multi_leg_trades mlt ON mll.trade_id = mlt.id
                WHERE mlt.symbol=? AND mlt.status='OPEN' AND mll.status='OPEN'
                """,
                (symbol,),
            ).fetchall()
            for row in ml_trades:
                try:
                    if row["strike"] is not None:
                        required.add(float(row["strike"]))
                except (ValueError, TypeError):
                    pass
    except Exception as e:
        log.warning("Error fetching required strikes for %s: %s", symbol, e)
    return required


def exit_all_positions_friday(market_class: str) -> bool:
    """Exit all open paper and live trades for symbols matching the given market class.

    Returns True only when every attempted close succeeded (or there was
    nothing to exit); any symbol-level failure returns False so callers using
    success-only tracking can retry within the sweep grace window.
    """
    from datetime import datetime, timezone

    from config.runtime_config import load_runtime_config
    from config.settings import WATCH_SYMBOLS
    from src.engine.direct_kite_book_exit import monitor_books
    from src.engine.direct_kite_books import BOOK_GROUP_PREFIX
    from src.engine.live_trading import _exit_open_live_trade, get_kite_client
    from src.engine.trade_plan import get_option_premium
    from src.fetchers.router import fetch_option_chain
    from src.models.schema import close_paper_trade, get_conn

    log.info(
        "[Friday Exit] Weekend Risk auto-exit triggered for class: %s", market_class
    )
    config = load_runtime_config()
    shadow_mode = config.get("live_shadow_mode", True)  # BUG-C12 FIX: Default to True (shadow) for safety.
    # Previously defaulted to False, which would execute LIVE broker exits when
    # shadow_mode config key was missing — a dangerous silent default that could
    # trigger real broker orders on a fresh/unconfigured deployment.
    kite = get_kite_client()
    now_iso = datetime.now(timezone.utc).isoformat()

    # Determine symbols matching class
    symbols = [s for s in WATCH_SYMBOLS if get_symbol_class(s) == market_class]
    failed_closes = 0

    for symbol in symbols:
        # BUG-H08 FIX: Check if market is actually open before attempting exit.
        # On holidays or when market is closed, fetching option chain data may
        # fail or return stale prices, leading to incorrect exit premiums.
        if not _is_open_for(symbol):
            log.info(
                "[Friday Exit] Market closed for %s — skipping exit (no valid prices available)",
                symbol,
            )
            continue

        try:
            if not monitor_books(symbol, {}, {}):
                failed_closes += 1
            # 1. Fetch open paper trades
            with get_conn() as conn:
                open_paper = conn.execute(
                    "SELECT * FROM paper_trades WHERE symbol=? AND status='OPEN'",
                    (symbol,),
                ).fetchall()

            # 2. Fetch open live trades
            with get_conn() as conn:
                open_live = conn.execute(
                    "SELECT * FROM live_trades WHERE symbol=? AND status='OPEN'",
                    (symbol,),
                ).fetchall()

            # 3. Fetch open multi-leg books (PAPER, SHADOW, LIVE)
            with get_conn(read_only=True) as conn:
                open_books = [
                    dict(r) for r in conn.execute(
                        "SELECT * FROM multi_leg_trades WHERE symbol=? AND status='OPEN'",
                        (symbol,),
                    ).fetchall()
                ]

            if not open_paper and not open_live and not open_books:
                continue

            log.info(
                "[Friday Exit] Found open trades for %s. Fetching latest CMP data to square off...",
                symbol,
            )
            # Fetch options chain to get latest premiums
            # Include strikes from open trades to ensure we get their premiums
            required_strikes = _get_required_strikes(symbol)
            oc_data = fetch_option_chain(symbol, required_strikes=required_strikes)
            if not oc_data or not oc_data.get("underlying_price"):
                log.warning(
                    "[Friday Exit] Could not fetch latest prices for %s. Skipping Friday exit.",
                    symbol,
                )
                failed_closes += 1
                continue

            underlying = oc_data["underlying_price"]
            option_rows = oc_data.get("strikes") or []

            # Exit Paper Trades
            for row in open_paper:
                trade = dict(row)
                if _is_limited_loss_option_position(trade):
                    log.info(
                        "[Friday Exit] Retaining limited-loss paper option #%d for %s",
                        trade["id"],
                        symbol,
                    )
                    continue
                exit_premium = None
                if trade.get("option_type") == "FUT":
                    exit_premium = underlying
                else:
                    exit_premium = get_option_premium(
                        symbol,
                        trade.get("expiry"),
                        trade.get("strike"),
                        trade.get("option_type"),
                        option_rows,
                    )

                # Fallback to intrinsic value if premium is missing / zero
                if exit_premium is None or exit_premium <= 0:
                    strike = float(trade.get("strike") or 0.0)
                    if trade.get("option_type") == "CE":
                        exit_premium = max(0.0, underlying - strike)
                    else:
                        exit_premium = max(0.0, strike - underlying)

                close_paper_trade(
                    trade["id"],
                    now_iso,
                    underlying,
                    exit_premium,
                    "CLOSED_WEEKEND",
                    "Friday auto-exit to avoid weekend risk",
                )
                log.info(
                    "[Friday Exit] Successfully closed paper trade #%d for %s at premium %.2f",
                    trade["id"],
                    symbol,
                    exit_premium,
                )

            # Exit Live Trades
            for row in open_live:
                trade = dict(row)
                if str(trade.get("leg_group_id") or "").startswith(BOOK_GROUP_PREFIX):
                    continue
                if _is_limited_loss_option_position(trade):
                    log.info(
                        "[Friday Exit] Retaining limited-loss live option #%d for %s",
                        trade["id"],
                        symbol,
                    )
                    continue
                exit_premium = None
                if trade.get("option_type") == "FUT":
                    exit_premium = underlying
                else:
                    exit_premium = get_option_premium(
                        symbol,
                        trade.get("expiry"),
                        trade.get("strike"),
                        trade.get("option_type"),
                        option_rows,
                    )

                # Fallback to intrinsic value
                if exit_premium is None or exit_premium <= 0:
                    strike = float(trade.get("strike") or 0.0)
                    if trade.get("option_type") == "CE":
                        exit_premium = max(0.0, underlying - strike)
                    else:
                        exit_premium = max(0.0, strike - underlying)

                try:
                    _exit_open_live_trade(
                        kite=kite,
                        symbol=symbol,
                        trade=trade,
                        underlying=underlying,
                        exit_premium=exit_premium,
                        status="CLOSED_WEEKEND",
                        reason="Friday auto-exit to avoid weekend risk",
                        shadow_mode=shadow_mode,
                        now_iso=now_iso,
                    )
                    log.info(
                        "[Friday Exit] Successfully closed live trade #%d for %s",
                        trade["id"],
                        symbol,
                    )
                    from src.alerts.telegram_dispatcher import send_text

                    prefix = "[SHADOW]" if shadow_mode else "🚨 [LIVE]"
                    send_text(
                        f"{prefix} **Friday Auto-Exit** | Closed `{symbol}` `{trade.get('option_type')}` position at underlying `{underlying}` to avoid weekend risk."
                    )
                except Exception as live_exc:
                    failed_closes += 1
                    log.error(
                        "[Friday Exit] Failed to close live trade #%d for %s: %s",
                        trade["id"],
                        symbol,
                        live_exc,
                    )

            # Exit Open Multi-Leg Books (PAPER, SHADOW, LIVE)
            for book in open_books:
                mode = str(book.get("trade_mode") or "PAPER").upper()
                book_reason = "Friday auto-exit to avoid weekend risk"
                with get_conn(read_only=True) as conn:
                    legs = [
                        dict(r) for r in conn.execute(
                            "SELECT * FROM multi_leg_legs WHERE trade_id=? AND status='OPEN'",
                            (book["id"],),
                        ).fetchall()
                    ]
                if _is_limited_loss_option_position(book, legs=legs):
                    log.info(
                        "[Friday Exit] Retaining fully-hedged limited-loss %s book %s for %s",
                        mode,
                        book.get("book_id"),
                        symbol,
                    )
                    continue
                try:
                    if mode == "PAPER":
                        from config.settings import LOT_SIZES
                        from src.models.schema import close_book

                        base_sym = symbol.upper().split()[0] if symbol else ""
                        lot_size = int(LOT_SIZES.get(symbol, LOT_SIZES.get(base_sym, 1)) or 1)
                        leg_exits = []
                        computed_paper_pnl = 0.0
                        for leg in legs:
                            ep = get_option_premium(
                                symbol, book.get("expiry"), leg.get("strike"), leg.get("option_type"), option_rows
                            )
                            if ep is None:
                                ep = leg.get("current_premium")
                            if ep is None or float(ep) < 0:
                                stk = float(leg.get("strike") or 0.0)
                                ep = max(0.0, underlying - stk) if leg.get("option_type") == "CE" else max(0.0, stk - underlying)
                            ep_val = float(ep)
                            leg_exits.append({"id": leg["id"], "exit_premium": ep_val})
                            entry_p = float(leg.get("entry_premium") or 0.0)
                            l_lots = int(leg.get("lots") or 1)
                            l_side = str(leg.get("side") or "SELL").upper()
                            pts = (entry_p - ep_val) if l_side == "SELL" else (ep_val - entry_p)
                            computed_paper_pnl += pts * lot_size * l_lots

                        close_book(
                            book["book_id"],
                            now_iso,
                            "CLOSED_WEEKEND",
                            book_reason,
                            total_pnl=round(computed_paper_pnl, 2),
                            exit_underlying=underlying,
                            leg_exits=leg_exits,
                        )
                        closed = True
                    else:
                        from src.engine.multileg_live_trading import _close_live_book

                        closed = _close_live_book(
                            symbol=symbol,
                            book_id=book["book_id"],
                            legs=legs,
                            closed_at=now_iso,
                            status="CLOSED_WEEKEND",
                            reason=book_reason,
                            total_pnl=float(book.get("total_pnl") or 0.0),
                            exit_underlying=underlying,
                        )
                except Exception as book_exc:
                    log.error(
                        "[Friday Exit] Failed to close multileg book %s for %s: %s",
                        book.get("book_id"),
                        symbol,
                        book_exc,
                    )
                    closed = False

                from src.alerts.telegram_dispatcher import send_text

                if closed:
                    log.info("[Friday Exit] Closed %s multileg book %s for %s", mode, book.get("book_id"), symbol)
                    send_text(
                        f"📅 **Friday Auto-Exit** | Closed {mode} multileg `{symbol}` `{book.get('structure')}` book `{book.get('book_id')}` at underlying `{underlying}` to avoid weekend risk."
                    )
                else:
                    failed_closes += 1
                    send_text(
                        f"🚨 **Friday Auto-Exit FAILED** | {mode} multileg `{symbol}` book `{book.get('book_id')}` is still OPEN — square off manually."
                    )

        except Exception as sym_exc:
            failed_closes += 1
            log.error(
                "[Friday Exit] Error executing Friday exit for %s: %s", symbol, sym_exc
            )

    return failed_closes == 0


def exit_expiry_day_positions(market_class: str) -> bool:
    """
    Exit open paper and live trades for current expiry positions 1 minute before market closing time.
    Only closes positions whose contract expiry date matches today's date in IST.

    Runs within the market window plus the post-close catch-up grace
    (_EXPIRY_EXIT_GRACE_MIN). During that post-close grace only paper trades are
    squared off (at the last valid premium or intrinsic value); live broker
    orders are skipped because the exchange session is over.

    Returns True when the sweep completed (nothing to close, or every expiring
    trade was closed), False when a symbol was skipped or a close failed — the
    caller may retry until the grace window ends.
    """
    from datetime import datetime, timezone

    from config.runtime_config import load_runtime_config
    from config.settings import WATCH_SYMBOLS
    from src.engine.direct_kite_book_exit import monitor_books
    from src.engine.direct_kite_books import BOOK_GROUP_PREFIX
    from src.engine.live_trading import _exit_open_live_trade, get_kite_client
    from src.engine.trade_plan import get_option_premium
    from src.fetchers.router import fetch_option_chain
    from src.models.schema import close_paper_trade, get_conn

    now_ist = datetime.now(IST)
    today_ist_str = now_ist.strftime("%Y-%m-%d")
    completed = True

    log.info(
        "[Expiry Exit] Expiry day 1-min auto-exit triggered for class: %s (date: %s)",
        market_class,
        today_ist_str,
    )
    config = load_runtime_config()
    shadow_mode = config.get("live_shadow_mode", True)  # BUG-C12 FIX: Default to True (shadow) for safety
    kite = get_kite_client()
    now_iso = datetime.now(timezone.utc).isoformat()

    # Determine symbols matching class
    symbols = [s for s in WATCH_SYMBOLS if get_symbol_class(s) == market_class]

    for symbol in symbols:
        strict_open = _is_open_for(symbol)
        in_catchup_grace = _is_open_for(symbol, grace_minutes=_EXPIRY_EXIT_GRACE_MIN)
        if not in_catchup_grace:
            log.info(
                "[Expiry Exit] Market closed beyond grace for %s — skipping exit (no valid prices available)",
                symbol,
            )
            completed = False
            continue

        try:
            if strict_open and not monitor_books(symbol, {}, {}):
                completed = False
            # 1. Fetch open paper trades
            with get_conn() as conn:
                open_paper = conn.execute(
                    "SELECT * FROM paper_trades WHERE symbol=? AND status='OPEN'",
                    (symbol,),
                ).fetchall()

            # 2. Fetch open live trades
            with get_conn() as conn:
                open_live = conn.execute(
                    "SELECT * FROM live_trades WHERE symbol=? AND status='OPEN'",
                    (symbol,),
                ).fetchall()

            # Strictly filter for current expiry positions matching TODAY's date
            expiring_paper = [
                row for row in open_paper
                if str(dict(row).get("expiry") or "")[:10] == today_ist_str
            ]
            expiring_live = [
                row for row in open_live
                if str(dict(row).get("expiry") or "")[:10] == today_ist_str
            ]

            # 3. Multileg books (PAPER/LIVE/SHADOW) expiring today — runners refuse to run
            # after close, so without this they would stay OPEN past expiry.
            from src.engine.trade_plan import _normalize_expiry_date

            with get_conn(read_only=True) as conn:
                open_books = [
                    dict(r) for r in conn.execute(
                        "SELECT * FROM multi_leg_trades WHERE symbol=? AND status='OPEN'",
                        (symbol,),
                    ).fetchall()
                ]
            expiring_books = [
                b for b in open_books
                if _normalize_expiry_date(b.get("expiry")) == today_ist_str
            ]

            if not expiring_paper and not expiring_live and not expiring_books:
                continue

            log.info(
                "[Expiry Exit] Found %d paper and %d live expiring trades for %s (expiry: %s). Fetching CMP...",
                len(expiring_paper),
                len(expiring_live),
                symbol,
                today_ist_str,
            )

            required_strikes = _get_required_strikes(symbol)
            oc_data = fetch_option_chain(symbol, required_strikes=required_strikes)
            if not oc_data or not oc_data.get("underlying_price"):
                log.warning(
                    "[Expiry Exit] Could not fetch latest prices for %s. Skipping expiry exit.",
                    symbol,
                )
                completed = False
                continue

            underlying = oc_data["underlying_price"]
            option_rows = oc_data.get("strikes") or []

            # Exit Expiring Paper Trades
            for row in expiring_paper:
                trade = dict(row)
                exit_premium = None
                if trade.get("option_type") == "FUT":
                    exit_premium = underlying
                else:
                    exit_premium = get_option_premium(
                        symbol,
                        trade.get("expiry"),
                        trade.get("strike"),
                        trade.get("option_type"),
                        option_rows,
                    )

                # Fallback to intrinsic value if premium is missing / zero
                if exit_premium is None or exit_premium <= 0:
                    strike = float(trade.get("strike") or 0.0)
                    if trade.get("option_type") == "CE":
                        exit_premium = max(0.0, underlying - strike)
                    else:
                        exit_premium = max(0.0, strike - underlying)

                close_paper_trade(
                    trade["id"],
                    now_iso,
                    underlying,
                    exit_premium,
                    "CLOSED_EXPIRY",
                    f"Expiry day auto-exit 1 min before market close (expiry: {today_ist_str})",
                )
                log.info(
                    "[Expiry Exit] Successfully closed paper trade #%d for %s (expiry: %s) at premium %.2f",
                    trade["id"],
                    symbol,
                    today_ist_str,
                    exit_premium,
                )
                from src.alerts.telegram_dispatcher import send_text

                send_text(
                    f"⌛ **Expiry Auto-Exit** | Closed paper `{symbol}` `{trade.get('option_type')}` `{trade.get('strike')}` (Expiry: `{today_ist_str}`) 1 min before market close at premium `{exit_premium:.2f}`."
                )

            # Exit Expiring Live Trades
            for row in expiring_live:
                trade = dict(row)
                if str(trade.get("leg_group_id") or "").startswith(BOOK_GROUP_PREFIX):
                    continue
                if not strict_open and not shadow_mode:
                    log.warning(
                        "[Expiry Exit] Live trade #%d for %s skipped — exchange session closed "
                        "(post-close catch-up) and live mode is on; broker settlement/reconciliation "
                        "will handle it.",
                        trade["id"],
                        symbol,
                    )
                    continue
                exit_premium = None
                if trade.get("option_type") == "FUT":
                    exit_premium = underlying
                else:
                    exit_premium = get_option_premium(
                        symbol,
                        trade.get("expiry"),
                        trade.get("strike"),
                        trade.get("option_type"),
                        option_rows,
                    )

                # Fallback to intrinsic value
                if exit_premium is None or exit_premium <= 0:
                    strike = float(trade.get("strike") or 0.0)
                    if trade.get("option_type") == "CE":
                        exit_premium = max(0.0, underlying - strike)
                    else:
                        exit_premium = max(0.0, strike - underlying)

                try:
                    _exit_open_live_trade(
                        kite=kite,
                        symbol=symbol,
                        trade=trade,
                        underlying=underlying,
                        exit_premium=exit_premium,
                        status="CLOSED_EXPIRY",
                        reason=f"Expiry day auto-exit 1 min before market close (expiry: {today_ist_str})",
                        shadow_mode=shadow_mode,
                        now_iso=now_iso,
                    )
                    log.info(
                        "[Expiry Exit] Successfully closed live trade #%d for %s (expiry: %s)",
                        trade["id"],
                        symbol,
                        today_ist_str,
                    )
                    from src.alerts.telegram_dispatcher import send_text

                    prefix = "[SHADOW]" if shadow_mode else "🚨 [LIVE]"
                    send_text(
                        f"{prefix} **Expiry Auto-Exit** | Closed live `{symbol}` `{trade.get('option_type')}` `{trade.get('strike')}` (Expiry: `{today_ist_str}`) 1 min before market close at underlying `{underlying}`."
                    )
                except Exception as live_exc:
                    completed = False
                    log.error(
                        "[Expiry Exit] Failed to close live trade #%d for %s: %s",
                        trade["id"],
                        symbol,
                        live_exc,
                    )

            # Exit Expiring Multileg Books
            for book in expiring_books:
                mode = str(book.get("trade_mode") or "PAPER").upper()
                book_reason = f"Expiry-day square-off (expiry: {today_ist_str})"
                with get_conn(read_only=True) as conn:
                    legs = [
                        dict(r) for r in conn.execute(
                            "SELECT * FROM multi_leg_legs WHERE trade_id=? AND status='OPEN'",
                            (book["id"],),
                        ).fetchall()
                    ]
                try:
                    if mode == "PAPER":
                        from config.settings import LOT_SIZES
                        from src.models.schema import close_book

                        base_sym = symbol.upper().split()[0] if symbol else ""
                        lot_size = int(LOT_SIZES.get(symbol, LOT_SIZES.get(base_sym, 1)) or 1)
                        leg_exits = []
                        computed_paper_pnl = 0.0
                        for leg in legs:
                            ep = get_option_premium(
                                symbol, book.get("expiry"), leg.get("strike"), leg.get("option_type"), option_rows
                            )
                            if ep is None:
                                ep = leg.get("current_premium")
                            if ep is None or float(ep) < 0:
                                stk = float(leg.get("strike") or 0.0)
                                ep = max(0.0, underlying - stk) if leg.get("option_type") == "CE" else max(0.0, stk - underlying)
                            ep_val = float(ep)
                            leg_exits.append({"id": leg["id"], "exit_premium": ep_val})
                            entry_p = float(leg.get("entry_premium") or 0.0)
                            l_lots = int(leg.get("lots") or 1)
                            l_side = str(leg.get("side") or "SELL").upper()
                            pts = (entry_p - ep_val) if l_side == "SELL" else (ep_val - entry_p)
                            computed_paper_pnl += pts * lot_size * l_lots
                        close_book(
                            book["book_id"], now_iso, "CLOSED_EXPIRY", book_reason,
                            total_pnl=round(computed_paper_pnl, 2),
                            exit_underlying=underlying, leg_exits=leg_exits,
                        )
                        closed = True
                    elif not strict_open and mode == "LIVE":
                        log.warning(
                            "[Expiry Exit] Live multileg book %s for %s skipped — exchange session closed",
                            book.get("book_id"), symbol,
                        )
                        closed = False
                    else:
                        from src.engine.multileg_live_trading import _close_live_book

                        closed = _close_live_book(
                            symbol=symbol,
                            book_id=book["book_id"],
                            legs=legs,
                            closed_at=now_iso,
                            status="CLOSED_EXPIRY",
                            reason=book_reason,
                            total_pnl=float(book.get("total_pnl") or 0.0),
                            exit_underlying=underlying,
                        )
                except Exception as book_exc:
                    log.error("[Expiry Exit] Failed to close multileg book %s for %s: %s", book.get("book_id"), symbol, book_exc)
                    closed = False

                from src.alerts.telegram_dispatcher import send_text

                if closed:
                    log.info("[Expiry Exit] Closed %s multileg book %s for %s", mode, book.get("book_id"), symbol)
                    send_text(
                        f"⌛ **Expiry Auto-Exit** | Closed {mode} multileg `{symbol}` `{book.get('structure')}` book `{book.get('book_id')}` (Expiry: `{today_ist_str}`)."
                    )
                else:
                    completed = False
                    send_text(
                        f"🚨 **Expiry Auto-Exit FAILED** | {mode} multileg `{symbol}` book `{book.get('book_id')}` expiring today is still OPEN — square off manually."
                    )

        except Exception as sym_exc:
            completed = False
            log.error(
                "[Expiry Exit] Error executing expiry exit for %s: %s", symbol, sym_exc
            )

    if not completed:
        log.warning(
            "[Expiry Exit] %s: expiry sweep incomplete — caller will retry within the grace window.",
            market_class,
        )
    return completed


def _is_open_for(symbol: str, grace_minutes: int = 0) -> bool:
    """Check if the market is currently open for the given symbol (used for scheduling guards).

    When *grace_minutes* > 0, the window is additionally treated as "open" for
    that many minutes after the configured class close. Used only by the
    expiry-day sweep so a delayed/blocked trigger can still square off expiring
    contracts (prices fall back to the last valid premium or intrinsic value).
    """
    now = datetime.now(IST)
    open_t, close_t, days = market_window(symbol)
    class_key = get_symbol_class(symbol)
    if class_key in ("NSE_INDEX", "BSE_INDEX", "NFO"):
        from src.engine.time_guards import get_nse_fno_close_time
        ch, cm = get_nse_fno_close_time(now, is_expiring_index=False)
        close_t = f"{ch:02d}:{cm:02d}"
    if now.weekday() not in days:
        return False
    from config.holidays import is_market_holiday

    if is_market_holiday(symbol, now):
        return False
    if grace_minutes > 0:
        close_h, close_m = map(int, close_t.split(":"))
        close_dt = now.replace(hour=close_h, minute=close_m, second=0, microsecond=0)
        if close_dt <= now <= close_dt + timedelta(minutes=grace_minutes):
            return True
    t = now.strftime("%H:%M")
    return open_t <= t <= close_t


def _latest_interval_data_available(class_key: str, current_interval_idx: int, interval_min: int, market_open_time_ist: datetime) -> bool:
    """Check if scan summaries are present in the DB for the current interval's timestamp."""
    from datetime import timedelta, timezone
    from src.models.schema import get_conn

    interval_start_ist = market_open_time_ist + timedelta(minutes=current_interval_idx * interval_min)
    interval_start_utc = interval_start_ist.astimezone(timezone.utc)
    interval_start_utc_str = interval_start_utc.isoformat()

    symbols = [s for s in WATCH_SYMBOLS if get_symbol_class(s) == class_key]
    if not symbols:
        return True

    with get_conn() as conn:
        for symbol in symbols:
            if not _is_open_for(symbol):
                continue
            row = conn.execute(
                "SELECT 1 FROM scan_summaries WHERE symbol=? AND fetched_at >= ? LIMIT 1",
                (symbol, interval_start_utc_str)
            ).fetchone()
            if not row:
                return False
    return True


def _interval_in_market(class_key: str, interval_start_ist: datetime) -> bool:
    """True if an interval's start timestamp falls inside the class market window."""
    reps = [s for s in WATCH_SYMBOLS if get_symbol_class(s) == class_key]
    if not reps:
        return False
    return is_market_open(reps[0], interval_start_ist)


def _market_currently_open(class_key: str) -> bool:
    """True if the class market is open right now (IST)."""
    reps = [s for s in WATCH_SYMBOLS if get_symbol_class(s) == class_key]
    if not reps:
        return False
    return is_market_open(reps[0])


def _find_missed_intervals(class_key: str, current_interval_idx: int, interval_min: int, market_open_time_ist: datetime, last_scanned_interval: dict[str, int]) -> list[int]:
    """Find missed interval indices between the last successfully scanned interval and the current one."""
    from datetime import timedelta, timezone
    from src.models.schema import get_conn

    last_scanned = last_scanned_interval.get(class_key, -1)
    if last_scanned < 0 or current_interval_idx <= last_scanned:
        return []

    missed = []
    for idx in range(last_scanned + 1, current_interval_idx):
        interval_start_ist = market_open_time_ist + timedelta(minutes=idx * interval_min)
        if not _interval_in_market(class_key, interval_start_ist):
            continue
        interval_start_utc = interval_start_ist.astimezone(timezone.utc)
        interval_start_utc_str = interval_start_utc.isoformat()
        interval_end_ist = interval_start_ist + timedelta(minutes=interval_min)
        interval_end_utc_str = interval_end_ist.astimezone(timezone.utc).isoformat()

        symbols = [s for s in WATCH_SYMBOLS if get_symbol_class(s) == class_key]
        if not symbols:
            continue

        with get_conn() as conn:
            data_exists = False
            for symbol in symbols:
                row = conn.execute(
                    "SELECT 1 FROM scan_summaries WHERE symbol=? "
                    "AND fetched_at >= ? AND fetched_at < ? LIMIT 1",
                    (symbol, interval_start_utc_str, interval_end_utc_str)
                ).fetchone()
                if row:
                    data_exists = True
                    break
            if not data_exists:
                missed.append(idx)

    return missed[-MAX_CATCHUP_INTERVALS:]


def _run_catchup_scan(class_key: str, interval_idx: int, interval_min: int, market_open_time_ist: datetime, last_scanned_interval: dict[str, int], force: bool = False) -> None:
    """Run a catch-up scan for a missed interval."""
    from datetime import timedelta, timezone

    interval_start_ist = market_open_time_ist + timedelta(minutes=interval_idx * interval_min)
    log.info(
        "[catchup] Running catch-up scan for %s (interval %d, started %s)",
        class_key,
        interval_idx,
        interval_start_ist.strftime("%H:%M"),
    )
    did_run = False
    try:
        did_run = bool(_guarded_run(class_key, force=force))
    except Exception as exc:
        log.error("[catchup] Catch-up scan failed for %s interval %d: %s", class_key, interval_idx, exc)
    finally:
        if did_run:
            last_scanned_interval[class_key] = max(
                last_scanned_interval.get(class_key, -1),
                interval_idx
            )
            try:
                from src.models.schema import save_persisted_scan_progress
                today_str = datetime.now(IST).strftime("%Y-%m-%d")
                save_persisted_scan_progress(class_key, today_str, last_interval_idx=last_scanned_interval[class_key])
            except Exception as exc_p:
                log.debug("Failed to persist catch-up scan progress for %s: %s", class_key, exc_p)


def _startup_fill_missed(
    class_key: str,
    market_open_time_ist: datetime,
    interval_min: int,
    target_interval: int,
    immediate_flag: bool,
) -> None:
    """Detect intervals 0..target_interval lacking scan_summaries data and
    backfill them (capped at MAX_CATCHUP_INTERVALS).

    Shared by BOTH startup paths. If the scheduler is started after market hours,
    it checks whether today was a trading day and catches up on any missed scans
    before pausing for the closed market.
    """
    from datetime import timedelta, timezone
    from src.models.schema import get_conn
    from config.holidays import is_market_holiday

    symbols = [s for s in WATCH_SYMBOLS if get_symbol_class(s) == class_key]
    if not symbols or target_interval < 0:
        return

    now_ist = datetime.now(IST)
    _, _, days = MARKET_WINDOWS.get(class_key, ("09:15", "15:30", [0, 1, 2, 3, 4]))
    if not immediate_flag and (now_ist.weekday() not in days or all(is_market_holiday(s, now_ist) for s in symbols)):
        log.info("[scheduler] %s: weekend/holiday — skipping startup gap-fill", class_key)
        return

    if not immediate_flag and not any(_is_open_for(s) for s in symbols):
        log.info("[scheduler] %s: market currently closed — skipping startup catch-up scan", class_key)
        return

    missed_intervals = []
    for idx in range(target_interval + 1):
        interval_start_ist = market_open_time_ist + timedelta(minutes=idx * interval_min)
        if not _interval_in_market(class_key, interval_start_ist):
            continue
        interval_start_utc = interval_start_ist.astimezone(timezone.utc)
        interval_start_utc_str = interval_start_utc.isoformat()
        interval_end_ist = interval_start_ist + timedelta(minutes=interval_min)
        interval_end_utc_str = interval_end_ist.astimezone(timezone.utc).isoformat()
        with get_conn() as conn:
            data_exists = False
            for symbol in symbols:
                row = conn.execute(
                    "SELECT 1 FROM scan_summaries WHERE symbol=? "
                    "AND fetched_at >= ? AND fetched_at < ? LIMIT 1",
                    (symbol, interval_start_utc_str, interval_end_utc_str),
                ).fetchone()
                if row:
                    data_exists = True
                    break
            if not data_exists:
                missed_intervals.append(idx)

    if not missed_intervals:
        if immediate_flag:
            log.info(
                "[scheduler] --now flag active for %s: forcing immediate startup scan",
                class_key,
            )
            try:
                _guarded_run(class_key, force=True)
                if class_key == "MCX_COMMODITY":
                    _run_dhan_naturalgas_scrape()
            except Exception as e:
                log.error("[scheduler] %s: forced immediate scan failed: %s", class_key, e)
            return
        else:
            log.info(
                "[scheduler] %s: all intervals up to %d already have data",
                class_key,
                target_interval,
            )
            return

    limit = MAX_CATCHUP_INTERVALS if immediate_flag else 1
    missed_intervals = missed_intervals[-limit:]
    log.info(
        "[scheduler] %s: %d missed interval(s) at startup: %s — running catch-up scan",
        class_key,
        len(missed_intervals),
        missed_intervals,
    )
    for missed_idx in missed_intervals:
        interval_ts = market_open_time_ist + timedelta(minutes=missed_idx * interval_min)
        log.info(
            "[scheduler] %s: catch-up scan for interval %d (%s)",
            class_key,
            missed_idx,
            interval_ts.strftime("%H:%M"),
        )
        try:
            _guarded_run(class_key, force=immediate_flag)
            if class_key == "MCX_COMMODITY":
                _run_dhan_naturalgas_scrape()
        except Exception as e:
            log.error(
                "[scheduler] %s: catch-up scan failed for interval %d: %s",
                class_key,
                missed_idx,
                e,
            )


def _guarded_run(class_key: str | None = None, force: bool = False) -> bool:
    from src.models.schema import acquire_scan_lock, release_scan_lock
    today_date = datetime.now(IST).strftime("%Y-%m-%d")
    ck = class_key or "ALL"
    if not force:
        locked = acquire_scan_lock(ck, today_date, timeout_sec=600)
        if not locked:
            log.warning("[scheduler] Scan lock active for %s (%s) — skipping duplicate concurrent scan", ck, today_date)
            return False
    try:
        from src.engine.conditional_premium_strangle import scan_symbols as cps_scan_symbols

        scan_universe = dict.fromkeys([*WATCH_SYMBOLS, *cps_scan_symbols(load_runtime_config())])
        symbols_to_check = [
            s
            for s in scan_universe
            if (class_key is None or get_symbol_class(s) == class_key)
        ]
        if force:
            open_symbols = symbols_to_check
        else:
            open_symbols = [s for s in symbols_to_check if _is_open_for(s)]
        if not open_symbols:
            log.info("[%s] Market is closed. Skipping scan.", class_key or "ALL")
            return True
        closed = set(symbols_to_check) - set(open_symbols)
        if closed:
            log.debug("Skipping closed symbols: %s", sorted(closed))
        run_pipeline(symbols=open_symbols, force=force)
        return True
    finally:
        if not force:
            release_scan_lock(ck, today_date)


def _run_dhan_naturalgas_scrape():
    """Refresh the latest NATURALGAS snapshot JSON from the public Dhan page."""
    if not SCRAPE_RUNNER.exists():
        log.warning("Dhan scrape runner missing: %s", SCRAPE_RUNNER)
        return

    try:
        result = subprocess.run(
            [sys.executable, str(SCRAPE_RUNNER)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        if result.stdout:
            log.info("Dhan scrape runner output: %s", result.stdout.strip())
    except subprocess.CalledProcessError as exc:
        log.warning(
            "Dhan scrape runner failed: %s", exc.stderr.strip() if exc.stderr else exc
        )
    except Exception as exc:
        log.warning("Dhan scrape runner error: %s", exc)


def _maybe_market_close_scan(
    now_ist: datetime,
    immediate: bool,
    close_tracker: set[tuple[str, str]],
    current_date: str,
) -> list[str]:
    """Run mandatory market-close scan if current time falls within close window.

    Triggers exactly once per (class_key, date) using the provided tracker set.
    Returns list of class_keys for which a scan was triggered.
    """
    triggered: list[str] = []

    for class_key in MARKET_WINDOWS:
        open_t, close_t, days = MARKET_WINDOWS[class_key]
        class_symbols = [
            s for s in WATCH_SYMBOLS if get_symbol_class(s) == class_key
        ]
        if not class_symbols:
            continue
        from config.holidays import is_market_holiday

        if not immediate and (
            now_ist.weekday() not in days
            or all(is_market_holiday(s, now_ist) for s in class_symbols)
        ):
            continue

        from config.settings import MARKET_CLOSE_SCAN_TIMES
        final_scan_t = MARKET_CLOSE_SCAN_TIMES.get(class_key, close_t)
        if class_key in ("NSE_INDEX", "BSE_INDEX", "NFO"):
            from src.engine.time_guards import is_revised_cas_active
            if is_revised_cas_active(now_ist):
                final_scan_t = "15:43"
                close_t = "15:45"
        scan_h, scan_m = map(int, final_scan_t.split(":"))
        scan_dt = datetime.combine(now_ist.date(), dt_time(scan_h, scan_m))
        scan_dt = IST.localize(scan_dt)

        if scan_dt <= now_ist <= scan_dt + timedelta(minutes=10):
            tracker_key = (class_key, current_date)
            if tracker_key not in close_tracker:
                close_tracker.add(tracker_key)
                try:
                    from src.models.schema import save_persisted_scan_progress
                    save_persisted_scan_progress(class_key, current_date, market_close_done=True)
                except Exception as exc_p:
                    log.debug("Failed to persist market-close state for %s: %s", class_key, exc_p)
                log.info(
                    "[scheduler] %s: Triggering MANDATORY daily "
                    "market-close scan at %s IST (date: %s, exchange close: %s IST)",
                    class_key,
                    final_scan_t,
                    current_date,
                    close_t,
                )
                try:
                    def run_market_close(ck=class_key):
                        _guarded_run(ck, force=True)
                        if ck == "MCX_COMMODITY":
                            _run_dhan_naturalgas_scrape()

                    run_with_timeout(run_market_close, timeout=600)
                    triggered.append(class_key)
                except Exception as exc:
                    log.error(
                        "[scheduler] Market-close scan failed for %s: %s",
                        class_key,
                        exc,
                    )

    return triggered


def _check_live_exits(symbol: str, underlying: float, strikes: list[dict]) -> None:
    """
    H4 fix: Check open live trades for SL/Target hits using freshly fetched
    option premiums.  Runs every 15 minutes inside _update_live_cmps() so exits
    are detected between the 5-minute full pipeline scans.

    Only handles premium-poll exits (shadow mode, FUT, or POLL exit_mode).
    GTT-managed exits are handled by the broker itself.
    """
    from datetime import datetime, timezone

    from config.runtime_config import load_runtime_config
    from src.alerts.telegram_dispatcher import send_text
    from src.engine.direct_kite_safety import (
        DIRECT_KITE,
        direct_exit_enabled,
        effective_exit_limits,
        futures_exit_quote,
    )
    from src.engine.live_trading import (
        _exit_open_live_trade,
        _get_exchange,
        _resolve_trade_quantity,
        cancel_kite_gtt,
        get_kite_client,
        place_kite_order,
    )
    from src.engine.symbol_resolver import resolve_instrument
    from src.models.schema import get_conn

    config = load_runtime_config()
    shadow_mode = config.get("live_shadow_mode", True)
    kite = get_kite_client()

    with get_conn() as conn:
        open_trades = conn.execute(
            "SELECT * FROM live_trades WHERE symbol=? AND status='OPEN'",
            (symbol,),
        ).fetchall()

    if not open_trades:
        return

    now_iso = datetime.now(timezone.utc).isoformat()

    for trade_row in open_trades:
        trade = dict(trade_row)
        if not direct_exit_enabled(trade, config):
            continue
        is_direct = trade.get("setup_type") == DIRECT_KITE
        delta_rows = strikes

        exit_mode = trade.get("exit_mode") or "GTT"

        # Only poll-exit if: shadow mode, FUT, or explicit POLL fallback
        if not (
            shadow_mode or exit_mode == "POLL" or trade.get("option_type") == "FUT"
        ):
            continue

        # Resolve current premium (Finding B6 & B8)
        exit_premium = None
        if trade.get("option_type") == "FUT":
            exit_premium = futures_exit_quote(kite, trade) if is_direct else underlying
        else:
            strike = float(trade.get("strike") or 0)
            option_type = str(trade.get("option_type") or "")
            trade_exp = trade.get("expiry")
            if is_direct:
                delta_rows = [row for row in strikes if row.get("expiry") == trade_exp]
            for row in delta_rows:
                try:
                    row_exp = row.get("expiry")
                    if trade_exp and row_exp and row_exp != trade_exp:
                        continue
                    if (
                        abs(float(row.get("strike") or 0) - strike) < 0.01
                        and str(row.get("option_type") or "").upper()
                        == option_type.upper()
                    ):
                        ltp = float(row.get("ltp") or 0.0)
                        if ltp > 0:
                            exit_premium = ltp
                        break
                except Exception:
                    continue

            # Fallback to direct option chain fetch if not in current strikes list or wrong expiry
            if exit_premium is None and trade_exp:
                try:
                    from src.fetchers.router import fetch_option_chain
                    oc = fetch_option_chain(symbol, expiry=trade_exp)
                    if oc and (not is_direct or str(oc.get("expiry") or "")[:10] == trade_exp):
                        delta_rows = [
                            row for row in (oc.get("strikes") or oc.get("options") or [])
                            if not row.get("expiry") or row["expiry"] == trade_exp
                        ]
                        for row in delta_rows:
                            if (
                                abs(float(row.get("strike") or 0) - strike) < 0.01
                                and str(row.get("option_type") or "").upper() == option_type.upper()
                            ):
                                ltp = float(row.get("ltp") or 0.0)
                                if ltp > 0:
                                    exit_premium = ltp
                                break
                except Exception:
                    pass

        if exit_premium is None or exit_premium <= 0:
            continue

        sl_premium, target_premium = effective_exit_limits(trade)
        is_sell = trade.get("side") == "SELL"
        opt_type = str(trade.get("option_type") or "").upper()
        entry_prem = float(trade.get("entry_premium") or 0.0)

        # For SELL options: enforce hard cap of max 1.35x entry premium (+35% expansion)
        if is_sell and opt_type in ("CE", "PE") and entry_prem > 0:
            max_sell_sl = round(entry_prem * 1.35, 2)
            if sl_premium <= 0 or sl_premium > max_sell_sl:
                sl_premium = max_sell_sl

        close_status = ""
        close_reason = ""

        # Delta Stop check: Force-exit if leg delta reaches >= 0.60
        if is_sell and opt_type in ("CE", "PE"):
            from src.engine.trade_plan import get_leg_delta
            delta_val = get_leg_delta(
                trade.get("strike"),
                opt_type,
                delta_rows,
            )
            if delta_val is not None and delta_val >= 0.60:
                close_status = "CLOSED_DELTA_STOP"
                close_reason = f"delta stop hit (CMP poll: delta {delta_val:.2f} >= 0.60)"

        if not close_status:
            if is_sell and sl_premium > 0 and exit_premium >= sl_premium:
                close_status, close_reason = "CLOSED_SL", "stop loss hit (CMP poll 1.35x cap)"
            elif is_sell and target_premium > 0 and exit_premium <= target_premium:
                close_status, close_reason = "CLOSED_TARGET", "target hit (CMP poll)"
            elif not is_sell and sl_premium > 0 and exit_premium <= sl_premium:
                close_status, close_reason = "CLOSED_SL", "stop loss hit (CMP poll)"
            elif not is_sell and target_premium > 0 and exit_premium >= target_premium:
                close_status, close_reason = "CLOSED_TARGET", "target hit (CMP poll)"

        if not close_status:
            continue

        try:
            if kite:
                closed = _exit_open_live_trade(
                    kite=kite,
                    symbol=symbol,
                    trade=trade,
                    underlying=exit_premium if trade.get("option_type") == "FUT" and is_direct else underlying,
                    exit_premium=exit_premium,
                    status=close_status,
                    reason=close_reason,
                    shadow_mode=shadow_mode,
                    now_iso=now_iso,
                )
                prefix = "[SHADOW]" if shadow_mode else "🚨 [LIVE]"
                send_text(
                    f"{prefix} **CMP Poll Exit** | Closed `{symbol}` "
                    f"`{trade.get('option_type')}` — `{close_reason}` at premium "
                    f"`{exit_premium}`."
                )
                log.info(
                    "%s: CMP poll exit — %s %s at premium %.2f (%s)",
                    symbol,
                    trade.get("option_type"),
                    close_reason,
                    exit_premium,
                    close_status,
                )
        except Exception as e:
            err_str = str(e).lower()
            if "outside of trading hours" in err_str or "suspended from trading" in err_str:
                from config.symbol_classes import is_market_open
                if not is_market_open(symbol):
                    log.warning("%s: CMP poll exit deferred — market is currently outside trading hours", symbol)
                elif not is_direct:
                    log.warning("%s: CMP poll exit rejected (instrument suspended/expired) — marking trade CLOSED_EXPIRED in DB: %s", symbol, e)
                    try:
                        from src.models.schema import close_live_trade
                        close_live_trade(trade["id"], now_iso, underlying, exit_premium, "CLOSED_EXPIRED", f"Exit rejected: {e}")
                    except Exception as db_err:
                        log.error("%s: Failed to close suspended trade in DB: %s", symbol, db_err)
                else:
                    log.warning("%s: Direct Kite exit rejected. Position retained for reconciliation: %s", symbol, e)
            else:
                log.error("%s: CMP poll exit square-off failed: %s", symbol, e)


def _update_live_cmps() -> None:
    """Lightweight live CMP refresh for symbols with OPEN trades."""
    deadline = time.monotonic() + 90.0
    from src.models.schema import get_conn, insert_snapshots, insert_underlying_price

    # Reclaim live trades stuck in EXIT_PENDING (process died mid-exit or the
    # claim-revert DB write failed). Must run before the OPEN-trades early return
    # below, otherwise a stuck row starves CMP refresh for the whole symbol.
    try:
        from src.models.schema import recover_stale_exit_pending
        recover_stale_exit_pending()
    except Exception:
        log.exception("recover_stale_exit_pending failed")

    with get_conn(read_only=True) as conn:
        paper_rows = conn.execute(
            "SELECT DISTINCT symbol FROM paper_trades WHERE status='OPEN'"
        ).fetchall()
        live_rows = conn.execute(
            "SELECT DISTINCT symbol FROM live_trades WHERE status='OPEN'"
        ).fetchall()
        open_symbols = list(
            set([r["symbol"] for r in paper_rows] + [r["symbol"] for r in live_rows])
        )

    if not open_symbols:
        return

    log.debug("Running live CMP refresh for active symbols: %s", open_symbols)
    import concurrent.futures
    from datetime import datetime, timezone

    from src.fetchers.router import fetch_option_chain

    def _get_required_strikes(symbol: str) -> set[float]:
        """Get strikes from open paper and live trades for a symbol."""
        required = set()
        with get_conn(read_only=True) as conn:
            # Paper trades
            paper_trades = conn.execute(
                "SELECT strike FROM paper_trades WHERE symbol=? AND status='OPEN'",
                (symbol,),
            ).fetchall()
            for row in paper_trades:
                try:
                    required.add(float(row["strike"]))
                except (ValueError, TypeError):
                    pass
            # Live trades
            live_trades = conn.execute(
                "SELECT strike FROM live_trades WHERE symbol=? AND status='OPEN'",
                (symbol,),
            ).fetchall()
            for row in live_trades:
                try:
                    required.add(float(row["strike"]))
                except (ValueError, TypeError):
                    pass
            # Multi-leg trades
            ml_trades = conn.execute(
                """
                SELECT mll.strike 
                FROM multi_leg_legs mll
                JOIN multi_leg_trades mlt ON mll.trade_id = mlt.id
                WHERE mlt.symbol=? AND mlt.status='OPEN' AND mll.status='OPEN'
                """,
                (symbol,),
            ).fetchall()
            for row in ml_trades:
                try:
                    required.add(float(row["strike"]))
                except (ValueError, TypeError):
                    pass
        return required

    def _update_single_symbol(symbol: str) -> None:
        if time.monotonic() >= deadline or not _is_open_for(symbol):
            return
        try:
            # Get strikes from open trades to ensure they're included in fetch
            required_strikes = _get_required_strikes(symbol)
            oc_data = fetch_option_chain(symbol, required_strikes=required_strikes)
            if time.monotonic() >= deadline:
                log.warning("Discarding expired live CMP refresh for %s", symbol)
                return
            if oc_data and oc_data.get("strikes"):
                fetched_at = datetime.now(timezone.utc).isoformat()
                underlying = oc_data["underlying_price"]
                if underlying:
                    insert_underlying_price(
                        symbol, underlying, oc_data.get("pct_change"), fetched_at
                    )

                rows_to_insert = []
                for s in oc_data["strikes"]:
                    rows_to_insert.append(
                        {
                            "fetched_at": fetched_at,
                            "symbol": symbol,
                            "expiry": oc_data["expiry"],
                            "strike": s["strike"],
                            "option_type": s["option_type"],
                            "ltp": s["ltp"],
                            "ltp_change_pct": s.get("ltp_change_pct"),
                            "oi": s.get("oi"),
                            "oi_change_pct": s.get("oi_change_pct"),
                            "oi_change": s.get("oi_change"),
                            "volume": s.get("volume"),
                            "iv": s.get("iv"),
                            "bid": s.get("bid"),
                            "ask": s.get("ask"),
                            "delta": s.get("delta"),
                            "underlying_price": underlying,
                            "fetcher_source": oc_data.get("source", "unknown"),
                        }
                    )
                insert_snapshots(rows_to_insert)
                log.debug(
                    "Live CMP refresh completed for %s (%d strikes)",
                    symbol,
                    len(rows_to_insert),
                )

                # H4 fix: check live trade SL/Target exits between full scans
                if time.monotonic() < deadline:
                    _check_live_exits(symbol, underlying, oc_data.get("strikes") or [])
        except Exception as e:
            log.warning("Live CMP refresh failed for %s: %s", symbol, e)

    # Wait for workers to exit so a delayed fetch cannot overlap the next refresh.
    # Expired workers discard their results before reaching the exit evaluator.
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=len(open_symbols)
    ) as executor:
        futures = {
            executor.submit(_update_single_symbol, sym): sym for sym in open_symbols
        }
        _, not_done = concurrent.futures.wait(
            futures.keys(), timeout=max(0.0, deadline - time.monotonic())
        )
        for f in not_done:
            sym = futures[f]
            log.warning(
                "[scheduler] Live CMP refresh for %s timed out inside thread pool", sym
            )


def _should_run_eia_recalibration(now_ist, eia_sched: dict, last_attempt_ts: float) -> bool:
    """Return True when EIA report analysis should run (on-time or retry/backfill).

    Retries every 10 minutes after the scheduled release until `eia_analyzer_recalibration`
    is recorded for that release, and checks hourly on weekdays for any missed/delayed
    release from the past 6 days.
    """
    now_ts = time.time()
    today_str = now_ist.strftime("%Y-%m-%d")
    is_today = bool(eia_sched.get("is_today"))
    release_dt = eia_sched.get("scheduled_release_dt")

    if is_today and release_dt is not None:
        if now_ist < release_dt + timedelta(minutes=2):
            return False
        if (now_ts - last_attempt_ts) < 600.0:
            return False
        target_report_date = eia_sched.get("report_date") or today_str
        try:
            from src.models.schema import get_conn
            with get_conn() as conn:
                row = conn.execute(
                    "SELECT actual_bcf, source FROM eia_consensus WHERE report_date = ?",
                    (target_report_date,),
                ).fetchone()
                if row and row["actual_bcf"] is not None and row["source"] == "eia_analyzer_recalibration":
                    return False
        except Exception:
            pass
        return True

    # Weekday backfill: catch missed/delayed reports from past 6 days (e.g. Thanksgiving 12:00 PM ET shift)
    if now_ist.weekday() < 5 and (now_ts - last_attempt_ts) >= 3600.0:
        try:
            from src.models.schema import get_conn
            min_date = (now_ist.date() - timedelta(days=6)).strftime("%Y-%m-%d")
            with get_conn() as conn:
                row = conn.execute(
                    """
                    SELECT report_date, actual_bcf, source
                    FROM eia_consensus
                    WHERE report_date <= ? AND report_date >= ?
                    ORDER BY report_date DESC LIMIT 1
                    """,
                    (today_str, min_date),
                ).fetchone()
                if row and (row["actual_bcf"] is None or row["source"] != "eia_analyzer_recalibration"):
                    return True
        except Exception:
            pass
    return False


def start_scheduler(immediate: bool = False):
    global _stockfut_scheduler
    from src.models.schema import delete_expired_contracts

    reset_scheduler_restart_request()

    log.info(
        "Scheduler started (immediate_scan=%s) — default interval: %d min | NSE interval: %d min | MCX interval: %d min | symbols: %s",
        immediate,
        FETCH_INTERVAL_MINUTES,
        get_scan_frequency_nse(),
        get_scan_frequency_mcx(),
        WATCH_SYMBOLS,
    )
    # Touch heartbeat immediately on startup
    touch_heartbeat("scheduler_starting")

    # Start background daemon to keep heartbeat fresh even during long idle/scan cycles
    if not any(t.name == "scheduler-heartbeat" and t.is_alive() for t in threading.enumerate()):
        def _heartbeat_daemon():
            while True:
                try:
                    touch_heartbeat("scheduler_alive")
                except Exception:
                    pass
                time.sleep(30)

        threading.Thread(target=_heartbeat_daemon, daemon=True, name="scheduler-heartbeat").start()

    # Run a cleanup of expired data on startup
    delete_expired_contracts()

    # Reclaim live trades left in EXIT_PENDING by a previous crash mid-exit
    try:
        from src.models.schema import recover_stale_exit_pending
        recover_stale_exit_pending(max_age_minutes=0)
    except Exception:
        log.exception("[scheduler] Startup EXIT_PENDING recovery failed")

    # Trigger Index Weights refresh check on startup only if not updated today
    try:
        from src.engine.index_weights import is_index_weights_updated_today, refresh_index_weights_async
        if not is_index_weights_updated_today():
            refresh_index_weights_async(force=False)
        else:
            log.debug("[scheduler] Startup index weights refresh skipped — already updated today.")
    except Exception as e:
        log.error("[scheduler] Failed to trigger startup index weights refresh: %s", e)

    # Start Asynchronous News Sentiment Background Worker (scheduled at :55 past each hour)
    try:
        from src.services.news_worker import start_news_worker
        start_news_worker()
        log.info("[scheduler] Asynchronous News Sentiment Worker dispatched (scheduled at :55 of each hour)")
    except Exception as e:
        log.error("[scheduler] Failed to start news worker: %s", e)

    # Start Asynchronous Gemini Spark Feed Poller (Google Sheet feed for Natural Gas paper trades)
    try:
        from src.engine.gemini_spark_feed import start_gemini_spark_worker
        start_gemini_spark_worker()
        log.info("[scheduler] Gemini Spark Feed Poller dispatched")
    except Exception as e:
        log.error("[scheduler] Failed to start Gemini Spark feed worker: %s", e)

    # ── Stock Futures Scheduled Jobs (Task 15) ───────────────────────────────
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from src.stockfut.jobs import register_stockfut_jobs
        from src.stockfut.reconcile import reconcile_startup

        # Run startup reconciliation first to auto-fix/verify DB & GTTs
        reconcile_startup()

        if _stockfut_scheduler is None or not _stockfut_scheduler.running:
            _stockfut_scheduler = BackgroundScheduler(timezone=IST)
            register_stockfut_jobs(_stockfut_scheduler)
            _stockfut_scheduler.start()
            log.info("[scheduler] Stock Futures APScheduler started successfully")
        # ── Investments Module (ships disabled behind invest_*_enabled) ────
        from config.runtime_config import load_runtime_config
        from src.invest.mf.jobs import register_invest_jobs
        from src.invest.stocks.jobs import register_stock_invest_jobs

        rt_cfg = load_runtime_config()
        invest_enabled = bool(rt_cfg.get("invest_mf_enabled", False))
        register_invest_jobs(_stockfut_scheduler, enabled=invest_enabled)
        invest_stocks_enabled = bool(rt_cfg.get("invest_stocks_enabled", False))
        register_stock_invest_jobs(_stockfut_scheduler, enabled=invest_stocks_enabled)
    except Exception as sfe:
        log.error("[scheduler] Failed to start Stock Futures APScheduler: %s", sfe)

    # ── Phase 2: Weekly ML Training Job ──────────────────────────────────────
    # AI_INTELLIGENCE_ROADMAP_v3.0 — Weekly fallback retraining (Sunday 2 AM IST)
    # Event-driven triggers (20+ trades, edge health < 60) are wired separately
    # in pipeline.py via on_trade_closed() and on_edge_health_alert().
    _last_ml_training_week: int | None = None  # ISO week number
    _last_eia_run_date = None
    _last_backup_date = None
    _last_fii_fetch_date = None
    _last_autopsy_date = None
    _last_eod_report_date = None

    # ── Instrument cache warm-up at scheduler start ────────────────────────
    cache_warmed_event = threading.Event()

    def _warmup_instrument_cache():
        try:
            from config.runtime_config import is_broker_trade_enabled
            from src.engine.live_trading import get_kite_client
            from src.engine.symbol_resolver import (
                _instrument_cache_is_ready,
                fetch_and_cache_instruments,
            )

            if not is_broker_trade_enabled():
                log.debug("[scheduler] Broker trade disabled — instrument cache warm-up skipped.")
            elif not _instrument_cache_is_ready():
                kite = get_kite_client()
                if kite:
                    log.info("[scheduler] Warming up instrument cache...")
                    fetch_and_cache_instruments(kite)
                else:
                    log.debug(
                        "[scheduler] Kite not connected; instrument cache warm-up skipped."
                    )
        except Exception as exc:
            log.warning("[scheduler] Instrument cache warm-up failed: %s", exc)
        finally:
            cache_warmed_event.set()

    threading.Thread(
        target=_warmup_instrument_cache, daemon=True, name="instrument-cache-startup"
    ).start()

    # ── Pre-pipeline authentication (Shoonya + Kite) at startup & daily ─────
    _last_auth_date = None

    def _pre_pipeline_auth():
        """Check the stored broker sessions once per day."""
        nonlocal _last_auth_date
        today = datetime.now(IST).date()
        if _last_auth_date == today:
            return  # Already done today
        try:
            log.info("[scheduler] Running pre-pipeline authentication...")
            # Shoonya: re-uses cached token if valid, only logs in if expired
            from src.fetchers.shoonya_fetcher import get_shoonya_fetcher
            shoonya = get_shoonya_fetcher()
            if shoonya.login():
                log.info("[scheduler] Shoonya authentication OK")
            else:
                log.warning("[scheduler] Shoonya login failed — will retry on next fetch")
        except Exception as e:
            log.warning("[scheduler] Shoonya auth error: %s", e)

        try:
            from src.engine.live_trading import get_kite_client
            from src.models.schema import get_broker_config

            broker_cfg = get_broker_config()
            if broker_cfg and broker_cfg.get("api_key") and broker_cfg.get("user_id"):
                if get_kite_client():
                    log.info("[scheduler] Kite session OK")
                else:
                    log.info("[scheduler] Kite session not active — triggering headless auto-login...")
                    from src.services.zerodha_auto_login import auto_login_kite
                    result = auto_login_kite(force=False)
                    if result.get("success"):
                        log.info("[scheduler] Kite auto-login: %s", result.get("message", "OK"))
                    else:
                        log.warning("[scheduler] Kite auto-login skipped/failed: %s", result.get("message", ""))
        except Exception as e:
            log.warning("[scheduler] Kite auth error: %s", e)

        _last_auth_date = today

    # Run auth immediately at startup
    _pre_pipeline_auth()

    # Pre-pipeline News Recency Check: Evaluate if last news scan completed > 60m ago
    try:
        from src.services.news_worker import ensure_news_worker_ready
        ensure_news_worker_ready(max_age_seconds=3600)
    except Exception as nw_startup_err:
        log.warning("[scheduler] Startup news worker check error: %s", nw_startup_err)

    # Phase 3: Startup Broker Reconciliation & Orphan GTT Purge
    try:
        from src.engine.live_trading import reconcile_pending_live_trades_on_restart

        reconcile_pending_live_trades_on_restart()
    except Exception as re_err:
        log.warning("[scheduler] Startup broker reconciliation error: %s", re_err)

    # Phase 3: Start Telegram Command Listener (/status, /pause, /resume, /panic)
    try:
        from src.alerts.telegram_dispatcher import start_telegram_command_listener

        start_telegram_command_listener()
    except Exception as tg_err:
        log.warning("[scheduler] Failed to start Telegram command listener: %s", tg_err)

    current_date = datetime.now(IST).date()
    last_scanned_interval: dict[str, int] = {}
    has_done_startup_scan: dict[str, bool] = {}
    has_logged_closed_pre_open: dict[str, bool] = {}
    has_logged_closed_post_close: dict[str, bool] = {}

    # If immediate scan is requested, detect and fill ALL missed intervals
    if immediate:
        log.info(
            "[scheduler] --now flag detected: waiting for instrument cache to warm up..."
        )
        cache_warmed_event.wait(timeout=60)

        import datetime as dt_mod
        import math
        from src.models.schema import get_conn

        now_ist = datetime.now(IST)
        now_time = now_ist.time()

        for class_key in MARKET_WINDOWS:
            market_open_time, market_close_time, open_t, close_t = _get_scan_window_times(class_key, now_ist)
            days = MARKET_WINDOWS[class_key][2]

            # Skip if today is not a trading day for this class
            if not immediate and now_ist.weekday() not in days:
                has_done_startup_scan[class_key] = True
                last_scanned_interval[class_key] = -1
                continue

            # Enforce custom scan start times
            if not immediate:
                if class_key in ("MCX_COMMODITY", "MCX_AGRI"):
                    if now_time < dt_mod.time(9, 15):
                        has_done_startup_scan[class_key] = True
                        last_scanned_interval[class_key] = -1
                        continue
                else:
                    if now_time < dt_mod.time(9, 30):
                        has_done_startup_scan[class_key] = True
                        last_scanned_interval[class_key] = -1
                        continue

            delta_minutes = (now_ist - market_open_time).total_seconds() / 60.0
            if delta_minutes < 0:
                if not immediate:
                    has_done_startup_scan[class_key] = True
                    last_scanned_interval[class_key] = -1
                    continue
                # --now: run at interval 0 regardless (off-hours / weekend forced scan)
                delta_minutes = 0.0

            if class_key == "MCX_COMMODITY":
                interval_min = get_scan_frequency_mcx()
            else:
                interval_min = get_scan_frequency_nse()

            current_interval_idx = math.floor(delta_minutes / interval_min)

            # Off-market: cap at last interval before close
            if now_ist >= market_close_time:
                total_market_minutes = (market_close_time - market_open_time).total_seconds() / 60.0
                target_interval = math.floor(total_market_minutes / interval_min) - 1
                log.info(
                    "[scheduler] --now %s: market closed, backfilling up to interval %d (close %s)",
                    class_key,
                    target_interval,
                    close_t,
                )
            else:
                target_interval = current_interval_idx

            # Detect + fill missed intervals (shared helper, now also used by default path)
            _startup_fill_missed(class_key, market_open_time, interval_min, target_interval, immediate)

            has_done_startup_scan[class_key] = True
            last_scanned_interval[class_key] = target_interval
    else:
        # If immediate scan is NOT requested, skip the first scan for the current interval
        import datetime as dt_mod
        import math

        now_ist = datetime.now(IST)
        now_time = now_ist.time()
        for class_key in MARKET_WINDOWS:
            # Enforce custom scan start times: 9:15 am for MCX, 9:30 am for NSE
            if class_key in ("MCX_COMMODITY", "MCX_AGRI"):
                if now_time < dt_mod.time(9, 15):
                    continue
            else:
                if now_time < dt_mod.time(9, 30):
                    continue

            market_open_time, market_close_time, open_t, close_t = _get_scan_window_times(class_key, now_ist)
            delta_minutes = (now_ist - market_open_time).total_seconds() / 60.0
            if delta_minutes >= 0:
                if class_key == "MCX_COMMODITY":
                    interval_min = get_scan_frequency_mcx()
                else:
                    interval_min = get_scan_frequency_nse()

                if now_ist >= market_close_time:
                    total_market_minutes = (market_close_time - market_open_time).total_seconds() / 60.0
                    target_interval = math.floor(total_market_minutes / interval_min) - 1
                    has_done_startup_scan[class_key] = True
                    last_scanned_interval[class_key] = target_interval
                    log.info(
                        "[scheduler] %s: started post-market (close %s) — skipping catch-up scan (market closed).",
                        class_key,
                        close_t,
                    )
                else:
                    target_interval = math.floor(delta_minutes / interval_min)
                    _startup_fill_missed(class_key, market_open_time, interval_min, target_interval, False)
                    has_done_startup_scan[class_key] = True
                    last_scanned_interval[class_key] = target_interval
                    log.info(
                        "Bypassing immediate startup scan for %s. Next scan will trigger at interval index %d.",
                        class_key,
                        target_interval + 1,
                    )

    last_cmp_refresh = 0.0
    last_instrument_cache_refresh = (
        time.time()
    )  # mark as refreshed now (warmup thread handles first)
    _INSTRUMENT_CACHE_REFRESH_INTERVAL = 4 * 60 * 60  # 4 hours
    last_kite_sync_refresh = 0.0
    _KITE_POSITION_SYNC_INTERVAL = 15 * 60  # L3: sync Kite positions every 15 minutes
    _scan_attempts: dict[tuple[str, int], int] = {}
    _last_scan_attempt_time: dict[str, float] = {}

    _last_expiry_exit_tracker: set[tuple[str, str]] = set()  # (class_key, "YYYY-MM-DD")
    _expiry_exit_alerted: set[tuple[str, str]] = set()  # Telegram warn-once guard
    _expiry_exit_lock = threading.Lock()  # non-blocking "sweep busy" flag
    _friday_exit_tracker: set[tuple[str, str]] = set()  # (class_key, "YYYY-MM-DD")
    _friday_exit_alerted: set[tuple[str, str]] = set()  # Telegram warn-once guard
    _friday_exit_lock = threading.Lock()  # non-blocking "sweep busy" flag
    _last_market_close_scan_tracker: set[tuple[str, str]] = set()

    # Restore persisted scan intervals and market-close state from SQLite (Audit Item 2: Prevent duplicate scans on crash)
    try:
        from src.models.schema import get_conn, get_persisted_scan_progress
        # Clear orphaned scan locks from prior process crash or restart
        try:
            with get_conn() as conn:
                conn.execute("UPDATE scheduler_scan_progress SET is_scanning = 0 WHERE is_scanning = 1")
        except Exception as exc_lock_reset:
            log.debug("[scheduler] Orphaned scan lock reset: %s", exc_lock_reset)

        today_date_str = current_date.strftime("%Y-%m-%d")
        for ck in MARKET_WINDOWS:
            prog = get_persisted_scan_progress(ck, today_date_str)
            if prog:
                p_idx = prog.get("last_interval_idx", -1)
                if p_idx >= 0:
                    last_scanned_interval[ck] = max(last_scanned_interval.get(ck, -1), p_idx)
                    log.info("[scheduler] Restored persisted scan interval for %s: interval %d", ck, p_idx)
                if prog.get("market_close_done"):
                    _last_market_close_scan_tracker.add((ck, today_date_str))
                    log.info("[scheduler] Restored persisted market-close completion for %s (%s)", ck, today_date_str)
    except Exception as exc_prog:
        log.warning("[scheduler] Could not restore scan progress from DB: %s", exc_prog)
    _last_kite_premarket_date = None
    _last_fii_fetch_date = None
    try:
        from src.engine.index_weights import get_last_weights_refresh_date
        _last_weights_refresh_date = get_last_weights_refresh_date()
    except Exception:
        _last_weights_refresh_date = None
    last_ng_eia_pre_print_close_date = None
    last_ng_eia_consensus_fetch_date = None
    _last_eia_retry_ts = 0.0
    _last_ff_warm_ts = 0.0
    last_ng_exit_check = 0.0
    last_cps_check = 0.0
    _sent_market_closed_date = None
    _last_holiday_sync_date = None
    _last_weather_fetch_times: dict[str, float] = {}  # hour_key → last_ts

    def _should_run_weather(now_ist) -> bool:
        """Check if weather fetch should run (once daily at 17:00 IST / 5 PM IST)."""
        from config.settings import WEATHER_SIGNAL_ENABLED
        if not WEATHER_SIGNAL_ENABLED:
            return False
        target_hours = {17}  # 5:00 PM IST
        h = now_ist.hour
        if h not in target_hours:
            return False
        hour_key = now_ist.strftime("%Y-%m-%d-%H")
        now_ts = time.time()
        last = _last_weather_fetch_times.get(hour_key, 0.0)
        if now_ts - last < 3500:  # ~58 min debounce (once per target hour)
            return False
        _last_weather_fetch_times[hour_key] = now_ts
        return True

    def _run_expiry_exit_checks() -> None:
        """Expiry-day 1-min auto-exit with catch-up semantics (per market class).

        Fires when (class close − _EXPIRY_EXIT_TRIGGER_LEAD_MIN) is reached and
        stays eligible for retries until close + _EXPIRY_EXIT_GRACE_MIN minutes.
        Always uses a fresh wall-clock time — never the (possibly stale) loop
        tick — so a blocked main loop or a mid-window process restart cannot
        skip the square-off. Each class fires at most once per day; the tracker
        entry is recorded only after a successful sweep, so transient failures
        (missing prices, exceptions) are retried within the grace window.
        """
        from config.holidays import is_market_holiday

        now_ist = datetime.now(IST)
        today_key = now_ist.strftime("%Y-%m-%d")
        for class_key in MARKET_WINDOWS:
            _, close_t, days = MARKET_WINDOWS[class_key]
            if now_ist.weekday() not in days:
                continue
            if class_key in ("NSE_INDEX", "BSE_INDEX", "NFO"):
                from src.engine.time_guards import is_revised_cas_active
                if is_revised_cas_active(now_ist):
                    if class_key in ("NSE_INDEX", "BSE_INDEX"):
                        # From Dec 7, 2026: expiring index contracts stop trading at 15:30 IST.
                        target_dt = now_ist.replace(hour=15, minute=15, second=0, microsecond=0)
                        deadline_dt = now_ist.replace(hour=15, minute=30, second=0, microsecond=0)
                    else:
                        # Stock F&O (including expiring contracts) trade until 15:45 IST.
                        target_dt = now_ist.replace(hour=15, minute=30, second=0, microsecond=0)
                        deadline_dt = now_ist.replace(hour=15, minute=45, second=0, microsecond=0)
                else:
                    # Until Dec 4, 2026: expiry day exit at 15:15 IST with retry up to CAS close 15:40.
                    target_dt = now_ist.replace(hour=15, minute=15, second=0, microsecond=0)
                    deadline_dt = now_ist.replace(hour=15, minute=40, second=0, microsecond=0)
            else:
                close_h, close_m = map(int, close_t.split(":"))
                close_dt = now_ist.replace(
                    hour=close_h, minute=close_m, second=0, microsecond=0
                )
                target_dt = close_dt - timedelta(minutes=_EXPIRY_EXIT_TRIGGER_LEAD_MIN)
                deadline_dt = close_dt + timedelta(minutes=_EXPIRY_EXIT_GRACE_MIN)
            if not target_dt <= now_ist <= deadline_dt:
                continue

            tracker_key = (class_key, today_key)
            if tracker_key in _last_expiry_exit_tracker:
                continue

            class_symbols = [
                s for s in WATCH_SYMBOLS if get_symbol_class(s) == class_key
            ]
            if not class_symbols:
                # Classes without monitored symbols (e.g. NSE_EQUITY / NFO) — nothing to exit.
                _last_expiry_exit_tracker.add(tracker_key)
                continue
            if all(is_market_holiday(s, now_ist) for s in class_symbols):
                continue

            if not _expiry_exit_lock.acquire(blocking=False):
                continue  # another worker is already running the sweep
            try:
                if tracker_key in _last_expiry_exit_tracker:
                    continue
                try:
                    completed = exit_expiry_day_positions(class_key)
                except Exception as exc:
                    completed = False
                    log.error(
                        "[scheduler] Expiry 1-min auto-exit raised for %s: %s",
                        class_key,
                        exc,
                    )
                if completed:
                    _last_expiry_exit_tracker.add(tracker_key)
                else:
                    log.warning(
                        "[scheduler] Expiry auto-exit for %s incomplete — retrying within"
                        " the close+%d min grace window",
                        class_key,
                        _EXPIRY_EXIT_GRACE_MIN,
                    )
                    if tracker_key not in _expiry_exit_alerted:
                        _expiry_exit_alerted.add(tracker_key)
                        try:
                            from src.alerts.telegram_dispatcher import send_text

                            send_text(
                                f"⚠️ **Expiry Auto-Exit Incomplete** | `{class_key}` — some "
                                f"contracts expiring today could not be squared off yet. "
                                f"Bot will keep retrying until close + {_EXPIRY_EXIT_GRACE_MIN} min."
                            )
                        except Exception:
                            pass
            finally:
                _expiry_exit_lock.release()

    def _expiry_exit_watchdog() -> None:
        """Daemon watchdog: drives the expiry-day sweep independently of the main
        loop so long-running scans (LLM enrichment, market-close pipelines) can
        never block the (close − 1 min) square-off."""
        time.sleep(30)  # let scheduler warm-up finish first
        while True:
            try:
                _run_expiry_exit_checks()
            except Exception as exc:  # never let the watchdog die
                log.error("[Expiry Exit] Watchdog iteration failed: %s", exc)
            time.sleep(20)

    threading.Thread(
        target=_expiry_exit_watchdog, daemon=True, name="expiry-exit-watchdog"
    ).start()

    # Friday weekend-risk sweep: NSE/BSE F&O (15:35-15:40 until Dec 4; 15:40-15:45 from Dec 7) and MCX.
    def _run_friday_exit_checks() -> None:
        """Friday weekend-risk auto-exit with catch-up semantics (per market class).

        Fires when (class close − _FRIDAY_EXIT_LEAD_MIN) is reached and stays
        eligible for retries until close + _FRIDAY_EXIT_GRACE_MIN minutes.
        The date tracker entry is recorded only AFTER a fully successful sweep,
        so a first-window failure, a partially closed book or a blocked main
        loop is retried instead of silently leaving positions open over the
        weekend. Warns once per (class, day) via Telegram while incomplete.
        """
        now_ist = datetime.now(IST)
        if now_ist.weekday() != 4:  # Friday
            return
        from src.engine.time_guards import get_mcx_close_time, get_nse_fno_close_time
        fno_h, fno_m = get_nse_fno_close_time(now_ist, is_expiring_index=False)
        fno_close_str = f"{fno_h:02d}:{fno_m:02d}"
        friday_classes: tuple[tuple[str, str], ...] = (
            ("NSE_INDEX", fno_close_str),
            ("BSE_INDEX", fno_close_str),
            ("MCX_COMMODITY", "23:30"),
        )
        today_key = now_ist.strftime("%Y-%m-%d")
        for class_key, default_close_t in friday_classes:
            if class_key == "MCX_COMMODITY":
                close_h, close_m = get_mcx_close_time(now_ist)
            else:
                close_h, close_m = map(int, default_close_t.split(":"))
            close_dt = now_ist.replace(
                hour=close_h, minute=close_m, second=0, microsecond=0
            )
            target_dt = close_dt - timedelta(minutes=_FRIDAY_EXIT_LEAD_MIN)
            deadline_dt = close_dt + timedelta(minutes=_FRIDAY_EXIT_GRACE_MIN)
            if not target_dt <= now_ist <= deadline_dt:
                continue

            tracker_key = (class_key, today_key)
            if tracker_key in _friday_exit_tracker:
                continue

            if not _friday_exit_lock.acquire(blocking=False):
                continue  # another worker is already running this sweep
            try:
                if tracker_key in _friday_exit_tracker:
                    continue
                try:
                    completed = exit_all_positions_friday(class_key)
                except Exception as exc:
                    completed = False
                    log.error(
                        "[scheduler] Friday weekend-risk exit raised for %s: %s",
                        class_key,
                        exc,
                    )
                if completed:
                    _friday_exit_tracker.add(tracker_key)
                else:
                    log.warning(
                        "[scheduler] Friday weekend-risk exit for %s incomplete — retrying"
                        " within the close+%d min grace window",
                        class_key,
                        _FRIDAY_EXIT_GRACE_MIN,
                    )
                    if tracker_key not in _friday_exit_alerted:
                        _friday_exit_alerted.add(tracker_key)
                        try:
                            from src.alerts.telegram_dispatcher import send_text

                            send_text(
                                f"⚠️ **Friday Auto-Exit incomplete** | `{class_key}` — weekend "
                                f"risk: some open positions could not be squared off yet. "
                                f"Bot will keep retrying until close "
                                f"+ {_FRIDAY_EXIT_GRACE_MIN} min."
                            )
                        except Exception:
                            pass
            finally:
                _friday_exit_lock.release()

    def _friday_exit_watchdog() -> None:
        """Daemon watchdog: drives the Friday sweep independently of the main
        loop so long-running scans (LLM enrichment, market-close pipelines)
        can never block the weekend-risk square-off."""
        time.sleep(30)  # let scheduler warm-up finish first
        while True:
            try:
                _run_friday_exit_checks()
            except Exception as exc:  # never let the watchdog die
                log.error("[Friday Exit] Watchdog iteration failed: %s", exc)
            time.sleep(20)

    threading.Thread(
        target=_friday_exit_watchdog, daemon=True, name="friday-exit-watchdog"
    ).start()

    cps_monitor_stop = threading.Event()
    try:
        from src.engine.cps_monitor import start_monitor
        start_monitor(cps_monitor_stop)
    except Exception:
        log.exception("[scheduler] Failed to start CPS quote monitor")

    try:
        while True:
            now_ts = time.time()

            now_ist = datetime.fromtimestamp(now_ts, IST)

            if is_scheduler_restart_requested():
                log.info("[scheduler] Restart requested — exiting scheduler loop")
                touch_heartbeat("restart_requested")
                break

            if now_ist.date() > current_date:
                current_date = now_ist.date()
                last_scanned_interval.clear()
                has_done_startup_scan.clear()
                has_logged_closed_pre_open.clear()
                has_logged_closed_post_close.clear()
                _last_eod_report_date = None
                _last_expiry_exit_tracker = {
                    k for k in _last_expiry_exit_tracker if k[1] == str(current_date)
                }
                _expiry_exit_alerted = {
                    k for k in _expiry_exit_alerted if k[1] == str(current_date)
                }
                _friday_exit_tracker = {
                    k for k in _friday_exit_tracker if k[1] == str(current_date)
                }
                _friday_exit_alerted = {
                    k for k in _friday_exit_alerted if k[1] == str(current_date)
                }

                # Check the stored Shoonya session at the day change.
                def _daily_reauth():
                    try:
                        from src.fetchers.shoonya_fetcher import get_shoonya_fetcher
                        fetcher = get_shoonya_fetcher()
                        if fetcher.login():
                            log.info("[scheduler] Daily Shoonya re-auth successful")
                        else:
                            log.warning("[scheduler] Daily Shoonya re-auth failed")
                    except Exception as e:
                        log.debug("[scheduler] Shoonya re-auth skipped: %s", e)
                threading.Thread(target=_daily_reauth, daemon=True, name="daily-reauth").start()

            # ── Daily Holiday Calendar Sync ──
            if _last_holiday_sync_date != current_date:
                _last_holiday_sync_date = current_date
                try:
                    from src.fetchers.nse_holiday_fetcher import get_or_sync_nse_holidays
                    get_or_sync_nse_holidays()
                except Exception as he:
                    log.debug("[scheduler] Daily holiday calendar refresh skipped: %s", he)

            # Weekend/Holiday Alert — dispatches once per day during pre-market window (08:30–09:00 IST)
            # Differentiates full-market closures from partial MCX session holidays (e.g. MCX opening at 17:00 IST).
            if not immediate:
                now_hm = now_ist.strftime("%H:%M")
                is_weekend = now_ist.weekday() >= 5
                # On weekends dispatch at 09:00 IST; on weekdays dispatch during pre-market 08:30-09:00 IST
                alert_time_reached = ("08:30" <= now_hm <= "09:05") if not is_weekend else ("09:00" <= now_hm <= "09:35")
                if alert_time_reached and _sent_market_closed_date != current_date:
                    from config.holidays import is_market_holiday, get_holiday_reason

                    # Check which watched classes trade today
                    # We evaluate both regular market hours and MCX evening session (17:00-23:30 IST)
                    nse_open_today = False
                    mcx_open_today = False

                    midday_test = now_ist.replace(hour=11, minute=0, second=0, microsecond=0)
                    evening_test = now_ist.replace(hour=18, minute=0, second=0, microsecond=0)

                    for s in WATCH_SYMBOLS:
                        s_class = get_symbol_class(s)
                        _, _, days = market_window(s)
                        if now_ist.weekday() in days:
                            if s_class in ("NSE_INDEX", "BSE_INDEX", "NSE_EQUITY", "BSE_EQUITY"):
                                if not is_market_holiday(s, midday_test):
                                    nse_open_today = True
                            elif s_class in ("MCX_COMMODITY", "MCX_AGRI"):
                                if not is_market_holiday(s, midday_test) or not is_market_holiday(s, evening_test):
                                    mcx_open_today = True

                    if not nse_open_today and not mcx_open_today:
                        _sent_market_closed_date = current_date
                        h_reason = get_holiday_reason("NIFTY", now_ist) or get_holiday_reason("NATURALGAS", now_ist)
                        desc_str = f"market holiday ({h_reason})" if h_reason else "weekend"
                        log.info("[scheduler] Today is a %s. All markets are closed today.", desc_str)
                        try:
                            from src.alerts.telegram_dispatcher import send_text
                            send_text(
                                f"ℹ️ **Markets Closed** | Today is a {desc_str}. All scheduled scans are suspended. (To force a scan, run with `--now` or `--once`.)"
                            )
                        except Exception as e:
                            log.warning("[scheduler] Failed to send market closed Telegram alert: %s", e)
                    elif not nse_open_today and mcx_open_today:
                        # Partial holiday: NSE/BSE closed, but MCX opens in the evening
                        _sent_market_closed_date = current_date
                        h_reason = get_holiday_reason("NIFTY", now_ist) or "Exchange Holiday"
                        log.info(
                            "[scheduler] Today is %s for NSE/BSE. MCX commodity trading opens at 17:00 IST.",
                            h_reason,
                        )
                        try:
                            from src.alerts.telegram_dispatcher import send_text
                            send_text(
                                f"ℹ️ **Markets Notice** | Today is a market holiday for NSE/BSE ({h_reason}).\n\n"
                                f"• **NSE/BSE (NIFTY/BANKNIFTY/SENSEX):** Closed all day.\n"
                                f"• **MCX (NATURALGAS):** Morning session closed. **Evening session opens at 17:00 IST**.\n\n"
                                f"_Scheduled MCX commodity scans will commence automatically at 17:00 IST._"
                            )
                        except Exception as e:
                            log.warning("[scheduler] Failed to send partial holiday Telegram alert: %s", e)

            # ── Monday Weightage Refresh ──
            # Only trigger once every Monday; skip if already updated today
            if now_ist.weekday() == 0 and _last_weights_refresh_date != current_date:
                from src.engine.index_weights import is_index_weights_updated_today
                if is_index_weights_updated_today(current_date):
                    _last_weights_refresh_date = current_date
                    log.debug("[scheduler] Weekly index weights already updated today (%s). Skipping refresh.", current_date)
                else:
                    _last_weights_refresh_date = current_date
                    log.info("[scheduler] Triggering weekly index weights refresh (Monday)")
                    try:
                        from src.engine.index_weights import refresh_index_weights_async
                        refresh_index_weights_async(force=False)
                    except Exception as exc:
                        log.error("[scheduler] Index weights refresh trigger exception: %s", exc)

            # Check the manually authorized Kite session before MCX and NSE open.
            if now_ist.weekday() < 5:
                now_time_str = now_ist.strftime("%H:%M")
                if "08:45" <= now_time_str < "09:15" and _last_kite_premarket_date != current_date:
                    _last_kite_premarket_date = current_date
                    threading.Thread(
                        target=_run_kite_premarket_tasks,
                        args=(current_date.isoformat(), now_time_str),
                        daemon=True,
                        name="kite-premarket-readiness",
                    ).start()

            # ── Post-market: FII/DII Data Fetch at 19:15 IST (Mon-Fri) ──
            if now_ist.weekday() < 5:
                now_time_str = now_ist.strftime("%H:%M")
                if "16:00" <= now_time_str <= "16:15" and _last_eod_report_date != current_date:
                    _last_eod_report_date = current_date
                    log.info(
                        "[scheduler] Triggering EOD Macro Report generation (16:00 IST / 4:00 PM)"
                    )
                    try:
                        from src.engine.eod_report_generator import generate_eod_macro_report

                        threading.Thread(
                            target=generate_eod_macro_report,
                            daemon=True,
                            name="eod-report-generator",
                        ).start()
                    except Exception as exc:
                        log.error("[scheduler] EOD Macro Report generator exception: %s", exc)

                if "19:15" <= now_time_str <= "20:00" and _last_fii_fetch_date != current_date:
                    _last_fii_fetch_date = current_date
                    log.info(
                        "[scheduler] Triggering FII/DII positioning fetch (19:15 IST)"
                    )
                    try:
                        from src.fetchers.nse_archive_fetcher import (
                            fetch_and_store_fii_positioning,
                        )

                        threading.Thread(
                            target=fetch_and_store_fii_positioning,
                            daemon=True,
                            name="fii-fetcher",
                        ).start()
                    except Exception as exc:
                        log.error("[scheduler] FII/DII fetcher exception: %s", exc)

            # Friday Weekend Risk Auto-Exits.
            # Catch-up semantics + success-only tracking live in _run_friday_exit_checks(),
            # which is also driven by the dedicated "friday-exit-watchdog" thread so a
            # blocked main loop can never miss the 15:35/23:25 IST square-off windows.
            _run_friday_exit_checks()

            # Expiry Day Auto-Exits (1 min before market closing time for current expiry positions).
            # Catch-up semantics + success-only tracking live in _run_expiry_exit_checks(), which
            # is also driven by the dedicated "expiry-exit-watchdog" thread so a blocked main loop
            # (long LLM scans / market-close pipelines) can never miss the square-off window.
            _run_expiry_exit_checks()

            # Mandatory Daily Market-Close Final Scan (15:38 IST for NSE/BSE, 23:30 IST for MCX)
            # Guaranteed to run regardless of configured scan frequency (5m, 15m, 30m, 1H).
            # Scheduled 2 minutes before exchange close to allow an order execution window for adjustments.
            _maybe_market_close_scan(
                now_ist=now_ist,
                immediate=immediate,
                close_tracker=_last_market_close_scan_tracker,
                current_date=str(current_date),
            )

            # Re-check expiry exits with a fresh wall-clock time right after the
            # (potentially long, blocking) market-close scan pipelines return, so
            # expiring trades are still squared off even if the scan overran the
            # 1-minute trigger window.
            _run_expiry_exit_checks()

            # 1. Full Scan Loop per market class
            import math

            for class_key in MARKET_WINDOWS:
                class_symbols = [
                    s for s in WATCH_SYMBOLS if get_symbol_class(s) == class_key
                ]
                if not class_symbols:
                    continue

                open_t, close_t, days = MARKET_WINDOWS[class_key]
                if class_key in ("NSE_INDEX", "BSE_INDEX", "NFO"):
                    from src.engine.time_guards import get_nse_fno_close_time
                    ch, cm = get_nse_fno_close_time(now_ist, is_expiring_index=False)
                    close_t = f"{ch:02d}:{cm:02d}"
                from config.holidays import is_market_holiday
                if not immediate and (now_ist.weekday() not in days or all(is_market_holiday(s, now_ist) for s in class_symbols)):
                    continue
                open_h, open_m = map(int, open_t.split(":"))
                market_open_time = now_ist.replace(
                    hour=open_h, minute=open_m, second=0, microsecond=0
                )

                delta_minutes = (now_ist - market_open_time).total_seconds() / 60.0
                if not immediate and delta_minutes < 0:
                    if not has_logged_closed_pre_open.get(class_key, False):
                        log.info(
                            "[%s] Market is closed (opens at %s IST). Scheduler waiting for market open.",
                            class_key,
                            open_t,
                        )
                        has_logged_closed_pre_open[class_key] = True
                    continue

                import datetime as dt_mod

                now_time = now_ist.time()
                if not immediate:
                    # Post-close guard: once the session is over, do not track or
                    # scan off-market intervals — saves scan duration until next open.
                    close_h, close_m = map(int, close_t.split(":"))
                    if now_time > dt_mod.time(close_h, close_m):
                        if not has_logged_closed_post_close.get(class_key, False):
                            log.info(
                                "[%s] Market closed (after %s IST). Scheduler will resume next session.",
                                class_key,
                                close_t,
                            )
                            has_logged_closed_post_close[class_key] = True
                        continue

                if class_key == "MCX_COMMODITY":
                    interval_min = get_scan_frequency_mcx()
                else:
                    interval_min = get_scan_frequency_nse()

                current_interval_idx = math.floor(delta_minutes / interval_min)
                should_scan = False

                if last_scanned_interval.get(class_key, -1) < current_interval_idx:
                    data_available = _latest_interval_data_available(class_key, current_interval_idx, interval_min, market_open_time)

                    if not data_available:
                        attempts = _scan_attempts.get((class_key, current_interval_idx), 0)
                        last_attempt = _last_scan_attempt_time.get(class_key, 0.0)
                        # First attempt (attempts == 0) triggers immediately at interval boundary.
                        # Subsequent retries use a 30s debounce.
                        if attempts < 3 and (attempts == 0 or (time.time() - last_attempt >= 30.0)):
                            should_scan = True
                            _scan_attempts[(class_key, current_interval_idx)] = attempts + 1
                            _last_scan_attempt_time[class_key] = time.time()
                    else:
                        last_scanned_interval[class_key] = max(
                            last_scanned_interval.get(class_key, -1),
                            current_interval_idx
                        )
                        try:
                            from src.models.schema import save_persisted_scan_progress
                            save_persisted_scan_progress(class_key, current_date.strftime("%Y-%m-%d"), last_interval_idx=last_scanned_interval[class_key])
                        except Exception as exc_p:
                            log.debug("Failed to persist scan progress for %s: %s", class_key, exc_p)

                if should_scan:
                    cycle_start = time.time()
                    log.info(
                        "Triggering scan for %s (interval idx: %d, time since open: %.1f min)",
                        class_key,
                        current_interval_idx,
                        delta_minutes,
                    )

                    scan_executed = [False]

                    def run_all():
                        if _guarded_run(class_key):
                            scan_executed[0] = True
                        if class_key == "MCX_COMMODITY":
                            _run_dhan_naturalgas_scrape()

                    success = run_with_timeout(run_all, timeout=600)
                    if not success:
                        try:
                            from src.alerts.telegram_dispatcher import send_text

                            send_text(
                                f"⚠️ **NSEBOT ALERT**: Scheduler scan loop timed out/hung after 5 minutes for {class_key}. Watchdog bypassed it."
                            )
                        except Exception:
                            pass
                    elapsed = time.time() - cycle_start
                    log.debug(
                        "Full scan cycle completed for %s in %.1fs (success=%s)",
                        class_key,
                        elapsed,
                        success,
                    )
                    if success and scan_executed[0]:
                        last_scanned_interval[class_key] = max(
                            last_scanned_interval.get(class_key, -1),
                            current_interval_idx,
                        )
                        try:
                            from src.models.schema import save_persisted_scan_progress
                            save_persisted_scan_progress(class_key, current_date.strftime("%Y-%m-%d"), last_interval_idx=last_scanned_interval[class_key])
                        except Exception as exc_p:
                            log.debug("Failed to persist scan progress for %s: %s", class_key, exc_p)

                # ── Catch-up: run scans for missed intervals ──
                if not should_scan and last_scanned_interval.get(class_key, -1) >= 0:
                    missed = _find_missed_intervals(class_key, current_interval_idx, interval_min, market_open_time, last_scanned_interval)
                    if missed:
                        log.info(
                            "[catchup] %s has %d missed interval(s): %s",
                            class_key,
                            len(missed),
                            missed,
                        )
                        for missed_idx in missed:
                            _run_catchup_scan(class_key, missed_idx, interval_min, market_open_time, last_scanned_interval)

            # 2a. L3: Kite Position Sync Loop (every 15 minutes)
            if time.time() - last_kite_sync_refresh >= _KITE_POSITION_SYNC_INTERVAL:
                last_kite_sync_refresh = time.time()

                def _sync_kite_positions():
                    try:
                        from config.runtime_config import is_broker_trade_enabled
                        if not is_broker_trade_enabled():
                            return
                        from config.symbol_classes import is_market_open
                        from config.holidays import is_market_holiday
                        from config.settings import WATCH_SYMBOLS
                        from datetime import datetime, timezone, timedelta
                        now_ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
                        if not any(is_market_open(s, now_ist) and not is_market_holiday(s, now_ist) for s in WATCH_SYMBOLS):
                            log.debug("[scheduler] Market is closed or holiday for all symbols — skipping Kite position sync")
                            return
                        from src.engine.live_trading import sync_direct_kite_positions

                        sync_direct_kite_positions()
                    except Exception as exc:
                        log.warning("[scheduler] Kite position sync failed: %s", exc)

                threading.Thread(
                    target=_sync_kite_positions, daemon=True, name="kite-position-sync"
                ).start()

            # 2b. Live CMP Refresh Loop (every 15 minutes)
            if time.time() - last_cmp_refresh >= 900:
                cycle_start = time.time()
                success = run_with_timeout(_update_live_cmps, timeout=120)
                elapsed = time.time() - cycle_start
                last_cmp_refresh = time.time()
                if elapsed > 0.5:
                    log.debug(
                        "Live CMP refresh completed in %.1fs (success=%s)",
                        elapsed,
                        success,
                    )

            # 3. Instrument cache periodic refresh (every 4 hours)
            if (
                time.time() - last_instrument_cache_refresh
                >= _INSTRUMENT_CACHE_REFRESH_INTERVAL
            ):
                last_instrument_cache_refresh = time.time()

                def _refresh_cache():
                    try:
                        from src.engine.live_trading import get_kite_client
                        from src.engine.symbol_resolver import (
                            fetch_and_cache_instruments,
                        )

                        kite = get_kite_client()
                        if kite:
                            log.info("[scheduler] Periodic instrument cache refresh...")
                            fetch_and_cache_instruments(kite)
                    except Exception as exc:
                        log.warning(
                            "[scheduler] Periodic instrument cache refresh failed: %s",
                            exc,
                        )

                threading.Thread(
                    target=_refresh_cache, daemon=True, name="instrument-cache-periodic"
                ).start()

            # 4. Phase 2: Weekly ML Training Job (Sunday 2 AM IST)
            # AI_INTELLIGENCE_ROADMAP_v3.0 — Event-driven triggers are handled
            # separately in pipeline.py via on_trade_closed(). This is the weekly
            # fallback as a safety net.
            current_week = now_ist.isocalendar()[1]  # ISO week number
            is_sunday = now_ist.weekday() == 6  # 0=Monday, 6=Sunday
            is_2am = 2 <= now_ist.hour < 3  # 2:00-2:59 AM IST
            if is_sunday and is_2am and _last_ml_training_week != current_week:
                _last_ml_training_week = current_week
                log.info(
                    "[scheduler] Phase 2: Weekly ML training job triggered (Sunday 2 AM IST)"
                )

                def _run_weekly_ml_training():
                    try:
                        from src.scheduler.ml_training_job import run_weekly_training

                        run_weekly_training()
                    except Exception as exc:
                        log.warning("[scheduler] Weekly ML training failed: %s", exc)

                threading.Thread(
                    target=_run_weekly_ml_training,
                    daemon=True,
                    name="ml-training-weekly",
                ).start()

            # 5. EIA Report Job (2 min post-announcement + retry/backfill until recalibrated)
            if now_ist.weekday() in (2, 3, 4) and (time.time() - _last_ff_warm_ts) >= 3600.0:
                _last_ff_warm_ts = time.time()
                def _warm_ff():
                    try:
                        from src.fetchers.eia_consensus_fetcher import fetch_eia_weekly_data
                        fetch_eia_weekly_data()
                    except Exception:
                        pass
                threading.Thread(target=_warm_ff, daemon=True, name="eia-ff-warm").start()

            from src.engine.time_guards import get_eia_schedule
            eia_sched = get_eia_schedule(now_ist)
            if _should_run_eia_recalibration(now_ist, eia_sched, _last_eia_retry_ts):
                _last_eia_retry_ts = time.time()
                _last_eia_run_date = current_date
                log.info(
                    "[scheduler] EIA Report Job triggered (%s | target=%s)",
                    now_ist.strftime("%A %H:%M IST"),
                    eia_sched.get("report_date"),
                )

                def _run_eia_analyzer():
                    try:
                        from src.fetchers.eia_consensus_fetcher import fetch_and_store_eia_consensus
                        fetch_and_store_eia_consensus()
                        from src.engine.eia_analyzer import analyze_eia_report
                        analyze_eia_report()
                    except Exception as exc:
                        log.warning("[scheduler] EIA Report analyzer failed: %s", exc)

                threading.Thread(
                    target=_run_eia_analyzer, daemon=True, name="eia-analyzer"
                ).start()

            # 6. Daily Telegram Backup (Runs at 23:56 PM IST, Mon-Fri only; skip Sat-Sun)
            is_weekday = now_ist.weekday() < 5
            is_1156pm = now_ist.hour == 23 and now_ist.minute == 56
            if is_weekday and is_1156pm and _last_backup_date != current_date:
                _last_backup_date = current_date
                log.info(
                    "[scheduler] Daily Telegram database backup triggered (23:56 PM IST, %s)",
                    now_ist.strftime("%A"),
                )

                def _run_telegram_backup():
                    try:
                        from src.utils.gdrive_backup import backup_db_to_telegram

                        backup_db_to_telegram()
                    except Exception as exc:
                        log.warning(
                            "[scheduler] Daily Telegram database backup failed: %s", exc
                        )

                threading.Thread(
                    target=_run_telegram_backup, daemon=True, name="telegram-backup"
                ).start()

            # 6b. Nightly Trade Autopsy (Runs at autopsy_time_ist, default 23:45 IST)
            from config.runtime_config import load_runtime_config
            rconf = load_runtime_config()
            autopsy_time = rconf.get("autopsy_time_ist", "23:45")
            try:
                autopsy_hour, autopsy_minute = map(int, autopsy_time.split(":"))
                is_autopsy_time = now_ist.hour == autopsy_hour and now_ist.minute == autopsy_minute
            except Exception:
                is_autopsy_time = now_ist.hour == 23 and now_ist.minute == 45

            if is_autopsy_time and _last_autopsy_date != current_date:
                _last_autopsy_date = current_date
                log.info(
                    "[scheduler] Nightly trade autopsy triggered (%s IST)", autopsy_time
                )

                def _run_autopsy():
                    try:
                        from src.engine.autopsy_writer import run_nightly_autopsy

                        run_nightly_autopsy()
                    except Exception as exc:
                        log.warning(
                            "[scheduler] Nightly trade autopsy failed: %s", exc
                        )

                threading.Thread(
                    target=_run_autopsy, daemon=True, name="autopsy-writer"
                ).start()

            # Reconcile IOC orders and check CPS stops even without a fresh option-chain scan.
            if time.time() - last_cps_check >= 30:
                last_cps_check = time.time()
                from src.engine.conditional_premium_strangle import run_cycle

                threading.Thread(target=run_cycle, daemon=True, name="cps-position-check").start()

            # 7. Live Positions & Natural Gas Exit Check Loop (Runs every 900 seconds)
            if time.time() - last_ng_exit_check >= 900:
                last_ng_exit_check = time.time()

                def _run_fast_exits():
                    # Check all open live positions and multileg books across all symbols every 15 minutes
                    try:
                        from src.engine.live_trading import check_all_live_exits_every_2_min
                        check_all_live_exits_every_2_min()
                    except Exception as exc:
                        log.warning("[scheduler] Live positions exit check failed: %s", exc)

                    try:
                        from src.engine.ng_parity_strategy import (
                            check_ng_parity_exits_every_2_min,
                        )

                        check_ng_parity_exits_every_2_min()

                        from src.engine.ng_eia_strategy import (
                            check_ng_eia_exits_every_2_min,
                        )

                        check_ng_eia_exits_every_2_min()

                        from src.engine.ng_momentum_strategy import (
                            check_ng_weekend_flat,
                        )

                        check_ng_weekend_flat()
                    except Exception as exc:
                        log.warning("[scheduler] NG exits check failed: %s", exc)

                threading.Thread(
                    target=_run_fast_exits, daemon=True, name="fast-exits-check"
                ).start()

            # 8. EIA Pre-Print Force Close (20 min prior to release, DST-aware & holiday-aware)
            if eia_sched["is_today"]:
                eia_h = eia_sched["release_hour"]
                eia_m = eia_sched["release_minute"]
                pre_mins = (eia_h * 60 + eia_m) - 20
                if (
                    (now_ist.hour * 60 + now_ist.minute) == pre_mins
                    and last_ng_eia_pre_print_close_date != current_date
                ):
                    last_ng_eia_pre_print_close_date = current_date
                    log.info(
                        "[scheduler] EIA Pre-Print Force Close triggered (%s %02d:%02d IST)",
                        eia_sched["release_day_name"],
                        pre_mins // 60,
                        pre_mins % 60,
                    )
                    try:
                        from src.engine.ng_eia_strategy import force_close_eia_pre_print

                        force_close_eia_pre_print()
                    except Exception as e:
                        log.error("[scheduler] EIA pre-print force close failed: %s", e)

            # 9. EIA Consensus Scraper (at announcement time, DST-aware & holiday-aware)
            if eia_sched["is_today"]:
                eia_h = eia_sched["release_hour"]
                eia_m = eia_sched["release_minute"]
                if (
                    (now_ist.hour, now_ist.minute) == (eia_h, eia_m)
                    and last_ng_eia_consensus_fetch_date != current_date
                ):
                    last_ng_eia_consensus_fetch_date = current_date
                    log.info(
                        "[scheduler] EIA Consensus Scraper Job triggered (%s %02d:%02d IST)",
                        eia_sched["release_day_name"],
                        eia_h,
                        eia_m,
                    )

                    def _run_eia_fetch():
                        try:
                            from src.fetchers.eia_consensus_fetcher import (
                                fetch_and_store_eia_consensus,
                            )

                            fetch_and_store_eia_consensus()
                        except Exception as exc:
                            log.warning(
                                "[scheduler] EIA consensus fetch failed: %s", exc
                            )

                    threading.Thread(
                        target=_run_eia_fetch, daemon=True, name="eia-consensus-fetch"
                    ).start()

            # 10. Weather Intelligence (3x daily: 10:00, 16:00, 22:00 IST)
            if _should_run_weather(now_ist):
                log.info("[scheduler] Weather Intelligence Job triggered (%s)", now_ist.strftime("%H:%M IST"))

                def _run_weather_fetch():
                    try:
                        from src.fetchers.weather_fetcher import fetch_weather_run, store_weather_run

                        run = fetch_weather_run()
                        store_weather_run(run)
                    except Exception as exc:
                        log.warning("[scheduler] Weather fetch failed: %s", exc)

                threading.Thread(
                    target=_run_weather_fetch, daemon=True, name="weather-fetch"
                ).start()

            # ── OPS Agent: heartbeat + health stamps ────────────────────────
            try:
                touch_heartbeat(f"interval_idx={current_interval_idx if 'current_interval_idx' in dir() else '?'}")
                from src.models.schema import stamp_health, stamp_open_positions
                stamp_health("db_write", "OK", "commit succeeded")
                stamp_open_positions()
                # Auto-heal transient telegram_send errors if idle > 30m without new failures
                try:
                    from src.models.schema import read_health_state
                    for h in read_health_state():
                        if h.get("key") == "telegram_send" and h.get("status") in ("DOWN", "DEGRADED"):
                            ts_str = h.get("updated_at", "")
                            if ts_str:
                                dt = datetime.fromisoformat(ts_str)
                                if dt.tzinfo is None:
                                    dt = dt.replace(tzinfo=IST)
                                if (datetime.now(IST) - dt).total_seconds() > 1800:
                                    stamp_health("telegram_send", "OK", "Idle (subsequent scans OK)")
                except Exception:
                    pass
            except Exception:
                pass

            # Sleep in short increments to remain responsive to intervals and changes

            time.sleep(10)
    except (KeyboardInterrupt, SystemExit):
        try:
            from src.alerts.telegram_dispatcher import stop_telegram_command_listener

            stop_telegram_command_listener()
        except Exception:
            pass
        try:
            if _stockfut_scheduler and _stockfut_scheduler.running:
                _stockfut_scheduler.shutdown(wait=False)
                log.info("[scheduler] Stock Futures APScheduler shut down")
        except Exception:
            pass
    finally:
        cps_monitor_stop.set()
    log.info("Scheduler stopped")
