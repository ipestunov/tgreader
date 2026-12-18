"""Diagnostic: are textless posts an extraction bug, or genuine media-only posts?

The Phase 0 gate reported `missing required fields: text` for example_channel and
second_example. This reads the same posts directly from Telegram and prints the
raw fields, so the gate can be judged rather than assumed wrong.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from telethon import TelegramClient  # noqa: E402

from tgreader.config import load_config  # noqa: E402
from tgreader.ingest.extract import message_to_post  # noqa: E402


async def main() -> int:
    config = load_config()
    client = TelegramClient(str(config.session_path), config.api_id, config.api_hash)
    await client.connect()

    for handle in ("example_channel", "second_example"):
        entity = await client.get_entity(handle)
        messages = await client.get_messages(entity, limit=50)
        textless = [
            m for m in messages if not (m.message or "").strip()
        ]
        print("=" * 60)
        print(f"@{handle}: {len(textless)}/{len(messages)} posts have empty text")
        for m in textless[:4]:
            post = message_to_post(m, entity.id, handle)
            kinds = [item["type"] for item in post["media"]]
            print(f"  msg {m.id}")
            print(f"    raw .message  = {m.message!r}")
            print(f"    extracted text= {post['text']!r}")
            print(f"    media kinds   = {kinds}")
            print(f"    has media obj = {m.media is not None}")
            print(f"    grouped_id    = {m.grouped_id}  (album members often have no caption)")
            print(f"    fingerprint   = {post['fingerprint'][:16]} (non-empty => normalized fine)")

    await client.disconnect()
    print("=" * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))