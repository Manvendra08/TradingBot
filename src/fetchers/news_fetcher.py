"""
News Fetcher — reusable news sentiment module for the trading pipeline.

Extracted from dashboard_server.py to allow the scan pipeline (not just the UI)
to feed news context to the AI brain.

Supports:
  - NATURALGAS / CRUDEOIL: TradingView news API + NGI/Yahoo/Google Energy RSS
  - NIFTY / BANKNIFTY / FINNIFTY / MIDCPNIFTY / SENSEX: TradingView index mediator
    + RBI Press Releases + Hindu BusinessLine Stock Markets + Targeted Google News India

Returns: {items, count_24h, current_news_direction, news_score_current}
"""

from concurrent.futures import ThreadPoolExecutor
import html
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup

log = logging.getLogger(__name__)
# Suppress noisy urllib3 retry warnings for transient connection resets
logging.getLogger("urllib3.connectionpool").setLevel(logging.ERROR)

# ── NewsAPI.org ────────────────────────────────────────────────────────────
_NEWSAPI_BASE = "https://newsapi.org/v2/everything"
from config.settings import IST, NEWSAPI_KEY as _NEWSAPI_KEY

# Map symbols to NewsAPI search queries (Commodities only — NSE/BSE use Tier-1 India feeds)
_SYMBOL_NEWSAPI_QUERIES: dict[str, str] = {
    "NATURALGAS": "(\"Natural Gas\" OR \"Henry Hub\") AND (EIA OR storage OR weather OR LNG OR prices OR MCX)",
    "GOLD": "\"Gold\" AND (MCX OR commodity)",
    "SILVER": "\"Silver\" AND (MCX OR commodity)",
    "CRUDEOIL": "\"Crude Oil\" AND (MCX OR commodity)",
}

# ── TradingView News API (news-mediator live feed) ────────────────────────
_TV_NEWS_MEDIATOR = (
    "https://news-mediator.tradingview.com/public/news-flow/v2/news"
    "?filter=lang%3Aen&filter=symbol%3A{symbol}&client=landing&streaming=false&user_prostatus=non_pro"
)
_TV_COMMODITY_SYMBOLS: dict[str, str] = {
    "NATURALGAS": "NYMEX:NG1!",
    "CRUDEOIL": "MCX:CRUDEOIL1!",
}
_TV_INDEX_SYMBOLS: dict[str, str] = {
    "NIFTY": "NSE:NIFTY",
    "BANKNIFTY": "NSE:BANKNIFTY",
    "FINNIFTY": "NSE:BANKNIFTY",
    "MIDCPNIFTY": "NSE:NIFTY",
    "SENSEX": "BSE:SENSEX",
}

# ── India Equity & Macro Trusted RSS Sources ──────────────────────────────
_NSE_BSE_INDEX_SYMBOLS = frozenset({"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"})
_RBI_PRESS_RSS_URL = "https://www.rbi.org.in/pressreleases_rss.xml"
_HINDU_BL_STOCKS_RSS_URL = "https://www.thehindubusinessline.com/markets/stock-markets/feeder/default.rss"
_INDIA_PUBLISHERS_SITE_FILTER = (
    "(site:economictimes.indiatimes.com OR site:livemint.com OR site:moneycontrol.com OR "
    "site:business-standard.com OR site:cnbctv18.com OR site:ndtvprofit.com OR "
    "site:thehindubusinessline.com OR site:reuters.com)"
)
_GOOGLE_NEWS_INDIA_BROAD_URL = (
    f"https://news.google.com/rss/search?q="
    f"{quote('(\"Nifty\" OR \"Sensex\" OR \"RBI\" OR \"SEBI\" OR \"FII\" OR \"Indian stock market\") ' + _INDIA_PUBLISHERS_SITE_FILTER + ' when:2d')}"
    f"&hl=en-IN&gl=IN&ceid=IN:en"
)
_GOOGLE_NEWS_INDIA_BANK_URL = (
    f"https://news.google.com/rss/search?q="
    f"{quote('(\"Bank Nifty\" OR \"BankNifty\" OR \"Nifty Bank\" OR \"bank stocks\" OR (\"RBI\" AND (\"repo rate\" OR \"MPC\" OR \"liquidity\"))) ' + _INDIA_PUBLISHERS_SITE_FILTER + ' when:2d')}"
    f"&hl=en-IN&gl=IN&ceid=IN:en"
)

_INDIA_NOISE_PATTERNS = (
    re.compile(r"\b(?:multibagger|penny\s+stocks?|stocks?\s+to\s+buy|broker.?s?\s+call|target\s+price|stop[- ]loss)\b", re.I),
    re.compile(r"\b(?:gold\s+rate\s+today|silver\s+rate\s+today|sovereign\s+gold|petrol\s+price|diesel\s+price)\b", re.I),
    re.compile(r"\b(?:bitcoin|crypto|ethereum|ipl|cricket|isl\s+match|bollywood|trailer|box\s+office|mbbs|horoscope)\b", re.I),
    re.compile(r"\b(?:ipo\s+allotment|gmp\s+today|grey\s+market\s+premium|turns\s+rs\s+\d+|turned\s+rs\s+\d+)\b", re.I),
    re.compile(r"\b(?:form\s+4|sec\s+filing|passive\s+income|dividend\s+alert)\b", re.I),
    re.compile(r"\b(?:bank\s+holidays?|branches?\s+(?:will\s+be\s+)?closed|(?:car|home|personal|auto)\s+loans?|loan\s+interest\s+rates?|emi\b|fixed\s+deposit|fd\s+rates?|credit\s+card|credit\s+score)\b", re.I),
    re.compile(r"(?:\|\s*tag\s*\||(?:^|\s)[a-z0-9-]+(?:\+[a-z0-9-]+){2,})", re.I),
)

_INDIA_INDEX_RELEVANCE_RE = re.compile(
    r"\b(?:nifty|bank\s*nifty|banknifty|sensex|finnifty|midcap|nse|bse|india\s+vix|"
    r"rbi|mpc|repo\s+rate|reverse\s+repo|crr|slr|sebi|fii|dii|fpi|rupee|inr|"
    r"gdp|inflation|cpi|wpi|pmi|bond\s+yields?|g-?sec|dalal\s+street|"
    r"indian\s+(?:stocks?|equities|shares|markets?)|benchmark\s+(?:indices|index)|"
    r"hdfc\s+bank|icici\s+bank|sbi|kotak|axis\s+bank|reliance|infosys|tcs|"
    r"banking\s+stocks?|financial\s+stocks?|fed\s+rate|fomc|tariff)\b",
    re.I,
)

_RBI_POLICY_RELEVANCE_RE = re.compile(
    r"\b(?:mpc|monetary\s+policy|repo|reverse\s+repo|crr|slr|sdf|msf|liquidity|"
    r"forex|fx\s+reserves|rupee|inflation|gdp|lending|nbfc|credit|rate\s+(?:cut|hike|hold|pause))\b",
    re.I,
)

# ── Natural Gas Trusted RSS Sources ───────────────────────────────────────
_NGI_RSS_URL = "https://www.naturalgasintel.com/feed/"
_YAHOO_NG_RSS_URL = "https://feeds.finance.yahoo.com/rss/2.0/headline?s=NG=F&region=US&lang=en-US"
_GOOGLE_NEWS_NG_QUERY = (
    '("natural gas" OR "Henry Hub" OR NYMEX) '
    '(weather OR storage OR EIA OR LNG OR freeze OR warm OR production OR pipeline) '
    '(site:naturalgasintel.com OR site:fxempire.com OR site:oilprice.com OR '
    'site:reuters.com OR site:barchart.com OR site:investing.com OR '
    'site:wsj.com OR site:rigzone.com) when:2d'
)
_GOOGLE_NEWS_NG_RSS_URL = (
    f"https://news.google.com/rss/search?q={quote(_GOOGLE_NEWS_NG_QUERY)}&hl=en-US&gl=US&ceid=US:en"
)

_NG_NOISE_PATTERNS = (
    re.compile(r"\bcftc\s+(?:disaggregated\s+)?commitments\b", re.I),
    re.compile(r"\b(?:q[1-4]|first|second|third|fourth)[- ]quarter\s+(?:results|earnings|revenue)\b", re.I),
    re.compile(r"\b(?:key takeaways for long-term investors|dividend|stock split)\b", re.I),
    re.compile(r"\bposts?\s+\$[\d.,]+[mb]\s+of\s+total\b", re.I),
    re.compile(r"\bwhat\s+\$[\d,]+\s+in\b", re.I),
    re.compile(r"\b(?:passive\s+income|income\s+machine|should\s+you\s+buy|better\s+buy|stocks?\s+to\s+buy|billion\s+backlog)\b", re.I),
)

_NG_RELEVANCE_RE = re.compile(
    r"\b(?:natural\s+gas|nat[-\s]?gas|natgas|henry\s+hub|nymex|mcx|lng|eia|"
    r"hdd|cdd|feedgas|rig\s+count|"
    r"gas\s+(?:prices?|futures?|demand|supply|production|output|storage|pipeline|glut|draw|build))\b",
    re.I,
)

# ── In-memory cache ──────────────────────────────────────────────────────
_cache: dict[str, tuple[float, dict]] = {}
_CACHE_TTL = 600  # 10 minutes


def _cache_get(key: str) -> dict | None:
    if key in _cache:
        ts, data = _cache[key]
        if time.time() - ts < _CACHE_TTL:
            return data
    return None


def _cache_set(key: str, data: dict) -> dict:
    _cache[key] = (time.time(), data)
    return data


# ── Sentiment scoring ────────────────────────────────────────────────────

_POS_WORDS = [
    "rally",
    "rises",
    "rise",
    "gain",
    "surge",
    "jump",
    "bullish",
    "tight",
    "demand",
    "up",
    "climb",
    "soar",
    "recover",
    "rebound",
]
_NEG_WORDS = [
    "fall",
    "falls",
    "drop",
    "retreat",
    "decline",
    "slump",
    "bearish",
    "oversupply",
    "cools",
    "down",
    "crash",
    "plunge",
    "weak",
    "tumble",
    "builds",
    "build",
    "surplus",
    "ample",
    "glut",
]

# Commodity-context overrides for NATURALGAS:
# Differentiates between actual supply gluts vs standard seasonal injections.
# In injection season (Apr-Oct), storage builds are normal; builds below expectations
# or below the 5-year average are bullish (surplus erosion).

# Price action overrides (authoritative direction of price movement)
_NG_PRICE_BEARISH = [
    r"(?:natural\s+gas|nat[-\s]?gas|gas|prices?|futures?|nymex|mcx|henry\s+hub)\s+(?:tumbles?|tumbled|plunges?|plunged|slumps?|slumped|slides?|slid|drops?|dropped|fell|falls?|crashes?|crashed|tanks?|tanked|sinks?|sank|fades?|faded|retreats?|retreated)",
    r"(?:spot|futures?|gas)\s+price\s+(?:slump|slide|drop|selloff|sell-off|rout)",
    r"(?:rally|gains?|surge|rebound|winning\s+streak)\s+(?:fades?|faded|stalls?|stalled|fizzles?|fizzled|snaps?|snapped)",
    r"(?:give|gives|gave)\s+back\s+(?:some\s+)?gains?",
    r"(?:weighs?|weighed|pressures?|pressured)\s+on\s+(?:nat[-\s]?gas|natural\s+gas|gas)?\s*(?:prices?|futures?)",
    r"(?:tumbles?|tumbled|plunges?|plunged|slumps?|slumped|slides?|slid|drops?|dropped|fell|falls?|crashes?|crashed|tanks?|tanked|sinks?|sank)\s+(?:more than|over|by)?\s*\d+%",
    r"(?:sharp|heavy|steep|severe)\s+(?:sell-off|selling|slide|drop|fall|decline|retreat)",
    r"(?:long\s+unwinding|liquidation\s+pressure|bearish\s+breakdown)",
    r"(?:cuts?|cut|slashes?|slashed|lowers?|lowered)\s+.*?(?:price\s+)?(?:forecast|target|outlook)",
]

_NG_PRICE_BULLISH = [
    r"(?:natural\s+gas|gas|prices?|futures?|nymex|mcx|henry\s+hub)\s+(?:surges?|surged|jumps?|jumped|soars?|soared|climbs?|climbed|rallies|rallied|spikes?|spiked|gains?|gained|rises?|rose)",
    r"(?:surges?|surged|jumps?|jumped|soars?|soared|climbs?|climbed|rallies|rallied|spikes?|spiked|gains?|gained|rises?|rose)\s+(?:more than|over|by)?\s*\d+%",
    r"(?:bullish\s+breakout|covering\s+rally|short\s+squeeze|sharp\s+rebound)",
    r"(?:raises?|raised|hikes?|hiked|lifts?|lifted)\s+.*?(?:price\s+)?(?:forecast|target|outlook)",
]

_NG_STORAGE_BULLISH = [
    r"(?:storage|build|injection)\s+.*?below\s+(?:the\s+)?(?:five-year|5-year|consensus|forecast|average)",
    r"(?:storage|build|injection)\s+(?:misses?|below|smaller|trails?|lags?|underperforms?|less than)",
    r"(?:smaller|lesser|modest|meager|subdued|weak|lean)\s+(?:than expected|than average)?\s*(?:build|injection|addition)",
    r"(?:surplus|cushion)\s+(?:shrinks?|narrows?|erodes?|tightens?|slims?|declines?|contracts?)",
    r"(?:deficit|draw)\s+(?:widens?|expands?|deepens?|accelerates?)",
    r"(?:production|output)\s+(?:drops?|falls?|dips?|curtailed|curtailments?|slides?|declines?|slumps?|cuts?)",
    r"(?:pipeline|gathering|field)\s+(?:maintenance|outage|freeze|curtailment|constraint)",
    r"(?:tight|tightening)\s+(?:suppl(?:y|ies)|market|balance|physical)",
    r"(?:short-covering|short squeeze|covering rally|expiry squeeze|rollover squeeze)",
]

_NG_STORAGE_BEARISH = [
    r"(?:storage|build|injection)\s+.*?exceed(?:s|ed|ing)?\s+(?:the\s+)?(?:five-year|5-year|consensus|forecast|average)",
    r"(?:storage|build|injection)\s+(?:beats?|exceeds?|tops?|larger|surpasses?|higher than)",
    r"(?:heavier|massive|huge|strong|oversized|jumbo|monster)\s+(?:than expected|than average)?\s*(?:build|injection|addition)",
    r"(?:surplus|cushion)\s+(?:swells?|grows?|widens?|expands?|balloons?|rises?)",
    r"(?:glut|oversupply|abundant supply|record production)",
    r"(?:production|output)\s+(?:record|rises?|jumps?|surges?|hits?\s+record|climbs?|raised)",
    r"(?:raises?|raised|hikes?|hiked|lifts?|lifted|increases?|increased)\s+.*?(?:production|output)\s+forecast",
    r"storage\s+.*?(?:above|higher than|exceeding)\s+.*?(?:five-year|5-year|seasonal|average)",
    r"inventories\s+(?:above|exceeding)\s+(?:the\s+)?(?:seasonal|five-year|5-year)\s+average",
    r"(?:ample|comfortable|record|high)\s+(?:domestic\s+)?(?:supplies|storage\s+levels?|inventories)\s+(?:continue\s+to\s+)?weigh",
    r"(?:weak|slumping|lagging)\s+(?:feedgas|lng exports?|cooling demand|heating demand)",
]

_NG_DEMAND_BEARISH = [
    r"(?:mild|milder|warm|warmer|above[- ]normal|unseasonabl[ey]\s+warm)\s+(?:us\s+)?(?:weather|temperatures?|temps?|forecasts?|conditions?|outlook|trends?|pattern|winter)",
    r"(?:weather|forecast|model)\s+(?:shifts?|turns?|reverses?|trends?)\s+(?:mild|warmer|bearish)",
    r"scant\s+(?:freezing|cold|heating)",
    r"(?:weak|slumping|lagging|falling|reduced|lower|soft|tepid|sluggish)\s+(?:heating\s+demand|cooling\s+demand|gas\s+demand|feedgas|consumption|demand)",
    r"(?:heating|cooling|feedgas|gas)\s+demand\s+(?:drops?|falls?|plunges?|slumps?|dips?|declines?|evaporates?|contracts?)",
    r"demand\s+(?:destruction|slump|weakness|plunge)",
    r"(?:fewer|loss\s+of|reduced|lower)\s+(?:heating\s+degree\s+days|hdd|cooling\s+degree\s+days|cdd)",
]

_NG_DEMAND_BULLISH = [
    r"demand\s+(?:rises?|increases?|grows?|climbs?|surges?|jumps?|soars?|spikes?)",
    r"(?:cold|freezing|winter|polar|arctic|icy)\s+(?:weather|forecast|snap|wave|blast|temperatures?)",
    r"(?:higher|strong|robust|soaring|surging|spiking|rising|elevated|peak|boosted?)\s+heating\s+(?:demand|degree|needs?|loads?)",
    r"heating\s+(?:demand|loads?|needs?)\s+(?:rises?|jumps?|soars?|spikes?|surges?|climbs?|increases?)",
    r"(?:cooling|heatwave|record heat|blistering)\s+(?:demand|wave|load|degrees?)",
    r"(?:lng|liquefied)\s+(?:exports?|demand|shipments?|cargoes?|feedgas)\s+(?:rises?|increases?|grow|climb|surge|jump|hit|record)",
    r"(?:exports?|exporting)\s+(?:rises?|increases?|grows?|climbs?|surges?)",
    r"(?:freeze|freezing|cold|winter)\s+(?:drives?|fuels?|boosts?|supports?|lifts?)\s+(?:prices?|demand|rally)",
]


def _news_sentiment_score(title: str, symbol: str = "") -> int:
    t = (title or "").lower()
    sym_parts = (symbol or "").upper().strip().split()
    sym = sym_parts[0] if sym_parts else ""

    # India equity/index headlines: evaluate explicit index/market price direction first
    # so e.g. "Markets stage sharp recovery after RBI hike" is not inverted by macro/NG words.
    if sym in _NSE_BSE_INDEX_SYMBOLS:
        eq_bear = (
            r"(?:snaps?|wipes?\s+out|gives?\s+up|erases?|pares?|loses?)\s+(?:\d+[- ]day\s+)?(?:winning\s+(?:run|streak)|early\s+gains?|gains?|rally)",
            r"(?:sensex|nifty|bank\s*nifty|markets?|equit(?:y|ies)|stocks?|banks?)\s+.*?"
            r"(?:tumbles?|tumbled|plunges?|plunged|slumps?|slumped|slides?|slid|drops?|dropped|"
            r"fell|falls?|crashes?|crashed|tanks?|tanked|sinks?|sank|retreats?|retreated|"
            r"end(?:s|ed)?\s+lower|sell-?off|losses|skids?|drags?)",
            r"(?:fii|fpi)\s+(?:selling|outflows?|dump|net\s+sellers?)",
            r"(?:hawkish|rate\s+hike)\b(?!.*(?:recovery|rebound|higher|rise|rises|rose|gains?|rally|rallied))",
        )
        eq_bull = (
            r"(?:sensex|nifty|bank\s*nifty|markets?|equit(?:y|ies)|stocks?|banks?)\s+.*?"
            r"(?:rally|rallies|rallied|surges?|surged|jumps?|jumped|soars?|soared|climbs?|climbed|"
            r"gains?|gained|rises?|rose|rebound|rebounds|recovery|recovers?|recovered|end(?:s|ed)?\s+higher|"
            r"record\s+high|all[- ]time\s+high|winning\s+(?:run|streak))",
            r"(?:fii|fpi)\s+(?:buying|inflows?|net\s+buyers?)",
            r"(?:rate\s+cut|dovish|ltcg\s+relief|stimulus)",
        )
        for pat in eq_bear:
            if re.search(pat, t):
                return -1
        for pat in eq_bull:
            if re.search(pat, t):
                return 1

        score = 0
        for w in _POS_WORDS:
            if re.search(r"\b" + re.escape(w) + r"\b", t):
                score += 1
        for w in _NEG_WORDS:
            if w in ("build", "builds", "ample", "surplus"):
                continue  # NG storage semantics do not apply to equities
            if re.search(r"\b" + re.escape(w) + r"\b", t):
                score -= 1
        return score

    # 1. Authoritative price-action movements in the headline or text take top priority
    for pat in _NG_PRICE_BEARISH:
        if re.search(pat, t):
            return -1
    for pat in _NG_PRICE_BULLISH:
        if re.search(pat, t):
            return 1

    # 2. Fundamental supply/demand/weather overrides
    # Bearish physical signals take precedence over secondary context
    for pat in _NG_STORAGE_BEARISH:
        if re.search(pat, t):
            return -1
    for pat in _NG_DEMAND_BEARISH:
        if re.search(pat, t):
            return -1
    for pat in _NG_STORAGE_BULLISH:
        if re.search(pat, t):
            return 1
    for pat in _NG_DEMAND_BULLISH:
        if re.search(pat, t):
            return 1

    # 3. Check for generic seasonal build mentions without qualifiers
    # In injection season (Apr-Oct), an injection on its own is neutral, NOT bearish!
    current_month = datetime.now(timezone.utc).month
    is_injection_season = 4 <= current_month <= 10
    if is_injection_season and re.search(r"storage\s+(?:rises?|builds?|increases?)", t):
        # Unless labeled "glut" or "oversupply", do not penalize as bearish
        if not re.search(r"(?:glut|oversupply|excess|plunge|crash)", t):
            return 0  # Neutral operational build

    # 4. Standard dictionary word matching
    score = 0
    for w in _POS_WORDS:
        if re.search(r'\b' + re.escape(w) + r'\b', t):
            score += 1
    for w in _NEG_WORDS:
        if re.search(r'\b' + re.escape(w) + r'\b', t):
            score -= 1
    return score


def _dir_label(score: float) -> str:
    if score >= 0.35:
        return "BULLISH"
    if score <= -0.35:
        return "BEARISH"
    return "MIXED"


# ── Fetchers ─────────────────────────────────────────────────────────────


def _fetch_tv_news(symbol: str, stream_sym: str) -> dict:
    """Fetch TradingView news headlines (last 48h) for any mapped TradingView symbol."""
    if not stream_sym:
        return _empty_news()

    url = _TV_NEWS_MEDIATOR.format(symbol=quote(stream_sym, safe=""))

    try:
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry

        retry_strategy = Retry(
            total=2,
            backoff_factor=0.5,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        session = requests.Session()
        session.mount("https://", adapter)

        log.debug("[news] Sending request to TradingView for %s (%s)", symbol, stream_sym)
        res = session.get(
            url,
            timeout=20,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept": "application/json",
            },
        )
        log.debug(
            "[news] Received response status %s from TradingView for %s",
            res.status_code,
            symbol,
        )
        res.raise_for_status()
        payload = res.json() if res.content else {}
        items = payload.get("items") if isinstance(payload, dict) else []
        cutoff = int(time.time()) - (2 * 86400)
        rows = []
        for item in items or []:
            pub = int(item.get("published") or 0)
            if pub < cutoff:
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            prov_val = item.get("provider")
            if isinstance(prov_val, dict):
                provider = (prov_val.get("name") or "").strip()
            elif isinstance(prov_val, str):
                provider = prov_val.strip()
            else:
                provider = ""
            story_path = str(item.get("storyPath") or "").strip()
            story_url = (
                f"https://in.tradingview.com{story_path}"
                if story_path.startswith("/")
                else ""
            )
            rows.append(
                {
                    "title": title,
                    "provider": provider,
                    "published": pub,
                    "published_at": datetime.fromtimestamp(
                        pub, timezone.utc
                    ).isoformat(),
                    "url": story_url,
                    "score": _news_sentiment_score(title, symbol=symbol),
                }
            )
        rows.sort(key=lambda x: x["published"], reverse=True)
        current_items = rows[:5]
        current_score = (
            (sum(r["score"] for r in current_items) / len(current_items))
            if current_items
            else 0.0
        )
        day_score = (sum(r["score"] for r in rows) / len(rows)) if rows else 0.0
        return {
            "items": rows[:15],
            "count_24h": len(rows),
            "current_news_direction": _dir_label(current_score),
            "news_score_current": round(current_score, 3),
            "news_score_day": round(day_score, 3),
        }
    except Exception as exc:
        log.warning("news fetch failed for %s: %s", symbol, exc)
        return _empty_news()


def _fetch_tv_commodity_news(symbol: str) -> dict:
    """Fetch TradingView commodity news headlines (last 48h)."""
    return _fetch_tv_news(symbol, _TV_COMMODITY_SYMBOLS.get(symbol, ""))


def _fetch_tv_index_news(symbol: str) -> dict:
    """Fetch TradingView NSE/BSE index news headlines (last 48h)."""
    return _fetch_tv_news(symbol, _TV_INDEX_SYMBOLS.get(symbol, ""))


def _empty_news() -> dict:
    return {
        "items": [],
        "count_24h": 0,
        "current_news_direction": "MIXED",
        "news_score_current": 0.0,
        "news_score_day": 0.0,
    }


# ── NewsAPI.org Fetcher ──────────────────────────────────────────────────────


def _fetch_newsapi_news(symbol: str) -> list[dict]:
    """
    Fetch Indian-market news from NewsAPI.org as a supplemental source.
    Free tier: 100 req/day, only articles from last 24h.
    Returns list of items in the same format as other fetchers.
    """
    api_key = _NEWSAPI_KEY
    if not api_key:
        log.debug("[newsapi] NEWSAPI_KEY not configured, skipping")
        return []

    query = _SYMBOL_NEWSAPI_QUERIES.get(symbol.upper())
    if not query:
        return []

    try:
        params = {
            "q": query,
            "language": "en",
            "sortBy": "publishedAt",
            "pageSize": 20,
            "apiKey": api_key,
        }
        log.debug("[newsapi] Fetching news for %s with query: %s", symbol, query)
        res = requests.get(_NEWSAPI_BASE, params=params, timeout=15)
        res.raise_for_status()
        payload = res.json()

        if payload.get("status") != "ok":
            log.warning(
                "[newsapi] API returned status=%s for %s",
                payload.get("status"),
                symbol,
            )
            return []

        articles = payload.get("articles") or []
        rows = []
        now_ts = int(time.time())
        # Free tier articles may be up to ~48h old; use a 48h cutoff
        # to ensure we capture them despite staggered API caching
        cutoff = now_ts - (2 * 86400)

        for art in articles:
            title = (art.get("title") or "").strip()
            if not title:
                continue
            # Parse publishedAt to timestamp
            pub_str = art.get("publishedAt") or ""
            pub_ts = now_ts
            if pub_str:
                try:
                    dt = datetime.fromisoformat(pub_str.replace("Z", "+00:00"))
                    pub_ts = int(dt.timestamp())
                except (ValueError, TypeError):
                    pass

            if pub_ts < cutoff:
                continue

            source_info = art.get("source") or {}
            provider = source_info.get("name") or "NewsAPI"
            url = art.get("url") or ""
            description = (art.get("description") or "").strip()

            rows.append(
                {
                    "title": title,
                    "provider": provider,
                    "published": pub_ts,
                    "published_at": datetime.fromtimestamp(
                        pub_ts, timezone.utc
                    ).isoformat(),
                    "url": url,
                    "score": _news_sentiment_score(title + " " + description),
                }
            )

        rows.sort(key=lambda x: x["published"], reverse=True)

        # Freshness tightening: free-tier NewsAPI can serve articles up to
        # ~48h old, and stale headlines previously dominated intraday verdicts.
        # Prefer a tight window and fall back progressively rather than
        # returning an empty pool:
        #   NSE market hours (weekday 09:15-15:30 IST) -> <=12h, then <=24h
        #   off-hours                                  -> <=24h
        # If neither window has articles, keep the full 48h pool.
        now_ist = datetime.now(IST)
        in_market_hours = now_ist.weekday() < 5 and (
            (now_ist.hour == 9 and now_ist.minute >= 15)
            or (10 <= now_ist.hour <= 14)
            or (now_ist.hour == 15 and now_ist.minute < 30)
        )
        for hours in ((12, 24) if in_market_hours else (24,)):
            fresh = [r for r in rows if r["published"] >= now_ts - hours * 3600]
            if fresh:
                rows = fresh
                break
        log.debug(
            "[newsapi] Fetched %d articles for %s after freshness window (%s)",
            len(rows), symbol, "market-hours" if in_market_hours else "off-hours",
        )
        return rows

    except requests.exceptions.Timeout:
        log.debug("[newsapi] Timeout fetching news for %s", symbol)
        return []
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else "?"
        if status == 426:
            log.debug(
                "[newsapi] HTTP 426 (upgrade required) for %s — free tier may"
                " be exhausted today",
                symbol,
            )
        else:
            log.debug(
                "[newsapi] HTTP %s fetching news for %s: %s",
                status,
                symbol,
                e,
            )
        return []
    except Exception as exc:
        log.debug("[newsapi] Failed to fetch news for %s: %s", symbol, exc)
        return []


# ── India Equity & NG RSS Scrapers & Noise Filtering ─────────────────────


def _is_noisy_ng_item(title: str, summary: str = "") -> bool:
    """Reject CFTC boilerplate, corporate earnings PR, and off-topic items."""
    text = f"{title} {summary}".strip()
    if any(pat.search(text) for pat in _NG_NOISE_PATTERNS):
        return True
    return not _NG_RELEVANCE_RE.search(text)


def _is_noisy_india_item(title: str, summary: str = "", rbi_only: bool = False) -> bool:
    """Keep only high-signal Indian index/macro/policy headlines; drop promo/clickbait/sports."""
    text = f"{title} {summary}".strip()
    if any(pat.search(text) for pat in _INDIA_NOISE_PATTERNS):
        return True
    if rbi_only:
        return not _RBI_POLICY_RELEVANCE_RE.search(text)
    return not _INDIA_INDEX_RELEVANCE_RE.search(text)


def _clean_rss_summary(raw_desc: str, title: str) -> str:
    """Strip HTML tags/Google News link boilerplate from an RSS description."""
    if not raw_desc or "news.google.com/rss/articles" in raw_desc:
        return ""
    text = BeautifulSoup(html.unescape(raw_desc), "html.parser").get_text(" ", strip=True)
    text = " ".join(text.split()).strip()
    if not text or text.lower() == title.lower():
        return ""
    return text[:220]


def _parse_rss_timestamp(pub_str: str, naive_tz=timezone.utc) -> int | None:
    """Parse RFC-822 or ISO-8601 feed timestamps to UTC epoch seconds."""
    if not pub_str:
        return None
    raw = pub_str.strip()
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=naive_tz)
        return int(dt.timestamp())
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=naive_tz)
        return int(dt.timestamp())
    except Exception:
        return None


def _fetch_rss_feed(
    url: str,
    default_provider: str,
    cutoff_sec: int = 2 * 86400,
    max_items: int = 15,
    filter_ng: bool = True,
    item_filter=None,
    symbol: str = "",
    naive_tz=timezone.utc,
) -> list[dict]:
    """Fetch and normalize an RSS/Atom feed into standard news_fetcher items."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    }
    rows: list[dict] = []
    cutoff = int(time.time()) - cutoff_sec
    try:
        res = requests.get(url, headers=headers, timeout=10)
        if res.status_code != 200 or not res.content:
            log.debug("[news_fetcher] RSS %s returned HTTP %s", default_provider, res.status_code)
            return rows

        root = ET.fromstring(res.content)
        entries = root.findall(".//item")
        is_atom = False
        if not entries:
            entries = root.findall(".//{http://www.w3.org/2005/Atom}entry")
            is_atom = True

        for entry in entries:
            if is_atom:
                raw_title = entry.findtext("{http://www.w3.org/2005/Atom}title") or ""
                pub_raw = (
                    entry.findtext("{http://www.w3.org/2005/Atom}published")
                    or entry.findtext("{http://www.w3.org/2005/Atom}updated")
                    or ""
                )
                desc_raw = entry.findtext("{http://www.w3.org/2005/Atom}summary") or ""
                link_el = entry.find("{http://www.w3.org/2005/Atom}link")
                link = (link_el.get("href") or "") if link_el is not None else ""
                src_el = None
            else:
                raw_title = entry.findtext("title") or ""
                pub_raw = entry.findtext("pubDate") or entry.findtext("{http://purl.org/dc/elements/1.1/}date") or ""
                desc_raw = entry.findtext("description") or ""
                link = (entry.findtext("link") or "").strip()
                src_el = entry.find("source")

            title = " ".join(html.unescape(raw_title).split()).strip()
            if not title:
                continue

            provider = (src_el.text or "").strip() if src_el is not None and src_el.text else default_provider
            # Google News RSS appends " - <Publisher>" to the title; strip it so cross-source dedup matches
            if src_el is not None and provider and title.endswith(f" - {provider}"):
                title = title[: -len(provider) - 3].strip()
            if " | " in provider:
                provider = provider.split(" | ")[-1].strip()

            pub_ts = _parse_rss_timestamp(pub_raw, naive_tz=naive_tz)
            if pub_ts is not None and pub_ts < cutoff:
                continue

            summary = _clean_rss_summary(desc_raw, title)
            if filter_ng and _is_noisy_ng_item(title, summary):
                continue
            if item_filter is not None and item_filter(title, summary):
                continue

            item: dict = {
                "title": title,
                "provider": provider,
                "published": pub_ts,
                "published_at": datetime.fromtimestamp(pub_ts, timezone.utc).isoformat() if pub_ts is not None else None,
                "url": link,
                "score": _news_sentiment_score(f"{title} {summary}".strip(), symbol=symbol),
            }
            if summary:
                item["summary"] = summary
            rows.append(item)
            if len(rows) >= max_items:
                break
    except Exception as exc:
        log.warning("[news_fetcher] RSS fetch failed for %s: %s", default_provider, exc)
    return rows


def _fetch_ng_rss_sources() -> list[dict]:
    """Fetch NATURALGAS news from verified primary & desk RSS feeds."""
    items: list[dict] = []
    items.extend(_fetch_rss_feed(_NGI_RSS_URL, "Natural Gas Intelligence", max_items=10, filter_ng=True))
    items.extend(_fetch_rss_feed(_YAHOO_NG_RSS_URL, "Yahoo Finance", max_items=10, filter_ng=True))
    items.extend(_fetch_rss_feed(_GOOGLE_NEWS_NG_RSS_URL, "Google News Energy", max_items=15, filter_ng=True))
    return items


def _fetch_india_index_rss_sources(symbol: str) -> list[dict]:
    """Fetch verified Indian market, RBI policy, and index news feeds in parallel."""
    gnews_url = (
        _GOOGLE_NEWS_INDIA_BANK_URL
        if symbol in ("BANKNIFTY", "FINNIFTY")
        else _GOOGLE_NEWS_INDIA_BROAD_URL
    )
    feed_specs = [
        (gnews_url, "Google News India", 15, False, timezone.utc),
        (_HINDU_BL_STOCKS_RSS_URL, "Hindu BusinessLine", 12, False, timezone.utc),
        (_RBI_PRESS_RSS_URL, "RBI", 6, True, IST),
    ]
    items: list[dict] = []
    with ThreadPoolExecutor(max_workers=len(feed_specs)) as pool:
        futures = [
            pool.submit(
                _fetch_rss_feed,
                url,
                provider,
                2 * 86400,
                limit,
                False,
                lambda t, s, _rbi=rbi_only: _is_noisy_india_item(t, s, rbi_only=_rbi),
                symbol,
                feed_tz,
            )
            for url, provider, limit, rbi_only, feed_tz in feed_specs
        ]
        for fut in futures:
            try:
                items.extend(fut.result())
            except Exception as exc:
                log.debug("[news_fetcher] India RSS feed task failed: %s", exc)
    return items


# ── Public API ───────────────────────────────────────────────────────────


def fetch_news(symbol: str) -> dict:
    """
    Fetch latest news and sentiment for a symbol.
    Returns cached result if available (10-min TTL).

    Returns:
        {
            "items": list[{title, provider, score, ...}],
            "count_24h": int,
            "current_news_direction": "BULLISH" | "BEARISH" | "MIXED",
            "news_score_current": float,
            "news_score_day": float,
        }
    """
    sym_parts = (symbol or "").upper().strip().split()
    sym = sym_parts[0] if sym_parts else ""
    if not sym:
        return _empty_news()
    cache_key = f"news:{sym}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    # Step 1: Fetch symbol-specific primary sources
    primary_items: list[dict] = []
    if sym in _NSE_BSE_INDEX_SYMBOLS:
        with ThreadPoolExecutor(max_workers=2) as pool:
            tv_fut = pool.submit(_fetch_tv_index_news, sym)
            rss_fut = pool.submit(_fetch_india_index_rss_sources, sym)
            try:
                primary_items.extend(tv_fut.result().get("items", []))
            except Exception as exc:
                log.debug("[news_fetcher] TV index fetch failed for %s: %s", sym, exc)
            try:
                primary_items.extend(rss_fut.result())
            except Exception as exc:
                log.debug("[news_fetcher] RSS index fetch failed for %s: %s", sym, exc)
    elif sym in ("NATURALGAS", "CRUDEOIL"):
        tv_result = _fetch_tv_commodity_news(sym)
        primary_items = tv_result.get("items", [])
        if sym == "NATURALGAS":
            primary_items = [
                it for it in primary_items
                if not _is_noisy_ng_item(it.get("title", ""), it.get("summary", ""))
            ]
            primary_items.extend(_fetch_ng_rss_sources())

    # Step 2: Supplement with NewsAPI.org for non-index commodities (only as empty-pool fallback
    # for NATURALGAS since free-tier NewsAPI has ~24h delay and high noise on gas queries)
    newsapi_items = []
    if sym not in _NSE_BSE_INDEX_SYMBOLS:
        if sym != "NATURALGAS" or not primary_items:
            newsapi_items = _fetch_newsapi_news(sym)

    # Step 3: Merge — deduplicate by title (fuzzy), prefer primary source order
    seen_titles: set[str] = set()
    merged: list[dict] = []

    def _title_fingerprint(title: str) -> str:
        """Create a fuzzy fingerprint for dedup — lowercase, strip common news boilerplate."""
        import re
        t = title.lower().strip()
        # Remove common prefixes/suffixes that vary between sources
        t = re.sub(r'\b(today|yesterday|shares?|stock|price|market|news|highlights|update)\b', '', t)
        # Normalize whitespace
        t = re.sub(r'\s+', ' ', t).strip()
        # Take first 60 chars for comparison
        return t[:60]

    for item in primary_items + newsapi_items:
        t = item["title"]
        fp = _title_fingerprint(t)
        is_dup = t in seen_titles or (len(fp) >= 12 and fp in seen_titles)
        if not is_dup:
            seen_titles.add(t)
            if len(fp) >= 12:
                seen_titles.add(fp)
            merged.append(item)

    # Recency sort — but only across genuinely timestamped items. Scraped
    # ICICIDirect commentary has no real publish timestamp (published=None);
    # faking it with time.time() previously hoisted stale commentary to the
    # top and drove wrong bullish verdicts on down markets. Undated items
    # keep source order and go last.
    timestamped = [x for x in merged if x.get("published") is not None]
    undated = [x for x in merged if x.get("published") is None]
    timestamped.sort(key=lambda x: x["published"], reverse=True)
    merged = timestamped + undated

    current_items = merged[:5]
    current_score = (
        (sum(r["score"] for r in current_items) / len(current_items))
        if current_items
        else 0.0
    )
    day_score = (sum(r["score"] for r in merged) / len(merged)) if merged else 0.0

    result = {
        "items": merged[:10],
        "count_24h": len(merged),
        "current_news_direction": _dir_label(current_score),
        "news_score_current": round(current_score, 3),
        "news_score_day": round(day_score, 3),
    }
    return _cache_set(cache_key, result)
