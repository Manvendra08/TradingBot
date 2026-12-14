"""
Telegram Alert Dispatcher
Uses python-telegram-bot v21 (asyncio-based) via run_coroutine_threadsafe.
One message per alert with full context + signal interpretation.
"""

import asyncio
import collections
import json
import logging
import re
import threading
import time
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import datetime, timedelta, timezone

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

from config.settings import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
from src.utils.formatting import fmt_oi, fmt_pct, safe_num
from src.utils.text_sanitizer import sanitize_mojibake

log = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))

# Module-level event loop (runs in background thread)
_loop: asyncio.AbstractEventLoop | None = None
_loop_thread: threading.Thread | None = None

# Telegram retry queue (F11)
_TG_RETRY_QUEUE: collections.deque = collections.deque(maxlen=50)
_TG_RETRY_LOCK = threading.Lock()
_TG_RETRY_WORKER_STARTED = False
_DIGEST_DETAILS: collections.OrderedDict[str, tuple[tuple[str, str], ...]] = collections.OrderedDict()
_DIGEST_DETAILS_LOCK = threading.Lock()


# ── Markdown escaping ────────────────────────────────────────────────────────

_MD_SPECIAL_CHARS = r"[_*[\]()~`>#+\-=|{}.!]"


def _escape_md(text: str) -> str:
    """Escape Telegram MarkdownV2 special characters."""
    if not text:
        return ""
    return re.sub(_MD_SPECIAL_CHARS, r"\\\1", text)


def _escape_md_v1(text: str) -> str:
    """Escape Telegram Markdown (legacy) special characters: _, *, `, ["""
    if not text:
        return ""
    # In Telegram Markdown V1, only _, *, `, and [ trigger entity parsing
    return re.sub(r"([_*`\[])", r"\\\1", str(text))


def _sanitize_md_v1_text(text: str) -> str:
    """Sanitize arbitrary text for Telegram Markdown V1 parse mode.
    
    Prevents 400 Bad Request 'Can't parse entities' errors by:
    1. Converting CommonMark **bold** to Telegram V1 *bold*.
    2. Escaping naked brackets '[' not followed by '](url)' to prevent broken link parsing.
    3. Escaping mid-identifier underscores (e.g. ABC_123) outside of code blocks.
    4. Guarding against unbalanced * or _ delimiters outside code blocks.
    5. Preserving code blocks (`...`) intact.
    """
    if not text:
        return ""
    # Split text by backticks to preserve content within code spans
    parts = text.split("`")
    for i in range(0, len(parts), 2):
        # Convert CommonMark **bold** to Telegram *bold*
        parts[i] = re.sub(r"\*\*(.+?)\*\*", r"*\1*", parts[i])
        # Escape naked '[' not part of markdown link [text](url)
        parts[i] = re.sub(r"\[(?![^\]\n]+\]\([^\)\n]+\))", r"\[", parts[i])
        # Escape mid-word underscores outside code spans
        parts[i] = re.sub(r"(?<=\w)_(?=\w)", r"\_", parts[i])

    sanitized = "`".join(parts)

    # Check for unmatched formatting delimiters outside code blocks
    non_code_parts = sanitized.split("`")[0::2]
    asterisks_count = sum(p.count("*") for p in non_code_parts)
    underscores_count = sum(len(re.findall(r"(?<!\\)_", p)) for p in non_code_parts)

    if asterisks_count % 2 != 0 or underscores_count % 2 != 0:
        parts = sanitized.split("`")
        for i in range(0, len(parts), 2):
            if asterisks_count % 2 != 0:
                parts[i] = parts[i].replace("*", r"\*")
            if underscores_count % 2 != 0:
                parts[i] = re.sub(r"(?<!\\)_", r"\_", parts[i])
        sanitized = "`".join(parts)

    return sanitized


def _start_loop():
    global _loop
    import sys

    if sys.platform == "win32":
        _loop = asyncio.SelectorEventLoop()
    else:
        _loop = asyncio.new_event_loop()
    asyncio.set_event_loop(_loop)
    _loop.run_forever()


def _ensure_loop():
    """BUG-M01 FIX: Ensure the dedicated background event loop is running.
    
    Uses a lock to prevent race conditions when multiple threads call this
    simultaneously. The loop runs in a dedicated daemon thread, isolated from
    the main thread's asyncio context.
    """
    global _loop, _loop_thread
    if not hasattr(_ensure_loop, '_lock'):
        _ensure_loop._lock = threading.Lock()
    with _ensure_loop._lock:
        if _loop is None or not _loop.is_running():
            _loop_thread = threading.Thread(target=_start_loop, daemon=True)
            _loop_thread.start()
            import time
            time.sleep(0.2)  # let loop start


async def _cleanup_loop() -> None:
    """Cancels all pending tasks in the event loop and stops the loop."""
    try:
        current_task = asyncio.current_task()
        tasks = [t for t in asyncio.all_tasks() if t is not current_task]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
    except Exception:
        pass
    finally:
        try:
            asyncio.get_running_loop().stop()
        except Exception:
            pass


def _reset_loop():
    global _loop, _loop_thread
    if _loop and _loop.is_running():
        try:
            future = asyncio.run_coroutine_threadsafe(_cleanup_loop(), _loop)
            future.result(timeout=3.0)
        except Exception as e:
            log.warning(
                "Loop cleanup failed or timed out: %s. Stopping loop directly.", e
            )
            try:
                _loop.call_soon_threadsafe(_loop.stop)
            except Exception:
                pass

        if _loop_thread and _loop_thread.is_alive():
            _loop_thread.join(timeout=3.0)

        try:
            _loop.close()
        except Exception:
            pass

    _loop = None
    _loop_thread = None
    _ensure_loop()


# ── Message formatters ────────────────────────────────────────────────────

_EMOJI = {
    "OI_SPIKE": "📈",
    "OI_UNWIND": "📉",
    "BUILDUP_CLASSIFY": "🏗️",
    "LTP_SPIKE": "⚡",
    "PRICE_SPIKE": "⚡",
    "PCR_EXTREME": "🔴",
    "PCR_SHIFT": "🔄",
    "PCR_VELOCITY": "📐",
    "IV_SPIKE": "🌋",
    "IV_CRUSH": "🫸",
    "ATM_LEG_MOVE": "🎭",
    "STRADDLE_PREMIUM": "📦",
    "MAX_PAIN_SHIFT": "🎯",
    "OI_WALL_SHIFT": "🧱",
    "VOLUME_AGGRESSION": "💥",
    "OTM_UNUSUAL": "🔭",
}

_INTERPRETATIONS = {
    "OI_SPIKE": (
        "Fresh {option_type} build-up at {strike} — "
        "suggests {direction} positioning by smart money."
    ),
    "OI_UNWIND": (
        "{option_type} short-covering / long exit at {strike} — "
        "possible directional reversal or expiry pressure."
    ),
    "BUILDUP_CLASSIFY": "{buildup_type} at {strike} {option_type} — key directional signal.",
    "LTP_SPIKE": "ATM {option_type} LTP moved {pct:.1f}% in one scan — directional momentum signal.",
    "PRICE_SPIKE": (
        "Underlying moved {pct:.2f}% ({direction}) in one bar — "
        "watch for momentum continuation or reversal."
    ),
    "PCR_EXTREME": "{interpretation}",
    "PCR_SHIFT": "PCR shifted {pcr_delta:+.3f} in one bar — sentiment flip possible.",
    "PCR_VELOCITY": "PCR trending {direction} — {label}.",
    "IV_SPIKE": "ATM {option_type} IV jumped {iv_delta:.1f}pts — event pricing / panic hedging.",
    "IV_CRUSH": "ATM {option_type} IV dropped {iv_delta:.1f}pts — vol crush / event over.",
    "ATM_LEG_MOVE": "{bias}.",
    "STRADDLE_PREMIUM": "Straddle premium {direction} — {label}.",
    "MAX_PAIN_SHIFT": (
        "Max Pain moved {shift:+.0f} pts → {curr_max_pain:.0f}. "
        "Writers defending new level."
    ),
    "OI_WALL_SHIFT": "Major OI wall moved — support/resistance levels changed.",
    "VOLUME_AGGRESSION": "{label} at {strike} {option_type}.",
    "OTM_UNUSUAL": "Far-OTM {option_type} activity at {strike} — watch for tail hedge / speculation.",
}


def _format_message(alert: dict) -> str:
    atype = alert["alert_type"]
    detail = json.loads(alert.get("detail_json") or "{}")
    emoji = _EMOJI.get(atype, "🔔")

    # Force IST Timezone
    try:
        fired = alert.get("fired_at", "")
        if not fired:
            ts = datetime.now(IST).strftime("%H:%M") + " IST"
        else:
            # fromisoformat handles "2026-04-01T23:13:16+05:30" correctly
            ts_dt = datetime.fromisoformat(fired)
            # If naive, assume it was UTC if it came from fetched_at, or IST if from extension
            if ts_dt.tzinfo is None:
                ts_dt = ts_dt.replace(tzinfo=timezone.utc).astimezone(IST)
            else:
                ts_dt = ts_dt.astimezone(IST)
            ts = ts_dt.strftime("%H:%M") + " IST"
    except Exception as e:
        log.warning("Timestamp parse fail: %s | %s", e, alert.get("fired_at"))
        ts = datetime.now(IST).strftime("%H:%M") + " IST"

    # Build interpretation string
    try:
        interp_template = _INTERPRETATIONS.get(atype, "")
        interp = interp_template.format(
            option_type=_escape_md_v1(
                str(detail.get("option_type", alert.get("option_type", "")))
            ),
            strike=_escape_md_v1(str(detail.get("strike", alert.get("strike", "")))),
            direction=_escape_md_v1(str(detail.get("direction", ""))),
            pct=safe_num(detail.get("pct_change")),
            interpretation=_escape_md_v1(str(detail.get("interpretation", ""))),
            pcr_delta=safe_num(detail.get("pcr_delta")),
            iv_delta=safe_num(detail.get("iv_delta")),
            shift=safe_num(detail.get("shift")),
            curr_max_pain=safe_num(detail.get("curr_max_pain")),
            buildup_type=_escape_md_v1(str(detail.get("buildup_type", ""))),
            label=_escape_md_v1(str(detail.get("label", ""))),
            bias=_escape_md_v1(str(detail.get("bias", ""))),
        )
    except Exception as exc:
        log.warning(
            "%s: interpretation format failed for alert_type=%s: %s",
            alert.get("symbol", "?"),
            atype,
            exc,
        )
        interp = ""

    sev = alert.get("severity", "LOW")
    sev_badge = {"HIGH": "🔥", "MEDIUM": "⚠️", "LOW": "ℹ️"}.get(sev, "")

    safe_symbol = _escape_md_v1(str(alert["symbol"]))
    safe_strike = _escape_md_v1(str(alert.get("strike", "")))
    safe_opt_type = _escape_md_v1(str(alert.get("option_type", "")))

    lines = [
        f"{emoji} *{_escape_md_v1(atype)}* {sev_badge} | {ts}",
        f"Sym: `{safe_symbol}`",
    ]

    if alert.get("strike"):
        lines[-1] += f" | Strike: `{safe_strike}` {safe_opt_type}"

    # Compact body per type
    if atype in ("OI_SPIKE", "OI_UNWIND"):
        prev_oi = safe_num(detail.get("prev_oi"))
        curr_oi = safe_num(detail.get("curr_oi"))
        pct_chg = safe_num(detail.get("pct_change"))
        curr_ltp = safe_num(detail.get("curr_ltp"))
        lines.append(
            f"OI: `{fmt_oi(prev_oi)}`→`{fmt_oi(curr_oi)}` ({fmt_pct(pct_chg)})"
        )
        lines.append(f"LTP: `{curr_ltp:.2f}`")
    elif atype == "BUILDUP_CLASSIFY":
        btype = _escape_md_v1(str(detail.get("buildup_type", "")))
        oi_p = safe_num(detail.get("oi_pct"))
        ltp_p = safe_num(detail.get("ltp_pct"))
        lines.append(f"Type: *{btype}*")
        lines.append(f"OI: {fmt_pct(oi_p)} | LTP: {fmt_pct(ltp_p)}")
    elif atype == "LTP_SPIKE":
        curr_ltp = safe_num(detail.get("curr_ltp"))
        pct_chg = safe_num(detail.get("pct_change"))
        lines.append(f"LTP: `{curr_ltp:.2f}` ({fmt_pct(pct_chg)})")
    elif atype == "PRICE_SPIKE":
        curr_pr = safe_num(detail.get("curr_price"))
        pct_chg = safe_num(detail.get("pct_change"))
        is_commodity = str(alert.get("symbol", "")).upper().split()[0] in {
            "NATURALGAS",
            "CRUDEOIL",
            "GOLD",
            "SILVER",
        }
        label = "Future" if is_commodity else "Spot"
        dire = _escape_md_v1(str(detail.get("direction", "")))
        lines.append(f"{label}: `{curr_pr:.2f}` ({fmt_pct(pct_chg)}) {dire}")
    elif atype in ("PCR_EXTREME", "PCR_SHIFT"):
        pcr = _escape_md_v1(str(detail.get("pcr", "N/A")))
        delta = safe_num(detail.get("pcr_delta"))
        lines.append(f"PCR: `{pcr}` (Δ {delta:+.3f})")
    elif atype == "PCR_VELOCITY":
        slope = safe_num(detail.get("slope"))
        dire = _escape_md_v1(str(detail.get("direction", "")))
        lines.append(f"Slope: {slope:+.4f}/scan ({dire})")
    elif atype == "IV_SPIKE":
        curr_iv = safe_num(detail.get("curr_iv"))
        iv_delta = safe_num(detail.get("iv_delta"))
        lines.append(f"IV: `{curr_iv:.1f}%` (+{iv_delta:.1f}pts)")
    elif atype == "IV_CRUSH":
        curr_iv = safe_num(detail.get("curr_iv"))
        iv_delta = safe_num(detail.get("iv_delta"))
        lines.append(f"IV: `{curr_iv:.1f}%` ({iv_delta:.1f}pts)")
    elif atype == "ATM_LEG_MOVE":
        ce_p = safe_num(detail.get("ce_pct"))
        pe_p = safe_num(detail.get("pe_pct"))
        bias = _escape_md_v1(str(detail.get("bias", "")))
        lines.append(f"CE: {fmt_pct(ce_p)} | PE: {fmt_pct(pe_p)}")
        lines.append(f"_{bias}_")
    elif atype == "STRADDLE_PREMIUM":
        curr_p = safe_num(detail.get("curr_premium"))
        pct_p = safe_num(detail.get("pct_change"))
        lines.append(f"Premium: `{curr_p:.1f}` ({fmt_pct(pct_p)})")
    elif atype == "MAX_PAIN_SHIFT":
        curr_mp = safe_num(detail.get("curr_max_pain"))
        shift = safe_num(detail.get("shift"))
        lines.append(f"MaxPain: `{curr_mp:.0f}` (Δ {shift:+.0f})")
    elif atype == "OI_WALL_SHIFT":
        chg = detail.get("changes", {})
        for side, v in chg.items():
            prev_v = _escape_md_v1(str(v.get("prev", "")))
            curr_v = _escape_md_v1(str(v.get("curr", "")))
            lines.append(f"{side.capitalize()} wall: `{prev_v}`→`{curr_v}`")
    elif atype == "VOLUME_AGGRESSION":
        ratio = safe_num(detail.get("ratio"))
        vol = safe_num(detail.get("volume"))
        lines.append(f"Vol: `{fmt_oi(vol)}` | Ratio: `{ratio:.1f}`")
    elif atype == "OTM_UNUSUAL":
        pct_chg = safe_num(detail.get("pct_change"))
        curr_oi = safe_num(detail.get("curr_oi"))
        lines.append(f"OI: `{fmt_oi(curr_oi)}` ({fmt_pct(pct_chg)})")

    if interp:
        lines.append(f"_{_escape_md_v1(interp)}_")

    return "\n".join(lines)


# ── Dispatcher ────────────────────────────────────────────────────────────


async def _send_async(message: str) -> None:
    async with Bot(token=TELEGRAM_BOT_TOKEN) as bot:
        await bot.send_message(
            chat_id=TELEGRAM_CHAT_ID,
            text=message,
            parse_mode="Markdown",
        )


def _send_text_http_fallback(
    text: str, timeout_seconds: int = 15, reply_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    """Direct Telegram HTTP fallback if asyncio loop path times out."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False

    text = sanitize_mojibake(text)

    def _try_request(parse_mode: str = "Markdown") -> tuple[bool, str]:
        try:
            url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
            data_dict = {
                "chat_id": TELEGRAM_CHAT_ID,
                "text": text,
                "disable_web_page_preview": "true",
            }
            if parse_mode:
                data_dict["parse_mode"] = parse_mode
            if reply_markup is not None:
                data_dict["reply_markup"] = reply_markup.to_json()
            payload = urllib.parse.urlencode(data_dict).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
                body = resp.read().decode("utf-8", errors="ignore")
            is_ok = '"ok":true' in body.replace(" ", "")
            return is_ok, body
        except Exception as e:
            return False, str(e)

    success, body = _try_request("Markdown")
    if not success:
        # If it failed due to markdown entity parsing, retry without parsing
        if "parse" in body.lower() or "entity" in body.lower() or "bad request" in body.lower():
            log.warning("HTTP fallback Markdown failed: %s. Retrying in plain text...", body)
            success, body = _try_request(None)
    return success


_tg_bot: Bot | None = None


def _get_tg_bot() -> Bot:
    """Return a reused Bot instance to avoid repeated getMe calls on every send."""
    global _tg_bot
    if _tg_bot is None:
        _tg_bot = Bot(token=TELEGRAM_BOT_TOKEN)
    return _tg_bot


async def _send_async_safe(
    message: str, symbol: str = None, atype: str = None,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    try:
        bot = _get_tg_bot()
        clean_message = _sanitize_md_v1_text(message)
        try:
            await asyncio.wait_for(
                bot.send_message(
                    chat_id=TELEGRAM_CHAT_ID,
                    text=clean_message,
                    parse_mode="Markdown",
                    reply_markup=reply_markup,
                ),
                timeout=10.0,
            )
        except TelegramError as tg_err:
            err_msg = str(tg_err).lower()
            if "can't parse" in err_msg or "entity" in err_msg or "markdown" in err_msg:
                log.warning("Telegram Markdown parse failed: %s. Retrying in plain text...", tg_err)
                await asyncio.wait_for(
                    bot.send_message(
                        chat_id=TELEGRAM_CHAT_ID,
                        text=message,
                        reply_markup=reply_markup,
                    ),
                    timeout=10.0,
                )
            else:
                raise

        # Successful send (direct path) -> stamp OK
        try:
            from src.models.schema import stamp_health
            stamp_health("telegram_send", "OK", "sent successfully")
        except Exception:
            pass

        if symbol and atype:
            log.info("Telegram sent (bg): %s | %s", symbol, atype)
        else:
            first_line = (message or "").splitlines()[0][:90] if message else ""
            log.info("Telegram sent text (bg): %s", first_line)
    except Exception as exc:
        log.warning(
            "Telegram async send failed: %s; waiting 2s for DNS/network recovery before HTTP fallback...", exc
        )
        try:
            await asyncio.sleep(2.0)
            loop = asyncio.get_running_loop()
            try:
                success = await loop.run_in_executor(
                    None,
                    _send_text_http_fallback,
                    message,
                    12,  # timeout_seconds
                    reply_markup,
                )
            except RuntimeError:
                # Executor shut down during cleanup -> call HTTP fallback directly
                success = _send_text_http_fallback(message, 12, reply_markup)
            if success:
                # Fallback succeeded -> stamp OK
                try:
                    from src.models.schema import stamp_health
                    stamp_health("telegram_send", "OK", "sent via HTTP fallback")
                except Exception:
                    pass

                if symbol and atype:
                    log.info(
                        "Telegram sent via HTTP fallback (bg): %s | %s", symbol, atype
                    )
                else:
                    first_line = (message or "").splitlines()[0][:90] if message else ""
                    log.info(
                        "Telegram sent text via HTTP fallback (bg): %s", first_line
                    )
            else:
                log.warning("Telegram HTTP fallback failed in bg (transient network/DNS drop)")
                # Both direct and fallback failed -> stamp DOWN
                try:
                    from src.models.schema import stamp_health
                    stamp_health("telegram_send", "DOWN", f"async+http failed: {str(exc)[:80]}")
                except Exception:
                    pass
        except Exception as e:
            log.error("Telegram HTTP fallback exception in bg: %s", e)
            try:
                from src.models.schema import stamp_health
                stamp_health("telegram_send", "DOWN", f"exception: {str(e)[:80]}")
            except Exception:
                pass


def send_alert(alert: dict) -> bool:
    """Sync wrapper — safe to call from APScheduler thread. Returns True on success."""
    message = _format_message(alert)
    tg_queued = False

    # Telegram
    if TELEGRAM_BOT_TOKEN and TELEGRAM_BOT_TOKEN != "YOUR_BOT_TOKEN":
        _ensure_loop()
        try:
            asyncio.run_coroutine_threadsafe(
                _send_async_safe(message, alert.get("symbol"), alert.get("alert_type")),
                _loop,
            )
            tg_queued = True
        except Exception as exc:
            log.error("Telegram unexpected error queueing alert: %s", exc)

    if not tg_queued:
        log.warning(
            "Telegram not configured — alert suppressed: %s",
            alert.get("alert_type"),
        )
        return False

    return True


def _tg_retry_worker() -> None:
    """Background worker that retries failed Telegram sends with exponential backoff."""
    while True:
        try:
            time.sleep(5.0)
            with _TG_RETRY_LOCK:
                now = time.time()
                ready = [
                    (text, retries, next_retry, markup)
                    for text, retries, next_retry, markup in _TG_RETRY_QUEUE
                    if next_retry <= now
                ]
            for text, retries, scheduled_at, markup in ready:
                if send_text(text, reply_markup=markup):
                    with _TG_RETRY_LOCK:
                        try:
                            _TG_RETRY_QUEUE.remove((text, retries, scheduled_at, markup))
                        except ValueError:
                            pass
                else:
                    next_retry = time.time() + (2 ** min(retries, 3))
                    with _TG_RETRY_LOCK:
                        try:
                            _TG_RETRY_QUEUE.remove((text, retries, scheduled_at, markup))
                        except ValueError:
                            pass
                        if retries + 1 < 3:
                            _TG_RETRY_QUEUE.append((text, retries + 1, next_retry, markup))
        except Exception as e:
            log.debug("[tg-retry] worker error: %s", e)


def _ensure_tg_retry_worker() -> None:
    """Start the Telegram retry worker thread if not already running."""
    global _TG_RETRY_WORKER_STARTED
    if not _TG_RETRY_WORKER_STARTED:
        _TG_RETRY_WORKER_STARTED = True
        t = threading.Thread(target=_tg_retry_worker, daemon=True)
        t.start()


def send_digest_with_details(text: str, details: dict[str, str]) -> bool:
    """Send a digest with read-only drill-downs for the same scan."""
    token = uuid.uuid4().hex[:16]
    snapshot = tuple(details.items())
    with _DIGEST_DETAILS_LOCK:
        _DIGEST_DETAILS[token] = snapshot
        if len(_DIGEST_DETAILS) > 256:
            _DIGEST_DETAILS.popitem(last=False)
    buttons = [
        InlineKeyboardButton(title, callback_data=f"nse:digest:{token}:{index}")
        for index, (title, _) in enumerate(snapshot)
    ]
    markup = InlineKeyboardMarkup([buttons[i:i + 2] for i in range(0, len(buttons), 2)])
    return send_text(text, reply_markup=markup)


async def _answer_digest_callback(callback: dict) -> None:
    match = re.fullmatch(r"nse:digest:([0-9a-f]{16}):([0-9]+)", str(callback.get("data") or ""))
    if not match:
        return
    token, section = match.groups()
    with _DIGEST_DETAILS_LOCK:
        snapshot = _DIGEST_DETAILS.get(token, ())
    index = int(section)
    bot = _get_tg_bot()
    try:
        await bot.answer_callback_query(
            callback_query_id=callback["id"],
            text=None if index < len(snapshot) else "Details expired. Open a newer alert.",
        )
    except TelegramError as exc:
        log.debug("Telegram digest callback acknowledgement failed: %s", exc)
    if index < len(snapshot):
        title, content = snapshot[index]
        await _send_async_safe(f"*{title}*\n{content[:3500]}")


def send_text(text: str, *, reply_markup: InlineKeyboardMarkup | None = None) -> bool:
    """Sends raw text to Telegram in background. Queues for retry on failure."""
    _ensure_tg_retry_worker()
    text = sanitize_mojibake(text)
    tg_queued = False

    # Telegram
    if TELEGRAM_BOT_TOKEN and TELEGRAM_BOT_TOKEN != "YOUR_BOT_TOKEN":
        _ensure_loop()
        try:
            asyncio.run_coroutine_threadsafe(_send_async_safe(text, reply_markup=reply_markup), _loop)
            tg_queued = True
        except Exception as exc:
            log.error("Telegram unexpected error queueing text: %s", exc)
            with _TG_RETRY_LOCK:
                _TG_RETRY_QUEUE.append((text, 0, time.time() + 2.0, reply_markup))
                if len(_TG_RETRY_QUEUE) >= 50:
                    oldest = _TG_RETRY_QUEUE.popleft()
                    log.warning("[tg-retry] Queue full (%d), dropped oldest message", len(_TG_RETRY_QUEUE) + 1)

    return tg_queued


# ── ADR-007 §3 A3: Async LLM enrichment — message editing ──────────────────

async def _edit_message_text_async(message_id: int, text: str) -> bool:
    """Edit an existing Telegram message by message_id."""
    try:
        bot = _get_tg_bot()
        clean_text = _sanitize_md_v1_text(text)
        await asyncio.wait_for(
            bot.edit_message_text(
                chat_id=TELEGRAM_CHAT_ID,
                message_id=message_id,
                text=clean_text,
                parse_mode="Markdown",
            ),
            timeout=10.0,
        )
        return True
    except TelegramError as tg_err:
        err_msg = str(tg_err).lower()
        if "can't parse" in err_msg or "entity" in err_msg or "markdown" in err_msg:
            try:
                await asyncio.wait_for(
                    bot.edit_message_text(
                        chat_id=TELEGRAM_CHAT_ID,
                        message_id=message_id,
                        text=text,
                    ),
                    timeout=10.0,
                )
                return True
            except Exception:
                pass
        log.debug("Telegram edit_message failed: %s", tg_err)
        return False
    except Exception as exc:
        log.debug("Telegram edit_message unexpected error: %s", exc)
        return False


def send_text_and_return_id(text: str) -> int | None:
    """Send a message and return its message_id for later editing. Returns None on failure."""
    if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN":
        return None
    text = sanitize_mojibake(text)
    clean_text = _sanitize_md_v1_text(text)
    _ensure_loop()
    try:
        async def _send_and_get_id():
            bot = _get_tg_bot()
            try:
                msg = await asyncio.wait_for(
                    bot.send_message(
                        chat_id=TELEGRAM_CHAT_ID,
                        text=clean_text,
                        parse_mode="Markdown",
                    ),
                    timeout=10.0,
                )
                return msg.message_id
            except TelegramError as tg_err:
                err_msg = str(tg_err).lower()
                if "can't parse" in err_msg or "entity" in err_msg or "markdown" in err_msg:
                    log.warning("Telegram send_and_return_id Markdown parse failed: %s. Retrying in plain text...", tg_err)
                    msg = await asyncio.wait_for(
                        bot.send_message(
                            chat_id=TELEGRAM_CHAT_ID,
                            text=text,
                        ),
                        timeout=10.0,
                    )
                    return msg.message_id
                else:
                    raise

        future = asyncio.run_coroutine_threadsafe(_send_and_get_id(), _loop)
        return future.result(timeout=15.0)
    except Exception as exc:
        log.warning("Telegram send_and_return_id failed: %s | type: %s", exc, type(exc).__name__)
        return None


def edit_message_text(message_id: int, text: str) -> bool:
    """Edit an existing Telegram message. Returns True on success."""
    if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN":
        return False
    text = sanitize_mojibake(text)
    _ensure_loop()
    try:
        future = asyncio.run_coroutine_threadsafe(
            _edit_message_text_async(message_id, text), _loop
        )
        return future.result(timeout=15.0)
    except Exception as exc:
        log.warning("Telegram edit_message_text failed: %s | type: %s", exc, type(exc).__name__)
        return False


def send_document(document_path: str, caption: str = "", filename: str | None = None) -> int | None:
    """Synchronously send a document (PDF, file) to Telegram and return message_id. Returns None on failure."""
    if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN":
        return None
    from pathlib import Path
    doc_path = Path(document_path)
    if not doc_path.exists():
        log.warning("Telegram send_document failed: file not found at %s", document_path)
        return None

    caption = sanitize_mojibake(caption)
    _ensure_loop()
    try:
        async def _send_doc_async():
            bot = _get_tg_bot()
            with open(doc_path, "rb") as f:
                msg = await asyncio.wait_for(
                    bot.send_document(
                        chat_id=TELEGRAM_CHAT_ID,
                        document=f,
                        filename=filename or doc_path.name,
                        caption=caption[:1024] if caption else None,
                        parse_mode="Markdown" if caption else None,
                    ),
                    timeout=30.0,
                )
                return msg.message_id

        future = asyncio.run_coroutine_threadsafe(_send_doc_async(), _loop)
        return future.result(timeout=35.0)
    except Exception as exc:
        log.warning("Telegram send_document failed: %s | type: %s", exc, type(exc).__name__)
        return None


# ── Telegram Command Listener ────────────────────────────────────────────────
_telegram_listener_thread: threading.Thread | None = None
_telegram_listener_stop = threading.Event()
_telegram_listener_lock = threading.Lock()


def _process_telegram_command(command_text: str) -> None:
    """Parse and execute a Telegram bot command from an authorized chat."""
    cmd_raw = command_text.strip().split()
    if not cmd_raw:
        return
    cmd = cmd_raw[0].lower().split("@")[0]

    log.info("[telegram_listener] Processing command: %s", cmd)

    if cmd == "/pause":
        from config.runtime_config import update_runtime_config

        update_runtime_config({"trading_paused": True})
        send_text(
            "⏸️ **Trading Paused**\n"
            "• New automated trade entries are now **BLOCKED**.\n"
            "• Existing open positions will continue to be monitored for exit."
        )

    elif cmd == "/resume":
        from config.runtime_config import update_runtime_config

        update_runtime_config({"trading_paused": False})
        # Auto-ack P04 incident if active in ops_agent.db
        try:
            from pathlib import Path
            import sqlite3

            db_path = Path(__file__).resolve().parents[2] / "data" / "ops_agent.db"
            if db_path.exists():
                with sqlite3.connect(str(db_path)) as c:
                    c.execute(
                        "UPDATE incidents SET acked=1, result=result || ' (Acked via /resume)' WHERE playbook_id='P04' AND acked=0"
                    )
        except Exception:
            pass
        send_text(
            "▶️ **Trading Resumed**\n"
            "• Automated trade entries and exits are active."
        )

    elif cmd.startswith("/ack"):
        try:
            from pathlib import Path
            import sqlite3

            db_path = Path(__file__).resolve().parents[2] / "data" / "ops_agent.db"
            if db_path.exists():
                parts = text.strip().split()
                target_pb = parts[1].upper() if len(parts) > 1 and parts[1].upper() != "ALL" else None
                with sqlite3.connect(str(db_path)) as c:
                    if target_pb:
                        cur = c.execute(
                            "UPDATE incidents SET acked=1, result=result || ' (Acked via Telegram)' WHERE playbook_id=? AND acked=0",
                            (target_pb,),
                        )
                    else:
                        cur = c.execute(
                            "UPDATE incidents SET acked=1, result=result || ' (Acked via Telegram)' WHERE acked=0"
                        )
                    count = cur.rowcount
                send_text(f"✅ **Acknowledged {count} incident(s)**\n• Ops Agent repeat alerts silenced.")
            else:
                send_text("ℹ️ Ops Agent DB not found.")
        except Exception as ae:
            log.error("Telegram /ack failed: %s", ae)
            send_text(f"❌ /ack failed: `{_escape_md_v1(str(ae))}`")

    elif cmd == "/status":
        from config.runtime_config import load_runtime_config
        from src.models.schema import get_conn

        cfg = load_runtime_config()
        paused = cfg.get("trading_paused", False)
        broker_disabled = cfg.get("live_broker_disabled", True)
        shadow = cfg.get("live_shadow_mode", True)
        direct_kite = cfg.get("manage_direct_kite_positions", True)

        try:
            with get_conn(read_only=True) as conn:
                open_trades = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id, symbol, option_type, strike, side, lots, entry_premium, pnl_rupees, trade_status, setup_type FROM live_trades WHERE status='OPEN'"
                    ).fetchall()
                ]
                open_books = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id, symbol, structure, total_pnl FROM multi_leg_trades WHERE status='OPEN'"
                    ).fetchall()
                ]
        except Exception as se:
            log.warning("Failed to fetch trades for /status: %s", se)
            open_trades, open_books = [], []

        status_lines = [
            "📊 **System Status**",
            f"• **Trading:** {'⏸️ PAUSED' if paused else '▶️ ACTIVE'}",
            f"• **Broker:** {'🔴 DISABLED' if broker_disabled else '🟢 ENABLED'}",
            f"• **Mode:** {'👻 SHADOW' if shadow else '⚡ LIVE'}",
            f"• **Direct Kite Sync:** {'ON' if direct_kite else 'OFF'}",
            "",
            f"📈 **Open Positions:** {len(open_trades)} single-leg, {len(open_books)} multileg book(s)",
        ]
        for t in open_trades[:5]:
            pnl_val = float(t.get("pnl_rupees") or 0.0)
            status_lines.append(
                f"  - #{t['id']} {t['symbol']} {t['side']} {t['option_type']} {int(t['strike'] or 0)} ({t['lots']}L) P&L: ₹{pnl_val:.1f}"
            )
        if len(open_trades) > 5:
            status_lines.append(f"  ... and {len(open_trades) - 5} more")

        for b in open_books[:5]:
            pnl_val = float(b.get("total_pnl") or 0.0)
            status_lines.append(
                f"  - Book #{b['id']} {b['symbol']} {b['structure']} P&L: ₹{pnl_val:.1f}"
            )
        if len(open_books) > 5:
            status_lines.append(f"  ... and {len(open_books) - 5} more")

        send_text("\n".join(status_lines))

    elif cmd == "/panic":
        send_text("🚨 **EXECUTING EMERGENCY PANIC SHUTDOWN...**")
        try:
            from src.engine.live_trading import execute_panic_shutdown

            summary = execute_panic_shutdown()
            send_text(summary)
        except Exception as pe:
            log.critical("Panic shutdown error: %s", pe)
            send_text(f"⚠️ Panic shutdown encountered an error: `{pe}`")

    elif cmd == "/restart":
        send_text("🔄 **Requesting scheduler/scan loop restart...**")
        try:
            from src.scheduler.job_runner import request_scheduler_restart

            request_scheduler_restart()
            send_text(
                "✅ **Restart requested**\n"
                "• Scheduler loop will restart shortly.\n"
                "• Telegram listener will reconnect automatically.\n"
                "• Open positions remain intact."
            )
        except Exception as re:
            log.error("Telegram /restart failed: %s", re)
            send_text(f"❌ Restart failed: `{re}`")

    elif cmd == "/health":
        send_text("🩺 *Running system health check...*")
        try:
            lines = ["🩺 *System Health*", ""]
            from datetime import datetime as _dt

            # DB connectivity
            try:
                from src.models.schema import get_conn, read_health_state

                with get_conn(read_only=True) as _c:
                    _c.execute("SELECT 1")
                db_status = "🟢 OK"
            except Exception as _db_err:
                db_status = f"🔴 FAIL: {_escape_md_v1(str(_db_err))}"

            lines.append(f"• *Database:* {db_status}")

            # Broker sessions
            broker_parts = []
            try:
                from src.services.zerodha_auth import is_token_valid as _kite_valid

                _kite_ok = _kite_valid()
                broker_parts.append(f"Kite {'🟢' if _kite_ok else '🔴'}")
            except Exception as _kite_err:
                broker_parts.append(f"Kite 🔴 ({_escape_md_v1(str(_kite_err))})")

            try:
                from src.fetchers.shoonya_fetcher import get_shoonya_fetcher as _get_shoonya

                _shoonya = _get_shoonya()
                _shoonya_ok = _shoonya.login() if _shoonya else False
                broker_parts.append(f"Shoonya {'🟢' if _shoonya_ok else '🔴'}")
            except Exception as _sh_err:
                broker_parts.append(f"Shoonya 🔴 ({_escape_md_v1(str(_sh_err))})")

            lines.append(f"• *Broker:* {' | '.join(broker_parts)}")

            # Last scan / scheduler heartbeat
            try:
                _health_rows = read_health_state()
                _scheduler_row = next((r for r in _health_rows if r.get("key") == "scheduler_loop"), None)
                _heartbeat_row = next((r for r in _health_rows if r.get("key") == "scheduler_heartbeat"), None)

                if _scheduler_row:
                    _updated = _escape_md_v1(str(_scheduler_row.get("updated_at") or _scheduler_row.get("updatedAt") or "?"))
                    _status = _escape_md_v1(str(_scheduler_row.get("status", "?")))
                    _detail = _escape_md_v1(str(_scheduler_row.get("detail", "")))
                    lines.append(f"• *Last scheduler update:* {_updated}")
                    lines.append(f"• *Scheduler status:* {_status} {_detail}".strip())
                else:
                    lines.append("• *Scheduler health:* ⚪ no heartbeat recorded yet")

                if _heartbeat_row:
                    _hb_status = _escape_md_v1(str(_heartbeat_row.get("status", "?")))
                    _hb_detail = _escape_md_v1(str(_heartbeat_row.get("detail", "")))
                    lines.append(f"• *Heartbeat:* {_hb_status} {_hb_detail}".strip())
            except Exception as _h_err:
                lines.append(f"• *Health state:* ❌ {_escape_md_v1(str(_h_err))}")

            # Disk space
            try:
                import shutil as _shutil
                from pathlib import Path as _Path

                _usage = _shutil.disk_usage(_Path(__file__).resolve().parents[2])
                _free_gb = _usage.free / (1024 * 1024 * 1024)
                lines.append(f"• *Disk free:* {_free_gb:.2f} GB")
            except Exception as _disk_err:
                lines.append(f"• *Disk:* ❌ {_escape_md_v1(str(_disk_err))}")

            send_text("\n".join(lines))
        except Exception as he:
            log.error("Telegram /health failed: %s", he)
            send_text(f"❌ Health check failed: `{_escape_md_v1(str(he))}`")

    elif cmd in ("/hw", "/heavyweights", "/contributors"):
        try:
            from src.alerts.heavyweight_digest import format_heavyweight_scan_digest
            msg = format_heavyweight_scan_digest()
            send_text(msg)
        except Exception as hwe:
            log.error("Telegram /hw failed: %s", hwe)
            send_text(f"❌ Heavyweights summary failed: `{_escape_md_v1(str(hwe))}`")

    elif cmd in ("/futscan", "/scan_futures", "/futures_scan", "/scanfut"):
        send_text("🎯 *Triggering manual Stock Futures EOD scan across 219 F&O stocks...*\n_This scans all eligible contracts, builds levels & features, and will post the ARMED watchlist here upon completion._")
        try:
            from src.stockfut.jobs import job_stockfut_eod_scan
            import threading
            threading.Thread(target=job_stockfut_eod_scan, daemon=True, name="manual-tg-stockfut-scan").start()
        except Exception as scan_err:
            log.error("Telegram /futscan failed: %s", scan_err)
            send_text(f"❌ Failed to dispatch Stock Futures scan: `{_escape_md_v1(str(scan_err))}`")

    elif cmd in ("/help", "/start"):
        help_text = (
            "🤖 **NSEBOT Telegram Commands**\n\n"
            "• `/status` — View current trading state, broker flags & open positions\n"
            "• `/futscan` — 🎯 Trigger manual Stock Futures scan across 219 F&O stocks & send watchlist alert\n"
            "• `/hw` — 🏛️ View latest Top Heavyweights Net Impact across NIFTY, BANK NIFTY & SENSEX\n"
            "• `/pause` — Pause new automated trade entries\n"
            "• `/resume` — Resume automated trade entries & clear broker pause\n"
            "• `/ack` — Acknowledge active Ops Agent incidents and silence repeat alerts (e.g. `/ack` or `/ack P04`)\n"
            "• `/panic` — 🚨 **EMERGENCY STOP**: Cancel all GTTs, market square-off all positions, disable broker & pause\n"
            "• `/restart` — Restart scheduler/scan loop without full process restart\n"
            "• `/health` — Run system health check: DB, broker sessions, scheduler heartbeat, disk space\n"
            "• `/help` — Show this command menu"
        )
        send_text(help_text)

    else:
        send_text(f"❓ Unknown command: `{cmd}`. Type `/help` for available commands.")


def _telegram_listener_worker() -> None:
    """Long-polling daemon thread for Telegram commands."""
    import time
    import urllib.error

    if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN":
        log.info("[telegram_listener] Bot token not configured; command listener not started.")
        return

    offset = 0
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
    log.info("[telegram_listener] Telegram command listener started for authorized chat_id=%s", TELEGRAM_CHAT_ID)

    while not _telegram_listener_stop.is_set():
        try:
            params = urllib.parse.urlencode({
                "offset": offset, "timeout": 20,
                "allowed_updates": json.dumps(["message", "channel_post", "callback_query"]),
            })
            req = urllib.request.Request(
                f"{url}?{params}",
                headers={"User-Agent": "NSEBOT-Telegram-Listener"},
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if not data.get("ok"):
                    time.sleep(3)
                    continue

                for update in data.get("result", []):
                    update_id = update.get("update_id", 0)
                    offset = max(offset, update_id + 1)

                    callback = update.get("callback_query")
                    if callback:
                        chat_id = str((callback.get("message") or {}).get("chat", {}).get("id", ""))
                        if chat_id == str(TELEGRAM_CHAT_ID):
                            _ensure_loop()
                            asyncio.run_coroutine_threadsafe(_answer_digest_callback(callback), _loop)
                        continue

                    message = update.get("message") or update.get("channel_post")
                    if not message:
                        continue

                    # STRICT SECURITY: Only accept commands from TELEGRAM_CHAT_ID
                    chat_id = str(message.get("chat", {}).get("id", ""))
                    if chat_id != str(TELEGRAM_CHAT_ID):
                        log.warning("[telegram_listener] Unauthorized command from chat_id=%s ignored", chat_id)
                        continue

                    text = (message.get("text") or "").strip()
                    if text.startswith("/"):
                        try:
                            _process_telegram_command(text)
                        except Exception as cmd_err:
                            log.error("[telegram_listener] Error executing command '%s': %s", text, cmd_err)

        except (urllib.error.URLError, TimeoutError) as te:
            # Long-poll timeout or transient connection drop — brief sleep and retry
            log.debug("[telegram_listener] Long-poll timeout or transient network drop: %s; retrying", te)
            time.sleep(1)
        except Exception as e:
            if "timed out" in str(e).lower() or "timeout" in str(e).lower():
                log.debug("[telegram_listener] Long-poll read timeout: %s; retrying", e)
                time.sleep(1)
            else:
                log.warning("[telegram_listener] Polling exception: %s", e)
                time.sleep(5)


def start_telegram_command_listener() -> None:
    """Start the background Telegram command listener if not already running."""
    global _telegram_listener_thread
    if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "YOUR_BOT_TOKEN":
        return

    with _telegram_listener_lock:
        if _telegram_listener_thread is not None and _telegram_listener_thread.is_alive():
            return
        _telegram_listener_stop.clear()
        _telegram_listener_thread = threading.Thread(
            target=_telegram_listener_worker,
            name="telegram-cmd-listener",
            daemon=True,
        )
        _telegram_listener_thread.start()
        log.info("[telegram_listener] Telegram command listener thread dispatched.")


def stop_telegram_command_listener() -> None:
    """Stop the background Telegram command listener."""
    global _telegram_listener_thread
    with _telegram_listener_lock:
        if _telegram_listener_thread is not None:
            _telegram_listener_stop.set()
            _telegram_listener_thread = None
            log.info("[telegram_listener] Telegram command listener stopped.")


