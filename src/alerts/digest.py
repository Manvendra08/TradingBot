"""Telegram scan digest builder."""

from __future__ import annotations

import json
import logging
import re
import textwrap
import uuid

log = logging.getLogger(__name__)
from datetime import datetime, timedelta, timezone

from src.engine.intelligence import generate_intelligence
from src.utils.formatting import fmt_oi as _shared_fmt_oi
from src.utils.text_sanitizer import sanitize_mojibake

IST = timezone(timedelta(hours=5, minutes=30))
MAX_TELEGRAM_LEN = 3900
USE_ENHANCED_TEMPLATE = True  # Toggle between old and new template
_LEGACY_DIGEST = False


EMOJI_GREEN = "\U0001f7e2"
EMOJI_RED = "\U0001f534"
EMOJI_YELLOW = "\U0001f7e1"
EMOJI_BLUE = "\U0001f535"
EMOJI_WHITE = "\u26aa"
EMOJI_CANDLES = "\U0001f56f\ufe0f"
_FUTURE_SYMBOLS = {"NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"}

_SEV_ORDER = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
_VERDICT_STYLE = {
    "Long Buildup": (EMOJI_GREEN, "BULLISH"),
    "Put Writing": (EMOJI_GREEN, "BULLISH"),
    "Short Covering": (EMOJI_YELLOW, "BULLISH, but chase carefully"),
    "OI Bias Bullish": (EMOJI_YELLOW, "BULLISH BIAS"),
    "Short Buildup": (EMOJI_RED, "BEARISH"),
    "Call Writing": (EMOJI_RED, "BEARISH"),
    "Long Unwinding": ("\U0001f7e0", "BEARISH, but late"),
    "OI Bias Bearish": ("\U0001f7e0", "BEARISH BIAS"),
    "Sideways": (EMOJI_WHITE, "SIDEWAYS"),
    "Rangebound": ("🟣", "RANGEBOUND / STRANGLE SETUP"),
}


def _esc(text: any) -> str:
    """Escapes markdown formatting characters for Telegram Markdown V1."""
    if text is None:
        return ""
    s = str(text)
    # Telegram Markdown V1 special formatting chars are: _ * ` [
    # Note: ( and ) must NOT be escaped in V1 or Telegram displays literal \( and \).
    for char in ("_", "*", "`", "["):
        s = s.replace(char, f"\\{char}")
    return s


def _esc_code(text: any) -> str:
    """Safely prepares text to be enclosed within backticks for Telegram Markdown V1."""
    if text is None:
        return ""
    # Telegram code blocks don't parse interior asterisks or underscores dynamically,
    # but actual backticks will break the code block bounding.
    return str(text).replace("`", "'")

def _clean_text(text: str) -> str:
    out = str(text or "")
    bad = {
        "ðŸ•¯ï¸": EMOJI_CANDLES,
        "ðŸ•¯": EMOJI_CANDLES,
        "ðŸ”´": EMOJI_RED,
        "ðŸŸ¢": EMOJI_GREEN,
        "ðŸŸ¡": EMOJI_YELLOW,
        "ðŸ”µ": EMOJI_BLUE,
        "âšª": EMOJI_WHITE,
        "â€”": "-",
        "â†’": "->",
        "â†‘": "up",
        "â†“": "down",
        "â€¦": "...",
        "Â·": "·",
    }
    for k, v in bad.items():
        out = out.replace(k, v)
    return out


def _format_expiry_and_dte(expiry_str: str | None) -> tuple[str, str]:
    """Returns (formatted_expiry_str, dte_str)"""
    if not expiry_str:
        return "", ""
    try:
        exp_date = datetime.strptime(str(expiry_str).strip(), "%Y-%m-%d").date()
        ist = timezone(timedelta(hours=5, minutes=30))
        today_date = datetime.now(ist).date()
        days_to_expiry = (exp_date - today_date).days
        formatted = exp_date.strftime("%d %b")
        return formatted, f"{days_to_expiry} DTE"
    except Exception:
        return str(expiry_str), ""


def _humanize_age(iso_ts: str | None) -> str:
    """Return a compact human-readable age like '47m' or '2h 5m' from an ISO ts."""
    if not iso_ts:
        return ""
    try:
        ts = datetime.fromisoformat(str(iso_ts).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age = datetime.now(timezone.utc) - ts
        mins = int(age.total_seconds() // 60)
        if mins < 60:
            return f"{mins}m"
        hrs = mins // 60
        if hrs >= 24:
            days = hrs // 24
            rem_hrs = hrs % 24
            return f"{days}d {rem_hrs}h" if rem_hrs > 0 else f"{days}d"
        return f"{hrs}h {mins % 60}m"
    except Exception:
        return ""


def _oi_buildup_label(ce, pe) -> str:
    ce = ce or 0
    pe = pe or 0
    if ce > 0 and pe <= 0:
        return "Short buildup (CE write)"
    if pe > 0 and ce <= 0:
        return "Long buildup (PE write)"
    if ce < 0 and pe >= 0:
        return "Short covering (CE unwind)"
    if pe < 0 and ce >= 0:
        return "Long unwinding (PE unwind)"
    if ce > 0 and pe > 0:
        return "OI building both sides"
    if ce < 0 and pe < 0:
        return "OI thinning both sides"
    return ""


def _top_news(news_data) -> str:
    if not news_data or not news_data.get("items"):
        return ""
    direction = news_data.get("current_news_direction", "")
    count = news_data.get("count_24h", 0)
    items = news_data.get("items") or []
    titles = [(it.get("title") or "").strip() for it in items[:2]]
    titles = [t for t in titles if t]
    if not titles:
        return ""
    head = f"{direction} ({count} articles): " if direction or count else ""
    return head + " · ".join(titles)


def _fmt_open_position(t) -> str:
    if not t:
        return ""
    side = str(t.get("side") or "BUY").upper()
    opt = t.get("option_type") or ""
    strike = t.get("strike")
    entry = t.get("entry_premium")
    pnl = t.get("pnl_rupees")
    age = _humanize_age(t.get("opened_at"))
    parts = []
    if strike is not None:
        parts.append(f"{side} {float(strike):g} {opt}")
    if entry is not None:
        parts.append(f"@ ₹{float(entry):.1f}")
    if pnl is not None:
        try:
            parts.append(f"{float(pnl):+.0f}₹")
        except Exception:
            pass
    if age:
        parts.append(f"({age})")
    return " ".join(parts)


def format_options_insight(ctx: dict | None, symbol: str = "", sym: str = "", **kwargs) -> list[str]:
    """Compact, scannable raw-options-data block for the OPTIONS INSIGHT section."""
    ctx = ctx or {}
    sym = str(symbol or sym or ctx.get("symbol") or "").strip()
    bits: list[str] = []

    pcr = ctx.get("pcr")
    ce = ctx.get("ce_oi_change", 0) or 0
    pe = ctx.get("pe_oi_change", 0) or 0
    mp = ctx.get("max_pain")
    spot = ctx.get("underlying")
    straddle = ctx.get("straddle_premium")
    sup = ctx.get("support")
    res = ctx.get("resistance")

    # Line 1: PCR + OI flow
    row1: list[str] = []
    if pcr is not None:
        try:
            pcr_f = float(pcr)
            tilt = "bearish" if pcr_f > 1.0 else ("bullish" if pcr_f < 0.9 else "neutral")
            row1.append(f"PCR {pcr_f:.2f} ({tilt})")
        except Exception:
            pass
    row1.append(f"ΔCE OI {_fmt_oi(ce)}")
    row1.append(f"ΔPE OI {_fmt_oi(pe)}")
    if row1:
        bits.append(" · ".join(row1))

    # Line 2: Max Pain / Spot distance (or straddle)
    if mp is not None and spot is not None:
        try:
            mp_f = float(mp)
            spot_f = float(spot)
            dist = spot_f - mp_f
            pct = (dist / mp_f * 100) if mp_f else 0.0
            bits.append(
                f"Max Pain {_fmt_val(mp, sym)} (spot {_fmt_signed(dist, 0)} / {_fmt_signed(pct, 2)}%)"
            )
        except Exception:
            pass
    elif straddle is not None:
        try:
            bits.append(f"Straddle ₹{float(straddle):,.0f}")
        except Exception:
            pass

    # Line 3: OI buildup + Range
    row3: list[str] = []
    buildup = _oi_buildup_label(ce, pe)
    if buildup:
        row3.append(f"OI Buildup: {buildup}")
    if sup is not None and res is not None:
        row3.append(f"Range {_fmt_val(sup, sym)} / {_fmt_val(res, sym)}")
    if row3:
        bits.append(" · ".join(row3))

    return bits


def synthesize_market_insight(
    ctx: dict | None,
    verdict_label: str | None = None,
    bias: str | None = None,
    confidence=None,
    news_data: dict | None = None,
    open_trade: dict | None = None,
) -> str:
    """Always-available market-insight block (the 'AI Thesis').

    Synthesizes raw options data, the engine verdict, key news, and any open
    position so the user is kept up to date with market context regardless of
    whether an LLM verdict is present.
    """
    ctx = ctx or {}
    lines: list[str] = []

    # ── Market structure context (spot vs max pain, range) ──
    opt_bits = format_options_insight(ctx, symbol=ctx.get("symbol", ""))
    if opt_bits:
        lines.extend(opt_bits)

    # ── Engine verdict ──
    vc: list[str] = []
    if verdict_label:
        vc.append(str(verdict_label))
    if bias:
        vc.append(str(bias))
    if vc:
        conf = confidence if confidence is not None else ctx.get("engine_confidence", 0)
        lines.append(f"Verdict: {' · '.join(vc)} @ {conf}%")

    # ── News ──
    news_str = _top_news(news_data)
    if news_str:
        lines.append(f"News: {news_str}")

    # ── Open position ──
    ot_str = _fmt_open_position(open_trade)
    if ot_str:
        lines.append(f"Open: {ot_str}")

    if not lines:
        return ""
    return "\n".join(lines)


def _fmt_num(value, digits: int = 0) -> str:
    try:
        value = float(value)
    except Exception:
        return "N/A"
    if digits:
        return f"{value:.{digits}f}"
    return f"{value:.0f}"


def _fmt_val(value, symbol: str) -> str:
    if value is None:
        return "N/A"
    base = symbol.upper().split()[0] if symbol else ""
    digits = 2 if base in {"NATURALGAS", "SILVER"} else 0
    return _fmt_num(value, digits)


def _fmt_signed(value, digits: int = 2) -> str:
    try:
        value = float(value or 0)
    except Exception:
        value = 0.0
    return f"{value:+.{digits}f}"


def _val(v) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    if s.lower() in ("n/a", "none", "", "null"):
        return None
    return s



def _fmt_oi(value) -> str:
    """Delegates to src.utils.formatting.fmt_oi (single source of truth).
    Previously this was a separate implementation that only went up to 'L'
    (missing the Cr tier for OI >= 1e7) and could silently drift from the
    raw-alert formatter in telegram_dispatcher.py. Same input contract
    (None/str/int/float -> str), verified against existing behavior:
    None/invalid -> '0', sign preserved, <1K -> plain int string."""
    return _shared_fmt_oi(value)


def _clip(value: str, limit: int = 120) -> str:
    text = _clean_text(str(value or "").replace("\n", " ").strip())
    return text[: limit - 3] + "..." if len(text) > limit else text


def _bar(pct: int) -> str:
    pct = max(0, min(100, int(pct or 0)))
    filled = round(pct / 10)
    return ("\u2588" * filled) + ("\u2591" * (10 - filled)) + f" {pct}%"


def _norm_symbol(symbol: str) -> str:
    value = str(symbol or "").upper().strip()
    value = re.sub(r"^(NSE|NFO|BSE|MCX|CDS):", "", value)
    value = value.replace("!", "")
    return re.sub(r"[^A-Z0-9]", "", value)


def _get_symbol_offset(symbol: str) -> float:
    base = _norm_symbol(symbol)
    if "NATURALGAS" in base:
        return 5.0
    elif "CRUDEOIL" in base:
        return 100.0
    elif "GOLD" in base:
        return 500.0
    elif "SILVER" in base:
        return 1000.0
    elif "BANKNIFTY" in base:
        return 100.0
    elif "MIDCP" in base:
        return 25.0
    else:
        return 50.0


def _price_label(symbol: str) -> str:
    base = _norm_symbol(symbol).split()[0] if symbol else ""
    return "Future" if base in _FUTURE_SYMBOLS else "Spot"


def _is_bullish_verdict(verdict: str) -> bool:
    return verdict in {
        "Long Buildup",
        "Put Writing",
        "OI Bias Bullish",
        "Short Covering",
    }


def _is_bearish_verdict(verdict: str) -> bool:
    return verdict in {
        "Short Buildup",
        "Call Writing",
        "OI Bias Bearish",
        "Long Unwinding",
    }


def _chart_payload_for_symbol(scan_context: dict, symbol: str) -> dict:
    chart_data = (scan_context or {}).get("chart_indicators")
    if not isinstance(chart_data, dict):
        return {}
    tf_keys = {"1h", "3h", "4h", "1d", "15m", "30m", "5m"}
    if any(str(k).lower() in tf_keys for k in chart_data.keys()):
        return chart_data
    target = _norm_symbol(symbol)
    for key, value in chart_data.items():
        if isinstance(value, dict) and _norm_symbol(key) == target:
            return value
    return {}


def _candle_line(tf: str, tf_data: dict) -> str:
    sentiment = str((tf_data or {}).get("sentiment") or "NEUTRAL").upper()
    marker = (
        EMOJI_GREEN
        if sentiment == "BULLISH"
        else (EMOJI_RED if sentiment == "BEARISH" else EMOJI_WHITE)
    )
    start_label = ""
    raw_start = (tf_data or {}).get("bar_start_utc")
    raw_end = (tf_data or {}).get("bar_end_utc")
    if raw_start:
        try:
            start_dt = datetime.fromisoformat(str(raw_start)).astimezone(IST)
            if raw_end:
                end_dt = datetime.fromisoformat(str(raw_end)).astimezone(IST)
                start_label = f" ({start_dt.strftime('%d-%b %H:%M')}-{end_dt.strftime('%H:%M')} IST)"
            else:
                start_label = f" ({start_dt.strftime('%d-%b %H:%M')} IST)"
        except Exception:
            start_label = ""
    ohlc = (tf_data or {}).get("ohlc") or {}
    if isinstance(ohlc, dict):
        o = ohlc.get("open")
        h = ohlc.get("high")
        l = ohlc.get("low")
        c = ohlc.get("close")
        if all(v is not None for v in (o, h, l, c)):
            try:
                return f"{tf.upper()} {marker} {sentiment}{start_label} | O `{float(o):.1f}` H `{float(h):.1f}` L `{float(l):.1f}` C `{float(c):.1f}`"
            except Exception:
                pass
        if c is not None:
            try:
                return f"{tf.upper()} {marker} {sentiment}{start_label} | C `{float(c):.1f}`"
            except Exception:
                pass
    return f"{tf.upper()} {marker} {sentiment}{start_label}"


def _detail(alert: dict) -> dict:
    try:
        return json.loads(alert.get("detail_json") or "{}")
    except Exception:
        return {}


def _signal_line(alert: dict) -> str:
    d = _detail(alert)
    atype = alert.get("alert_type", "")
    strike = alert.get("strike")
    opt = alert.get("option_type") or ""
    leg = f"{_fmt_num(strike)} {opt}".strip() if strike else ""

    if atype == "BUILDUP_CLASSIFY":
        return f"{d.get('buildup_type', 'Buildup')} {leg} | OI {d.get('oi_pct', 0):+.0f}% · LTP {d.get('ltp_pct', 0):+.0f}%"
    if atype == "OI_SPIKE":
        return f"OI spike {leg} | {d.get('pct_change', 0):+.0f}%"
    if atype == "OI_UNWIND":
        return f"OI unwind {leg} | {d.get('pct_change', 0):+.0f}%"
    if atype == "ATM_LEG_MOVE":
        return f"ATM move | CE {d.get('ce_pct', 0):+.1f}% · PE {d.get('pe_pct', 0):+.1f}% -> {d.get('bias', '')}"
    if atype == "VOLUME_AGGRESSION":
        return f"{d.get('label', 'Aggressive volume')} {leg} | ratio {float(d.get('ratio') or 0):.1f}x"
    if atype == "OTM_UNUSUAL":
        return f"Far OTM activity {leg} | {d.get('pct_change', 0):+.0f}%"
    if atype == "PCR_EXTREME":
        return f"PCR {d.get('pcr', 'N/A')} | {d.get('interpretation', '')}"
    if atype == "PCR_SHIFT":
        return f"PCR shift {d.get('pcr_delta', 0):+.3f} -> {d.get('pcr', 'N/A')}"
    if atype == "PCR_VELOCITY":
        return f"PCR trend {d.get('slope', 0):+.3f}/scan | {d.get('label', '')}"
    if atype == "PRICE_SPIKE":
        return f"Spot move {d.get('pct_change', 0):+.2f}% {d.get('direction', '')}"
    if atype == "MAX_PAIN_SHIFT":
        return f"Max pain -> {_fmt_num(d.get('curr_max_pain'))} | shift {d.get('shift', 0):+.0f}"
    if atype == "STRADDLE_PREMIUM":
        return f"Straddle premium {d.get('pct_change', 0):+.1f}% | {d.get('label', '')}"
    if atype in {"IV_SPIKE", "IV_CRUSH"}:
        return f"{atype.replace('_', ' ').title()} {leg} | IV delta {d.get('iv_delta', 0):+.1f}"
    return f"{atype.replace('_', ' ').title()} {leg}".strip()


def _parse_intelligence(raw) -> dict:
    """
    Parse intelligence text into a structured dict for digest rendering.

    Phase 3: If `raw` is an IntelligenceResult, extract fields directly
    (no regex). Falls back to text parsing for legacy string input.
    """
    # ── Phase 3: structured fast-path ─────────────────────────────────────
    try:
        from src.engine.intelligence import IntelligenceResult

        if isinstance(raw, IntelligenceResult):
            return {
                "verdict": raw.verdict_label,
                "desc": raw.verdict_desc,
                "confidence": raw.confidence,
                "action": raw.action_plan,
                "paper": "",  # paper trade line not needed in digest header
                "warning": raw.risk_note,
                "oi_note": "",
                "bull": [
                    f"P{1 if s >= 90 else 2 if s >= 70 else 3} [{s}] {t}"
                    for s, t in (raw.bull_forces or [])
                ],
                "bear": [
                    f"P{1 if s >= 90 else 2 if s >= 70 else 3} [{s}] {t}"
                    for s, t in (raw.bear_forces or [])
                ],
                "trend": raw.trend,
                "conflict": "Chart conflict: 1H vs 3H signals disagree"
                if raw.chart_conflict
                else "",
            }
    except ImportError:
        pass

    # ── Legacy: parse from Telegram text string ────────────────────────────
    out = {
        "verdict": "Sideways",
        "desc": "",
        "confidence": 0,
        "action": "",
        "paper": "",
        "warning": "",
        "oi_note": "",
        "bull": [],
        "bear": [],
        "trend": "",
        "conflict": "",
    }
    section = None
    for line in _clean_text(raw or "").splitlines():
        text = line.strip()
        if not text:
            continue
        if "*Verdict:" in text:
            out["verdict"] = text.split("*Verdict:", 1)[1].replace("*", "").strip()
            continue
        if out["verdict"] and not out["desc"] and text.startswith("_"):
            out["desc"] = text.strip("_")
            continue
        if text.startswith("Confidence:"):
            try:
                out["confidence"] = int(text.split(":", 1)[1].strip().replace("%", ""))
            except Exception:
                pass
            continue
        if "Chart conflict" in text:
            out["conflict"] = text.strip("_⚠️ ")
            continue
        if "*OI Analysis*" in text:
            section = "oi"
            continue
        if "*BULL FORCES" in text:
            section = "bull"
            continue
        if "*BEAR FORCES" in text:
            section = "bear"
            continue
        if "*TRADE STRATEGY*" in text:
            section = "trade"
            continue
        if "*PAPER TRADE" in text:
            section = "paper"
            continue
        if "*Broader Trend*" in text or "Broader Trend:" in text:
            out["trend"] = text.split(":", 1)[-1].strip("*🌊 ")
            section = None
            continue

        if section == "oi" and text.startswith("_"):
            out["oi_note"] = text.strip("_")
        elif section == "bull" and text.startswith("-"):
            out["bull"].append(text.lstrip("- "))
        elif section == "bear" and text.startswith("-"):
            out["bear"].append(text.lstrip("- "))
        elif section == "trade":
            if text.startswith("- Action Plan:"):
                out["action"] = text.split(":", 1)[1].strip()
            elif text.startswith("- Critical Warning:"):
                out["warning"] = text.split(":", 1)[1].strip()
        elif section == "paper" and text.startswith("-"):
            out["paper"] = text.lstrip("- ").strip()
    return out


def _default_action(label: str, confidence: int) -> str:
    if confidence < 55:
        return "No clean edge. Wait for confirmation."
    if "BULL" in label:
        return "Bullish bias. Buy only after price holds above ATM/resistance."
    if "BEAR" in label:
        return "Bearish bias. Sell only after rejection near ATM/support."
    return "No aggressive trade. Wait for breakout or rejection candle."


def _trend_text(trend_raw: str, verdict: str) -> str:
    trend = _clip(_clean_text(trend_raw), 120)
    if trend:
        return trend
    if verdict in {"Long Buildup", "Put Writing", "OI Bias Bullish"}:
        return f"{EMOJI_GREEN} Bullish follow-through likely"
    if verdict in {"Short Buildup", "Call Writing", "OI Bias Bearish"}:
        return f"{EMOJI_RED} Bearish follow-through likely"
    return f"{EMOJI_WHITE} Mixed - no dominant trend yet"


def _delta_color(delta: float | int | None) -> str:
    try:
        v = float(delta or 0)
    except Exception:
        v = 0.0
    if v > 0:
        return f"{EMOJI_GREEN} +{_fmt_oi(v)}"
    if v < 0:
        return f"{EMOJI_RED} {_fmt_oi(v)}"
    return f"{EMOJI_WHITE} 0"


def _fit_telegram(message: str, digest_id: str) -> str:
    msg = _clean_text(message)
    if len(msg) <= MAX_TELEGRAM_LEN:
        return msg
    log.warning(
        "digest #%s truncated: %d chars > %d limit — trailing sections "
        "(catalyst/news/bot-action) may be cut",
        digest_id, len(msg), MAX_TELEGRAM_LEN,
    )
    clipped = msg[: MAX_TELEGRAM_LEN - 80].rsplit("\n", 1)[0]
    return f"{clipped}\n...trimmed\n_#{digest_id}_"


def _format_trade_status(status: dict | None, is_live: bool = False) -> str:
    label_prefix = "live" if is_live else "paper"
    if not status:
        return f"• *Status:* NO ACTION | No {label_prefix} trade logic evaluated."

    action = status.get("action")
    if action == "EXECUTED":
        trade = status.get("trade", {})
        setup = status.get("setup_type", "CORE")
        opt = trade.get("option_type", "CE")
        strike = trade.get("strike")
        entry = trade.get("entry_premium") or trade.get("entry_underlying")
        sl = trade.get("sl_premium") or trade.get("sl_underlying")
        tgt = trade.get("target_premium") or trade.get("target_underlying")
        lots = status.get("lots") or trade.get("lots") or 10
        side = str(trade.get("side") or status.get("side") or "BUY").title()

        entry_str = f"{entry:.2f}" if entry is not None else "—"
        sl_str = f"{sl:.2f}" if sl is not None else "—"
        tgt_str = f"{tgt:.2f}" if tgt is not None else "—"
        strike_str = f"{strike:g}" if strike is not None else "—"

        if opt == "FUT":
            details = f"{side} FUT @ {entry_str} | SL: {sl_str} | Target: {tgt_str} (Lots: {lots})"
        else:
            details = f"{side} {strike_str} {opt} @ {entry_str} | SL: {sl_str} | Target: {tgt_str} (Lots: {lots})"
        return (
            f"• *Status:* EXECUTED ({_esc(setup)})\n"
            f"• *Details:* {_esc(details)}\n"
            f"• *Reason:* {_esc(status.get('reason', 'Signal filters passed'))}"
        )
    elif action == "CLOSED":
        trade = status.get("trade", {})
        opt = trade.get("option_type", "CE")
        strike = trade.get("strike")
        pnl = trade.get("pnl_rupees")
        if pnl is None:
            pnl = 0.0
        pnl_sign = "+" if pnl > 0 else ""
        side = str(trade.get("side") or "BUY").title()
        strike_str = f"{strike:g}" if strike is not None else "—"
        if opt == "FUT":
            details = f"{side} FUT trade closed | P&L: {pnl_sign}₹{pnl:,.2f}"
        else:
            details = (
                f"{side} {strike_str} {opt} trade closed | P&L: {pnl_sign}₹{pnl:,.2f}"
            )
        return (
            f"• *Status:* CLOSED\n"
            f"• *Details:* {_esc(details)}\n"
            f"• *Reason:* {_esc(status.get('reason') or trade.get('reason') or 'Exit conditions met')}"
        )
    elif action == "HELD":
        trade = status.get("trade", {})
        opt = trade.get("option_type", "CE")
        strike = trade.get("strike")
        entry = trade.get("entry_premium") or trade.get("entry_underlying")
        lots = trade.get("lots", 10)
        side = str(trade.get("side") or "BUY").title()
        strike_str = f"{strike:g}" if strike is not None else "—"
        opened_at = trade.get("opened_at")
        opened_at_str = str(opened_at)[:16].replace("T", " ") if opened_at else "—"
        if opt == "FUT":
            details = f"{side} FUT position open since {opened_at_str}"
        else:
            details = f"{side} {strike_str} {opt} open since {opened_at_str}"
        return f"• *Status:* HELD ({_esc(details)})\n• *Action:* Monitoring exits"
    elif action and action.startswith("BLOCKED"):
        return f"• *Status:* BLOCKED | *Reason:* {_esc(status.get('reason', 'Filters not met'))}"
    elif action == "SKIPPED_MARKET_CLOSED":
        return f"• *Status:* SKIPPED | *Reason:* Market is currently closed"
    elif action == "DRY_RUN_EXECUTED":
        trade = status.get("trade", {})
        opt = trade.get("option_type", "CE")
        strike = trade.get("strike")
        entry = trade.get("entry_premium") or trade.get("entry_underlying")
        sl = trade.get("sl_premium") or trade.get("sl_underlying")
        tgt = trade.get("target_premium") or trade.get("target_underlying")
        side = str(trade.get("side") or "BUY").title()
        entry_str = f"{entry:.2f}" if entry is not None else "—"
        sl_str = f"{sl:.2f}" if sl is not None else "—"
        tgt_str = f"{tgt:.2f}" if tgt is not None else "—"
        strike_str = f"{strike:g}" if strike is not None else "—"
        if opt == "FUT":
            details = f"{side} FUT @ {entry_str} | SL: {sl_str} | Target: {tgt_str}"
        else:
            details = f"{side} {strike_str} {opt} @ {entry_str} | SL: {sl_str} | Target: {tgt_str}"
        return (
            f"• *Status:* DRY RUN (would execute)\n"
            f"• *Details:* {_esc(details)}\n"
            f"• *Reason:* {_esc(status.get('reason', 'Signal filters passed'))}"
        )
    else:
        return f"• *Status:* NO TRADE | *Reason:* {_esc(status.get('reason', 'No directional setup'))}"


def _format_paper_trade_status(status: dict | None) -> str:
    return _format_trade_status(status, is_live=False)


_LIVE_ENTERED_ACTIONS = frozenset({
    "ENTERED_LIVE",
    "ENTERED_SHADOW",
    "ENTERED",
    "OPENED",
    "EXECUTED",
    "ENTERED_TFSS_LIVE",
})
_LIVE_REJECTED_ACTIONS = frozenset({
    "ENTRY_FAILED",
    "REJECTED",
    "PARTIAL_FILL_ROLLBACK",
})


def resolve_entry_status_badge(header: dict, multileg: dict | None = None) -> str:
    """Return the Telegram entry status badge; LIVE ENTERED only when a live/shadow book opened."""
    _is_live = False
    try:
        from config.runtime_config import is_broker_trade_enabled
        _is_live = is_broker_trade_enabled()
    except Exception:
        pass
    live_res = (header or {}).get("live_res") or (
        multileg.get("live_res") if isinstance(multileg, dict) else None
    )
    live_action = str(live_res.get("action") or "").upper() if isinstance(live_res, dict) else ""
    if live_action in _LIVE_ENTERED_ACTIONS:
        return "🟢 *LIVE ENTERED*"
    if _is_live and (live_action in _LIVE_REJECTED_ACTIONS or live_action.startswith("BLOCKED")):
        return "⚠️ *LIVE REJECTED (PAPER ONLY)*"
    return "🟢 *PAPER ENTERED*"


def build_tfss_timeframe_digest(payload: dict, digest_id: str = None) -> tuple[str, str]:
    """Renders the Multi-Leg Options decision pipeline digest.

    Flow reflects actual multi-leg decision making:
      1. Header & Spot/Expiry
      2. Quant Engine Inputs (OI flow, PCR, Pain, IV, Charts)
      3. Strategy Selection (LLM choice + Leg Breakdown + Economics)
      4. Risk Gates & Decision Stage (Entered / Rejected / Conflict / Advisory)
      5. Open Books & Exit Plan (Profit target, SL threshold, Time decay)
      6. AI Thesis & Market Context
    """
    import uuid
    import textwrap
    from datetime import datetime

    def _val(v) -> str | None:
        if v is None:
            return None
        s = str(v).strip()
        if s.lower() in ("n/a", "none", "", "null"):
            return None
        return s

    header = payload.get("header", {})
    multileg = payload.get("multileg") or {}
    quant = payload.get("quant_inputs") or {}
    tfss = payload.get("tfss") or {}
    tf_block = payload.get("timeframe") or {}
    ai_thesis = payload.get("ai_thesis", "")
    ai_model_name = payload.get("ai_model_name") or header.get("ai_model_name")
    exit_advice = payload.get("exit_advice")

    sym = _val(header.get("symbol")) or "?"
    stime = _val(header.get("scan_time")) or ""
    expiry = _val(header.get("expiry"))
    dte = header.get("dte")
    spot = header.get("underlying") if header.get("underlying") is not None else header.get("spot")
    conf = multileg.get("confidence") or header.get("confidence")

    lines: list[str] = []
    DIV = "───────────────"

    ml_action = str(multileg.get("action") or "").upper()
    has_live_books = bool(multileg.get("live_books"))
    has_legs = bool(multileg.get("legs"))
    raw_strat = str(multileg.get("strategy_type") or "")
    is_real_strategy = raw_strat and raw_strat.upper() not in ("", "NO_TRADE", "NONE")
    # Genuine multi-leg activity this cycle. The pipeline synthesizes a
    # NO_TRADE / action=NONE fallback multileg payload for EVERY symbol even
    # when the MULTILEG LLM never proposed anything — without this guard the
    # digest would paint every symbol as "⏸️ NO TRADE" on every scan.
    has_ml_activity = (
        has_legs
        or has_live_books
        or is_real_strategy
        or bool(multileg.get("closed_items"))
        or ml_action in ("ENTERED", "HOLD", "MONITORED", "ADVISORY", "REJECTED", "CONFLICT", "CLOSED")
    )
    # Defense-in-depth: ml_action alone is not enough to declare ENTERED.
    # The pipeline upstream checks trade_entered before setting ENTERED, but
    # the display layer should also catch a contradictory state (e.g. action
    # says ENTERED but decision_stage is REJECTED).
    header_trade_entered = bool(header.get("trade_entered"))
    ml_stage = str(multileg.get("decision_stage") or "").upper()
    is_blocked_by_stage = ml_stage in ("REJECTED", "BLOCKED", "NO_ACTION")
    # header.trade_entered is set by the pipeline for entries from ANY
    # strategy (CORE/TIMEFRAME/MULTILEG) — honor it even when the multileg
    # action string is the synthesized "NONE".
    is_entered = (
        (header_trade_entered and not is_blocked_by_stage)
        or (ml_action == "ENTERED" and has_live_books)
    )
    # A cycle where a multi-leg book was closed or adjusted (P&L reported)
    # should be flagged as an EXIT / CLOSED event first.
    is_closed_cycle = bool(multileg.get("closed_items")) and not is_entered
    # has_live_books is the ultimate ground truth — if DB has open legs, the
    # trade was placed regardless of what any action string says.
    is_holding = (
        (ml_action in ("HOLD", "MONITORED") or (has_live_books and not is_entered))
        and not is_entered
        and not is_closed_cycle
    )
    is_advisory = ml_action == "ADVISORY"
    is_rejected = ml_action in ("REJECTED", "BLOCKED")
    is_conflict = ml_action == "CONFLICT"
    is_paused = ml_action == "BLOCKED_TRADING_PAUSED" or ml_stage == "BLOCKED_TRADING_PAUSED"

    # Header status badge
    if is_paused:
        trade_status_str = "⏸️ *PAUSED*"
    elif is_entered:
        trade_status_str = resolve_entry_status_badge(header, multileg)
    elif is_closed_cycle:
        trade_status_str = "🔴 *EXITED*"
    elif is_holding:
        trade_status_str = "🔵 *HOLDING*"
    elif is_advisory:
        trade_status_str = "🟡 *ADVISORY*"
    elif is_rejected or is_conflict:
        trade_status_str = "🔴 *REJECTED*"
    elif has_ml_activity:
        trade_status_str = "⏸️ *STAND ASIDE*"
    else:
        trade_status_str = "⏸️ *STAND ASIDE*"

    # Format expiry & DTE
    if expiry:
        try:
            exp_dt = datetime.strptime(str(expiry).strip(), "%Y-%m-%d").date()
            exp_fmt = exp_dt.strftime("%d %b")
            if exp_fmt.startswith("0"):
                exp_fmt = exp_fmt[1:]
            ist = timezone(timedelta(hours=5, minutes=30))
            today_dt = datetime.now(ist).date()
            calc_dte = (exp_dt - today_dt).days
            # Coerce DTE to int — payload sources may emit strings ("15") or
            # floats (15.0); comparing strings to ints raises TypeError which
            # would otherwise be swallowed by the bare except below and skip
            # validation entirely.
            try:
                dte_int = int(dte) if dte is not None else None
            except (TypeError, ValueError):
                dte_int = None
            if dte_int is None or dte_int > 365 or dte_int < 0:
                dte = calc_dte if 0 <= calc_dte <= 365 else None
            else:
                dte = dte_int
            if exp_dt.year > today_dt.year + 1 or calc_dte > 365:
                exp_fmt = "N/A"
        except Exception:
            exp_fmt = str(expiry)
        expiry_str = f"🗓 Expiry {exp_fmt}"
    else:
        expiry_str = "🗓 Expiry N/A"

    dte_str = f"{dte} DTE" if (dte is not None and 0 <= dte <= 365) else "N/A DTE"

    # Format spot
    if isinstance(spot, (int, float)) and spot > 0:
        spot_str = f"₹{spot:,.0f}" if spot >= 1000 else f"₹{spot:.2f}".replace('.00', '')
    else:
        spot_str = f"₹{spot}" if spot not in (None, "", "N/A", 0, 0.0) else "N/A"

    stime_clean = stime.replace(" IST", "").strip() if stime else ""
    time_str = f" · {stime_clean} IST" if stime_clean else ""

    status_suffix = f"  {trade_status_str}" if trade_status_str else ""
    lines.append(f"📊 *{sym}*{time_str}{status_suffix}")
    lines.append(f"{expiry_str} · {dte_str} | Spot {spot_str}")

    # ── 1. QUANT ENGINE INPUTS (Raw Material) ──
    lines.append("")
    lines.append(DIV)
    lines.append("🧮 *QUANT ENGINE READINGS*")

    oi_v = _val(quant.get("oi_verdict")) or "Neutral"
    oi_c = quant.get("oi_confidence", 0)
    pcr_val = _val(quant.get("pcr")) or "N/A"
    pain_val = _val(quant.get("max_pain")) or "N/A"
    sup_val = _val(quant.get("support")) or "N/A"
    res_val = _val(quant.get("resistance")) or "N/A"
    lines.append(f"• OI Reading: `{oi_v}` ({oi_c}%) | PCR `{pcr_val}` | Pain `{pain_val}`")
    lines.append(f"• Range: S `{sup_val}` / R `{res_val}`")

    c1 = quant.get("chart_1h", "NEUTRAL")
    c3 = quant.get("chart_3h", "NEUTRAL")
    c1_mark = "🟢" if "BULL" in str(c1).upper() else ("🔴" if "BEAR" in str(c1).upper() else "⚪")
    c3_mark = "🟢" if "BULL" in str(c3).upper() else ("🔴" if "BEAR" in str(c3).upper() else "⚪")
    lines.append(f"• Trend: 3H {c3_mark} {c3} / 1H {c1_mark} {c1}")

    atm_iv = quant.get("atm_iv", 0)
    if atm_iv:
        lines.append(f"• Volatility: ATM IV `{atm_iv:.1f}%` (Range `{quant.get('iv_low',0):.1f}%` - `{quant.get('iv_high',0):.1f}%`)")

    ng_reg = quant.get("ng_regime")
    if ng_reg:
        ng_dev = quant.get("ng_dev_pct", 0)
        lines.append(f"• Commodity Regime: `{ng_reg}` (Dev `{ng_dev:+.2f}%`)")

    # ── 2. STRATEGY SELECTION & STRUCTURE ──
    # Only show LLM STRUCTURE CHOICE when a structure was actually chosen this
    # cycle. The pipeline synthesizes a NO_TRADE fallback payload for every
    # symbol every cycle — rendering it would spam "Strategy: ⏸️ NO TRADE" on
    # every digest. HOLD/BOOK_MONITOR cycles with no new structure also skip.
    if has_ml_activity and (is_real_strategy or has_legs):
        lines.append("")
        lines.append(DIV)
        strat_type = raw_strat.replace("_", " ").upper() if raw_strat else "NO TRADE"
        strat_icon_map = {
            "BEAR CALL SPREAD": "🛡️",
            "BULL PUT SPREAD": "🛡️",
            "IRON CONDOR": "🦅",
            "SHORT STRANGLE": "⚡",
            "SHORT STRADDLE": "🎯",
            "JADE LIZARD": "🦎",
            "NO TRADE": "⏸️",
        }
        icon = strat_icon_map.get(strat_type, "📐")

        conf_str = f" ({conf}% conviction)" if conf else ""
        m_tag = f" ({_esc(ai_model_name)})" if ai_model_name else ""
        lines.append(f"🧠 *LLM STRUCTURE CHOICE*{m_tag}")
        lines.append(f"Strategy: {icon} *{_esc(strat_type)}*{conf_str}")

        legs = multileg.get("legs") or []
        if legs:
            lines.append("Leg Breakdown:")
            for leg in legs:
                side = (leg.get("side") or "SELL").upper()
                side_icon = "🔴" if side == "SELL" else "🟢"
                opt_type = (leg.get("option_type") or "").upper()
                strike_val = float(leg.get("strike") or 0.0)
                prem_val = float(leg.get("entry_premium") or leg.get("premium") or 0.0)
                delta_val = float(leg.get("delta") or 0.0)
                strike_fmt = f"{strike_val:,.0f}" if strike_val >= 1000 else f"{strike_val:.2f}".rstrip('0').rstrip('.')
                lines.append(f"  {side_icon} {side} {strike_fmt} {opt_type} @ ₹{prem_val:.2f} (Δ{delta_val:+.2f})")

        # Structure Economics & Greeks
        net_prem = float(multileg.get("net_premium") or 0.0)
        greeks = multileg.get("book_greeks") or {}
        rp = multileg.get("risk_profile") or {}
        margin_val = float(multileg.get("margin") or 0.0)

        econ_parts = []
        if net_prem > 0:
            econ_parts.append(f"Net Prem ₹{net_prem:.2f}")
        if margin_val > 0:
            econ_parts.append(f"Margin ₹{margin_val:,.0f}")
        net_d = greeks.get("net_delta") or multileg.get("net_delta")
        if net_d is not None:
            econ_parts.append(f"Δ Net {float(net_d):+.2f}")
        if econ_parts:
            lines.append("Economics: " + " · ".join(econ_parts))

        be_lower = rp.get("breakeven_lower")
        be_upper = rp.get("breakeven_upper")
        if be_lower and be_upper:
            lines.append(f"Breakeven: ₹{be_lower:,.1f} — ₹{be_upper:,.1f}")

    # ── 3. RISK ENGINE & DECISION STAGE ──
    # Gated on genuine multi-leg activity like section 2 — a synthesized
    # fallback payload (action NONE / NO_TRADE) would otherwise render a
    # misleading "⏸️ NO SIGNAL PROPOSED" block on every symbol, every cycle.
    if has_ml_activity:
        lines.append("")
        lines.append(DIV)
        stage = str(multileg.get("decision_stage") or "").upper()
        reason = multileg.get("reason") or ""

        # Explicit NO_TRADE from LLM structure selection (no signal proposed)
        is_no_signal = ml_action in ("NO_TRADE", "NONE", "")

        if is_entered:
            book_id = multileg.get("book_id") or ""
            lines.append(f"🛡️ *RISK ENGINE:* ✅ APPROVED & EXECUTED")
            if book_id:
                lines.append(f"  Book ID: `{_esc_code(book_id)}`")
        elif is_advisory:
            lines.append(f"🛡️ *RISK ENGINE:* 🟡 PASSED (Advisory Mode)")
            lines.append(f"  Note: Strategy logged only — live/paper auto-entry disabled by settings")
        elif is_rejected or is_conflict:
            lines.append(f"🛡️ *RISK ENGINE:* 🔴 REJECTED")
            if stage:
                lines.append(f"  Gate: `{_esc_code(stage)}`")
            if reason:
                lines.append(f"  Reason: {_esc(reason)}")
        elif is_no_signal:
            lines.append(f"🛡️ *RISK ENGINE:* ⏸️ NO SIGNAL PROPOSED")
            if stage:
                lines.append(f"  Stage: `{_esc_code(stage)}`")
            if reason:
                lines.append(f"  Reason: {_esc(reason)}")
        elif is_holding:
            lines.append(f"🛡️ *RISK ENGINE:* 🔵 HOLDING — Monitoring open book(s)")
            if stage:
                lines.append(f"  Stage: `{_esc_code(stage)}`")
            if reason:
                lines.append(f"  Reason: {_esc(reason)}")
        else:
            lines.append(f"🛡️ *RISK ENGINE:* ⏸️ SIDELINED")
            if reason:
                lines.append(f"  Reason: {_esc(reason)}")

        eq_score = multileg.get("entry_quality")
        eq_reasons = multileg.get("quality_reasons") or []
        if eq_score is not None and eq_score > 0:
            lines.append(f"  Quality Score: `{eq_score}/100`")
            if eq_reasons:
                lines.append(f"  Factors: {' · '.join([_esc(r) for r in eq_reasons[:2]])}")

        # Exit Plan (if entered/advisory)
        exit_plan = multileg.get("exit_plan") or {}
        pt_pct = exit_plan.get("profit_target_pct")
        sl_pct = exit_plan.get("stop_loss_pct")
        decay_dte = exit_plan.get("time_decay_exit_dte")
        if pt_pct or sl_pct:
            ep_parts = []
            if pt_pct:
                ep_parts.append(f"Target {float(pt_pct)*100:.0f}% max profit")
            if sl_pct:
                ep_parts.append(f"SL {float(sl_pct)*100:.0f}% credit")
            if decay_dte is not None:
                ep_parts.append(f"Exit DTE ≤ {decay_dte}")
            lines.append("  Exit Plan: " + " · ".join(ep_parts))

    # ── 3b. CORE SIGNAL & TIMEFRAME CONTEXT (TFSS) — REMOVED ──
    # Section removed per user request: the ⚡ *CORE SIGNAL & TIMEFRAME* block
    # is no longer emitted. The multileg-only refactor upstream already
    # surfaces the relevant trade state; the duplicate signal line was noise.
    # `tfss` and `tf_block` locals are intentionally left in scope (cheap
    # payload reads) but unused — they remain sourced from the payload for
    # any future re-introduction without changing the function signature.

    # ── 4. LIVE BOOK MONITORING & POSITION EXIT ADVICE ──
    live_books = multileg.get("live_books") or []
    closed_items = multileg.get("closed_items") or []
    ai_exit = multileg.get("ai_exit_advice") or exit_advice

    has_current_trade = is_entered or bool(closed_items)
    # Gate on genuine multi-leg activity: an ENTERED badge driven purely by
    # header.trade_entered (e.g. a CORE execution) must not render an empty
    # "MULTI-LEG TRADES" block. Also require at least one visible detail so
    # the section header never renders empty.
    should_show_books = (
        has_ml_activity
        and (has_current_trade or is_holding or bool(ai_exit))
        and (bool(closed_items) or ((is_entered or is_holding) and bool(live_books)) or bool(ai_exit))
    )
    if should_show_books:
        lines.append("")
        lines.append(DIV)
        lines.append("📈 *MULTI-LEG TRADES*")

        if closed_items:
            for c in closed_items:
                c_id = c.get("book_id") or ""
                c_st = str(c.get("strategy_type") or "").replace("_", " ").upper()
                c_pnl = float(c.get("total_pnl") or 0.0)
                c_re = c.get("reason") or "Closed"
                pnl_icon = "🟢" if c_pnl >= 0 else "🔴"
                lines.append(f"• Closed: `{_esc_code(c_id)}` ({c_st}) | {pnl_icon} P&L ₹{c_pnl:,.0f} | {_esc(c_re)}")

        # Show full detail for the new entry in this cycle (is_entered),
        # or active open books when HOLDING with age disambiguation.
        if (is_entered or is_holding) and live_books:
            entered_book_id = multileg.get("book_id")
            # live_books from DB is ordered by opened_at DESC, so live_books[0] is the newest book
            target_books = [b for b in live_books if b.get("book_id") == entered_book_id] if (entered_book_id and is_entered) else live_books
            for b in target_books:
                b_id = b.get("book_id") or ""
                b_st = str(b.get("strategy_type") or "").replace("_", " ").upper()
                b_pnl = float(b.get("total_pnl") or 0.0)
                b_prem = float(b.get("net_premium") or 0.0)
                b_delta = float(b.get("net_delta") or 0.0)
                pnl_icon = "🟢" if b_pnl >= 0 else "🔴"

                age_suffix = ""
                if is_holding and b.get("opened_at"):
                    age = _humanize_age(b.get("opened_at"))
                    if age:
                        age_suffix = f" · entered {age} ago"

                lines.append(f"• Book: `{_esc_code(b_id)}` · {b_st}{age_suffix}")
                lines.append(f"  Net Prem ₹{b_prem:.1f}/lot | {pnl_icon} Total P&L ₹{b_pnl:,.0f} | Δ Net {b_delta:+.2f}")
                live_res_book = header.get("live_res") or (multileg.get("live_res") if multileg else None)
                if live_res_book and live_res_book.get("action") in ("ENTRY_FAILED", "REJECTED", "PARTIAL_FILL_ROLLBACK"):
                    fail_re = live_res_book.get("reason") or "Broker order rejected"
                    lines.append(f"  ⚠️ *Live Broker Failed:* `{_esc(fail_re)}`")

                be_l = b.get("breakeven_lower")
                be_u = b.get("breakeven_upper")
                if be_l and be_u:
                    lines.append(f"  BE: ₹{be_l:,.1f} — ₹{be_u:,.1f}")

                b_legs = b.get("legs") or []
                for l in b_legs:
                    l_side = (l.get("side") or "SELL").upper()
                    l_type = (l.get("option_type") or "").upper()
                    l_strike = float(l.get("strike") or 0.0)
                    l_entry = float(l.get("entry_premium") or 0.0)
                    l_curr = float(l.get("current_premium") or l_entry)
                    s_icon = "🔴" if l_side == "SELL" else "🟢"
                    lines.append(f"    {s_icon} {l_side} {l_strike:.0f} {l_type} | Entry ₹{l_entry:.1f} → Current ₹{l_curr:.1f}")

        if ai_exit:
            ea_act = ai_exit.get("action") if isinstance(ai_exit, dict) else getattr(ai_exit, "action", None)
            if ea_act:
                ea_urg = ai_exit.get("urgency") if isinstance(ai_exit, dict) else getattr(ai_exit, "urgency", "LOW")
                ea_rea = ai_exit.get("reasoning") if isinstance(ai_exit, dict) else getattr(ai_exit, "reasoning", "")
                ea_emoji = {"HOLD": "🔵", "ADJUST": "🔄", "CLOSE": "🔴"}.get(str(ea_act).upper(), "⚙️")
                lines.append(f"• AI Exit Advice: {ea_emoji} *{_esc(ea_act)}* (Urgency: {_esc(ea_urg)})")
                if ea_rea:
                    lines.append(f"  _{_esc(ea_rea)}_")

    # ── 5. AI THESIS ──
    thesis_text = _val(ai_thesis)
    if thesis_text:
        lines.append("")
        lines.append(DIV)
        m_tag = f" ({_esc(ai_model_name)})" if ai_model_name else ""
        if is_holding:
            lines.append(f"💡 *CANDIDATE ENTRY EVALUATION*{m_tag}")
        else:
            lines.append(f"💡 *THESIS & MARKET CONTEXT*{m_tag}")
        for raw_line in thesis_text.splitlines():
            if not raw_line.strip():
                continue
            for chunk in textwrap.wrap(raw_line, width=38):
                lines.append(_esc(chunk))

    matrix_shadow = payload.get("matrix_shadow")
    if matrix_shadow:
        try:
            from src.alerts.matrix_alerts import matrix_digest_line
            m_line = matrix_digest_line(matrix_shadow)
            if m_line:
                lines.append("")
                lines.append(m_line)
        except Exception:
            pass

    if digest_id is None:
        digest_id = str(uuid.uuid4())[:8]

    return digest_id, "\n".join(lines)


def build_digest(
    symbol: str,
    alerts: list[dict],
    fetched_at: str | None = None,
    scan_context: dict | None = None,
    intelligence_text: str | None = None,
    detected_count: int | None = None,
    dedup_suppressed_count: int | None = None,
    digest_id: str | None = None,
    paper_trade_status: dict | None = None,
    live_trade_status: dict | None = None,
    llm_verdict: dict | None = None,
    exit_advice: any = None,
    structured_payload: dict | None = None,
    *,
    details: dict[str, str] | None = None,
) -> tuple[str, str]:
    """BUG-M03 FIX: Consolidated entry point. Always routes to the LLM-consolidated
    template which is the canonical, actively maintained template.
    
    The legacy template (previously behind _LEGACY_DIGEST=True) and the enhanced
    template (build_enhanced_digest) have been merged into build_llm_consolidated_digest
    which handles all rendering paths including no-trade and trade states.
    """
    if structured_payload:
        sym_check = str(symbol or (structured_payload.get("header") or {}).get("symbol") or "").upper()
        is_mcx = any(m in sym_check for m in ("NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"))
        if is_mcx:
            from src.alerts.mcx_digest import build_mcx_timeframe_digest
            d_id, msg = build_mcx_timeframe_digest(structured_payload, digest_id=digest_id, details=details)
        else:
            d_id, msg = build_tfss_timeframe_digest(structured_payload, digest_id=digest_id)
        return d_id, sanitize_mojibake(msg)

    if _LEGACY_DIGEST:
        d_id, msg = _build_digest_legacy(
            symbol,
            alerts,
            fetched_at,
            scan_context,
            intelligence_text,
            detected_count,
            dedup_suppressed_count,
            digest_id=digest_id,
            paper_trade_status=paper_trade_status,
            live_trade_status=live_trade_status,
            llm_verdict=llm_verdict,
            exit_advice=exit_advice,
        )
        return d_id, sanitize_mojibake(msg)

    d_id, msg = build_llm_consolidated_digest(
        symbol,
        alerts,
        fetched_at,
        scan_context,
        detected_count,
        dedup_suppressed_count,
        digest_id,
        paper_trade_status,
        live_trade_status,
        llm_verdict,
        exit_advice=exit_advice,
    )
    return d_id, sanitize_mojibake(msg)


def _build_digest_legacy(
    symbol: str,
    alerts: list[dict],
    fetched_at: str | None = None,
    scan_context: dict | None = None,
    intelligence_text: str | None = None,
    detected_count: int | None = None,
    dedup_suppressed_count: int | None = None,
    digest_id: str | None = None,
    paper_trade_status: dict | None = None,
    live_trade_status: dict | None = None,
    llm_verdict: dict | None = None,
    exit_advice: any = None,
) -> tuple[str, str]:
    """Legacy digest builder — kept for backward compatibility only.
    BUG-M03: This is no longer the primary path. Use build_digest() instead.
    """
    if digest_id is None:
        digest_id = str(uuid.uuid4())[:8]
    try:
        dt = datetime.fromisoformat(fetched_at or "").astimezone(IST)
    except Exception:
        dt = datetime.now(IST)
    ts = dt.strftime("%H:%M IST")

    ctx = scan_context or {}
    _base_sym0 = symbol.upper().strip().split()[0]
    _is_mcx0 = _base_sym0 in {"NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"}
    expiry_val = (
        ctx.get("futures_expiry")
        if (_is_mcx0 and ctx.get("futures_expiry"))
        else ctx.get("expiry")
    )
    exp_fmt, dte_lbl = _format_expiry_and_dte(expiry_val)
    header_extra = (
        f" (Exp: {exp_fmt} | {dte_lbl})"
        if exp_fmt and dte_lbl
        else (f" (Exp: {exp_fmt})" if exp_fmt else "")
    )

    diag = ctx.get("diagnostics", {}) if isinstance(ctx, dict) else {}
    n = len(alerts)
    px_label = _price_label(symbol)
    mp_val = _fmt_val(ctx.get("max_pain"), symbol)
    mp_chg = ctx.get("max_pain_change")
    mp_chg_str = f" ({mp_chg:+.0f})" if mp_chg is not None else ""
    total_ce = _fmt_oi(ctx.get("total_ce_oi", 0))
    total_pe = _fmt_oi(ctx.get("total_pe_oi", 0))

    if not alerts:
        max_oi = float(diag.get("max_oi_delta_pct") or 0)
        max_ltp = float(diag.get("max_atm_ltp_delta_pct") or 0)
        total_detected = int(detected_count or 0)
        deduped = int(dedup_suppressed_count or 0)
        title = "No signals"
        quiet_note = "No threshold crossed. No trade needed."
        if total_detected > 0 and deduped >= total_detected:
            title = "No NEW signals"
            quiet_note = f"Detected `{total_detected}` but dedup suppressed repeats."

        ai_part = ""
        if llm_verdict:
            action = (
                llm_verdict.get("action")
                if isinstance(llm_verdict, dict)
                else getattr(llm_verdict, "action", "")
            )
            conf = (
                llm_verdict.get("confidence")
                if isinstance(llm_verdict, dict)
                else getattr(llm_verdict, "confidence", 0)
            )
            instrument = (
                llm_verdict.get("instrument")
                if isinstance(llm_verdict, dict)
                else getattr(llm_verdict, "instrument", "")
            )
            entry_trigger = (
                llm_verdict.get("entry_trigger")
                if isinstance(llm_verdict, dict)
                else getattr(llm_verdict, "entry_trigger", "")
            )
            stop_loss = (
                llm_verdict.get("stop_loss")
                if isinstance(llm_verdict, dict)
                else getattr(llm_verdict, "stop_loss", "")
            )
            target_1 = (
                llm_verdict.get("target_1")
                if isinstance(llm_verdict, dict)
                else getattr(llm_verdict, "target_1", "")
            )
            thesis = (
                llm_verdict.get("thesis")
                if isinstance(llm_verdict, dict)
                else getattr(llm_verdict, "thesis", "")
            )
            risk = (
                llm_verdict.get("risk_rating")
                if isinstance(llm_verdict, dict)
                else getattr(llm_verdict, "risk_rating", "")
            )

            action_emoji = {"GO_LONG": "🟢", "GO_SHORT": "🔴", "NO_TRADE": "⚪"}.get(
                action, "❓"
            )
            m_name = (
                llm_verdict.get("model_name")
                if isinstance(llm_verdict, dict)
                else getattr(llm_verdict, "model_name", None)
            )
            m_str = f" [{_esc(m_name)}]" if m_name else ""
            ai_part = (
                f"\n{action_emoji} *AI Trade Plan*{m_str} ({action}, {conf}%)\n"
                f"📋 Contract: {_esc(instrument)}\n"
                f"🎯 Entry: {_esc(entry_trigger)}\n"
                f"🛑 SL: {_esc(stop_loss)} | T1: {_esc(target_1)}\n"
                f"💡 {_esc(thesis)}\n"
                f"⚠️ Risk: {_esc(risk)}\n"
            )

        msg = "\n".join(
            [
                f"\U0001f4ca *{symbol}*{header_extra} | {ts} | {title}",
                f"{'━' * 15}",
                f"{px_label} `{_fmt_num(ctx.get('underlying'))}` | MP `{mp_val}{mp_chg_str}` | PCR `{_fmt_num(ctx.get('pcr'), 2)}` | OI CE `{total_ce}` PE `{total_pe}`",
                f"{EMOJI_WHITE} *Market quiet*",
                quiet_note,
                ai_part,
                f"OI max `{max_oi:.2f}%` | ATM LTP max `{max_ltp:.2f}%`",
                f"_#{digest_id} · all symbols enabled_",
                f"{'━' * 15}",
            ]
        )
        return digest_id, _fit_telegram(msg, digest_id)

    sorted_alerts = sorted(
        alerts, key=lambda a: _SEV_ORDER.get(a.get("severity", "LOW"), 2)
    )
    high = sum(a.get("severity") == "HIGH" for a in alerts)
    med = sum(a.get("severity") == "MEDIUM" for a in alerts)
    low = sum(a.get("severity") == "LOW" for a in alerts)

    intel_raw = (
        intelligence_text
        if intelligence_text is not None
        else generate_intelligence(symbol, alerts, scan_context=scan_context)
    )
    intel = _parse_intelligence(intel_raw)
    emoji, label = _VERDICT_STYLE.get(intel["verdict"], (EMOJI_WHITE, "NEUTRAL"))
    confidence = int(intel["confidence"] or 0)
    action = intel["action"] or _default_action(label, confidence)
    warning = intel["warning"] or (
        "Chart/OI mismatch. Wait."
        if intel["conflict"]
        else "Use trigger candle + stop loss."
    )

    counts = " ".join(
        x
        for x in [
            f"{EMOJI_RED} {high} high" if high else "",
            f"{EMOJI_YELLOW} {med} med" if med else "",
            f"{EMOJI_BLUE} {low} low" if low else "",
        ]
        if x
    )

    lines = [
        f"\U0001f4ca *{symbol}*{header_extra} | {ts} | {n} signals",
        f"{'━' * 15}",
        counts or "No severity count",
        f"{px_label} `{_fmt_num(ctx.get('underlying'))}` | ATM `{_fmt_num(ctx.get('atm_strike'))}` | MP `{mp_val}{mp_chg_str}` | PCR `{_fmt_num(ctx.get('pcr'), 2)}` | OI CE `{total_ce}` PE `{total_pe}`",
        f"{emoji} *{_esc(label)}* - {_esc(_clip(intel['verdict'], 45))}",
    ]
    # Get price change values - preserve None to detect missing data
    price_change_pct = ctx.get("price_change_pct")
    price_change_points = ctx.get("price_change_points")

    try:
        d_spot = float(price_change_pct) if price_change_pct is not None else 0.0
    except Exception:
        d_spot = 0.0
    try:
        d_points = float(price_change_points or 0.0)
    except Exception:
        d_points = 0.0

    pct_digits = 3 if abs(d_spot) < 0.01 and d_spot != 0 else 2

    # If price_change_pct is None (no previous data), show "no prev data" instead of "flat"
    if price_change_pct is None:
        spot_delta = "no prev data"
    elif abs(d_points) < 0.05 and abs(d_spot) < 0.005:
        spot_delta = "flat"
    else:
        spot_delta = (
            f"{_fmt_signed(d_points, 1)} (`{_fmt_signed(d_spot, pct_digits)}%`)"
        )
    lines.append(
        f"Δ prev scan: {px_label} `{spot_delta}` | CE OI `{_fmt_oi(ctx.get('ce_oi_change', 0))}` | PE OI `{_fmt_oi(ctx.get('pe_oi_change', 0))}`"
    )
    if intel["desc"]:
        lines.append(_esc(_clip(intel["desc"], 100)))
    lines.append(f"Confidence: `{_bar(confidence)}`")

    lines += [
        "",
        "\U0001f3af *What to do*",
        f"• {_esc(_clip(action, 150))}",
        f"• {_esc(_clip(warning, 130))}",
    ]
    if intel["paper"]:
        lines.append(f"• Paper: {_esc(_clip(intel['paper'], 120))}")

    levels = []
    if ctx.get("support") is not None:
        levels.append(f"S `{_fmt_num(ctx.get('support'))}`")
    if ctx.get("resistance") is not None:
        levels.append(f"R `{_fmt_num(ctx.get('resistance'))}`")
    if ctx.get("max_pain") is not None:
        levels.append(f"MP `{_fmt_num(ctx.get('max_pain'))}`")
    if levels:
        lines += ["", "\U0001f4cd *Key levels*", " | ".join(levels)]

    chart_payload = _chart_payload_for_symbol(ctx, symbol)
    candle_lines = []
    for tf in ("1h", "3h"):
        tf_data = chart_payload.get(tf)
        if isinstance(tf_data, dict):
            candle_lines.append(_candle_line(tf, tf_data))
    if candle_lines:
        lines += ["", f"{EMOJI_CANDLES} *Candles (1H / 3H)*", *candle_lines]

    ce_oi = ctx.get("total_ce_oi", 0)
    pe_oi = ctx.get("total_pe_oi", 0)
    ce_chg = ctx.get("ce_oi_change", 0)
    pe_chg = ctx.get("pe_oi_change", 0)
    if ce_oi or pe_oi:
        lines += [
            "",
            "\U0001f9ee *OI pulse*",
            f"CE `{_fmt_oi(ce_oi)}` {_delta_color(ce_chg)} | PE `{_fmt_oi(pe_oi)}` {_delta_color(pe_chg)}",
        ]
        if intel["oi_note"]:
            lines.append(_esc(_clip(intel["oi_note"], 120)))

    cap = 8 if high >= 5 else 10
    lines += ["", "\U0001f4e1 *Top signals*"]
    for alert in sorted_alerts[:cap]:
        badge = {"HIGH": EMOJI_RED, "MEDIUM": EMOJI_YELLOW, "LOW": EMOJI_BLUE}.get(
            alert.get("severity", "LOW"), EMOJI_BLUE
        )
        lines.append(f"{badge} {_esc(_clip(_signal_line(alert), 130))}")
    hidden = len(sorted_alerts) - cap
    if hidden > 0:
        lines.append(f"...and {hidden} more signals.")

    bull = _clip(intel["bull"][0], 110) if intel["bull"] else "No strong bullish factor"
    bear = _clip(intel["bear"][0], 110) if intel["bear"] else "No strong bearish factor"
    lines += ["", "\u2696\ufe0f *Balance*"]
    if _is_bullish_verdict(intel["verdict"]):
        lines += [
            f"{EMOJI_GREEN} Primary: {_esc(bull)}",
            f"{EMOJI_YELLOW} Caution: {_esc(bear)}",
        ]
    elif _is_bearish_verdict(intel["verdict"]):
        lines += [
            f"{EMOJI_RED} Primary: {_esc(bear)}",
            f"{EMOJI_YELLOW} Caution: {_esc(bull)}",
        ]
    else:
        lines += [f"{EMOJI_GREEN} {_esc(bull)}", f"{EMOJI_RED} {_esc(bear)}"]

    lines += [
        "",
        f"\U0001f30a *Trend:* {_esc(_trend_text(intel['trend'], intel['verdict']))}",
    ]
    if llm_verdict:
        # Support both new (action-oriented) and old (bias-oriented) schemas
        action = (
            llm_verdict.get("action")
            if isinstance(llm_verdict, dict)
            else getattr(llm_verdict, "action", "")
        )
        conf = (
            llm_verdict.get("confidence")
            if isinstance(llm_verdict, dict)
            else getattr(llm_verdict, "confidence", 0)
        )
        instrument = (
            llm_verdict.get("instrument")
            if isinstance(llm_verdict, dict)
            else getattr(llm_verdict, "instrument", "")
        )
        entry_trigger = (
            llm_verdict.get("entry_trigger")
            if isinstance(llm_verdict, dict)
            else getattr(llm_verdict, "entry_trigger", "")
        )
        stop_loss = (
            llm_verdict.get("stop_loss")
            if isinstance(llm_verdict, dict)
            else getattr(llm_verdict, "stop_loss", "")
        )
        target_1 = (
            llm_verdict.get("target_1")
            if isinstance(llm_verdict, dict)
            else getattr(llm_verdict, "target_1", "")
        )
        thesis = (
            llm_verdict.get("thesis")
            if isinstance(llm_verdict, dict)
            else getattr(llm_verdict, "thesis", "")
        )
        risk = (
            llm_verdict.get("risk_rating")
            if isinstance(llm_verdict, dict)
            else getattr(llm_verdict, "risk_rating", "")
        )
        invalidation = (
            llm_verdict.get("invalidation")
            if isinstance(llm_verdict, dict)
            else getattr(llm_verdict, "invalidation", "")
        )

        action_emoji = {
            "GO_LONG": EMOJI_GREEN,
            "GO_SHORT": EMOJI_RED,
            "NO_TRADE": EMOJI_WHITE,
        }.get(action, EMOJI_YELLOW)
        m_name = (
            llm_verdict.get("model_name")
            if isinstance(llm_verdict, dict)
            else getattr(llm_verdict, "model_name", None)
        )
        m_str = f" [{_esc(m_name)}]" if m_name else ""
        lines += [
            "",
            f"{action_emoji} *AI Trade Plan*{m_str} ({_esc(action)}, {conf}%)",
            f"📋 {_esc(instrument)}",
            f"🎯 Entry: {_esc(entry_trigger)}",
            f"🛑 SL: {_esc(stop_loss)} | T1: {_esc(target_1)}",
            f"💡 {_esc(thesis)}",
            f"⚠️ Risk: {_esc(risk)} | Invalidation: {_esc(invalidation)}",
        ]
    if paper_trade_status:
        lines += [
            "",
            "🤖 *PAPER TRADE STATUS*",
            _format_paper_trade_status(paper_trade_status),
        ]
    if live_trade_status:
        lines += [
            "",
            "🟢 *LIVE/SHADOW TRADE STATUS*",
            _format_trade_status(live_trade_status, is_live=True),
        ]
    lines += ["", f"_#{digest_id} · {n} signals · all symbols enabled_"]
    lines += [f"{'━' * 15}"]
    return digest_id, _fit_telegram("\n".join(lines), digest_id)


# ═══════════════════════════════════════════════════════════════════════════
# ENHANCED TELEGRAM TEMPLATE  (redesigned)
# ═══════════════════════════════════════════════════════════════════════════

DIVIDER = "\u2500" * 15  # single canonical divider


def _verdict_bias(verdict: str) -> str:
    """Map verdict -> one canonical bias string. Single source of truth."""
    if _is_bullish_verdict(verdict):
        return "BULLISH"
    if _is_bearish_verdict(verdict):
        return "BEARISH"
    return "NEUTRAL"


def _oi_flow_read(ce_change, pe_change) -> tuple[str, str]:
    """
    Interpret CE/PE OI deltas. Returns (bias, human_text).
    Handles all four quadrants INCLUDING both-negative (both unwinding),
    which the old code wrongly collapsed to 'NEUTRAL'.
    """
    try:
        ce = float(ce_change or 0)
        pe = float(pe_change or 0)
    except Exception:
        ce = pe = 0.0

    EPS = 1.0  # ignore noise around zero
    ce_up, ce_dn = ce > EPS, ce < -EPS
    pe_up, pe_dn = pe > EPS, pe < -EPS

    if pe_up and ce_dn:
        return "BULLISH", "PE buildup + CE unwinding"
    if ce_up and pe_dn:
        return "BEARISH", "CE buildup + PE unwinding"
    if ce_up and pe_up:
        # whoever builds more wins; near-equal = genuine standoff
        if pe > ce * 1.5:
            return "BULLISH", "Both building, PE-heavy"
        if ce > pe * 1.5:
            return "BEARISH", "Both building, CE-heavy"
        return "NEUTRAL", "Both CE & PE buildup"
    if ce_dn and pe_dn:
        # BOTH UNWINDING — direction = whoever exits faster
        if pe < ce * 1.5:  # pe more negative
            return "BEARISH", "Both unwinding, PE exits faster"
        if ce < pe * 1.5:
            return "BULLISH", "Both unwinding, CE exits faster"
        return "NEUTRAL", "Both sides unwinding"
    return "NEUTRAL", "No decisive OI flow"


def _net_oi_delta(alerts: list[dict], scan_context: dict) -> tuple[int, int]:
    """Net CE / PE OI change. Prefer scan_context, fall back to summing alerts."""
    ce = scan_context.get("ce_oi_change")
    pe = scan_context.get("pe_oi_change")
    if ce is not None and pe is not None:
        try:
            return int(ce), int(pe)
        except Exception:
            pass
    ce_net = pe_net = 0
    for a in alerts:
        d = _detail(a)
        prev, curr = d.get("prev_oi"), d.get("curr_oi")
        if prev and curr is not None:
            delta = int(curr) - int(prev)
            if (a.get("option_type") or "") == "CE":
                ce_net += delta
            else:
                pe_net += delta
    return ce_net, pe_net


def _classify_regime(
    alerts: list[dict], scan_context: dict, verdict: str
) -> tuple[str, str, bool]:
    """
    Returns (regime, banner_text, no_trade).
    Backstop for the engine: catches mass two-sided unwinding even if a verdict
    leaks through. Also honors a non-directional verdict as NO-TRADE.
    """
    oi = [a for a in alerts if a.get("alert_type") in {"OI_SPIKE", "OI_UNWIND"}]
    ce_net, pe_net = _net_oi_delta(alerts, scan_context)

    if oi:
        unwind = sum(1 for a in oi if a.get("alert_type") == "OI_UNWIND")
        ratio = unwind / len(oi)
        both_shrink = ce_net < 0 and pe_net < 0
        if ratio >= 0.7 and both_shrink and len(oi) >= 6:
            return (
                "SQUARING",
                f"POSITION SQUARING - both sides exiting ({unwind}/{len(oi)} unwinds)",
                True,
            )

    if _verdict_bias(verdict) == "NEUTRAL":
        oi_bias, _ = _oi_flow_read(ce_net, pe_net)
        if oi_bias != "NEUTRAL":
            return (
                "NO_EDGE",
                f"NO DIRECTIONAL EDGE - conflicting signals ({oi_bias} flow)",
                True,
            )
        return ("NO_EDGE", "NO DIRECTIONAL EDGE - mixed / rangebound", True)

    return ("TRADEABLE", "", False)


def _calculate_signal_strength(
    alerts: list[dict], intel: dict, scan_context: dict, chart_payload: dict
) -> int:
    """
    Heuristic 30-100 score. NOT a probability. Rendered as a 'signal strength'
    label, never as a confidence percentage, because it is uncalibrated.
    """
    score = 50

    max_oi_pct = 0.0
    for alert in alerts:
        detail = _detail(alert)
        if alert.get("alert_type") in {"OI_SPIKE", "OI_UNWIND"}:
            max_oi_pct = max(max_oi_pct, abs(float(detail.get("pct_change", 0))))
    if max_oi_pct > 200:
        score += 40
    elif max_oi_pct > 100:
        score += 30
    elif max_oi_pct > 50:
        score += 20
    elif max_oi_pct > 30:
        score += 10

    candles_1h = chart_payload.get("1h", {}).get("sentiment", "").upper()
    candles_3h = chart_payload.get("3h", {}).get("sentiment", "").upper()
    verdict = intel.get("verdict", "")
    is_bull = _is_bullish_verdict(verdict)
    is_bear = _is_bearish_verdict(verdict)

    if is_bull:
        if candles_1h == "BULLISH" and candles_3h == "BULLISH":
            score += 15
        elif candles_1h == "BULLISH" or candles_3h == "BULLISH":
            score += 10
        elif candles_1h == "BEARISH" or candles_3h == "BEARISH":
            score -= 15
    elif is_bear:
        if candles_1h == "BEARISH" and candles_3h == "BEARISH":
            score += 15
        elif candles_1h == "BEARISH" or candles_3h == "BEARISH":
            score += 10
        elif candles_1h == "BULLISH" or candles_3h == "BULLISH":
            score -= 15

    pcr = float(scan_context.get("pcr", 1.0) or 1.0)
    if is_bull and pcr > 1.2:
        score += 5
    elif is_bear and pcr < 0.8:
        score += 5

    if sum(1 for a in alerts if a.get("severity") == "HIGH") >= 3:
        score += 5

    # OI flow agreeing with verdict adds, disagreeing subtracts
    oi_bias, _ = _oi_flow_read(
        scan_context.get("ce_oi_change", 0), scan_context.get("pe_oi_change", 0)
    )
    vbias = _verdict_bias(verdict)
    if oi_bias != "NEUTRAL" and vbias != "NEUTRAL":
        score += 8 if oi_bias == vbias else -12

    return max(30, min(100, score))


def _strength_label(score: int) -> str:
    if score >= 75:
        return "STRONG"
    if score >= 60:
        return "MODERATE"
    if score >= 45:
        return "WEAK"
    return "VERY WEAK"


def _find_key_signal(alerts: list[dict]) -> dict:
    if not alerts:
        return {}
    oi_alerts = [a for a in alerts if a.get("alert_type") in {"OI_SPIKE", "OI_UNWIND"}]
    if oi_alerts:
        return max(oi_alerts, key=lambda a: abs(float(_detail(a).get("pct_change", 0))))
    high_alerts = [a for a in alerts if a.get("severity") == "HIGH"]
    if high_alerts:
        return high_alerts[0]
    return alerts[0]


def _key_signal_supports_verdict(alert: dict, verdict: str) -> bool:
    """Does the headline signal actually agree with the verdict bias?"""
    if not alert:
        return False
    atype = alert.get("alert_type", "")
    opt = alert.get("option_type") or ""
    vbias = _verdict_bias(verdict)
    sig_bias = "NEUTRAL"
    if atype == "OI_UNWIND":
        sig_bias = (
            "BULLISH" if opt == "CE" else "BEARISH"
        )  # CE unwind=bull, PE unwind=bear
    elif atype == "OI_SPIKE":
        sig_bias = (
            "BEARISH" if opt == "CE" else "BULLISH"
        )  # CE buildup=bear, PE buildup=bull
    return sig_bias == vbias and sig_bias != "NEUTRAL"


def _format_key_signal(alert: dict, verdict: str = "") -> str:
    if not alert:
        return "No dominant signal -> mixed, no clear direction"
    detail = _detail(alert)
    atype = alert.get("alert_type", "")
    strike = alert.get("strike")
    opt = alert.get("option_type") or ""
    leg = f"{_fmt_num(strike)} {opt}".strip() if strike else ""

    if atype == "OI_SPIKE":
        pct = float(detail.get("pct_change", 0))
        prev_oi = _fmt_oi(detail.get("prev_oi", 0)) if detail.get("prev_oi") else "?"
        curr_oi = _fmt_oi(detail.get("curr_oi", 0)) if detail.get("curr_oi") else "?"
        interp = "Resistance wall forming" if opt == "CE" else "Support building"
        body = f"{leg}: OI SPIKE {pct:+.1f}% ({prev_oi}->{curr_oi})\n   -> {interp}"
    elif atype == "OI_UNWIND":
        pct = float(detail.get("pct_change", 0))
        interp = "Bulls exiting" if opt == "PE" else "Bears covering shorts"
        body = f"{leg}: OI UNWINDING {pct:.1f}%\n   -> {interp}"
    elif atype == "BUILDUP_CLASSIFY":
        body = f"{leg}: {detail.get('buildup_type', '').upper()}\n   -> OI {detail.get('oi_pct', 0):+.1f}% | LTP {detail.get('ltp_pct', 0):+.1f}%"
    else:
        body = _signal_line(alert)

    # Bug 4 fix: flag when headline signal contradicts the verdict
    if verdict and not _key_signal_supports_verdict(alert, verdict):
        body += "\n   \u26a0\ufe0f Note: headline signal does not confirm the verdict"
    return body


def _build_market_structure(alerts: list[dict], verdict: str) -> str:
    """CE/PE buildup & unwinding. Boilerplate 'What This Means' removed."""
    ce_b, pe_b, ce_u, pe_u = [], [], [], []
    for alert in alerts:
        detail = _detail(alert)
        atype = alert.get("alert_type", "")
        strike = alert.get("strike")
        opt = alert.get("option_type") or ""
        sev = alert.get("severity", "LOW")
        if not strike or not opt:
            continue
        leg = f"{_fmt_num(strike)} {opt}"
        pct = float(detail.get("pct_change", 0))
        tag = f"[{sev.title()}]"
        if atype == "OI_SPIKE":
            (ce_b if opt == "CE" else pe_b).append(f"\u2022 {leg}: {pct:+.1f}% {tag}")
        elif atype == "OI_UNWIND":
            (ce_u if opt == "CE" else pe_u).append(f"\u2022 {leg}: {pct:.1f}% {tag}")
        elif atype == "BUILDUP_CLASSIFY":
            bt = detail.get("buildup_type", "")
            if "Buildup" in bt:
                (ce_b if opt == "CE" else pe_b).append(f"\u2022 {leg}: {bt} {tag}")
            elif "Unwinding" in bt:
                (ce_u if opt == "CE" else pe_u).append(f"\u2022 {leg}: {bt} {tag}")

    lines = []
    is_bear = _is_bearish_verdict(verdict)
    is_bull = _is_bullish_verdict(verdict)
    if is_bear:
        if ce_b:
            lines += ["Call (CE) Activity:", *ce_b[:4]]
        if pe_u:
            lines += ["Put (PE) Unwinding:", *pe_u[:4]]
    elif is_bull:
        if pe_b:
            lines += ["Put (PE) Activity:", *pe_b[:4]]
        if ce_u:
            lines += ["Call (CE) Unwinding:", *ce_u[:4]]
    else:
        if ce_b:
            lines += ["Call (CE) Activity:", *ce_b[:3]]
        if pe_b:
            lines += ["Put (PE) Activity:", *pe_b[:3]]
    return "\n".join(lines) if lines else "No significant OI structure changes"


def _build_trading_plan(
    symbol: str, verdict: str, strength: int, scan_context: dict, intel: dict
) -> str:
    """
    Plan with explicit entry/stop/target levels. Consolidated for brevity.
    """
    lines = []
    px = _price_label(symbol).lower()
    offset = _get_symbol_offset(symbol)
    fmt = lambda v: _fmt_val(v, symbol)
    support = scan_context.get("support")
    resistance = scan_context.get("resistance")
    atm = scan_context.get("atm_strike")
    is_bear = _is_bearish_verdict(verdict)
    is_bull = _is_bullish_verdict(verdict)

    # 1. Recommended
    rec = []
    if is_bear and resistance:
        rec.append(
            f"\u2022 Sell {fmt(resistance)} CE / {fmt(resistance + offset)} CE (premium at resistance)"
        )
        if support:
            rec.append(
                f"\u2022 Sell {fmt(support)} PE only if {px} holds above {fmt(support)}"
            )
    elif is_bull and support:
        rec.append(
            f"\u2022 Sell {fmt(support)} PE / {fmt(support - offset)} PE (premium at support)"
        )
        if resistance:
            rec.append(
                f"\u2022 Buy {fmt(resistance)} CE only if {px} breaks {fmt(resistance)} with volume"
            )
    else:
        if atm:
            rec.append(f"\u2022 Sell {fmt(atm + offset)} CE + {fmt(atm - offset)} PE")
        rec.append("\u2022 Wait for breakout confirmation")
    if rec:
        lines.append("Recommended:")
        lines.extend(rec)

    # 2. Avoid
    avoid = []
    if is_bear:
        avoid.append("\u2022 Buying CEs (trend is downward)")
        if support:
            avoid.append(f"\u2022 Selling PEs below {fmt(support)}")
    elif is_bull:
        avoid.append("\u2022 Buying PEs (trend is upward)")
        if resistance:
            avoid.append(f"\u2022 Selling CEs above {fmt(resistance)}")
    else:
        avoid.append("\u2022 Directional bets (no clear edge)")
    if avoid:
        lines.append("\nAvoid:")
        lines.extend(avoid)

    # 3. Levels
    lvls = []
    if is_bear and resistance:
        lvls.append(f"\u2022 Stop: {px} closes above {fmt(resistance + offset)}")
        if support:
            lvls.append(f"\u2022 Target: {fmt(support)}, then {fmt(support - offset)}")
    elif is_bull and support:
        # Bug 2 fix: stop is support - offset, NOT an arbitrary far level
        lvls.append(f"\u2022 Stop: {px} closes below {fmt(support - offset)}")
        if resistance:
            lvls.append(
                f"\u2022 Target: {fmt(resistance)}, then {fmt(resistance + offset)}"
            )
    else:
        if resistance and support:
            lvls.append(
                f"\u2022 Invalidation: break of {fmt(resistance)} or {fmt(support)}"
            )
    if lvls:
        lines.append("\nLevels:")
        lines.extend(lvls)

    extra_notes = []
    if strength < 60:
        extra_notes.append("\u2022 Low signal strength -> reduce size")
    if intel.get("conflict"):
        extra_notes.append(f"\u2022 \u26a0\ufe0f {intel['conflict']}")
    if extra_notes:
        lines.append("")
        lines.extend(extra_notes)

    return "\n".join(lines)


def _build_confirmation_section(
    chart_payload: dict, scan_context: dict, verdict: str
) -> str:
    """Candles + OI flow. Uses the SAME _oi_flow_read as the strength calc."""
    lines = []
    c1 = chart_payload.get("1h", {}).get("sentiment", "NEUTRAL").upper()
    c3 = chart_payload.get("3h", {}).get("sentiment", "NEUTRAL").upper()

    def arrow(s):
        if s == "BULLISH":
            return f"{EMOJI_GREEN} \u25b2"
        if s == "BEARISH":
            return f"{EMOJI_RED} \u25bc"
        return f"{EMOJI_WHITE} \u2192"

    vbias = _verdict_bias(verdict)
    conflict = ""
    if vbias == "BULLISH" and "BEARISH" in (c1, c3):
        conflict = " \u26a0\ufe0f CONFLICT"
    elif vbias == "BEARISH" and "BULLISH" in (c1, c3):
        conflict = " \u26a0\ufe0f CONFLICT"
    lines.append(
        f"\u2022 *Candles:* 1H {c1} {arrow(c1)} | 3H {c3} {arrow(c3)}{conflict}"
    )

    oi_bias, oi_text = _oi_flow_read(
        scan_context.get("ce_oi_change", 0), scan_context.get("pe_oi_change", 0)
    )
    if oi_bias == vbias and vbias != "NEUTRAL":
        agree_lbl = "*[agrees with verdict]*"
    elif oi_bias != "NEUTRAL" and vbias != "NEUTRAL" and oi_bias != vbias:
        agree_lbl = f"*[disagrees with verdict]*"
    else:
        agree_lbl = ""

    agree_part = f" {agree_lbl}" if agree_lbl else ""
    lines.append(f"\u2022 *OI Flow:* {oi_text} -> {oi_bias}{agree_part}")
    return "\n".join(lines)


def _build_bottom_line(
    symbol: str, verdict: str, strength: int, key_signal_alert: dict, scan_context: dict
) -> str:
    is_bear = _is_bearish_verdict(verdict)
    is_bull = _is_bullish_verdict(verdict)
    offset = _get_symbol_offset(symbol)
    setup = _strength_label(strength).capitalize()
    direction = "bearish" if is_bear else ("bullish" if is_bull else "neutral")
    resistance = scan_context.get("resistance")
    support = scan_context.get("support")
    fmt = lambda v: _fmt_val(v, symbol)

    if is_bear and resistance:
        key_level = f"{fmt(resistance)} as resistance"
        trade = f"Sell CEs {fmt(resistance)}-{fmt(resistance + offset)}"
        watch = (
            f"Break of {fmt(support)} = accelerated fall"
            if support
            else "Watch for breakdown"
        )
    elif is_bull and support:
        key_level = f"{fmt(support)} as support"
        trade = f"Sell PEs {fmt(support)}-{fmt(support - offset)}"
        watch = (
            f"Break of {fmt(resistance)} = rally"
            if resistance
            else "Watch for breakout"
        )
    else:
        key_level = "range-bound"
        trade = "Range trade or wait"
        watch = "Patience"

    note = (
        f"Low strength ({strength}/100) - avoid directional"
        if strength < 60
        else "Multiple confirmations"
    )
    return f"{setup} {direction} setup, {key_level}. {note}. Trade: {trade}. {watch}."


def build_enhanced_digest(
    symbol: str,
    alerts: list[dict],
    fetched_at: str | None = None,
    scan_context: dict | None = None,
    intelligence_text: str | None = None,
    detected_count: int | None = None,
    dedup_suppressed_count: int | None = None,
    digest_id: str | None = None,
    paper_trade_status: dict | None = None,
    live_trade_status: dict | None = None,
    llm_verdict: dict | None = None,
    exit_advice: any = None,
) -> tuple[str, str]:
    if digest_id is None:
        digest_id = str(uuid.uuid4())[:8]
    try:
        dt = datetime.fromisoformat(fetched_at or "").astimezone(IST)
    except Exception:
        dt = datetime.now(IST)
    ts = dt.strftime("%d %b, %H:%M")

    ctx = scan_context or {}
    _base_sym1 = symbol.upper().strip().split()[0]
    _is_mcx1 = _base_sym1 in {"NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"}
    expiry_val = (
        ctx.get("futures_expiry")
        if (_is_mcx1 and ctx.get("futures_expiry"))
        else ctx.get("expiry")
    )
    exp_fmt, dte_lbl = _format_expiry_and_dte(expiry_val)
    px_label = _price_label(symbol)

    if not alerts:
        return build_digest(
            symbol,
            alerts,
            fetched_at,
            scan_context,
            intelligence_text,
            detected_count,
            dedup_suppressed_count,
            digest_id=digest_id,
            paper_trade_status=paper_trade_status,
            live_trade_status=live_trade_status,
            llm_verdict=llm_verdict,
            exit_advice=exit_advice,
        )

    intel_raw = (
        intelligence_text
        if intelligence_text is not None
        else generate_intelligence(symbol, alerts, scan_context=scan_context)
    )
    intel = _parse_intelligence(intel_raw)
    verdict = intel.get("verdict", "Sideways")
    emoji, label = _VERDICT_STYLE.get(verdict, (EMOJI_WHITE, "NEUTRAL"))

    chart_payload = _chart_payload_for_symbol(ctx, symbol)
    strength = _calculate_signal_strength(alerts, intel, ctx, chart_payload)
    s_label = _strength_label(strength)
    filled = round(strength / 10)
    s_bar = ("\u2588" * filled) + ("\u2591" * (10 - filled))

    key_signal_alert = _find_key_signal(alerts)
    key_signal_formatted = _format_key_signal(key_signal_alert, verdict)

    # price delta (unchanged logic)
    pcp = ctx.get("price_change_pct")
    pcpt = ctx.get("price_change_points")
    try:
        d_spot = float(pcp) if pcp is not None else 0.0
    except Exception:
        d_spot = 0.0
    try:
        d_points = float(pcpt or 0.0)
    except Exception:
        d_points = 0.0
    pct_digits = 3 if abs(d_spot) < 0.01 and d_spot != 0 else 2
    if pcp is None:
        spot_delta = "no prev data"
    elif abs(d_points) < 0.05 and abs(d_spot) < 0.005:
        spot_delta = "flat"
    else:
        spot_delta = (
            f"{_fmt_signed(d_points, 1)} (`{_fmt_signed(d_spot, pct_digits)}%`)"
        )

    # ── Decision
    def sec(title, body):
        return ["", title, body]

    spot_delta_clean = spot_delta.replace("`", "")
    spot_delta_str = (
        f" ({spot_delta_clean})"
        if spot_delta != "flat" and spot_delta != "no prev data"
        else ""
    )
    oi_unwind_note = ""
    ce_net, pe_net = _net_oi_delta(alerts, ctx)
    if ce_net < 0 and pe_net < 0:
        oi_unwind_note = " (Both Unwinding)"
    elif ce_net > 0 and pe_net > 0:
        oi_unwind_note = " (Both Building)"

    # ── Header (always) ────────────────────────────────────────────────────
    spot_val = _fmt_val(ctx.get("underlying"), symbol)
    atm_val = _fmt_val(ctx.get("atm_strike"), symbol)
    pcr_val = _fmt_num(ctx.get("pcr"), 2)
    mp_val = _fmt_val(ctx.get("max_pain"), symbol)
    mp_chg = ctx.get("max_pain_change")
    mp_chg_str = f" ({mp_chg:+.0f})" if mp_chg is not None else ""
    total_ce = _fmt_oi(ctx.get("total_ce_oi", 0))
    total_pe = _fmt_oi(ctx.get("total_pe_oi", 0))

    td = ctx.get("trade_decision") or {}
    td_action = str(td.get("action") or "").upper()
    td_status_raw = str(td.get("status") or "BLOCKED").upper()
    if td_status_raw in ["ENTERED", "OPEN", "TRIGGERED", "LIVE_ENTERED"] and td_action not in ["BLOCK", "NO_ACTION"]:
        td_status = "🟢 Entered"
    else:
        td_status = "✗ Not entered"

    if exp_fmt:
        if exp_fmt.startswith("0"):
            exp_fmt = exp_fmt[1:]
        expiry_str = f"🗓 Expiry {exp_fmt}"
    else:
        expiry_str = "🗓 Expiry N/A"
        
    dte_str = f"{dte_lbl}" if dte_lbl else "N/A DTE"
    
    spot_str = f"₹{spot_val}" if not str(spot_val).startswith("₹") else spot_val
    
    lines = [
        f"\U0001f4ca *{symbol}* · {ts} IST  {td_status}",
        f"{expiry_str} · {dte_str} | Spot {spot_str}",
        f"{px_label} `{spot_val}{spot_delta_str}` | ATM `{atm_val}` | MP `{mp_val}{mp_chg_str}` | PCR `{pcr_val}` | OI CE `{total_ce}` PE `{total_pe}`",
        f"Net OI \u0394: CE `{_fmt_oi(ce_net)}` | PE `{_fmt_oi(pe_net)}`{oi_unwind_note}",
        DIVIDER,
    ]

    # ── Decision gate: regime backstop + verdict ──────────────────────────
    regime, banner_text, no_trade = _classify_regime(alerts, ctx, verdict)
    vbias = _verdict_bias(verdict)

    c1 = chart_payload.get("1h", {}).get("sentiment", "NEUTRAL").upper()
    c3 = chart_payload.get("3h", {}).get("sentiment", "NEUTRAL").upper()
    has_conflict = (vbias == "BULLISH" and "BEARISH" in (c1, c3)) or (
        vbias == "BEARISH" and "BULLISH" in (c1, c3)
    )

    def _compress_fallback_section(section_lines: any) -> str:
        if isinstance(section_lines, str):
            section_lines = section_lines.split("\n")
        return " | ".join(l.strip() for l in section_lines if l.strip())

    confirmation = _compress_fallback_section(
        _build_confirmation_section(chart_payload, ctx, verdict)
    )

    if no_trade:
        # NO-TRADE banner. Plan suppressed — no fake entries on squaring.
        lines += [
            f"\U0001f6d1 *NO TRADE* - {banner_text}",
            "Stand aside. No directional edge this scan.",
            "",
            f"{px_label} `{spot_val}` | ATM `{atm_val}` | MP `{mp_val}{mp_chg_str}` | PCR `{pcr_val}` | OI CE `{total_ce}` PE `{total_pe}`",
            f"Net OI flow: CE `{_fmt_oi(ce_net)}` | PE `{_fmt_oi(pe_net)}`",
        ]
        if vbias != "NEUTRAL":
            lines.append(
                f"\u26a0\ufe0f Engine verdict was {label} ({strength}/100) - not confirmed by flow"
            )
        lines += sec(
            "\u26a1 *WHY NO TRADE*",
            _build_no_trade_reason(regime, ce_net, pe_net, verdict, strength),
        )
        lines += sec("\U0001f4ca *BIGGEST MOVES*", _build_biggest_moves(alerts))
        lines += sec("\U0001f4c8 *CONFIRMATION*", confirmation)
        if paper_trade_status:
            lines += sec(
                "🤖 *PAPER TRADE STATUS*",
                _format_paper_trade_status(paper_trade_status),
            )
        if live_trade_status:
            lines += sec(
                "🟢 *LIVE/SHADOW TRADE STATUS*",
                _format_trade_status(live_trade_status, is_live=True),
            )
        lines += ["", f"_#{digest_id}_", DIVIDER]
        return digest_id, _fit_telegram("\n".join(lines), digest_id)

    # ── TRADEABLE path ─────────────────────────────────────────────────────
    market_structure = _compress_fallback_section(
        _build_market_structure(alerts, verdict)
    )
    trading_plan = _compress_fallback_section(
        _build_trading_plan(symbol, verdict, strength, ctx, intel)
    )
    bottom_line = _to_caveman(
        _build_bottom_line(symbol, verdict, strength, key_signal_alert, ctx)
    )

    levels_parts = []
    if ctx.get("support"):
        levels_parts.append(f"Support `{_fmt_val(ctx.get('support'), symbol)}`")
    if ctx.get("resistance"):
        levels_parts.append(f"Resistance `{_fmt_val(ctx.get('resistance'), symbol)}`")
    levels_section = " | ".join(levels_parts) if levels_parts else "None identified"

    # Align trade_word with TFSS paradigm (Short option positions for core bullish/bearish, FUT for MCX)
    is_mcx_c = symbol.upper() in {"NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"}
    if is_mcx_c:
        if vbias == "BULLISH":
            trade_word = "BUY FUT"
        elif vbias == "BEARISH":
            trade_word = "SELL FUT"
        else:
            trade_word = "WAIT"
    else:
        if "Put Writing" in verdict or vbias == "BULLISH":
            trade_word = "SELL PE"
        elif "Call Writing" in verdict or vbias == "BEARISH":
            trade_word = "SELL CE"
        else:
            trade_word = "WAIT"

    trade_text = f"{emoji} *TRADE: {trade_word}* - {_esc(label)}"
    lines += [
        trade_text,
        f"`Signal strength: {s_bar} {strength}/100 ({s_label.upper()})`",
    ]
    if has_conflict:
        lines.append(
            f"`\U0001f4a1 1H vs 3H diverge \u2014 entry timing signal (not a blocker)`"
        )

    # Combine key levels and key signal into one section
    key_signal_clean = key_signal_formatted.replace("\n", " ").strip()
    key_signal_clean = key_signal_clean.replace(
        "   \u26a0\ufe0f Note: headline signal does not confirm the verdict",
        " *[⚠️ Disagrees with verdict]*",
    )

    signals_levels_body = [
        f"\u2022 *Key Levels:* {levels_section}",
        f"\u2022 *Headline:* {_esc(key_signal_clean)}",
    ]
    lines += sec("\u26a1 *KEY SIGNALS & LEVELS*", "\n".join(signals_levels_body))
    lines += sec("\U0001f3af *TRADING PLAN*", trading_plan)

    if market_structure and market_structure != "No significant OI structure changes":
        lines += sec("\U0001f4ca *MARKET STRUCTURE*", market_structure)

    lines += sec("\U0001f4c8 *CONFIRMATION*", confirmation)
    lines += sec("\U0001f4a1 *BOTTOM LINE*", bottom_line)
    if paper_trade_status:
        lines += sec(
            "🤖 *PAPER TRADE STATUS*", _format_paper_trade_status(paper_trade_status)
        )
    if live_trade_status:
        lines += sec(
            "🟢 *LIVE/SHADOW TRADE STATUS*",
            _format_trade_status(live_trade_status, is_live=True),
        )
    lines += ["", f"_#{digest_id}_", DIVIDER]

    return digest_id, _fit_telegram("\n".join(lines), digest_id)


def _build_no_trade_reason(
    regime: str, ce_net: int, pe_net: int, verdict: str, strength: int
) -> str:
    out = []
    if regime == "SQUARING":
        out.append(
            "\u2022 Both CE & PE OI shrinking = position squaring / expiry behaviour"
        )
        if ce_net and pe_net:
            faster = "PE" if abs(pe_net) > abs(ce_net) else "CE"
            out.append(
                f"\u2022 {faster} unwound faster - no fresh directional conviction"
            )
        out.append("\u2022 Unwinding is exit flow, not a new setup")
    else:
        oi_bias, _ = _oi_flow_read(ce_net, pe_net)
        vbias = _verdict_bias(verdict)
        if vbias == "NEUTRAL" and oi_bias != "NEUTRAL":
            out.append(
                f"\u2022 Conflicting signals - OI Flow is {oi_bias} but engine verdict is neutral"
            )
            out.append("\u2022 Wait for chart direction and OI flow to align")
        else:
            out.append("\u2022 Mixed / rangebound OI - no dominant side")
            out.append("\u2022 Wait for one-sided buildup before acting")
    if _verdict_bias(verdict) != "NEUTRAL":
        out.append(f"\u2022 Verdict label not backed by OI flow ({strength}/100)")
    return "\n".join(out)


def _build_biggest_moves(alerts: list[dict], cap: int = 4) -> str:
    oi = [a for a in alerts if a.get("alert_type") in {"OI_SPIKE", "OI_UNWIND"}]
    oi.sort(key=lambda a: abs(float(_detail(a).get("pct_change", 0))), reverse=True)
    lines = []
    for a in oi[:cap]:
        d = _detail(a)
        pct = float(d.get("pct_change", 0))
        leg = f"{_fmt_num(a.get('strike'))} {a.get('option_type', '')}".strip()
        mark = EMOJI_RED if pct < 0 else EMOJI_GREEN
        kind = "unwind" if a.get("alert_type") == "OI_UNWIND" else "spike"
        lines.append(f"{mark} {leg} {kind} {pct:+.1f}%")
    extra = len(oi) - cap
    if extra > 0:
        lines.append(f" ...{extra} more")
    return "\n".join(lines) if lines else "No OI moves"


def _to_caveman(text: str) -> str:
    if not text:
        return ""
    reps = {
        # Filler qualifiers — safe to strip
        r"\bjust\b": "",
        r"\breally\b": "",
        r"\bbasically\b": "",
        r"\bactually\b": "",
        r"\bsimply\b": "",
        r"\bplease\b": "",
        r"\bvery\b": "",
        # Auxiliary verbs — safe to strip for brevity
        r"\bwould\b": "",
        r"\bcould\b": "",
        r"\bshould\b": "",
        r"\bbeen\b": "",
        # Domain abbreviations — always safe
        r"\bdatabase\b": "DB",
        r"\bauthentication\b": "auth",
        r"\bconfiguration\b": "config",
        r"\bstop loss\b": "SL",
        r"\bstop-loss\b": "SL",
        r"\bconfidence\b": "conf",
        r"\bunderlying\b": "und",
        r"\bsupport\b": "supp",
        r"\btarget\b": "tgt",
        # Flow arrows
        r"\bleads to\b": "→",
        r"\bresults in\b": "→",
        r"\bgoes to\b": "→",
    }
    out = text
    for pattern, replacement in reps.items():
        out = re.sub(pattern, replacement, out, flags=re.IGNORECASE)
    out = re.sub(r"\s+", " ", out).strip()
    return out


def _format_trade_status_caveman(status: dict | None, is_live: bool = False) -> str:
    if not status:
        return "No action"
    action = status.get("action")
    if action == "EXECUTED":
        trade = status.get("trade", {})
        opt = trade.get("option_type", "CE")
        strike = trade.get("strike")
        entry = trade.get("entry_premium") or trade.get("entry_underlying")
        sl = trade.get("sl_premium") or trade.get("sl_underlying")
        tgt = trade.get("target_premium") or trade.get("target_underlying")
        side = str(trade.get("side") or status.get("side") or "BUY").upper()

        entry_str = f"{entry:.1f}" if entry is not None else "—"
        sl_str = f"{sl:.1f}" if sl is not None else "—"
        tgt_str = f"{tgt:.1f}" if tgt is not None else "—"
        strike_str = f"{strike:g}" if strike is not None else "—"

        if opt == "FUT":
            return f"Exec {side} FUT @ {entry_str} | SL {sl_str} | Tgt {tgt_str}"
        return (
            f"Exec {side} {strike_str}{opt} @ {entry_str} | SL {sl_str} | Tgt {tgt_str}"
        )
    elif action == "CLOSED":
        trade = status.get("trade", {})
        opt = trade.get("option_type", "CE")
        strike = trade.get("strike")
        pnl = trade.get("pnl_rupees") or 0.0
        pnl_sign = "+" if pnl > 0 else ""
        side = str(trade.get("side") or "BUY").upper()
        strike_str = f"{strike:g}" if strike is not None else "—"
        if opt == "FUT":
            return f"Closed {side} FUT | PnL: {pnl_sign}₹{pnl:.1f}"
        return f"Closed {side} {strike_str}{opt} | PnL: {pnl_sign}₹{pnl:.1f}"
    elif action == "HELD":
        trade = status.get("trade", {})
        opt = trade.get("option_type", "CE")
        strike = trade.get("strike")
        side = str(trade.get("side") or "BUY").upper()
        strike_str = f"{strike:g}" if strike is not None else "—"
        if opt == "FUT":
            return f"Held {side} FUT"
        return f"Held {side} {strike_str}{opt}"
def _bot_action_block(
    paper_trade_status: dict | None,
    live_trade_status: dict | None,
    conflict_tag: str | None = None,
    symbol: str | None = None,
) -> list[str]:
    """Compact single-line summary of what the BOT actually did this scan."""
    lines: list[str] = []

    def _render(status: dict | None, label: str) -> str | None:
        if not status:
            return None
        action = (status.get("action") or "").upper()
        trade = status.get("trade") or {}
        opt = trade.get("option_type", "")
        strike = trade.get("strike")
        side = str(trade.get("side") or status.get("side") or "BUY").upper()
        entry = trade.get("entry_premium") or trade.get("entry_underlying")
        sl = trade.get("sl_premium") or trade.get("sl_underlying")
        tgt = trade.get("target_premium") or trade.get("target_underlying")
        pnl = trade.get("pnl_rupees") or 0.0
        reason = status.get("reason", "")

        # Normalize HOLD/HELD/HELD_PENDING depending on trade activity
        if action in ("HOLD", "HELD"):
            if trade and ("id" in trade or "option_type" in trade or "strike" in trade):
                action = "HELD"
            else:
                action = "NO_TRADE"

        strike_str = f"{strike:g}" if strike is not None else ""
        instrument = f"{strike_str}{opt}".strip() or "FUT"

        # Escape variables for safe Telegram Markdown rendering
        action_esc = _esc(action)
        reason_esc = _esc(reason)
        side_esc = _esc(side)
        instrument_esc = _esc(instrument)
        label_esc = _esc(label)

        if action == "EXECUTED":
            entry_s = f"@{entry:.1f}" if entry is not None else ""
            sl_s = f"SL {sl:.1f}" if sl is not None else ""
            tgt_s = f"T {tgt:.1f}" if tgt is not None else ""
            parts = [p for p in [entry_s, sl_s, tgt_s] if p]
            warn = " ⚠️ (chart conflict)" if conflict_tag else ""
            return f"✅ {label_esc} ENTERED{warn}: {side_esc} {instrument_esc} {' | '.join(parts)}"
        elif action == "DRY_RUN_EXECUTED":
            entry_s = f"@{entry:.1f}" if entry is not None else ""
            sl_s = f"SL {sl:.1f}" if sl is not None else ""
            tgt_s = f"T {tgt:.1f}" if tgt is not None else ""
            parts = [p for p in [entry_s, sl_s, tgt_s] if p]
            return f"📝 {label_esc} (dry-run): Would enter {side_esc} {instrument_esc} {' | '.join(parts)}"
        elif action == "WOULD_EXECUTE":
            entry_s = f"@{entry:.1f}" if entry is not None else ""
            sl_s = f"SL {sl:.1f}" if sl is not None else ""
            tgt_s = f"T {tgt:.1f}" if tgt is not None else ""
            parts = [p for p in [entry_s, sl_s, tgt_s] if p]
            return f"⬜ Advisory: Would enter {side_esc} {instrument_esc} {' | '.join(parts)} (Trading disabled)"
        elif action == "CLOSED":
            pnl_str = f"+₹{pnl:.0f}" if pnl >= 0 else f"-₹{abs(pnl):.0f}"
            icon = "🟢" if pnl >= 0 else "🔴"
            close_reason = status.get("close_reason") or reason or ""
            close_reason_esc = _esc(close_reason)
            close_tag = f" ({close_reason_esc})" if close_reason_esc else ""
            return (
                f"{icon} {label_esc} CLOSED: {side_esc} {instrument_esc}{close_tag} → PnL {pnl_str}"
            )
        elif action == "HELD":
            live_pnl = trade.get("live_pnl_rupees")
            cmp = trade.get("current_price") or trade.get("live_price")
            pnl_part = (
                f" | PnL: {'+' if (live_pnl or 0) >= 0 else ''}₹{(live_pnl or 0):.0f}"
                if live_pnl is not None
                else ""
            )
            cmp_part = f" | CMP {cmp:.1f}" if cmp is not None else ""
            # Show SL and target so traders can quickly check proximity without scrolling back
            sl_part = f" | SL {sl:.1f}" if sl is not None else ""
            tgt_part = f" | T {tgt:.1f}" if tgt is not None else ""
            # E2: Show position age so a stale held position isn't read as a new signal
            age_part = ""
            try:
                opened_at = trade.get("opened_at")
                if opened_at:
                    from datetime import datetime as _dt
                    from datetime import timezone as _tz

                    opened_dt = _dt.fromisoformat(str(opened_at).replace("Z", "+00:00"))
                    age_min = int((_dt.now(_tz.utc) - opened_dt).total_seconds() / 60)
                    if age_min < 60:
                        age_part = f" | {age_min}m"
                    else:
                        age_part = f" | {age_min // 60}h{age_min % 60}m"
            except Exception:
                pass
            return (
                f"📊 {label_esc} HOLDING: {side_esc} {instrument_esc}{cmp_part}{sl_part}{tgt_part}{pnl_part}{age_part}"
            )
        elif action == "HELD_PENDING":
            return f"⏳ {label_esc} PENDING: {side_esc} {instrument_esc} (Waiting for fill)"
        elif action and action.startswith("BLOCKED"):
            return f"🚫 {label_esc} BLOCKED: {reason_esc or 'filter'}"
        elif action == "SKIPPED_MARKET_CLOSED":
            return f"⏸ {label_esc} SKIPPED: market closed"
        elif action == "NO_TRADE":
            return f"⬜ {label_esc} NO TRADE: {reason_esc or 'no valid plan'}"
        else:
            return f"⬜ {label_esc}: {reason_esc or action_esc or 'no action'}"

    paper_line = _render(paper_trade_status, "Paper")
    live_line = _render(live_trade_status, "Live")

    if paper_line:
        lines.append(paper_line)
    if live_line:
        lines.append(live_line)

    if not lines and symbol:
        from src.engine.strategy_registry import active_strategies_for
        try:
            active_strats = active_strategies_for(symbol)
            if not active_strats:
                if symbol.startswith("NATURALGAS"):
                    from config.settings import NG_STRATEGY_ENABLED
                    if not NG_STRATEGY_ENABLED:
                        lines.append("⬜ Advisory Only (NATURALGAS strategies globally disabled)")
                    else:
                        from src.engine.ng_session_router import get_ng_regime
                        from datetime import datetime
                        import pytz
                        now_ist = datetime.now(pytz.timezone("Asia/Kolkata"))
                        regime, reason = get_ng_regime(now_ist)
                        lines.append(f"⬜ Advisory Only (Regime {_esc(regime)}: {_esc(reason)})")
                else:
                    lines.append(f"⬜ Advisory Only (Trading disabled for {_esc(symbol)})")
        except Exception:
            pass

    return lines


def _conflict_tag(bias_upper: str, c1: str, c3: str) -> str:
    """
    Return a short chart-timing note when candles diverge from the OI verdict.
    Per design: for OI-based trades, 1H opposing a completed 3H trend is an
    entry-timing signal (potential pullback entry), not a warning. Only flag when
    BOTH timeframes oppose the verdict (genuine conflict, not a timing opportunity).
    """
    if "BULL" in bias_upper or "LONG" in bias_upper:
        if c1 == "BEARISH" and c3 == "BEARISH":
            return " ⚠️ Both TFs bearish vs OI bull"
        if "BEARISH" in (c1, c3):
            return " 💡 1H pullback in 3H trend"
    if "BEAR" in bias_upper or "SHORT" in bias_upper:
        if c1 == "BULLISH" and c3 == "BULLISH":
            return " ⚠️ Both TFs bullish vs OI bear"
        if "BULLISH" in (c1, c3):
            return " 💡 1H bounce in 3H downtrend"
    return ""


def _arrow_candle(s: str) -> str:
    return "▲" if s == "BULLISH" else ("▼" if s == "BEARISH" else "→")


def build_llm_consolidated_digest(
    symbol: str,
    alerts: list[dict],
    fetched_at: str | None = None,
    scan_context: dict | None = None,
    detected_count: int | None = None,
    dedup_suppressed_count: int | None = None,
    digest_id: str | None = None,
    paper_trade_status: dict | None = None,
    live_trade_status: dict | None = None,
    llm_verdict: dict | None = None,
    exit_advice: any = None,
) -> tuple[str, str]:
    if digest_id is None:
        digest_id = str(uuid.uuid4())[:8]
    try:
        dt = datetime.fromisoformat(fetched_at or "").astimezone(IST)
    except Exception:
        dt = datetime.now(IST)
    ts = dt.strftime("%d %b, %H:%M")

    ctx = scan_context or {}
    
    # Header logic
    _base_sym = symbol.upper().strip().split()[0]
    _is_mcx = _base_sym in {"NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"}
    expiry_val = ctx.get("expiry") or ctx.get("futures_expiry")
    exp_fmt, dte_lbl = _format_expiry_and_dte(expiry_val)
    header_extra = f"{exp_fmt} | {dte_lbl}" if exp_fmt and dte_lbl else (exp_fmt or "")

    def gv(key, default=""):
        if isinstance(llm_verdict, dict):
            return llm_verdict.get(key, default)
        return getattr(llm_verdict, key, default) if llm_verdict else default

    bias = gv("bias") or gv("action")
    bias_upper = str(bias).upper().strip() if bias else "NEUTRAL"
    bias_display = bias_upper.replace("_", " ")
    is_bull = "BULL" in bias_upper or "LONG" in bias_upper
    is_bear = "BEAR" in bias_upper or "SHORT" in bias_upper
    
    td = ctx.get("trade_decision") or {}
    td_status = td.get("status", "BLOCKED")
    td_setup = td.get("setup_type", "")
    is_experimental = td_setup == "AI_PROMOTED" or td_status == "TRIGGERED_EXPERIMENTAL"
    
    verdict_emoji = "🟢" if is_bull else ("🔻" if is_bear else "⚪")
    verdict_label = f"{bias_display} SIGNAL (EXPERIMENTAL)" if is_experimental else f"{bias_display} SIGNAL"

    lines: list[str] = []
    
    td_act = str(td.get("action") or "").upper()
    is_entered = False
    if paper_trade_status and isinstance(paper_trade_status, dict):
        p_act = str(paper_trade_status.get("action") or "").upper()
        if p_act in ["ENTERED", "OPEN", "INSERTED", "ENTERED_LIVE"]:
            is_entered = True
    if live_trade_status and isinstance(live_trade_status, dict):
        l_act = str(live_trade_status.get("action") or "").upper()
        if l_act in ["ENTERED", "OPEN", "INSERTED", "ENTERED_LIVE"]:
            is_entered = True
    if not is_entered and (td_status in ["ENTERED", "OPEN", "TRIGGERED", "LIVE_ENTERED"] or td_status.startswith("TRIGGERED")) and td_act not in ["BLOCK", "NO_ACTION"]:
        is_entered = True

    if is_entered:
        status_text = "🟢 Entered"
    else:
        status_text = "✗ Not entered"

    if exp_fmt:
        if exp_fmt.startswith("0"):
            exp_fmt = exp_fmt[1:]
        expiry_str = f"🗓 Expiry {exp_fmt}"
    else:
        expiry_str = "🗓 Expiry N/A"

    dte_str = f"{dte_lbl}" if dte_lbl else "N/A DTE"
    spot = ctx.get("underlying")
    spot_str = f"₹{float(spot):.2f}".replace('.00', '') if spot is not None else "N/A"

    lines.append(f"{verdict_emoji} *{symbol}* · {ts} IST  {status_text}")
    lines.append(f"{expiry_str} · {dte_str} | Spot {spot_str}")
    lines.append(f"_{verdict_label}_")
    
    # DTE warning — reuse dte_lbl already computed above; avoid re-parsing expiry date
    try:
        import re as _re
        _dte_match = _re.search(r"(\d+)\s*d", dte_lbl or "")
        _dte_val = int(_dte_match.group(1)) if _dte_match else None
        if _dte_val is not None:
            if _dte_val <= 0:
                lines.append("⚠️ *EXPIRY TODAY* — strictly intraday, close positions before settlement")
            elif _dte_val <= 2:
                lines.append(f"⚠️ *LOW DTE ({_dte_val}d)* — prefer closer strikes or hedged structures")
    except Exception:
        pass


    lines.append(DIVIDER)
    
    # ── PROVENANCE
    # Rule engine
    rule_status = td_status if td_status else "UNKNOWN"
    # Never emit a bare "BLOCKED" — the trader needs the why. Fall back to the
    # pipeline's resolved blocker reason when trade_decision carries none.
    _blk = td.get("reason")
    if not _blk:
        _tfss = ctx.get("tfss") or {}
        _blockers = _tfss.get("blockers") or []
        _blk = (_blockers[0] if _blockers else None) or _tfss.get("primary_reason")
        if str(_blk).strip().upper() in ("N/A", "NONE", ""):
            _blk = None
    if rule_status == "BLOCKED" and _blk:
        lines.append(f"⚠️ Rule engine: BLOCKED ({_esc(_blk)})")
    elif rule_status.startswith("TRIGGERED"):
        lines.append(f"✅ Rule engine: TRIGGERED ({_esc(td_setup or rule_status)})")
    else:
        lines.append(f"⚠️ Rule engine: {_esc(rule_status)}")
    
    # AI Override
    conf = gv("confidence", 0)
    lines.append(f"🤖 AI override: {_esc(bias_upper)} @ {conf}%{' — experimental tier' if is_experimental else ''}")
    
    # Regime
    if _is_mcx and ctx.get("ng_regime"):
        ng_reg = ctx.get("ng_regime")
        ng_dev = ctx.get("ng_dev_pct", 0.0)
        regime_str = f"🌐 Regime: {_esc(ng_reg)} (dev {_fmt_signed(ng_dev, 2)}%)"
        if ng_reg == "PARITY":
            regime_str += " ⚠️ conflicts"
        lines.append(regime_str)

        # Weather FV revision line (Phase 5)
        weather = ctx.get("weather_signal") or {}
        wz = weather.get("zscore", 0.0) or ctx.get("weather_z", 0.0) or 0.0
        wdir = weather.get("direction") or ctx.get("weather_direction", "")
        if wdir and abs(wz) >= 1.0:
            storm_tag = " 🌀GULF" if weather.get("gulf_storm_active") or ctx.get("weather_gulf_storm") else ""
            lines.append(f"🌤 Weather: z={wz:+.2f} ({wdir}){storm_tag}")

    lines.append("")
    
    # ── VERDICT
    # OI
    ce_net, pe_net = _net_oi_delta(alerts, ctx)
    _, oi_text = _oi_flow_read(ce_net, pe_net)
    
    # Use engine OI confidence (from rule engine), NOT the LLM confidence.
    # LLM confidence can be 0 when it self-selects NO_TRADE (e.g. position limit),
    # which makes the display misleading — OI analysis may show 95% conviction.
    engine_conf = ctx.get("engine_confidence", 0)
    verdict_conf = engine_conf if engine_conf else gv("confidence", 0)
    reasoning = str(gv("reasoning") or gv("thesis") or bias_display).strip()
    # If reasoning is very long (>250 chars), extract complete first sentence(s) or clip cleanly at word boundary
    if len(reasoning) > 250:
        first_sent = reasoning.split(". ")[0] + "."
        if len(first_sent) <= 250:
            reasoning = first_sent
        else:
            reasoning = reasoning[:247].rsplit(" ", 1)[0] + "..."
    # Determine confidence source label
    conf_source = "(engine)" if engine_conf else "(AI)"
    lines.append(f"*VERDICT*  {_esc(reasoning)} {conf_source} conf {verdict_conf}")

    # Render signal_chain if available — it is a 3-line OI/Price/Chart evidence chain
    # produced by the LLM. Display it verbatim so traders see the exact reasoning.
    sc = str(gv("signal_chain") or "").strip()
    if sc and sc not in ("", "None"):
        for sc_line in sc.splitlines():
            sc_line = sc_line.strip()
            if sc_line:
                lines.append(f"  {_esc(sc_line)}")
    else:
        # Fallback: synthesise from raw OI/price/chart data
        lines.append(f"  CE OI Δ {_fmt_oi(ce_net)} vs PE Δ {_fmt_oi(pe_net)} → {oi_text}")

    # Price
    spot_val = _fmt_val(ctx.get("underlying"), symbol)
    pcp = ctx.get("price_change_pct", 0.0)
    try:
        d_spot = float(pcp) if pcp is not None else 0.0
    except:
        d_spot = 0.0
    pct_digits = 3 if abs(d_spot) < 0.01 and d_spot != 0 else 2

    mp_val = _fmt_val(ctx.get("max_pain"), symbol)
    if not sc:
        lines.append(f"  Price {spot_val} ({_fmt_signed(d_spot, pct_digits)}%) drifting to Max Pain {mp_val}")

    # Chart & PCR
    chart_payload = _chart_payload_for_symbol(ctx, symbol)
    c1 = chart_payload.get("1h", {}).get("sentiment", "NEUTRAL").upper()
    c3 = chart_payload.get("3h", {}).get("sentiment", "NEUTRAL").upper()
    pcr_val = _fmt_num(ctx.get("pcr"), 2)
    if not sc:
        lines.append(f"  Chart 3H {_arrow_candle(c3)} / 1H {_arrow_candle(c1)} | PCR {pcr_val}")
    else:
        # Still show PCR & max pain as compact footer when signal_chain covers the rest
        lines.append(f"  Price {spot_val} ({_fmt_signed(d_spot, pct_digits)}%) → MP {mp_val} | PCR {pcr_val} | 3H {_arrow_candle(c3)} 1H {_arrow_candle(c1)}")

    
    # Noise/Anomalies summary (top 3 + count)
    high_cnt = sum(1 for a in alerts if a.get("severity") == "HIGH")
    med_cnt = sum(1 for a in alerts if a.get("severity") == "MEDIUM")
    low_cnt = sum(1 for a in alerts if a.get("severity") == "LOW")
    if high_cnt or med_cnt or low_cnt:
        sorted_alerts = sorted(alerts, key=lambda a: _SEV_ORDER.get(a.get("severity", "LOW"), 2))
        lines.append("")
        for alert in sorted_alerts[:3]:
            badge = {"HIGH": "🔴", "MEDIUM": "🟡", "LOW": "🔵"}.get(alert.get("severity", "LOW"), "🔵")
            lines.append(f"  {badge} {_esc(_to_caveman(_signal_line(alert)))}")
        if len(sorted_alerts) > 3:
            lines.append(f"  ...and {len(sorted_alerts)-3} more anomalies (🔴{high_cnt} 🟡{med_cnt} 🔵{low_cnt})")
    
    # ── AI THESIS & PLAN
    strat = gv("strategy") or gv("instrument")
    strat_upper = str(strat).upper().strip()

    # Identify single-leg CORE trades which we treat strictly as background inputs now
    # If the setup is CORE, or the strategy is a simple directional leg (CE/PE/CALL/PUT) without multi-leg terms.
    is_single_leg_core = (
        td_setup == "CORE"
        or (
            any(k in strat_upper for k in ("CE", "PE", "CALL", "PUT"))
            and not any(k in strat_upper for k in ("SPREAD", "CONDOR", "STRANGLE", "STRADDLE", "LIZARD"))
        )
    )

    # 1. Output AI THESIS & MARKET CONTEXT for ALL setups
    llm_thesis = _val(gv("thesis")) or _val(gv("reasoning")) or _val(gv("entry_trigger"))
    if llm_thesis and str(llm_thesis).strip():
        lines.append("")
        lines.append(DIVIDER)
        m_tag = gv("model_name") or gv("ai_model_name") or ctx.get("ai_model_name") or ""
        header_title = f"🧠 *AI THESIS & MARKET CONTEXT* ({_esc(m_tag)})" if m_tag else "🧠 *AI THESIS & MARKET CONTEXT*"
        lines.append(header_title)
        for raw_line in str(llm_thesis).strip().splitlines():
            if not raw_line.strip():
                continue
            for chunk in textwrap.wrap(raw_line, width=38):
                lines.append(_esc(chunk))

    # 2. Output PLAN block ONLY if it is NOT a single-leg directional CORE setup
    if strat and bias_upper not in ("NO_TRADE", "NEUTRAL") and not is_single_leg_core:
        lines.append("")
        # Double check option type consistency in the digest plan against directional bias
        if is_bear and re.search(r"\bCE\b", strat, re.IGNORECASE):
            strat = re.sub(r"\bCE\b", "PE", strat, flags=re.IGNORECASE)
        elif is_bull and re.search(r"\bPE\b", strat, re.IGNORECASE):
            strat = re.sub(r"\bPE\b", "CE", strat, flags=re.IGNORECASE)

        strat_upper = strat.upper().strip()
        prefix = ""
        if not (strat_upper.startswith("BUY") or strat_upper.startswith("SELL")):
            if "FUT" in strat_upper and is_bear:
                prefix = "SELL "
            else:
                prefix = "BUY "
        lines.append(f"📋 *PLAN* — {prefix}{_esc(strat)}")

        strike_sel = gv("strike_selection") or gv("entry_premium_range")
        if strike_sel:
            lines.append(f"  Entry   {_esc(strike_sel)}")

        sl = gv("stop_loss")
        if sl:
            lines.append(f"  SL      {_esc(sl)}")

        t1 = gv("target_1")
        t2 = gv("target_2")
        if t1 and t2:
            lines.append(f"  T1      {_esc(t1)} | T2 {_esc(t2)}")
        elif t1:
            lines.append(f"  T1      {_esc(t1)}")

        rr = gv("risk_reward")
        risk_rate = gv("risk_rating")
        if rr:
            # Calculate risk per lot from entry/SL premiums
            risk_per_lot_str = ""
            try:
                entry_range = gv("entry_premium_range") or ""
                sl_str = gv("stop_loss") or ""
                # Extract numeric values
                entry_match = re.search(r"(\d+(?:\.\d+)?)", entry_range)
                sl_match = re.search(r"(\d+(?:\.\d+)?)", sl_str)
                if entry_match and sl_match:
                    entry_val = float(entry_match.group(1))
                    sl_val = float(sl_match.group(1))
                    # Determine direction
                    if is_bull:
                        risk_pts = entry_val - sl_val  # long: risk = entry - SL
                    else:
                        risk_pts = sl_val - entry_val  # short: risk = SL - entry
                    if risk_pts > 0:
                        from config.settings import LOT_SIZES
                        base_sym = symbol.upper().strip().split()[0]
                        lot_size = LOT_SIZES.get(base_sym, 1)
                        lots = td.get("quantity", 1)
                        risk_per_lot = risk_pts * lot_size
                        total_risk = risk_per_lot * lots
                        risk_per_lot_str = f" | Risk/lot: ₹{risk_per_lot:,.0f}"
                        if lots > 1:
                            risk_per_lot_str += f" (Total: ₹{total_risk:,.0f})"
            except Exception:
                pass
            size_qty = td.get("quantity", 1)
            size_str = f" | Size: {size_qty} lot"
            risk_str = f" | Risk: {_esc(risk_rate)}" if risk_rate else ""
            lines.append(f"  R:R     {_esc(rr)}{size_str}{risk_str}{risk_per_lot_str}")
        elif risk_rate:
            lines.append(f"  Risk    {_esc(risk_rate)}")

    # 3. Position context: show if there's an existing open position
    existing_position = None
    if paper_trade_status and paper_trade_status.get("action") == "HELD":
        existing_position = paper_trade_status.get("trade", {})
    elif live_trade_status and live_trade_status.get("action") == "HELD":
        existing_position = live_trade_status.get("trade", {})
    if existing_position:
        pos_opt = existing_position.get("option_type", "")
        pos_strike = existing_position.get("strike")
        pos_entry = existing_position.get("entry_premium")
        pos_side = str(existing_position.get("side") or "BUY").upper()
        pos_strike_str = f"{pos_strike:g}" if pos_strike is not None else "?"
        pos_entry_str = f"₹{pos_entry:.1f}" if pos_entry is not None else "?"
        lines.append(f"  📌 *Existing:* {pos_side} {pos_strike_str} {pos_opt} @ {pos_entry_str}")

    # ── BLOCKED reason (human-readable)
    if bias_upper in ("NO_TRADE", "NEUTRAL") and td_status and td_status.startswith("BLOCKED"):
        block_reason = td.get("reason", "")
        if block_reason:
            # Make the block reason human-readable
            readable = block_reason
            # Replace technical jargon
            readable = re.sub(r"alignment \((\d+)\) < required \((\d+)\)", 
                            r"trend alignment \1% < required \2%", readable)
            readable = re.sub(r"conf=(\d+) eq=(\d+) ta=(\d+)", 
                            r"confidence \1% entry quality \2% trend alignment \3%", readable)
            readable = re.sub(r"regime_sc=(\d+)", r"regime score \1%", readable)
            lines.append("")
            lines.append(f"🚫 *BLOCKED:* {_esc(readable)}")

    # ── Entry trigger / invalidation (most useful for NO_TRADE — tells trader what to watch)
    entry_trigger = _val(gv("entry_trigger"))
    invalidation = _val(gv("stop_loss")) or _val(gv("invalidation"))
    if bias_upper in ("NO_TRADE", "NEUTRAL") and entry_trigger and str(entry_trigger).strip():
        lines.append("")
        lines.append(f"💡 *Watch for:* {_esc(str(entry_trigger).strip()[:180])}")
    if invalidation and str(invalidation).strip() and bias_upper not in ("NO_TRADE", "NEUTRAL"):
        lines.append(f"🚫 *Invalidated if:* {_esc(str(invalidation).strip()[:120])}")


    # ── Exit advice block
    exit_adv = gv("exit_advice")
    if exit_advice or exit_adv:
        lines.append("")
        ea_action = None
        if exit_advice:
            ea_action = exit_advice.get("action") if isinstance(exit_advice, dict) else getattr(exit_advice, "action", None)
        
        if ea_action:
            ea_urgency = exit_advice.get("urgency") if isinstance(exit_advice, dict) else getattr(exit_advice, "urgency", "")
            ea_reasoning = exit_advice.get("reasoning") if isinstance(exit_advice, dict) else getattr(exit_advice, "reasoning", "")
            ea_new_sl = exit_advice.get("new_sl_premium") if isinstance(exit_advice, dict) else getattr(exit_advice, "new_sl_premium", None)
            
            action_emoji = {"HOLD": "⚪", "TRAIL_SL": "🟡", "CLOSE": "🔴", "CLOSE_EARLY": "🔴", "EXTEND_TARGET": "🔵"}.get(ea_action, "⚪")
            urgency_badge = {"LOW": "🟢 LOW", "MEDIUM": "🟡 MED", "HIGH": "🔴 HIGH"}.get(str(ea_urgency).upper(), str(ea_urgency))
            lines.append(f"{action_emoji} *AI EXIT: {_esc(ea_action)}* | Urgency: {_esc(urgency_badge)}")
            lines.append(f"  _{_esc(ea_reasoning)}_")
            if ea_new_sl is not None:
                lines.append(f"  New SL: `{_fmt_num(ea_new_sl, 2)}`")
        elif exit_adv and str(exit_adv).strip():
            lines.append(f"  🛡️ Exit: _{_esc(str(exit_adv).strip())}_")

    # ── MULTI-LEG BOOKS
    try:
        from src.models.schema import get_open_books_for_symbol
        ml_books = get_open_books_for_symbol(symbol)
        is_trade_entered = bool((ctx or {}).get("is_entered") or (ctx or {}).get("trade_entered"))
        closed_items = (ctx or {}).get("closed_items")
        if ml_books and (is_trade_entered or closed_items):
            lines.append("")
            lines.append("📐 *MULTI-LEG BOOKS*")

            # Map current option premiums for live MTM P&L calculation
            oc_strikes = (ctx or {}).get("option_rows") or ((ctx or {}).get("oc_data") or {}).get("strikes") or []
            prem_map = {}
            for row in oc_strikes:
                k = (float(row.get("strike") or 0), str(row.get("option_type") or "").upper())
                prem_map[k] = float(row.get("ltp") or row.get("premium") or 0.0)

            entered_book_id = (ctx or {}).get("book_id")
            target_books = [b for b in ml_books if b.get("book_id") == entered_book_id] if entered_book_id else ml_books[-1:]
            for book in target_books:
                legs = book.get("legs", [])
                strat = str(book.get("strategy_type") or "N/A").replace("_", " ")
                net_prem = float(book.get("net_premium") or 0)
                
                # Compute live MTM P&L across all legs
                calc_pnl = 0.0
                has_live_pnl = False
                for l in legs:
                    side = str(l.get("side") or "").upper()
                    opt = str(l.get("option_type") or "").upper()
                    strike = float(l.get("strike") or 0)
                    entry_prem = float(l.get("entry_premium") or 0)
                    lots = int(l.get("lots") or 1)
                    from config.settings import LOT_SIZES
                    lot_size = LOT_SIZES.get(symbol.upper().split()[0], 1)
                    
                    curr_prem = prem_map.get((strike, opt))
                    if curr_prem is not None and curr_prem > 0 and entry_prem > 0:
                        has_live_pnl = True
                        if side == "SELL":
                            leg_pnl = (entry_prem - curr_prem) * lots * lot_size
                        else:
                            leg_pnl = (curr_prem - entry_prem) * lots * lot_size
                        calc_pnl += leg_pnl

                total_pnl = calc_pnl if has_live_pnl else float(book.get("total_pnl") or 0)
                net_delta = float(book.get("net_delta") or 0)
                # Derive sign/emoji from the *displayed* (rounded) value so a sub-rupee
                # loss never renders as "-₹0".
                pnl_rounded = round(total_pnl)
                pnl_emoji = "🟢" if pnl_rounded >= 0 else "🔴"
                pnl_sign = "+" if pnl_rounded > 0 else ("-" if pnl_rounded < 0 else "")
                lines.append(f"  {strat} | Net Prem: ₹{net_prem:.1f} | {pnl_emoji} P&L: {pnl_sign}₹{abs(pnl_rounded):,.0f}")
                for l in legs:
                    side = l.get("side", "?")
                    opt = l.get("option_type", "?")
                    strike = float(l.get("strike") or 0)
                    prem = float(l.get("entry_premium") or 0)
                    delta = float(l.get("delta") or 0)
                    curr_p = prem_map.get((strike, str(opt).upper()))
                    curr_str = f" (CMP ₹{curr_p:.1f})" if curr_p else ""
                    lines.append(f"    {side} {opt} {strike:.0f} @ ₹{prem:.1f}{curr_str} (Δ={delta:.2f})")
                lines.append(f"    Net Δ: {net_delta:.2f}")
    except Exception:
        pass

    # ── BOT ACTION
    conflict_tag = _conflict_tag(bias_upper, c1, c3)
    bot_lines = _bot_action_block(
        paper_trade_status, live_trade_status, conflict_tag=conflict_tag, symbol=symbol
    )
    if bot_lines:
        lines.append("")
        lines.append("🤖 *BOT ACTION*")
        for bl in bot_lines:
            lines.append(f"  {bl}")

    lines.append("")
    lines.append(f"_#{digest_id}_")
    lines.append(DIVIDER)

    return digest_id, _fit_telegram("\n".join(lines), digest_id)


def build_digest_wrapper(
    symbol: str,
    alerts: list[dict],
    fetched_at: str | None = None,
    scan_context: dict | None = None,
    intelligence_text: str | None = None,
    detected_count: int | None = None,
    dedup_suppressed_count: int | None = None,
    digest_id: str | None = None,
    paper_trade_status: dict | None = None,
    live_trade_status: dict | None = None,
    llm_verdict: dict | None = None,
    exit_advice: any = None,
) -> tuple[str, str]:
    if llm_verdict or exit_advice:
        return build_llm_consolidated_digest(
            symbol,
            alerts,
            fetched_at,
            scan_context,
            detected_count,
            dedup_suppressed_count,
            digest_id,
            paper_trade_status,
            live_trade_status,
            llm_verdict,
            exit_advice=exit_advice,
        )
    if USE_ENHANCED_TEMPLATE:
        return build_enhanced_digest(
            symbol,
            alerts,
            fetched_at,
            scan_context,
            intelligence_text,
            detected_count,
            dedup_suppressed_count,
            digest_id=digest_id,
            paper_trade_status=paper_trade_status,
            live_trade_status=live_trade_status,
            llm_verdict=None,
            exit_advice=exit_advice,
        )
    return build_digest(
        symbol,
        alerts,
        fetched_at,
        scan_context,
        intelligence_text,
        detected_count,
        dedup_suppressed_count,
        digest_id=digest_id,
        paper_trade_status=paper_trade_status,
        live_trade_status=live_trade_status,
        llm_verdict=None,
        exit_advice=exit_advice,
    )
