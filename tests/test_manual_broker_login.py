from unittest.mock import patch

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
