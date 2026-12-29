"""LLM BUY-only thesis & red-flag veto wrapper reusing `call_llm_api` transport ONLY.

Invariants (§13):
- Applies to BUY candidates ONLY — never to stops, exits, or trims.
- Never invokes F&O `_enforce_engine_alignment` or options-analyst system prompts.
- Fail-open on LLM outage/parse failure: returns `ALLOW` with `thesis=None, degraded=True`
  so a flaky free LLM endpoint never silently freezes the deterministic engine.
- Only an explicit, schema-valid `VETO` blocks a BUY and triggers `invest_vetoes` cooldown.
"""

from __future__ import annotations

import logging
import time
from datetime import date
from typing import Any, Callable, Literal

from pydantic import BaseModel, Field

from src.invest.core.types import VetoReason
from src.invest.data.interfaces import NewsSource

log = logging.getLogger("invest.core.thesis")

INVEST_THESIS_SYSTEM_PROMPT = (
    "You are a long-term Indian equity and mutual fund risk reviewer. "
    "You evaluate a deterministic BUY candidate ONLY for material red flags "
    "(governance fraud, regulatory action, earnings manipulation, material litigation, "
    "or fund manager/mandate change). "
    "You MUST return ONLY a valid JSON object matching InvestThesisVerdict with keys: "
    "decision ('ALLOW' or 'VETO'), thesis (2-3 concise sentences citing only supplied facts), "
    "veto_reason (one of governance_fraud, regulatory_action, earnings_quality, "
    "pending_litigation, manager_mandate_change, other, or null when ALLOW), "
    "red_flags (list of strings), confidence (0-100 integer). "
    "Default to 'ALLOW' unless supplied headlines or metrics show concrete red flags. "
    "Never invent figures, dates, or events. Do not output markdown fences or prose."
)


class InvestThesisVerdict(BaseModel):
    """Structured ALLOW / VETO verdict for an Investments module BUY candidate."""

    decision: Literal["ALLOW", "VETO"] = "ALLOW"
    thesis: str = Field(default="", max_length=600)
    veto_reason: VetoReason | None = None
    red_flags: list[str] = Field(default_factory=list)
    confidence: int = Field(default=0, ge=0, le=100)
    degraded: bool = False


def build_thesis_prompt(
    book: str,
    instrument: str,
    rule: str,
    metrics: dict[str, Any],
    headlines: list[str],
) -> str:
    metric_lines = "\n".join(f"- {k}: {v}" for k, v in sorted(metrics.items()))
    news_block = "\n".join(f"- {h}" for h in headlines) if headlines else "- (no recent headlines available)"
    return (
        f"Book: {book.upper()}\n"
        f"BUY Candidate: {instrument}\n"
        f"Triggered Rule: {rule}\n"
        f"Deterministic Metrics:\n{metric_lines}\n"
        f"Recent Headlines:\n{news_block}\n"
        "Output ONLY JSON matching InvestThesisVerdict."
    )


def _default_transport_call(instrument: str, prompt: str, timeout_s: float = 25.0) -> BaseModel | None:
    from src.engine.llm_enrichment import call_llm_api

    return call_llm_api(
        symbol=instrument,
        prompt=prompt,
        response_schema=InvestThesisVerdict,
        deadline=time.time() + max(5.0, timeout_s),
        purpose="invest_thesis",
        system_prompt_override=INVEST_THESIS_SYSTEM_PROMPT,
    )


def evaluate_buy_thesis(
    book: str,
    instrument: str,
    rule: str,
    metrics: dict[str, Any],
    *,
    as_of: date,
    news_source: NewsSource | None = None,
    llm_fn: Callable[[str, str], BaseModel | dict[str, Any] | None] | None = None,
    timeout_s: float = 25.0,
) -> InvestThesisVerdict:
    """Evaluate a final BUY candidate for thesis & red-flag veto (fail-open on LLM outage)."""
    headlines: list[str] = []
    if news_source is not None:
        try:
            headlines = news_source.get_headlines(instrument, as_of=as_of, limit=5) or []
        except Exception as exc:
            log.warning("News lookup failed for %s: %s", instrument, exc)

    prompt = build_thesis_prompt(book, instrument, rule, metrics, headlines)
    caller = llm_fn or (lambda sym, pr: _default_transport_call(sym, pr, timeout_s=timeout_s))

    try:
        raw = caller(instrument, prompt)
    except Exception as exc:
        log.warning("Invest thesis LLM transport failed for %s (%s) — failing open ALLOW", instrument, exc)
        return InvestThesisVerdict(decision="ALLOW", thesis="", degraded=True)

    if raw is None:
        return InvestThesisVerdict(decision="ALLOW", thesis="", degraded=True)

    try:
        if isinstance(raw, InvestThesisVerdict):
            verdict = raw
        elif isinstance(raw, BaseModel):
            verdict = InvestThesisVerdict.model_validate(raw.model_dump())
        elif isinstance(raw, dict):
            verdict = InvestThesisVerdict.model_validate(raw)
        else:
            return InvestThesisVerdict(decision="ALLOW", thesis="", degraded=True)
    except Exception as exc:
        log.warning("Invest thesis validation failed for %s (%s) — failing open ALLOW", instrument, exc)
        return InvestThesisVerdict(decision="ALLOW", thesis="", degraded=True)

    if verdict.decision == "VETO" and verdict.veto_reason is None:
        return verdict.model_copy(update={"veto_reason": VetoReason.OTHER})
    return verdict
