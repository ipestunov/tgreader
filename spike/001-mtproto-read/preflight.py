"""Preflight check: report exactly what's missing before login is attempted.

Safe to run with an empty .env -- that is the normal state right now.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Project root is two levels up from spike/<name>/, not one.
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from tgreader.config import load_config  # noqa: E402


def main() -> int:
    config = load_config(ROOT / ".env")
    env_path = ROOT / ".env"

    print("Phase 0 preflight")
    print("-" * 46)
    print(f"project root : {ROOT}")
    print(f".env present : {env_path.exists()}")
    print(f"api_id       : {'set' if config.api_id else 'MISSING'}")
    print(f"api_hash     : {'set' if config.api_hash else 'MISSING'}")
    print(f"phone        : {'set' if config.phone else 'MISSING'}")
    print(f"database_url : {'set' if config.database_url else 'MISSING (Phase 1, not needed now)'}")
    print(f"session file : {'present' if config.session_path.exists() else 'not created yet'}")
    print(f"test channels: {', '.join(config.test_channels) if config.test_channels else 'none configured'}")

    blocking = [g for g in config.missing() if g != "DATABASE_URL"]
    print("-" * 46)
    if blocking:
        print("BLOCKED - still needed before login:")
        for gap in blocking:
            print(f"  - {gap}")
        print()
        print("How to get them:")
        print("  TELEGRAM_API_ID / TELEGRAM_API_HASH:")
        print("    1. open https://my.telegram.org (sign in with your phone)")
        print("    2. 'API development tools' -> 'Create new application'")
        print("    3. copy the App api_id (a number) and api_hash (32 hex chars)")
        print("  TELEGRAM_PHONE: your number in international format, e.g. +1XXXXXXXXXX")
        print()
        print("Then:  cp .env.example .env")
        print("      fill in the three values, chmod 600, and run:")
        print("      .venv/bin/python -m tgreader.ingest.login")
        return 1

    print("READY - run:  .venv/bin/python -m tgreader.ingest.login")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())