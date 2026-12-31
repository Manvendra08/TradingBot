"""Bootstrap Nifty 50 (FY23-FY26) BSE Reg 33 XBRL archive & real surveillance CSV.

Uses public BSE endpoints via `curl_cffi` (`impersonate="chrome"`) for:
1. NSE Symbol / ISIN -> BSE scripcode (`SmartSearchListScrip.aspx`)
2. Annual FY23-FY26 Reg 33 XBRL XML archive (`Result_Arch_ng/w`) + `manifest.json`
3. Real promoter pledge / encumbrance % (`SHPQNewFormat/w` + `Corp_shpPromoterNGroup_ng/w`)
4. Live NSE ASM / GSM flags (`reportASM`, `reportGSM`)

Fail-closed invariants:
- Never writes fake `0.0` for promoter pledge % when BSE pledge fetch fails.
- Writes `0.0` only when BSE explicitly reports `Fld_IsPledge == false` (and no NDU/other
  encumbrance) or numeric `0` in `Table1`.
- Banks (`Banking`/`IFBanking` XBRL path) always archive **standalone** filings because
  consolidated bank XMLs omit GNPA/NNPA/ROA.

Run:
    python -m scripts.invest_bootstrap_stocks
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from curl_cffi import requests as cffi_requests

from config.settings import DATA_DIR
from src.invest.stocks.types import CompanyKind

log = logging.getLogger("invest.bootstrap_stocks")

DEFAULT_INVEST_DIR = DATA_DIR / "invest"
TARGET_YEARS: tuple[str, ...] = ("2022-2023", "2023-2024", "2024-2025", "2025-2026")
BSE_BASE = "https://www.bseindia.com"
BSE_API_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Origin": BSE_BASE,
    "Referer": f"{BSE_BASE}/",
}
KNOWN_BANKS = {
    "AXISBANK", "BANKBARODA", "BANKINDIA", "CANBK", "FEDERALBNK", "HDFCBANK",
    "ICICIBANK", "IDFCFIRSTB", "INDUSINDBK", "KOTAKBANK", "PNB", "SBIN", "UNIONBANK",
}


@dataclass(frozen=True)
class BootstrapRow:
    symbol: str
    industry: str
    isin: str
    scripcode: int | None
    annual_count: int
    years_found: tuple[str, ...]
    pledge_pct: float | None
    under_asm_gsm: bool
    status: str


def _parse_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _year_to_period_end(yr_label: str) -> date | None:
    # "2025-2026" -> 2026-03-31
    parts = yr_label.strip().split("-")
    if len(parts) != 2:
        return None
    try:
        end_yr = int(parts[1])
        return date(end_yr, 3, 31)
    except ValueError:
        return None


def _fy_tag(yr_label: str) -> str:
    # "2025-2026" -> "fy26"
    parts = yr_label.strip().split("-")
    return f"fy{parts[1][-2:]}" if len(parts) == 2 else yr_label.lower()


def _fetch_nse_asm_gsm(invest_dir: Path) -> set[str]:
    """Load latest NSE ASM/GSM symbols from local CSVs or fetch live."""
    flagged: set[str] = set()
    asm_files = sorted(invest_dir.glob("asm_*.csv"))
    gsm_files = sorted(invest_dir.glob("gsm_*.csv"))
    if asm_files and gsm_files:
        for path in (asm_files[-1], gsm_files[-1]):
            raw = path.read_text(encoding="utf-8-sig", errors="replace").lstrip("\ufeffï»¿")
            for row in csv.DictReader(raw.splitlines()):
                norm = {
                    str(k).replace("\n", " ").replace("\r", " ").strip().upper(): str(v).strip().upper()
                    for k, v in row.items()
                    if k is not None
                }
                sym = norm.get("SYMBOL") or ""
                if sym and sym != "SYMBOL":
                    flagged.add(sym)
        return flagged

    s = cffi_requests.Session(impersonate="chrome")
    s.get("https://www.nseindia.in/reports/asm", timeout=15)
    for url in ("https://www.nseindia.in/api/reportASM", "https://www.nseindia.in/api/reportGSM"):
        try:
            r = s.get(url, headers={"Accept": "application/json", "Referer": "https://www.nseindia.in/reports/asm"}, timeout=20)
            if r.status_code != 200:
                continue
            data = r.json()
            if isinstance(data, dict):
                for lst in data.values():
                    if isinstance(lst, list):
                        for item in lst:
                            sym = str(item.get("symbol") or "").strip().upper()
                            if sym:
                                flagged.add(sym)
            elif isinstance(data, list):
                for item in data:
                    sym = str(item.get("symbol") or "").strip().upper()
                    if sym:
                        flagged.add(sym)
        except Exception as exc:
            log.warning("NSE surveillance fetch failed for %s: %s", url, exc)
    return flagged


def resolve_bse_scripcode(session: Any, symbol: str, isin: str) -> int | None:
    """Resolve NSE symbol + ISIN to BSE equity scripcode via SmartSearchListScrip."""
    from urllib.parse import quote_plus

    items: list[dict[str, Any]] = []
    # ISIN search handles symbols with `&` (M&M) and short tickers (LT) reliably
    for query in (isin.strip().upper(), symbol.strip().upper()):
        if not query:
            continue
        url = f"https://api.bseindia.com/MSource/1D/SmartSearchListScrip.aspx?searchString={quote_plus(query)}"
        r = session.get(url, headers=BSE_API_HEADERS, timeout=20)
        if r.status_code != 200:
            continue
        data = r.json()
        if isinstance(data, list) and data:
            items = data
            break
    if not items:
        return None
    isin_up = isin.strip().upper()
    sym_up = symbol.strip().upper()

    # Exact ISIN + cash equity (SEGMENT == 2, non-# ID)
    for it in items:
        if (
            str(it.get("ISIN") or "").strip().upper() == isin_up
            and int(it.get("SEGMENT") or 0) == 2
            and not str(it.get("ID") or "").endswith("#")
        ):
            return int(it["scripcode"])
    # Fallback: exact ISIN + non-# ID
    for it in items:
        if str(it.get("ISIN") or "").strip().upper() == isin_up and not str(it.get("ID") or "").endswith("#"):
            return int(it["scripcode"])
    # Fallback: exact symbol ID
    for it in items:
        if str(it.get("ID") or "").strip().upper() == sym_up:
            return int(it["scripcode"])
    return None


def fetch_promoter_pledge_pct(session: Any, scripcode: int) -> tuple[float | None, str]:
    """Fetch latest quarterly promoter pledge/encumbrance % from BSE SHP APIs."""
    r_qtr = session.get(
        f"https://api.bseindia.com/BseIndiaAPI/api/SHPQNewFormat/w?scripcode={scripcode}",
        headers=BSE_API_HEADERS,
        timeout=20,
    )
    if r_qtr.status_code != 200:
        return None, f"SHPQ HTTP {r_qtr.status_code}"
    q_table = (r_qtr.json() or {}).get("Table") or []
    if not q_table:
        return None, "empty SHPQ Table"
    qtrid = q_table[0].get("qtrid")
    if qtrid is None:
        return None, "missing qtrid"

    r_shp = session.get(
        f"https://api.bseindia.com/BseIndiaAPI/api/Corp_shpPromoterNGroup_ng/w?SCRIPCODE={scripcode}&QtrCode={qtrid}",
        headers=BSE_API_HEADERS,
        timeout=20,
    )
    if r_shp.status_code != 200:
        return None, f"SHP detail HTTP {r_shp.status_code}"
    data = r_shp.json() or {}
    meta = (data.get("Table") or [{}])[0]
    rows = data.get("Table1") or []

    is_pledge = bool(meta.get("Fld_IsPledge"))
    is_ndu = bool(meta.get("Fld_IsNDU"))
    is_other = bool(meta.get("Fld_IsOtherEncumbrances"))

    # Look for STA1A2 total row first
    total_row = next((x for x in rows if str(x.get("Fld_Code") or "").strip().upper() == "STA1A2"), None)
    if total_row is not None:
        enc = _parse_float(total_row.get("Fld_TotalencumberedPercentage"))
        plg = _parse_float(total_row.get("Fld_PledgeEncumberedPercentage"))
        if enc is not None:
            return round(max(0.0, enc), 2), f"qtr={qtrid}"
        if plg is not None:
            return round(max(0.0, plg), 2), f"qtr={qtrid}"
        if not (is_pledge or is_ndu or is_other):
            return 0.0, f"qtr={qtrid} decl=false"

    # Otherwise check A1/A2 summary rows
    a_rows = [x for x in rows if str(x.get("Fld_Code") or "").strip().upper() in {"A1", "A2"}]
    if a_rows:
        vals = [
            _parse_float(x.get("Fld_TotalencumberedPercentage"))
            or _parse_float(x.get("Fld_PledgeEncumberedPercentage"))
            for x in a_rows
        ]
        if any(v is not None for v in vals):
            return round(max(0.0, sum(v for v in vals if v is not None)), 2), f"qtr={qtrid} sum_a"

    if not (is_pledge or is_ndu or is_other):
        return 0.0, f"qtr={qtrid} decl=false"
    return None, f"qtr={qtrid} pledge_flagged_but_no_pct"


def fetch_annual_xbrl_archive(
    session: Any,
    symbol: str,
    industry: str,
    scripcode: int,
    xbrl_dir: Path,
    years: tuple[str, ...] = TARGET_YEARS,
) -> tuple[list[dict[str, Any]], str]:
    """Download FY23-FY26 annual Reg 33 XBRL XMLs and write `{SYMBOL}/manifest.json`."""
    r = session.get(
        f"https://api.bseindia.com/BseIndiaAPI/api/Result_Arch_ng/w?scrip_cd={scripcode}",
        headers=BSE_API_HEADERS,
        timeout=25,
    )
    if r.status_code != 200:
        return [], f"Result_Arch HTTP {r.status_code}"
    table = (r.json() or {}).get("Table") or []
    is_bank_hint = symbol.upper() in KNOWN_BANKS

    # Pick latest row per (Year, report_type)
    picked: dict[tuple[str, str], dict[str, Any]] = {}
    for row in table:
        if str(row.get("Fld_QuarterName") or "").strip() != "Year":
            continue
        yr = str(row.get("Year") or "").strip()
        if yr not in years:
            continue
        conso = row.get("conso_xbrl_link")
        stand = row.get("stand_xbrl_link")
        fdt = str(row.get("Revised_Date_Time") or row.get("Filing_Date_Time") or "").strip()
        if not fdt or len(fdt) < 10:
            continue
        if conso:
            key = (yr, "C")
            prev = picked.get(key)
            if prev is None or fdt > prev["fdt"]:
                picked[key] = {"yr": yr, "rtype": "consol", "fdt": fdt, "link": str(conso).strip()}
        if stand:
            key = (yr, "S")
            prev = picked.get(key)
            if prev is None or fdt > prev["fdt"]:
                picked[key] = {"yr": yr, "rtype": "standalone", "fdt": fdt, "link": str(stand).strip()}

    sym_dir = xbrl_dir / symbol.upper()
    sym_dir.mkdir(parents=True, exist_ok=True)
    manifest: list[dict[str, Any]] = []

    for yr in sorted(years):
        # Banks must use standalone filings for GNPA/NNPA/ROA
        choice = picked.get((yr, "S")) if is_bank_hint else (picked.get((yr, "C")) or picked.get((yr, "S")))
        if choice is None:
            continue
        p_end = _year_to_period_end(yr)
        if p_end is None:
            continue
        link = choice["link"]
        if not link.startswith("http"):
            link = f"{BSE_BASE}{link if link.startswith('/') else '/' + link}"
        fname = f"{_fy_tag(yr)}_{choice['rtype']}.xml"
        dest = sym_dir / fname

        if not dest.is_file() or dest.stat().st_size < 1000:
            xr = session.get(
                link,
                headers={"Referer": f"{BSE_BASE}/", "Accept": "application/xml,text/xml,*/*"},
                timeout=30,
            )
            if xr.status_code != 200 or not xr.content.lstrip().startswith(b"<"):
                log.warning("XML failed for %s %s (%s): HTTP %s", symbol, yr, link, xr.status_code)
                continue
            dest.write_bytes(xr.content)

        low_link = link.lower()
        kind: str
        if is_bank_hint or "banking" in low_link:
            kind = CompanyKind.BANK_NBFC.value
        elif "insurance" in low_link or "nbfc" in low_link:
            kind = CompanyKind.OTHER_FINANCIAL.value if "insurance" in low_link else CompanyKind.BANK_NBFC.value
        else:
            kind = CompanyKind.NON_FINANCIAL.value

        manifest.append(
            {
                "file": fname,
                "filing_date": choice["fdt"][:10],
                "period_end": p_end.isoformat(),
                "kind": kind,
                "year": yr,
                "report_type": choice["rtype"],
                "source_url": link,
            }
        )

    if manifest:
        (sym_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest, "ok" if manifest else "no_annual_xml"


def bootstrap(
    universe_csv: Path,
    invest_dir: Path,
    delay_s: float = 0.15,
    limit: int | None = None,
) -> list[BootstrapRow]:
    xbrl_dir = invest_dir / "xbrl"
    xbrl_dir.mkdir(parents=True, exist_ok=True)
    asm_gsm = _fetch_nse_asm_gsm(invest_dir)
    print(f"Loaded {len(asm_gsm)} ASM/GSM symbols from NSE")

    with universe_csv.open("r", encoding="utf-8-sig", newline="") as f:
        entries = list(csv.DictReader(f))
    if limit is not None:
        entries = entries[:limit]

    session = cffi_requests.Session(impersonate="chrome")
    session.get(f"{BSE_BASE}/", timeout=15)

    results: list[BootstrapRow] = []
    surv_rows: list[dict[str, Any]] = []

    for i, row in enumerate(entries, start=1):
        sym = str(row.get("Symbol") or row.get("SYMBOL") or "").strip().upper()
        ind = str(row.get("Industry") or "").strip()
        isin = str(row.get("ISIN Code") or "").strip().upper()
        if not sym or not isin:
            continue

        try:
            code = resolve_bse_scripcode(session, sym, isin)
            if code is None:
                results.append(BootstrapRow(sym, ind, isin, None, 0, (), None, sym in asm_gsm, "NO_SCRIPCODE"))
                print(f"[{i:02d}/{len(entries)}] {sym:12s} NO_SCRIPCODE")
                continue

            pledge_pct, pledge_note = fetch_promoter_pledge_pct(session, code)
            manifest, arch_note = fetch_annual_xbrl_archive(session, sym, ind, code, xbrl_dir)
            years_found = tuple(m["year"] for m in manifest)
            under = sym in asm_gsm
            if pledge_pct is not None:
                surv_rows.append(
                    {
                        "symbol": sym,
                        "under_asm_gsm": "true" if under else "false",
                        "promoter_pledge_pct": f"{pledge_pct:.2f}",
                    }
                )
            results.append(
                BootstrapRow(sym, ind, isin, code, len(manifest), years_found, pledge_pct, under, f"{arch_note}|{pledge_note}")
            )
            print(
                f"[{i:02d}/{len(entries)}] {sym:12s} code={code} xmls={len(manifest)}/4 "
                f"pledge={f'{pledge_pct:.2f}%' if pledge_pct is not None else 'MISSING':>7s} asm={under}"
            )
        except Exception as exc:
            results.append(BootstrapRow(sym, ind, isin, None, 0, (), None, sym in asm_gsm, f"ERR:{exc}"))
            print(f"[{i:02d}/{len(entries)}] {sym:12s} ERROR: {exc}")

        if delay_s > 0:
            time.sleep(delay_s)

    # Write fail-closed surveillance.csv (only verified pledge rows)
    surv_path = invest_dir / "surveillance.csv"
    with surv_path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["symbol", "under_asm_gsm", "promoter_pledge_pct"])
        w.writeheader()
        w.writerows(sorted(surv_rows, key=lambda r: r["symbol"]))

    # Save summary report
    summary_path = invest_dir / "bootstrap_summary.json"
    summary_path.write_text(
        json.dumps([r.__dict__ for r in results], indent=2),
        encoding="utf-8",
    )

    n4 = sum(1 for r in results if r.annual_count == 4)
    n3 = sum(1 for r in results if r.annual_count == 3)
    n_low = sum(1 for r in results if r.annual_count < 3)
    n_plg = sum(1 for r in results if r.pledge_pct is not None)
    print(f"\nDONE: total={len(results)} | 4/4yrs={n4} | 3/4yrs={n3} | <3yrs={n_low} | pledge_ok={n_plg}")
    print(f"Wrote {surv_path} ({len(surv_rows)} rows) and {summary_path}")
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Bootstrap Nifty 50 BSE XBRL + pledge archive")
    parser.add_argument("--universe", type=Path, default=DEFAULT_INVEST_DIR / "nifty50_2026-12.csv")
    parser.add_argument("--invest-dir", type=Path, default=DEFAULT_INVEST_DIR)
    parser.add_argument("--delay", type=float, default=0.15)
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()
    bootstrap(args.universe, args.invest_dir, delay_s=args.delay, limit=args.limit)


if __name__ == "__main__":
    main()
