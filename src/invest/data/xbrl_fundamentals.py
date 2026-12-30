"""Primary Regulation 33 XBRL fundamentals parser & PIT aggregator.

Supports `nse-xbrl-parser` when installed and falls back cleanly to direct `lxml`
tag extraction for offline/test XML parsing without network downloads.

IMPORTANT HONESTY NOTE:
- Single quarterly Reg 33 filings usually do NOT carry 3Y average ROCE, 3Y annual OCF,
  or 3Y PAT CAGR directly. Those require aggregating multiple annual/quarterly filings
  stored in `data/invest/xbrl/{SYMBOL}/manifest.json`.
- Missing fields stay `None` (never defaulted to `0.0`).
- Zero-valued real facts (e.g. `NetNPA = 0.0`) are preserved properly (never skipped
  by Python `or` truthiness chaining).
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from lxml import etree

from config.settings import DATA_DIR
from src.invest.stocks.types import CompanyKind, FundamentalSnapshot

log = logging.getLogger("invest.data.xbrl")
DEFAULT_XBRL_DIR = DATA_DIR / "invest" / "xbrl"

_TAG_ALIASES: dict[str, tuple[str, ...]] = {
    "revenue": ("RevenueFromOperations", "IncomeFromOperations", "InterestEarned"),
    "pbt": ("ProfitBeforeTax", "ProfitLossBeforeTax"),
    "pat": (
        "ProfitLossForPeriod",
        "ProfitLossForThePeriod",
        "ProfitLossFromContinuingOperations",
    ),
    "finance_costs": ("FinanceCosts",),
    "eps_basic": (
        "BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations",
        "BasicEarningsLossPerShare",
        "BasicEarningsLossPerShareContinuingOperations",
        "BasicEarningsPerShareAfterExtraordinaryItems",
        "BasicEPS",
    ),
    "equity_capital": ("PaidUpValueOfEquityShareCapital", "EquityShareCapital"),
    "reserves": ("ReservesExcludingRevaluationReserves", "OtherEquity"),
    "total_equity": ("TotalEquity", "Equity", "ShareholdersFunds"),
    "total_assets": ("Assets", "TotalAssets"),
    "total_debt": ("BorrowingsNoncurrent", "Borrowings", "NonCurrentBorrowings", "TotalBorrowings"),
    "current_borrowings": ("BorrowingsCurrent", "CurrentBorrowings", "ShortTermBorrowings"),
    "ocf": (
        "CashFlowsFromUsedInOperatingActivities",
        "NetCashFlowsFromUsedInOperatingActivities",
    ),
    "debt_to_equity": ("DebtEquityRatio", "DebtToEquityRatio"),
    "gnpa_pct": (
        "PercentageOfGrossNpa",
        "PercentageOfGrossNonPerformingAssets",
        "GrossNPAPercentage",
        "GrossNonPerformingAssetsRatio",
    ),
    "nnpa_pct": (
        "PercentageOfNetNpa",
        "PercentageOfNpa",
        "PercentageOfNetNonPerformingAssets",
        "NetNPAPercentage",
        "NetNonPerformingAssetsRatio",
    ),
    "roa_pct": ("ReturnOnAssets", "ReturnOnAssetsPercentage"),
    "roe_pct": ("ReturnOnEquity", "ReturnOnEquityPercentage"),
}


@dataclass(frozen=True)
class ParsedReg33Filing:
    """Single parsed Reg 33 filing record with explicit filing_date for PIT safety."""

    symbol: str
    kind: CompanyKind
    period_start: date | None
    period_end: date
    filing_date: date
    is_annual: bool
    facts: dict[str, float]
    parser_used: str
    raw_fact_count: int


def is_nse_xbrl_parser_available() -> bool:
    try:
        import nse_xbrl_parser  # noqa: F401

        return True
    except ImportError:
        return False


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag.split(":", 1)[-1]


def _parse_float_strict(raw: str | None) -> float | None:
    if raw is None:
        return None
    s = raw.strip().replace(",", "")
    if not s or s.lower() in {"na", "n/a", "nil", "null", "-"}:
        return None
    try:
        val = float(s)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def _parse_date(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw.strip()[:10])
    except ValueError:
        return None


def _extract_contexts_lxml(root: etree._Element) -> dict[str, tuple[date | None, date | None, bool]]:
    """Return {context_id: (start_date, end_or_instant_date, is_duration)}."""
    contexts: dict[str, tuple[date | None, date | None, bool]] = {}
    for elem in root.iter():
        if _local_name(str(elem.tag)) != "context":
            continue
        cid = elem.get("id")
        if not cid:
            continue
        start_d: date | None = None
        end_d: date | None = None
        instant_d: date | None = None
        for sub in elem.iter():
            ln = _local_name(str(sub.tag))
            if ln == "startDate":
                start_d = _parse_date(sub.text)
            elif ln == "endDate":
                end_d = _parse_date(sub.text)
            elif ln == "instant":
                instant_d = _parse_date(sub.text)
        if end_d is not None:
            contexts[cid] = (start_d, end_d, True)
        elif instant_d is not None:
            contexts[cid] = (None, instant_d, False)
    return contexts


def _first_present_fact(fact_map: dict[str, float], aliases: tuple[str, ...]) -> float | None:
    for name in aliases:
        if name in fact_map:
            return fact_map[name]
    return None


def _infer_company_kind(
    fact_map: dict[str, float],
    explicit_kind: CompanyKind | None = None,
) -> CompanyKind:
    if explicit_kind is not None:
        return explicit_kind
    if "PercentageOfGrossNonPerformingAssets" in fact_map or "InterestEarned" in fact_map:
        return CompanyKind.BANK_NBFC
    return CompanyKind.NON_FINANCIAL


def parse_reg33_xml_facts(
    xml_bytes: bytes,
    *,
    symbol: str,
    filing_date: date,
    period_end_override: date | None = None,
    kind_override: CompanyKind | None = None,
    prefer_nse_xbrl_parser: bool = True,
) -> ParsedReg33Filing | None:
    """Parse one Reg 33 XBRL XML document into normalized numeric facts."""
    parser_used = "lxml_fallback"
    raw_by_tag: dict[str, float] = {}
    unit_by_tag: dict[str, str] = {}
    period_start: date | None = None
    period_end: date | None = period_end_override
    raw_fact_count = 0

    if prefer_nse_xbrl_parser and is_nse_xbrl_parser_available():
        try:
            from nse_xbrl_parser import parse_xbrl_sync  # type: ignore

            instance = parse_xbrl_sync(xml_bytes)
            parser_used = "nse_xbrl_parser"
            raw_fact_count = len(instance.facts)
            # Pick longest-duration or primary context
            dur_ctxs = [c for c in instance.contexts.values() if c.is_duration and c.end_date]
            if dur_ctxs:
                primary = next(
                    (c for c in dur_ctxs if getattr(c, "id", "") in {"OneD", "current", "Quarter"}),
                    dur_ctxs[0],
                )
                period_start = primary.start_date
                if period_end is None:
                    period_end = primary.end_date
            for fact in instance.facts:
                val = _parse_float_strict(str(fact.value)) if fact.value is not None else None
                if val is not None and fact.local_name not in raw_by_tag:
                    raw_by_tag[fact.local_name] = val
        except Exception as exc:
            log.warning("nse-xbrl-parser failed for %s (%s) — falling back to lxml", symbol, exc)
            raw_by_tag.clear()
            raw_fact_count = 0

    if not raw_by_tag:
        try:
            xml_parser = etree.XMLParser(resolve_entities=False, no_network=True)
            root = etree.fromstring(xml_bytes, parser=xml_parser)
        except Exception as exc:
            log.warning("Malformed XBRL XML for %s: %s", symbol, exc)
            return None

        contexts = _extract_contexts_lxml(root)
        # Prefer the longest-duration primary context (e.g. `FourD` 12-month full-year over
        # `OneD` 3-month Q4) so annual Reg 33 filings properly report `is_annual=True` and
        # extract full-year P&L/EPS/OCF facts. Exclude segment/dimension contexts when
        # standard contexts (`FourD`/`OneD`/`current`) exist.
        dur_items = [(cid, v) for cid, v in contexts.items() if v[2] and v[1] is not None]
        if dur_items:
            def _dur_rank(item: tuple[str, tuple[date | None, date | None, bool]]) -> tuple[int, int, int, date]:
                cid, (s_d, e_d, _) = item
                days = (e_d - s_d).days if (s_d is not None and e_d is not None) else 0
                is_std = 1 if cid in {"FourD", "OneD", "current", "Annual", "Quarter"} else 0
                return (1 if days >= 300 else 0, is_std, days, e_d or date.min)

            primary_cid, (p_start, p_end, _) = max(dur_items, key=_dur_rank)
            period_start = p_start
            if period_end is None:
                period_end = p_end
        else:
            primary_cid = None

        inst_items = [(cid, v[1]) for cid, v in contexts.items() if not v[2] and v[1] is not None]
        if inst_items:
            primary_inst_cid, latest_inst = max(
                inst_items,
                key=lambda item: (item[0] == "OneI", item[1]),
            )
            if period_end is None:
                period_end = latest_inst
        else:
            primary_inst_cid = None

        primary_cids = {c for c in (primary_cid, primary_inst_cid) if c is not None}

        for elem in root.iter():
            ln = _local_name(str(elem.tag))
            ctx_ref = elem.get("contextRef")
            if ctx_ref is None:
                continue
            raw_fact_count += 1
            val = _parse_float_strict(elem.text)
            if val is None:
                continue
            if ln not in raw_by_tag or ctx_ref in primary_cids:
                raw_by_tag[ln] = val
                u_ref = elem.get("unitRef")
                if u_ref:
                    unit_by_tag[ln] = u_ref

    if period_end is None:
        log.warning("XBRL filing for %s missing period_end — skipping", symbol)
        return None

    facts: dict[str, float] = {}
    for key, aliases in _TAG_ALIASES.items():
        val = _first_present_fact(raw_by_tag, aliases)
        if val is not None:
            facts[key] = val

    # BSE Banking Reg 33 XML encodes NPA/ROA ratios with unitRef="pure" as decimal
    # fractions (e.g. 0.0111 = 1.11%, quarterly ROA 0.0045 = 1.80% annualized).
    is_annual = False
    period_days: int | None = None
    if period_start is not None:
        period_days = (period_end - period_start).days
        is_annual = period_days >= 300

    for pct_key in ("gnpa_pct", "nnpa_pct", "roa_pct"):
        if pct_key not in facts:
            continue
        matched_tag = next((a for a in _TAG_ALIASES[pct_key] if a in raw_by_tag), None)
        if matched_tag and unit_by_tag.get(matched_tag, "").lower() == "pure":
            facts[pct_key] = round(facts[pct_key] * 100.0, 4)
            if pct_key == "roa_pct" and period_days is not None and 0 < period_days <= 120:
                facts[pct_key] = round(facts[pct_key] * 4.0, 4)
            elif pct_key == "roa_pct" and period_days is not None and 120 < period_days <= 220:
                facts[pct_key] = round(facts[pct_key] * 2.0, 4)

    # Derive total equity when absent from share capital + reserves
    if "total_equity" not in facts and "equity_capital" in facts and "reserves" in facts:
        facts["total_equity"] = facts["equity_capital"] + facts["reserves"]

    # Always derive D/E from balance-sheet borrowings / total equity when available:
    # BSE Ind-AS Q/FY XML `DebtEquityRatio` (unitRef="pure") can be scaled 100x too small.
    if facts.get("total_equity", 0.0) > 0 and ("total_debt" in facts or "current_borrowings" in facts):
        debt = facts.get("total_debt", 0.0) + facts.get("current_borrowings", 0.0)
        facts["debt_to_equity"] = round(debt / facts["total_equity"], 4)

    kind = _infer_company_kind(raw_by_tag, explicit_kind=kind_override)
    return ParsedReg33Filing(
        symbol=symbol.strip().upper(),
        kind=kind,
        period_start=period_start,
        period_end=period_end,
        filing_date=filing_date,
        is_annual=is_annual,
        facts=facts,
        parser_used=parser_used,
        raw_fact_count=raw_fact_count,
    )


def aggregate_filings_to_snapshot(
    symbol: str,
    filings: list[ParsedReg33Filing],
    as_of: date,
) -> FundamentalSnapshot | None:
    """Build a strict point-in-time FundamentalSnapshot from `filing_date <= as_of` filings."""
    eligible = [f for f in filings if f.filing_date <= as_of]
    if not eligible:
        return None
    eligible.sort(key=lambda f: (f.period_end, f.filing_date))
    latest = eligible[-1]

    # Separate annual filings (deduped by period_end) for 3Y metrics
    annual_by_period: dict[date, ParsedReg33Filing] = {}
    for f in eligible:
        if f.is_annual:
            annual_by_period[f.period_end] = f
    annuals = [annual_by_period[k] for k in sorted(annual_by_period)]

    # 3Y average ROCE (annualized EBIT / total_equity + total_debt)
    roce_vals: list[float] = []
    for a in annuals[-3:]:
        pbt = a.facts.get("pbt")
        eq = a.facts.get("total_equity")
        if pbt is not None and eq is not None:
            cap_emp = eq + a.facts.get("total_debt", 0.0)
            if cap_emp > 0:
                ebit = pbt + a.facts.get("finance_costs", 0.0)
                roce_vals.append((ebit / cap_emp) * 100.0)
    roce_3y_avg = round(sum(roce_vals) / len(roce_vals), 2) if len(roce_vals) >= 3 else None

    # 3Y annual OCF
    ocf_vals = [a.facts["ocf"] for a in annuals[-3:] if "ocf" in a.facts]
    ocf_last_3y: tuple[float, float, float] | None = (
        (ocf_vals[0], ocf_vals[1], ocf_vals[2]) if len(ocf_vals) == 3 else None
    )

    # 3Y PAT CAGR (requires 4 annual points: Y-3..Y0)
    pat_cagr_3y: float | None = None
    if len(annuals) >= 4:
        p0 = annuals[-4].facts.get("pat")
        p3 = annuals[-1].facts.get("pat")
        if p0 is not None and p3 is not None and p0 > 0 and p3 > 0:
            pat_cagr_3y = round((math.pow(p3 / p0, 1.0 / 3.0) - 1.0) * 100.0, 2)

    # 3Y average ROE (for OTHER_FINANCIAL)
    roe_vals: list[float] = []
    for a in annuals[-3:]:
        pat = a.facts.get("pat")
        eq = a.facts.get("total_equity")
        if pat is not None and eq is not None and eq > 0:
            roe_vals.append((pat / eq) * 100.0)
    roe_3y_avg = round(sum(roe_vals) / len(roe_vals), 2) if len(roe_vals) >= 3 else None

    # TTM EPS: latest annual EPS if recent, else sum of 4 distinct quarterly EPS filings
    ttm_eps: float | None = None
    if latest.is_annual and "eps_basic" in latest.facts:
        ttm_eps = round(latest.facts["eps_basic"], 2)
    else:
        q_by_period = {f.period_end: f for f in eligible if not f.is_annual and "eps_basic" in f.facts}
        qs = [q_by_period[k] for k in sorted(q_by_period)]
        if len(qs) >= 4:
            ttm_eps = round(sum(q.facts["eps_basic"] for q in qs[-4:]), 2)

    # Bank ROA fallback from annual PAT / total_assets when tag absent
    roa_pct = latest.facts.get("roa_pct")
    if roa_pct is None and latest.kind == CompanyKind.BANK_NBFC:
        pat = latest.facts.get("pat")
        assets = latest.facts.get("total_assets")
        if pat is not None and assets is not None and assets > 0:
            mult = 1.0 if latest.is_annual else 4.0
            roa_pct = round((pat * mult / assets) * 100.0, 2)

    return FundamentalSnapshot(
        symbol=symbol.strip().upper(),
        kind=latest.kind,
        period_end=latest.period_end,
        filing_date=latest.filing_date,
        roce_3y_avg_pct=roce_3y_avg,
        debt_to_equity=latest.facts.get("debt_to_equity"),
        ocf_last_3y=ocf_last_3y,
        pat_cagr_3y_pct=pat_cagr_3y,
        ttm_eps=ttm_eps,
        roa_pct=roa_pct,
        gnpa_pct=latest.facts.get("gnpa_pct"),
        nnpa_pct=latest.facts.get("nnpa_pct"),
        roe_3y_avg_pct=roe_3y_avg,
    )


class XbrlStockFundamentalsSource:
    """Primary StockFundamentalsSource reading local Reg 33 XBRL archives + manifest.json.

    Expected layout under `xbrl_dir`:
      `{SYMBOL}/manifest.json` -> `[{"file": "q2_fy26.xml", "filing_date": "2026-10-25",
                                     "kind": "NON_FINANCIAL", "period_end": "2026-09-30"}, ...]`
    """

    source_name = "nse_xbrl_reg33"

    def __init__(self, xbrl_dir: Path | str | None = None) -> None:
        self.xbrl_dir = Path(xbrl_dir) if xbrl_dir is not None else DEFAULT_XBRL_DIR
        self._cache: dict[str, list[ParsedReg33Filing]] = {}

    def _load_symbol_filings(self, symbol: str) -> list[ParsedReg33Filing]:
        sym = symbol.strip().upper()
        if sym in self._cache:
            return self._cache[sym]
        sym_dir = self.xbrl_dir / sym
        manifest_path = sym_dir / "manifest.json"
        if not manifest_path.is_file():
            return []
        try:
            entries = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(entries, list):
                return []
        except Exception as exc:
            log.warning("Invalid XBRL manifest %s: %s", manifest_path, exc)
            return []

        parsed: list[ParsedReg33Filing] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            fname = str(entry.get("file") or "").strip()
            fdate_raw = str(entry.get("filing_date") or "").strip()
            if not fname or "/" in fname or "\\" in fname or ".." in fname:
                log.warning("Rejected unsafe XBRL filename %r in %s", fname, manifest_path)
                continue
            xml_path = sym_dir / fname
            if not xml_path.is_file():
                continue
            try:
                fdate = date.fromisoformat(fdate_raw)
                p_end = date.fromisoformat(entry["period_end"]) if entry.get("period_end") else None
                kind = CompanyKind(str(entry["kind"]).upper()) if entry.get("kind") else None
            except ValueError:
                continue
            rec = parse_reg33_xml_facts(
                xml_path.read_bytes(),
                symbol=sym,
                filing_date=fdate,
                period_end_override=p_end,
                kind_override=kind,
            )
            if rec is not None:
                parsed.append(rec)

        self._cache[sym] = parsed
        return parsed

    def get_latest_filing(self, symbol: str, as_of: date) -> FundamentalSnapshot | None:
        filings = self._load_symbol_filings(symbol)
        if not filings:
            return None
        return aggregate_filings_to_snapshot(symbol, filings, as_of=as_of)
