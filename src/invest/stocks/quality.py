"""Point-in-time fundamental quality gate (§6.2)."""

from __future__ import annotations

from datetime import date
from typing import Any

from src.invest.stocks.types import CompanyKind, FundamentalSnapshot


def evaluate_quality_gate(
    snap: FundamentalSnapshot | None,
    as_of: date,
    cfg: dict[str, Any],
) -> tuple[bool, str]:
    """Evaluate quality gate strictly from `filing_date <= as_of` (fail-closed)."""
    if snap is None:
        return False, "missing_fundamentals"
    if snap.filing_date > as_of:
        return False, "not_yet_filed"

    if snap.kind == CompanyKind.NON_FINANCIAL:
        min_roce = float(cfg.get("min_roce_3y_pct", 15.0))
        max_de = float(cfg.get("max_debt_to_equity", 1.0))
        if snap.roce_3y_avg_pct is None or snap.roce_3y_avg_pct <= min_roce:
            return False, "roce_below_floor"
        if snap.debt_to_equity is None or snap.debt_to_equity >= max_de:
            return False, "de_above_cap"
        if snap.ocf_last_3y is None or len(snap.ocf_last_3y) < 3 or any(x <= 0 for x in snap.ocf_last_3y):
            return False, "ocf_not_positive_3y"
        if snap.pat_cagr_3y_pct is None or snap.pat_cagr_3y_pct <= 0:
            return False, "pat_cagr_non_positive"
        if snap.ttm_eps is None or snap.ttm_eps <= 0:
            return False, "ttm_eps_non_positive"
        return True, "non_financial_pass"

    if snap.kind == CompanyKind.BANK_NBFC:
        min_roa = float(cfg.get("bank_min_roa_pct", 1.0))
        max_gnpa = float(cfg.get("bank_max_gnpa_pct", 5.0))
        max_nnpa = float(cfg.get("bank_max_nnpa_pct", 2.0))
        if snap.roa_pct is None or snap.roa_pct < min_roa:
            return False, "bank_roa_below_floor"
        if snap.gnpa_pct is None or snap.gnpa_pct > max_gnpa:
            return False, "bank_gnpa_above_cap"
        if snap.nnpa_pct is None or snap.nnpa_pct > max_nnpa:
            return False, "bank_nnpa_above_cap"
        return True, "bank_nbfc_pass"

    if snap.kind == CompanyKind.OTHER_FINANCIAL:
        min_roe = float(cfg.get("other_fin_min_roe_3y_pct", 15.0))
        if snap.roe_3y_avg_pct is None or snap.roe_3y_avg_pct < min_roe:
            return False, "other_fin_roe_below_floor"
        return True, "other_financial_pass"

    return False, "unknown_company_kind"
