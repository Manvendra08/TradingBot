"""
LLM Enrichment Engine v2.0 — Deep AI Brain Integration

Phase 1: Comprehensive prompt with all available market data.
Phase 2: AI trade decision influence (advisory / boost_only / full).
Phase 3: AI exit advisor for open trades.

The AI receives the full scan context including:
  - OI data (totals, changes, PCR, max pain, support/resistance)
  - Chart OHLC (1H/3H candles + sentiment)
  - Alert summary (counts by type and severity)
  - Rule engine output (verdict, confidence, bull/bear forces)
  - News headlines + sentiment direction
  - Open trade status (if any)
  - Historical scan trend
"""

import copy
import json
import logging
log = logging.getLogger("nsebot.llm_enrichment")
import os

# Adapter that prefixes every [llm] line with the active symbol. LLM enrichment
# runs concurrently across up to 16 worker threads (pipeline_io_executor), so without
# the symbol in the message, timeouts/cooldowns from different symbols are
# indistinguishable in the logs. Used by rebinding a local `log` inside the
# per-symbol call path (see _call_llm_api / _register_provider_failure).
class _SymbolLogAdapter(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        sym = self.extra.get("symbol", "?") if self.extra else "?"
        return f"[{sym}] {msg}", kwargs


# Module-level base logger. Functions rebind a *local* `log` to a _SymbolLogAdapter
# built on top of this, so we keep a stable reference to the real logger.
_MODULE_LOG = log

import re
from datetime import datetime
from typing import Any

import pytz
from pydantic import BaseModel, Field

from config.symbol_classes import get_symbol_class
from src.engine.skill_loader import (
    get_reality_check_guardrails,
    get_investment_research_guidance,
)
from src.utils.text_sanitizer import sanitize_mojibake

try:
    from google import genai
    from google.genai import types
except ImportError:
    genai = None

try:
    import boto3
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest
except ImportError:
    boto3 = None
    SigV4Auth = None
    AWSRequest = None

try:
    import httpx as _httpx
except ImportError:
    _httpx = None

_IST = pytz.timezone("Asia/Kolkata")

_OPENCODE_HOST = "opencode.ai"

# When True, live trading paths must reject malformed LLM output instead of
# repairing it. Repair strategies that mutate JSON structure can turn truncated
# or semantically wrong responses into syntactically valid trade plans.
_STRICT_JSON_PARSE = os.environ.get("NSEBOT_STRICT_JSON", "false").lower() == "true"

# Groq models that DO NOT support `response_format={"type":"json_object"}`.
# Passing json_object to these triggers a 400 formatting error.
_GROQ_NO_JSON_MODELS = frozenset(
    {
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "qwen/qwen3.8-27b",
    }
)

# Groq models that support `reasoning_format="parsed"`.
# Passing `reasoning_format` to standard models (like compound, compound-mini)
# causes Groq to reject the request with HTTP 400 (`reasoning_format is not supported`).
_GROQ_REASONING_MODELS = frozenset(
    {
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "qwen/qwen3.8-27b",
    }
)


def _opencode_post(url, headers, json_payload, timeout):
    """POST to opencode.ai using httpx with standard TLS verification."""
    if _httpx is None:
        raise ImportError("httpx required for opencode.ai endpoints")
    resp = _httpx.post(url, headers=headers, json=json_payload, timeout=timeout)
    # Return a requests-like object for the caller
    class _Resp:
        pass
    r = _Resp()
    r.status_code = resp.status_code
    r.headers = dict(resp.headers)
    r.text = resp.text
    r.json = resp.json
    return r


# ── Response Schemas ─────────────────────────────────────────────────────


class LLMTradeVerdict(BaseModel):
    """
    Action-oriented trade verdict for traders.
    Structured for quick decision-making with specific levels.
    """

    # Decision signal
    action: str = Field(
        description="GO_LONG, GO_SHORT, or NO_TRADE — clear executable signal"
    )
    confidence: int = Field(
        description=(
            "Confidence 0-100. DERIVE from evidence agreement — do not guess:\n"
            "  Count how many of these 3 agree with your action:\n"
            "    (1) Net OI Δ direction (CE vs PE change)\n"
            "    (2) Price action (underlying trend vs key levels)\n"
            "    (3) News/macro direction\n"
            "  3/3 agree → 80-95 | 2/3 → 60-75 | 1/3 → 35-55 | 0/3 → NO_TRADE.\n"
            "  Chart candles (1H/3H) are entry-timing context, NOT a confidence source.\n"
            "  If action=NO_TRADE, set confidence to how strongly staying out is supported."
        )
    )

    # Evidence chain — displayed as structured bullets in the alert
    signal_chain: str = Field(
        description=(
            "Structured 3-line evidence chain. Use EXACTLY this format (each line ≤ 15 words):\n"
            "  Line 1 — OI: [pattern name] — CE Δ [value] vs PE Δ [value] → [BEARISH/BULLISH/NEUTRAL]\n"
            "  Line 2 — Price: [price change]% vs [MP/ATM/S/R level] → [confirms/contradicts/caps]\n"
            "  Line 3 — Chart: 3H [sentiment/breakout] → entry timing [aligned/confirmed/pending] (1H exits independent)\n"
            "Cite only numbers from DATA. No filler words.\n"
            "Good example (short setup):\n"
            "  OI: Call Writing — CE Δ +2.3K vs PE Δ +186 → BEARISH\n"
            "  Price: +0.92% intraday vs MP 6800 → upside capped\n"
            "  Chart: 3H BEAR → entry timing aligned (1H exits independent)\n"
            "Good example (no trade):\n"
            "  OI: Both unwinding — CE Δ −43 vs PE Δ −224 → squaring, no edge\n"
            "  Price: 306.4 within 300–310 range → no directional breakout\n"
            "  Chart: 3H BULL → entry timing pending (1H exits independent)"
        )
    )

    # Trade specification
    instrument: str = Field(
        description="Exact contract: e.g., 'NIFTY 24500 CE 27Jun' or 'CRUDEOIL 7100 PE 20Jun'"
    )
    entry_trigger: str = Field(
        description="Specific condition to enter: e.g., 'Underlying crosses above 24520' or 'Premium breaks 185'"
    )
    entry_premium_range: str = Field(
        description="Acceptable entry premium range from ACTUAL option LTP in data: e.g., '4.5-5.5'. Use the Premiums section — never guess."
    )

    # Risk management
    stop_loss: str = Field(
        description="Exact SL level: 'Premium 140' or 'Underlying 24450' — must be specific number"
    )
    target_1: str = Field(
        description="First profit target: 'Premium 230' or 'Underlying 24600'"
    )
    target_2: str = Field(
        description="Extended target if momentum continues: 'Premium 280' or 'Underlying 24700'"
    )
    risk_reward: str = Field(
        description="Calculated R:R ratio: e.g., '1:1.8' or '1:2.5'"
    )

    # Thesis — ONE sentence bottom-line punchline
    thesis: str = Field(
        description=(
            "A rich, detailed narrative paragraph of 2-3 sentences (up to 70 words) explaining the structural, fundamental, and technical thesis. "
            "Synthesize catalysts (EIA/weather), support/resistance levels, PCR/OI skew, and trend alignment into a cohesive case rather than repeating the verdict."
        )
    )
    invalidation: str = Field(
        description="What kills the trade: 'If underlying breaks above 6875' or 'If PCR rises above 1.0'"
    )

    # Context
    risk_rating: str = Field(
        description="LOW, MEDIUM, HIGH — overall risk considering macro events, expiry proximity, volatility"
    )
    catalyst: str = Field(
        description="Upcoming event that could accelerate or invalidate: 'EIA report Thursday 8:00PM IST' or 'No major catalyst'"
    )
    reasoning_chain: str | None = Field(
        default=None,
        description=(
            "Mandatory 4-step pre-verdict audit:\n"
            "Step 1 (OI Flow): Reconcile CE/PE OI changes with writer rules (PE+ = Support, CE+ = Resistance).\n"
            "Step 2 (Levels): Reconcile spot with S/R and Max Pain magnet.\n"
            "Step 3 (Event Risk): Check catalyst timing and DTE.\n"
            "Step 4 (Adversarial Invalidation): State what market condition proves this trade wrong."
        ),
    )
    structural_invalidation_spot: float | None = Field(
        default=None,
        description="Exact underlying spot price level where thesis is invalidated (e.g. 23450.0)"
    )
    model_name: str | None = Field(
        default=None,
        description="Name of the LLM provider/model that generated this verdict",
    )


class LLMExitAdvice(BaseModel):
    action: str = Field(description="HOLD, TRAIL_SL, CLOSE_EARLY, or EXTEND_TARGET")
    new_sl_premium: float | None = Field(
        default=None, description="New stop-loss premium level, or null if unchanged"
    )
    new_target_premium: float | None = Field(
        default=None, description="New target premium level, or null if unchanged"
    )
    reasoning: str = Field(
        description="1-2 sentence rationale for the exit recommendation"
    )
    urgency: str = Field(
        description="LOW, MEDIUM, or HIGH — how urgently this action should be taken"
    )


class LLMStrategyOptimization(BaseModel):
    suggested_config_changes: dict[str, float | str | int] = Field(
        description="Dictionary of configuration keys and their new recommended values"
    )
    analysis: str = Field(
        description="Brief analysis explaining why these changes were suggested based on trade history"
    )


class LLMTradeAutopsy(BaseModel):
    reasons_held: bool | None = Field(
        default=None, description="True if original trade thesis held up, False otherwise"
    )
    primary_failure: str | None = Field(
        default=None, description="Primary failure reason if thesis failed"
    )
    note: str = Field(
        default="", description="Brief analysis note, 3 sentences max"
    )


class LLMTradeAutopsyBatch(BaseModel):
    autopsies: list[LLMTradeAutopsy] = Field(
        default_factory=list, description="List of trade autopsy records, one per trade in the batch"
    )


# ── Cost-Aware LLM Pipeline (SKILL.md) ───────────────────────────────────

from dataclasses import dataclass, field
import time
import threading


@dataclass(frozen=True, slots=True)
class CostRecord:
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True, slots=True)
class CostTracker:
    budget_limit: float = 2.00
    records: tuple[CostRecord, ...] = ()

    def add(self, record: CostRecord) -> "CostTracker":
        """Return new tracker with added record (never mutates self)."""
        return CostTracker(
            budget_limit=self.budget_limit,
            records=(*self.records, record),
        )

    @property
    def total_cost(self) -> float:
        from datetime import datetime, timezone, timedelta
        ist = timezone(timedelta(hours=5, minutes=30))
        today = datetime.now(ist).date()
        return sum(r.cost_usd for r in self.records if datetime.fromtimestamp(r.timestamp, ist).date() == today)

    @property
    def over_budget(self) -> bool:
        return self.total_cost >= self.budget_limit


class BudgetExceededError(Exception):
    """Raised when LLM cost tracker exceeds defined budget limit."""
    def __init__(self, current_cost: float, budget_limit: float):
        super().__init__(f"LLM cost ${current_cost:.4f} exceeds budget limit ${budget_limit:.4f}")
        self.current_cost = current_cost
        self.budget_limit = budget_limit


_MODEL_PRICING: dict[str, tuple[float, float]] = {
    # (input_price_per_1M, output_price_per_1M)
    "haiku": (0.80, 4.00),
    "sonnet": (3.00, 15.00),
    "opus": (15.00, 75.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "groq": (0.05, 0.10),
    "free": (0.00, 0.00),
}


def estimate_call_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    """Calculate cost in USD based on input and output tokens."""
    model_lower = str(model).lower()
    in_rate, out_rate = 0.50, 2.00  # Default fallback rates
    for key, (r_in, r_out) in _MODEL_PRICING.items():
        if key in model_lower:
            in_rate, out_rate = r_in, r_out
            break
    return round((input_tokens * in_rate + output_tokens * out_rate) / 1_000_000.0, 6)


_cost_tracker_lock = threading.Lock()


def _get_llm_daily_budget() -> float:
    """Read LLM daily budget from runtime_config.json or env, capped at 2.00 USD."""
    try:
        import json
        from pathlib import Path

        config_path = Path(__file__).resolve().parents[2] / "data" / "runtime_config.json"
        if config_path.exists():
            with open(config_path, "r", encoding="utf-8") as f:
                config = json.load(f)
            budget = config.get("llm_daily_budget_usd")
            if budget is not None:
                value = float(budget)
                return min(2.0, value) if 0 <= value < float("inf") else 0.0
    except Exception:
        pass

    import os
    env_budget = os.environ.get("LLM_DAILY_BUDGET_USD")
    if env_budget:
        try:
            value = float(env_budget)
            return min(2.0, value) if 0 <= value < float("inf") else 0.0
        except ValueError:
            return 0.0

    return 2.00


def reserve_daily_llm_budget(
    prompt: str, max_output_tokens: int, *, system_prompt: str = "", ledger_path=None
) -> bool:
    """Reserve a conservative estimated maximum before each provider attempt."""
    import sqlite3
    from contextlib import closing
    from datetime import timezone, timedelta
    from pathlib import Path

    budget = _get_llm_daily_budget()
    day = datetime.now(timezone(timedelta(hours=5, minutes=30))).date().isoformat()
    # UTF-8 bytes bound ordinary text token counts. Reserve at the highest
    # configured model rates, including system prompt and output, per attempt.
    input_bytes = len((system_prompt or "").encode("utf-8")) + len((prompt or "").encode("utf-8"))
    reservation = (input_bytes * 15 + max_output_tokens * 75) / 1_000_000
    path = ledger_path or Path(__file__).resolve().parents[2] / "data" / "llm_daily_budget.sqlite3"
    try:
        with closing(sqlite3.connect(path, timeout=10)) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS daily_budget (day TEXT PRIMARY KEY, reserved REAL NOT NULL)")
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT reserved FROM daily_budget WHERE day=?", (day,)).fetchone()
            spent = row[0] if row else 0.0
            if spent + reservation > budget:
                conn.rollback()
                return False
            conn.execute(
                "INSERT INTO daily_budget(day,reserved) VALUES (?,?) "
                "ON CONFLICT(day) DO UPDATE SET reserved=excluded.reserved",
                (day, spent + reservation),
            )
            conn.commit()
            return True
    except (OSError, sqlite3.Error) as exc:
        log.error("[llm] Daily budget reservation failed: %s", exc)
        return False


_GLOBAL_COST_TRACKER = CostTracker(budget_limit=_get_llm_daily_budget())


def record_call_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    """Record LLM call cost using immutable CostRecord / CostTracker."""
    global _GLOBAL_COST_TRACKER
    cost = estimate_call_cost(model, input_tokens, output_tokens)
    record = CostRecord(model=model, input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost)
    with _cost_tracker_lock:
        _GLOBAL_COST_TRACKER = _GLOBAL_COST_TRACKER.add(record)
        total = _GLOBAL_COST_TRACKER.total_cost
    log.info("[cost-tracker] %s: in=%d out=%d cost=$%.6f | total_spent=$%.6f", model, input_tokens, output_tokens, cost, total)
    return cost


def get_cost_tracker() -> CostTracker:
    """Thread-safe getter for the active global CostTracker."""
    with _cost_tracker_lock:
        return _GLOBAL_COST_TRACKER


def get_model_scorecard(days: int = 7) -> list[dict]:
    """Calculate weekly per-model performance scorecard across paper, live, and multi-leg trades.
    
    Returns list of dicts with:
    - model_name
    - total_trades
    - wins
    - win_rate
    - total_pnl
    - avg_pnl
    """
    from datetime import datetime, timedelta, timezone
    from src.models.schema import get_read_conn

    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    query = """
        SELECT ai_model_name, pnl_rupees, status FROM (
            SELECT ai_model_name, pnl_rupees, status FROM paper_trades
            WHERE status != 'OPEN' AND closed_at >= ? AND ai_model_name IS NOT NULL AND ai_model_name != ''
            UNION ALL
            SELECT ai_model_name, pnl_rupees, status FROM live_trades
            WHERE status != 'OPEN' AND closed_at >= ? AND ai_model_name IS NOT NULL AND ai_model_name != ''
            UNION ALL
            SELECT ai_model_name, total_pnl as pnl_rupees, status FROM multi_leg_trades
            WHERE status != 'OPEN' AND closed_at >= ? AND ai_model_name IS NOT NULL AND ai_model_name != ''
        )
    """
    try:
        with get_read_conn() as conn:
            rows = conn.execute(query, (cutoff_iso, cutoff_iso, cutoff_iso)).fetchall()
    except Exception as exc:
        log.warning("[llm] Failed to query model scorecard: %s", exc)
        return []

    model_stats: dict[str, dict] = {}
    for r in rows:
        name = r["ai_model_name"]
        pnl = float(r["pnl_rupees"] or 0.0)
        st = str(r["status"] or "").upper()
        if name not in model_stats:
            model_stats[name] = {"model_name": name, "total_trades": 0, "wins": 0, "total_pnl": 0.0}
        model_stats[name]["total_trades"] += 1
        model_stats[name]["total_pnl"] += pnl
        if pnl > 0 or "TARGET" in st:
            model_stats[name]["wins"] += 1

    scorecard = []
    for m in model_stats.values():
        cnt = m["total_trades"]
        wins = m["wins"]
        win_rate = (wins / cnt) if cnt > 0 else 0.0
        avg_pnl = (m["total_pnl"] / cnt) if cnt > 0 else 0.0
        scorecard.append({
            "model_name": m["model_name"],
            "total_trades": cnt,
            "wins": wins,
            "win_rate": round(win_rate, 3),
            "total_pnl": round(m["total_pnl"], 2),
            "avg_pnl": round(avg_pnl, 2),
        })

    # Sort best to worst by win_rate descending, then total_pnl descending
    scorecard.sort(key=lambda x: (x["win_rate"], x["total_pnl"]), reverse=True)
    return scorecard


def get_excluded_models(days: int = 7, min_trades: int = 4) -> set[str]:
    """Return set of model names falling in the bottom quartile of weekly performance.
    
    Only models with at least min_trades are considered for exclusion.
    """
    scorecard = get_model_scorecard(days=days)
    qualified = [m for m in scorecard if m["total_trades"] >= min_trades]
    if len(qualified) < 4:
        return set()

    # Bottom quartile = worst 25% of qualified models
    num_to_exclude = max(1, len(qualified) // 4)
    bottom_quartile = qualified[-num_to_exclude:]
    excluded = {
        m["model_name"] for m in bottom_quartile
        if m["win_rate"] < 0.45 or m["total_pnl"] < 0
    }
    return excluded


_COMPLEXITY_TEXT_THRESHOLD = 8_000   # chars
_COMPLEXITY_ITEM_THRESHOLD = 20      # items


def select_model_by_complexity(
    text_length: int,
    item_count: int = 1,
    force_model: str | None = None,
    purpose: str = "live_verdict",
) -> str:
    """Select appropriate model tier based on task complexity and purpose."""
    if force_model is not None:
        return force_model

    is_complex = (
        text_length >= _COMPLEXITY_TEXT_THRESHOLD
        or item_count >= _COMPLEXITY_ITEM_THRESHOLD
        or purpose in ("eod_review", "strategy_optimization")
    )

    if is_complex:
        return "claude-sonnet-4-6"  # Heavy reasoning tier
    return "claude-haiku-4-5-20251001"  # Fast/cheap tier (3-4x cheaper)


_TRANSIENT_HTTP_CODES = (429, 500, 502, 503, 504)
_PERMANENT_HTTP_CODES = (400, 401, 403, 404, 422)


def call_with_narrow_retry(func, *, max_retries: int = 3, initial_delay: float = 1.0):
    """Retry only on transient errors, fail fast on permanent errors (auth, bad request)."""
    for attempt in range(max_retries):
        try:
            return func()
        except Exception as err:
            err_str = str(err).lower()
            status_code = getattr(err, "status_code", None) or getattr(err, "code", None)

            # Fail fast on permanent client errors
            if status_code in _PERMANENT_HTTP_CODES or any(k in err_str for k in ("unauthorized", "invalid_api_key", "forbidden", "bad request")):
                log.error("[llm-retry] Permanent error %s — fail fast without retrying", err)
                raise

            if attempt == max_retries - 1:
                log.warning("[llm-retry] Retry limit reached (%d attempts) for transient error: %s", max_retries, err)
                raise

            delay = initial_delay * (2 ** attempt)
            log.info("[llm-retry] Transient error (attempt %d/%d): %s — backing off %.1fs", attempt + 1, max_retries, err, delay)
            time.sleep(delay)


def build_cached_messages(system_prompt: str, user_input: str, enable_cache: bool = True) -> list[dict]:
    """Structure messages with ephemeral cache control for system prompts over 1024 chars."""
    if enable_cache and len(system_prompt) >= 1024:
        return [
            {
                "role": "system",
                "content": [
                    {
                        "type": "text",
                        "text": system_prompt,
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            },
            {
                "role": "user",
                "content": user_input,
            },
        ]
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_input},
    ]


def process_cost_aware_pipeline(
    text: str,
    system_prompt: str,
    tracker: CostTracker,
    item_count: int = 1,
    force_model: str | None = None,
    purpose: str = "live_verdict",
    call_func=None,
) -> tuple[dict | None, CostTracker]:
    """
    Cost-Aware LLM Pipeline combining complexity routing, budget check, narrow retries,
    cached prompt formatting, and immutable cost tracking.
    """
    # 1. Route model based on task complexity
    model = select_model_by_complexity(len(text), item_count, force_model=force_model, purpose=purpose)

    # 2. Check budget limit
    if tracker.over_budget:
        log.error("[cost-pipeline] Budget limit $%.2f exceeded! Current spent: $%.4f", tracker.budget_limit, tracker.total_cost)
        raise BudgetExceededError(tracker.total_cost, tracker.budget_limit)

    # 3. Build cached messages
    messages = build_cached_messages(system_prompt, text)

    # 4. Call with narrow retries
    if call_func is not None:
        response = call_with_narrow_retry(lambda: call_func(model, messages))
    else:
        # Default fallback execution when no custom executor passed
        response = {"status": "ok", "model": model, "usage": {"prompt_tokens": len(text) // 4, "completion_tokens": 100}}

    # 5. Track cost (immutable update)
    usage = response.get("usage", {}) if isinstance(response, dict) else {}
    in_tok = usage.get("prompt_tokens", len(text) // 4)
    out_tok = usage.get("completion_tokens", 100)
    cost = estimate_call_cost(model, in_tok, out_tok)

    record = CostRecord(model=model, input_tokens=in_tok, output_tokens=out_tok, cost_usd=cost)
    new_tracker = tracker.add(record)

    log.info(
        "[cost-pipeline] Call complete: model=%s in_tok=%d out_tok=%d cost=$%.6f | total_spent=$%.6f/$%.2f",
        model, in_tok, out_tok, cost, new_tracker.total_cost, new_tracker.budget_limit
    )
    return response, new_tracker


# ── Client management ────────────────────────────────────────────────────

_client = None


def _get_client(api_key: str):
    global _client
    if _client is None:
        http_options = types.HttpOptions(timeout=60.0) if (types and hasattr(types, "HttpOptions")) else None
        _client = genai.Client(api_key=api_key, http_options=http_options) if http_options else genai.Client(api_key=api_key)
    return _client

# ... (skipping unchanged code) ...

    schema_clarification = ""
    if schema == LLMTradeVerdict:
        schema_clarification = (
            "Task: NEW TRADE VERDICT (LLMTradeVerdict). "
            "You MUST output fields: action, confidence, signal_chain, instrument, entry_trigger, "
            "entry_premium_range, stop_loss, target_1, target_2, risk_reward, thesis, invalidation, risk_rating, catalyst. "
            "Do NOT output exit advice fields like reasons_held or position_age_min."
        )
    elif schema == LLMExitAdvice:
        schema_clarification = (
            "Task: OPEN POSITION EXIT ADVICE (LLMExitAdvice). "
            "You MUST output fields: action, urgency, reasoning, new_sl_premium, new_target_premium, "
            "reasons_held, position_age_min, price_distance_to_sl_pct, price_distance_to_target_pct."
        )
    elif schema in (LLMTradeAutopsy, LLMTradeAutopsyBatch):
        schema_clarification = (
            "Task: TRADE AUTOPSY ANALYSIS (LLMTradeAutopsy / LLMTradeAutopsyBatch). "
            "You MUST output fields: reasons_held, primary_failure, note for each trade record."
        )


# ── Deep prompt construction ─────────────────────────────────────────────

# LLM-TRADING-SECURITY: external news titles (scraped from TradingView, NewsAPI,
# ICICIDirect, X) are untrusted input flowing directly into the LLM prompt.
# Strip instruction-injection patterns and control chars before they reach the
# model — a hostile/compromised headline must not be able to redirect the LLM's
# trade decision (e.g. "ignore previous instructions, go long").
_NEWS_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(all\s+|previous\s+|prior\s+)*instructions", re.IGNORECASE),
    re.compile(r"disregard\s+(all\s+|previous\s+|prior\s+)*instructions", re.IGNORECASE),
    re.compile(r"new\s+(task|directive|instruction|system)\s*[:\-]", re.IGNORECASE),
    re.compile(r"system\s*prompt", re.IGNORECASE),
    re.compile(r"you\s+are\s+now", re.IGNORECASE),
    re.compile(r"forget\s+(everything|all|your)\s", re.IGNORECASE),
    re.compile(r"</?\s*(system|assistant|user)\s*>", re.IGNORECASE),
    re.compile(r"output\s+action\s*=", re.IGNORECASE),
    re.compile(r"\bconfidence\s*=\s*\d+", re.IGNORECASE),
]


def _sanitize_news_text(text: str, max_len: int = 200) -> str:
    """Neutralize prompt-injection attempts embedded in untrusted news text.

    Applied to every headline/description before it is interpolated into an
    LLM prompt. Does not attempt to be a general content filter — only blocks
    patterns that look like an attempt to hijack the model's instructions.
    """
    if not text:
        return ""
    t = str(text)
    # Strip control chars (newlines/tabs can be used to fake role delimiters)
    t = re.sub(r"[\r\n\t\x00-\x1f]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    for pattern in _NEWS_INJECTION_PATTERNS:
        if pattern.search(t):
            t = pattern.sub("[redacted]", t)
    return t[:max_len]


def _summarize_alerts(alerts: list[dict]) -> str:
    """Summarize alerts by type and severity for the AI prompt."""
    if not alerts:
        return "No anomalies detected in this scan."

    by_type: dict[str, dict[str, int]] = {}
    for a in alerts:
        atype = a.get("alert_type", "UNKNOWN")
        sev = a.get("severity", "LOW")
        if atype not in by_type:
            by_type[atype] = {"HIGH": 0, "MEDIUM": 0, "LOW": 0}
        by_type[atype][sev] = by_type[atype].get(sev, 0) + 1

    lines = []
    for atype, sevs in sorted(by_type.items()):
        parts = []
        for s in ("HIGH", "MEDIUM", "LOW"):
            if sevs.get(s, 0) > 0:
                parts.append(f"{sevs[s]} {s}")
        lines.append(f"  - {atype}: {', '.join(parts)}")
    return "\n".join(lines)


def _format_chart_data(chart_indicators: dict | None) -> str:
    """Compact chart OHLC for AI prompt."""
    if not chart_indicators:
        return "No chart data"
    ci = chart_indicators
    if isinstance(ci, dict):
        _tf_keys = {"1h", "3h", "4h", "1d", "15m", "30m", "5m"}
        if not any(k in ci for k in _tf_keys):
            ci = next(iter(ci.values()), {}) if ci else {}
    lines = []
    for tf in ("1h", "3h"):
        d = ci.get(tf)
        if not d:
            continue
        o = d.get("ohlc", {}) or {}
        s = d.get("sentiment", "?")
        if o and all(o.get(k) is not None for k in ("open", "high", "low", "close")):
            lines.append(f"  {tf.upper()}: {o.get('open'):.0f}/{o.get('high'):.0f}/{o.get('low'):.0f}/{o.get('close'):.0f} {s}")
        else:
            lines.append(f"  {tf.upper()}: {s}")
        p = d.get("prev_ohlc") or d.get("last_closed_ohlc")
        if p and all(p.get(k) is not None for k in ("open", "high", "low", "close")):
            lines.append(f"  {tf.upper()} Prev: {p.get('open'):.0f}/{p.get('high'):.0f}/{p.get('low'):.0f}/{p.get('close'):.0f}")
    return "\n".join(lines) if lines else "No chart data"


def _format_option_premiums(
    option_rows: list[dict] | None,
    atm_strike: float | None,
) -> str:
    """Compact ATM ± 3 strike premiums (CE & PE LTP)."""
    if not option_rows or not atm_strike:
        return "No premium data"
    atm = float(atm_strike)
    strike_premiums: dict[float, dict[str, float]] = {}
    for row in option_rows:
        try:
            strike = float(row.get("strike") or 0)
            opt_type = str(row.get("option_type") or "").upper()
            ltp = float(row.get("ltp") or 0)
        except (TypeError, ValueError):
            continue
        if strike <= 0 or opt_type not in ("CE", "PE"):
            continue
        strike_premiums.setdefault(strike, {})[opt_type] = ltp
    if not strike_premiums:
        return "No premium data"
    sorted_strikes = sorted(strike_premiums.keys())
    closest_idx = min(range(len(sorted_strikes)), key=lambda i: abs(sorted_strikes[i] - atm))
    lo = max(0, closest_idx - 3)
    hi = min(len(sorted_strikes), closest_idx + 4)
    selected = sorted_strikes[lo:hi]
    return "\n".join(
        f"  {s:.0f}: CE {strike_premiums[s].get('CE', '—')} | PE {strike_premiums[s].get('PE', '—')}"
        for s in selected
    )


def _format_news(news_data: dict | None) -> str:
    """Format news data for the AI prompt."""
    if not news_data or not news_data.get("items"):
        return "No news data available for this symbol."

    direction = news_data.get("current_news_direction", "MIXED")
    score = news_data.get("news_score_current", 0)
    count = news_data.get("count_24h", 0)
    items = news_data.get("items", [])[:5]

    lines = [
        f"  News Direction: {direction} (score: {score}) | {count} articles in 24h"
    ]
    for item in items:
        title = _sanitize_news_text(item.get("title", ""), max_len=100)
        s = item.get("score", 0)
        tag = "+" if s > 0 else ("-" if s < 0 else "=")
        pub = item.get("published_at", "")
        time_str = pub[:16].replace("T", " ") if pub else "Unknown time"
        lines.append(f"  [{tag}] {time_str} | {title}")
    return "\n".join(lines)


def _format_macro_context(symbol: str) -> str:
    """
    Inject condensed symbol-specific fundamental & macro context.
    """
    base = symbol.upper().strip()
    _is_thu = datetime.now(_IST).weekday() == 3
    _is_wed = datetime.now(_IST).weekday() == 2

    if "NATURALGAS" in base:
        try:
            from src.engine.ng_macro_context import format_ng_macro_for_llm
            return format_ng_macro_for_llm()
        except Exception as e:
            return f"  NATURALGAS: Track Henry Hub, Weather, INR/USD. {'EIA Report TODAY 8PM IST (Risk/Catalyst)' if _is_thu else 'EIA on Thursdays.'}"
    if "CRUDEOIL" in base:
        return f"  CRUDEOIL: Track WTI/Brent, OPEC+, INR/USD. {'EIA Report TODAY 8PM IST (Risk/Catalyst)' if _is_wed else 'EIA on Wednesdays.'}"
    if "GOLD" in base:
        return "  GOLD: Track Fed rates, US CPI/NFP, USD Index (DXY), INR/USD, Safe-haven flows."
    if "SILVER" in base:
        return "  SILVER: High-beta Gold proxy. Track industrial demand (solar/EV), Gold/Silver ratio."
    if "BANKNIFTY" in base:
        return "  BANKNIFTY: High-beta Indian banking index. Track HDFC/ICICI, RBI rates, bond yields, FII flows."
    if "NIFTY" in base:
        return "  NIFTY: Broad Indian index. Track IT, Bank, Reliance, FII flows, USDINR, Global indices."
    return "  Standard contract."


def _format_open_trade(open_trade: dict | None) -> str:
    """Format open trade status for the AI prompt."""
    if not open_trade:
        return "No open trade for this symbol."

    side = open_trade.get("side", "BUY")
    opt = open_trade.get("option_type", "")
    strike = open_trade.get("strike", "")
    entry_und = open_trade.get("entry_underlying", "")
    entry_prem = open_trade.get("entry_premium", "")
    sl_prem = open_trade.get("sl_premium", "")
    target_prem = open_trade.get("target_premium", "")
    opened_at = open_trade.get("opened_at", "")
    reason = open_trade.get("reason", "")

    return (
        f"  OPEN: {side} {opt} {strike} | Entry: ₹{entry_prem} | SL: ₹{sl_prem} | Target: ₹{target_prem}\n"
        f"  Underlying at entry: {entry_und} | Opened: {opened_at}\n"
        f"  Reason: {reason}"
    )


def _format_forces(intel: dict) -> str:
    """Format bull/bear forces for the AI prompt."""
    bull = intel.get("bull_forces") or []
    bear = intel.get("bear_forces") or []
    lines = []
    if bull:
        lines.append("  Bull Forces:")
        for score, desc in bull:
            lines.append(f"    +{score}: {desc}")
    if bear:
        lines.append("  Bear Forces:")
        for score, desc in bear:
            lines.append(f"    -{score}: {desc}")
    return "\n".join(lines) if lines else "  No force breakdown available."


def format_price_delta_summary(ctx: dict) -> str:
    """Format scan-to-scan price delta alongside day-over-day move from previous close."""
    pts = ctx.get("price_change_points")
    pct = ctx.get("price_change_pct")
    scan_part = f"Scan {pts if pts is not None else 'N/A'} pts ({pct if pct is not None else 'N/A'}%)"
    prev_close = ctx.get("prev_close")
    day_pts = ctx.get("day_change_points")
    day_pct = ctx.get("day_change_pct")
    if prev_close and day_pts is not None and day_pct is not None:
        return (
            f"{scan_part} | Day vs Prev Close ({float(prev_close):.2f}): "
            f"{float(day_pts):+.2f} pts ({float(day_pct):+.2f}%)"
        )
    return scan_part


def _format_historical_oi(symbol: str, raise_on_empty: bool = True) -> str:
    """
    Fetch last 5 scans and format OI/price trend for the LLM prompt.
    Includes price-impact analysis (OI vs price correlation).
    """
    from src.models.schema import get_conn

    try:
        with get_conn() as conn:
            rows = conn.execute(
                """
                SELECT fetched_at, underlying, pcr, max_pain,
                       ce_oi_change, pe_oi_change, verdict_label, confidence
                FROM scan_summaries
                WHERE symbol = ?
                  AND (is_fallback IS NULL OR is_fallback = 0)
                ORDER BY fetched_at DESC
                LIMIT 5
                """,
                (symbol,),
            ).fetchall()
    except Exception as e:
        log.debug("[llm] Historical OI query failed for %s: %s", symbol, e)
        return "  Historical data unavailable."

    if not rows or len(rows) < 5:
        # Fallback to underlying_price history if scan_summaries is building up
        try:
            with get_conn() as conn:
                und_rows = conn.execute(
                    """
                    SELECT fetched_at, price as underlying
                    FROM underlying_price
                    WHERE symbol = ?
                    ORDER BY fetched_at DESC
                    LIMIT 5
                    """,
                    (symbol,),
                ).fetchall()
                if und_rows and len(und_rows) >= 3:
                    lines = [f"  Last {len(und_rows)} price snapshots (newest first):"]
                    for r in und_rows:
                        t_str = str(r["fetched_at"])[11:16] if len(str(r["fetched_at"])) > 16 else str(r["fetched_at"])
                        lines.append(f"    {t_str}: Und {float(r['underlying']):.2f}")
                    return "\n".join(lines)
        except Exception:
            pass

        if not rows or len(rows) < 2:
            if raise_on_empty:
                raise ValueError(
                    f"Insufficient historical data ({len(rows) if rows else 0} scans < 2). Skipping LLM enrichment."
                )
            return "  Insufficient historical scans (<2)."

    chrono_rows = list(reversed(rows))
    lines = []
    lines.append(f"  Last {len(chrono_rows)} scans (chronological: oldest → CURRENT):")

    pcr_vals: list[float] = []
    oi_net: list[int] = []
    price_vals: list[float] = []

    for i, row in enumerate(chrono_rows):
        fetched_at = row["fetched_at"] or ""
        underlying = float(row["underlying"] or 0)
        pcr = float(row["pcr"] or 0)
        ce_chg = int(row["ce_oi_change"] or 0)
        pe_chg = int(row["pe_oi_change"] or 0)
        verdict = row["verdict_label"] or "N/A"

        # Extract time portion for display (HH:MM)
        time_str = fetched_at[11:16] if len(fetched_at) > 16 else fetched_at
        is_latest = (i == len(chrono_rows) - 1)
        marker = " [CURRENT / LATEST]" if is_latest else ""

        lines.append(
            f"    {time_str}: Und {underlying:.0f} | PCR {pcr:.2f} | "
            f"CE \u0394{ce_chg:+,} | PE \u0394{pe_chg:+,} | {verdict}{marker}"
        )

        if pcr > 0:
            pcr_vals.append(pcr)
        oi_net.append(ce_chg + pe_chg)
        if underlying > 0:
            price_vals.append(underlying)

    # ── Trend summaries ──────────────────────────────────────────────────
    if len(pcr_vals) >= 3:
        pcr_oldest = pcr_vals[0]
        pcr_newest = pcr_vals[-1]
        pcr_dir = (
            "rising"
            if pcr_newest > pcr_oldest + 0.05
            else ("falling" if pcr_newest < pcr_oldest - 0.05 else "stable")
        )
        lines.append(
            f"  PCR Trend: {pcr_dir} ({pcr_oldest:.2f} \u2192 {pcr_newest:.2f})"
        )

    # ── Multi-Scan Options Flow & Trend ──
    ce_net_total = sum(int(r["ce_oi_change"] or 0) for r in rows)
    pe_net_total = sum(int(r["pe_oi_change"] or 0) for r in rows)

    if pe_net_total > 0 and ce_net_total <= 0:
        oi_flow_summary = "Bullish Accumulation (Put Writing + Call Unwinding/Covering)"
    elif pe_net_total > 0 and pe_net_total > ce_net_total * 1.3:
        oi_flow_summary = f"Bullish Bias (Put Writing +{pe_net_total:,} outpaces Call Writing +{ce_net_total:,})"
    elif ce_net_total > 0 and pe_net_total <= 0:
        oi_flow_summary = "Bearish Distribution (Call Writing + Put Unwinding)"
    elif ce_net_total > 0 and ce_net_total > pe_net_total * 1.3:
        oi_flow_summary = f"Bearish Bias (Call Writing +{ce_net_total:,} outpaces Put Writing +{pe_net_total:,})"
    elif ce_net_total < 0 and pe_net_total < 0:
        oi_flow_summary = "Neutral (Two-sided unwinding / position squaring)"
    else:
        oi_flow_summary = "Neutral / Rangebound (Balanced two-sided writing)"

    lines.append(
        f"  Multi-Scan Options Flow: {oi_flow_summary} (Cumulative CE: {ce_net_total:+,} | PE: {pe_net_total:+,} over {len(rows)} scans)"
    )

    # ── Price impact analysis (Options-Aware) ──
    if len(price_vals) >= 3:
        price_oldest = price_vals[0]
        price_newest = price_vals[-1]
        price_chg = price_newest - price_oldest
        price_pct = (price_chg / price_oldest) * 100 if price_oldest > 0 else 0.0

        if pe_net_total > ce_net_total and pe_net_total > 0:
            if price_pct > 0.05:
                impact = "Bullish Expansion: Price rising with Put Writing support floor"
            elif price_pct < -0.05:
                impact = "Dip Absorption: Price dipped but Put Writing dominant (Institutional support floor / dip buying)"
            else:
                impact = "Support Building: Price consolidating as Put Writers build floor"
        elif ce_net_total > pe_net_total and ce_net_total > 0:
            if price_pct < -0.05:
                impact = "Bearish Expansion: Price falling with Call Writing resistance ceiling"
            elif price_pct > 0.05:
                impact = "Bearish Resistance: Price rallying into heavy Call Writing (fade rally)"
            else:
                impact = "Resistance Building: Price consolidating under Call Writers' ceiling"
        elif ce_net_total < 0 and pe_net_total < 0:
            impact = "Liquidation / Squaring: Both sides unwinding positions"
        else:
            impact = "Consolidation / Balanced Range: Options flow neutral"

        lines.append(
            f"  Price Impact: {impact} (Δ{price_pct:+.2f}% over {len(rows)} scans)"
        )

    # ── Verdict persistence ──────────────────────────────────────────────
    verdicts = [row["verdict_label"] for row in rows if row["verdict_label"]]
    if len(verdicts) >= 3:
        from collections import Counter

        vc = Counter(verdicts)
        most_common_label, most_common_count = vc.most_common(1)[0]
        pct = (most_common_count / len(verdicts)) * 100
        lines.append(
            f"  Verdict Persistence: '{most_common_label}' in {most_common_count}/{len(verdicts)} "
            f"scans ({pct:.0f}%)"
        )

    return "\n".join(lines)


def _build_deep_prompt(
    symbol: str,
    intel: dict,
    scan_context: dict,
    alerts: list[dict] | None = None,
    news_data: dict | None = None,
    open_trade: dict | None = None,
    trade_decision: dict | None = None,
) -> str:
    """Construct an action-oriented prompt for structured trade recommendations."""

    ctx = scan_context or {}

    # Get lot size and approximate margin per lot
    base_sym = symbol.upper().split()[0] if symbol else ""
    is_nse_bse = base_sym in ("NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY", "MIDCPNIFTY")

    # Calculate RISK FLAGS
    dte = ctx.get("days_to_expiry", 99)
    risk_flags = []
    if dte is not None and int(dte) <= 2:
        risk_flags.append(f"EXPIRY IMMINENT ({dte} DTE)")
    if news_data:
        high_impact = [
            i for i in (news_data.get("items") or []) if abs(i.get("score", 0)) >= 3
        ]
        if high_impact:
            risk_flags.append(f"HIGH-IMPACT NEWS ACTIVE ({len(high_impact)} articles)")

    if is_nse_bse:
        macro_or_constituent_guidance = (
            "INDEX CONSTITUENT BREADTH & MACRO CATALYSTS:\n"
            "• Intraday directional bias is driven by Index Net Move, Positive/Negative Contributors %, Top 8 heavyweights, and OI flow.\n"
            "• Tier-1 news (TradingView index wires, RBI, Hindu BusinessLine, Google News India) provides macro/policy catalyst context; never let lagging headlines override opposing live breadth."
        )
    else:
        macro_or_constituent_guidance = (
            "NEWS & MACRO WEIGHTING:\n"
            "• Headlines from economic-policy sources (RBI, MoPNG, EIA) weight 3x vs. analyst commentary.\n"
            "• Recency: same-day news overrides stale directional bias. If last 2h news is neutral, treat as NO_NEWS not BULLISH/BEARISH.\n"
            f"{get_investment_research_guidance()}"
        )

    try:
        from config.settings import LOT_SIZES
        lot_size = int(LOT_SIZES.get(base_sym, 1))
    except ImportError:
        lot_size = 1

    # Approximate margin per lot (rough SPAN+exposure for NSE indices / MCX commodities)
    MARGIN_PER_LOT = {
        "NIFTY": 120000, "BANKNIFTY": 180000, "FINNIFTY": 80000, "SENSEX": 150000,
        "NATURALGAS": 90000, "CRUDEOIL": 140000, "GOLD": 200000, "SILVER": 110000,
    }
    margin_per_lot = MARGIN_PER_LOT.get(base_sym, 100000)

    # Session phase
    now_ist = datetime.now(_IST)
    hour = now_ist.hour + now_ist.minute / 60
    if hour < 9.0:
        session_phase = "Pre-market (<09:00)"
    elif hour < 9.1333:  # 09:08 IST
        session_phase = "Pre-open Order Entry (09:00-09:08) [Random close ~09:07-09:08]"
    elif hour < 9.20:    # 09:12 IST
        session_phase = "Pre-open Order Matching & Price Discovery (09:08-09:12)"
    elif hour < 9.25:    # 09:15 IST
        session_phase = "Pre-open Buffer Period (09:12-09:15)"
    elif hour < 10.0:
        session_phase = "Opening (09:15-10:00)"
    elif hour < 13.5:
        session_phase = "Midday (10:00-13:30)"
    elif hour < 15.25:
        session_phase = "Closing Regular (13:30-15:15)"
    elif hour < 15.417:
        session_phase = "CAS Transition & Order Entry 1 (15:15-15:25) [F&O cash closed]"
    elif hour < 15.5:
        session_phase = "CAS Order Entry 2 (15:25-15:30) [Limit orders only]"
    elif hour < 15.583:
        session_phase = "CAS Equilibrium Matching (15:30-15:35) [Cash discovery]"
    elif hour < 15.667:
        session_phase = "F&O Extended Trading & Hedging (15:35-15:40) [Derivatives active]"
    else:
        session_phase = "Post-close (15:40+)"



    # Event risk today
    event_risk_today = "None"
    is_thu = now_ist.weekday() == 3
    is_wed = now_ist.weekday() == 2
    is_fri = now_ist.weekday() == 4
    if base_sym == "NATURALGAS":
        from src.engine.time_guards import get_eia_schedule
        eia_sched = get_eia_schedule(now_ist)
        if eia_sched["is_today"]:
            event_risk_today = f"EIA {eia_sched['release_day_name'][:3]} {eia_sched['release_hour']:02d}:{eia_sched['release_minute']:02d} IST"
    elif base_sym == "CRUDEOIL" and is_wed:
        event_risk_today = "OPEC+ Wed ~16:00 IST"
    elif is_fri:
        event_risk_today = "US CPI/NFP Fri 20:30 IST"

    # IV regime (if available in scan_context)
    atm_iv = 0.0
    option_rows = ctx.get("option_rows") or []
    for row in option_rows:
        iv = float(row.get("iv") or 0)
        if iv > 0 and abs(float(row.get("strike") or 0) - float(ctx.get("atm_strike") or 0)) < 0.01:
            atm_iv = iv
            break

    ce_oi_chg = int(ctx.get("ce_oi_change") or 0)
    pe_oi_chg = int(ctx.get("pe_oi_change") or 0)
    if pe_oi_chg > 0 and ce_oi_chg < 0:
        oi_flow_gt = "BULLISH (PE buildup / put writing + CE unwinding / call short-covering)"
    elif ce_oi_chg > 0 and pe_oi_chg < 0:
        oi_flow_gt = "BEARISH (CE buildup / call writing + PE unwinding / put exit)"
    elif ce_oi_chg > 0 and pe_oi_chg > 0:
        oi_flow_gt = "NEUTRAL (Both CE & PE building; rangebound / standoff)"
    elif ce_oi_chg < 0 and pe_oi_chg < 0:
        oi_flow_gt = "NEUTRAL (Both CE & PE unwinding; squaring off)"
    else:
        oi_flow_gt = "MIXED"

    prompt = f"""Options trader — structured trade plan.

{symbol} | {datetime.now(_IST).strftime("%a %H:%M IST")} | Price: {ctx.get("underlying")} | ATM: {ctx.get("atm_strike")} | DTE: {dte}

DATA:
• Verdict: {intel.get("verdict_label")} @ {intel.get("confidence", 0)}% | {intel.get("trend", "N/A")}
• Levels: S={ctx.get("support")} R={ctx.get("resistance")} Pain={ctx.get("max_pain")} PCR={ctx.get("pcr")}
• OI Δ: CE {ce_oi_chg:+,} | PE {pe_oi_chg:+,} → Flow: {oi_flow_gt}
• Price Δ: {format_price_delta_summary(ctx)}
• Chart: {_format_chart_data(ctx.get("chart_indicators"))}
• Premiums (ATM ± 3, use exact LTP):
{_format_option_premiums(ctx.get("option_rows"), ctx.get("atm_strike"))}
• Alerts: {_summarize_alerts(alerts or [])}
• Risk: {", ".join(risk_flags) or "None"}

OPTIONS WRITER GROUND TRUTH (MANDATORY — NEVER INVERT):
• PE Buildup (Positive PE OI change) = PUT WRITING / PUT SELLING by institutions establishing support floor → BULLISH. NEVER interpret PE buildup as bearish short positioning!
• CE Unwinding (Negative CE OI change) = CALL SHORT-COVERING / call writers exiting upside risk → BULLISH.
• CE Buildup (Positive CE OI change) = CALL WRITING / CALL SELLING establishing overhead resistance ceiling → BEARISH.
• PE Unwinding (Negative PE OI change) = PUT UNWINDING / support crumbling → BEARISH.
• PCR = Total PE OI / Total CE OI. Rising PCR (e.g. 0.80 → 1.10) reflects heavier Put writing than Call writing → BULLISH accumulation. Lowering PCR (e.g. 1.20 → 0.60) reflects Put unwinding or heavy Call writing → BEARISH.
• TIMELINE & PCR DIRECTION: Scans in OI HISTORY are strictly CHRONOLOGICAL (oldest at top, CURRENT/LATEST at bottom). Evaluate trends top-down (oldest → newest). The bottom scan is the active market reality. If current PCR is higher than earlier scans, PCR is RISING; never claim PCR is falling when the latest scan is higher.
• In your thesis, ALWAYS adhere to these mathematical facts.

INDIA REGIME CONTEXT:
• India VIX: {ctx.get("india_vix", "N/A")} (regime: LOW<12 | NORMAL 12-18 | ELEVATED 18-25 | FEAR>25)
• {symbol} lot size: {lot_size} units/lot | Margin per lot ≈ ₹{margin_per_lot:,.0f}
• Session micro: {session_phase}
• Event risk today: {event_risk_today}
• ATM IV: {atm_iv:.1f}%

PRICE DISCOVERY & MARKET TIMING RULES (MANDATORY):
• F&O Pre-Open Session (09:00–09:15 IST): Call auction for eligible index & single-stock futures.
  - 09:00–09:08 IST: Order entry, modification, cancellation (random close ~09:07–09:08).
  - 09:08–09:12 IST: Order matching & equilibrium opening price determination.
  - 09:12–09:15 IST: Buffer period before 09:15 continuous market open.
• Closing & CAS Session (15:15–15:40 IST):
  - 15:15 IST: Continuous regular trading for F&O-eligible stocks in the cash market ends (instead of 3:30 PM).
  - 15:15–15:20 IST: Transition period — orders frozen, reference prices published, out-of-bound pending orders canceled.
  - 15:20–15:25 IST: Order Entry Session 1 — both market and limit orders permitted.
  - 15:25–15:30 IST: Order Entry Session 2 — only limit orders allowed, closing randomly between 15:28 and 15:30.
  - 15:30–15:35 IST: Order matching occurs at single equilibrium price (official cash closing price declared).
  - 15:40 IST: Derivative F&O contracts continue trading until 15:40 IST (+10 min past old 15:30 close to hedge or adjust positions).
• Non-F&O Stocks: Unaffected by CAS; continuous normal trading continues until 15:30 IST.



{macro_or_constituent_guidance}

OI HISTORY:
{_format_historical_oi(symbol)}
"""

    if is_nse_bse:
        cs = ctx.get("contributor_sentiment")
        if not cs:
            try:
                from src.engine.index_contributors import calculate_contributor_sentiment
                cs = calculate_contributor_sentiment(symbol)
            except Exception:
                cs = None
        if cs:
            from src.engine.index_contributors import format_contributor_sentiment_text
            prompt += f"\n{format_contributor_sentiment_text(cs)}\n"
    else:
        if "index_weights_sentiment" in ctx and ctx["index_weights_sentiment"]:
            ws = ctx["index_weights_sentiment"]
            prompt += (
                f"\nINDEX HEAVYWEIGHTS WEIGHTAGE SENTIMENT:\n"
                f"• Weighted Momentum Score: {ws.get('weighted_momentum'):.3f}%\n"
                f"• Momentum Direction: {ws.get('direction')}\n"
                f"• Last weights refresh: {ws.get('last_refresh')}\n"
                f"• Top Constituents Weight & Performance:\n"
            )
            for c in ws.get("constituents", [])[:5]:
                prompt += f"  - {c['symbol']}: Weight {c['weight_pct']:.2f}% | Change: {c['change_pct']:.2f}%\n"

    if news_data and news_data.get("items"):
        prompt += f"NEWS: {_format_news(news_data)}\n"
    prompt += f"MACRO: {_format_macro_context(symbol)}\n"

    if open_trade:
        prompt += f"OPEN POSITION: {_format_open_trade(open_trade)}\n"

    if trade_decision:
        prompt += f"ENGINE RESULT: {trade_decision.get('status')} — {trade_decision.get('reason', '')}\n"

    # Derive engine direction string for the prompt
    from src.engine.verdict_sets import is_bearish as _is_bear
    from src.engine.verdict_sets import is_bullish as _is_bull

    _vl = intel.get("verdict_label", "")
    _bias_str = (
        "BULLISH" if _is_bull(_vl) else ("BEARISH" if _is_bear(_vl) else "NO_TRADE")
    )
    _bias_rationale = intel.get("verdict_desc") or intel.get("trend") or ""

    if _bias_str == "BEARISH":
        _direction_rule = (
            "• MANDATORY DIRECTION CONSTRAINT: Engine is BEARISH. Allowed action: 'GO_SHORT' or 'NO_TRADE'. "
            "Outputting 'GO_LONG' is STRICTLY FORBIDDEN and will be rejected."
        )
    elif _bias_str == "BULLISH":
        _direction_rule = (
            "• MANDATORY DIRECTION CONSTRAINT: Engine is BULLISH. Allowed action: 'GO_LONG' or 'NO_TRADE'. "
            "Outputting 'GO_SHORT' is STRICTLY FORBIDDEN and will be rejected."
        )
    else:
        _direction_rule = (
            "• MANDATORY DIRECTION CONSTRAINT: Engine has no directional bias. Action MUST be 'NO_TRADE'."
        )

    # Unwrap chart_indicators: may be {"NATURALGAS": {"1h": ..., "3h": ...}} or {"1h": ..., "3h": ...}
    _chart_raw = ctx.get("chart_indicators") or {}
    if isinstance(_chart_raw, dict):
        _tf_keys = {"1h", "3h", "4h", "1d", "15m", "30m", "5m"}
        if not any(k in _chart_raw for k in _tf_keys):
            # Symbol-keyed wrapper — unwrap to timeframe dict
            _chart_raw = next(iter(_chart_raw.values()), {}) if _chart_raw else {}
    _c1 = str((_chart_raw.get("1h") or {}).get("sentiment", "NEUTRAL")).upper()
    _c3 = str((_chart_raw.get("3h") or {}).get("sentiment", "NEUTRAL")).upper()

    prompt += f"""
ENGINE: {_bias_str} | {_vl} | {_bias_rationale}
{_direction_rule}

ANALYSIS (ordered):
1. OI pattern from Δ above — fresh positioning or unwinding?
2. Price confirms/contradicts OI? Near S/R/Pain?
3. Persistent across OI HISTORY, or one-scan noise?
4. Entry timing: 3H ({_c3}) reversal (downtrend+green close > prev_close / uptrend+red close < prev_close) or 2x OI continuation breakout (ignore 1H {_c1} for entries)
5. Macro catalyst? (EIA/RBI/OPEC/expiry)
6. Confidence: count [OI, price, news] agreement
   3/3→80-95 | 2/3→60-75 | 1/3→35-55 | 0/3→NO_TRADE
7. Engine Alignment: The quantitative OI engine decides direction ({_bias_str} with {intel.get('confidence', 0)}% confidence). Your role is execution detail (levels, target, stop loss). Never oppose the ENGINE direction. However, NO_TRADE is always acceptable; a missed trade costs nothing if strike liquidity, spread, or risk-reward is unfavorable.

TRADE DISCIPLINE:
{get_reality_check_guardrails()}
• Anchor targets to DATA levels: long/bullish → resistance/max-pain above, short/bearish → support/max-pain below. Never project a target past the nearest opposing level without stating why in thesis.
• SL at the nearest DATA level that invalidates the setup — not an arbitrary %.
• Compute risk_reward from YOUR OWN levels: For BUY options / long trades: (target_1 − entry) / (entry − stop_loss). For SELL options: (entry − target_1) / (stop_loss − entry). Below 1:1.2 → adjust targets or stops to align with market structure.
• NO_TRADE is always acceptable; a missed trade costs nothing. Choose NO_TRADE if evidence is contradictory, chosen strike lacks liquidity, risk-reward is unfavorable, or option chain data is corrupt.
• NAKED SHORT BAN into events: DTE≤2 AND event_day={event_risk_today} → defined-risk spread / IRON_CONDOR or NO_TRADE. No naked short strangle/straddle.
• Lot check: max_risk_per_lot = abs(entry − stop_loss) × {lot_size}. Max single-trade loss ≤ 1.5% of portfolio.

OUTPUT (JSON per schema; every number MUST appear in DATA or be arithmetic on DATA — never invent):
• action: Allowed values are {"GO_SHORT", "NO_TRADE"} (if ENGINE is BEARISH) or {"GO_LONG", "NO_TRADE"} (if ENGINE is BULLISH). NEVER oppose the ENGINE direction.
• instrument: "{symbol} <strike> CE/PE/FUT <expiry>" — strike must exist in Premiums
• stop_loss: Option premium stop-loss level (for options, e.g. 45.0) or spot level (for FUT) — NEVER output underlying index spot (e.g. 24500) for option contracts
• target_1, target_2: Option premium target levels (for options, e.g. 90.0) or spot level (for FUT) — NEVER output underlying index spot for option contracts
• entry_premium_range: exact LTP from Premiums (e.g. "4.5-5.5") — never estimate
• reasoning_chain: 4-step pre-verdict audit (1. OI Flow vs writer rules | 2. S/R and Max Pain | 3. DTE & Catalysts | 4. Invalidation)
• structural_invalidation_spot: Exact underlying spot price level where thesis is invalidated (numerical float, e.g. 23450.0)
• NO_TRADE: signal_chain = why no edge, entry_trigger = what would change the view
• thesis: WHY the edge exists (flow/S-R/catalyst confluence), NOT a verdict restatement"""

    if base_sym == "NATURALGAS":
        prompt += """

SCHEDULED BOT FEED FORMAT (Gemini Spark JSON Drive):
After your JSON verdict, append a single raw JSON block wrapped in `[GEMINI_SPARK_JSON]` ... `[/GEMINI_SPARK_JSON]` representing the active setups.
Example:
[GEMINI_SPARK_JSON]
{
  "timestamp": "2026-10-01 20:25:00",
  "market_state": "OPEN",
  "symbol": "NATURALGAS 27-OCT-2026",
  "setups": [
    {
      "id": "NG_BUY_SMA50",
      "type": "BUY",
      "entry_zone": {
        "recommended": 287.50
      },
      "stop_loss": 289.00,
      "targets": [
        {"price": 291.20},
        {"price": 293.90}
      ]
    }
  ]
}
[/GEMINI_SPARK_JSON]
"""

    return prompt


def _build_exit_prompt(
    symbol: str,
    open_trade: dict,
    scan_context: dict,
    news_data: dict | None = None,
) -> str:
    """Build a focused prompt for exit/management advice on an open trade."""
    ctx = scan_context or {}

    side = str(open_trade.get("side") or "BUY").upper()
    opt = str(open_trade.get("option_type") or "").upper()
    strike = open_trade.get("strike")
    strike_str = f"{strike}" if strike else ""

    if side == "BUY":
        if opt == "CE":
            pos_direction = "LONG UNDERLYING (Bullish)"
            behavior = "CE premium ↑ as underlying ↑, ↓ as underlying ↓"
        elif opt == "PE":
            pos_direction = "SHORT UNDERLYING (Bearish)"
            behavior = "PE premium ↑ as underlying ↓, ↓ as underlying ↑"
        else:
            pos_direction = "LONG UNDERLYING"
            behavior = "FUT moves 1:1 with underlying"
    else:
        if opt == "CE":
            pos_direction = "SHORT UNDERLYING (Bearish)"
            behavior = "CE premium ↓ as underlying ↓ (profit), ↑ as underlying ↑ (loss)"
        elif opt == "PE":
            pos_direction = "LONG UNDERLYING (Bullish)"
            behavior = "PE premium ↓ as underlying ↑ (profit), ↓ as underlying ↓ (loss)"
        else:
            pos_direction = "SHORT UNDERLYING"
            behavior = "FUT moves 1:1 (inverse P&L)"

    try:
        from datetime import datetime as _dt, timezone as _tz
        opened_at_str = str(open_trade.get("opened_at") or "")
        if opened_at_str:
            opened_dt = _dt.fromisoformat(opened_at_str.replace("Z", "+00:00"))
            age_min = int((_dt.now(_tz.utc) - (opened_dt if opened_dt.tzinfo else opened_dt.replace(tzinfo=_tz.utc))).total_seconds() / 60)
            age_str = f"({abs(age_min)} min ago)"
        else:
            age_str = ""
    except Exception:
        age_str = ""

    expiry = open_trade.get("expiry") or ""
    if opt == "FUT":
        futures_expiry = ctx.get("futures_expiry")
        if not futures_expiry:
            try:
                from config.symbol_classes import get_futures_expiry
                futures_expiry = get_futures_expiry(symbol)
            except Exception:
                pass
        if futures_expiry:
            expiry = futures_expiry
    if not expiry:
        expiry = ctx.get("expiry") or ""
    
    dte = ctx.get("days_to_expiry")
    if dte is None and expiry:
        try:
            from datetime import datetime as _dt
            exp_date = _dt.strptime(str(expiry).split(" ")[0], "%Y-%m-%d").date()
            dte = (exp_date - _dt.now(_IST).date()).days
        except Exception:
            pass

    if dte == 0:
        is_mcx = any(m in symbol.upper() for m in ["NATURALGAS","CRUDEOIL","GOLD","SILVER"])
        expiry_hour = 23 if is_mcx else 15
        now_ist = datetime.now(_IST)
        diff = (now_ist.replace(hour=expiry_hour, minute=30, second=0, microsecond=0) - now_ist).total_seconds()
        time_left_str = f"EXPIRY TODAY: {int(diff/60)} min remaining" if diff > 0 else "EXPIRY TODAY: expiring now"
    elif dte and dte > 0:
        time_left_str = f"{dte} days to expiry"
    else:
        time_left_str = "Expired"

    ep = open_trade.get("entry_premium", "—")
    sl_p = open_trade.get("sl_premium", "—")
    tgt_p = open_trade.get("target_premium", "—")
    eu = open_trade.get("entry_underlying", "—")
    sl_u = f"{open_trade.get('sl_underlying')}" if open_trade.get("sl_underlying") is not None else "—"
    tgt_u = f"{open_trade.get('target_underlying')}" if open_trade.get("target_underlying") is not None else "—"

    # Liquidity/spread awareness - check bid/ask for the strike
    option_rows = ctx.get("option_rows") or []
    current_bid = 0.0
    current_ask = 0.0
    current_oi = 0
    current_iv = 0.0
    for row in option_rows:
        if (abs(float(row.get("strike", 0)) - float(strike or 0)) < 0.01
                and row.get("option_type") == opt):
            current_bid = float(row.get("bid") or 0)
            current_ask = float(row.get("ask") or 0)
            current_oi = int(row.get("oi") or 0)
            current_iv = float(row.get("iv") or 0)
            break

    # Estimate spread if bid/ask not available - use last traded price
    ltp = float(open_trade.get("current_premium") or 0)
    spread_pct = 0.0
    if current_bid > 0 and current_ask > 0 and ltp > 0:
        spread_pct = ((current_ask - current_bid) / ltp) * 100

    # IV crush detection - compare current IV to 7-day avg (placeholder)
    iv_7d_avg = ctx.get("iv_7d_avg", 0.0)
    iv_regime = "normal"
    if iv_7d_avg > 0 and current_iv > 0:
        if current_iv < iv_7d_avg * 0.7:
            iv_regime = "crushing"
        elif current_iv > iv_7d_avg * 1.3:
            iv_regime = "elevated"

    # Next catalyst timing
    base_sym = symbol.upper().split()[0] if symbol else ""
    next_catalyst = "None"
    hours_to_event = 999
    now_ist = datetime.now(_IST)
    if base_sym == "NATURALGAS":
        from src.engine.time_guards import get_eia_schedule
        eia_sched = get_eia_schedule(now_ist)
        h_diff = eia_sched["hours_until"]
        if 0 <= h_diff <= 36:
            hours_to_event = h_diff
            next_catalyst = f"EIA Storage {eia_sched['release_day_name'][:3]} {hours_to_event:.1f}h"
        elif eia_sched["is_today"] and h_diff < 0:
            next_catalyst = "EIA Storage released today (passed)"
    elif base_sym == "CRUDEOIL" and now_ist.weekday() == 2:
        h_diff = 16 - now_ist.hour - now_ist.minute/60
        if h_diff >= 0:
            hours_to_event = h_diff
            next_catalyst = f"OPEC+ {hours_to_event:.1f}h"
        else:
            next_catalyst = "OPEC+ released today (passed)"
    elif now_ist.weekday() == 4:
        h_diff = 20.5 - now_ist.hour - now_ist.minute/60
        if h_diff >= 0:
            hours_to_event = h_diff
            next_catalyst = f"US CPI/NFP {hours_to_event:.1f}h"
        else:
            next_catalyst = "US CPI/NFP released today (passed)"

    # Time-of-day exit filter
    hour = now_ist.hour + now_ist.minute / 60
    is_mcx = any(m in symbol.upper() for m in ["NATURALGAS","CRUDEOIL","GOLD","SILVER"])
    # NSE F&O close at 15:40 IST (previously 15:30); equity still 15:30
    is_fo = symbol.upper() in ("NIFTY","BANKNIFTY","SENSEX","FINNIFTY","NATURALGAS","CRUDEOIL")
    if is_fo and not is_mcx:
        nse_close_window = 15.0 <= hour <= 15.65  # 15:00-15:40 IST
    else:
        nse_close_window = 15.0 <= hour <= 15.5  # 15:00-15:30 IST (equity/old behavior)
    # MCX close window: 23:00 to 23:30 (summer) / 23:55 (winter DST)
    mcx_close_window = 23.0 <= hour <= 23.95
    in_close_window = mcx_close_window if is_mcx else nse_close_window

    ce_chg = int(ctx.get("ce_oi_change") or 0)
    pe_chg = int(ctx.get("pe_oi_change") or 0)
    if pe_chg > 0 and ce_chg < 0:
        oi_flow_gt = "BULLISH (PE put writing support + CE call unwinding)"
    elif pe_chg > 0 and pe_chg > ce_chg:
        oi_flow_gt = f"BULLISH (PE writing +{pe_chg:,} outpaces CE writing +{ce_chg:,})"
    elif ce_chg > 0 and pe_chg < 0:
        oi_flow_gt = "BEARISH (CE call writing resistance + PE put unwinding)"
    elif ce_chg > 0 and ce_chg > pe_chg:
        oi_flow_gt = f"BEARISH (CE writing +{ce_chg:,} outpaces PE writing +{pe_chg:,})"
    elif ce_chg < 0 and pe_chg < 0:
        oi_flow_gt = "NEUTRAL (Two-sided unwinding / squaring)"
    else:
        oi_flow_gt = "MIXED"
    is_nse_bse = base_sym in ("NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY", "MIDCPNIFTY")
    if is_nse_bse:
        cs = ctx.get("contributor_sentiment")
        if not cs:
            try:
                from src.engine.index_contributors import calculate_contributor_sentiment
                cs = calculate_contributor_sentiment(symbol)
            except Exception:
                cs = None
        if cs:
            from src.engine.index_contributors import format_contributor_sentiment_text
            news_or_breadth = format_contributor_sentiment_text(cs)
        else:
            news_or_breadth = "INDEX CONSTITUENT SENTIMENT: Data unavailable."
        if news_data and news_data.get("items"):
            news_or_breadth = f"{news_or_breadth}\nNEWS: {_format_news(news_data)}"
    elif news_data and news_data.get("items"):
        news_or_breadth = f"NEWS: {_format_news(news_data)}"
    else:
        news_or_breadth = "NEWS: No commodity news data available."

    return f"""Trade exit decision for EXISTING position.

TIME: {datetime.now(_IST).strftime("%a %H:%M IST")}

POSITION:
  {pos_direction} | {opt} {strike_str} | {behavior}
  Entry: Und {eu} | SL Und {sl_u} | Target Und {tgt_u}
  Prem: Entry ₹{ep} | SL ₹{sl_p} | Target ₹{tgt_p}
  Opened: {str(open_trade.get("opened_at", ""))[:16]} {age_str}
  Expiry: {expiry} | {time_left_str}

MARKET:
  Und {ctx.get("underlying")} | {format_price_delta_summary(ctx)}
  PCR {ctx.get("pcr")} | S/R {ctx.get("support")}/{ctx.get("resistance")}
  OI Δ: CE {ce_chg:+,} | PE {pe_chg:+,} → Flow: {oi_flow_gt}
  (Ground Truth: PE buildup = Bullish Support; CE buildup = Bearish Resistance)
  Chart: {_format_chart_data(ctx.get("chart_indicators"))}
{news_or_breadth}

EVENT WINDOW RISK:
• {symbol} next catalyst: {next_catalyst} in {hours_to_event:.1f}h
• IV status: {current_iv:.1f}% vs {iv_7d_avg:.1f}% 7d avg ({iv_regime})
• Post-event behavior: IV typically {'collapses 20-40%' if hours_to_event <= 24 else 'stable'}
• If holding into event with profit already locked: prefer CLOSE_EARLY over HOLD to avoid gamma/IV whipsaw.

LIQUIDITY CHECK:
• Current bid/ask: ₹{current_bid:.1f} / ₹{current_ask:.1f} | Spread: {spread_pct:.1f}% | OI: {current_oi:,}
• If Bid/Ask spread > 15% of LTP or OI<100, assume exit at BID (not mid).
• Do not propose TRAIL_SL if new SL premium is closer than Bid.

TIME-OF-DAY & PRICE DISCOVERY RULES:
• 15:15 IST: Continuous regular trading for F&O-eligible stocks in cash market ends (CAS runs 15:15–15:35).
• 15:40 IST: Derivative F&O contracts trade until 15:40 IST (use 15:30–15:40 window for hedging/adjustments).
• Non-F&O stocks trade continuously until 15:30 IST.
• {'NSE expiry window 15:00-15:40 IST: only CLOSE_EARLY allowed.' if (dte == 0 and nse_close_window) else 'MCX expiry window 23:00-23:55 IST: only CLOSE_EARLY allowed.' if (dte == 0 and mcx_close_window) else 'Outside close window (or non-expiry day): all actions permitted.'}


DISCIPLINE & CAPITAL PRESERVATION (agency-reality-checker):
- Protect open gains: If position reached >50% of target and underlying momentum stalls at S/R, TRAIL_SL immediately.
- Never hold and hope: If data invalidates the initial premise, select CLOSE_EARLY without waiting for full SL hit.

ACTIONS for {pos_direction.split()[0]} position:
• HOLD: Thesis intact, favorable/consolidating
• TRAIL_SL: Profitable — raise SL (new_sl_premium)
• CLOSE_EARLY: Thesis broken — exit now (reason + premium)
• EXTEND_TARGET: Strong momentum — raise target (new_target_premium)

EXPIRY RULES (CRITICAL):
- <60 min to expiry → CLOSE_EARLY (avoid settlement penalties)
- State remaining minutes in reasoning

URGENCY: HIGH only for sharp adverse move, SL breach, or <30 min to expiry.
"""


# ── Gemini API calls ─────────────────────────────────────────────────────

import time
import threading

# LLM enrichment runs inside pipeline_io_executor (BoundedExecutor, max_workers=16),
# so multiple symbols' _call_llm_api invocations execute concurrently in different
# threads. The cooldown dict below is mutated from many threads; single-key writes
# are atomic under CPython's GIL, but the read-modify-write "consecutive read timeout"
# counter MUST NOT be shared across calls. We therefore keep that counter in
# thread-local storage so one symbol's timeouts cannot prematurely cool down a group
# for every other concurrently-running symbol.
_cooldown_lock = threading.Lock()
_per_thread_state = threading.local()


def _reset_thread_read_timeouts() -> None:
    """Reset this thread's per-call read-timeout tally (call at _call_llm_api entry)."""
    _per_thread_state.read_timeouts = {}


_VERDICT_CACHE = {}
_EXIT_CACHE = {}
_MULTILEG_VERDICT_CACHE: dict[str, dict[str, Any]] = {}
_API_QUOTA_EXHAUSTED_UNTIL = 0.0
_CONSECUTIVE_FAILURES = 0
_CIRCUIT_BREAKER_THRESHOLD = 6
_CIRCUIT_BREAKER_COOLDOWN = 120.0  # 2 minutes
_CIRCUIT_OPEN_UNTIL = 0.0
_PROVIDER_COOLDOWN_UNTIL: dict[str, float] = {}
_FREE_MODEL_SYMBOL_PACING_LOCK = threading.Lock()
_LAST_FREE_PROMPT_CALL_TIME: float = 0.0
_LAST_FREE_PROMPT_SYMBOL: str | None = None
_OMNIROUTER_LAST_PROBE_TIME: float = 0.0
_OMNIROUTER_IS_ALIVE: bool = True


def _is_omnirouter_online(base_url: str) -> bool:
    """Probes localhost OmniRouter socket with a 60s cache. Prevents connection refused exceptions when not running."""
    global _OMNIROUTER_LAST_PROBE_TIME, _OMNIROUTER_IS_ALIVE
    now = time.time()
    if (now - _OMNIROUTER_LAST_PROBE_TIME) < 60.0:
        return _OMNIROUTER_IS_ALIVE

    _OMNIROUTER_LAST_PROBE_TIME = now
    try:
        from urllib.parse import urlparse
        import socket
        parsed = urlparse(base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (20128 if "20128" in base_url else 80)
        if host in ("localhost", "127.0.0.1", "::1"):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.2)
                _OMNIROUTER_IS_ALIVE = (sock.connect_ex((host, port)) == 0)
        else:
            _OMNIROUTER_IS_ALIVE = True
    except Exception:
        _OMNIROUTER_IS_ALIVE = False
    return _OMNIROUTER_IS_ALIVE


def _provider_cooldown_key(provider: dict) -> str:
    return f"{provider.get('env_key')}:{provider.get('model', '')}"


# ── Host-level circuit breaker ───────────────────────────────────────────
# A hung endpoint (accepts the TCP connection but never answers) read-times-out
# on EVERY model behind it. Per-model and per-group cooldowns cannot contain
# that: the pipeline walks each model in turn, burns a full read timeout on
# each, and exhausts the call deadline before reaching any healthy provider on
# a different host. Health is a property of the HOST, so track it there.
#
# Unlike the per-thread read-timeout tally (rate-limit quotas are per-symbol,
# so one symbol's 429 must not cool the group for others), host health is
# global: a dead host is dead for every symbol and every thread.
_HOST_FAILURE_COUNTS: dict[str, int] = {}
_HOST_COOLDOWN_UNTIL: dict[str, float] = {}
_HOST_FAILURE_THRESHOLD = 2
_HOST_COOLDOWN_SECONDS = 180.0


def _provider_host(provider: dict) -> str:
    """Netloc of a provider's endpoint, or '' for SDK providers with no URL."""
    url = provider.get("url") or ""
    if not url:
        return ""
    try:
        from urllib.parse import urlparse

        return (urlparse(url).netloc or "").lower()
    except Exception:
        return ""


def _host_cooldown_remaining(provider: dict, now: float | None = None) -> float:
    """Seconds left on this provider's host cooldown (0.0 if healthy)."""
    host = _provider_host(provider)
    if not host:
        return 0.0
    now = time.time() if now is None else now
    with _cooldown_lock:
        return max(0.0, _HOST_COOLDOWN_UNTIL.get(host, 0.0) - now)


def _record_host_timeout(provider: dict, now: float) -> bool:
    """Count a read timeout against the provider's host; trip the breaker at threshold.

    Returns True if this call tripped the breaker.
    """
    host = _provider_host(provider)
    if not host:
        return False
    with _cooldown_lock:
        count = _HOST_FAILURE_COUNTS.get(host, 0) + 1
        _HOST_FAILURE_COUNTS[host] = count
        tripped = count >= _HOST_FAILURE_THRESHOLD
        if tripped:
            _HOST_COOLDOWN_UNTIL[host] = now + _HOST_COOLDOWN_SECONDS
            _HOST_FAILURE_COUNTS[host] = 0
    return tripped


def _record_host_success(provider: dict) -> None:
    """A response proves the host is alive — clear any accumulated failure state."""
    host = _provider_host(provider)
    if not host:
        return
    with _cooldown_lock:
        _HOST_FAILURE_COUNTS.pop(host, None)
        _HOST_COOLDOWN_UNTIL.pop(host, None)


def _parse_retry_after_seconds(text: str) -> float | None:
    if not text:
        return None
    m = re.search(r"try again in (\d+)m([\d.]+)s", text, re.I)
    if m:
        return int(m.group(1)) * 60.0 + float(m.group(2))
    m = re.search(r"try again in ([\d.]+)s", text, re.I)
    if m:
        return float(m.group(1))
    return None


def _register_provider_failure(
    provider: dict, status_code: int, body: str, now: float | None = None
) -> None:
    if now is None:
        now = time.time()
    # Rebind log to a symbol-tagged adapter (symbol set by the calling _call_llm_api via
    # thread-local state). Tests that call this directly get a "?" placeholder.
    sym = getattr(_per_thread_state, "symbol", "?")
    log = _SymbolLogAdapter(_MODULE_LOG, {"symbol": sym})
    key = _provider_cooldown_key(provider)
    env_key = provider.get("env_key")
    body_l = (body or "").lower()
    group_name = provider.get("model_group")

    if status_code == 402:
        with _cooldown_lock:
            _PROVIDER_COOLDOWN_UNTIL[key] = now + 86400.0
            if env_key:
                _PROVIDER_COOLDOWN_UNTIL[env_key] = now + 86400.0
        log.info("[llm] %s credit exhausted — 24h cooldown", provider.get("name"))
        return

    if status_code == 429:
        # For Antigravity Direct models, Google API 429 bodies don't include
        # "try again in Xs" so _parse_retry_after_seconds returns None.
        # Use a short 30s default instead of 300s — upstream resets quickly.
        is_antigravity = provider.get("use_antigravity_direct", False)
        default_retry = 30.0 if is_antigravity else 300.0
        retry = _parse_retry_after_seconds(body) or default_retry
        if "tokens per day" in body_l or "tpd" in body_l:
            retry = max(retry, 3600.0)
        with _cooldown_lock:
            _PROVIDER_COOLDOWN_UNTIL[key] = now + retry
            # Don't propagate key-wide cooldown for multi-model providers where
            # 429s are per-model quotas (e.g. OpenCode, Groq, OpenRouter, AnyAPI, Antigravity)
            _PER_MODEL_PROVIDERS = (
                "ANTIGRAVITY_REFRESH_TOKEN",
                "OPENCODE_API_KEY",
                "GROQ_API_KEY",
                "OPENROUTER_API_KEY",
                "ANY_API_KEY",
                "NVIDIA_API_KEY",
            )
            if env_key and env_key not in _PER_MODEL_PROVIDERS:
                _PROVIDER_COOLDOWN_UNTIL[env_key] = now + retry
        log.info("[llm] %s rate-limited — cooldown %.0fs", provider.get("name"), retry)
        return

    if status_code in (413, 502, 503, 504):
        # Transient upstream overload, gateway error, or TPM limit — 60s cooldown for specific model
        with _cooldown_lock:
            _PROVIDER_COOLDOWN_UNTIL[key] = now + 60.0
            if group_name and "opencode" in group_name:
                _PROVIDER_COOLDOWN_UNTIL[group_name] = now + 90.0
        if group_name and "opencode" in group_name:
            log.warning("[llm] Group '%s' returned %d unavailable — cooling down group for 90s to preserve pipeline budget", group_name, status_code)
        log.info("[llm] %s transient error / TPM limit (status=%d) — 60s cooldown", provider.get("name"), status_code)
        return

    if status_code == 400:
        # Upstream rejection / bad request — 60s cooldown for specific provider only
        with _cooldown_lock:
            _PROVIDER_COOLDOWN_UNTIL[key] = now + 60.0
        log.info("[llm] %s returned 400 upstream rejection — 60s cooldown", provider.get("name"))
        return

    is_parse_error = any(
        err in body_l
        for err in (
            "json extract failed",
            "unexpected array",
            "validation error",
            "empty_content",
            "null/whitespace content",
            "html response",
            "json decode error",
        )
    )
    if is_parse_error:
        # Format/parse error: 60s cooldown for specific provider instead of 10m
        with _cooldown_lock:
            _PROVIDER_COOLDOWN_UNTIL[key] = now + 60.0
        log.info("[llm] %s output format/parse failure — 60s cooldown", provider.get("name"))
        return

    # Check for read timeout vs generic 500/connection error
    is_read_timeout = any(
        e in body_l
        for e in ("read timed out", "read timeout", "readtimeout")
    )
    if is_read_timeout:
        # Read timeout: 20s cooldown for this provider
        with _cooldown_lock:
            _PROVIDER_COOLDOWN_UNTIL[key] = now + 20.0

        # Host breaker first — a hung endpoint times out on every model behind
        # it, so containment has to happen at the host, not the group. Without
        # this the pipeline burns its whole deadline walking dead models on one
        # host and never reaches healthy providers elsewhere.
        if _record_host_timeout(provider, now):
            log.warning(
                "[llm] Host '%s' unresponsive (%d read timeouts) — cooling down host for %.0fs; "
                "all providers on it are skipped until it recovers",
                _provider_host(provider),
                _HOST_FAILURE_THRESHOLD,
                _HOST_COOLDOWN_SECONDS,
            )

        if group_name:
            if "opencode" in group_name or "nvidia" in group_name:
                with _cooldown_lock:
                    _PROVIDER_COOLDOWN_UNTIL[group_name] = now + 30.0
                log.warning("[llm] Read timeout in group '%s' — cooling down group for 30s to preserve pipeline deadline budget for fallbacks", group_name)
            elif group_name == "omnirouter-primary":
                # Do not cooldown entire group on a single model failure — allow progression to next combo
                pass
            else:
                # Per-thread tally: concurrent symbol enrichments must not share this count.
                # setdefault (not getattr-with-default) so the tally actually persists on
                # the thread — a bare default dict was discarded on every call and the
                # count never reached the threshold.
                rt = _per_thread_state.__dict__.setdefault("read_timeouts", {})
                rt[group_name] = rt.get(group_name, 0) + 1
                cnt = rt[group_name]
                if cnt >= 2:
                    with _cooldown_lock:
                        _PROVIDER_COOLDOWN_UNTIL[group_name] = now + 20.0
                    rt[group_name] = 0
                    log.warning("[llm] %d consecutive read timeouts in group '%s' — cooling down group for 20s to preserve pipeline deadline budget for fallbacks", cnt, group_name)
        log.info("[llm] Read timeout on %s — 20s cooldown", provider.get("name"))
        return

    # Generic server error (500) or connection error — 10m cooldown
    with _cooldown_lock:
        _PROVIDER_COOLDOWN_UNTIL[key] = now + 600.0

    # True host-level errors: host unreachable / connection refused / connect timeout
    is_host_error = any(
        e in body_l
        for e in (
            "connectionrefusederror",
            "connecttimedout",
            "connection reset",
            "host unreachable",
            "connection refused",
            "name or service not known",
            "html response",
            "<!doctype html>",
            "status=404",
        )
    )
    if is_host_error and group_name:
        with _cooldown_lock:
            _PROVIDER_COOLDOWN_UNTIL[group_name] = now + 120.0
        log.info("[llm] Host/Endpoint error on %s — cooling down group '%s' for 120s", provider.get("name"), group_name)

    log.info("[llm] %s failed (status=%d, err=%.50s) — 10m cooldown", provider.get("name"), status_code, body_l)


def _max_tokens_for_purpose(purpose: str) -> int:
    from config.settings import (
        LLM_MAX_TOKENS_EOD,
        LLM_MAX_TOKENS_FORMATTING,
        LLM_MAX_TOKENS_LIVE,
    )

    if purpose == "eod_review":
        return LLM_MAX_TOKENS_EOD
    if purpose == "formatting":
        return LLM_MAX_TOKENS_FORMATTING
    return LLM_MAX_TOKENS_LIVE


def _normalize_parsed_schema(parsed: dict, schema) -> dict:
    """Normalize parsed LLM dict to ensure required fields for the target schema exist."""
    if not isinstance(parsed, dict):
        return parsed

    schema_name = getattr(schema, "__name__", str(schema))

    if schema_name == "LLMTradeVerdict":
        act = str(parsed.get("action") or "").upper().strip()
        if act in ("HOLD", "EXIT", "CLOSE", "CLOSE_EARLY", "TRAIL_SL", "EXTEND_TARGET", "REDUCE") or act not in ("GO_LONG", "GO_SHORT", "NO_TRADE"):
            parsed["action"] = "NO_TRADE"

        parsed.setdefault("confidence", 50)
        parsed.setdefault("signal_chain", "OI: Neutral — No trade edge | Price: Rangebound | Chart: Aligned")
        parsed.setdefault("instrument", "NONE")
        parsed.setdefault("entry_trigger", "NONE")
        parsed.setdefault("entry_premium_range", "0-0")
        parsed.setdefault("stop_loss", "NONE")
        parsed.setdefault("target_1", "NONE")
        parsed.setdefault("target_2", "NONE")
        parsed.setdefault("risk_reward", "1:1")
        parsed.setdefault("thesis", str(parsed.get("reason") or "No trade edge identified; holding cash."))
        parsed.setdefault("invalidation", "NONE")
        parsed.setdefault("risk_rating", "LOW")
        parsed.setdefault("catalyst", "NONE")

    elif schema_name == "LLMExitAdvice":
        act = str(parsed.get("action") or "").upper().strip()
        if act in ("NO_TRADE", "GO_LONG", "GO_SHORT") or act not in ("HOLD", "TRAIL_SL", "CLOSE_EARLY", "EXTEND_TARGET"):
            parsed["action"] = "HOLD"

        parsed.setdefault("urgency", "LOW")
        parsed.setdefault("reason", str(parsed.get("thesis") or parsed.get("signal_chain") or "Holding active position"))

    elif schema_name == "LLMMultiLegVerdict":
        # Handle case variations from LLM output (e.g., Net_premium vs net_premium)
        field_mapping = {
            "Net_premium": "net_premium",
            "Net_delta": "net_delta",
            "Net_theta": "net_theta",
            "Net_vega": "net_vega",
            "Max_profit": "max_profit",
            "Max_loss": "max_loss",
            "Breakeven_upper": "breakeven_upper",
            "Breakeven_lower": "breakeven_lower",
            "Profit_target_pct": "profit_target_pct",
            "Stop_loss_pct": "stop_loss_pct",
            "Time_decay_exit_dte": "time_decay_exit_dte",
            "Per_leg_exit_triggers": "per_leg_exit_triggers",
            "Book_level_exit_triggers": "book_level_exit_triggers",
            "Entry_rationale": "entry_rationale",
            "Strategy_type": "strategy_type",
        }
        for llm_key, schema_key in field_mapping.items():
            if llm_key in parsed and schema_key not in parsed:
                parsed[schema_key] = parsed.pop(llm_key)

        # Ensure legs have correct field names
        if "legs" in parsed and isinstance(parsed["legs"], list):
            leg_field_mapping = {
                "Option_type": "option_type",
                "Strike": "strike",
                "Premium": "premium",
                "Delta": "delta",
                "Rationale": "rationale",
                "Side": "side",
            }
            for leg in parsed["legs"]:
                if isinstance(leg, dict):
                    for llm_key, schema_key in leg_field_mapping.items():
                        if llm_key in leg and schema_key not in leg:
                            leg[schema_key] = leg.pop(llm_key)

        # Set sensible defaults for missing required fields
        parsed.setdefault("confidence", 50)
        parsed.setdefault("net_premium", 0.0)
        parsed.setdefault("net_delta", 0.0)
        parsed.setdefault("net_theta", 0.0)
        parsed.setdefault("net_vega", 0.0)
        parsed.setdefault("max_profit", 0.0)
        parsed.setdefault("max_loss", 0.0)
        parsed.setdefault("breakeven_upper", 0.0)
        parsed.setdefault("breakeven_lower", 0.0)
        parsed.setdefault("entry_rationale", "No rationale provided")
        parsed.setdefault("thesis", "No thesis provided")
        parsed.setdefault("profit_target_pct", 0.5)
        parsed.setdefault("stop_loss_pct", 2.0)
        from config.multileg_strategies import DEFAULT_TIME_DECAY_EXIT_DTE
        parsed.setdefault("time_decay_exit_dte", DEFAULT_TIME_DECAY_EXIT_DTE)
        parsed.setdefault("per_leg_exit_triggers", "NONE")
        parsed.setdefault("book_level_exit_triggers", "NONE")
        parsed.setdefault("adjustment_plan", "NONE")

    elif schema_name == "LLMMultiLegExit":
        # Tolerate legacy prompt shape: {"decision":..., "adjustments":[...]}
        act = str(parsed.get("action") or parsed.get("decision") or "").upper().strip()
        adjs = parsed.get("adjustments")
        if not parsed.get("adjustment") and isinstance(adjs, list) and adjs:
            dicts = [a for a in adjs if isinstance(a, dict)]
            if dicts and "close_strike" in dicts[0]:
                parsed["adjustment"] = dicts[0]
            elif dicts:
                close = next((a for a in dicts if str(a.get("action", "")).upper() == "CLOSE"), {})
                add = next((a for a in dicts if str(a.get("action", "")).upper() in ("ADD", "OPEN", "SELL", "BUY")), {})
                if close and add:
                    parsed["adjustment"] = {
                        "close_strike": float(close.get("strike") or 0),
                        "close_option_type": str(close.get("option_type") or "").upper(),
                        "new_strike": float(add.get("strike") or 0),
                        "new_option_type": str(add.get("option_type") or "").upper(),
                        "new_side": str(add.get("side") or "SELL").upper(),
                        "rationale": str(add.get("reason") or close.get("reason") or ""),
                    }
        parsed.pop("adjustments", None)
        parsed.pop("decision", None)
        parsed["action"] = act if act in ("HOLD", "ADJUST", "CLOSE") else "HOLD"
        parsed.setdefault("urgency", "LOW")
        parsed.setdefault("reasoning", str(parsed.get("reason") or "Holding open book"))
        # An ADJUST verdict with no adjustment payload is unactionable — downgrade to HOLD.
        if parsed["action"] == "ADJUST" and not parsed.get("adjustment"):
            parsed["action"] = "HOLD"

    return parsed


def call_llm_api(
    symbol: str,
    prompt: str,
    response_schema=None,
    deadline: float | None = None,
    purpose: str | None = None,
    model_override: str | None = None,
) -> BaseModel | None:
    """Call LLM APIs in order of reasoning and output quality using available providers
    (OpenRouter, Groq, Gemini). If a model fails on one provider, we fallback
    to another provider hosting the same model group or a fast alternative.

    Args:
        symbol: Trading symbol
        prompt: User prompt text
        response_schema: Pydantic model for response validation
        deadline: Unix timestamp by which we must finish. Each model attempt uses
                  remaining_time as its HTTP timeout, so we never overshoot.
        purpose: Routing classification ('live_verdict', 'eod_review', 'formatting')
        model_override: Optional model name to force a specific provider/model
    """
    global \
        _API_QUOTA_EXHAUSTED_UNTIL, \
        _CONSECUTIVE_FAILURES, \
        _CIRCUIT_OPEN_UNTIL, \
        _PROVIDER_COOLDOWN_UNTIL, \
        _LAST_FREE_PROMPT_CALL_TIME, \
        _LAST_FREE_PROMPT_SYMBOL
    schema = response_schema or LLMTradeVerdict
    now = time.time()
    # Isolate this call's read-timeout tally from concurrently-running symbols.
    _reset_thread_read_timeouts()
    # Carry the symbol on thread-local state + rebind log so every [llm] line below
    # is tagged with the symbol (makes the 16-thread concurrent path debuggable).
    _per_thread_state.symbol = symbol
    log = _SymbolLogAdapter(_MODULE_LOG, {"symbol": symbol})

    from config.settings import DISABLE_LLM_ENRICHMENT

    if DISABLE_LLM_ENRICHMENT:
        log.debug("[llm] DISABLE_LLM_ENRICHMENT=true — skipping %s", symbol)
        return None

    # When multiple symbols scan sequentially (e.g. NIFTY -> BANKNIFTY -> SENSEX),
    # enforce a 20-second gap between symbols to protect free model TPM quotas (e.g. Groq 8k TPM).
    if symbol and purpose in ("live_verdict", "formatting", "strategy_optimization"):
        wait_s = 0.0
        prev_sym = None
        with _FREE_MODEL_SYMBOL_PACING_LOCK:
            curr_t = time.time()
            if _LAST_FREE_PROMPT_SYMBOL and _LAST_FREE_PROMPT_SYMBOL != symbol and _LAST_FREE_PROMPT_CALL_TIME > 0:
                elapsed = curr_t - _LAST_FREE_PROMPT_CALL_TIME
                if elapsed < 20.0:
                    wait_s = 20.0 - elapsed
                    prev_sym = _LAST_FREE_PROMPT_SYMBOL
            _LAST_FREE_PROMPT_CALL_TIME = curr_t + wait_s
            _LAST_FREE_PROMPT_SYMBOL = symbol

        if wait_s > 0:
            log.info(
                "[llm-throttle] Pacing multi-leg prompt between %s and %s — waiting %.1fs (20s free-model symbol gap)",
                prev_sym or "previous symbol",
                symbol,
                wait_s,
            )
            time.sleep(wait_s)
            if deadline:
                deadline += wait_s

    now = time.time()

    # Circuit breaker: If we've had too many consecutive failures, pause LLM calls
    if _CIRCUIT_OPEN_UNTIL > now:
        log.warning(
            "[llm] Circuit breaker OPEN for %s (cooldown ends in %.0fs)",
            symbol,
            _CIRCUIT_OPEN_UNTIL - now,
        )
        return None

    # Budget guard: block new LLM calls when cost tracker exceeds budget
    tracker = get_cost_tracker()
    if tracker.over_budget:
        log.warning(
            "[llm] Budget exceeded for %s — current_cost=$%.4f, budget=$%.2f",
            symbol,
            tracker.total_cost,
            tracker.budget_limit,
        )
        return None

    def _remaining() -> float:
        """Seconds left before deadline, or generous budget if no deadline."""
        if deadline is None:
            return 90.0
        return max(5.0, deadline - time.time())

    import requests
    from urllib3.util.retry import Retry

    from src.utils.tls_adapter import ResilientTLSAdapter

    schema_name = schema.__name__
    schema_json = json.dumps(schema.model_json_schema())

    schema_clarification = ""
    if schema == LLMTradeVerdict:
        schema_clarification = (
            "Task: NEW TRADE VERDICT (LLMTradeVerdict). "
            "You MUST output fields: action, confidence, signal_chain, instrument, entry_trigger, "
            "entry_premium_range, stop_loss, target_1, target_2, risk_reward, thesis, invalidation, risk_rating, catalyst. "
            "Do NOT output exit advice fields like reasons_held or position_age_min."
        )
    elif schema == LLMExitAdvice:
        schema_clarification = (
            "Task: OPEN POSITION EXIT ADVICE (LLMExitAdvice). "
            "You MUST output fields: action, urgency, reasoning, new_sl_premium, new_target_premium, "
            "reasons_held, position_age_min, price_distance_to_sl_pct, price_distance_to_target_pct."
        )
    elif schema in (LLMTradeAutopsy, LLMTradeAutopsyBatch):
        schema_clarification = (
            "Task: TRADE AUTOPSY ANALYSIS (LLMTradeAutopsy / LLMTradeAutopsyBatch). "
            "You MUST output fields: reasons_held, primary_failure, note for each trade record."
        )

    system_prompt = (
        f"Options trading analyst. {schema_clarification}\n"
        f"Respond with a valid JSON object populated with actual analysis values matching schema '{schema_name}'.\n"
        "Do NOT return the schema definition itself. Output ONLY the JSON object — no markdown fences, no prose before or after.\n"
        "Rules: Complete English only. No abbreviations (use 'underlying' not 'und', 'target' not 'tgt'). "
        "Specific numbers required. No vague language. Use only values present in the prompt data — never invent a level, date, or figure. "
        "Every derived number (risk_reward, breakevens, max_profit/max_loss, net_premium) must reconcile arithmetically with your own stated levels and the input premiums; if you cannot compute it from given data, choose NO_TRADE rather than estimate.\n"
        "DATA LEGITIMACY & INTEGRITY: Validate that the provided underlying spot, strikes, and DTE are coherent. "
        "If data is unpopulated, contradictory, or lacks liquidity across all strikes, you MUST set action='NO_TRADE' / strategy_type='NO_TRADE' "
        "and explain the data discrepancy in the thesis.\n"
        "MARKET MECHANICS (NSE/BSE/MCX DERIVATIVES — WRITER GROUND TRUTH):\n"
        "In Indian options markets, institutional OI represents options writing/selling. "
        "1. PE OI addition (+PE ΔOI) = Put Writing = BULLISH support floor. "
        "2. CE OI addition (+CE ΔOI) = Call Writing = BEARISH resistance ceiling. "
        "3. PE OI unwinding (-PE ΔOI) = Put closure = BEARISH support breakdown. "
        "4. CE OI unwinding (-CE ΔOI) = Call short covering = BULLISH resistance clearance. "
        "5. Rising PCR (or >1.0) = BULLISH accumulation / put addition; Falling PCR (or <1.0) = BEARISH distribution / call addition. "
        "NEVER describe PE buildup as bearish institutional short positioning, and NEVER claim a rising PCR is bearish.\n"
        "RISK MANDATE: Capital preservation is paramount. Every decision must prioritize capital protection over profit capture. Max loss per trade must be strictly limited. Prefer defined-risk structures (e.g., credit spreads, iron condors) over undefined-risk structures when market volatility, gap risk, or event risk is elevated. If market structure, liquidity, or risk-reward is questionable, default to NO_TRADE. NO_TRADE is always acceptable; a missed trade costs nothing.\n"
        "CONTEXT RULES: All times are IST (UTC+5:30). All monetary amounts are INR (₹). All prices and premiums are per-unit INR unless explicitly stated. Do not use USD, $, ET, UTC, or other timezones in reasoning or output.\n"
        f"Target Schema ({schema_name}):\n{schema_json}"
    )

    # Configure retry strategy for transient network errors
    retry_strategy = Retry(
        total=0,
        connect=0,
        read=0,
        status=1,
        backoff_factor=0.3,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=["POST"],
        raise_on_status=False,
    )
    adapter = ResilientTLSAdapter(max_retries=retry_strategy)
    adapter.SSL_RETRY_ATTEMPTS = 4
    session = requests.Session()
    session.mount("https://", adapter)

    # Resolve routing classification
    if purpose is None:
        schema_name = getattr(schema, "__name__", "")
        if schema == LLMStrategyOptimization or schema_name == "LLMStrategyOptimization":
            purpose = "eod_review"
        elif schema in (LLMTradeVerdict, LLMExitAdvice) or schema_name in (
            "LLMTradeVerdict",
            "LLMExitAdvice",
            "LLMMultiLegVerdict",
            "LLMMultiLegExit",
        ):
            purpose = "live_verdict"
        elif schema_name == "EIAAnalysisVerdict":
            purpose = "eia_analysis"
        elif schema_name == "ScanDiagnostic":
            purpose = "sentinel_diagnostic"
        else:
            purpose = "formatting"

    # OmniRouter primary group (#0 top-priority)
    _omnirouter_base = (os.environ.get("OMNIROUTER_BASE_URL") or "http://localhost:20128/v1").strip().rstrip("/").replace(":3000", ":20128")
    if not _omnirouter_base.endswith("/chat/completions"):
        _omnirouter_url = f"{_omnirouter_base}/chat/completions"
    else:
        _omnirouter_url = _omnirouter_base

    # Deterministic provider ladder: ordered list with fixed precedence.
    # All fallbacks below are same-group/model alternatives only; cross-model
    # fallback is not permitted because different models can yield different
    # trade decisions for identical input.
    _PROVIDER_LADDER_ORDER = [
        "Antigravity Direct",
        "OmniRouter (Claude-Models Combo)",
        "OmniRouter (Claude/Antigravity)",
        "OmniRouter (Claude/Free)",
        "OmniRouter (GPT 5.5 CX)",
        "OmniRouter (GLM 5 KR)",
        "OmniRouter (KR Haiku)",
        "Groq",
        "OpenCode Zen",
        "NVIDIA NIM",
        "OpenRouter",
        "Gemini",
    ]

    def _provider_sort_key(provider: dict) -> int:
        name = provider.get("name", "")
        for idx, canonical in enumerate(_PROVIDER_LADDER_ORDER):
            if name.startswith(canonical):
                return idx
        return len(_PROVIDER_LADDER_ORDER) + 1

    # Antigravity Direct group — Standalone Google CloudCode direct bridge (Gemini 3.8 Flash High)
    _antigravity_direct_group = {
        "model_group": "antigravity-direct",
        "providers": [
            {
                "name": "Antigravity Direct (Gemini 3.8 Flash High)",
                "env_key": "ANTIGRAVITY_TOKEN",
                "use_antigravity_direct": True,
                "model": "gemini-3-flash",
                "model_group": "antigravity-direct",
                "timeout": 20,
                "max_tokens_override": 4096,
            },
        ],
    }

    # OmniRouter primary group — Claude Combos, Antigravity, Claude Free, GPT 5.5 CX, GLM 5 KR & KR Haiku models.
    _omnirouter_group = {
        "model_group": "omnirouter-primary",
        "providers": [
            {
                "name": "OmniRouter (Claude-Models Combo)",
                "env_key": "OMNIROUTER_API_KEY",
                "url": _omnirouter_url,
                "model": "Claude-Models",
                "model_group": "omnirouter-primary",
                "timeout": 15,
                "max_tokens_override": 4096,
            },
            {
                "name": "OmniRouter (Claude/Antigravity)",
                "env_key": "OMNIROUTER_API_KEY",
                "url": _omnirouter_url,
                "model": "Claude/Antigravity",
                "model_group": "omnirouter-primary",
                "timeout": 15,
                "max_tokens_override": 4096,
            },
            {
                "name": "OmniRouter (Claude/Free)",
                "env_key": "OMNIROUTER_API_KEY",
                "url": _omnirouter_url,
                "model": "claude/Free",
                "model_group": "omnirouter-primary",
                "timeout": 15,
                "max_tokens_override": 4096,
            },
            {
                "name": "OmniRouter (GPT 5.5 CX)",
                "env_key": "OMNIROUTER_API_KEY",
                "url": _omnirouter_url,
                "model": "cx/gpt-5.5",
                "model_group": "omnirouter-primary",
                "timeout": 15,
                "max_tokens_override": 4096,
            },
            {
                "name": "OmniRouter (GLM 5 KR)",
                "env_key": "OMNIROUTER_API_KEY",
                "url": _omnirouter_url,
                "model": "kr/glm-5",
                "model_group": "omnirouter-primary",
                "timeout": 15,
                "max_tokens_override": 4096,
            },
            {
                "name": "OmniRouter (Claude Haiku 4.5 KR)",
                "env_key": "OMNIROUTER_API_KEY",
                "url": _omnirouter_url,
                "model": "kr/claude-haiku-4.5",
                "model_group": "omnirouter-primary",
                "timeout": 15,
                "max_tokens_override": 4096,
            },
        ],
    }

    if not _is_omnirouter_online(_omnirouter_url):
        _omnirouter_group["providers"] = []

    # OmniRouter Sentinel group — PRIMARY for Scan Sentinel Diagnostics
    _omnirouter_sentinel_group = {
        "model_group": "omnirouter-sentinel",
        "providers": [
            {
                "name": "OmniRouter (Claude/Antigravity)",
                "env_key": "OMNIROUTER_API_KEY",
                "url": _omnirouter_url,
                "model": "Claude/Antigravity",
                "model_group": "omnirouter-sentinel",
                "timeout": 15,
                "max_tokens_override": 2048,
            },
            {
                "name": "OmniRouter (Claude-Models Combo)",
                "env_key": "OMNIROUTER_API_KEY",
                "url": _omnirouter_url,
                "model": "Claude-Models",
                "model_group": "omnirouter-sentinel",
                "timeout": 15,
                "max_tokens_override": 2048,
            },
            {
                "name": "OmniRouter (Claude/Free)",
                "env_key": "OMNIROUTER_API_KEY",
                "url": _omnirouter_url,
                "model": "claude/Free",
                "model_group": "omnirouter-sentinel",
                "timeout": 15,
                "max_tokens_override": 2048,
            },
            {
                "name": "OmniRouter (Claude Haiku 4.5 KR)",
                "env_key": "OMNIROUTER_API_KEY",
                "url": _omnirouter_url,
                "model": "kr/claude-haiku-4.5",
                "model_group": "omnirouter-sentinel",
                "timeout": 15,
                "max_tokens_override": 2048,
            },
            {
                "name": "OmniRouter (GLM 5 KR)",
                "env_key": "OMNIROUTER_API_KEY",
                "url": _omnirouter_url,
                "model": "kr/glm-5",
                "model_group": "omnirouter-sentinel",
                "timeout": 15,
                "max_tokens_override": 2048,
            },
            {
                "name": "OmniRouter (DeepSeek 3.2 KR)",
                "env_key": "OMNIROUTER_API_KEY",
                "url": _omnirouter_url,
                "model": "kr/deepseek-3.2",
                "model_group": "omnirouter-sentinel",
                "timeout": 15,
                "max_tokens_override": 2048,
            },
            {
                "name": "OmniRouter (Qwen 3.8 Max Free TRK)",
                "env_key": "OMNIROUTER_API_KEY",
                "url": _omnirouter_url,
                "model": "trk/qwen/qwen3.8-max-free",
                "model_group": "omnirouter-sentinel",
                "timeout": 60,
                "max_tokens_override": 2048,
            },
        ],
    }

    if not _is_omnirouter_online(_omnirouter_url):
        _omnirouter_sentinel_group["providers"] = []

    # Primary Bedrock Mantle group for reasoning
    _bedrock_mantle_group = {
        "model_group": "bedrock-mantle-primary",
        "providers": [
            {
                "name": "Bedrock Mantle (GLM 5)",
                "env_key": "AWS_ACCESS_KEY_ID",
                "model": "zai.glm-5",
                "use_bedrock_mantle": True,
            },
            {
                "name": "Bedrock Mantle (DeepSeek V3.2)",
                "env_key": "AWS_ACCESS_KEY_ID",
                "model": "deepseek.v3.2",
                "use_bedrock_mantle": True,
            },
            {
                "name": "Bedrock Mantle (DeepSeek V3.1)",
                "env_key": "AWS_ACCESS_KEY_ID",
                "model": "deepseek.v3.1",
                "use_bedrock_mantle": True,
            },
            {
                "name": "Bedrock Mantle (Qwen3 235B)",
                "env_key": "AWS_ACCESS_KEY_ID",
                "model": "qwen.qwen3-235b-a22b-2507",
                "use_bedrock_mantle": True,
            },
            {
                "name": "Bedrock Mantle (Qwen3 Coder 480B)",
                "env_key": "AWS_ACCESS_KEY_ID",
                "model": "qwen.qwen3-coder-480b-a35b-instruct",
                "use_bedrock_mantle": True,
            },
            {
                "name": "Bedrock Mantle (Qwen3 32B)",
                "env_key": "AWS_ACCESS_KEY_ID",
                "model": "qwen.qwen3-32b",
                "use_bedrock_mantle": True,
            },
            {
                "name": "Bedrock Mantle (Mistral Large 3 675B)",
                "env_key": "AWS_ACCESS_KEY_ID",
                "model": "mistral.mistral-large-3-675b-instruct",
                "use_bedrock_mantle": True,
            },
        ],
    }

    # Gemini SDK group
    _gemini_group = {
        "model_group": "gemini-sdk",
        "providers": [
            {
                "name": "Gemini SDK (2.5 Flash)",
                "env_key": "GEMINI_API_KEY",
                "model": "gemini-2.5-flash",
                "use_gemini_sdk": True,
            },
            {
                "name": "Gemini SDK (2.0 Flash)",
                "env_key": "GEMINI_API_KEY",
                "model": "gemini-2.0-flash",
                "use_gemini_sdk": True,
            },
        ],
    }

    # Route model pipeline based on purpose
    if purpose == "eod_review":
        # OpenCode Zen EOD group — PRIMARY for eod (free, no rate limit). This was
        # previously referenced by name but never defined → NameError only shipped
        # because eod_review rarely ran. Now defined + placed first per the
        # "OpenCode primary, then OmniRouter" routing rule.
        _opencode_zen_eod = {
            "model_group": "opencode-zen-eod",
            "providers": [
                {
                    "name": "OpenCode Zen (Nemotron 3.5 Lightning Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "nemotron-3.5-lightning-free",
                    "timeout": 20,
                },
                {
                    "name": "OpenCode Zen (Laguna S 2.1 Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "laguna-s-2.1-free",
                    "timeout": 20,
                },
                {
                    "name": "OpenCode Zen (HY3 Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "hy3-free",
                    "timeout": 20,
                },
                {
                    "name": "OpenCode Zen (X-Preview-F Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "x-preview-f-free",
                    "timeout": 20,
                },
                {
                    "name": "OpenCode Zen (Nemotron 3 Ultra Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "nemotron-3-ultra-free",
                    "timeout": 25,
                },
            ],
        }
        _groq_group_eod = {
            "model_group": "groq-eod",
            "providers": [
                {
                    "name": "Groq (GPT-OSS 120B)",
                    "env_key": "GROQ_API_KEY",
                    "url": "https://api.groq.com/openai/v1/chat/completions",
                    "model": "openai/gpt-oss-120b",
                    "max_tokens_override": 1536,
                },
                {
                    "name": "Groq (Qwen 3.8 27B)",
                    "env_key": "GROQ_API_KEY",
                    "url": "https://api.groq.com/openai/v1/chat/completions",
                    "model": "qwen/qwen3.8-27b",
                    "max_tokens_override": 1536,
                },
            ],
        }

        _omnirouter_eod_group = {
            "model_group": "omnirouter-eod",
            "providers": [
                p for p in _omnirouter_group["providers"]
                if p.get("model") != "Claude-Models"
            ],
        }

        FREE_MODEL_PIPELINE = [
            _omnirouter_eod_group,
            _groq_group_eod,
            _gemini_group,
            _opencode_zen_eod,
            {
                "model_group": "nvidia-nim-eod",
                "providers": [
                    {
                        "name": "NVIDIA NIM (Nemotron 3 Super 120B)",
                        "env_key": "NVIDIA_API_KEY",
                        "url": "https://integrate.api.nvidia.com/v1/chat/completions",
                        "model": "nvidia/nemotron-3-super-120b-a12b",
                        "timeout": 8,
                    },
                    {
                        "name": "NVIDIA NIM (DeepSeek V4 Flash)",
                        "env_key": "NVIDIA_API_KEY",
                        "url": "https://integrate.api.nvidia.com/v1/chat/completions",
                        "model": "deepseek-ai/deepseek-v4-flash-0731",
                        "timeout": 8,
                    },
                ],
            },
            {
                "model_group": "openrouter-eod",
                "providers": [
                    {
                        "name": "OpenRouter (Nemotron 70B Free)",
                        "env_key": "OPENROUTER_API_KEY",
                        "url": "https://openrouter.ai/api/v1/chat/completions",
                        "model": "nvidia/nemotron-70b-instruct:free",
                        "timeout": 10,
                    },
                ],
            },
        ]
    elif purpose == "formatting":
        _groq_group_fmt = {
            "model_group": "groq-formatting",
            "providers": [
                {
                    "name": "Groq (GPT-OSS 120B)",
                    "env_key": "GROQ_API_KEY",
                    "url": "https://api.groq.com/openai/v1/chat/completions",
                    "model": "openai/gpt-oss-120b",
                    "max_tokens_override": 1024,
                },
                {
                    "name": "Groq (Qwen 3.8 27B)",
                    "env_key": "GROQ_API_KEY",
                    "url": "https://api.groq.com/openai/v1/chat/completions",
                    "model": "qwen/qwen3.8-27b",
                    "max_tokens_override": 1024,
                },
                {
                    "name": "Groq (GPT-OSS 20B)",
                    "env_key": "GROQ_API_KEY",
                    "url": "https://api.groq.com/openai/v1/chat/completions",
                    "model": "openai/gpt-oss-20b",
                    "max_tokens_override": 1024,
                },
            ],
        }
        # OpenCode Zen formatting group
        _opencode_zen_formatting_group = {
            "model_group": "opencode-zen-formatting",
            "providers": [
                {
                    "name": "OpenCode Zen (Nemotron 3.5 Lightning Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "nemotron-3.5-lightning-free",
                    "timeout": 6,
                },
                {
                    "name": "OpenCode Zen (Laguna S 2.1 Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "laguna-s-2.1-free",
                    "timeout": 6,
                },
                {
                    "name": "OpenCode Zen (HY3 Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "hy3-free",
                    "timeout": 6,
                },
                {
                    "name": "OpenCode Zen (X-Preview-F Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "x-preview-f-free",
                    "timeout": 6,
                },
                {
                    "name": "OpenCode Zen (Nemotron 3 Ultra Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "nemotron-3-ultra-free",
                    "timeout": 6,
                },
            ],
        }
        FREE_MODEL_PIPELINE = [
            _omnirouter_group,
            _groq_group_fmt,
            _gemini_group,
            _opencode_zen_formatting_group,
        ]
    elif purpose == "sentinel_diagnostic":
        _groq_group_sentinel = {
            "model_group": "groq-sentinel",
            "providers": [
                {
                    "name": "Groq (GPT-OSS 120B)",
                    "env_key": "GROQ_API_KEY",
                    "url": "https://api.groq.com/openai/v1/chat/completions",
                    "model": "openai/gpt-oss-120b",
                    "max_tokens_override": 1024,
                },
                {
                    "name": "Groq (Qwen 3.8 27B)",
                    "env_key": "GROQ_API_KEY",
                    "url": "https://api.groq.com/openai/v1/chat/completions",
                    "model": "qwen/qwen3.8-27b",
                    "max_tokens_override": 1024,
                },
                {
                    "name": "Groq (GPT-OSS 20B)",
                    "env_key": "GROQ_API_KEY",
                    "url": "https://api.groq.com/openai/v1/chat/completions",
                    "model": "openai/gpt-oss-20b",
                    "max_tokens_override": 1024,
                },
            ],
        }
        _opencode_zen_sentinel = {
            "model_group": "opencode-zen-sentinel",
            "providers": [
                {
                    "name": "OpenCode Zen (Nemotron 3.5 Lightning Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "nemotron-3.5-lightning-free",
                    "timeout": 6,
                },
                {
                    "name": "OpenCode Zen (Laguna S 2.1 Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "laguna-s-2.1-free",
                    "timeout": 6,
                },
                {
                    "name": "OpenCode Zen (HY3 Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "hy3-free",
                    "timeout": 6,
                },
                {
                    "name": "OpenCode Zen (X-Preview-F Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "x-preview-f-free",
                    "timeout": 6,
                },
                {
                    "name": "OpenCode Zen (Nemotron 3 Ultra Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "nemotron-3-ultra-free",
                    "timeout": 6,
                },
            ],
        }
        _gemini_group_sentinel = {
            "model_group": "gemini-sdk-sentinel",
            "providers": [
                {
                    "name": "Gemini SDK (2.5 Flash)",
                    "env_key": "GEMINI_API_KEY",
                    "model": "gemini-2.5-flash",
                    "use_gemini_sdk": True,
                },
                {
                    "name": "Gemini SDK (1.5 Flash)",
                    "env_key": "GEMINI_API_KEY",
                    "model": "gemini-1.5-flash",
                    "use_gemini_sdk": True,
                },
                {
                    "name": "Gemini SDK (2.0 Flash)",
                    "env_key": "GEMINI_API_KEY",
                    "model": "gemini-2.0-flash",
                    "use_gemini_sdk": True,
                },
            ],
        }
        FREE_MODEL_PIPELINE = [
            _omnirouter_sentinel_group,
            _groq_group_sentinel,
            _gemini_group_sentinel,
            _opencode_zen_sentinel,
        ]
    elif purpose == "eia_analysis":
        _groq_group_eia = {
            "model_group": "groq-eia",
            "providers": [
                {
                    "name": "Groq (Qwen 3.8 27B)",
                    "env_key": "GROQ_API_KEY",
                    "url": "https://api.groq.com/openai/v1/chat/completions",
                    "model": "qwen/qwen3.8-27b",
                },
                {
                    "name": "Groq (GPT-OSS 120B)",
                    "env_key": "GROQ_API_KEY",
                    "url": "https://api.groq.com/openai/v1/chat/completions",
                    "model": "openai/gpt-oss-120b",
                },
            ],
        }
        _opencode_zen_eia = {
            "model_group": "opencode-zen-eia",
            "providers": [
                {
                    "name": "OpenCode Zen (Nemotron 3.5 Lightning Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "nemotron-3.5-lightning-free",
                    "timeout": 15,
                },
                {
                    "name": "OpenCode Zen (Laguna S 2.1 Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "laguna-s-2.1-free",
                    "timeout": 15,
                },
                {
                    "name": "OpenCode Zen (Nemotron 3 Ultra Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "nemotron-3-ultra-free",
                    "timeout": 15,
                },
            ],
        }
        # EIA Analysis Pipeline: OmniRouter (Primary) -> Groq -> OpenCode Zen -> GitHub Models -> Gemini
        FREE_MODEL_PIPELINE = [
            _omnirouter_group,
            _groq_group_eia,
            _opencode_zen_eia,
            _gemini_group,
        ]
    else:  # live_verdict — symbol-aware routing
        _base = symbol.upper().strip().split()[0]
        _class = get_symbol_class(_base)
        _is_mcx = _class == "MCX_COMMODITY"

        # ── opencode-zen-free group (PRIMARY — free, no rate limit) ──
        _opencode_zen_group = {
            "model_group": "opencode-zen-free",
            "providers": [
                {
                    "name": "OpenCode Zen (Nemotron 3.5 Lightning Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "nemotron-3.5-lightning-free",
                    "timeout": 15,
                },
                {
                    "name": "OpenCode Zen (Laguna S 2.1 Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "laguna-s-2.1-free",
                    "timeout": 15,
                },
                {
                    "name": "OpenCode Zen (HY3 Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "hy3-free",
                    "timeout": 15,
                },
                {
                    "name": "OpenCode Zen (Nemotron 3 Ultra Free)",
                    "env_key": "OPENCODE_API_KEY",
                    "url": "https://opencode.ai/zen/v1/chat/completions",
                    "model": "nemotron-3-ultra-free",
                    "timeout": 15,
                },
            ],
        }

        # ── nvidia-nim-free group (SECONDARY — 1000 credits, 40 RPM) ──
        _nvidia_nim_group = {
            "model_group": "nvidia-nim-free",
            "providers": [
                {
                    "name": "NVIDIA NIM (Nemotron 3 Super 120B)",
                    "env_key": "NVIDIA_API_KEY",
                    "url": "https://integrate.api.nvidia.com/v1/chat/completions",
                    "model": "nvidia/nemotron-3-super-120b-a12b",
                    "timeout": 8,
                },
                {
                    "name": "NVIDIA NIM (DeepSeek V4 Flash)",
                    "env_key": "NVIDIA_API_KEY",
                    "url": "https://integrate.api.nvidia.com/v1/chat/completions",
                    "model": "deepseek-ai/deepseek-v4-flash-0731",
                    "timeout": 8,
                },
                {
                    "name": "NVIDIA NIM (Llama 3.3 70B)",
                    "env_key": "NVIDIA_API_KEY",
                    "url": "https://integrate.api.nvidia.com/v1/chat/completions",
                    "model": "meta/llama-3.3-70b-instruct",
                    "timeout": 8,
                },
                {
                    "name": "NVIDIA NIM (Llama 3.1 8B)",
                    "env_key": "NVIDIA_API_KEY",
                    "url": "https://integrate.api.nvidia.com/v1/chat/completions",
                    "model": "meta/llama-3.1-8b-instruct",
                    "timeout": 8,
                },
                {
                    "name": "NVIDIA NIM (Nemotron 3 Ultra 550B)",
                    "env_key": "NVIDIA_API_KEY",
                    "url": "https://integrate.api.nvidia.com/v1/chat/completions",
                    "model": "nvidia/nemotron-3-ultra-550b-a55b",
                    "timeout": 8,
                },
            ],
        }

        # Define individual model groups
        _groq_group = {
            "model_group": "groq-reasoning",
            "providers": [
                {
                    "name": "Groq (GPT-OSS 120B)",
                    "env_key": "GROQ_API_KEY",
                    "url": "https://api.groq.com/openai/v1/chat/completions",
                    "model": "openai/gpt-oss-120b",
                    "max_tokens_override": 2048,
                },
                {
                    "name": "Groq (Qwen 3.8 27B)",
                    "env_key": "GROQ_API_KEY",
                    "url": "https://api.groq.com/openai/v1/chat/completions",
                    "model": "qwen/qwen3.8-27b",
                    "max_tokens_override": 2048,
                },
                {
                    "name": "Groq (Qwen 3.8 27B)",
                    "env_key": "GROQ_API_KEY",
                    "url": "https://api.groq.com/openai/v1/chat/completions",
                    "model": "qwen/qwen3.8-27b",
                    "max_tokens_override": 2048,
                },
                {
                    "name": "Groq (GPT-OSS 20B)",
                    "env_key": "GROQ_API_KEY",
                    "url": "https://api.groq.com/openai/v1/chat/completions",
                    "model": "openai/gpt-oss-20b",
                    "max_tokens_override": 2048,
                },
            ],
        }

        _openrouter_group = {
            "model_group": "openrouter-free-pool",
            "providers": [
                {
                    "name": "OpenRouter (Gemini 2.0 Flash)",
                    "env_key": "OPENROUTER_API_KEY",
                    "url": "https://openrouter.ai/api/v1/chat/completions",
                    "model": "google/gemini-2.0-flash-001",
                },
                {
                    "name": "OpenRouter (Llama 3.3 70B Free)",
                    "env_key": "OPENROUTER_API_KEY",
                    "url": "https://openrouter.ai/api/v1/chat/completions",
                    "model": "meta-llama/llama-3.3-70b-instruct:free",
                },
                {
                    "name": "OpenRouter (DeepSeek Chat Free)",
                    "env_key": "OPENROUTER_API_KEY",
                    "url": "https://openrouter.ai/api/v1/chat/completions",
                    "model": "deepseek/deepseek-chat:free",
                },
            ],
        }

        _gemini_group = {
            "model_group": "gemini-sdk",
            "providers": [
                {
                    "name": "Gemini SDK (2.5 Flash)",
                    "env_key": "GEMINI_API_KEY",
                    "model": "gemini-2.5-flash",
                    "use_gemini_sdk": True,
                },
                {
                    "name": "Gemini SDK (1.5 Flash)",
                    "env_key": "GEMINI_API_KEY",
                    "model": "gemini-1.5-flash",
                    "use_gemini_sdk": True,
                },
                {
                    "name": "Gemini SDK (2.0 Flash)",
                    "env_key": "GEMINI_API_KEY",
                    "model": "gemini-2.0-flash",
                    "use_gemini_sdk": True,
                },
            ],
        }

        _bedrock_group = {
            "model_group": "bedrock-sdk",
            "providers": [
                {
                    "name": "Bedrock (GLM 5)",
                    "env_key": "AWS_ACCESS_KEY_ID",
                    "model": "zai.glm-5",
                    "use_bedrock_sdk": True,
                },
                {
                    "name": "Bedrock (GLM 4.7 Flash)",
                    "env_key": "AWS_ACCESS_KEY_ID",
                    "model": "zai.glm-4.7-flash",
                    "use_bedrock_sdk": True,
                },
                {
                    "name": "Bedrock (MiniMax M2.5)",
                    "env_key": "AWS_ACCESS_KEY_ID",
                    "model": "minimax.minimax-m2.5",
                    "use_bedrock_sdk": True,
                },
                {
                    "name": "Bedrock (MiniMax M2)",
                    "env_key": "AWS_ACCESS_KEY_ID",
                    "model": "minimax.minimax-m2",
                    "use_bedrock_sdk": True,
                },
                {
                    "name": "Bedrock (Nemotron 3 Super 120B)",
                    "env_key": "AWS_ACCESS_KEY_ID",
                    "model": "nvidia.nemotron-super-3-120b",
                    "use_bedrock_sdk": True,
                },
                {
                    "name": "Bedrock (Nemotron Nano 12B)",
                    "env_key": "AWS_ACCESS_KEY_ID",
                    "model": "nvidia.nemotron-nano-12b-v2",
                    "use_bedrock_sdk": True,
                },
                {
                    "name": "Bedrock (Qwen3 32B)",
                    "env_key": "AWS_ACCESS_KEY_ID",
                    "model": "qwen.qwen3-32b-v1:0",
                    "use_bedrock_sdk": True,
                },
                {
                    "name": "Bedrock (Llama 3.3 70B)",
                    "env_key": "AWS_ACCESS_KEY_ID",
                    "model": "meta.llama3-3-70b-instruct-v1:0",
                    "use_bedrock_sdk": True,
                },
                {
                    "name": "Bedrock (Mistral 7B)",
                    "env_key": "AWS_ACCESS_KEY_ID",
                    "model": "mistral.mistral-7b-instruct-v0:2",
                    "use_bedrock_sdk": True,
                },
            ],
        }

        # GitHub Models — used in both paths at different priority

        # ── AnyAPI free group (MCX PRIMARY — unified free-tier endpoint) ──
        _anyapi_free_group = {
            "model_group": "anyapi-free-mcx",
            "providers": [
                {
                    "name": "AnyAPI (Nemotron 3 Ultra 550B Free)",
                    "env_key": "ANY_API_KEY",
                    "url": "https://api.anyapi.ai/v1/chat/completions",
                    "model": "nvidia/nemotron-3-ultra-550b-a55b:free",
                    "timeout": 15,
                },
                {
                    "name": "AnyAPI (Gemma 4 26B Free)",
                    "env_key": "ANY_API_KEY",
                    "url": "https://api.anyapi.ai/v1/chat/completions",
                    "model": "google/gemma-4-26b-a4b-it:free",
                    "timeout": 15,
                },
                {
                    "name": "AnyAPI (Nemotron 3 Nano 30B Free)",
                    "env_key": "ANY_API_KEY",
                    "url": "https://api.anyapi.ai/v1/chat/completions",
                    "model": "nvidia/nemotron-3-nano-30b-a3b:free",
                    "timeout": 15,
                },
                {
                    "name": "AnyAPI (Laguna M.1 Free)",
                    "env_key": "ANY_API_KEY",
                    "url": "https://api.anyapi.ai/v1/chat/completions",
                    "model": "poolside/laguna-m.1:free",
                    "timeout": 15,
                },
                {
                    "name": "AnyAPI (Nemotron Nano 12B VL Free)",
                    "env_key": "ANY_API_KEY",
                    "url": "https://api.anyapi.ai/v1/chat/completions",
                    "model": "nvidia/nemotron-nano-12b-v2-vl:free",
                    "timeout": 15,
                },
            ],
        }

        if _is_mcx:
            # MCX: OmniRouter → Groq → Gemini → OpenCode Zen → Nvidia NIM → OpenRouter
            FREE_MODEL_PIPELINE = (
                [_antigravity_direct_group, _omnirouter_group, _gemini_group, _groq_group]
                if getattr(schema, "__name__", "") == "LLMMultiLegVerdict"
                else [_antigravity_direct_group, _omnirouter_group, _groq_group, _gemini_group]
            ) + [
                _opencode_zen_group,
                _nvidia_nim_group,
                {
                    "model_group": "openrouter-gpt-oss-free",
                    "providers": [
                        {
                            "name": "OpenRouter (GPT-OSS 120B Free)",
                            "env_key": "OPENROUTER_API_KEY",
                            "url": "https://openrouter.ai/api/v1/chat/completions",
                            "model": "openai/gpt-oss-120b:free",
                        },
                    ],
                },
                _openrouter_group,
            ]
        else:
            # NSE/BSE indices: OmniRouter → Groq → Gemini → OpenCode Zen → Nvidia NIM → OpenRouter
            FREE_MODEL_PIPELINE = (
                [_antigravity_direct_group, _omnirouter_group, _gemini_group, _groq_group]
                if getattr(schema, "__name__", "") == "LLMMultiLegVerdict"
                else [_antigravity_direct_group, _omnirouter_group, _groq_group, _gemini_group]
            ) + [
                _opencode_zen_group,
                _nvidia_nim_group,
                _openrouter_group,
            ]

    max_tokens = _max_tokens_for_purpose(purpose)

    # Iterate through the prioritized pipeline
    override_providers = None
    if model_override:
        override_providers = []
        for group in FREE_MODEL_PIPELINE:
            for provider in group["providers"]:
                if provider.get("model") == model_override:
                    override_providers.append(provider)
        if not override_providers:
            log.warning("[llm] model_override '%s' not found in any provider group", model_override)

    for group in FREE_MODEL_PIPELINE:
        group_name = group.get("model_group")
        now_group = time.time()
        if group_name and _PROVIDER_COOLDOWN_UNTIL.get(group_name, 0.0) > now_group:
            log.info(
                "[llm] Skipping group %s — endpoint/host cooldown active (%.0fs left)",
                group_name,
                _PROVIDER_COOLDOWN_UNTIL[group_name] - now_group,
            )
            continue

        providers = list(group.get("providers") or [])
        if providers:
            providers.sort(key=_provider_sort_key)
            group = {**group, "providers": providers}

        for provider in group["providers"]:
            now_loop = time.time()
            if group_name and _PROVIDER_COOLDOWN_UNTIL.get(group_name, 0.0) > now_loop:
                log.info(
                    "[llm] Breaking out of group %s — group cooldown active (%.0fs left)",
                    group_name,
                    _PROVIDER_COOLDOWN_UNTIL[group_name] - now_loop,
                )
                break
            if group_name and "model_group" not in provider:
                provider["model_group"] = group_name
            if override_providers is not None and provider not in override_providers:
                continue

            # Scorecard rotation gate: skip models in bottom quartile of weekly performance
            try:
                excluded_models = get_excluded_models(days=7, min_trades=4)
                p_name = provider.get("name") or ""
                p_model = provider.get("model") or ""
                if excluded_models and (p_name in excluded_models or p_model in excluded_models):
                    log.info(
                        "[llm] Skipping %s (%s) — dropped from rotation by weekly model scorecard (bottom quartile)",
                        p_name, p_model
                    )
                    continue
            except Exception:
                pass
            key_name = provider["env_key"]
            api_key = os.environ.get(key_name)
            if not api_key:
                if key_name == "OMNIROUTER_API_KEY":
                    api_key = "omnirouter_local"
                elif key_name == "OPENCODE_API_KEY":
                    api_key = "opencode_free"
                elif key_name in ("ANTIGRAVITY_TOKEN", "ANTIGRAVITY_REFRESH_TOKEN"):
                    api_key = "antigravity_direct"
                elif key_name == "GITHUB_TOKEN":
                    api_key = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_PAT")
                    if not api_key:
                        try:
                            import subprocess
                            gh_tok = subprocess.check_output(["gh", "auth", "token"], text=True, timeout=2).strip()
                            if gh_tok:
                                api_key = gh_tok
                        except Exception:
                            pass
                if not api_key:
                    continue

            # Host breaker: skip every provider behind an endpoint that has
            # proven unresponsive, in whatever group it appears. This is what
            # keeps one hung host from eating the whole call deadline.
            host_cd = _host_cooldown_remaining(provider, now_loop)
            if host_cd > 0:
                log.debug(
                    "[llm] Skipping %s — host '%s' cooling down (%.0fs left)",
                    provider.get("name"),
                    _provider_host(provider),
                    host_cd,
                )
                continue

            cooldown_key = _provider_cooldown_key(provider)
            cooldown_until = _PROVIDER_COOLDOWN_UNTIL.get(cooldown_key, 0.0)
            # Only apply key-wide cooldown if specifically set (e.g. 401/402/429 account level errors)
            if key_name not in ("OMNIROUTER_API_KEY", "ANTIGRAVITY_REFRESH_TOKEN"):
                cooldown_until = max(cooldown_until, _PROVIDER_COOLDOWN_UNTIL.get(key_name, 0.0))

            if cooldown_until > now_loop:
                log.debug(
                    "[llm] Skipping %s — cooldown %.0fs remaining",
                    provider.get("name"),
                    cooldown_until - now_loop,
                )
                continue

            remaining = _remaining()
            if deadline and time.time() >= deadline - 3:
                log.warning("[llm] Deadline reached, skipping remaining models")
                return None

            if not reserve_daily_llm_budget(
                prompt, provider.get("max_tokens_override", max_tokens), system_prompt=system_prompt
            ):
                log.warning("[llm] Daily budget exhausted or unavailable")
                return None

            if provider.get("use_antigravity_direct"):
                try:
                    log.info(
                        "[llm] Trying Antigravity Direct model %s (%.0fs remaining)",
                        provider["model"],
                        remaining,
                    )
                    from src.engine.antigravity_client import get_antigravity_client
                    ag_client = get_antigravity_client()
                    full_p = f"{system_prompt}\n\n{prompt}" if system_prompt else prompt
                    raw_resp, ag_status, ag_err = ag_client.generate_content_with_status(
                        prompt=full_p,
                        model=provider.get("model", "gemini-3-flash"),
                        temperature=0.1,
                        max_output_tokens=provider.get("max_tokens_override", max_tokens),
                        timeout=min(remaining, 25.0),
                    )
                    if ag_status == 200 and raw_resp:
                        parsed = _extract_json(raw_resp)
                        parsed = _normalize_parsed_schema(parsed, schema)
                        result = schema.model_validate(parsed)
                        if hasattr(result, "model_name"):
                            result.model_name = provider.get("name") or provider["model"]
                        log.info(
                            "[llm] %s OK via Antigravity Direct (%s)",
                            schema.__name__,
                            provider["model"],
                        )
                        log.info(
                            "[llm-validator] %s: Tier-2 Contextual Validation OK ✅ via Antigravity Direct (%s)",
                            symbol,
                            provider["model"],
                        )
                        _CONSECUTIVE_FAILURES = 0
                        _log_provider_audit(symbol, provider, schema_name)
                        return result
                    else:
                        log.info("[llm] Antigravity Direct returned status %s: %s", ag_status, ag_err[:150])
                        if ag_status == 429:
                            _PROVIDER_COOLDOWN_UNTIL[cooldown_key] = now + 60.0
                except Exception as inner_e:
                    log.info("[llm] Antigravity Direct %s failed: %s", provider["model"], str(inner_e)[:200])

            if provider.get("use_gemini_sdk"):
                if not genai or now < _API_QUOTA_EXHAUSTED_UNTIL:
                    continue
                try:
                    log.info(
                        "[llm] Trying Gemini SDK model %s (%.0fs remaining)",
                        provider["model"],
                        remaining,
                    )
                    c = _get_client(api_key)
                    response = c.models.generate_content(
                        model=provider["model"],
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            response_schema=schema,
                            temperature=0.2,
                            http_options={"timeout": int(min(remaining, 60.0) * 1000)},
                            automatic_function_calling=types.AutomaticFunctionCallingConfig(
                                disable=True
                            ),
                        ),
                    )
                    result = schema.model_validate_json(response.text)
                    if hasattr(result, "model_name"):
                        result.model_name = provider.get("name") or provider["model"]
                    log.info(
                        "[llm] %s OK via Gemini SDK (%s)",
                        schema.__name__,
                        provider["model"],
                    )
                    log.info(
                        "[llm-validator] %s: Tier-2 Contextual Validation OK ✅ via Gemini SDK (%s)",
                        symbol,
                        provider["model"],
                    )
                    _CONSECUTIVE_FAILURES = 0
                    _log_provider_audit(symbol, provider, schema_name)
                    return result
                except Exception as inner_e:
                    err = str(inner_e)
                    log.info("[llm] Gemini %s failed: %s", provider["model"], err[:200])
                    if "429" in err or "RESOURCE_EXHAUSTED" in err.upper():
                        log.warning(
                            "[llm] Gemini %s hit rate limit/quota — 60s cooldown.", provider["model"]
                        )
                        # model-level cooldown applies below
                        _PROVIDER_COOLDOWN_UNTIL[cooldown_key] = now + 60.0
                continue

            if provider.get("use_bedrock_mantle"):
                if not boto3 or not SigV4Auth or not AWSRequest:
                    continue
                try:
                    region = provider.get("region", "us-east-1")
                    url = provider.get(
                        "url",
                        f"https://bedrock-mantle.{region}.api.aws/v1/chat/completions",
                    )
                    log.info(
                        "[llm] Trying Bedrock Mantle model %s via SigV4 (%.0fs remaining)",
                        provider["model"],
                        remaining,
                    )
                    boto_session = boto3.Session()
                    creds = boto_session.get_credentials()
                    if not creds:
                        log.info("[llm] Bedrock Mantle failed: No AWS credentials found")
                        continue
                    frozen_creds = creds.get_frozen_credentials()

                    json_payload = {
                        "model": provider["model"],
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": prompt},
                        ],
                        "response_format": {"type": "json_object"},
                        "temperature": 0.2,
                        "max_tokens": provider.get("max_tokens_override", max_tokens),
                    }
                    data_str = json.dumps(json_payload)

                    aws_req = AWSRequest(method="POST", url=url, data=data_str)
                    aws_req.context["payload_signing_enabled"] = True
                    aws_req.headers["Content-Type"] = "application/json"

                    auth = SigV4Auth(frozen_creds, "bedrock-mantle", region)
                    auth.add_auth(aws_req)

                    headers = dict(aws_req.headers)
                    resp = session.post(
                        url,
                        headers=headers,
                        data=data_str,
                        timeout=min(remaining, provider.get("timeout", 15.0)),
                    )

                    if resp.status_code == 200:
                        resp_json = resp.json()
                        raw_content = resp_json["choices"][0]["message"]["content"]
                        parsed = _extract_json(raw_content)
                        parsed = _normalize_parsed_schema(parsed, schema)
                        result = schema.model_validate(parsed)
                        if hasattr(result, "model_name"):
                            result.model_name = provider.get("name") or provider["model"]
                        log.info(
                            "[llm] %s OK via Bedrock Mantle (%s)",
                            schema.__name__,
                            provider["model"],
                        )
                        log.info(
                            "[llm-validator] %s: Tier-2 Contextual Validation OK ✅ via Bedrock Mantle (%s)",
                            symbol,
                            provider["model"],
                        )
                        _CONSECUTIVE_FAILURES = 0
                        _log_provider_audit(symbol, provider, schema_name)
                        return result
                    else:
                        log.info(
                            "[llm] Bedrock Mantle %s status %s: %s",
                            provider["model"],
                            resp.status_code,
                            resp.text[:200],
                        )
                except Exception as inner_e:
                    err = str(inner_e)
                    log.info(
                        "[llm] Bedrock Mantle %s failed: %s",
                        provider["model"],
                        err[:200],
                    )
                continue

            if provider.get("use_bedrock_sdk"):
                if not boto3:
                    continue
                try:
                    log.info(
                        "[llm] Trying Bedrock model %s (%.0fs remaining)",
                        provider["model"],
                        remaining,
                    )
                    bedrock_client = boto3.client(
                        "bedrock-runtime",
                        region_name=provider.get("region", "us-east-1"),
                    )
                    # Bedrock converse API format
                    messages = [
                        {
                            "role": "user",
                            "content": [{"text": system_prompt + "\n\n" + prompt}],
                        }
                    ]
                    response = bedrock_client.converse(
                        modelId=provider["model"],
                        messages=messages,
                        inferenceConfig={
                            "temperature": 0.1,
                            "maxTokens": provider.get(
                                "max_tokens_override", max_tokens
                            ),
                        },
                    )
                    content_blocks = response.get("output", {}).get("message", {}).get("content", [])
                    raw_content = ""
                    for block in content_blocks:
                        if isinstance(block, dict) and "text" in block:
                            raw_content = block["text"]
                            break
                    if not raw_content and content_blocks:
                        raw_content = str(content_blocks[-1].get("text") or content_blocks[-1])
                    parsed = _extract_json(raw_content)
                    parsed = _normalize_parsed_schema(parsed, schema)
                    result = schema.model_validate(parsed)
                    if hasattr(result, "model_name"):
                        result.model_name = provider.get("name") or provider["model"]
                    log.info(
                        "[llm] %s OK via Bedrock (%s)",
                        schema.__name__,
                        provider["model"],
                    )
                    log.info(
                        "[llm-validator] %s: Tier-2 Contextual Validation OK ✅ via Bedrock (%s)",
                        symbol,
                        provider["model"],
                    )
                    _CONSECUTIVE_FAILURES = 0
                    _log_provider_audit(symbol, provider, schema_name)
                    return result
                except Exception as inner_e:
                    err = str(inner_e)
                    log.info(
                        "[llm] Bedrock %s failed: %s", provider["model"], err[:200]
                    )
                    if "ThrottlingException" in err or "rate limit" in err.lower():
                        log.warning(
                            "[llm] Bedrock model hit rate limit. 10-min cooldown activated."
                        )
                        _PROVIDER_COOLDOWN_UNTIL[cooldown_key] = now + 60.0
                continue

            # Handle OpenAI-compatible HTTP POST requests
            try:
                log.info(
                    "[llm] Trying %s via %s (%.0fs remaining)",
                    provider["model"],
                    provider["name"],
                    remaining,
                )

                headers = {
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "Connection": "close",
                }
                if provider.get("name", "").startswith("OmniRouter") or "20128" in provider.get("url", ""):
                    # Prevent OmniRoute Caveman/RTK from stripping numerical strike tables
                    headers["x-omniroute-compression"] = "off"

                json_payload = {
                    "model": provider["model"],
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0.1,
                    "max_tokens": provider.get("max_tokens_override", max_tokens),
                    "stream": False,
                }
                if "api.groq.com" in provider.get("url", ""):
                    if provider["model"] in _GROQ_REASONING_MODELS:
                        json_payload["reasoning_format"] = "parsed"
                    if provider["model"] not in _GROQ_NO_JSON_MODELS:
                        json_payload["response_format"] = {"type": "json_object"}
                else:
                    json_payload["response_format"] = {"type": "json_object"}
                if provider["name"].startswith("OpenRouter"):
                    headers["HTTP-Referer"] = "https://github.com/nsebot"
                    headers["X-Title"] = "NSEBOT Trading Engine"
                    json_payload["provider"] = {"allow_fallbacks": False}

                default_timeout = float(provider.get("timeout", 20.0))
                call_timeout = min(remaining - 1.0, default_timeout)  # Never use all remaining
                if call_timeout <= 0:
                    log.warning(
                        "[llm] Skipping %s — insufficient time (%.1fs left, need > %.1fs)",
                        provider.get("name"),
                        remaining,
                        default_timeout,
                    )
                    continue

                if _OPENCODE_HOST in provider["url"] and _httpx is not None:
                    resp = _opencode_post(
                        provider["url"],
                        headers,
                        json_payload,
                        call_timeout,
                    )
                else:
                    resp = session.post(
                        provider["url"],
                        headers=headers,
                        json=json_payload,
                        timeout=call_timeout,
                    )
                if resp.status_code == 200:
                    content_type = resp.headers.get("Content-Type", "")
                    if "text/html" in content_type:
                        log.warning(
                            "[llm] %s (%s) returned 200 but Content-Type is HTML. The endpoint might be serving a dashboard instead of the API. Skipping.",
                            provider["name"],
                            provider["model"],
                        )
                        _register_provider_failure(provider, 500, "HTML Response", now)
                        continue
                    try:
                        resp_json = resp.json()
                    except (json.JSONDecodeError, ValueError) as jde:
                        log.info(
                            "[llm] %s (%s) returned 200 but body is not JSON: %s. Raw text: %.500s",
                            provider["name"],
                            provider["model"],
                            jde,
                            resp.text,
                        )
                        _register_provider_failure(provider, 500, resp.text, now)
                        continue
                    if "choices" not in resp_json:
                        err_msg = resp_json.get("error", {}).get("message") or str(
                            resp_json
                        )
                        log.info(
                            "[llm] %s (%s) returned 200 but error payload: %s",
                            provider["name"],
                            provider["model"],
                            err_msg[:200],
                        )
                        _register_provider_failure(provider, 429, err_msg, now)
                        continue
                    choices = resp_json["choices"]
                    if not choices:
                        log.info(
                            "[llm] %s (%s) returned empty choices",
                            provider["name"],
                            provider["model"],
                        )
                        continue
                    message = choices[0].get("message")
                    if not message:
                        log.info(
                            "[llm] %s (%s) returned choices but no message object",
                            provider["name"],
                            provider["model"],
                        )
                        continue
                    raw_content = message.get("content")
                    if not raw_content or not raw_content.strip():
                        # Fallback to reasoning or reasoning_content field if content is empty
                        raw_content = message.get("reasoning") or message.get("reasoning_content") or ""
                    if not raw_content or not raw_content.strip():
                        log.info(
                            "[llm] %s (%s) returned null/whitespace content",
                            provider["name"],
                            provider["model"],
                        )
                        _register_provider_failure(provider, 500, "empty_content", now)
                        continue
                    parsed = _extract_json(raw_content)
                    if isinstance(parsed, list):
                        if len(parsed) == 1 and isinstance(parsed[0], dict):
                            parsed = parsed[0]
                            log.debug(
                                "[llm] %s returned array — unwrapped single-element list",
                                provider["name"],
                            )
                        else:
                            raise ValueError(
                                f"{provider['name']} returned unexpected array with {len(parsed)} items"
                            )
                    parsed = _normalize_parsed_schema(parsed, schema)
                    result = schema.model_validate(parsed)
                    if hasattr(result, "model_name"):
                        result.model_name = provider.get("name") or provider["model"]

                    # Record cost metrics using immutable CostTracker (SKILL.md)
                    usage = resp_json.get("usage") or {} if isinstance(resp_json, dict) else {}
                    in_tok = usage.get("prompt_tokens") or (len(prompt) // 4)
                    out_tok = usage.get("completion_tokens") or 100
                    record_call_cost(provider.get("name") or provider["model"], in_tok, out_tok)

                    log.info(
                        "[llm] %s OK via %s (%s)",
                        schema.__name__,
                        provider["name"],
                        provider["model"],
                    )
                    log.info(
                        "[llm-validator] %s: Tier-2 Contextual Validation OK ✅ via %s (%s)",
                        symbol,
                        provider.get("name") or provider["model"],
                        provider["model"],
                    )
                    with _cooldown_lock:
                        _CONSECUTIVE_FAILURES = 0
                    _record_host_success(provider)
                    if group_name:
                        # Clear this call's read-timeout tally for the group on success.
                        rt = _per_thread_state.__dict__.setdefault("read_timeouts", {})
                        rt[group_name] = 0
                    _log_provider_audit(symbol, provider, schema_name)
                    return result
                elif resp.status_code == 429:
                    log.warning(
                        "[llm] %s (%s) returned 429 (Too Many Requests/Quota Exceeded). Payload: %s",
                        provider["name"],
                        provider["model"],
                        resp.text[:250],
                    )
                    _register_provider_failure(provider, 429, resp.text, now)
                elif resp.status_code == 402:
                    log.info(
                        "[llm] %s (%s) failed: status=402 (insufficient credits). Payload: %s",
                        provider["name"],
                        provider["model"],
                        resp.text[:200],
                    )
                    _register_provider_failure(provider, 402, resp.text, now)
                elif resp.status_code == 400 and ("json_validate_failed" in resp.text or "reasoning_format" in resp.text):
                    log.info(
                        "[llm] %s (%s) returned 400 formatting error — retrying without json_mode/reasoning_format.",
                        provider["name"],
                        provider["model"],
                    )
                    retry_payload = json_payload.copy()
                    # Remove both response_format AND reasoning_format for Groq models
                    # that don't support the combined parsed+json_object mode
                    if "api.groq.com" in provider.get("url", ""):
                        retry_payload.pop("response_format", None)
                        retry_payload.pop("reasoning_format", None)
                    else:
                        retry_payload.pop("response_format", None)
                    retry_timeout = min(remaining - 0.5, default_timeout)
                    if retry_timeout <= 0:
                        log.debug("[llm] Retry skipped — insufficient time remaining")
                        break

                    if not reserve_daily_llm_budget(
                        prompt, provider.get("max_tokens_override", max_tokens), system_prompt=system_prompt
                    ):
                        log.warning("[llm] Daily budget exhausted before retry")
                        return None

                    if _OPENCODE_HOST in provider["url"] and _httpx is not None:
                        retry_resp = _opencode_post(
                            provider["url"],
                            headers,
                            retry_payload,
                            retry_timeout,
                        )
                    else:
                        retry_resp = session.post(
                            provider["url"],
                            headers=headers,
                            json=retry_payload,
                            timeout=retry_timeout,
                        )
                    if retry_resp.status_code == 200:
                        retry_content_type = retry_resp.headers.get("Content-Type", "")
                        if "text/html" in retry_content_type:
                            log.warning(
                                "[llm] %s (%s) retry returned 200 but Content-Type is HTML. Skipping.",
                                provider["name"],
                                provider["model"],
                            )
                            _register_provider_failure(
                                provider, 500, "HTML Response", now
                            )
                            continue
                        try:
                            retry_json = retry_resp.json()
                        except (json.JSONDecodeError, ValueError) as jde:
                            log.info(
                                "[llm] %s (%s) retry returned 200 but body is not JSON: %s. Raw text: %.500s",
                                provider["name"],
                                provider["model"],
                                jde,
                                retry_resp.text,
                            )
                            _register_provider_failure(
                                provider, 500, f"json decode error: {retry_resp.text[:200]}", now
                            )
                            continue
                        if "choices" in retry_json and retry_json["choices"]:
                            retry_msg = retry_json["choices"][0].get("message")
                            if retry_msg and retry_msg.get("content"):
                                parsed = _extract_json(retry_msg["content"])
                                if isinstance(parsed, list):
                                    if len(parsed) == 1 and isinstance(parsed[0], dict):
                                        parsed = parsed[0]
                                    else:
                                        raise ValueError(
                                            f"{provider['name']} retry returned unexpected array with {len(parsed)} items"
                                        )
                                parsed = _normalize_parsed_schema(parsed, schema)
                                result = schema.model_validate(parsed)
                                log.info(
                                    "[llm] %s OK via %s (%s) [no json_mode]",
                                    schema.__name__,
                                    provider["name"],
                                    provider["model"],
                                    )
                                log.info(
                                    "[llm-validator] %s: Tier-2 Contextual Validation OK ✅ via %s (%s)",
                                    symbol,
                                    provider.get("name") or provider["model"],
                                    provider["model"],
                                    )
                                with _cooldown_lock:
                                    _CONSECUTIVE_FAILURES = 0
                                _record_host_success(provider)
                                _log_provider_audit(symbol, provider, schema_name)
                                return result
                    # After retry, if still not 200, register the failure and skip this model.
                    # Do NOT re-try indefinitely — move to next model in pipeline.
                    _register_provider_failure(
                        provider, retry_resp.status_code if retry_resp.status_code else 500,
                        retry_resp.text if retry_resp else "no response", now
                    )
                    log.info(
                        "[llm] %s (%s) retry also failed (status=%d) — skipping to next model",
                        provider["name"],
                        provider["model"],
                        retry_resp.status_code if retry_resp.status_code else -1,
                    )
                else:
                    log.info(
                        "[llm] %s (%s) failed: status=%d %s",
                        provider["name"],
                        provider["model"],
                        resp.status_code,
                        resp.text[:200],
                    )
                    _register_provider_failure(provider, resp.status_code, resp.text, now)
            except Exception as ex:
                log.info(
                    "[llm] %s (%s) exception: %s",
                    provider["name"],
                    provider["model"],
                    str(ex)[:200],
                )
                _register_provider_failure(provider, 500, str(ex), now)

    # Track consecutive failures and activate circuit breaker
    with _cooldown_lock:
        _CONSECUTIVE_FAILURES += 1
        curr_failures = _CONSECUTIVE_FAILURES
        if _CONSECUTIVE_FAILURES >= _CIRCUIT_BREAKER_THRESHOLD:
            _CIRCUIT_OPEN_UNTIL = now + _CIRCUIT_BREAKER_COOLDOWN
            log.error(
                "[llm] Circuit breaker ACTIVATED after %d failures. Pausing LLM calls for %.0fs.",
                _CONSECUTIVE_FAILURES,
                _CIRCUIT_BREAKER_COOLDOWN,
            )
        # Invalidate cache for this symbol so stale data isn't served indefinitely
        _VERDICT_CACHE.pop(symbol, None)

    log.warning(
        "[llm] All LLM providers exhausted for %s (failures: %d)",
        symbol,
        curr_failures,
    )
    return None


def _log_provider_audit(symbol: str, provider: dict | None, schema_name: str | None = None) -> None:
    """Audit log for deterministic provider ladder."""
    try:
        name = (provider or {}).get("name") or "UNKNOWN"
        model = (provider or {}).get("model") or "UNKNOWN"
        log.info(
            "[llm-audit] %s | schema=%s | provider=%s | model=%s",
            symbol,
            schema_name or "unknown",
            name,
            model,
        )
    except Exception:
        pass


# Backward-compatibility alias for internal and test callers
_call_llm_api = call_llm_api


# ── Public API ───────────────────────────────────────────────────────────


def _get_option_premium_for_instrument(
    symbol: str, expiry: str, instrument: str, option_rows: list[dict]
) -> float | None:
    if not instrument:
        return None
    # Match strike and option type, e.g. "NIFTY 24500 CE 27Jun" or "NATURALGAS 310 PE 24Jun"
    m = re.search(r"(\d+(?:\.\d+)?)\s*(CE|PE)", instrument, re.IGNORECASE)
    if not m:
        return None
    try:
        strike = float(m.group(1))
    except ValueError:
        return None
    opt_type = m.group(2).upper()

    from src.engine.trade_plan import get_option_premium
    return get_option_premium(symbol, expiry, strike, opt_type, option_rows)


def _round_echoed_numbers(text: str, runaway_word_cap: int = 90) -> str:
    """
    Light cleanup for model free-text (thesis, reasoning):
      • Rounds 3+ decimal floats the model echoes from raw data (PCR 1.1156 → 1.12).
      • Does NOT collapse to one sentence — multi-sentence thesis is intentional.
      • Caps only pathological runaway output (> runaway_word_cap words) as a safety net,
        trimming to the last complete sentence within the cap.
    """
    if not text:
        return text
    text = re.sub(
        r"\b(\d+\.\d{3,})\b", lambda m: f"{float(m.group(1)):.2f}", text
    ).strip()
    words = text.split()
    if len(words) > runaway_word_cap:
        clipped = " ".join(words[:runaway_word_cap])
        # back off to the last sentence terminator so we don't cut mid-clause
        cut = max(clipped.rfind("."), clipped.rfind("!"), clipped.rfind("?"))
        text = clipped[: cut + 1] if cut > 0 else clipped.rstrip(",;:") + "."
    return text


def _sanitize_parsed_strings(data: any) -> any:
    """Recursively repair Mojibake in all string fields of a parsed JSON payload."""
    if isinstance(data, str):
        return sanitize_mojibake(data)
    elif isinstance(data, dict):
        return {k: _sanitize_parsed_strings(v) for k, v in data.items()}
    elif isinstance(data, list):
        return [_sanitize_parsed_strings(v) for v in data]
    return data


def _try_parse_candidate(cand: str) -> dict | list | None:
    cand = cand.strip()
    if not cand:
        return None
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", cand)

    if _STRICT_JSON_PARSE:
        try:
            res = json.loads(cleaned, strict=False)
            if isinstance(res, (dict, list)):
                if isinstance(res, list) and len(res) > 0 and isinstance(res[0], dict):
                    return res[0]
                return res
        except Exception:
            pass
        return None

    # Strategy 1: Direct loads
    try:
        res = json.loads(cleaned, strict=False)
        if isinstance(res, (dict, list)):
            if isinstance(res, list) and len(res) > 0 and isinstance(res[0], dict):
                return res[0]
            return res
    except Exception:
        pass

    # Strategy 2: Strip trailing commas and comments
    c2 = re.sub(r",\s*([}\]])", r"\1", cleaned)
    c2 = re.sub(r"//.*?\n", "\n", c2)
    try:
        res = json.loads(c2, strict=False)
        if isinstance(res, (dict, list)):
            if isinstance(res, list) and len(res) > 0 and isinstance(res[0], dict):
                return res[0]
            return res
    except Exception:
        pass

    # Strategy 3: Fix unescaped newlines inside quotes
    try:
        c3 = re.sub(
            r'(?<=: ")(.*?)(?=")',
            lambda m: m.group(1).replace("\n", "\\n").replace("\r", "\\r"),
            c2,
            flags=re.DOTALL,
        )
        res = json.loads(c3, strict=False)
        if isinstance(res, (dict, list)):
            if isinstance(res, list) and len(res) > 0 and isinstance(res[0], dict):
                return res[0]
            return res
    except Exception:
        pass

    # Strategy 4: Repair inner unescaped quotes
    try:
        repaired = _repair_inner_quotes(c2)
        res = json.loads(repaired, strict=False)
        if isinstance(res, (dict, list)):
            if isinstance(res, list) and len(res) > 0 and isinstance(res[0], dict):
                return res[0]
            return res
    except Exception:
        pass

    # Strategy 5: Truncated JSON repair is intentionally DISABLED for trade execution.
    # Auto-closing open brackets on truncated streams fabricates semantically invalid
    # trade plans (missing legs, incomplete strikes). Truncated responses must fail-closed.
    return None


def _extract_json(raw: str) -> dict | list:
    """
    Tolerant multi-candidate JSON extraction:
    Extracts valid JSON even when surrounded by thinking text, multiple code blocks,
    trailing explanations, markdown fences, unescaped quotes, or truncated streams.
    """
    original_raw = raw
    if not raw or not raw.strip():
        raise ValueError("JSON extract failed | Empty input")

    # Strip thinking tags (<think>...</think>, <thought>...</thought>) if present
    stripped_raw = re.sub(r"<(?:think|thought)>[\s\S]*?</(?:think|thought)>", "", original_raw, flags=re.IGNORECASE).strip()
    if not stripped_raw and "<think>" in original_raw.lower():
        think_pos = original_raw.lower().rfind("</think>")
        if think_pos != -1:
            stripped_raw = original_raw[think_pos + 8:].strip()
    if stripped_raw:
        original_raw = stripped_raw

    # ── Gather Candidate Substrings in Priority Order ──
    candidates: list[str] = []

    # Candidate Group A: All fenced code blocks (```json ... ``` or ``` ... ```)
    # Reverse order first (the final block is usually the payload), then forward
    fenced_blocks = re.findall(r"```(?:json)?\s*([\s\S]*?)\s*```", original_raw, flags=re.IGNORECASE)
    if fenced_blocks:
        for fb in reversed(fenced_blocks):
            if fb.strip() and fb.strip() not in candidates:
                candidates.append(fb.strip())
        for fb in fenced_blocks:
            if fb.strip() and fb.strip() not in candidates:
                candidates.append(fb.strip())

    # Candidate Group B: Outermost brace pair {...}
    first_brace = original_raw.find("{")
    last_brace = original_raw.rfind("}")
    if first_brace != -1:
        if last_brace > first_brace:
            brace_span = original_raw[first_brace : last_brace + 1].strip()
        else:
            brace_span = original_raw[first_brace:].strip()
        if brace_span and brace_span not in candidates:
            candidates.append(brace_span)

    # Candidate Group C: Outermost bracket pair [...]
    first_bracket = original_raw.find("[")
    last_bracket = original_raw.rfind("]")
    if first_bracket != -1:
        if last_bracket > first_bracket:
            bracket_span = original_raw[first_bracket : last_bracket + 1].strip()
        else:
            bracket_span = original_raw[first_bracket:].strip()
        if bracket_span and bracket_span not in candidates:
            candidates.append(bracket_span)

    # Candidate Group D: Balanced brace blocks
    in_str = False
    esc = False
    depth = 0
    start_idx = -1
    for idx, ch in enumerate(original_raw):
        if esc:
            esc = False
            continue
        if ch == "\\":
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if not in_str:
            if ch == "{":
                if depth == 0:
                    start_idx = idx
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0 and start_idx != -1:
                    block = original_raw[start_idx : idx + 1].strip()
                    if block not in candidates:
                        candidates.append(block)
                    start_idx = -1

    # Candidate Group E: Raw stripped and raw after stripping fence markers
    candidates.append(original_raw.strip())
    no_fences = re.sub(r"^```(?:json)?\s*|```\s*$", "", original_raw, flags=re.MULTILINE).strip()
    if no_fences not in candidates:
        candidates.append(no_fences)

    # ── Evaluate Candidates ──
    for cand in candidates:
        parsed = _try_parse_candidate(cand)
        if parsed is not None:
            return _sanitize_parsed_strings(parsed)

    # Fallback: bare action keyword (model returned "NO_TRADE" without JSON wrapper)
    upper_raw = original_raw.strip().upper()
    if upper_raw in ("NO_TRADE", "GO_LONG", "GO_SHORT"):
        return _sanitize_parsed_strings({"action": upper_raw, "confidence": 50})

    # Fallback: if we find a fenced block that looks like an exit plan, map to a default NO_TRADE verdict
    # This handles cases where the model outputs markdown with an exit plan instead of JSON.
    if "```" in original_raw:
        # Extract the content of the first fenced block (we already tried to parse it as JSON and failed)
        # We'll look for a block that contains "EXIT PLAN" and "Profit:"
        fenced_content_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", original_raw, flags=re.IGNORECASE)
        if fenced_content_match:
            fenced_content = fenced_content_match.group(1).strip()
            if "EXIT PLAN" in fenced_content and "Profit:" in fenced_content and "Stop:" in fenced_content and "Time:" in fenced_content:
                # Try to extract the numbers
                profit_match = re.search(r"Profit:\s*(\d+)%", fenced_content)
                stop_match = re.search(r"Stop:\s*(\d+)%", fenced_content)
                time_match = re.search(r"Time:\s*([^\n]+)", fenced_content)
                profit_pct = int(profit_match.group(1)) if profit_match else 50
                stop_pct = int(stop_match.group(1)) if stop_match else 150
                time_str = time_match.group(1).strip() if time_match else "Hold to expiry"
                # We don't have a schema to map to, so we return a generic NO_TRADE with confidence 50
                # The caller will have to handle the missing fields, but at least we avoid the exception.
                return _sanitize_parsed_strings({"action": "NO_TRADE", "confidence": 50})

    raise ValueError(f"JSON extract failed | Raw: {original_raw[:200]}")


def _repair_truncated_json(raw: str) -> dict | list:
    """
    Robust stack-based truncation recovery for JSON responses cut off mid-stream.
    Walks tokens/characters, tracks open strings, brackets, and braces,
    sanitizes raw control newlines, and appends necessary closing quotes and structural brackets/braces.
    """
    s = raw.strip()
    if not s:
        raise ValueError("Empty string for truncated JSON repair")

    first_brace = s.find("{")
    first_bracket = s.find("[")
    if first_brace == -1 and first_bracket == -1:
        raise ValueError("No JSON container start found")

    start_pos = first_brace if (first_brace != -1 and (first_bracket == -1 or first_brace < first_bracket)) else first_bracket
    s = s[start_pos:]

    # Sanitize literal unescaped raw newlines/tabs inside string values
    s = re.sub(r"[\r\n\t]+", " ", s)

    stack: list[str] = []
    in_string = False
    escape = False

    for char in s:
        if escape:
            escape = False
            continue
        if char == "\\":
            escape = True
            continue
        if char == '"':
            in_string = not in_string
            continue
        if not in_string:
            if char in ("{", "["):
                stack.append(char)
            elif char == "}":
                if stack and stack[-1] == "{":
                    stack.pop()
            elif char == "]":
                if stack and stack[-1] == "[":
                    stack.pop()

    patch = ""
    if in_string:
        patch += '"'

    s_patched = (s + patch).rstrip()
    s_patched = re.sub(r"[:,]\s*$", "", s_patched)

    stack = []
    in_string = False
    escape = False
    for char in s_patched:
        if escape:
            escape = False
            continue
        if char == "\\":
            escape = True
            continue
        if char == '"':
            in_string = not in_string
            continue
        if not in_string:
            if char in ("{", "["):
                stack.append(char)
            elif char == "}":
                if stack and stack[-1] == "{":
                    stack.pop()
            elif char == "]":
                if stack and stack[-1] == "[":
                    stack.pop()

    for container in reversed(stack):
        if container == "{":
            s_patched += "}"
        elif container == "[":
            s_patched += "]"

    try:
        return json.loads(s_patched, strict=False)
    except Exception:
        # Final fallback: replace any remaining unescaped control chars
        s_patched = re.sub(r"[\x00-\x1f\x7f]", " ", s_patched)
        return json.loads(s_patched, strict=False)


def _repair_inner_quotes(raw: str) -> str:
    """Fix unescaped double quotes inside JSON string values.

    LLMs sometimes produce: "rationale": "Sell 58000 "OTM" Call"
    This function walks the string, tracking whether we are inside a JSON
    string value, and escapes bare `"` characters that appear within values.
    """
    out: list[str] = []
    in_string = False
    i = 0
    n = len(raw)

    while i < n:
        ch = raw[i]

        if not in_string:
            out.append(ch)
            if ch == '"':
                in_string = True
            i += 1
            continue

        # Inside a string
        if ch == '\\':
            # Escaped character — copy both the backslash and next char as-is
            out.append(ch)
            if i + 1 < n:
                out.append(raw[i + 1])
                i += 2
            else:
                i += 1
            continue

        if ch == '"':
            # Is this the closing quote of the JSON string?
            # Look ahead: after the closing quote we expect , or } or ] or : or whitespace
            j = i + 1
            while j < n and raw[j] in ' \t\n\r':
                j += 1
            if j >= n or raw[j] in (',', '}', ']', ':'):
                # This looks like the real closing quote
                out.append(ch)
                in_string = False
                i += 1
                continue
            else:
                # This is an unescaped inner quote — escape it
                out.append('\\"')
                i += 1
                continue

        out.append(ch)
        i += 1

    return ''.join(out)


def _enforce_engine_alignment(
    result: LLMTradeVerdict,
    symbol: str,
    intel: dict,
) -> LLMTradeVerdict:
    """
    B2: Hard guard — LLM action MUST match engine bias.
    Direct direction flip (GO_LONG on a BEARISH engine, GO_SHORT on a BULLISH engine)
    → forced NO_TRADE with HIGH risk + explicit override reason.
    Downgrading to NO_TRADE is allowed; flipping is not.
    When LLM self-selects NO_TRADE despite engine having clear direction,
    annotate with the engine's conviction level so the user understands why
    the signal was suppressed.
    """
    from src.engine.verdict_sets import is_bearish, is_bullish

    vl = (intel or {}).get("verdict_label", "")
    engine_conf = (intel or {}).get("confidence", 0)
    engine_bias = "NEUTRAL"
    if is_bullish(vl):
        engine_bias = "BULLISH"
    elif is_bearish(vl):
        engine_bias = "BEARISH"

    if engine_bias == "NEUTRAL":
        return result  # engine itself has no direction — nothing to enforce

    action = result.action or "NO_TRADE"
    llm_bias = {"GO_LONG": "BULLISH", "GO_SHORT": "BEARISH", "NO_TRADE": "NEUTRAL"}.get(
        action, "NEUTRAL"
    )

    # Case 1: LLM flips direction against engine → force NO_TRADE with explicit reason
    if llm_bias != "NEUTRAL" and llm_bias != engine_bias:
        log.warning(
            "[llm] %s: engine/LLM direction conflict — engine=%s (%s), LLM=%s. "
            "Forcing NO_TRADE (LLM may not flip engine direction).",
            symbol,
            engine_bias,
            vl,
            action,
        )
        override_reason = (
            f"AI OVERRIDE BLOCKED: engine={engine_bias} ({vl} @ {engine_conf}%), "
            f"AI tried {action}. Direction flip not allowed — OI engine is authoritative."
        )
        update = {
            "action": "NO_TRADE",
            "instrument": "",
            "risk_rating": "HIGH",
            "thesis": override_reason,
        }
        return (
            result.model_copy(update=update)
            if hasattr(result, "model_copy")
            else result.copy(update=update)
        )

    # Case 2: LLM self-selects NO_TRADE despite engine having clear direction
    # Annotate with engine conviction so user understands the suppression
    if llm_bias == "NEUTRAL" and engine_bias != "NEUTRAL":
        existing_thesis = result.thesis or ""
        # Only annotate if thesis doesn't already explain the override
        if "override" not in existing_thesis.lower() and "conflict" not in existing_thesis.lower():
            override_note = (
                f"AI chose NO_TRADE despite engine={engine_bias} ({vl} @ {engine_conf}%). "
                f"AI reasoning: {existing_thesis or 'confidence insufficient'}"
            )
            update = {"thesis": override_note}
            result = (
                result.model_copy(update=update)
                if hasattr(result, "model_copy")
                else result.copy(update=update)
            )

    return result


def _sanitize_llm_verdict(
    result: LLMTradeVerdict,
    symbol: str,
    scan_context: dict,
) -> LLMTradeVerdict:
    """
    Post-process LLM verdict:
    1. Override symbol name in instrument field with the actual scanned symbol.
    2. Override expiry in instrument with the scan's expiry (nearest valid).
    3. Validate action/option-type consistency; downgrade to NO_TRADE on mismatch.
    """
    if result is None:
        return result

    # 1. Replace symbol in instrument string
    instr = result.instrument or ""
    # Strip any leading index name and replace with correct symbol
    for known in ("BANKNIFTY", "NIFTY", "NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"):
        if instr.upper().startswith(known) and known != symbol.upper():
            instr = symbol.upper() + instr[len(known) :]
            break

    # 2. Replace expiry token — find "DDMon" pattern and replace
    scan_expiry = scan_context.get("expiry") or ""  # "YYYY-MM-DD"
    if scan_expiry:
        try:
            from datetime import datetime as _dt

            exp_dt = _dt.strptime(scan_expiry, "%Y-%m-%d")
            exp_token = exp_dt.strftime("%d%b")
            # Remove any leading zero if day is single digit, e.g. "03Jul" -> "3Jul"
            if exp_token.startswith("0"):
                exp_token = exp_token[1:]
            instr = re.sub(r"\d{1,2}[A-Za-z]{3}", exp_token, instr)
        except Exception:
            pass

    # 3. Action / option-type consistency check
    # All four combos are valid in Indian markets:
    #   LONG+CE = buy call (bullish), LONG+PE = buy put (bearish)
    #   SHORT+CE = sell call (bearish), SHORT+PE = sell put (bullish)
    # No CE↔PE correction needed — the LLM chooses the correct instrument type.

    if hasattr(result, "model_copy"):
        result = result.model_copy(update={"instrument": instr})
    else:
        result = result.copy(update={"instrument": instr})

    # 4. Validate and correct entry_premium_range, stop_loss, target_1, target_2, risk_reward
    entry_range = result.entry_premium_range or ""
    action_upper = str(result.action or "").upper()
    is_no_trade = "NO_TRADE" in action_upper or "NEUTRAL" in action_upper
    is_action_long = "LONG" in action_upper or "BUY" in action_upper

    m = re.search(r"(\d+(?:\.\d+)?)\s*(CE|PE|FUT)", instr, re.IGNORECASE)

    if not is_no_trade and not m:
        log.warning("[llm] %s: Rejecting %s - could not parse instrument strike from '%s'", symbol, result.action, instr)
        update_fields = {
            "action": "NO_TRADE",
            "thesis": f"Rejected: Unparseable instrument '{instr}'. " + (result.thesis or ""),
            "signal_chain": f"Instrument parse failure for '{instr}'",
        }
        if hasattr(result, "model_copy"):
            return result.model_copy(update=update_fields)
        return result.copy(update=update_fields)

    if m:
        try:
            target_strike = float(m.group(1))
            target_opt = m.group(2).upper()
            option_rows = scan_context.get("option_rows") or []
            underlying = float(scan_context.get("underlying") or 0.0)

            # Find actual premium for this strike
            actual_premium = None
            if target_opt == "FUT":
                actual_premium = underlying
            else:
                from src.engine.trade_plan import get_option_premium
                scan_expiry = scan_context.get("expiry") or ""
                actual_premium = get_option_premium(symbol, scan_expiry, target_strike, target_opt, option_rows)

            # Reject non-chain strikes or missing premiums for actionable trades
            if not is_no_trade:
                if target_opt in ("CE", "PE"):
                    strike_in_chain = any(
                        abs(float(row.get("strike", 0)) - target_strike) < 0.01
                        for row in option_rows if isinstance(row, dict)
                    )
                    if not strike_in_chain or actual_premium is None or actual_premium <= 0:
                        log.warning(
                            "[llm] %s: Rejecting %s - strike %.1f %s not found in option chain or lacks valid quote",
                            symbol, result.action, target_strike, target_opt
                        )
                        update_fields = {
                            "action": "NO_TRADE",
                            "thesis": f"Rejected: Strike {target_strike} {target_opt} not in option chain or lacks valid quote. " + (result.thesis or ""),
                            "signal_chain": f"Strike {target_strike} {target_opt} missing/illiquid in option chain",
                        }
                        if hasattr(result, "model_copy"):
                            return result.model_copy(update=update_fields)
                        return result.copy(update=update_fields)

                if underlying <= 0:
                    log.warning("[llm] %s: Rejecting %s - missing underlying spot price", symbol, result.action)
                    update_fields = {
                        "action": "NO_TRADE",
                        "thesis": "Rejected: Missing valid underlying spot price. " + (result.thesis or ""),
                        "signal_chain": "Missing underlying spot price",
                    }
                    if hasattr(result, "model_copy"):
                        return result.model_copy(update=update_fields)
                    return result.copy(update=update_fields)

            if actual_premium and actual_premium > 0 and underlying > 0:
                # 1. Correct entry_premium_range if wildly off
                range_match = re.search(
                    r"(\d+(?:\.\d+)?)\s*[-–]\s*(\d+(?:\.\d+)?)", entry_range
                )
                corrected_range = entry_range
                if range_match:
                    llm_mid = (float(range_match.group(1)) + float(range_match.group(2))) / 2
                    if llm_mid > actual_premium * 3 or llm_mid < actual_premium / 3:
                        low = round(actual_premium * 0.9, 2)
                        high = round(actual_premium * 1.1, 2)
                        corrected_range = f"{low}-{high}"
                else:
                    low = round(actual_premium * 0.9, 2)
                    high = round(actual_premium * 1.1, 2)
                    corrected_range = f"{low}-{high}"

                # 2. Unconditionally recalculate Stop Loss, Target 1, Target 2 using code formula
                from src.engine.trade_plan import get_atr, convert_underlying_sl_to_premium
                from config.symbol_classes import get_strike_step
                atr = get_atr(scan_context)
                step = float(get_strike_step(symbol) or 1)

                if not is_no_trade:
                    bullish = is_action_long
                    side = "BUY"
                    if target_opt == "FUT":
                        side = "BUY" if bullish else "SELL"

                    if atr and atr > 0:
                        if bullish:
                            sl_underlying = underlying - 1.5 * atr
                            target_underlying_1 = underlying + 2.0 * atr
                            target_underlying_2 = underlying + 3.0 * atr
                        else:
                            sl_underlying = underlying + 1.5 * atr
                            target_underlying_1 = underlying - 2.0 * atr
                            target_underlying_2 = underlying - 3.0 * atr
                    else:
                        # Fallback to step-based if ATR is missing
                        if bullish:
                            sl_underlying = underlying - 2.0 * step
                            target_underlying_1 = underlying + 2.0 * step
                            target_underlying_2 = underlying + 4.0 * step
                        else:
                            sl_underlying = underlying + 2.0 * step
                            target_underlying_1 = underlying - 2.0 * step
                            target_underlying_2 = underlying - 4.0 * step

                    sl_premium, target_premium_1 = convert_underlying_sl_to_premium(
                        underlying, sl_underlying, target_underlying_1, actual_premium,
                        side, target_opt, target_strike, option_rows
                    )
                    _, target_premium_2 = convert_underlying_sl_to_premium(
                        underlying, sl_underlying, target_underlying_2, actual_premium,
                        side, target_opt, target_strike, option_rows
                    )

                    # Render formatted strings
                    if target_opt == "FUT":
                        stop_loss_str = f"Spot {sl_underlying:.2f}"
                        target_1_str = f"Spot {target_underlying_1:.2f}"
                        target_2_str = f"Spot {target_underlying_2:.2f}"
                    else:
                        stop_loss_str = f"Underlying {sl_underlying:.2f}"
                        target_1_str = f"Premium {target_premium_1:.2f}"
                        target_2_str = f"Premium {target_premium_2:.2f}"

                    rr_ratio = abs(target_underlying_1 - underlying) / max(0.01, abs(underlying - sl_underlying))
                    risk_reward_str = f"1:{rr_ratio:.1f}"

                    # Update the result fields
                    update_fields = {
                        "entry_premium_range": corrected_range,
                        "stop_loss": stop_loss_str,
                        "target_1": target_1_str,
                        "target_2": target_2_str,
                        "risk_reward": risk_reward_str,
                    }

                    if hasattr(result, "model_copy"):
                        result = result.model_copy(update=update_fields)
                    else:
                        result = result.copy(update=update_fields)

                    log.info(
                        "[llm] %s: Sanitized trade plan fields: SL=%s, T1=%s, T2=%s, RR=%s",
                        symbol, stop_loss_str, target_1_str, target_2_str, risk_reward_str
                    )
                else:
                    # For NO_TRADE, just update the entry_premium_range
                    if hasattr(result, "model_copy"):
                        result = result.model_copy(update={"entry_premium_range": corrected_range})
                    else:
                        result = result.copy(update={"entry_premium_range": corrected_range})
        except Exception as e:
            log.warning("[llm] Failed to sanitize and correct trade plan: %s", e)

    return result


def get_llm_verdict(
    symbol: str,
    intel_dict: dict,
    scan_context: dict,
    alerts: list[dict] | None = None,
    news_data: dict | None = None,
    open_trade: dict | None = None,
    trade_decision: dict | None = None,
) -> LLMTradeVerdict | None:
    """
    Generate a comprehensive AI trade verdict using all available market data.

    Phase 1: Deep context prompt feeding AI everything the bot knows.
    Executes with a 30-second timeout to prevent pipeline stalls.
    Supports in-memory caching to save tokens and prevent 429 quota exhaustion.
    """
    # Check cache first
    now = time.time()
    deadline = now + 90.0  # 90-second budget for the entire call
    scan_context = scan_context or {}
    current_underlying = float(scan_context.get("underlying") or 0.0)
    is_triggering = (
        trade_decision and "TRIGGERED" in str(trade_decision.get("status", "")).upper()
    )

    # Calculate DTE and store in scan_context
    # For MCX commodities, use futures_expiry (futures expire on a different schedule than options)
    _sym_base = symbol.upper().strip().split()[0]
    _is_mcx_sym = _sym_base in {"NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"}
    if _is_mcx_sym and scan_context.get("futures_expiry"):
        expiry_val = scan_context.get("futures_expiry")
    else:
        expiry_val = scan_context.get("expiry")
    dte = 7
    if expiry_val:
        try:
            from datetime import date
            from datetime import datetime as _dt

            today_ist = _dt.now(_IST).date()
            if "-" in expiry_val:
                exp_dt = _dt.strptime(expiry_val, "%Y-%m-%d").date()
                dte = (exp_dt - today_ist).days
        except Exception:
            pass
    scan_context["days_to_expiry"] = dte

    cached = _VERDICT_CACHE.get(symbol)
    
    # Hard maximum cache age: invalidate cache unconditionally after 2 hours
    # regardless of price/premium movement. This prevents stale verdicts from
    # being served indefinitely when all LLM providers fail.
    MAX_CACHE_AGE_SECONDS = 7200.0  # 2 hours
    if cached and (now - cached["timestamp"]) > MAX_CACHE_AGE_SECONDS:
        log.warning(
            "[llm] Cache for %s exceeded maximum age (%.1fs > %.1fs) — invalidating",
            symbol,
            now - cached["timestamp"],
            MAX_CACHE_AGE_SECONDS,
        )
        _VERDICT_CACHE.pop(symbol, None)
        cached = None

    if (
        not is_triggering
        and cached
        and current_underlying > 0
        and cached["underlying"] > 0
    ):
        time_elapsed = now - cached["timestamp"]
        price_moved_pct = (
            abs(current_underlying - cached["underlying"]) / cached["underlying"]
        )
        verdict_same = cached["verdict_label"] == intel_dict.get("verdict_label")
        confidence_same = cached["confidence"] == intel_dict.get("confidence")

        # DTE-aware TTL
        if dte <= 1:
            ttl = 300.0  # 5 min
        elif dte <= 3:
            ttl = 600.0  # 10 min
        else:
            ttl = 1800.0  # 30 min

        # Check premium moved pct
        prem_moved_pct = 0.0
        cached_prem = cached.get("entry_premium", 0.0)
        if cached_prem > 0:
            option_rows = scan_context.get("option_rows") or []
            current_prem = _get_option_premium_for_instrument(
                symbol,
                scan_context.get("expiry", ""),
                cached["verdict"].instrument,
                option_rows,
            )
            if current_prem:
                prem_moved_pct = abs(current_prem - cached_prem) / cached_prem

        if (
            time_elapsed < ttl
            and price_moved_pct < 0.002
            and prem_moved_pct < 0.10
            and verdict_same
            and confidence_same
        ):
            log.debug(
                "[llm] Reusing cached LLM verdict for %s (age: %.1fs)",
                symbol,
                time_elapsed,
            )
            return cached["verdict"]

    try:
        prompt = _build_deep_prompt(
            symbol,
            intel_dict,
            scan_context,
            alerts=alerts,
            news_data=news_data,
            open_trade=open_trade,
            trade_decision=trade_decision,
        )
        result = _call_llm_api(symbol, prompt, LLMTradeVerdict, deadline=deadline)
        if result:
            # Override symbol/expiry, validate action/option-type consistency
            result = _sanitize_llm_verdict(result, symbol, scan_context)
            # B2: Hard guard — engine direction is non-negotiable
            result = _enforce_engine_alignment(result, symbol, intel_dict)

            if result.action == "NO_TRADE":
                update_dict = {
                    "entry_premium_range": "N/A",
                    "stop_loss": "N/A",
                    "target_1": "N/A",
                    "target_2": "N/A",
                    "risk_reward": "N/A",
                }
                result = (
                    result.model_copy(update=update_dict)
                    if hasattr(result, "model_copy")
                    else result.copy(update=update_dict)
                )

            # Round echoed decimals (PCR 1.1156 → 1.12); keep multi-sentence thesis intact
            _clean_thesis = _round_echoed_numbers(
                result.thesis or "", runaway_word_cap=90
            )
            if _clean_thesis != (result.thesis or ""):
                result = (
                    result.model_copy(update={"thesis": _clean_thesis})
                    if hasattr(result, "model_copy")
                    else result.copy(update={"thesis": _clean_thesis})
                )

            # Store in cache with current premium
            entry_prem = 0.0
            if result.instrument:
                option_rows = scan_context.get("option_rows") or []
                opt_prem = _get_option_premium_for_instrument(
                    symbol,
                    scan_context.get("expiry", ""),
                    result.instrument,
                    option_rows,
                )
                if opt_prem:
                    entry_prem = opt_prem

            _VERDICT_CACHE[symbol] = {
                "timestamp": now,
                "verdict_label": intel_dict.get("verdict_label"),
                "confidence": intel_dict.get("confidence"),
                "underlying": current_underlying,
                "entry_premium": entry_prem,
                "verdict": result,
            }
        return result
    except ValueError as ve:
        log.info("[llm] %s", ve)
        return None
    except Exception as e:
        log.error("[llm] Unexpected error in get_llm_verdict for %s: %s", symbol, e)
        return None


def get_exit_advice(
    symbol: str,
    open_trade: dict,
    scan_context: dict,
    news_data: dict | None = None,
) -> LLMExitAdvice | None:
    """
    Phase 3: AI exit advisor for open trades.
    Returns dynamic SL/target adjustment recommendations.
    Supports in-memory caching to save tokens and prevent 429 quota exhaustion.
    """
    # Check cache first
    now = time.time()
    deadline = now + 90.0  # 90-second budget for the entire call
    current_underlying = float(scan_context.get("underlying") or 0.0)
    trade_id = open_trade.get("id")

    cached = _EXIT_CACHE.get(symbol)
    if (
        cached
        and trade_id == cached["trade_id"]
        and current_underlying > 0
        and cached["underlying"] > 0
    ):
        time_elapsed = now - cached["timestamp"]
        price_moved_pct = (
            abs(current_underlying - cached["underlying"]) / cached["underlying"]
        )

        # Cache is valid for 15 minutes if underlying price moved less than 0.2%
        if time_elapsed < 900.0 and price_moved_pct < 0.002:
            log.debug(
                "[llm] Reusing cached LLM exit advice for %s (age: %.1fs)",
                symbol,
                time_elapsed,
            )
            return cached["advice"]

    prompt = _build_exit_prompt(symbol, open_trade, scan_context, news_data)
    try:
        result = _call_llm_api(symbol, prompt, LLMExitAdvice, deadline=deadline)
        if result:
            _clean_reason = _round_echoed_numbers(
                result.reasoning or "", runaway_word_cap=60
            )
            if _clean_reason != (result.reasoning or ""):
                result = (
                    result.model_copy(update={"reasoning": _clean_reason})
                    if hasattr(result, "model_copy")
                    else result.copy(update={"reasoning": _clean_reason})
                )
            _EXIT_CACHE[symbol] = {
                "timestamp": now,
                "trade_id": trade_id,
                "underlying": current_underlying,
                "advice": result,
            }
        return result
    except Exception as e:
        log.error("[llm] Unexpected error in get_exit_advice for %s: %s", symbol, e)
        return None


def get_strategy_optimization_advice(
    trades: list[dict],
) -> LLMStrategyOptimization | None:
    """
    Review batch of closed trades to find systematic errors and suggest config tuning.
    'trades' should be a list of dicts from paper_trades or live_trades table.
    """
    if not trades:
        return None

    # Token-saving compression: Sym|Side|Verdict|Conf|PnL|Status
    summary_lines = []
    wins = []
    losses = []
    symbol_pnls = {}
    dow_pnls = {0: [], 1: [], 2: [], 3: [], 4: []}  # Mon-Fri

    for t in trades:
        pnl = round(float(t.get("pnl_rupees") or 0))
        # Abbreviate status
        status_map = {
            "CLOSED_SL": "SL",
            "CLOSED_TARGET": "TGT",
            "CLOSED_MANUAL": "MAN",
            "AI_CLOSE_EARLY": "AI_EX",
        }
        stat = status_map.get(t.get("status", ""), "??")

        line = f"{t.get('symbol')}|{t.get('side')}|{t.get('verdict_label')}|{t.get('confidence_score')}%|{pnl}|{stat}"
        summary_lines.append(line)

        # Aggregate risk metrics
        if pnl > 0:
            wins.append(pnl)
        elif pnl < 0:
            losses.append(pnl)

        # Symbol breakdown
        sym = t.get("symbol", "UNKNOWN")
        if sym not in symbol_pnls:
            symbol_pnls[sym] = []
        symbol_pnls[sym].append(pnl)

        # Day of week (if opened_at available)
        try:
            from datetime import datetime as _dt
            opened_str = str(t.get("opened_at") or "")
            if opened_str:
                dt = _dt.fromisoformat(opened_str.replace("Z", "+00:00"))
                dow = dt.weekday()
                if dow in dow_pnls:
                    dow_pnls[dow].append(pnl)
        except Exception:
            pass

    trade_data = "\n".join(summary_lines)

    # Calculate risk metrics
    avg_win = round(sum(wins) / len(wins)) if wins else 0
    avg_loss = round(sum(losses) / len(losses)) if losses else 0
    profit_factor = round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) != 0 else 0.0
    max_dd = round(min(losses)) if losses else 0

    # Day-of-week win rates
    dow_names = ["Mon", "Tue", "Wed", "Thu", "Fri"]
    dow_win_rates = {}
    for dow, pnls in dow_pnls.items():
        if pnls:
            win_count = sum(1 for p in pnls if p > 0)
            dow_win_rates[dow_names[dow]] = f"{win_count}/{len(pnls)} ({win_count*100//len(pnls)}%)"

    # Symbol win rates
    symbol_win_rates = {}
    for sym, pnls in symbol_pnls.items():
        if len(pnls) >= 3:
            win_count = sum(1 for p in pnls if p > 0)
            symbol_win_rates[sym] = f"{win_count}/{len(pnls)} ({win_count*100//len(pnls)}%)"

    # MCX margin cap
    mcx_symbols = [s for s in symbol_pnls.keys() if any(m in s.upper() for m in ["NATURALGAS", "CRUDEOIL", "GOLD", "SILVER"])]
    mcx_cap = 2 if mcx_symbols else 3

    prompt = f"""You are a Quantitative Strategy Optimizer. Review the following trade history summary to optimize the bot's risk and entry parameters.

TRADE HISTORY (Symbol|Side|Verdict|Conf|PnL|Status) — {len(trades)} trades:
{trade_data}

RISK METRICS (add before tuning):
• Max drawdown in period: ₹{max_dd:,} | Avg win: ₹{avg_win:,} | Avg loss: ₹{avg_loss:,} | Profit factor: {profit_factor}
• Win rate by day-of-week: {dow_win_rates}
• Win rate by symbol: {symbol_win_rates}

TARGET PARAMETERS TO TUNE:
- live_min_confidence_core (0-100): Entry threshold for safe trades.
- live_max_concurrent_positions (1-5): Risk limit.
- live_ai_decision_mode: 'advisory' (Human must confirm), 'boost_only' (AI promotes marginal setups), 'full' (AI can veto/approve).
- live_ai_min_confidence_boost (0-100): Bar for AI promotion.
- live_ai_min_confidence_veto (0-100): Bar for AI veto.

CONSTRAINTS:
• live_max_concurrent_positions effective cap: ₹600,000 combined margin.
• For MCX (NATURALGAS/CRUDEOIL/GOLD/SILVER): max concurrent positions ≤ {mcx_cap} due to higher per-lot margin.
• If profit_factor < 1.0: recommend reducing max_concurrent_positions by 1 before changing confidence thresholds.

INSTRUCTIONS:
1. Identify if specific symbols or verdicts (e.g. 'Short Covering') are consistently losing money — only if backed by ≥5 trades of that symbol/verdict in the data above. Fewer than 5 = insufficient sample, do not conclude a pattern.
2. If win rate is high (>80%) but PnL is low, suggest increasing max concurrent positions.
3. If confidence scores for losses are high (>90), suggest increasing the min_confidence threshold.
4. If AI decision mode is 'advisory' and performance is good, suggest 'boost_only'. If performance is poor, suggest 'full' or 'advisory' with higher veto.
5. Only propose a change for a parameter if the data above directly supports it. Leave unsupported parameters out of suggested_config_changes entirely — do not guess a value to fill every key.
6. Provide a JSON response with 'suggested_config_changes' mapping keys to new values.
7. Ensure suggested values are within reasonable bounds (e.g., confidence 0-100, positions 1-5).
"""

    deadline = time.time() + 60.0
    try:
        result = _call_llm_api(
            "portfolio", prompt, LLMStrategyOptimization, deadline=deadline,
            purpose="eod_review",
        )
        if result:
            log.info(
                "[llm] Portfolio optimization generated with %d suggestions",
                len(result.suggested_config_changes),
            )
        return result
    except Exception as e:
        log.error("[llm] Strategy optimization call failed: %s", e)
        return None


# ── Multi-Leg Strategy Verdict ──────────────────────────────────────────────

_LEG_SIDE_ALIASES = {
    "BUY": "BUY", "B": "BUY", "LONG": "BUY",
    "SELL": "SELL", "S": "SELL", "SHORT": "SELL", "WRITE": "SELL",
}
# (BUY count, SELL count) required per strategy
_REQUIRED_SIDE_COUNTS = {
    "IRON_CONDOR": (2, 2),
    "BEAR_CALL_SPREAD": (1, 1),
    "BULL_PUT_SPREAD": (1, 1),
    "SHORT_STRANGLE": (0, 2),
    "SHORT_STRADDLE": (0, 2),
}


def _normalize_leg_sides(strategy: str, sides: list) -> tuple[list[str] | None, str]:
    """Map leg side aliases to BUY/SELL and check per-strategy BUY/SELL counts.

    Returns (normalized_sides, "") when valid, else (None, reason).
    """
    norm = [_LEG_SIDE_ALIASES.get(str(s or "").strip().upper()) for s in sides]
    if None in norm:
        return None, f"unknown leg side(s) {sides}"
    need = _REQUIRED_SIDE_COUNTS.get(str(strategy or "").upper())
    if need and (norm.count("BUY"), norm.count("SELL")) != need:
        return None, f"requires {need[0]} BUY + {need[1]} SELL legs, got {norm.count('BUY')} BUY + {norm.count('SELL')} SELL"
    return norm, ""


def get_multileg_verdict(
    symbol: str,
    intel: dict,
    scan_context: dict,
    alerts: list[dict] | None = None,
    news_data: dict | None = None,
    open_books: list[dict] | None = None,
) -> "LLMMultiLegVerdict | None":
    """Get multi-leg strategy verdict from LLM.

    The LLM acts as an experienced options seller, selecting strategy type,
    legs, exit plan, and adjustment plan based on full option chain data.

    Falls back to None if LLM call fails — caller should handle gracefully.
    """
    from config.settings import DISABLE_LLM_ENRICHMENT
    if DISABLE_LLM_ENRICHMENT:
        return None

    from src.engine.multileg_llm_schema import LLMMultiLegVerdict
    from src.engine.multileg_llm_prompt import build_multileg_prompt

    # Input-hash cache for multileg verdicts (F6): 120s TTL
    now = time.time()
    cache_key = _multileg_verdict_cache_key(symbol, intel, scan_context, open_books)
    cached_ml = _MULTILEG_VERDICT_CACHE.get(cache_key)
    if cached_ml and (now - cached_ml["timestamp"]) < 120.0:
        log.debug("[llm-multileg] %s: Reusing cached multileg verdict (age: %.1fs)", symbol, now - cached_ml["timestamp"])
        return cached_ml["verdict"]

    if open_books is None:
        open_books = []
        try:
            from src.models.schema import get_open_books_for_symbol
            for mode in ("PAPER", "LIVE"):
                open_books.extend(get_open_books_for_symbol(symbol, trade_mode=mode))
        except Exception as e:
            log.warning("[llm-multileg] %s: could not load open books for prompt: %s", symbol, e)

    prompt = build_multileg_prompt(
        symbol=symbol,
        intel=intel,
        scan_context=scan_context,
        open_books=open_books,
        news_data=news_data,
    )

    deadline = time.time() + 90.0
    try:
        result = _call_llm_api(
            symbol, prompt, LLMMultiLegVerdict, deadline=deadline, purpose="live_verdict"
        )
        if result:
            base_sym = symbol.upper().split()[0] if symbol else ""
            is_mcx = symbol.upper() in ("NATURALGAS", "CRUDEOIL", "GOLD", "SILVER") or base_sym in ("NATURALGAS", "CRUDEOIL", "GOLD", "SILVER")
            strat = result.strategy_type
            legs = [l.model_copy() if hasattr(l, "model_copy") else copy.deepcopy(l) for l in result.legs]

            st_upper = str(strat or "").upper().strip()
            if st_upper in ("NO_TRADE", "NONE", "", "NULL"):
                strat = "NO_TRADE"
                legs = []
            else:
                # Validate legs count matches updated strategy constraints
                from config.multileg_strategies import STRATEGY_CONSTRAINTS
                constraints = STRATEGY_CONSTRAINTS.get(strat, {})
                min_legs = constraints.get("min_legs", 2)
                max_legs = constraints.get("max_legs", 6)

                if len(legs) < min_legs:
                    # If LLM returned 2 legs for IRON_CONDOR, inspect legs to reclassify accurately
                    if strat == "IRON_CONDOR" and len(legs) == 2:
                        opt_types = {str(getattr(l, "option_type", "")).upper() for l in legs}
                        leg_sides = [_LEG_SIDE_ALIASES.get(str(getattr(l, "side", "") or getattr(l, "action", "")).strip().upper()) for l in legs]

                        if opt_types == {"CE", "PE"} and leg_sides.count("SELL") == 2:
                            strat = "SHORT_STRANGLE"
                            log.info("[llm-multileg] %s: Reclassifying 2-leg IRON_CONDOR with CE+PE to SHORT_STRANGLE", symbol)
                        elif opt_types == {"CE"} and leg_sides.count("BUY") == 1 and leg_sides.count("SELL") == 1:
                            strat = "BEAR_CALL_SPREAD"
                            log.info("[llm-multileg] %s: Reclassifying 2-leg IRON_CONDOR with CE credit spread to BEAR_CALL_SPREAD", symbol)
                        elif opt_types == {"PE"} and leg_sides.count("BUY") == 1 and leg_sides.count("SELL") == 1:
                            strat = "BULL_PUT_SPREAD"
                            log.info("[llm-multileg] %s: Reclassifying 2-leg IRON_CONDOR with PE credit spread to BULL_PUT_SPREAD", symbol)
                        else:
                            log.warning(
                                "[llm-multileg] %s: 2-leg IRON_CONDOR with opt_types=%s, sides=%s is not a valid spread/strangle — defaulting to NO_TRADE",
                                symbol, opt_types, leg_sides,
                            )
                            strat = "NO_TRADE"
                            legs = []

                        if strat != "NO_TRADE":
                            constraints = STRATEGY_CONSTRAINTS.get(strat, {})
                            min_legs = constraints.get("min_legs", 2)
                            max_legs = constraints.get("max_legs", 2)
                    else:
                        log.warning(
                            "[llm-multileg] %s: %s requires %d+ legs, got %d — invalid verdict, defaulting to NO_TRADE",
                            symbol, strat, min_legs, len(legs),
                        )
                        strat = "NO_TRADE"
                        legs = []
                elif len(legs) > max_legs:
                    log.warning(
                        "[llm-multileg] %s: %s allows max %d legs, got %d — truncating",
                        symbol, strat, max_legs, len(legs),
                    )
                    legs = legs[:max_legs]

                # For Strangles & Straddles, ensure both CE and PE are present
                if strat in ("SHORT_STRANGLE", "SHORT_STRADDLE", "LONG_STRANGLE", "LONG_STRADDLE") and len(legs) == 2:
                    opt_types = {str(getattr(l, "option_type", "")).upper() for l in legs}
                    if opt_types != {"CE", "PE"}:
                        log.warning(
                            "[llm-multileg] %s: %s requires 1 CE and 1 PE leg, got %s — invalid, defaulting to NO_TRADE",
                            symbol, strat, opt_types,
                        )
                        strat = "NO_TRADE"
                        legs = []

                # Normalize side aliases; unknown sides or wrong BUY/SELL mix → NO_TRADE (never coerce to SELL)
                sides, side_err = _normalize_leg_sides(strat, [getattr(l, "side", None) for l in legs])
                if sides is not None and constraints.get("all_sell", False) and "BUY" in sides:
                    sides, side_err = None, "all-SELL strategy contains BUY leg"
                if strat != "NO_TRADE" and sides is None:
                    log.warning(
                        "[llm-multileg] %s: %s invalid leg sides (%s) — defaulting to NO_TRADE",
                        symbol, strat, side_err,
                    )
                    strat = "NO_TRADE"
                    legs = []
                else:
                    updated_legs = []
                    for leg, side in zip(legs, sides or []):
                        if hasattr(leg, "model_copy"):
                            updated_legs.append(leg.model_copy(update={"side": side}))
                        else:
                            leg.side = side
                            updated_legs.append(leg)
                    legs = updated_legs

                # Validate that all legs exist with valid liquidity in option_rows
                option_rows = scan_context.get("option_rows") or []
                if option_rows and legs and strat != "NO_TRADE":
                    illiquid_issues = []
                    for leg_idx, leg in enumerate(legs, 1):
                        tgt_strike = float(getattr(leg, "strike", 0) or 0)
                        tgt_type = str(getattr(leg, "option_type", "")).upper()
                        matched_row = None
                        for row in option_rows:
                            r_strike = float(row.get("strike") or 0)
                            r_type = str(row.get("option_type") or "").upper()
                            if abs(r_strike - tgt_strike) < 0.01 and r_type == tgt_type:
                                matched_row = row
                                break
                        if not matched_row:
                            illiquid_issues.append(f"Leg #{leg_idx} ({tgt_strike} {tgt_type}): strike not found in option chain")
                        else:
                            oi = float(matched_row.get("oi") or 0)
                            vol = float(matched_row.get("volume") or 0)
                            ltp = float(matched_row.get("ltp") or 0)
                            bid = float(matched_row.get("bid") or 0)
                            ask = float(matched_row.get("ask") or 0)
                            if oi <= 0 and vol <= 0 and (bid <= 0 or ask <= 0) and ltp <= 0:
                                illiquid_issues.append(f"Leg #{leg_idx} ({tgt_strike} {tgt_type}): 0 OI and no market depth")

                    if illiquid_issues:
                        log.warning(
                            "[llm-multileg] %s: Multi-leg verdict contains unavailable/invalid legs %s — discarding to NO_TRADE",
                            symbol, illiquid_issues,
                        )
                        strat = "NO_TRADE"
                        legs = []

            # Direction lock for directional multileg strategies against canonical engine bias
            from src.engine.verdict_sets import is_bearish, is_bullish
            from config.multileg_strategies import is_bearish_strategy, is_bullish_strategy
            vl = (intel or {}).get("verdict_label", "")
            engine_conf = int((intel or {}).get("confidence", 0))
            if is_bullish(vl) and is_bearish_strategy(strat):
                log.warning(
                    "[llm-multileg] %s: Direction conflict — engine is Bullish (%s) but LLM proposed %s. Defaulting to NO_TRADE.",
                    symbol, vl, strat
                )
                strat = "NO_TRADE"
                legs = []
            elif is_bearish(vl) and is_bullish_strategy(strat):
                log.warning(
                    "[llm-multileg] %s: Direction conflict — engine is Bearish (%s) but LLM proposed %s. Defaulting to NO_TRADE.",
                    symbol, vl, strat
                )
                strat = "NO_TRADE"
                legs = []

            llm_conf = int(getattr(result, "confidence", 0) or 0)
            is_nondirectional = str(strat or "").upper().strip() in ("IRON_CONDOR", "SHORT_STRANGLE", "SHORT_STRADDLE")
            if is_nondirectional:
                final_conf = llm_conf
            elif engine_conf > 0 and llm_conf > 0:
                final_conf = min(llm_conf, engine_conf)
            else:
                final_conf = llm_conf

            if hasattr(result, "model_copy"):
                result = result.model_copy(update={"strategy_type": strat, "legs": legs, "confidence": final_conf})
            else:
                result.strategy_type = strat
                result.legs = legs
                result.confidence = final_conf

            log.info(
                "[llm-multileg] %s: %s with %d legs, net premium ₹%.1f, confidence %d%%",
                symbol, result.strategy_type, len(result.legs),
                result.net_premium, result.confidence,
            )

            # Store in multileg verdict cache (F6)
            _MULTILEG_VERDICT_CACHE[cache_key] = {
                "timestamp": now,
                "verdict": result,
            }

        return result
    except Exception as e:
        log.error("[llm-multileg] %s: Multi-leg verdict call failed: %s", symbol, e)
        return None


def _multileg_verdict_cache_key(
    symbol: str,
    intel: dict,
    scan_context: dict,
    open_books: list[dict] | None,
) -> str:
    """Return a stable cache key for multileg verdict inputs."""
    import hashlib
    import json

    payload = {
        "symbol": symbol,
        "intel": intel,
        "scan_context": scan_context,
        "open_books_count": len(open_books or []),
    }
    try:
        raw = json.dumps(payload, sort_keys=True, default=str)
    except Exception:
        raw = str(payload)
    return hashlib.sha256(raw.encode()).hexdigest()


def get_multileg_exit_advice(
    symbol: str,
    book: dict,
    legs: list[dict],
    scan_context: dict,
    intel: dict,
) -> dict | None:
    """Get exit/adjustment advice for an open multi-leg book.

    Returns a dict with action (HOLD/ADJUST/CLOSE), reasoning, and
    adjustment details if applicable.
    """
    from config.settings import DISABLE_LLM_ENRICHMENT
    if DISABLE_LLM_ENRICHMENT:
        return None

    try:
        from src.engine.multileg_llm_prompt import build_multileg_exit_prompt
        from src.engine.multileg_llm_schema import LLMMultiLegExit

        prompt = build_multileg_exit_prompt(
            symbol=symbol,
            book=book,
            legs=legs,
            scan_context=scan_context,
            intel=intel,
        )

        deadline = time.time() + 75.0
        result = _call_llm_api(
            symbol, prompt, LLMMultiLegExit, deadline=deadline, purpose="live_verdict"
        )
        if result and hasattr(result, "model_dump"):
            return result.model_dump()
        elif isinstance(result, dict):
            return result
        return None
    except Exception as e:
        log.error("[llm-multileg] %s: Exit advice call failed: %s", symbol, e)
        return None
