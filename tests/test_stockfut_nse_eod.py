"""Tests for NSE EOD fetcher using mocks and fixtures (no network calls)."""

from unittest.mock import MagicMock
import pytest
from src.fetchers.nse_eod_fetcher import NseEodFetcher, FetchError



@pytest.fixture(autouse=True)
def isolated_nse_fetcher(tmp_path, monkeypatch):
    monkeypatch.setattr("src.fetchers.nse_eod_fetcher.CACHE_DIR", tmp_path)
    monkeypatch.setattr("src.fetchers.nse_eod_fetcher.requests.get", lambda *a, **kw: MagicMock(status_code=503))


def test_parses_ban_list_fixture():
    fetcher = NseEodFetcher()
    mock_session = MagicMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "secBanList": ["IDEA", "SAIL", "pnb"]
    }
    mock_session.get.return_value = mock_resp
    fetcher._session = mock_session

    ban_set = fetcher.fetch_ban_list()
    assert ban_set == {"IDEA", "SAIL", "PNB"}


def test_mwpl_percent_as_float():
    fetcher = NseEodFetcher()
    mock_session = MagicMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "data": [
            {"symbol": "RELIANCE", "mwplPercentage": 45.5},
            {"symbol": "IDEA", "mwplPercentage": "86.2"},
        ]
    }
    mock_session.get.return_value = mock_resp
    fetcher._session = mock_session

    mwpl = fetcher.fetch_mwpl()
    assert mwpl["RELIANCE"] == 45.5
    assert mwpl["IDEA"] == 86.2


def test_fetch_failure_raises():
    fetcher = NseEodFetcher()
    mock_session = MagicMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 503
    mock_session.get.return_value = mock_resp
    fetcher._session = mock_session

    with pytest.raises(FetchError):
        fetcher.fetch_ban_list(require_current=True)


def test_archive_mwpl_uses_futures_equivalent_open_interest(monkeypatch):
    from datetime import date
    from io import BytesIO
    from zipfile import ZipFile

    report = BytesIO()
    with ZipFile(report, "w") as archive:
        archive.writestr(
            "combineoi_14122026.csv",
            "Date, ISIN, Scrip Name, NSE Symbol, MWPL, Open Interest, Future Equivalent Open Interest\n"
            "14-DEC-2026,IN0001,INFY,INFY,1000,1250,815\n"
            "13-DEC-2026,IN0002,TCS,TCS,1000,500,400\n",
        )

    def get_report(url, **kwargs):
        return MagicMock(ok=url.endswith("_14122026.zip"), content=report.getvalue())

    monkeypatch.setattr("src.fetchers.nse_eod_fetcher.requests.get", get_report)
    assert NseEodFetcher()._fetch_report_mwpl(date(2026, 12, 15)) == {"INFY": 81.5}
