"""One-shot driver for the worker's maintenance path.

`maintenance_once()` normally runs once per catchup cycle (10 minutes), which is
far too slow to gate development on. This invokes the same code paths against
the real session so a media or avatar download can be verified immediately.

Run: .venv/bin/python scripts/run-maintenance.py [avatars|media|pending|all]
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from telethon import TelegramClient

from tgreader import db, media
from tgreader.config import load_config
from tgreader.ingest import fetch_media


async def main() -> int:
    what = (sys.argv[1] if len(sys.argv) > 1 else "all").lower()
    config = load_config()
    db.apply_migrations()

    client = TelegramClient(str(config.session_path), config.api_id, config.api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        print("session not authorized")
        return 1

    try:
        if what in ("avatars", "all"):
            n = await fetch_media.refresh_avatars(client)
            print(f"avatars cached: {n}")

        if what in ("media", "all"):
            queued = media.pending()
            print(f"media queued: {len(queued)}")
            got = await fetch_media.drain_media_queue(client, limit=5)
            print(f"media bytes fetched: {got}")

        if what in ("pending", "all"):
            added = await fetch_media.drain_pending_channels(client)
            # This one-shot driver does not backfill, so do not leave the rows
            # at 'backfilling' for a worker that will never finish them.
            for handle in added:
                db.set_pending_channel_status(handle, "subscribed", "subscribed without backfill"
                                              " (run-maintenance.py); run cli backfill",
                                              from_status="backfilling")
            print(f"pending channels subscribed: {added}")
    finally:
        await client.disconnect()

    media_root = media.cache_root()
    files = list(media_root.rglob("*"))
    real = [f for f in files if f.is_file()]
    print(f"cache files on disk: {len(real)}")
    for f in real[:10]:
        print(f"  {f.relative_to(media_root)}  ({f.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))