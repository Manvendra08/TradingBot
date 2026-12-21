"""Manual Shoonya IP allowlist update notice."""

def update_shoonya_portal_ip(
    new_ip: str | None = None,
    backup_ip: str | None = None,
    headless: bool = True,
    timeout_s: float = 30.0,
) -> tuple[bool, str]:
    return False, "Update the static IP allowlist manually in the Shoonya portal."


if __name__ == "__main__":
    success, message = update_shoonya_portal_ip()
    print(message)
    raise SystemExit(0 if success else 1)
