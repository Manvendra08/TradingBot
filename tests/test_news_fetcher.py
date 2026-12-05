from datetime import datetime, timezone
from email.utils import format_datetime
import time
from unittest.mock import MagicMock, patch

import pytest

from src.fetchers.news_fetcher import _fetch_rss_feed, _is_noisy_ng_item, fetch_news


@pytest.fixture(autouse=True)
def clear_news_cache():
    """Clear news cache before each test."""
    from src.fetchers import news_fetcher

    news_fetcher._cache.clear()


def test_fetch_news_tv_dict_provider():
    """Test news fetcher when TradingView returns provider as a dictionary."""
    mock_payload = {
        "items": [
            {
                "published": int(time.time()),
                "title": "Natural Gas Price Rally Continue",
                "provider": {"name": "Reuters"},
                "storyPath": "/news/reuters-natural-gas-rally",
            }
        ]
    }

    mock_response = MagicMock()
    mock_response.content = b"mock content"
    mock_response.json.return_value = mock_payload
    mock_response.status_code = 200

    with (
        patch("requests.Session.get", return_value=mock_response) as mock_get,
        patch("src.fetchers.news_fetcher._fetch_ng_rss_sources", return_value=[]),
        patch("src.fetchers.news_fetcher._fetch_newsapi_news", return_value=[]) as mock_newsapi,
    ):
        data = fetch_news("NATURALGAS")
        mock_get.assert_called_once()
        mock_newsapi.assert_not_called()
        assert data["count_24h"] == 1
        assert data["items"][0]["provider"] == "Reuters"
        assert data["items"][0]["title"] == "Natural Gas Price Rally Continue"
        assert data["current_news_direction"] == "BULLISH"


def test_fetch_news_tv_str_provider():
    """Test news fetcher when TradingView returns provider as a string."""
    mock_payload = {
        "items": [
            {
                "published": int(time.time()),
                "title": "Crude Oil Falls On High Inventory",
                "provider": "reuters",
                "storyPath": "/news/reuters-crude-oil-falls",
            }
        ]
    }

    mock_response = MagicMock()
    mock_response.content = b"mock content"
    mock_response.json.return_value = mock_payload
    mock_response.status_code = 200

    with (
        patch("requests.Session.get", return_value=mock_response) as mock_get,
        patch("src.fetchers.news_fetcher._fetch_newsapi_news", return_value=[]),
    ):
        data = fetch_news("CRUDEOIL")
        mock_get.assert_called_once()
        assert data["count_24h"] == 1
        assert data["items"][0]["provider"] == "reuters"
        assert data["items"][0]["title"] == "Crude Oil Falls On High Inventory"
        assert data["current_news_direction"] == "BEARISH"


def test_fetch_news_tv_empty_or_missing_provider():
    """Test news fetcher when provider is None or missing entirely."""
    mock_payload = {
        "items": [
            {
                "published": int(time.time()),
                "title": "Crude Oil Intraday Outlook",
                "storyPath": "/news/outlook",
            }
        ]
    }

    mock_response = MagicMock()
    mock_response.content = b"mock content"
    mock_response.json.return_value = mock_payload
    mock_response.status_code = 200

    with (
        patch("requests.Session.get", return_value=mock_response) as mock_get,
        patch("src.fetchers.news_fetcher._fetch_newsapi_news", return_value=[]),
    ):
        data = fetch_news("CRUDEOIL")
        mock_get.assert_called_once()
        assert data["count_24h"] == 1
        assert data["items"][0]["provider"] == ""
        assert data["items"][0]["title"] == "Crude Oil Intraday Outlook"
        assert data["current_news_direction"] == "MIXED"


def test_fetch_rss_feed_ngi_summary_and_google_source_strip():
    """RSS parser extracts NGI summaries, strips Google News publisher suffix, and filters CFTC noise."""
    pub_rfc = format_datetime(datetime.now(timezone.utc))
    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <item>
          <title>Natural Gas Futures Drop on Milder Weather Forecasts - FXEmpire</title>
          <source url="https://www.fxempire.com">FXEmpire</source>
          <pubDate>{pub_rfc}</pubDate>
          <link>https://news.google.com/rss/articles/abc</link>
          <description>&lt;a href="https://news.google.com/rss/articles/abc"&gt;link&lt;/a&gt;</description>
        </item>
        <item>
          <title>Cold Blast Fuels Henry Hub Storage Draw Expectations</title>
          <pubDate>{pub_rfc}</pubDate>
          <link>https://www.naturalgasintel.com/cold-blast</link>
          <description>&lt;p&gt;Freezing Midwest temperatures lifted residential heating demand and tightened storage balances.&lt;/p&gt;</description>
        </item>
        <item>
          <title>CFTC Disaggregated Commitments: Nymex Natural Gas Futures</title>
          <pubDate>{pub_rfc}</pubDate>
          <link>https://example.com/cftc</link>
          <description>Weekly positioning table.</description>
        </item>
      </channel>
    </rss>""".encode("utf-8")

    mock_res = MagicMock(status_code=200, content=rss_xml)
    with patch("requests.get", return_value=mock_res):
        items = _fetch_rss_feed("https://example.com/feed.xml", "Natural Gas Intelligence", filter_ng=True)

    assert len(items) == 2
    assert items[0]["provider"] == "FXEmpire"
    assert items[0]["title"] == "Natural Gas Futures Drop on Milder Weather Forecasts"
    assert "summary" not in items[0]
    assert items[0]["score"] < 0

    assert items[1]["provider"] == "Natural Gas Intelligence"
    assert "Freezing Midwest temperatures" in items[1]["summary"]
    assert items[1]["score"] > 0


def test_ng_noise_filter_and_news_worker_summary():
    """Noise filter rejects CFTC/PR boilerplate and news_worker includes lead summaries."""
    from src.services.news_worker import _format_prompt_headlines

    assert _is_noisy_ng_item("CFTC Commitments: Nymex Natural Gas Futures - Dec 04") is True
    assert _is_noisy_ng_item("Arrow posts $32.5M of total oil and natural gas revenue in Q3") is True
    assert _is_noisy_ng_item("Here's What $10,000 in Energy Transfer Would Pay You in 2027", "Passive income pipeline machine") is True
    assert _is_noisy_ng_item("UK grid CEO steps down over blackout risk claims") is True
    assert _is_noisy_ng_item("Natural Gas Futures Drop on Warm Forecasts") is False
    assert _is_noisy_ng_item("Above-Normal US Temps Weigh on Nat-Gas Prices") is False

    from src.fetchers.news_fetcher import _news_sentiment_score
    assert _news_sentiment_score("Futures Rally Fades as Natural Gas Traders Sharpen Focus on Fundamentals") < 0
    assert _news_sentiment_score("U.S. Natural Gas Futures Give Back Some Gains — Market Talk") < 0
    assert _news_sentiment_score("Above-Normal US Temps Weigh on Nat-Gas Prices") < 0

    formatted = _format_prompt_headlines([
        {
            "title": "Futures Rally Fades as Natural Gas Traders Sharpen Focus on Fundamentals",
            "provider": "Natural Gas Intelligence",
            "published_at": "2026-12-04T19:57:42+00:00",
            "summary": "Weather models showed scant freezing demand across major consuming regions.",
        }
    ])
    assert len(formatted) == 1
    assert "Weather models showed scant freezing demand" in formatted[0]
