"""Free, public-permitted Indian Mutual Fund data adapters (AMFI NAVAll.txt + MFapi.in)."""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any

import requests

from config.settings import DATA_DIR
from src.invest.core.types import MFSchemeMeta, NavPoint, TaxCategory

log = logging.getLogger("invest.data.amfi_mfapi")

AMFI_NAV_URL = "https://portal.amfiindia.com/spages/NAVAll.txt"
MFAPI_SCHEME_URL = "https://api.mfapi.in/mf/{scheme_code}"
DEFAULT_CACHE_DIR = DATA_DIR / "invest" / "mf_cache"
DEFAULT_META_PATH = Path(__file__).resolve().parents[3] / "config" / "mf_universe_meta.json"
_SCHEME_CODE_RE = re.compile(r"^\d{3,10}$")


def _validate_scheme_code(scheme_code: str) -> str:
    code = str(scheme_code).strip()
    if not _SCHEME_CODE_RE.match(code):
        raise ValueError(f"Invalid AMFI scheme code: {scheme_code!r}")
    return code


def parse_amfi_nav_all(raw_text: str) -> dict[str, NavPoint]:
    """Parse AMFI NAVAll.txt supporting both 8-column (current) and 6-column (legacy) formats."""
    parsed: dict[str, NavPoint] = {}
    for line in raw_text.splitlines():
        if ";" not in line:
            continue
        parts = [p.strip() for p in line.split(";")]
        if not parts[0].isdigit():
            continue
        if len(parts) >= 8:
            nav_str, date_str = parts[6], parts[7]
        elif len(parts) >= 6:
            nav_str, date_str = parts[4], parts[5]
        else:
            continue
        try:
            nav = float(nav_str)
            nav_date = datetime.strptime(date_str, "%d-%b-%Y").date()
        except ValueError:
            continue
        if nav > 0:
            parsed[parts[0]] = NavPoint(nav_date=nav_date, nav=nav)
    return parsed


def parse_mfapi_history(payload: dict[str, Any]) -> list[NavPoint]:
    """Convert MFapi.in JSON payload into ascending-date NavPoint list."""
    rows = payload.get("data", [])
    if not isinstance(rows, list):
        return []
    points: list[NavPoint] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        d_str = str(row.get("date", "")).strip()
        n_str = str(row.get("nav", "")).strip()
        try:
            nav_date = datetime.strptime(d_str, "%d-%m-%Y").date()
            nav = float(n_str)
        except ValueError:
            continue
        if nav > 0:
            points.append(NavPoint(nav_date=nav_date, nav=nav))
    points.sort(key=lambda p: p.nav_date)
    return points


class JsonFileMFMetaSource:
    """Curated direct-growth MF universe loaded from config/mf_universe_meta.json."""

    source_name = "json_mf_meta"

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else DEFAULT_META_PATH

    def load_raw(self) -> dict[str, Any]:
        if not self.path.is_file():
            log.warning("MF meta file missing at %s", self.path)
            return {}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}

    def list_schemes(self) -> list[MFSchemeMeta]:
        raw = self.load_raw()
        items = raw.get("schemes", [])
        if not isinstance(items, list):
            return []
        out: list[MFSchemeMeta] = []
        for s in items:
            if not isinstance(s, dict):
                continue
            try:
                code = _validate_scheme_code(str(s["scheme_code"]))
                mgr_since_raw = s.get("manager_since")
                out.append(
                    MFSchemeMeta(
                        scheme_code=code,
                        name=str(s["name"]),
                        category=str(s["category"]),
                        group=str(s["group"]),
                        tax_category=TaxCategory(str(s.get("tax_category", "EQUITY"))),
                        inception_date=date.fromisoformat(str(s["inception_date"])),
                        aum_cr=float(s["aum_cr"]),
                        expense_ratio_pct=float(s["expense_ratio_pct"]),
                        exit_load_pct=float(s.get("exit_load_pct", 0.0)),
                        exit_load_days=int(s.get("exit_load_days", 0)),
                        manager_name=str(s.get("manager_name", "")),
                        manager_since=date.fromisoformat(str(mgr_since_raw)) if mgr_since_raw else None,
                        is_index=bool(s.get("is_index", False)),
                        tracking_error_pct=float(s.get("tracking_error_pct", 0.0)),
                        is_direct_growth=bool(s.get("is_direct_growth", True)),
                    )
                )
            except Exception as exc:
                log.warning("Skipping invalid MF meta row %s: %s", s.get("scheme_code"), exc)
        return out


class AmfiMFNavSource:
    """MFNavSource backed by cached MFapi.in history + AMFI NAVAll.txt daily overlay."""

    source_name = "amfi_mfapi"

    def __init__(
        self,
        cache_dir: Path | str | None = None,
        timeout_s: float = 20.0,
    ) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir is not None else DEFAULT_CACHE_DIR
        self.timeout_s = timeout_s
        self._daily_map: dict[str, NavPoint] | None = None
        self._daily_fetched_on: date | None = None
        self._mem_cache: dict[str, list[NavPoint]] = {}

    def refresh_daily_amfi(self, today: date | None = None) -> int:
        """Fetch latest AMFI NAVAll.txt once per day into memory."""
        today = today or date.today()
        try:
            resp = requests.get(
                AMFI_NAV_URL,
                timeout=self.timeout_s,
                headers={"User-Agent": "NSEBOT-Invest/1.0 (personal tracking)"},
            )
            resp.raise_for_status()
            self._daily_map = parse_amfi_nav_all(resp.text)
            self._daily_fetched_on = today
            log.info("Refreshed AMFI NAVAll.txt (%d schemes)", len(self._daily_map))
            return len(self._daily_map)
        except Exception as exc:
            log.warning("AMFI NAVAll.txt refresh failed: %s", exc)
            return 0

    def _cache_path(self, scheme_code: str) -> Path:
        code = _validate_scheme_code(scheme_code)
        return self.cache_dir / f"{code}.json"

    def _load_or_fetch_history(self, scheme_code: str, as_of: date) -> list[NavPoint]:
        code = _validate_scheme_code(scheme_code)
        mem = self._mem_cache.get(code)
        if mem and (as_of - mem[-1].nav_date).days <= 3:
            return mem
        path = self._cache_path(code)
        if path.is_file():
            try:
                cached = json.loads(path.read_text(encoding="utf-8"))
                pts = [
                    NavPoint(nav_date=date.fromisoformat(r["d"]), nav=float(r["n"]))
                    for r in cached.get("points", [])
                ]
                if pts and (as_of - pts[-1].nav_date).days <= 3:
                    self._mem_cache[code] = pts
                    return pts
            except Exception as exc:
                log.warning("Ignoring corrupt MF cache %s: %s", path, exc)

        try:
            resp = requests.get(
                MFAPI_SCHEME_URL.format(scheme_code=code),
                timeout=self.timeout_s,
                headers={"User-Agent": "NSEBOT-Invest/1.0 (personal tracking)"},
            )
            resp.raise_for_status()
            pts = parse_mfapi_history(resp.json())
            if pts:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    json.dumps(
                        {"scheme_code": code, "points": [{"d": p.nav_date.isoformat(), "n": p.nav} for p in pts]}
                    ),
                    encoding="utf-8",
                )
                self._mem_cache[code] = pts
            return pts
        except Exception as exc:
            log.warning("MFapi.in fetch failed for %s: %s", code, exc)
            return []

    def get_nav_history(self, scheme_code: str, as_of: date) -> list[NavPoint]:
        try:
            code = _validate_scheme_code(scheme_code)
        except ValueError as exc:
            log.warning("%s", exc)
            return []

        pts = self._load_or_fetch_history(code, as_of=as_of)
        if self._daily_map and code in self._daily_map:
            latest = self._daily_map[code]
            if latest.nav_date <= as_of and (not pts or latest.nav_date > pts[-1].nav_date):
                pts = pts + [latest]
        return [p for p in pts if p.nav_date <= as_of]


class MFapiCashRateSource:
    """CashRateSource estimating annualized liquid-fund yield from trailing 30D NAV change."""

    source_name = "amfi_liquid_fund"

    def __init__(self, nav_source: AmfiMFNavSource, liquid_scheme_code: str = "119091") -> None:
        self.nav_source = nav_source
        self.liquid_scheme_code = _validate_scheme_code(liquid_scheme_code)

    def get_annual_rate(self, as_of: date) -> float | None:
        pts = self.nav_source.get_nav_history(self.liquid_scheme_code, as_of=as_of)
        if len(pts) < 22:
            return None
        base = pts[-22]
        last = pts[-1]
        days = (last.nav_date - base.nav_date).days
        if days <= 0 or base.nav <= 0 or last.nav <= 0:
            return None
        rate = ((last.nav / base.nav) - 1.0) * (365.0 / days)
        return max(0.0, min(0.15, round(rate, 6)))


class MFIndexProxySource:
    """IndexSource backed by a Direct-Growth Nifty 50/500 Index MF NAV as a legal TRI proxy."""

    source_name = "mf_tri_proxy"

    def __init__(self, nav_source: AmfiMFNavSource, proxy_scheme_code: str = "120716") -> None:
        self.nav_source = nav_source
        self.proxy_scheme_code = _validate_scheme_code(proxy_scheme_code)

    def get_series(self, index_code: str, as_of: date) -> list[NavPoint]:
        return self.nav_source.get_nav_history(self.proxy_scheme_code, as_of=as_of)
