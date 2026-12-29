"""Spike CLI: measure Reg 33 XBRL extraction coverage across local XML filings.

Usage:
    python scripts/spike_xbrl.py --dir data/invest/xbrl
"""

from __future__ import annotations

import argparse
import json
from datetime import date
from pathlib import Path
from typing import Any

from src.invest.data.xbrl_fundamentals import (
    DEFAULT_XBRL_DIR,
    XbrlStockFundamentalsSource,
    is_nse_xbrl_parser_available,
)


def run_spike(xbrl_dir: Path, as_of: date) -> dict[str, Any]:
    available = is_nse_xbrl_parser_available()
    src = XbrlStockFundamentalsSource(xbrl_dir=xbrl_dir)
    if not xbrl_dir.is_dir():
        return {
            "xbrl_dir": str(xbrl_dir),
            "nse_xbrl_parser_installed": available,
            "symbols_found": 0,
            "note": "Directory missing. Add {SYMBOL}/manifest.json + Reg 33 .xml files to inspect live coverage.",
            "results": [],
        }

    results: list[dict[str, Any]] = []
    for sym_dir in sorted(p for p in xbrl_dir.iterdir() if p.is_dir()):
        manifest = sym_dir / "manifest.json"
        if not manifest.is_file():
            continue
        snap = src.get_latest_filing(sym_dir.name, as_of=as_of)
        if snap is None:
            results.append({"symbol": sym_dir.name, "status": "no_eligible_filing"})
            continue
        fields = {
            "roce_3y_avg_pct": snap.roce_3y_avg_pct,
            "debt_to_equity": snap.debt_to_equity,
            "ocf_last_3y": snap.ocf_last_3y,
            "pat_cagr_3y_pct": snap.pat_cagr_3y_pct,
            "ttm_eps": snap.ttm_eps,
            "roa_pct": snap.roa_pct,
            "gnpa_pct": snap.gnpa_pct,
            "nnpa_pct": snap.nnpa_pct,
            "roe_3y_avg_pct": snap.roe_3y_avg_pct,
        }
        present = [k for k, v in fields.items() if v is not None]
        missing = [k for k, v in fields.items() if v is None]
        results.append(
            {
                "symbol": snap.symbol,
                "kind": snap.kind.value,
                "period_end": snap.period_end.isoformat(),
                "filing_date": snap.filing_date.isoformat(),
                "present": present,
                "missing": missing,
            }
        )

    return {
        "xbrl_dir": str(xbrl_dir),
        "nse_xbrl_parser_installed": available,
        "symbols_found": len(results),
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect BSE/NSE Reg 33 XBRL coverage")
    parser.add_argument("--dir", default=str(DEFAULT_XBRL_DIR), help="Directory containing {SYMBOL}/manifest.json")
    parser.add_argument("--as-of", default=date.today().isoformat(), help="As-of date YYYY-MM-DD")
    args = parser.parse_args()
    report = run_spike(Path(args.dir), date.fromisoformat(args.as_of))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
