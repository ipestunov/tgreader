"""SQLite access for the reader.

One module owns every query so the rest of the codebase never writes SQL inline
and every write path is idempotent. SQLite specifics that matter here:

- WAL mode: one writer (the ingest worker) plus many readers (the web app).
- `busy_timeout` so a reader never gets SQLITE_BUSY when the worker commits.
- JSON columns are TEXT holding JSON; helpers convert at the boundary.
- Writes go through `_upsert` so a replayed Telegram event updates rather than
  duplicating -- posts are keyed on (channel_id, msg_id).
"""

from __future__ import annotations

import json
import sqlite3
import statistics
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = PROJECT_ROOT / "reader.db"

_local = threading.local()


def utcnow() -> str:
    """ISO8601 UTC with a fixed format so lexical sort == chronological sort."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect(path: Path | None = None, *, readonly: bool = False,
            check_same_thread: bool = True) -> sqlite3.Connection:
    """Open a connection.

    `check_same_thread` defaults to True: production code calls
    `get_connection()`, which hands each thread its own connection, so the
    guard never fires. Tests that share one connection with FastAPI's
    threadpool must pass False explicitly -- sharing across threads is exactly
    what the guard exists to catch.
    """
    db_path = Path(path or DB_PATH)
    if readonly and db_path.exists():
        conn = sqlite3.connect(
            f"file:{db_path}?mode=ro", uri=True, timeout=30,
            check_same_thread=check_same_thread,
        )
    else:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            db_path, timeout=30, isolation_level=None,
            check_same_thread=check_same_thread,
        )
        conn.execute("pragma journal_mode=wal")
        conn.execute("pragma synchronous=normal")
    conn.row_factory = sqlite3.Row
    conn.execute("pragma foreign_keys=on")
    conn.execute("pragma busy_timeout=30000")
    return conn


def get_connection() -> sqlite3.Connection:
    """Thread-local connection; SQLite connections are not thread-safe to share."""
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = connect()
        _local.conn = conn
    return conn


def close_connection() -> None:
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
        _local.conn = None


@contextmanager
def use_database(path: Path | str) -> Iterator[sqlite3.Connection]:
    """Point the thread-local connection at `path` for the duration.

    A test seam. Patching ``DB_PATH`` alone is not enough, because
    ``get_connection`` memoises the connection in thread-local storage -- the
    first call wins for the life of the thread, so a test that patches the path
    after any other test touched the database silently keeps reading the REAL
    production database. That produces failures that look like logic bugs and
    are actually leakage, and in the other direction it lets a test write to
    production data.

    Use this rather than patching, so the old connection is closed and the
    original path restored afterwards.
    """
    global DB_PATH
    previous_path = DB_PATH
    close_connection()
    DB_PATH = Path(path)
    try:
        yield get_connection()
    finally:
        close_connection()
        DB_PATH = previous_path


def apply_migrations(conn: sqlite3.Connection | None = None) -> list[str]:
    """Apply every migration in order. Idempotent, so safe on every boot."""
    conn = conn or get_connection()
    migrations = sorted((PROJECT_ROOT / "migrations").glob("*.sql"))
    applied = []
    for migration in migrations:
        conn.executescript(migration.read_text(encoding="utf-8"))
        applied.append(migration.name)
    return applied


@contextmanager
def transaction(conn: sqlite3.Connection | None = None) -> Iterator[sqlite3.Connection]:
    conn = conn or get_connection()
    conn.execute("begin")
    try:
        yield conn
    except Exception:
        conn.execute("rollback")
        raise
    else:
        conn.execute("commit")


# --------------------------------------------------------------------------
# channels
# --------------------------------------------------------------------------

def upsert_channel(
    handle: str,
    title: str,
    about: str | None = None,
    participants_count: int | None = None,
    is_private: bool = False,
    photo_url: str | None = None,
) -> int:
    handle = handle.lstrip("@").lower()
    with transaction() as conn:
        conn.execute(
            """
            insert into channels (handle, title, about, participants_count, is_private, photo_url, added_at)
            values (?, ?, ?, ?, ?, ?, ?)
            on conflict(handle) do update set
                title = excluded.title,
                about = coalesce(excluded.about, channels.about),
                participants_count = coalesce(excluded.participants_count, channels.participants_count),
                photo_url = coalesce(excluded.photo_url, channels.photo_url)
            """,
            (handle, title, about, participants_count, int(is_private), photo_url, utcnow()),
        )
        row = conn.execute("select id from channels where handle = ?", (handle,)).fetchone()
        return int(row["id"])


def get_channel(handle: str) -> sqlite3.Row | None:
    conn = get_connection()
    return conn.execute(
        "select * from channels where handle = ?", (handle.lstrip("@").lower(),)
    ).fetchone()


def set_channel_photo_url(handle: str, photo_url: str | None) -> None:
    """Point a channel at its served avatar.

    Every template reads `channels.photo_url`, but nothing used to write it:
    the worker cached avatars into avatar_cache and returned the URL to a
    caller that dropped it, so the UI showed the placeholder forever.
    """
    with transaction() as conn:
        conn.execute(
            "update channels set photo_url = ? where handle = ?",
            (photo_url, handle.lstrip("@").lower()),
        )


def list_channels() -> list[sqlite3.Row]:
    """Every channel with its unread count, for the sidebar and Settings.

    `unread` used to be absent, so the nav's per-channel pill (and the
    Settings table's Unread column) silently rendered nothing.
    """
    conn = get_connection()
    return conn.execute(
        "select c.*, coalesce(u.n, 0) as unread from channels c"
        " left join (select channel_id, count(*) n from posts"
        "            where read_at is null group by channel_id) u on u.channel_id = c.id"
        " order by c.title"
    ).fetchall()


def unread_counts() -> dict[str, Any]:
    """Unread totals for every sidebar pill, refreshed by the UI after reads."""
    conn = get_connection()
    channels = {r["handle"]: r["n"] for r in conn.execute(
        "select c.handle, count(p.id) n from channels c"
        " left join posts p on p.channel_id = c.id and p.read_at is null group by c.id")}
    folders = {r["slug"]: r["n"] for r in conn.execute(
        "select f.slug, count(p.id) n from folders f"
        " left join channel_folders cf on cf.folder_id = f.id"
        " left join posts p on p.channel_id = cf.channel_id and p.read_at is null"
        " group by f.id")}
    return {"total": sum(channels.values()), "channels": channels, "folders": folders,
            "starred": conn.execute("select count(*) from starred_posts").fetchone()[0]}


def folder_members() -> dict[str, list[str]]:
    """Folder slug -> handles in it, for the sidebar's expandable folders."""
    members: dict[str, list[str]] = {}
    for r in get_connection().execute(
            "select f.slug, c.handle from channel_folders cf"
            " join folders f on f.id = cf.folder_id"
            " join channels c on c.id = cf.channel_id order by c.title"):
        members.setdefault(r["slug"], []).append(r["handle"])
    return members


def set_favorite(handle: str, favorite: bool) -> None:
    """Favorite a channel. Stored in `channels.starred` (see migration 006)."""
    with transaction() as conn:
        conn.execute(
            "update channels set starred = ?, starred_at = ? where handle = ?",
            (int(favorite), utcnow() if favorite else None, handle.lstrip("@").lower()),
        )


def set_post_starred(post_id: int, starred: bool) -> bool:
    """Star or unstar one post. False if the post does not exist."""
    with transaction() as conn:
        if not conn.execute("select 1 from posts where id = ?", (post_id,)).fetchone():
            return False
        if starred:
            conn.execute("insert into starred_posts (post_id, starred_at) values (?, ?)"
                         " on conflict(post_id) do nothing", (post_id, utcnow()))
        else:
            conn.execute("delete from starred_posts where post_id = ?", (post_id,))
    return True


def resolve_channel_db_id(entity_id: int, handle: str | None = None) -> int | None:
    """Map a Telegram entity id to the channels table's autoincrement id.

    These are DIFFERENT numbers and conflating them is a foreign-key failure:
    Telethon's entity.id is e.g. 1005640892, while channels.id is whatever
    SQLite assigned on insert. posts.channel_id must reference the latter.
    """
    conn = get_connection()
    if handle:
        row = conn.execute(
            "select id from channels where handle = ?", (handle.lstrip("@").lower(),)
        ).fetchone()
        if row:
            return int(row["id"])
    row = conn.execute("select id from channels where handle = ?", (str(entity_id),)).fetchone()
    return int(row["id"]) if row else None


def mark_polled(channel_id: int) -> None:
    with transaction() as conn:
        conn.execute(
            "update channels set last_polled_at = ?, status = 'active' where id = ?",
            (utcnow(), channel_id),
        )


# --------------------------------------------------------------------------
# posts
# --------------------------------------------------------------------------

_POST_COLUMNS = (
    "msg_id", "date", "edit_date", "text", "html", "entities", "media",
    "media_count", "links", "views", "forwards", "grouped_id",
    "reply_to_msg_id", "photo", "post_url", "fingerprint", "stem_text",
    "fetched_at",
)


_JSON_COLUMNS = ("entities", "media", "links")


def _post_values(post: dict[str, Any]) -> list[Any]:
    """Row values in _POST_COLUMNS order, with JSON columns encoded.

    Shared by the single and bulk write paths so the two cannot drift.
    """
    values: list[Any] = []
    for col in _POST_COLUMNS:
        raw = post.get(col)
        if col in _JSON_COLUMNS and not isinstance(raw, str):
            raw = json.dumps(raw if raw is not None else [], ensure_ascii=False)
        elif raw is None and col in _JSON_COLUMNS:
            raw = "[]"
        elif col == "fetched_at" and raw is None:
            # Supplied explicitly rather than relying on the column default:
            # the default used datetime('now'), which writes a space-separated
            # string with NO offset, a different shape from every other
            # timestamp in this database.
            raw = utcnow()
        values.append(raw)
    return values


_POST_UPSERT_SQL = f"""
    insert into posts (channel_id, {", ".join(_POST_COLUMNS)})
    values (?, {", ".join("?" for _ in _POST_COLUMNS)})
    on conflict(channel_id, msg_id) do update set
        {", ".join(f"{c} = excluded.{c}" for c in _POST_COLUMNS if c != "msg_id")}
"""


def upsert_post(channel_id: int, post: dict[str, Any]) -> None:
    """Idempotent write. A replayed event or an edit updates the existing row.

    `read_at` is deliberately NOT in the update set: re-ingesting a post must
    never resurrect something the user already read.
    """
    with transaction() as conn:
        conn.execute(_POST_UPSERT_SQL, [channel_id, *_post_values(post)])


def upsert_posts_bulk(channel_id: int, posts: Iterable[dict[str, Any]]) -> int:
    """Batch write inside one transaction -- the backfill path.

    Takes an explicit connection when given one: the caller may already hold an
    open transaction, and silently using the thread-local connection instead
    made the channel row invisible to the insert (FOREIGN KEY constraint
    failed), because the channel had been written on a *different* connection.
    """
    conn = get_connection()
    count = 0
    with transaction(conn) as tx:
        for post in posts:
            tx.execute(_POST_UPSERT_SQL, [channel_id, *_post_values(post)])
            count += 1
    return count


def empty_posts(limit: int = 100) -> list[sqlite3.Row]:
    """Stored posts with no text and no media at all, newest first.

    Before Rich Text support, those posts were saved like this; newer rows
    always get text, media or an `unsupported` marker, so this list only
    shrinks. The worker refetches them (RichTextRefetch in worker.py).
    """
    return get_connection().execute(
        "select p.id, p.msg_id, p.channel_id, c.handle from posts p"
        " join channels c on c.id = p.channel_id"
        " where coalesce(p.text, '') = '' and coalesce(p.media, '[]') = '[]'"
        " order by p.date desc limit ?", (limit,),
    ).fetchall()


def mark_post_unsupported(post_id: int, kind: str) -> None:
    """Stop refetching a post Telegram no longer returns (deleted, say)."""
    with transaction() as conn:
        conn.execute("update posts set media = ?, media_count = 1 where id = ?",
                     (json.dumps([{"type": "unsupported", "kind": kind}]), post_id))


# Selected with every post row: `favorite` is the channel's flag, `is_starred`
# the post's own. Both used to be one "starred", on the channel only.
_POST_FLAGS = ("c.starred as favorite,"
               " exists(select 1 from starred_posts sp where sp.post_id = p.id) as is_starred")


def recent_posts(
    limit: int = 50,
    channel_id: int | None = None,
    unread_only: bool = False,
    folder_slug: str | None = None,
    tag_slug: str | None = None,
    channel_handle: str | None = None,
    offset: int = 0,
    starred_only: bool = False,
) -> list[sqlite3.Row]:
    """The feed query. Filters compose; ordering is newest first.

    `channel_handle` filters by username in SQL. An earlier version filtered by
    channel in Python after the LIMIT, which meant asking for one channel could
    return a full page of *other* channels and then discard most of it -- the
    requested channel often did not appear at all.
    """
    conn = get_connection()
    where, params = _feed_filters(channel_id, unread_only, folder_slug, tag_slug, channel_handle,
                                  starred_only)
    # Order matters: the placeholders below are `limit ? offset ?`.
    params.extend([limit, offset])
    return conn.execute(
        f"""
        select p.*, c.handle, c.title, c.photo_url, {_POST_FLAGS}
          from posts p
          join channels c on c.id = p.channel_id
          {where}
         order by p.date desc, p.id desc
         limit ? offset ?
        """,
        params,
    ).fetchall()


def count_feed(folder_slug: str | None = None, tag_slug: str | None = None,
               channel_handle: str | None = None) -> dict[str, int]:
    """Total, unread and starred posts in one feed scope, for the All / Unread / Starred switch.

    Built from the same filters as recent_posts, so the counts always agree
    with what the feed lists.
    """
    where, params = _feed_filters(None, False, folder_slug, tag_slug, channel_handle)
    row = get_connection().execute(
        f"select count(*) total, sum(p.read_at is null) unread, count(sp.post_id) starred"
        f" from posts p join channels c on c.id = p.channel_id"
        f" left join starred_posts sp on sp.post_id = p.id {where}", params,
    ).fetchone()
    return {"total": row["total"], "unread": row["unread"] or 0, "starred": row["starred"]}


def _feed_filters(channel_id: int | None, unread_only: bool, folder_slug: str | None,
                  tag_slug: str | None, channel_handle: str | None,
                  starred_only: bool = False) -> tuple[str, list[Any]]:
    """WHERE clause shared by the feed query and its counts (posts p, channels c)."""
    clauses: list[str] = []
    params: list[Any] = []

    if channel_id is not None:
        clauses.append("p.channel_id = ?")
        params.append(channel_id)
    if channel_handle:
        clauses.append("c.handle = ?")
        params.append(channel_handle)
    if unread_only:
        clauses.append("p.read_at is null")
    if starred_only:
        clauses.append("p.id in (select post_id from starred_posts)")
    if folder_slug:
        clauses.append(
            "p.channel_id in (select cf.channel_id from channel_folders cf "
            "join folders f on f.id = cf.folder_id where f.slug = ?)"
        )
        params.append(folder_slug)
    if tag_slug:
        clauses.append(
            "p.channel_id in (select ct.channel_id from channel_tags ct "
            "join tags t on t.id = ct.tag_id where t.slug = ?)"
        )
        params.append(tag_slug)

    where = f"where {' and '.join(clauses)}" if clauses else ""
    return where, params


def unread_count(scope: str | None = None) -> int:
    conn = get_connection()
    if scope:
        return conn.execute(
            "select count(*) c from posts where read_at is null and channel_id in "
            "(select id from channels where handle = ?)",
            (scope.lstrip("@").lower(),),
        ).fetchone()["c"]
    return conn.execute("select count(*) c from posts where read_at is null").fetchone()["c"]


def mark_read(post_id: int, read: bool = True) -> None:
    with transaction() as conn:
        conn.execute(
            "update posts set read_at = ? where id = ?",
            (utcnow() if read else None, post_id),
        )


def mark_channel_read(handle: str) -> int:
    with transaction() as conn:
        cur = conn.execute(
            "update posts set read_at = ? where read_at is null and channel_id in "
            "(select id from channels where handle = ?)",
            (utcnow(), handle.lstrip("@").lower()),
        )
        return cur.rowcount


# --------------------------------------------------------------------------
# search
# --------------------------------------------------------------------------

def search_posts(query: str, limit: int = 50) -> list[sqlite3.Row]:
    """Russian-aware full-text search.

    The query MUST be stemmed by the caller (tgreader.search.stem_query) before
    it reaches MATCH -- unicode61 does not stem, and Russian inflects heavily.
    """
    from tgreader.search import to_match_query

    conn = get_connection()
    match = to_match_query(query)
    if not match:
        return []
    return conn.execute(
        f"""
        select p.*, c.handle, c.title, {_POST_FLAGS}
          from posts_fts f
          join posts p on p.id = f.rowid
          join channels c on c.id = p.channel_id
         where posts_fts match ?
         order by bm25(posts_fts), p.date desc
         limit ?
        """,
        (match, limit),
    ).fetchall()


# --------------------------------------------------------------------------
# stats (Phase 4 helpers, used by the health page)
# --------------------------------------------------------------------------

def channel_health_rows() -> list[sqlite3.Row]:
    conn = get_connection()
    return conn.execute(
        """
        select c.id, c.handle, c.title, c.starred, c.pinned, c.last_post_at,
               s.posts, s.posts_per_day, s.burst_ratio, s.duplicate_ratio,
               s.noise_score, s.dead_score, s.verdict, s.window_days, s.computed_at
          from channels c
          left join channel_stats s on s.channel_id = c.id and s.window_days = 30
         order by coalesce(s.noise_score, 0) desc, c.title
        """
    ).fetchall()


def delete_posts_older_than(days: int, channel_id: int | None = None) -> int:
    """Retention prune: remove posts older than `days`.

    Exists because a bug pulled 200 pre-window posts from a channel that had no
    cached history (catchup treated min_id=0 as "newest 200"). The reader's
    window is deliberately ~30 days -- a full history on a high-volume channel
    means thousands of requests against a real account.
    """
    from datetime import datetime, timedelta, timezone

    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with transaction() as conn:
        # A starred post is one the user chose to keep; the window is for the rest.
        keep = " and id not in (select post_id from starred_posts)"
        if channel_id is None:
            cur = conn.execute("delete from posts where date < ?" + keep, (cutoff,))
        else:
            cur = conn.execute(
                "delete from posts where date < ? and channel_id = ?" + keep, (cutoff, channel_id)
            )
        return cur.rowcount


def count_posts(channel_id: int | None = None) -> int:
    """Row count, optionally scoped to one channel.

    Used by catchup to report genuinely-new rows: upsert returns the number of
    rows processed, which is not the same as rows inserted.
    """
    conn = get_connection()
    if channel_id is None:
        return conn.execute("select count(*) c from posts").fetchone()["c"]
    return conn.execute(
        "select count(*) c from posts where channel_id = ?", (channel_id,)
    ).fetchone()["c"]


def db_stats() -> dict[str, Any]:
    conn = get_connection()
    return {
        "channels": conn.execute("select count(*) c from channels").fetchone()["c"],
        "posts": conn.execute("select count(*) c from posts").fetchone()["c"],
        "unread": conn.execute("select count(*) c from posts where read_at is null").fetchone()["c"],
        "favorites": conn.execute("select count(*) c from channels where starred = 1").fetchone()["c"],
        "starred": conn.execute("select count(*) c from starred_posts").fetchone()["c"],
        "oldest": conn.execute("select min(date) d from posts").fetchone()["d"],
        "newest": conn.execute("select max(date) d from posts").fetchone()["d"],
    }

# --------------------------------------------------------------------------
# folders and tags (Phase 3 UI)
# --------------------------------------------------------------------------

def create_folder(slug: str, name: str, icon: str | None = None, position: int = 0) -> int:
    slug = slug.strip().lower().replace(" ", "-")
    with transaction() as conn:
        conn.execute(
            "insert into folders (slug, name, icon, position) values (?, ?, ?, ?) "
            "on conflict(slug) do update set name = excluded.name, icon = excluded.icon",
            (slug, name, icon, position),
        )
        return int(conn.execute("select id from folders where slug = ?", (slug,)).fetchone()["id"])


def rename_folder(slug: str, name: str, icon: str | None) -> bool:
    """Change a folder's display name and icon. False if there is no such folder.

    The slug stays as it was: it is the folder's identity in URLs
    (/?folder=<slug>), in the sidebar's remembered open/closed state and in
    the unread pills, so renaming must not break links or that state.
    """
    with transaction() as conn:
        return conn.execute(
            "update folders set name = ?, icon = ? where slug = ?", (name, icon, slug)
        ).rowcount > 0


def folder_name_taken(name: str, except_slug: str | None = None) -> bool:
    return get_connection().execute(
        "select 1 from folders where lower(name) = lower(?) and slug is not ?",
        (name.strip(), except_slug),
    ).fetchone() is not None


def list_folders() -> list[sqlite3.Row]:
    return get_connection().execute(
        """
        select f.*, (select count(*) from channel_folders cf where cf.folder_id = f.id) as channel_count,
               (select count(*) from posts p join channel_folders cf2 on cf2.channel_id = p.channel_id
                 where cf2.folder_id = f.id and p.read_at is null) as unread
          from folders f order by f.position, f.name
        """
    ).fetchall()


def get_folder(slug: str) -> sqlite3.Row | None:
    return get_connection().execute("select * from folders where slug = ?", (slug,)).fetchone()


def channel_handles() -> set[str]:
    """Just the handles: the worker checks this every 8 seconds."""
    return {r[0] for r in get_connection().execute("select handle from channels")}


def remove_channel(handle: str) -> dict[str, Any] | None:
    """Delete a channel and everything stored for it. None if it is unknown.

    Posts, folder/tag links, stats and suggestions go by `on delete cascade`.
    The media tables have no foreign key to posts, so their rows are removed
    here explicitly -- otherwise the index would keep pointing at files that
    media.drop_channel_files() is about to delete. The cached file paths are
    returned for that call; the database knows them, the web tier does not.

    Nothing on the Telegram side changes: the reader never joins a channel,
    it only reads it, so there is nothing to leave.
    """
    handle = handle.lstrip("@").lower()
    with transaction() as conn:
        row = conn.execute("select id, title from channels where handle = ?",
                           (handle,)).fetchone()
        if not row:
            return None
        cid = row["id"]
        media_paths = [r["rel_path"] for r in conn.execute(
            "select rel_path from media_cache where post_id in"
            " (select id from posts where channel_id = ?)", (cid,))]
        avatar = conn.execute("select rel_path from avatar_cache where handle = ?",
                              (handle,)).fetchone()
        posts = conn.execute("select count(*) from posts where channel_id = ?",
                             (cid,)).fetchone()[0]
        for table in ("media_cache", "media_queue"):
            conn.execute(f"delete from {table} where post_id in"
                         " (select id from posts where channel_id = ?)", (cid,))
        conn.execute("delete from channels where id = ?", (cid,))
        conn.execute("delete from avatar_cache where handle = ?", (handle,))
        # Also lets the handle be queued again from the Add page later.
        conn.execute("delete from pending_channels where handle = ?", (handle,))
        conn.execute("delete from backfill_requests where handle = ?", (handle,))
    return {
        "handle": handle,
        "title": row["title"],
        "posts": posts,
        "media_paths": media_paths,
        "avatar_path": avatar["rel_path"] if avatar else None,
    }


def delete_folder(slug: str) -> None:
    with transaction() as conn:
        conn.execute("delete from folders where slug = ?", (slug,))


def set_channel_folders(handle: str, folder_slugs: list[str]) -> None:
    with transaction() as conn:
        row = conn.execute(
            "select id from channels where handle = ?", (handle.lstrip("@").lower(),)
        ).fetchone()
        if not row:
            return
        cid = row["id"]
        conn.execute("delete from channel_folders where channel_id = ?", (cid,))
        for slug in folder_slugs:
            conn.execute(
                "insert or ignore into channel_folders (channel_id, folder_id) "
                "select ?, id from folders where slug = ?",
                (cid, slug.strip().lower()),
            )


def channel_folders(handle: str) -> list[str]:
    return [
        r["slug"]
        for r in get_connection().execute(
            "select f.slug from channel_folders cf join folders f on f.id = cf.folder_id "
            "join channels c on c.id = cf.channel_id where c.handle = ? order by f.position",
            (handle.lstrip("@").lower(),),
        )
    ]


def create_tag(slug: str, name: str, color: str | None = None) -> int:
    slug = slug.strip().lower().replace(" ", "-")
    with transaction() as conn:
        conn.execute(
            "insert into tags (slug, name, color) values (?, ?, ?) "
            "on conflict(slug) do update set name = excluded.name, color = excluded.color",
            (slug, name, color),
        )
        return int(conn.execute("select id from tags where slug = ?", (slug,)).fetchone()["id"])


def list_tags() -> list[sqlite3.Row]:
    return get_connection().execute(
        """
        select t.*, (select count(*) from channel_tags ct where ct.tag_id = t.id) as channel_count
          from tags t order by t.name
        """
    ).fetchall()


def delete_tag(slug: str) -> None:
    with transaction() as conn:
        conn.execute("delete from tags where slug = ?", (slug,))


def add_channel_tag(handle: str, tag_slug: str) -> None:
    with transaction() as conn:
        conn.execute(
            "insert or ignore into channel_tags (channel_id, tag_id) "
            "select c.id, t.id from channels c, tags t where c.handle = ? and t.slug = ?",
            (handle.lstrip("@").lower(), tag_slug.strip().lower()),
        )


def remove_channel_tag(handle: str, tag_slug: str) -> None:
    with transaction() as conn:
        conn.execute(
            "delete from channel_tags where channel_id = (select id from channels where handle = ?) "
            "and tag_id = (select id from tags where slug = ?)",
            (handle.lstrip("@").lower(), tag_slug.strip().lower()),
        )


def channel_tags(handle: str) -> list[sqlite3.Row]:
    return get_connection().execute(
        "select t.* from channel_tags ct join tags t on t.id = ct.tag_id "
        "join channels c on c.id = ct.channel_id where c.handle = ? order by t.name",
        (handle.lstrip("@").lower(),),
    ).fetchall()


# --------------------------------------------------------------------------
# read-mode navigation
# --------------------------------------------------------------------------

def get_post(post_id: int) -> sqlite3.Row | None:
    return get_connection().execute(
        f"""
        select p.*, c.handle, c.title, {_POST_FLAGS}
          from posts p join channels c on c.id = p.channel_id
         where p.id = ?
        """,
        (post_id,),
    ).fetchone()


def adjacent_post(post_id: int, direction: str, channel_handle: str | None = None,
                  unread_only: bool = False) -> sqlite3.Row | None:
    """Next/previous post for read-mode navigation.

    Ordering is (date, id) so it is stable when several posts share a timestamp
    -- album members and burst-posting channels routinely do.
    """
    conn = get_connection()
    current = get_post(post_id)
    if not current:
        return None

    op = "<" if direction == "prev" else ">"
    order = "desc" if direction == "prev" else "asc"
    clauses = ["(p.date, p.id) {} (?, ?)".format(op)]
    params: list[Any] = [current["date"], post_id]

    if channel_handle:
        clauses.append("c.handle = ?")
        params.append(channel_handle.lstrip("@").lower())
    if unread_only:
        clauses.append("p.read_at is null")

    return conn.execute(
        f"""
        select p.*, c.handle, c.title
          from posts p join channels c on c.id = p.channel_id
         where {' and '.join(clauses)}
         order by p.date {order}, p.id {order}
         limit 1
        """,
        params,
    ).fetchone()


def next_unread(channel_handle: str | None = None) -> sqlite3.Row | None:
    """The post read-mode should jump to: oldest unread, so reading is FIFO."""
    conn = get_connection()
    if channel_handle:
        return conn.execute(
            """
            select p.*, c.handle, c.title from posts p
              join channels c on c.id = p.channel_id
             where p.read_at is null and c.handle = ?
             order by p.date asc, p.id asc limit 1
            """,
            (channel_handle.lstrip("@").lower(),),
        ).fetchone()
    return conn.execute(
        """
        select p.*, c.handle, c.title from posts p
          join channels c on c.id = p.channel_id
         where p.read_at is null
         order by p.date asc, p.id asc limit 1
        """
    ).fetchone()


# --------------------------------------------------------------------------
# channels queued from the web UI (the worker subscribes them)
# --------------------------------------------------------------------------
#
# Status flow: queued -> backfilling -> subscribed, or -> failed with a note.
# The web tier only ever inserts 'queued'; every later state is the worker's.

def queued_channel_count() -> int:
    """Cheap check the worker's 8-second poller makes before doing any work."""
    return get_connection().execute(
        "select count(*) from pending_channels where status = 'queued'"
    ).fetchone()[0]


def set_pending_channel_status(handle: str, status: str, note: str | None = None,
                               *, from_status: str | None = None) -> None:
    # lower(): rows queued before the Add form lowercased handles keep their
    # original spelling, and an exact match left them stuck at 'backfilling'.
    sql = "update pending_channels set status = ?, note = ? where lower(handle) = ?"
    params: list[Any] = [status, note, handle.lstrip("@").lower()]
    if from_status:
        sql += " and status = ?"
        params.append(from_status)
    with transaction() as conn:
        conn.execute(sql, params)


def requeue_interrupted_channels() -> int:
    """Put back channels whose backfill died with the previous worker.

    Backfill is idempotent (upserts on channel_id, msg_id), so re-running it
    is safe; leaving the row at 'backfilling' would strand it forever.
    """
    with transaction() as conn:
        return conn.execute(
            "update pending_channels set status = 'queued',"
            " note = 'requeued after a worker restart' where status = 'backfilling'"
        ).rowcount


# --------------------------------------------------------------------------
# manual deep backfill (the worker fulfils it, see backfill_requests in 007)
# --------------------------------------------------------------------------

def queue_backfill(handle: str, days: int) -> bool:
    """Queue a deep backfill. False if one is already queued or running.

    A finished or failed row is replaced, so the same channel can be pushed
    further back later.
    """
    handle = handle.lstrip("@").lower()
    with transaction() as conn:
        cur = conn.execute(
            "insert into backfill_requests (handle, days, status, requested_at)"
            " values (?, ?, 'queued', ?)"
            " on conflict(handle) do update set days = excluded.days,"
            " status = 'queued', note = null, requested_at = excluded.requested_at,"
            " finished_at = null"
            " where backfill_requests.status not in ('queued', 'running')",
            (handle, int(days), utcnow()),
        )
        return cur.rowcount > 0


def get_backfill_request(handle: str) -> sqlite3.Row | None:
    return get_connection().execute(
        "select * from backfill_requests where handle = ?",
        (handle.lstrip("@").lower(),),
    ).fetchone()


def queued_backfills() -> list[sqlite3.Row]:
    return get_connection().execute(
        "select * from backfill_requests where status = 'queued' order by requested_at"
    ).fetchall()


def set_backfill_status(handle: str, status: str, note: str | None = None) -> None:
    finished = utcnow() if status in ("done", "failed") else None
    with transaction() as conn:
        conn.execute(
            "update backfill_requests set status = ?, note = ?, finished_at = ?"
            " where handle = ?",
            (status, note, finished, handle.lstrip("@").lower()),
        )


def requeue_interrupted_backfills() -> int:
    """Put back deep backfills that died with the previous worker.

    Safe to rerun: the deep walk starts below the oldest cached post, so a
    resumed run continues where the dead one stopped.
    """
    with transaction() as conn:
        return conn.execute(
            "update backfill_requests set status = 'queued',"
            " note = 'requeued after a worker restart' where status = 'running'"
        ).rowcount


def oldest_post(channel_id: int) -> sqlite3.Row | None:
    """Lowest msg_id and earliest date cached for a channel."""
    row = get_connection().execute(
        "select min(msg_id) msg_id, min(date) date from posts where channel_id = ?",
        (channel_id,),
    ).fetchone()
    return row if row and row["msg_id"] is not None else None


# --------------------------------------------------------------------------
# classification suggestions (Phase 4b, approval-gated)
# --------------------------------------------------------------------------

def save_suggestion(channel_handle: str, kind: str, value: str, confidence: float,
                    evidence: dict[str, Any] | None = None, source: str = "rules",
                    is_new_tag: bool = False) -> None:
    with transaction() as conn:
        cid_row = conn.execute(
            "select id from channels where handle = ?", (channel_handle.lstrip("@").lower(),)
        ).fetchone()
        if not cid_row:
            return
        cid = cid_row["id"]
        # Never re-surface something the operator already dismissed.
        existing = conn.execute(
            "select id, dismissed, applied from classification_suggestions "
            "where channel_id = ? and kind = ? and value = ?",
            (cid, kind, value),
        ).fetchone()
        if existing:
            if existing["dismissed"] or existing["applied"]:
                return
            conn.execute(
                "update classification_suggestions set confidence = ?, evidence = ? where id = ?",
                (confidence, json.dumps(evidence or {}, ensure_ascii=False), existing["id"]),
            )
            return
        conn.execute(
            "insert into classification_suggestions "
            "(channel_id, kind, value, confidence, evidence, source, is_new_tag) "
            "values (?, ?, ?, ?, ?, ?, ?)",
            (cid, kind, value, confidence,
             json.dumps(evidence or {}, ensure_ascii=False), source, int(is_new_tag)),
        )


def clear_pending_suggestions(channel_handle: str) -> int:
    """Drop a channel's unresolved suggestions before a fresh pass.

    Applied and dismissed rows are kept: dismissals are what stop a label from
    being proposed again.
    """
    with transaction() as conn:
        return conn.execute(
            """
            delete from classification_suggestions
             where dismissed = 0 and applied = 0
               and channel_id = (select id from channels where handle = ?)
            """,
            (channel_handle.lstrip("@").lower(),),
        ).rowcount


def pending_suggestions(channel_handle: str) -> list[sqlite3.Row]:
    return get_connection().execute(
        """
        select s.* from classification_suggestions s join channels c on c.id = s.channel_id
         where c.handle = ? and s.dismissed = 0 and s.applied = 0
         order by s.kind, s.confidence desc
        """,
        (channel_handle.lstrip("@").lower(),),
    ).fetchall()


def resolve_suggestion(suggestion_id: int, applied: bool) -> None:
    with transaction() as conn:
        conn.execute(
            "update classification_suggestions set applied = ?, dismissed = ? where id = ?",
            (int(applied), int(not applied), suggestion_id),
        )


# --------------------------------------------------------------------------
# daily digest (Phase 5): the SQL layer. The selection and rendering rules
# live in tgreader.digest; this file owns the queries and the writes.
# --------------------------------------------------------------------------

def digest_candidate_posts(start: str, end: str) -> list[sqlite3.Row]:
    """Posts in [start, end) from active, unmuted channels, newest first.

    Muted and paused channels are excluded in SQL so the selection rules never
    see them; a muted channel is an explicit "keep this out of my face".
    """
    return get_connection().execute(
        """
        select p.id, p.msg_id, p.date, p.text, p.views, p.links, p.fingerprint,
               p.post_url, c.id as channel_id, c.handle, c.title, c.starred
          from posts p
          join channels c on c.id = p.channel_id
         where p.date >= ? and p.date < ? and c.muted = 0 and c.status = 'active'
         order by p.date desc, p.id desc
        """,
        (start, end),
    ).fetchall()


def channel_median_views(end: str, days: int = 30, min_samples: int = 5) -> dict[int, float]:
    """Per-channel median views over the `days` ending at `end`.

    The digest's bar for "above average" is the channel's own history, not the
    corpus: a 50k-view channel and a 300-view channel are each judged against
    themselves. Channels with fewer than `min_samples` views-carrying posts
    have no bar, so only links or keywords can qualify their posts -- a median
    of two posts would flag half of everything.
    """
    from datetime import datetime, timedelta

    cutoff = (datetime.fromisoformat(end) - timedelta(days=days)).isoformat()
    rows = get_connection().execute(
        "select channel_id, views from posts"
        " where views is not null and date >= ? and date < ?",
        (cutoff, end),
    ).fetchall()
    grouped: dict[int, list[int]] = {}
    for r in rows:
        views = r["views"]
        # The query filters `views is not null`, but the row type does not say
        # so; guard rather than assert, a skipped row is harmless.
        if views is None:
            continue
        grouped.setdefault(int(r["channel_id"]), []).append(int(views))
    return {
        cid: float(statistics.median(views))
        for cid, views in grouped.items()
        if len(views) >= min_samples
    }


def save_digest(run_date: str, items: list[tuple[int, str]], body_md: str,
                render_json: dict[str, Any], *, channel_count: int,
                post_count: int, scope_type: str = "all",
                scope_ref: str | None = None) -> int:
    """Replace the day's digest row, render and items, in one transaction.

    Delete-then-insert rather than an upsert: the uniqueness is over
    coalesce(scope_ref, ''), an expression ON CONFLICT cannot target. A
    regenerate is therefore a full replace, which is the intended semantics --
    the day's digest is whatever the last run produced.
    """
    with transaction() as conn:
        conn.execute(
            "delete from digests where run_date = ? and scope_type = ?"
            " and coalesce(scope_ref, '') = coalesce(?, '')",
            (run_date, scope_type, scope_ref),
        )
        cur = conn.execute(
            "insert into digests (run_date, scope_type, scope_ref, channel_count,"
            " post_count, body_md, created_at) values (?, ?, ?, ?, ?, ?, ?)",
            (run_date, scope_type, scope_ref, channel_count, post_count, body_md, utcnow()),
        )
        digest_id = int(cur.lastrowid)
        # The structured output the page renders from. body_md above stays the
        # flat audit text; a future push would send that, not this.
        conn.execute(
            "insert into digest_render (digest_id, render_json, updated_at) values (?, ?, ?)",
            (digest_id, json.dumps(render_json, ensure_ascii=False), utcnow()),
        )
        # `or ignore`: a post may legitimately appear in two stories; its
        # recorded reason is whichever story the renderer listed first.
        for post_id, reason in items:
            conn.execute(
                "insert or ignore into digest_items (digest_id, post_id, reason)"
                " values (?, ?, ?)",
                (digest_id, post_id, reason),
            )
    return digest_id


def get_digest(run_date: str, scope_type: str = "all") -> sqlite3.Row | None:
    return get_connection().execute(
        "select * from digests where run_date = ? and scope_type = ?",
        (run_date, scope_type),
    ).fetchone()


def latest_digest() -> sqlite3.Row | None:
    return get_connection().execute(
        "select * from digests order by run_date desc, id desc limit 1"
    ).fetchone()


def list_digests(limit: int = 14) -> list[sqlite3.Row]:
    return get_connection().execute(
        "select run_date, post_count, channel_count, created_at from digests"
        " order by run_date desc limit ?",
        (limit,),
    ).fetchall()


def digest_render(digest_id: int) -> dict[str, Any] | None:
    row = get_connection().execute(
        "select render_json from digest_render where digest_id = ?", (digest_id,)
    ).fetchone()
    if row is None:
        return None
    try:
        parsed = json.loads(row["render_json"])
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def digest_posts(digest_id: int) -> list[sqlite3.Row]:
    """The digest's posts joined back to their channels, for story cards."""
    return get_connection().execute(
        """
        select p.id, p.msg_id, p.date, p.text, p.views, p.post_url, p.read_at,
               c.handle, c.title, c.photo_url, c.starred, di.reason
          from digest_items di
          join posts p on p.id = di.post_id
          join channels c on c.id = p.channel_id
         where di.digest_id = ?
         order by p.date desc
        """,
        (digest_id,),
    ).fetchall()


def mark_digest_posts_read(digest_id: int) -> int:
    """Mark every post the digest included as read. Returns how many changed.

    Reading the summary IS catching up on those posts -- the digest is the
    triage view of the day's feed.
    """
    with transaction() as conn:
        cur = conn.execute(
            "update posts set read_at = ? where read_at is null and id in"
            " (select post_id from digest_items where digest_id = ?)",
            (utcnow(), digest_id),
        )
        return cur.rowcount


# ---------------------------------------------------------------- app settings

def get_settings(prefix: str) -> dict[str, str]:
    """Every stored setting under `prefix` ("digest." -> {"digest.x": ...})."""
    rows = get_connection().execute(
        "select key, value from app_settings where key like ? escape '\\'",
        (prefix.replace("_", "\\_").replace("%", "\\%") + "%",),
    ).fetchall()
    return {r["key"]: r["value"] for r in rows}


def set_settings(values: dict[str, str]) -> None:
    """Upsert several settings in one transaction: a form save is all-or-nothing."""
    now = utcnow()
    with transaction() as conn:
        for key, value in values.items():
            conn.execute(
                "insert into app_settings (key, value, updated_at) values (?, ?, ?)"
                " on conflict(key) do update set value = excluded.value,"
                " updated_at = excluded.updated_at",
                (key, value, now),
            )


def delete_settings(prefix: str) -> int:
    """Drop every override under `prefix`, falling back to .env defaults."""
    with transaction() as conn:
        cur = conn.execute(
            "delete from app_settings where key like ? escape '\\'",
            (prefix.replace("_", "\\_").replace("%", "\\%") + "%",),
        )
        return cur.rowcount
