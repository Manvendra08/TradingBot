from datetime import datetime
from unittest.mock import call, patch

from src.services.zerodha_auto_login import auto_login_kite
from src.fetchers.shoonya_ip_updater import update_shoonya_portal_ip


def test_kite_skips_existing_session_or_missing_credentials():
    with (
        patch("src.services.zerodha_auth.is_token_valid", return_value=True),
        patch("src.models.schema.get_broker_config", return_value=None),
    ):
        res = auto_login_kite()
        assert res["success"] is True
        assert res["action"] == "SKIPPED_ALREADY_LOGGED_IN"
        forced = auto_login_kite(force=True)
        assert forced["action"] == "SKIPPED_NO_CREDENTIALS"
        assert forced["success"] is False
    with (
        patch("src.services.zerodha_auth.is_token_valid", return_value=False),
        patch("src.models.schema.get_broker_config", return_value=None),
    ):
        assert auto_login_kite()["action"] == "SKIPPED_NO_CREDENTIALS"


def test_configured_kite_login_exchanges_browser_token():
    module = "src.services.zerodha_auto_login"
    config = {"api_key": "test-key", "api_secret": "test-secret", "user_id": "fake-user",
              "password": "encrypted-password", "totp_secret": "encrypted-totp"}
    with (
        patch("src.models.schema.get_broker_config", return_value=config),
        patch("src.services.zerodha_auth.is_token_valid", return_value=False),
        patch("src.services.zerodha_auth.decrypt_secret", return_value="dummy"),
        patch("src.engine.live_trading._kite_host_reachable", return_value=True),
        patch("pyotp.TOTP") as otp,
        patch(f"{module}._extract_request_token_via_playwright", return_value=("test-token", None)) as browser,
        patch(f"{module}._exchange_request_token", return_value={"success": True, "action": "LOGIN_SUCCESS"}) as exchange,
    ):
        otp.return_value.now.return_value = "123456"
        assert auto_login_kite()["action"] == "LOGIN_SUCCESS"

    browser.assert_called_once_with(user_id="fake-user", password="dummy", totp="123456", api_key="test-key")
    exchange.assert_called_once_with("test-token", "test-key", "test-secret")


def test_shoonya_ip_update_requires_manual_action(monkeypatch):
    for key in ("SHOONYA_USER_ID", "SHOONYA_PASSWORD", "SHOONYA_TOTP_KEY", "SHOONYA_VENDOR_CODE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("src.fetchers.shoonya_ip_updater._get_current_public_ip", lambda: "1.2.3.4")
    with patch("playwright.sync_api.sync_playwright", side_effect=AssertionError("Playwright must not run")):
        success, message = update_shoonya_portal_ip()
    assert not success
    assert "Missing SHOONYA_USER_ID" in message


def test_premarket_reminds_then_warms_catalogs_after_manual_login():
    from src.scheduler import job_runner

    run_date = "2026-12-21"
    now = job_runner.IST.localize(datetime(2026, 12, 21, 8, 45))
    with (
        patch("src.models.schema.get_broker_config", return_value={"api_key": "test", "user_id": "fake-user"}),
        patch("src.services.zerodha_auto_login.auto_login_kite", return_value={"success": False}) as login,
        patch("src.services.zerodha_auth.is_token_valid", side_effect=[False, False, True]),
        patch("src.engine.live_trading.get_kite_client", return_value=object()) as client,
        patch("src.fetchers.kite_fetcher.get_kite_data_client") as data_client,
        patch("src.alerts.telegram_dispatcher.send_text") as send,
        patch("src.stockfut.jobs.get_last_morning_refresh_status", return_value={"date": run_date, "ok": True}),
        patch.object(job_runner, "datetime") as clock,
        patch.object(job_runner.time, "sleep") as sleep,
    ):
        clock.now.return_value = now
        data_client.return_value.get_instruments.return_value = [{}]
        job_runner._run_kite_premarket_tasks(run_date, "08:45")

    login.assert_called_once_with(force=True)
    assert "Login Kite" in send.call_args_list[0].args[0]
    assert "Session verified" in send.call_args_list[1].args[0]
    assert "0 banned" in send.call_args_list[1].args[0]
    client.assert_called_once()
    sleep.assert_called_once_with(60)
    assert data_client.return_value.get_instruments.call_args_list == [
        call(segment, force_refresh=True) for segment in ("MCX", "NFO", "BFO")
    ]


def test_transient_kite_profile_failure_preserves_token(monkeypatch):
    from src.engine import live_trading

    monkeypatch.setattr(live_trading, "_cached_kite_client", None)
    monkeypatch.setattr(live_trading, "_cached_access_token", None)
    with (
        patch.object(live_trading, "_kite_host_reachable", return_value=True),
        patch.object(live_trading, "get_broker_config", return_value={"api_key": "key", "access_token": "token"}),
        patch("src.services.zerodha_auth.is_token_valid", return_value=True),
        patch("src.services.zerodha_auth.invalidate_token") as invalidate,
        patch("src.utils.tls_adapter.mount_resilient_tls"),
        patch("kiteconnect.KiteConnect") as kite,
    ):
        kite.return_value.profile.side_effect = TimeoutError
        assert live_trading.get_kite_client() is None
    invalidate.assert_not_called()
