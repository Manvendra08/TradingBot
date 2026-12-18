"""Stock Futures Portfolio Risk Engine.
Implements Section 5:
- Max open positions (default 6) / per sector (default 2)
- Net directional notional <= 60% of allocated equity
- Gross notional <= 2x capital
- Gap stress test: 5% adverse gap on open positions + candidate <= 6% of capital
- Margin headroom >= 5% free
- Daily loss limit (2% of equity, realized + unrealized)
- Weekly loss limit (4% of equity)
- Consecutive losses breaker (3 consecutive losses)
- Drawdown kill switch (8% from equity peak) with persisted halt flag
"""

from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4

from config.stockfut_loader import load_stockfut_config
from src.models.schema import log_stockfut_decision

log = logging.getLogger("stockfut.risk")

HALT_STATE_FILE = Path("data/stockfut_halt.json")
_MODES = ("LIVE", "SHADOW", "PAPER")
_GAP_STRESS_MOVE = 0.05


def _mode_halt_path(mode: str) -> Path:
    return HALT_STATE_FILE.with_name(f"{HALT_STATE_FILE.stem}_{mode.lower()}{HALT_STATE_FILE.suffix}")


def _read_halt_state(path: Path) -> dict[str, Any]:
    try:
        with path.open(encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("halted"), bool)
        or not isinstance(data.get("reason", ""), str)
        or not isinstance(data.get("reset_token", ""), str)
    ):
        raise ValueError(f"Invalid StockFut halt state in {path}")
    return data


def _active_mode_halt(mode: str, reset_token: str) -> str | None:
    data = _read_halt_state(_mode_halt_path(mode))
    if data.get("halted") and data.get("reset_token", "") == reset_token:
        return data.get("reason") or "DRAWDOWN_KILL_SWITCH_BREACHED"
    return None


def is_halted(mode: str | None = None) -> Tuple[bool, str]:
    """Read the manual halt and the selected mode's drawdown latch."""
    mode = str(mode).upper() if mode is not None else None
    if mode is not None and mode not in _MODES:
        return True, "INVALID_STOCKFUT_MODE"
    try:
        state = _read_halt_state(HALT_STATE_FILE)
        if state.get("halted"):
            return True, state.get("reason") or "HALTED_BY_KILL_SWITCH"
        for execution_mode in (mode,) if mode else _MODES:
            reason = _active_mode_halt(execution_mode, state.get("reset_token", ""))
            if reason:
                return True, reason if mode else f"{execution_mode}: {reason}"
    except (OSError, ValueError):
        log.exception("Unable to read StockFut halt state")
        return True, "HALT_STATE_UNAVAILABLE"
    return False, "ACTIVE"


def _write_halt_state(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temporary_path = Path(handle.name)
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _audit_halt(payload: dict[str, Any]) -> None:
    try:
        log_stockfut_decision(kind="HALT_STATE_CHANGE", symbol="SYSTEM", payload=payload)
    except Exception:
        log.exception("Unable to audit persisted StockFut halt")
    log.warning("Stock futures halt state changed: %s", payload)


def set_halt(halted: bool, reason: str = "") -> None:
    """Set the manual pause flag or resume all modes."""
    payload = {"halted": halted, "reason": reason}
    if halted:
        reset_token = _read_halt_state(HALT_STATE_FILE).get("reset_token", "")
    else:
        # A single atomic write invalidates all latches from before this resume.
        reset_token = uuid4().hex
    _write_halt_state(HALT_STATE_FILE, {**payload, "reset_token": reset_token})
    _audit_halt(payload)


def check_entry(
    candidate: Dict[str, Any],
    open_positions: List[Dict[str, Any]],
    equity: float,
    cfg: Optional[Dict[str, Any]] = None,
    free_margin_pct: Optional[float] = None,
    sector_map: Optional[Dict[str, str]] = None,
    require_margin_data: bool = False,
    *,
    mode: str | None = None,
    respect_halts: bool = True,
) -> Tuple[bool, str]:
    """
    Evaluate portfolio risk gates before executing a new entry.
    Returns (True, "OK") or (False, "<reason>").
    """
    config = cfg or load_stockfut_config()

    # 0. Kill switch halt check
    if respect_halts:
        halted, halt_reason = is_halted(mode)
        if halted:
            return False, f"SYSTEM_HALTED: {halt_reason}"
    if not math.isfinite(equity) or equity <= 0:
        return False, "INVALID_RISK_EQUITY"

    max_open = int(config.get("max_open_positions", 6))
    max_per_sector = int(config.get("max_positions_per_sector", 2))
    max_net_pct = float(config.get("max_net_directional_pct", 0.60))
    max_gross_mult = float(config.get("max_gross_notional_mult", 2.0))
    gap_stress_cap_pct = float(config.get("gap_stress_loss_cap_pct", 0.06))
    margin_min_pct = float(config.get("margin_headroom_min_pct", 0.05))

    # 1. Max positions
    if len(open_positions) >= max_open:
        return False, f"MAX_POSITIONS_REACHED ({len(open_positions)} >= {max_open})"

    # 2. Sector concentration
    c_symbol = candidate.get("symbol", "").upper()
    c_sector = (sector_map or {}).get(c_symbol, "UNKNOWN")
    if c_sector != "UNKNOWN":
        sector_count = 0
        for pos in open_positions:
            pos_sym = pos.get("symbol", "").upper()
            pos_sec = (sector_map or {}).get(pos_sym, "UNKNOWN")
            if pos_sec == c_sector:
                sector_count += 1
        if sector_count >= max_per_sector:
            return False, f"SECTOR_LIMIT_REACHED ({sector_count} in {c_sector} >= {max_per_sector})"

    # 3. Notional calculations
    c_side = candidate.get("side", "LONG").upper()
    c_lots = int(candidate.get("lots", 2))
    c_lot_size = int(candidate.get("lot_size", 1))
    c_price = float(candidate.get("entry_price", candidate.get("planned_entry", 0.0)))
    c_notional = c_lots * c_lot_size * c_price

    long_notional = c_notional if c_side in ("LONG", "BUY") else 0.0
    short_notional = c_notional if c_side in ("SHORT", "SELL") else 0.0

    for pos in open_positions:
        p_side = str(pos.get("side", "LONG")).upper()
        p_qty = int(pos.get("remaining_qty", pos.get("lots", 1) * pos.get("lot_size", 1)))
        p_price = float(pos.get("entry_price", 0.0))
        notional = p_qty * p_price
        if p_side in ("LONG", "BUY"):
            long_notional += notional
        else:
            short_notional += notional

    total_gross = long_notional + short_notional

    # Gross notional cap
    gross_cap = max_gross_mult * equity
    if total_gross > gross_cap:
        return False, f"GROSS_NOTIONAL_BREACH (₹{total_gross:,.0f} > ₹{gross_cap:,.0f})"

    # 4. Gap Stress Test (5% adverse gap on all positions + candidate)
    stressed_gap_loss = _GAP_STRESS_MOVE * total_gross
    stress_cap = gap_stress_cap_pct * equity
    if stressed_gap_loss > stress_cap:
        return False, f"GAP_STRESS_BREACH (Stressed: ₹{stressed_gap_loss:,.0f} > Cap: ₹{stress_cap:,.0f})"

    # A modest first position can pass even when it is the only exposure.
    net_exposure_pct = abs(long_notional - short_notional) / equity
    if net_exposure_pct > max_net_pct:
        return False, (
            f"NET_EXPOSURE_BREACH ({net_exposure_pct * 100:.1f}% of equity > {max_net_pct * 100:.1f}%)"
        )

    # 5. Margin headroom
    if require_margin_data and free_margin_pct is None:
        return False, "MARGIN_FETCH_FAILED"
    if free_margin_pct is not None:
        if not math.isfinite(free_margin_pct) or not 0 <= free_margin_pct <= 1:
            return False, "INVALID_MARGIN_HEADROOM"
        if free_margin_pct < margin_min_pct:
            return False, f"MARGIN_HEADROOM_BREACH ({free_margin_pct * 100:.1f}% < {margin_min_pct * 100:.1f}%)"

    return True, "OK"


def daily_loss_exceeded(equity: float, realized_pnl: float, unrealized_pnl: float, limit_pct: float = 0.02) -> bool:
    """Return True if total daily loss (realized + unrealized) breaches fractional limit_pct of equity."""
    total_today = realized_pnl + unrealized_pnl
    threshold = -1.0 * float(limit_pct) * equity
    return total_today <= threshold


def weekly_loss_exceeded(equity: float, weekly_pnl: float, limit_pct: float = 0.04) -> bool:
    """Return True if total weekly loss breaches fractional limit_pct of equity."""
    threshold = -1.0 * float(limit_pct) * equity
    return weekly_pnl <= threshold


def consecutive_losses_exceeded(recent_pnls: List[float], limit: int = 3) -> bool:
    """Return True if last `limit` completed trades are all net negative."""
    if limit <= 0 or len(recent_pnls) < limit:
        return False
    return all(pnl < 0 for pnl in recent_pnls[-limit:])


def check_mode_loss_limits(
    mode: str,
    equity: float,
    cfg: Optional[Dict[str, Any]] = None,
    unrealized_pnl: Optional[float] = 0.0,
) -> Tuple[bool, str]:
    """Enforce per-mode daily, weekly, consecutive-loss, and drawdown limits on entries."""
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo
    from src.models.schema import get_conn

    mode_u = str(mode).upper()
    if mode_u not in _MODES:
        return False, "INVALID_STOCKFUT_MODE"
    try:
        state = _read_halt_state(HALT_STATE_FILE)
        reset_token = state.get("reset_token", "")
        if state.get("halted"):
            return False, f"SYSTEM_HALTED: {state.get('reason') or 'HALTED_BY_KILL_SWITCH'}"
        halt_reason = _active_mode_halt(mode_u, reset_token)
        if halt_reason:
            return False, f"SYSTEM_HALTED: {halt_reason}"
    except (OSError, ValueError):
        log.exception("Unable to read StockFut halt state for %s", mode_u)
        return False, "SYSTEM_HALTED: HALT_STATE_UNAVAILABLE"

    if unrealized_pnl is None or not math.isfinite(unrealized_pnl):
        return False, "MISSING_OPEN_POSITION_MARK"
    if not math.isfinite(equity) or equity <= 0:
        return False, "INVALID_RISK_EQUITY"

    config = cfg or load_stockfut_config()
    daily_frac = float(config.get("daily_loss_limit_pct", 0.02))
    weekly_frac = float(config.get("weekly_loss_limit_pct", 0.04))
    consec_limit = int(config.get("consecutive_loss_limit", 3))
    dd_frac = float(config.get("drawdown_kill_switch_pct", 0.08))

    ist = ZoneInfo("Asia/Kolkata")
    now_ist = datetime.now(ist)
    today_prefix = now_ist.strftime("%Y-%m-%d")
    week_start = (now_ist - timedelta(days=now_ist.weekday())).strftime("%Y-%m-%d")

    try:
        with get_conn(read_only=True) as conn:
            rows = conn.execute(
                "SELECT id, pnl, status, COALESCE(exit_time, updated_at, entry_time) AS ev_time "
                "FROM stockfut_trades WHERE mode = ? "
                f"AND (status LIKE 'CLOSED%' OR pnl != 0) ORDER BY ev_time ASC, id ASC",
                (mode_u,),
            ).fetchall()
            p_events = conn.execute(
                "SELECT d.timestamp, json_extract(d.payload_json, '$.trade_id') AS trade_id, "
                "json_extract(d.payload_json, '$.delta') AS delta FROM stockfut_decisions d "
                "JOIN stockfut_trades t ON t.id = json_extract(d.payload_json, '$.trade_id') "
                "WHERE d.kind='REALIZED_PNL' AND t.mode = ?",
                (mode_u,),
            ).fetchall()
    except Exception as exc:
        return False, f"LOSS_LIMIT_QUERY_FAILED ({exc})"

    def _event_time(value: str) -> datetime:
        parsed = datetime.fromisoformat(value)
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(ist)

    realized_events = []
    recorded = {}
    recent_closed = []
    try:
        for event in p_events:
            trade_id = int(event["trade_id"])
            delta = float(event["delta"])
            if not math.isfinite(delta):
                raise ValueError("Non-finite realized P&L delta")
            realized_events.append((_event_time(event["timestamp"]), delta))
            recorded[trade_id] = recorded.get(trade_id, 0.0) + delta

        for row in rows:
            pnl = float(row["pnl"] or 0.0)
            if not math.isfinite(pnl):
                raise ValueError("Non-finite trade P&L")
            event_time = _event_time(row["ev_time"])
            # Older rows carry their unattributed P&L balance on the last recorded trade date.
            balance = round(pnl - recorded.get(row["id"], 0.0), 2)
            if balance:
                realized_events.append((event_time, balance))
            if str(row["status"]).startswith("CLOSED") and week_start <= event_time.date().isoformat() <= today_prefix:
                recent_closed.append((event_time, row["id"], pnl))
    except (TypeError, ValueError, OverflowError) as exc:
        return False, f"INVALID_LOSS_HISTORY ({exc})"

    daily_realized = 0.0
    weekly_realized = 0.0
    peak_eq = cur_eq = float(equity)
    for event_time, delta in sorted(realized_events):
        day = event_time.date().isoformat()
        if event_time > now_ist:
            continue
        cur_eq += delta
        peak_eq = max(peak_eq, cur_eq)
        if day == today_prefix:
            daily_realized += delta
        if week_start <= day <= today_prefix:
            weekly_realized += delta
    recent_pnls = [pnl for _, _, pnl in sorted(recent_closed)]

    dd_val = peak_eq - (cur_eq + unrealized_pnl)
    if dd_frac > 0 and dd_val >= dd_frac * peak_eq:
        reason = f"DRAWDOWN_KILL_SWITCH_BREACHED (dd={dd_val:.2f} >= {dd_frac * peak_eq:.2f})"
        payload = {"halted": True, "reason": reason, "mode": mode_u}
        try:
            _write_halt_state(_mode_halt_path(mode_u), {**payload, "reset_token": reset_token})
        except OSError as exc:
            log.critical("Unable to persist StockFut drawdown halt for %s", mode_u, exc_info=True)
            return False, f"DRAWDOWN_HALT_PERSIST_FAILED ({exc})"
        _audit_halt(payload)
        return False, reason

    if daily_loss_exceeded(equity, daily_realized, unrealized_pnl, limit_pct=daily_frac):
        return False, f"DAILY_LOSS_LIMIT_BREACHED (pnl={daily_realized + unrealized_pnl:.2f} <= -{daily_frac * equity:.2f})"
    if weekly_loss_exceeded(equity, weekly_realized + unrealized_pnl, limit_pct=weekly_frac):
        return False, f"WEEKLY_LOSS_LIMIT_BREACHED (pnl={weekly_realized + unrealized_pnl:.2f} <= -{weekly_frac * equity:.2f})"
    if consecutive_losses_exceeded(recent_pnls, limit=consec_limit):
        return False, f"CONSECUTIVE_LOSS_LIMIT_BREACHED ({consec_limit} losses in a row)"
    return True, "OK"


def compute_portfolio_metrics(
    open_positions: List[Dict[str, Any]],
    equity: float,
    cfg: Optional[Dict[str, Any]] = None,
    sector_map: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Compute current portfolio risk and exposure metrics."""
    config = cfg or load_stockfut_config()
    max_open = int(config.get("max_open_positions", 6))
    max_gross_mult = float(config.get("max_gross_notional_mult", 2.0))
    max_net_pct = float(config.get("max_net_directional_pct", 0.60))
    gap_stress_cap_pct = float(config.get("gap_stress_loss_cap_pct", 0.06))

    long_notional = 0.0
    short_notional = 0.0
    sector_counts: Dict[str, int] = {}

    for pos in open_positions:
        p_side = str(pos.get("direction", pos.get("side", "LONG"))).upper()
        p_qty = int(pos.get("remaining_qty", pos.get("lots", 1) * pos.get("lot_size", 1)))
        p_price = float(pos.get("entry_price", 0.0))
        notional = p_qty * p_price
        if p_side in ("LONG", "BUY"):
            long_notional += notional
        else:
            short_notional += notional

        sym = str(pos.get("symbol", "")).upper()
        sec = (sector_map or {}).get(sym, "OTHER")
        sector_counts[sec] = sector_counts.get(sec, 0) + 1

    total_gross = long_notional + short_notional
    net_exposure_pct = (abs(long_notional - short_notional) / equity) if equity > 0 else 0.0
    net_direction = "LONG" if long_notional > short_notional else ("SHORT" if short_notional > long_notional else "FLAT")
    stressed_gap_loss = _GAP_STRESS_MOVE * total_gross
    gross_mult = (total_gross / equity) if equity > 0 else 0.0
    margin_estimated = 0.20 * total_gross

    return {
        "open_positions_count": len(open_positions),
        "max_open_positions": max_open,
        "long_notional": long_notional,
        "short_notional": short_notional,
        "gross_notional": total_gross,
        "gross_notional_multiple": round(gross_mult, 2),
        "max_gross_notional_multiple": min(max_gross_mult, gap_stress_cap_pct / _GAP_STRESS_MOVE),
        "configured_max_gross_notional_multiple": max_gross_mult,
        "net_direction": net_direction,
        "net_directional_pct": round(net_exposure_pct * 100.0, 1),
        "max_net_directional_pct": round(max_net_pct * 100.0, 1),
        "gap_stress_loss": round(stressed_gap_loss, 2),
        "gap_stress_cap": round(gap_stress_cap_pct * equity, 2),
        "gap_stress_loss_pct": round((stressed_gap_loss / equity) * 100.0, 2) if equity > 0 else 0.0,
        "sector_counts": sector_counts,
        "estimated_margin_used": round(margin_estimated, 2),
    }
