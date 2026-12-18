"""On-disk cache for post media and channel avatars.

Two rules govern this module, both learned the hard way on this project:

1. **It never touches the network.** Fetching requires a Telegram client, and
   the web tier must not have one -- a Telethon session file is not safe for
   concurrent use, and a second client on the same session raises
   ``AuthKeyDuplicated`` and invalidates the auth key, which forces a re-login
   on a real account. This module only ever moves bytes that already exist on
   disk. The worker is the only thing that downloads.

2. **A miss is a normal outcome, not an error.** When the user opens an old post
   whose media has expired, the reader is supposed to re-fetch it from
   Telegram. So `open_read` returning ``None`` is the signal to enqueue work,
   not a bug to swallow.

Layout::

    cache/media/{handle}/{msg_id}_{index}.{ext}
    cache/avatars/{handle}.jpg
"""

from __future__ import annotations

import json
import mimetypes
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tgreader import db

# 30 days matches post retention, so cached media and cached posts age out
# together rather than leaving orphaned bytes behind.
MEDIA_TTL_SECONDS = 30 * 24 * 3600

# Cap total cache bytes. Media is fetched on demand, so the cache is bounded by
# what the user actually opens rather than by what arrives; this is a backstop
# against an unexpectedly large video, not the primary control.
MEDIA_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB

# Avatars are tiny and re-used on every page render, so they are kept longer.
AVATAR_TTL_SECONDS = 7 * 24 * 3600

_EXT_BY_MIME = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
}


def cache_root() -> Path:
    """The cache directory, at the project root next to `reader.db`.

    `parent.parent` -- media.py lives in <project>/tgreader/, so the project root
    is two levels up. Three levels up (a sibling of ~/.cache) may exist and
    is writable, which is exactly what made this silent: files were written to
    the project while reads and eviction resolved a DIFFERENT directory, so a
    cached file could vanish while its index row survived.
    """
    root = Path(__file__).resolve().parent.parent / "cache"
    (root / "media").mkdir(parents=True, exist_ok=True)
    (root / "avatars").mkdir(parents=True, exist_ok=True)
    return root


def extension_for(mime: str | None, fallback: str = ".bin") -> str:
    if not mime:
        return fallback
    mime = mime.split(";")[0].strip().lower()
    if mime in _EXT_BY_MIME:
        return _EXT_BY_MIME[mime]
    guessed = mimetypes.guess_extension(mime)
    return guessed or fallback


# ---------------------------------------------------------------- media
def rel_path_for(handle: str, msg_id: int, index: int, mime: str | None) -> str:
    """Path relative to the cache root, safe to build from untrusted names.

    Handles come from Telegram and may contain dots or slashes in theory, so
    they are sanitised rather than interpolated raw: a handle like '../../etc'
    must not escape the cache directory.
    """
    safe = "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in handle)
    return f"media/{safe}/{msg_id}_{index}{extension_for(mime)}"


def record(post_id: int, index: int, rel_path: str, content_type: str, size: int) -> None:
    conn = db.get_connection()
    with db.transaction() as tx:
        tx.execute(
            """
            insert into media_cache (post_id, media_index, rel_path, content_type, size, fetched_at)
            values (?, ?, ?, ?, ?, ?)
            on conflict(post_id, media_index) do update set
                rel_path = excluded.rel_path,
                content_type = excluded.content_type,
                size = excluded.size,
                fetched_at = excluded.fetched_at
            """,
            (post_id, index, rel_path, content_type, size, db.utcnow()),
        )


def lookup(post_id: int, index: int) -> tuple[Path, str] | None:
    """Return (path, content_type) if cached and unexpired, else None.

    Expired-but-present files are deleted here rather than returned, so a stale
    file cannot be served and cannot linger. Returns None rather than raising:
    a miss is the trigger to re-fetch.
    """
    row = db.get_connection().execute(
        "select rel_path, content_type, fetched_at from media_cache"
        " where post_id = ? and media_index = ?",
        (post_id, index),
    ).fetchone()
    if row is None:
        return None

    try:
        fetched = time.mktime(time.strptime(row["fetched_at"][:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, TypeError):
        fetched = 0.0

    path = cache_root() / row["rel_path"]
    if time.time() - fetched > MEDIA_TTL_SECONDS or not path.exists():
        path.unlink(missing_ok=True)
        with db.transaction() as tx:
            tx.execute(
                "delete from media_cache where post_id = ? and media_index = ?",
                (post_id, index),
            )
        return None

    return path, row["content_type"]


def is_downloadable(post_row: sqlite3.Row, index: int) -> bool:
    """True if media[index] is a real file the worker could ever fetch.

    A `link_preview` entry has no bytes, and an index past the end of the list
    does not exist. Queuing either produces a row that can never be satisfied
    and burns its whole retry budget on every page view.
    """
    try:
        items = json.loads(post_row["media"] or "[]")
    except (json.JSONDecodeError, TypeError):
        return False
    if not isinstance(items, list) or index < 0 or index >= len(items):
        return False
    item = items[index]
    return isinstance(item, dict) and item.get("type") not in (None, "link_preview", "unsupported")


def enqueue(post_id: int, index: int) -> bool:
    """Ask the worker to fetch this media. Returns True if newly queued.

    ``unique(post_id, media_index)`` means repeated opens of the same post are
    idempotent -- otherwise scrolling back and forth would queue a fresh
    download every time.
    """
    conn = db.get_connection()
    exists = conn.execute(
        "select 1 from media_queue where post_id = ? and media_index = ?",
        (post_id, index),
    ).fetchone()
    if exists:
        return False
    with db.transaction() as tx:
        tx.execute(
            "insert into media_queue (post_id, media_index, requested_at) values (?, ?, ?)",
            (post_id, index, db.utcnow()),
        )
    return True


# A claim older than this belongs to a download that died with its worker.
STALE_CLAIM_SECONDS = 15 * 60


def pending() -> list[sqlite3.Row]:
    """Unclaimed (or abandoned) queue rows, oldest first.

    A row is claimed before its download starts and released by complete() or
    fail(). If the worker is killed in between -- a restart, the 5-minute
    keepalive, a crash -- the claim is never released. This used to select only
    `claimed_at is null`, so such a row was skipped forever, and enqueue()
    refused to re-queue it because the row still existed: that media could
    never load again. Claims past STALE_CLAIM_SECONDS are treated as free.
    """
    cutoff = datetime.fromtimestamp(time.time() - STALE_CLAIM_SECONDS, timezone.utc)
    cutoff_iso = cutoff.replace(microsecond=0).isoformat()
    return db.get_connection().execute(
        "select * from media_queue"
        " where (claimed_at is null or claimed_at < ?) and attempts < 5"
        " order by requested_at limit 20",
        (cutoff_iso,),
    ).fetchall()


def release_claims() -> int:
    """Free every claim. Called at worker start-up.

    run-service.sh guarantees a single worker, so at boot any claim is left
    over from a previous process and nothing is actually downloading it.
    """
    with db.transaction() as tx:
        return tx.execute(
            "update media_queue set claimed_at = null where claimed_at is not null"
        ).rowcount


def claim(row_id: int) -> None:
    with db.transaction() as tx:
        tx.execute(
            "update media_queue set claimed_at = ?, attempts = attempts + 1 where id = ?",
            (db.utcnow(), row_id),
        )


def complete(row_id: int) -> None:
    with db.transaction() as tx:
        tx.execute("delete from media_queue where id = ?", (row_id,))


def fail(row_id: int, error: str) -> None:
    """Record a failure but leave the row for the worker's retry budget.

    Kept rather than deleted so a post whose media has genuinely expired from
    Telegram does not get re-queued on every single open -- `attempts < 5` in
    `pending()` is what stops it.
    """
    with db.transaction() as tx:
        tx.execute(
            "update media_queue set last_error = ?, claimed_at = null where id = ?",
            (error[:500], row_id),
        )


# ---------------------------------------------------------------- channel removal
def drop_channel_files(handle: str, media_paths: list[str], avatar_path: str | None) -> int:
    """Delete a removed channel's cached media and avatar. Returns bytes freed.

    Takes the paths db.remove_channel() collected, then also clears the
    channel's media directory, which catches files whose index row was lost
    (a download finishing while the channel was being removed, say).
    Every path is resolved and checked to stay inside the cache root.
    """
    root = cache_root().resolve()
    freed = 0

    def unlink(path: Path) -> None:
        nonlocal freed
        path = path.resolve()
        if root not in path.parents or not path.is_file():
            return
        freed += path.stat().st_size
        path.unlink(missing_ok=True)

    for rel in [*media_paths, avatar_path]:
        if rel:
            unlink(root / rel)
    safe = "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in handle)
    if safe:
        unlink(root / "avatars" / f"{safe}.jpg")    # same name fetch_avatar writes
    directory = (root / "media" / safe).resolve()
    if safe and root in directory.parents and directory.is_dir():
        for path in directory.rglob("*"):
            unlink(path)
        shutil.rmtree(directory, ignore_errors=True)
    return freed


# ---------------------------------------------------------------- eviction
def evict(force: bool = False) -> int:
    """Drop expired entries and, if still over the cap, the oldest ones.

    Returns bytes reclaimed.
    """
    reclaimed = 0
    root = cache_root()

    for row in db.get_connection().execute(
        "select post_id, media_index, rel_path, fetched_at from media_cache"
    ).fetchall():
        try:
            fetched = time.mktime(time.strptime(row["fetched_at"][:19], "%Y-%m-%dT%H:%M:%S"))
        except (ValueError, TypeError):
            fetched = 0.0
        if force or time.time() - fetched > MEDIA_TTL_SECONDS:
            path = root / row["rel_path"]
            if path.exists():
                reclaimed += path.stat().st_size
                path.unlink(missing_ok=True)
            with db.transaction() as tx:
                tx.execute(
                    "delete from media_cache where post_id = ? and media_index = ?",
                    (row["post_id"], row["media_index"]),
                )

    rows = db.get_connection().execute(
        "select post_id, media_index, rel_path, size from media_cache"
        " order by fetched_at"
    ).fetchall()
    total = sum(r["size"] for r in rows)
    for row in rows:
        if total <= MEDIA_MAX_BYTES:
            break
        path = root / row["rel_path"]
        if path.exists():
            reclaimed += path.stat().st_size
            path.unlink(missing_ok=True)
        total -= row["size"]
        with db.transaction() as tx:
            tx.execute(
                "delete from media_cache where post_id = ? and media_index = ?",
                (row["post_id"], row["media_index"]),
            )

    # Remove the per-channel directories left empty by eviction.
    for directory in (root / "media").iterdir() if (root / "media").exists() else []:
        if directory.is_dir() and not any(directory.iterdir()):
            shutil.rmtree(directory, ignore_errors=True)

    return reclaimed