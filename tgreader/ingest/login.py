"""Interactive MTProto login. Run once; afterwards the session file is enough.

    .venv/bin/python -m tgreader.ingest.login

Needs a terminal for the login code. If you would rather not SSH in, the code
can be supplied directly:

    .venv/bin/python -m tgreader.ingest.login --code 12345

The code is only valid for a couple of minutes, so the second form is only
useful if you are watching. Either way the session lands in the same place and
the same steps run.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from telethon import TelegramClient  # noqa: E402

from tgreader.config import harden_session_file, load_config  # noqa: E402


async def login(supplied_code: str | None = None) -> int:
    config = load_config()

    if not config.has_api_credentials:
        print("Missing TELEGRAM_API_ID / TELEGRAM_API_HASH - see spike/001-mtproto-read/preflight.py")
        return 1

    client = TelegramClient(
        str(config.session_path),
        config.api_id,
        config.api_hash,
        device_model="tgreader",
        system_version="linux",
        app_version="0.1.0",
    )

    # Hardening before anything touches the file.
    config.session_path.parent.mkdir(parents=True, exist_ok=True)
    config.session_path.touch(exist_ok=True)
    config.session_path.chmod(0o600)

    try:
        if supplied_code:
            await client.start(phone=config.phone, code=supplied_code)
        else:
            if not config.phone:
                print("Missing TELEGRAM_PHONE in .env")
                return 1
            if not sys.stdin.isatty():
                print(
                    "stdin is not a terminal, so the code cannot be prompted for.\n"
                    "Either run this in an interactive SSH session, or pass the code:\n"
                    "    .venv/bin/python -m tgreader.ingest.login --code <code>"
                )
                return 1
            await client.start(phone=config.phone)
        me = await client.get_me()
    finally:
        # Telethon may create a -journal sibling; it is equally sensitive.
        for suffix in ("-journal", "-shm", "-wal"):
            sidecar = Path(str(config.session_path) + suffix)
            if sidecar.exists():
                sidecar.chmod(0o600)

    harden_session_file(config.session_path)

    print()
    print("Login OK")
    print(f"  account   : {me.first_name} {me.last_name or ''}".rstrip())
    print(f"  username  : @{me.username}" if me.username else "  username  : (none)")
    print(f"  id        : {me.id}")
    print(f"  session   : {config.session_path} (mode 0600)")

    # Confirm a client session can actually read a public channel -- a bot token
    # would fail exactly here, which is the whole reason for this design.
    probe = await client.get_entity("telegram")
    print(f"  read check: @{probe.username} -> {probe.title!r} ({probe.participants_count} subscribers)")
    print()
    print("Next:  .venv/bin/python spike/001-mtproto-read/probe.py")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="One-time MTProto login for the channel reader.")
    parser.add_argument(
        "--code",
        help="Telegram login code, for non-interactive use when stdin has no terminal.",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(login(args.code)))