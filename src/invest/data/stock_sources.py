"""Real-data adapters (primary & fallback) for the Stock book (§8).

Covers:
- `KiteStockPriceSource`: forward-only daily OHLCV via KiteDataClient with local JSON cache.
  NOTE: Kite candles are split/bonus-adjusted only (no dividend adjustment, no delisted
  symbols) — unsuitable alone for unbiased historical backtesting.
- `CsvStockUniverseSource`: manual monthly Nifty 500 CSV reader (`nifty500_YYYY-MM.csv`
  selecting latest <= as_of, or `nifty500_constituents.csv`).
- `CsvStockSurveillanceSource`: manual/public weekly ASM/GSM + promoter pledge CSV reader.
- `CsvStockFundamentalsSource`: fallback PIT fundamentals CSV reader (`filing_date <= as_of`).
- `CompositeFundamentalsSource`: tries primary (`XbrlStockFundamentalsSource`) then fallback CSV.
- `GoogleNewsRssSource`: low-volume free RSS news source invoked only on final BUY candidates.

All adapters are fail-closed on missing/invalid inputs.
"""

from __future__ import annotations

import csv
import json
import logging
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import requests

from config.settings import DATA_DIR
from src.invest.stocks.types import (
    CompanyKind,
    FundamentalSnapshot,
    OhlcvBar,
    StockFundamentalsSource,
    StockUniverseEntry,
    SurveillanceStatus,
)

log = logging.getLogger("invest.data.stock_sources")
IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_INVEST_DATA_DIR = DATA_DIR / "invest"
DEFAULT_OHLCV_CACHE_DIR = DEFAULT_INVEST_DATA_DIR / "stock_cache" / "ohlcv"
_SYMBOL_RE = re.compile(r"^[A-Z0-9&-]{1,20}$")
_DATED_UNIVERSE_RE = re.compile(r"^nifty500_(\d{4})-(\d{2})(?:-(\d{2}))?\.csv$", re.IGNORECASE)


def _validate_symbol(symbol: str) -> str:
    clean = str(symbol).strip().upper()
    if not _SYMBOL_RE.match(clean):
        raise ValueError(f"Invalid NSE stock symbol: {symbol!r}")
    return clean


def _parse_optional_float(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in {"na", "n/a", "none", "null", "-"}:
        return None
    try:
        return float(s.replace(",", "").rstrip("%"))
    except ValueError:
        return None


def _parse_bool(val: Any) -> bool:
    return str(val or "").strip().lower() in {"1", "true", "yes", "y", "asm", "gsm"}


class KiteStockPriceSource:
    """StockPriceSource backed by KiteDataClient daily candles with local JSON caching."""

    source_name = "kite_daily_ohlcv"

    def __init__(
        self,
        kite_client: Any = None,
        cache_dir: Path | str | None = None,
        lookback_days: int = 420,
    ) -> None:
        self._kite_client = kite_client
        self.cache_dir = Path(cache_dir) if cache_dir is not None else DEFAULT_OHLCV_CACHE_DIR
        self.lookback_days = max(60, int(lookback_days))

    def _client(self) -> Any:
        if self._kite_client is None:
            from src.fetchers.kite_fetcher import KiteDataClient

            self._kite_client = KiteDataClient()
        return self._kite_client

    def _cache_path(self, symbol: str) -> Path:
        return self.cache_dir / f"{_validate_symbol(symbol)}.json"

    @staticmethod
    def _normalize_bars(raw_candles: list[dict[str, Any]], as_of: date) -> list[OhlcvBar]:
        by_date: dict[date, OhlcvBar] = {}
        for c in raw_candles:
            if not isinstance(c, dict):
                continue
            raw_dt = c.get("date")
            if isinstance(raw_dt, datetime):
                d = raw_dt.date()
            elif isinstance(raw_dt, date):
                d = raw_dt
            else:
                s = str(raw_dt or "").strip()
                if not s:
                    continue
                try:
                    d = datetime.fromisoformat(s.replace("Z", "+00:00")).date()
                except ValueError:
                    try:
                        d = date.fromisoformat(s[:10])
                    except ValueError:
                        continue
            if d > as_of:
                continue
            try:
                bar = OhlcvBar(
                    bar_date=d,
                    open=float(c["open"]),
                    high=float(c["high"]),
                    low=float(c["low"]),
                    close=float(c["close"]),
                    volume=float(c.get("volume") or 0.0),
                )
            except (KeyError, TypeError, ValueError):
                continue
            if bar.close > 0:
                by_date[d] = bar
        return [by_date[k] for k in sorted(by_date)]

    def _read_cache(self, symbol: str) -> list[dict[str, Any]]:
        path = self._cache_path(symbol)
        if not path.is_file():
            return []
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            bars = payload.get("bars", [])
            return bars if isinstance(bars, list) else []
        except Exception as exc:
            log.warning("Ignoring corrupt OHLCV cache %s: %s", path, exc)
            return []

    def _write_cache(self, symbol: str, bars: list[OhlcvBar]) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        path = self._cache_path(symbol)
        payload = {
            "symbol": symbol,
            "updated_at": datetime.now(IST).isoformat(),
            "bars": [
                {
                    "date": b.bar_date.isoformat(),
                    "open": b.open,
                    "high": b.high,
                    "low": b.low,
                    "close": b.close,
                    "volume": b.volume,
                }
                for b in bars
            ],
        }
        path.write_text(json.dumps(payload), encoding="utf-8")

    def get_history(self, symbol: str, as_of: date) -> list[OhlcvBar]:
        try:
            clean = _validate_symbol(symbol)
        except ValueError as exc:
            log.warning("%s", exc)
            return []

        cached_raw = self._read_cache(clean)
        cached_bars = self._normalize_bars(cached_raw, as_of=as_of)
        if cached_bars and (as_of - cached_bars[-1].bar_date).days <= 2:
            return cached_bars

        client = self._client()
        try:
            token = client.resolve_instrument_token(clean)
            if not token:
                log.warning("Kite token missing for %s", clean)
                return cached_bars
            to_dt = datetime(as_of.year, as_of.month, as_of.day, 23, 59, tzinfo=IST)
            from_dt = to_dt - timedelta(days=self.lookback_days)
            candles = client.get_historical_candles(
                instrument_token=int(token),
                interval="day",
                from_date=from_dt,
                to_date=to_dt,
                continuous=False,
                oi=False,
            )
            fetched = self._normalize_bars(candles or [], as_of=as_of)
            if fetched:
                merged = {b.bar_date: b for b in cached_bars}
                for b in fetched:
                    merged[b.bar_date] = b
                ordered = [merged[k] for k in sorted(merged)]
                self._write_cache(clean, ordered)
                return ordered
        except Exception as exc:
            log.warning("Kite daily OHLCV fetch failed for %s: %s", clean, exc)
        return cached_bars


class CsvStockUniverseSource:
    """Manual monthly Nifty 500 constituent CSV loader (fail-closed if missing)."""

    source_name = "csv_nifty500"

    def __init__(self, data_dir: Path | str | None = None, filename: str = "nifty500_constituents.csv") -> None:
        self.data_dir = Path(data_dir) if data_dir is not None else DEFAULT_INVEST_DATA_DIR
        self.filename = filename

    def _resolve_csv_path(self, as_of: date) -> Path | None:
        if not self.data_dir.is_dir():
            return None
        dated: list[tuple[date, Path]] = []
        for p in self.data_dir.iterdir():
            if not p.is_file():
                continue
            m = _DATED_UNIVERSE_RE.match(p.name)
            if not m:
                continue
            yr, mo = int(m.group(1)), int(m.group(2))
            dy = int(m.group(3)) if m.group(3) else 1
            try:
                snap_date = date(yr, mo, dy)
            except ValueError:
                continue
            if snap_date <= as_of:
                dated.append((snap_date, p))
        if dated:
            dated.sort(key=lambda item: item[0])
            return dated[-1][1]
        fallback = self.data_dir / self.filename
        return fallback if fallback.is_file() else None

    def list_constituents(self, as_of: date) -> list[StockUniverseEntry]:
        path = self._resolve_csv_path(as_of)
        if path is None:
            log.warning("No Nifty 500 CSV found in %s for %s", self.data_dir, as_of)
            return []
        entries: list[StockUniverseEntry] = []
        seen: set[str] = set()
        try:
            with path.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    norm = {str(k).strip().lower(): str(v).strip() for k, v in row.items() if k is not None}
                    sym_raw = norm.get("symbol") or norm.get("ticker") or norm.get("nse_symbol") or ""
                    try:
                        sym = _validate_symbol(sym_raw)
                    except ValueError:
                        continue
                    if sym in seen:
                        continue
                    seen.add(sym)
                    sector = norm.get("sector") or norm.get("industry") or norm.get("basic industry") or "UNKNOWN"
                    in_idx_raw = norm.get("in_nifty500") or norm.get("in nifty 500")
                    in_idx = True if in_idx_raw is None or in_idx_raw == "" else _parse_bool(in_idx_raw)
                    entries.append(StockUniverseEntry(symbol=sym, sector=sector.upper(), in_nifty500=in_idx))
        except Exception as exc:
            log.warning("Failed reading Nifty 500 CSV %s: %s", path, exc)
            return []
        return entries


class CsvStockSurveillanceSource:
    """Manual/public weekly ASM/GSM + promoter pledge % CSV loader (fail-closed)."""

    source_name = "csv_surveillance"

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else (DEFAULT_INVEST_DATA_DIR / "surveillance.csv")
        self._cache_mtime: float = -1.0
        self._rows: dict[str, SurveillanceStatus] = {}

    def _load(self) -> dict[str, SurveillanceStatus]:
        if not self.path.is_file():
            return {}
        try:
            mtime = self.path.stat().st_mtime
            if mtime == self._cache_mtime:
                return self._rows
            rows: dict[str, SurveillanceStatus] = {}
            with self.path.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    norm = {str(k).strip().lower(): str(v).strip() for k, v in row.items() if k is not None}
                    sym_raw = norm.get("symbol") or ""
                    try:
                        sym = _validate_symbol(sym_raw)
                    except ValueError:
                        continue
                    pledge = _parse_optional_float(norm.get("promoter_pledge_pct"))
                    if pledge is None:
                        continue
                    under = _parse_bool(norm.get("under_asm_gsm") or norm.get("asm_gsm"))
                    rows[sym] = SurveillanceStatus(under_asm_gsm=under, promoter_pledge_pct=max(0.0, pledge))
            self._rows = rows
            self._cache_mtime = mtime
            return rows
        except Exception as exc:
            log.warning("Failed reading surveillance CSV %s: %s", self.path, exc)
            return {}

    def get_status(self, symbol: str, as_of: date) -> SurveillanceStatus | None:
        try:
            sym = _validate_symbol(symbol)
        except ValueError:
            return None
        return self._load().get(sym)


class CsvStockFundamentalsSource:
    """Fallback point-in-time fundamentals CSV (`filing_date <= as_of`, never leaks future)."""

    source_name = "csv_fundamentals"

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else (DEFAULT_INVEST_DATA_DIR / "fundamentals_pit.csv")
        self._cache_mtime: float = -1.0
        self._by_symbol: dict[str, list[FundamentalSnapshot]] = {}

    def _load(self) -> dict[str, list[FundamentalSnapshot]]:
        if not self.path.is_file():
            return {}
        try:
            mtime = self.path.stat().st_mtime
            if mtime == self._cache_mtime:
                return self._by_symbol
            grouped: dict[str, list[FundamentalSnapshot]] = {}
            with self.path.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    norm = {str(k).strip().lower(): str(v).strip() for k, v in row.items() if k is not None}
                    try:
                        sym = _validate_symbol(norm.get("symbol") or "")
                        kind = CompanyKind(str(norm.get("kind") or "NON_FINANCIAL").upper())
                        period_end = date.fromisoformat(norm["period_end"])
                        filing_date = date.fromisoformat(norm["filing_date"])
                    except (KeyError, ValueError):
                        continue
                    o1 = _parse_optional_float(norm.get("ocf_y1"))
                    o2 = _parse_optional_float(norm.get("ocf_y2"))
                    o3 = _parse_optional_float(norm.get("ocf_y3"))
                    ocf_3y = (o1, o2, o3) if (o1 is not None and o2 is not None and o3 is not None) else None
                    snap = FundamentalSnapshot(
                        symbol=sym,
                        kind=kind,
                        period_end=period_end,
                        filing_date=filing_date,
                        roce_3y_avg_pct=_parse_optional_float(norm.get("roce_3y_avg_pct")),
                        debt_to_equity=_parse_optional_float(norm.get("debt_to_equity")),
                        ocf_last_3y=ocf_3y,
                        pat_cagr_3y_pct=_parse_optional_float(norm.get("pat_cagr_3y_pct")),
                        ttm_eps=_parse_optional_float(norm.get("ttm_eps")),
                        roa_pct=_parse_optional_float(norm.get("roa_pct")),
                        gnpa_pct=_parse_optional_float(norm.get("gnpa_pct")),
                        nnpa_pct=_parse_optional_float(norm.get("nnpa_pct")),
                        roe_3y_avg_pct=_parse_optional_float(norm.get("roe_3y_avg_pct")),
                    )
                    grouped.setdefault(sym, []).append(snap)
            for snaps in grouped.values():
                snaps.sort(key=lambda s: (s.filing_date, s.period_end))
            self._by_symbol = grouped
            self._cache_mtime = mtime
            return grouped
        except Exception as exc:
            log.warning("Failed reading fundamentals CSV %s: %s", self.path, exc)
            return {}

    def get_latest_filing(self, symbol: str, as_of: date) -> FundamentalSnapshot | None:
        try:
            sym = _validate_symbol(symbol)
        except ValueError:
            return None
        candidates = [s for s in self._load().get(sym, []) if s.filing_date <= as_of]
        return candidates[-1] if candidates else None


class CompositeFundamentalsSource:
    """Primary-then-fallback FundamentalsSource (e.g. XBRL primary -> PIT CSV fallback)."""

    def __init__(
        self,
        primary: StockFundamentalsSource,
        fallback: StockFundamentalsSource | None = None,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        fb = f"+{fallback.source_name}" if fallback is not None else ""
        self.source_name = f"{primary.source_name}{fb}"

    def get_latest_filing(self, symbol: str, as_of: date) -> FundamentalSnapshot | None:
        snap = self.primary.get_latest_filing(symbol, as_of)
        if snap is not None:
            return snap
        if self.fallback is not None:
            return self.fallback.get_latest_filing(symbol, as_of)
        return None


class GoogleNewsRssSource:
    """Free, low-volume Google News RSS fetcher used strictly on final BUY candidates."""

    source_name = "google_news_rss"
    RSS_URL = "https://news.google.com/rss/search?q={query}&hl=en-IN&gl=IN&ceid=IN:en"

    def __init__(self, timeout_s: float = 10.0) -> None:
        self.timeout_s = timeout_s

    def get_headlines(self, instrument: str, as_of: date, limit: int = 5) -> list[str]:
        q = quote_plus(f"{instrument} NSE India stock OR mutual fund")
        try:
            resp = requests.get(
                self.RSS_URL.format(query=q),
                timeout=self.timeout_s,
                headers={"User-Agent": "NSEBOT-Invest/1.0 (personal tracking)"},
            )
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
            titles: list[str] = []
            for item in root.findall("./channel/item"):
                title = (item.findtext("title") or "").strip()
                if title:
                    titles.append(title)
                if len(titles) >= max(1, limit):
                    break
            return titles
        except Exception as exc:
            log.warning("Google News RSS failed for %s: %s", instrument, exc)
            return []
