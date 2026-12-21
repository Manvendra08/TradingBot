from datetime import datetime
from unittest.mock import call, patch

from src.services.zerodha_auto_login import auto_login_kite
from src.fetchers.shoonya_ip_updater import update_shoonya_portal_ip


def test_kite_never_automates_login():
    with patch("src.services.zerodha_auto_login.is_token_valid", return_value=True):
        assert auto_login_kite()["success"] is True
        result = auto_login_kite(force=True)
        assert result["action"] == "MANUAL_LOGIN_REQUIRED"
        assert result["success"] is False
    with patch("src.services.zerodha_auto_login.is_token_valid", return_value=False):
        assert auto_login_kite()["action"] == "MANUAL_LOGIN_REQUIRED"


def test_shoonya_ip_update_requires_manual_action():
    success, message = update_shoonya_portal_ip()
    assert not success
    assert "manually" in message


def test_premarket_reminds_then_warms_catalogs_after_manual_login():
    from src.scheduler import job_runner

    run_date = "2026-12-21"
    now = job_runner.IST.localize(datetime(2026, 12, 21, 8, 45))
    with (
        patch("src.models.schema.get_broker_config", return_value={"api_key": "test"}),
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
