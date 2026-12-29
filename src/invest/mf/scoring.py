"""MF universe eligibility filters, momentum calculation, and fund ranking."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from src.invest.core.types import MFSchemeMeta, NavPoint
from src.invest.data.interfaces import MFNavSource


@dataclass(frozen=True)
class RankedFund:
    meta: MFSchemeMeta
    score: float
    return_6m: float
    return_1y: float
    consistency: float
    downside_capture: float


def _trailing_return(points: list[NavPoint], trading_days: int) -> float | None:
    if len(points) <= trading_days or points[-trading_days - 1].nav <= 0:
        return None
    return (points[-1].nav / points[-trading_days - 1].nav) - 1.0


def compute_momentum_score(points: list[NavPoint]) -> float | None:
    """Average of 3M (63d), 6M (126d), and 12M (252d) trailing returns."""
    r3 = _trailing_return(points, 63)
    r6 = _trailing_return(points, 126)
    r12 = _trailing_return(points, 252)
    if r3 is None or r6 is None or r12 is None:
        return None
    return (r3 + r6 + r12) / 3.0


def filter_eligible_funds(
    schemes: list[MFSchemeMeta],
    as_of: date,
    cfg: dict[str, Any],
) -> list[MFSchemeMeta]:
    """Apply age, AUM, direct-growth, and manager-tenure filters (index exempt from tenure)."""
    min_age_days = float(cfg.get("min_fund_age_years", 3.0)) * 365.25
    min_aum = float(cfg.get("min_aum_cr", 1000.0))
    min_small_aum = float(cfg.get("min_small_cap_aum_cr", 2000.0))
    min_tenure_days = float(cfg.get("min_manager_tenure_years", 2.0)) * 365.25

    eligible: list[MFSchemeMeta] = []
    for s in schemes:
        if not s.is_direct_growth:
            continue
        if (as_of - s.inception_date).days < min_age_days:
            continue
        req_aum = min_small_aum if s.category == "SMALL_CAP" else min_aum
        if s.aum_cr < req_aum:
            continue
        if not s.is_index:
            if s.manager_since is None or (as_of - s.manager_since).days < min_tenure_days:
                continue
        eligible.append(s)
    return eligible


def _rolling_1y_returns(points: list[NavPoint], window: int = 252, step: int = 21) -> list[float]:
    vals: list[float] = []
    for end in range(len(points) - 1, window - 1, -step):
        base = points[end - window].nav
        if base > 0:
            vals.append((points[end].nav / base) - 1.0)
    return vals[:36]


def _downside_capture(fund_pts: list[NavPoint], bench_pts: list[NavPoint]) -> float:
    bench_map = {p.nav_date: p.nav for p in bench_pts}
    pairs = [(p.nav, bench_map[p.nav_date]) for p in fund_pts if p.nav_date in bench_map]
    if len(pairs) < 25:
        return 1.0
    fund_neg_sum = 0.0
    bench_neg_sum = 0.0
    for idx in range(1, len(pairs)):
        f0, b0 = pairs[idx - 1]
        f1, b1 = pairs[idx]
        if f0 <= 0 or b0 <= 0:
            continue
        br = (b1 / b0) - 1.0
        if br < 0:
            fr = (f1 / f0) - 1.0
            fund_neg_sum += fr
            bench_neg_sum += br
    if bench_neg_sum == 0:
        return 1.0
    return fund_neg_sum / bench_neg_sum


def _rank_norm(values: list[float], higher_is_better: bool = True) -> list[float]:
    n = len(values)
    if n <= 1:
        return [1.0] * n
    order = sorted(range(n), key=lambda i: values[i], reverse=not higher_is_better)
    out = [0.0] * n
    for pos, orig_idx in enumerate(order):
        out[orig_idx] = pos / (n - 1)
    return out


def rank_funds_in_category(
    category: str,
    schemes: list[MFSchemeMeta],
    nav_source: MFNavSource,
    benchmark_navs: list[NavPoint],
    as_of: date,
    weights: dict[str, float] | None = None,
) -> list[RankedFund]:
    """Rank eligible schemes inside one category (or group pool)."""
    w = weights or {"consistency": 0.40, "downside_capture": 0.25, "return_6m": 0.20, "expense_ratio": 0.15}
    pool = [s for s in schemes if s.category == category]
    if not pool:
        return []

    raw_rows: list[tuple[MFSchemeMeta, list[NavPoint], float, float]] = []
    for s in pool:
        pts = nav_source.get_nav_history(s.scheme_code, as_of=as_of)
        if len(pts) < 130:
            continue
        r6 = _trailing_return(pts, 126) or 0.0
        r1y = _trailing_return(pts, 252) or 0.0
        raw_rows.append((s, pts, r6, r1y))

    if not raw_rows:
        return []

    # Index / Gold-only pool ranks on tracking error + expense ratio
    if all(s.is_index for s, _, _, _ in raw_rows):
        te_scores = _rank_norm([s.tracking_error_pct for s, _, _, _ in raw_rows], higher_is_better=False)
        ter_scores = _rank_norm([s.expense_ratio_pct for s, _, _, _ in raw_rows], higher_is_better=False)
        ranked = [
            RankedFund(
                meta=s,
                score=round(0.5 * te_scores[i] + 0.5 * ter_scores[i], 6),
                return_6m=r6,
                return_1y=r1y,
                consistency=1.0,
                downside_capture=1.0,
            )
            for i, (s, _, r6, r1y) in enumerate(raw_rows)
        ]
        return sorted(ranked, key=lambda r: r.score, reverse=True)

    rolling_by_fund = [_rolling_1y_returns(pts) for _, pts, _, _ in raw_rows]
    max_len = max((len(x) for x in rolling_by_fund), default=0)
    medians: list[float] = []
    for idx in range(max_len):
        col = sorted(x[idx] for x in rolling_by_fund if idx < len(x))
        medians.append(col[len(col) // 2])

    consistencies: list[float] = []
    for rlist in rolling_by_fund:
        if not rlist:
            consistencies.append(0.5)
        else:
            wins = sum(1 for i, val in enumerate(rlist) if i < len(medians) and val >= medians[i])
            consistencies.append(wins / len(rlist))

    dcap_raw = [_downside_capture(pts, benchmark_navs) for _, pts, _, _ in raw_rows]
    r6_scores = _rank_norm([r6 for _, _, r6, _ in raw_rows], higher_is_better=True)
    dcap_scores = _rank_norm(dcap_raw, higher_is_better=False)
    ter_scores = _rank_norm([s.expense_ratio_pct for s, _, _, _ in raw_rows], higher_is_better=False)

    w_c = float(w.get("consistency", 0.40))
    w_d = float(w.get("downside_capture", 0.25))
    w_r = float(w.get("return_6m", 0.20))
    w_e = float(w.get("expense_ratio", 0.15))

    ranked = [
        RankedFund(
            meta=s,
            score=round(
                w_c * consistencies[i]
                + w_d * dcap_scores[i]
                + w_r * r6_scores[i]
                + w_e * ter_scores[i],
                6,
            ),
            return_6m=r6,
            return_1y=r1y,
            consistency=consistencies[i],
            downside_capture=dcap_raw[i],
        )
        for i, (s, _, r6, r1y) in enumerate(raw_rows)
    ]
    return sorted(ranked, key=lambda r: r.score, reverse=True)
