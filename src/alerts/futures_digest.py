"""Stock Futures Telegram Digest & Alerting.

Dispatches high-density, professional Telegram summaries:
- 19:35 IST: EOD Watchlist Summary (Top ARMED candidates, Regime, Net Skew)
- 09:35 IST: Morning Execution Summary (Fills, Rejections, Portfolio State)
- Event alerts: SL hit, T1 hit, T2 hit, Breaker/Risk Halt trips.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

import pytz

from src.alerts.digest import _esc
from src.alerts.telegram_dispatcher import send_text

log = logging.getLogger("stockfut.digest")
_IST = pytz.timezone("Asia/Kolkata")


def build_eod_watchlist_digest(
    date_str: str,
    regime: str,
    watchlist: List[Dict[str, Any]],
) -> str:
    """Format the 19:35 IST EOD Watchlist Telegram digest."""
    armed = [w for w in watchlist if w.get("status") == "ARMED"]
    lines = [
        f"🎯 *STOCK FUTURES EOD WATCHLIST* | {date_str}",
        f"📊 *Regime:* `{regime}` | *ARMED:* {len(armed)}/{len(watchlist)}",
        "──────────────────────────",
    ]

    if not armed:
        lines.append("_No ARMED setups qualified for tomorrow's 09:30 open._")
    else:
        # Show top 5 armed sorted by score
        sorted_armed = sorted(armed, key=lambda x: x.get("score", 0), reverse=True)[:5]
        for row in sorted_armed:
            sym = row.get("symbol", "")
            direction = row.get("direction", "")
            icon = "🟢" if direction == "LONG" else "🔴"
            setup = row.get("setup", "")
            score = row.get("score", 0)
            entry = row.get("trigger_price", 0.0)
            sl = row.get("sl_price", 0.0)
            t1 = row.get("t1_price", 0.0)
            risk = row.get("risk_per_lot", 0.0)
            lot = row.get("lot_size", 0)
            lots = row.get("lots", 0)
            lots_str = f"Lots: {lots} (Size: {lot})" if lots else f"Lot Size: {lot}"

            lines.append(
                f"{icon} *{sym}* ({direction} • {setup}) [Score {score}/100]\n"
                f"   Entry: ₹{entry:.2f} | SL: ₹{sl:.2f} | T1: ₹{t1:.2f}\n"
                f"   {lots_str} | Risk/Lot: ₹{risk:,.0f}"
            )

    lines.append("──────────────────────────")
    lines.append("⚡ _Execution scheduled at 09:30 IST via marketable limit orders._")
    return "\n".join(lines)


def build_morning_execution_digest(
    date_str: str,
    fills: List[Dict[str, Any]],
    rejections: List[Dict[str, Any]],
    open_trades: List[Dict[str, Any]],
    window_label: str = "09:30 IST",
) -> str:
    """Format the 09:30 / 12:20 IST Execution Telegram digest."""
    title = "STOCK FUTURES MIDDAY RETRY" if "12:20" in window_label else "STOCK FUTURES MORNING EXECUTION"
    lines = [
        f"⚡ *{title}* | {date_str} {window_label}",
        f"💼 *Active Portfolio:* {len(open_trades)}/6 open positions",
        "──────────────────────────",
    ]

    if fills:
        lines.append(f"*FILLED ENTRIES ({len(fills)}):*")
        for f in fills:
            sym = f.get("tradingsymbol", f.get("symbol", ""))
            side = f.get("direction", "")
            icon = "🟢" if side == "LONG" else "🔴"
            lots = f.get("lots", 0)
            req_lots = f.get("requested_lots")
            lots_label = f"{lots}/{req_lots} lots" if (req_lots and lots < req_lots) else f"{lots} lots"
            px = f.get("entry_price", 0.0)
            sl = f.get("sl_price", 0.0)
            t1 = f.get("t1_price", 0.0)
            mode = str(f.get("mode") or "").upper()
            mode_tag = f" [{mode}]" if mode else ""
            lines.append(
                f"  {icon} *{sym}*{mode_tag} {side} {lots_label} @ ₹{px:.2f} (SL: ₹{sl:.2f}, T1: ₹{t1:.2f})"
            )
    else:
        lines.append("_No new entries filled this morning._")

    if rejections:
        lines.append("\n*SKIPPED / REJECTED:*")
        for r in rejections:
            sym = r.get("symbol", "")
            reason = r.get("reason", "UNKNOWN")
            lines.append(f"  ⚠️ *{sym}*: `{reason}`")

    lines.append("──────────────────────────")
    return "\n".join(lines)


def build_trade_event_digest(
    event_type: str,
    trade: Dict[str, Any],
    detail: str = "",
) -> str:
    """Format real-time trade event alerts (SL hit, T1 hit, T2 hit, Breaker trip)."""
    sym = trade.get("tradingsymbol", trade.get("symbol", "STOCKFUT"))
    side = trade.get("direction", "")
    pnl = trade.get("realized_pnl", 0.0)
    pnl_str = f"+₹{pnl:,.0f}" if pnl >= 0 else f"-₹{abs(pnl):,.0f}"

    if event_type == "SL_HIT":
        return (
            f"🛑 *STOCK FUTURES STOP LOSS HIT*\n"
            f"*{sym}* {side} position stopped out.\n"
            f"Exit: ₹{trade.get('exit_price', 0.0):.2f} | Realized P&L: *{pnl_str}*\n"
            f"Reason: {detail or 'Hard SL breach'}"
        )
    elif event_type == "T1_HIT":
        return (
            f"🎯 *STOCK FUTURES TARGET 1 HIT*\n"
            f"*{sym}* {side} reached Target 1 (1.6R+).\n"
            f"Partial exit (50% lots) locked | Realized P&L: *{pnl_str}*\n"
            f"Runner stop moved to entry − 0.25x ATR."
        )
    elif event_type == "T2_HIT":
        return (
            f"🏆 *STOCK FUTURES TARGET 2 (FINAL EXIT)*\n"
            f"*{sym}* {side} runner reached final target.\n"
            f"Position fully closed | Total Realized P&L: *{pnl_str}*"
        )
    elif event_type == "BREAKER_TRIP":
        return (
            f"🚨 *STOCK FUTURES CIRCUIT BREAKER TRIPPED*\n"
            f"*Cause:* `{detail}`\n"
            f"Trading system HALTED. No new entries permitted."
        )
    else:
        return (
            f"ℹ️ *STOCK FUTURES EVENT: {event_type}*\n"
            f"*{sym}*: {detail}"
        )


def send_eod_watchlist_alert(
    date_str: str,
    regime: str,
    watchlist: List[Dict[str, Any]],
) -> bool:
    """Dispatch EOD watchlist alert via Telegram."""
    try:
        text = build_eod_watchlist_digest(date_str, regime, watchlist)
        return send_text(text)
    except Exception as e:
        log.error("Failed to dispatch EOD watchlist alert: %s", e)
        return False


def send_morning_execution_alert(
    date_str: str,
    fills: List[Dict[str, Any]],
    rejections: List[Dict[str, Any]],
    open_trades: List[Dict[str, Any]],
    window_label: str = "09:30 IST",
) -> bool:
    """Dispatch execution alert via Telegram."""
    try:
        text = build_morning_execution_digest(
            date_str, fills, rejections, open_trades, window_label=window_label
        )
        return send_text(text)
    except Exception as e:
        log.error("Failed to dispatch morning execution alert: %s", e)
        return False


def send_trade_event_alert(
    event_type: str,
    trade: Dict[str, Any],
    detail: str = "",
) -> bool:
    """Dispatch trade event alert via Telegram."""
    try:
        text = build_trade_event_digest(event_type, trade, detail)
        return send_text(text)
    except Exception as e:
        log.error("Failed to dispatch trade event alert: %s", e)
        return False
