"""Exchange a manually obtained Shoonya OAuth code for a cached session."""
from getpass import getpass
import time

from src.fetchers.shoonya_fetcher import get_shoonya_fetcher


def main() -> int:
    fetcher = get_shoonya_fetcher()
    if not all((fetcher.user_id, fetcher.vendor_code, fetcher.secret_code)):
        print("Configure Shoonya user ID, vendor code and API secret first.")
        return 1
    code = getpass("Shoonya authorization code: ").strip()
    if not code:
        return 1
    token = fetcher._exchange_for_token(code)
    if not token:
        print("Session exchange failed. Check broker response and static IP allowlist.")
        return 1
    fetcher.access_token = token
    fetcher._token_created_at = time.time()
    fetcher._save_token()
    print("Session saved. Check the fetcher session before relying on it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
