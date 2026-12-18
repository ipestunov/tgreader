"""Download post media and channel avatars — WORKER SIDE ONLY.

This is the only module that fetches bytes from Telegram. The web tier must never
import it: a Telethon session file is not safe for concurrent use, and a second
client on the same session raises ``AuthKeyDuplicated``, invalidating the auth
key and forcing a re-login on a real account. The web tier serves from the disk
cache that this module fills.

Downloads are lazy by design: nothing is fetched at
ingest. The reader UI requests media by URL, the web app enqueues a row in
``media_queue``, and :func:`drain_media_queue` picks it up on the worker's next
cycle.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from telethon.tl.types import (
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    DocumentAttributeVideo,
)

from tgreader import db, media

# Avatars are tiny and re-used on every page render, so the smallest useful
# thumbnail is right. Post media uses the full-size thumb unless it is a video.
MAX_AVATAR_BYTES = 512 * 1024


def _stored_media(post_row: sqlite3.Row, index: int) -> dict[str, Any] | None:
    try:
        items = json.loads(post_row["media"] or "[]")
    except json.JSONDecodeError:
        return None
    if not isinstance(items, list) or index >= len(items):
        return None
    item = items[index]
    return item if isinstance(item, dict) else None


def _extension_from_document(document: Any, fallback: str = ".bin") -> str:
    """Filename and mime live on attributes, not on the Document itself.

    `getattr(doc, 'file_name', None)` is always None -- a mistake made on this
    project once already, where attachments showed up nameless.
    """
    for attr in document.attributes or []:
        if isinstance(attr, DocumentAttributeFilename):
            return Path(attr.file_name).suffix or fallback
        if isinstance(attr, (DocumentAttributeVideo, DocumentAttributeAudio)):
            mime = getattr(attr, "mime_type", None)
            if mime:
                return media.extension_for(mime, fallback)
    return fallback


def _sniff_image_mime(data: bytes) -> str | None:
    """Identify an image format from its magic bytes.

    Telegram's `PhotoSize.type` is a SIZE label ('i', 'm', 'x', 'y'), not a
    format -- reading it as one produces nonsense. And a Photo carries no
    mime_type of its own. So the only reliable source is the file itself:
    these magic numbers are stable and unambiguous.
    """
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _photo_mime(photo: Any) -> str | None:
    """Best-effort mime for a Photo from its size variants.

    Kept as a hint only -- `type` is a size label, not a format -- so it returns
    None unless a variant names a real format. The authoritative answer comes
    from `_sniff_image_mime` on the downloaded bytes, because getting this wrong
    means caching an image as `.bin` and serving it as octet-stream, which
    browsers refuse to render.
    """
    sizes = getattr(photo, "sizes", None) or []
    candidates: list[str] = []
    for size in sizes:
        variants = getattr(size, "sizes", None)
        if variants:
            candidates.extend(str(getattr(v, "type", "")) for v in variants)
        else:
            candidates.append(str(getattr(size, "type", "")))
    for candidate in candidates:
        low = candidate.lower()
        if low in ("png", "webp", "gif"):
            return f"image/{low}"
        if low in ("jpeg", "jpg"):
            return "image/jpeg"
    return None


async def full_rich_message(client, entity: Any, message: Any) -> Any:
    """Make sure `message.rich_message` is the whole post, not a preview.

    History and update payloads may carry only the start of a long Rich Text
    post (`part=True`); messages.getRichMessage returns all of it. Returns the
    message (updated in place). Errors -- FloodWait included -- propagate, so
    the caller decides how to record them; the partial version stays usable.
    """
    rich = getattr(message, "rich_message", None)
    if rich is None or not getattr(rich, "part", False):
        return message
    from telethon.tl.functions.messages import GetRichMessageRequest

    result = await client(GetRichMessageRequest(peer=entity, id=message.id))
    for full in getattr(result, "messages", None) or []:
        if getattr(full, "id", None) == message.id and getattr(full, "rich_message", None):
            message.rich_message = full.rich_message
            break
    return message


def _pick_media(message: Any, item: dict[str, Any]) -> tuple[Any, str, str | None]:
    """Return (telegram_object, kind, mime) for the stored media `item` on a live Message.

    The object must come from a FRESHLY FETCHED message rather than from the
    stored JSON. `InputDocumentFileLocation` and `InputPhotoFileLocation` both
    require `file_reference`, a per-file token that is NOT the access hash and
    was never persisted -- reconstructing the location from `file_ref` raises
    TypeError: missing 1 required positional argument.

    Re-fetching the message also means opening an old post genuinely reloads
    from Telegram, which is exactly the behaviour asked for: cached media that
    has expired comes back on demand without re-ingesting 1100+ posts.

    The attachment is chosen by the stored item's TYPE, mirroring
    extract._media_metadata. This used to take an index and ignore it, always
    preferring `message.photo` -- so on a post whose media list is [photo,
    video] (a link preview with a thumbnail and an embedded video), asking for
    the video downloaded the photo and cached it in the video's slot.
    """
    kind = item.get("type")
    if item.get("rich"):
        # Rich Text posts keep their photos and documents in rich_message,
        # referenced by id; message.photo / message.document are empty.
        from tgreader.ingest import rich

        obj = rich.find_object(getattr(message, "rich_message", None), item)
        if obj is None:
            raise ValueError(f"rich {kind} {item.get('photo_id') or item.get('document_id')} not in the post")
        return obj, kind, getattr(obj, "mime_type", None)

    if kind == "photo":
        photo = getattr(message, "photo", None)
        if photo is None:
            raise ValueError("message has no photo")
        return photo, "photo", None

    document = getattr(message, "document", None)
    if document is None:
        raise ValueError(f"message has no document for a {kind!r} item")

    mime = getattr(document, "mime_type", None)
    for attr in getattr(document, "attributes", None) or []:
        if isinstance(attr, DocumentAttributeVideo):
            return document, "video", mime
        if isinstance(attr, DocumentAttributeAudio):
            return document, "audio", mime
    return document, kind or "file", mime


async def fetch_media_item(client, post_row: sqlite3.Row, index: int) -> int:
    """Download one media item to the cache. Returns bytes written, 0 on any miss."""
    item = _stored_media(post_row, index)
    if item is None or item.get("type") in (None, "link_preview", "unsupported"):
        return 0

    handle = post_row["handle"]
    entity = await client.get_entity(handle)
    message = await client.get_messages(entity, ids=post_row["msg_id"])
    if message is None or getattr(message, "empty", False):
        raise ValueError("message no longer exists (deleted from the channel)")
    if item.get("rich"):
        # A photo past the preview cut-off is only in the full post.
        message = await full_rich_message(client, entity, message)

    obj, _kind, mime = _pick_media(message, item)
    # Photos carry NO mime on the Photo object -- it lives on the individual
    # PhotoSize entries. Without this the file is cached as `.bin` /
    # application/octet-stream and the browser refuses to render it as an image.
    if mime is None:
        mime = _photo_mime(obj)
    suffix = media.extension_for(mime or item.get("mime"))

    path = media.cache_root() / media.rel_path_for(handle, post_row["msg_id"], index, mime)
    path = path.with_suffix(suffix) if suffix else path
    path.parent.mkdir(parents=True, exist_ok=True)

    got = await client.download_media(obj, file=str(path))
    if got is None:
        raise ValueError("Telegram returned no data (media may have expired)")

    if isinstance(got, (bytes, bytearray)):
        target = path
        target.write_bytes(bytes(got))
        size = len(got)
        sniffed = _sniff_image_mime(bytes(got)[:16])
    else:
        target = Path(got)
        size = target.stat().st_size
        # Sniff on the bytes, whatever the current extension is. Gating this
        # on a known image extension was backwards: download_media returns a
        # path, and the path it was given ends in .bin precisely because we
        # had no mime -- so the guard skipped exactly the files that needed
        # fixing, leaving them octet-stream forever.
        with target.open("rb") as handle:
            sniffed = _sniff_image_mime(handle.read(16))

    # The bytes are authoritative: Telegram's size labels are not a format, and
    # an image cached as .bin is served as octet-stream and will not render.
    final_mime = sniffed or mime or item.get("mime") or "application/octet-stream"
    if sniffed and sniffed != mime:
        corrected = target.with_suffix(media.extension_for(sniffed))
        if corrected != target:
            target.rename(corrected)
            target = corrected

    media.record(
        post_row["id"], index,
        str(target.relative_to(media.cache_root())),
        final_mime,
        size,
    )
    return size


async def drain_media_queue(client, limit: int = 10) -> int:
    """Download queued media. Returns the number of bytes fetched.

    Bounded per cycle and rate-limited, because a burst of queued items is
    exactly when Telegram is most likely to answer FloodWait -- and this runs
    on a real account.
    """
    fetched = 0
    for row in media.pending()[:limit]:
        media.claim(row["id"])
        post_row = db.get_post(row["post_id"])
        if post_row is None:
            media.complete(row["id"])
            continue
        try:
            fetched += await fetch_media_item(client, post_row, row["media_index"])
            media.complete(row["id"])
        except Exception as exc:  # noqa: BLE001 -- one bad item must not kill the worker
            media.fail(row["id"], f"{type(exc).__name__}: {exc}")
    return fetched


# ---------------------------------------------------------------- avatars
async def fetch_avatar(client, handle: str) -> str | None:
    """Download a channel profile photo to the cache. Returns the served path.

    Avatars ARE fetched eagerly, unlike post media: they are fetched once,
    cached for a week, and used on every page render. They are also the RSS
    favicon, so a missing one is visible on two surfaces.
    """
    cached = db.get_connection().execute(
        "select rel_path from avatar_cache where handle = ?", (handle,)
    ).fetchone()
    if cached:
        path = media.cache_root() / cached["rel_path"]
        if path.exists():
            return f"/avatar/{handle}"

    try:
        entity = await client.get_entity(handle)
    except Exception as exc:  # noqa: BLE001
        print(f"  ! avatar: cannot resolve @{handle}: {type(exc).__name__}")
        return None

    if not getattr(entity, "photo", None):
        return None

    # download_profile_photo addresses the photo through the peer
    # (InputPeerPhotoFileLocation), which needs no file_reference. The previous
    # approach pulled `photo` off GetFullChannelRequest's response, but that
    # response is messages.ChatFull and the photo lives at
    # `full.full_chat.chat_photo` -- so the lookup was always None, the code
    # fell back to the entity's ChatPhoto stub (which has no file_reference),
    # and every channel was skipped with "photo has no file_reference".
    # download_big=False is the 160px variant: plenty for a 22px nav icon or favicon.
    path = media.cache_root() / "avatars" / f"{_safe(handle)}.jpg"
    got = await client.download_profile_photo(entity, file=str(path), download_big=False)
    if got is None or not Path(got).exists():
        print(f"  ! avatar: @{handle} has a photo but nothing was downloaded")
        return None
    size = Path(got).stat().st_size
    rel = str(Path(got).relative_to(media.cache_root()))
    with open(got, "rb") as fh:
        content_type = _sniff_image_mime(fh.read(16)) or "image/jpeg"
    with db.transaction() as tx:
        tx.execute(
            "insert into avatar_cache (handle, rel_path, content_type, size, fetched_at)"
            " values (?, ?, ?, ?, ?)"
            " on conflict(handle) do update set rel_path=excluded.rel_path,"
            " content_type=excluded.content_type, size=excluded.size,"
            " fetched_at=excluded.fetched_at",
            (handle, rel, content_type, size, db.utcnow()),
        )
    db.set_channel_photo_url(handle, f"/avatar/{handle}")
    return f"/avatar/{handle}"


def _safe(handle: str) -> str:
    return "".join(c if c.isalnum() or c in "_-" else "_" for c in handle)


async def refresh_avatars(client) -> int:
    """Fetch any avatar not yet cached. Cheap no-op once they exist."""
    have = {r["handle"] for r in db.get_connection().execute("select handle from avatar_cache")}
    count = 0
    for row in db.list_channels():
        if row["handle"] in have:
            continue
        if await fetch_avatar(client, row["handle"]):
            count += 1
    return count


# ---------------------------------------------------- pending channels
async def drain_pending_channels(client, days: int = 30) -> list[str]:
    """Subscribe to channels queued from the UI. Returns the handles added.

    The web form cannot do this itself -- see the module docstring on the
    session-safety constraint -- so the queue is the seam between them.
    """
    added: list[str] = []
    rows = db.get_connection().execute(
        "select * from pending_channels where status = 'queued' order by added_at"
    ).fetchall()
    for row in rows:
        # Rows queued before handles were lowercased at the Add form may be
        # mixed-case; the worker and channels table only know lowercase.
        handle = row["handle"].lstrip("@").lower()
        try:
            entity = await client.get_entity(handle)
        except Exception as exc:  # noqa: BLE001
            with db.transaction() as tx:
                tx.execute(
                    "update pending_channels set status='failed', note=? where id=?",
                    (f"{type(exc).__name__}: {exc}"[:300], row["id"]),
                )
            print(f"  ! pending @{handle}: {type(exc).__name__}: {exc}")
            continue

        db.upsert_channel(handle, title=getattr(entity, "title", handle))
        added.append(handle)
        # 'backfilling', not 'subscribed': the caller still has to pull the
        # history, which takes minutes, and the Add page shows this status.
        with db.transaction() as tx:
            tx.execute(
                "update pending_channels set status='backfilling', note=? where id=?",
                (f"subscribed {db.utcnow()}; backfilling {days} days", row["id"]),
            )
        print(f"  + subscribed @{handle} from the UI queue")
    return added