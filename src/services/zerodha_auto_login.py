"""Manual Kite login compatibility entry point.

Complete the Kite browser login and use the configured dashboard callback.
Existing valid tokens continue to work.
"""
from src.services.zerodha_auth import is_token_valid


def auto_login_kite(force: bool = False) -> dict:
    if not force and is_token_valid():
        return {
            "success": True,
            "message": "Kite token is still valid for today",
            "action": "SKIPPED_ALREADY_LOGGED_IN",
        }
    return {
        "success": False,
        "message": "Manual Kite login required. Complete the dashboard Kite login callback.",
        "action": "MANUAL_LOGIN_REQUIRED",
    }


if __name__ == "__main__":
    result = auto_login_kite()
    print(result["message"])
    raise SystemExit(0 if result["success"] else 1)
