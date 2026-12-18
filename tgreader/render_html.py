"""Rebuild posts.html from stored text + entities, locally — no Telegram.

Post HTML used to be built with a Telethon function that no longer exists, so
every row stored NULL. The `text` and `entities` are on disk, though, so the
markup can be reconstructed with zero API calls: only posts whose entity
`url` is missing need Telegram, and that is handled separately by
tgreader/ingest/backfill_entities.py.
"""

import json

from telethon.extensions import html as tl_html
from telethon.tl import types as tl_types

from tgreader import db

# Persisted entity type name -> Telethon class. Only what Telegram actually
# sends in channel posts; anything unlisted is skipped rather than crashing.
ENTITY_CLASSES = {
    "MessageEntityBold": tl_types.MessageEntityBold,
    "MessageEntityItalic": tl_types.MessageEntityItalic,
    "MessageEntityUnderline": tl_types.MessageEntityUnderline,
    "MessageEntityStrike": tl_types.MessageEntityStrike,
    "MessageEntitySpoiler": tl_types.MessageEntitySpoiler,
    "MessageEntityCode": tl_types.MessageEntityCode,
    "MessageEntityPre": tl_types.MessageEntityPre,
    "MessageEntityBlockquote": tl_types.MessageEntityBlockquote,
    "MessageEntityMention": tl_types.MessageEntityMention,
    "MessageEntityHashtag": tl_types.MessageEntityHashtag,
    "MessageEntityCashtag": tl_types.MessageEntityCashtag,
    "MessageEntityBotCommand": tl_types.MessageEntityBotCommand,
    "MessageEntityUrl": tl_types.MessageEntityUrl,
    "MessageEntityEmail": tl_types.MessageEntityEmail,
    "MessageEntityPhone": tl_types.MessageEntityPhone,
}


def rebuild(entity_dicts):
    """Stored entity dicts -> Telethon objects. Skips unrecognised kinds."""
    out = []
    for e in entity_dicts or []:
        if not isinstance(e, dict):
            continue
        name = e.get("type")
        offset, length = e.get("offset"), e.get("length")
        if offset is None or length is None:
            continue
        if name == "MessageEntityTextUrl":
            # The link TARGET is the whole point of this entity. Without a
            # stored url we skip rather than emit a link pointing nowhere.
            url = e.get("url")
            if not url:
                continue
            try:
                out.append(tl_types.MessageEntityTextUrl(
                    offset=offset, length=length, url=url))
            except TypeError:
                continue
            continue
        cls = ENTITY_CLASSES.get(name)
        if cls is None:
            continue
        try:
            out.append(cls(offset=offset, length=length))
        except TypeError:
            continue
    return out


def _needs_rebuild(row):
    """True if this post's html is missing, or lacks links it should have."""
    html = row["html"]
    if not html:
        return True
    entities = row["entities"]
    has_url_entities = "MessageEntityTextUrl" in entities or '"MessageEntityUrl"' in entities
    if has_url_entities and "href" not in html:
        return True
    return False


def rebuild_html_for_batch(batch=200, limit=None):
    """Rebuild html for posts that need it. Returns (rebuilt, skipped)."""
    conn = db.get_connection()
    rows = conn.execute(
        """select id, text, entities, html from posts
           where entities is not null and entities != '[]'"""
    ).fetchall()
    todo = [r for r in rows if _needs_rebuild(r)]
    if limit:
        todo = todo[:limit]

    rebuilt = skipped = 0
    for row in todo:
        try:
            entities = rebuild(json.loads(row["entities"] or "[]"))
        except json.JSONDecodeError:
            skipped += 1
            continue
        if not entities:
            skipped += 1
            continue
        try:
            rendered = tl_html.unparse(row["text"] or "", entities)
        except Exception:  # noqa: BLE001
            skipped += 1
            continue
        with db.transaction() as tx:
            tx.execute("update posts set html = ? where id = ?", (rendered, row["id"]))
        rebuilt += 1
    return rebuilt, skipped


def main() -> int:
    import sys
    dry = "--dry-run" in sys.argv
    if dry:
        conn = db.get_connection()
        rows = conn.execute(
            "select id, entities, html from posts where entities is not null and entities != '[]'"
        ).fetchall()
        todo = [r for r in rows if _needs_rebuild(r)]
        print(f"would rebuild: {len(todo)}")
        return 0
    rebuilt, skipped = rebuild_html_for_batch()
    n = db.get_connection().execute(
        "select count(*) n from posts where html is not null and html != ''"
    ).fetchone()["n"]
    print(f"rebuilt: {rebuilt}   skipped: {skipped}   posts with html: {n}")
    return 0
