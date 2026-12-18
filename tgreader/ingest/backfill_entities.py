"""Backfill missing entity link URLs — WORKER SIDE, gradual.

`MessageEntityTextUrl` carries its link target on the entity itself, and older
rows were stored without it (extract.py now persists `entity.url`). Without the
target the offsets cannot be rebuilt into a working link, and TextUrl is present
in the overwhelming majority of posts in a news channel.

This runs inside the worker rather than as a standalone script because the
worker is the only process that may hold the Telegram session: a Telethon
session file is not safe for concurrent use, and a second client raises
AuthKeyDuplicated and invalidates the auth key on a real account. A separate
script would have to stop the worker first, which is exactly the contention this
avoids.

Bounded per cycle and resumable, so the backfill spreads over many catchup
cycles instead of hammering Telegram in one burst.
"""

from __future__ import annotations

import json

from tgreader import db

# Per maintenance cycle. Slow on purpose: this is a real personal account, and
# the backfill is a one-time repair that no one is waiting on interactively.
BATCH_PER_CYCLE = 15


def pending_count() -> int:
    """Posts whose TextUrl entities still lack a stored url."""
    return db.get_connection().execute(
        """select count(*) n from posts
            where entities like '%TextUrl%'
              and entities not like '%"url": "http%'"""
    ).fetchone()["n"]


def next_batch(limit: int = BATCH_PER_CYCLE):
    return db.get_connection().execute(
        """select p.id, p.msg_id, p.date, c.handle
             from posts p join channels c on c.id = p.channel_id
            where p.entities like '%TextUrl%'
              and p.entities not like '%"url": "http%'
           order by p.date desc
           limit ?""",
        (limit,),
    ).fetchall()


async def backfill_entity_urls(client, limit: int = BATCH_PER_CYCLE) -> int:
    """Fetch entity metadata for up to `limit` posts and store it.

    Returns how many posts were updated. Media is never touched -- this only
    re-reads the entity list, which is one cheap call per post.
    """
    rows = next_batch(limit)
    if not rows:
        return 0

    updated = 0
    for row in rows:
        try:
            entity = await client.get_entity(row["handle"])
            message = await client.get_messages(entity, ids=row["msg_id"])
            if message is None:
                continue
            stored = [
                {
                    "type": type(e).__name__,
                    "offset": getattr(e, "offset", None),
                    "length": getattr(e, "length", None),
                    "url": getattr(e, "url", None),
                }
                for e in (getattr(message, "entities", None) or [])
            ]
            with db.transaction() as tx:
                tx.execute(
                    "update posts set entities = ? where id = ?",
                    (json.dumps(stored, ensure_ascii=False), row["id"]),
                )
            updated += 1
        except Exception as exc:  # noqa: BLE001 -- one bad post must not stop the loop
            print(f"  ! entity backfill post {row['id']}: {type(exc).__name__}: {exc}")

    remaining = pending_count()
    print(f"  entity urls: +{updated}, {remaining} remaining")
    return updated