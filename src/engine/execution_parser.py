"""Strict LLM Execution Parser.

Validates multi-leg options execution proposals from LLM outputs to guarantee
leg count, strike bounds, option types, and leg action validity prior to trade instantiation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ParsedExecution:
    is_valid: bool
    rejection_reason: str = ""
    strategy: str = ""
    action: str = ""
    legs: list[dict[str, Any]] = field(default_factory=list)
    net_credit: float = 0.0
    max_risk: float = 0.0
    max_loss: float = 0.0


def parse_llm_execution(raw_response: dict[str, Any] | str | None, underlying: float = 0.0) -> ParsedExecution:
    """Parse and strictly validate raw LLM response dict or JSON string for execution proposal."""
    if isinstance(raw_response, str):
        try:
            from src.engine.llm_enrichment import _extract_json
            extracted = _extract_json(raw_response)
            if isinstance(extracted, dict):
                raw_response = extracted
            else:
                return ParsedExecution(is_valid=False, rejection_reason="Invalid response format: payload did not extract to a dict")
        except Exception as exc:
            return ParsedExecution(is_valid=False, rejection_reason=f"Failed to parse response JSON: {exc}")

    if not isinstance(raw_response, dict):
        return ParsedExecution(is_valid=False, rejection_reason="Invalid response format: payload is not a dict")

    strategy = str(raw_response.get("strategy") or raw_response.get("proposed_strategy") or raw_response.get("strategy_type") or "").upper()
    action = str(raw_response.get("action") or "").upper()
    raw_legs = raw_response.get("legs")

    if not isinstance(raw_legs, list) or len(raw_legs) < 1 or len(raw_legs) > 6:
        return ParsedExecution(
            is_valid=False,
            rejection_reason=f"Invalid leg count: expected 1-6 legs, got {len(raw_legs) if isinstance(raw_legs, list) else 0}",
            strategy=strategy,
            action=action,
        )

    validated_legs: list[dict[str, Any]] = []

    for i, leg in enumerate(raw_legs, 1):
        if not isinstance(leg, dict):
            return ParsedExecution(
                is_valid=False,
                rejection_reason=f"Invalid leg #{i}: leg is not an object",
                strategy=strategy,
                action=action,
            )

        leg_action = str(leg.get("action") or leg.get("side") or "").upper()
        if leg_action not in {"BUY", "SELL"}:
            return ParsedExecution(
                is_valid=False,
                rejection_reason=f"Invalid leg action for leg #{i}: {leg.get('action') or leg.get('side')}",
                strategy=strategy,
                action=action,
            )

        option_type = str(leg.get("option_type") or leg.get("type") or "").upper()
        if option_type not in {"CE", "PE"}:
            return ParsedExecution(
                is_valid=False,
                rejection_reason=f"Invalid option type for leg #{i}: {leg.get('option_type') or leg.get('type')}",
                strategy=strategy,
                action=action,
            )

        try:
            strike = float(leg.get("strike", 0))
        except (ValueError, TypeError):
            strike = 0.0

        if strike <= 0:
            return ParsedExecution(
                is_valid=False,
                rejection_reason=f"Invalid strike for leg #{i}: {leg.get('strike')}",
                strategy=strategy,
                action=action,
            )

        raw_ratio = leg.get("ratio")
        if raw_ratio is None:
            raw_ratio = leg.get("lots", 1)
        try:
            ratio = int(raw_ratio)
        except (ValueError, TypeError):
            ratio = 1

        if ratio <= 0:
            return ParsedExecution(
                is_valid=False,
                rejection_reason=f"Invalid ratio for leg #{i}: {raw_ratio}",
                strategy=strategy,
                action=action,
            )

        raw_entry_prem = leg.get("entry_premium")
        if raw_entry_prem is None:
            raw_entry_prem = leg.get("premium", 0.0)
        try:
            entry_premium = float(raw_entry_prem or 0.0)
        except (ValueError, TypeError):
            entry_premium = 0.0

        try:
            delta = float(leg.get("delta") or 0.0)
        except (ValueError, TypeError):
            delta = 0.0

        leg_dict: dict[str, Any] = {
            "action": leg_action,
            "side": leg_action,
            "strike": strike,
            "option_type": option_type,
            "ratio": ratio,
            "entry_premium": max(0.0, entry_premium),
            "delta": delta,
        }
        leg_expiry = leg.get("expiry")
        if leg_expiry:
            leg_dict["expiry"] = str(leg_expiry).strip()
        validated_legs.append(leg_dict)

    raw_net_credit = raw_response.get("net_credit")
    if raw_net_credit is None:
        raw_net_credit = raw_response.get("net_premium", 0.0)
    try:
        net_credit = float(raw_net_credit or 0.0)
    except (ValueError, TypeError):
        net_credit = 0.0

    raw_risk = raw_response.get("max_risk")
    if raw_risk is None:
        raw_risk = raw_response.get("max_loss", 0.0)
    try:
        max_risk = float(raw_risk or 0.0)
    except (ValueError, TypeError):
        max_risk = 0.0

    return ParsedExecution(
        is_valid=True,
        rejection_reason="",
        strategy=strategy,
        action=action,
        legs=validated_legs,
        net_credit=net_credit,
        max_risk=max_risk,
        max_loss=max_risk,
    )
