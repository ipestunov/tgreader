"""Database layer: idempotency, id discipline, read state, JSON columns.

The most important test here is `test_posts_use_db_channel_id_not_entity_id`.
Telegram's entity id (1005640892) and SQLite's channels.id autoincrement are
different numbers; passing the former into posts.channel_id produces a FOREIGN
KEY constraint failure on the first real backfill, which is how the bug
presented.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tgreader.db as db  # noqa: E402


@pytest.fixture()
def conn(tmp_path: Path):
    connection = db.connect(tmp_path / "reader.db")
    db.apply_migrations(connection)
    original = db.get_connection
    db.get_connection = lambda: connection
    yield connection
    db.get_connection = original
    connection.close()


def make_post(msg_id: int, text: str = "hello", **overrides) -> dict:
    from tgreader.search import stem_text

    row = {
        "msg_id": msg_id,
        "date": f"2026-10-20T10:{msg_id % 60:02d}:00+00:00",
        "edit_date": None,
        "text": text,
        "html": None,
        "entities": [{"type": "TextUrl"}],
        "media": [{"type": "photo", "file_ref": "123"}],
        "media_count": 1,
        "links": ["https://example.test/a"],
        "views": 100,
        "forwards": 3,
        "grouped_id": None,
        "reply_to_msg_id": None,
        "photo": None,
        "post_url": f"https://t.me/test/{msg_id}",
        "fingerprint": "fp" + str(msg_id),
        "stem_text": stem_text(text),
    }
    row.update(overrides)
    return row


class TestChannelIdentity:
    def test_posts_use_db_channel_id_not_entity_id(self, conn):
        cid = db.upsert_channel("durov", "Durov")
        assert isinstance(cid, int)
        db.upsert_post(cid, make_post(1))
        stored = conn.execute("select channel_id from posts").fetchone()["channel_id"]
        assert stored == cid, "posts.channel_id must be channels.id, not entity id"

    def test_upsert_channel_is_idempotent_on_handle(self, conn):
        first = db.upsert_channel("durov", "Durov")
        second = db.upsert_channel("@Durov", "Durov Channel", about="new bio")
        assert first == second, "same handle must not create a second channel"
        assert conn.execute("select count(*) c from channels").fetchone()["c"] == 1
        assert conn.execute("select about from channels where id=?", (first,)).fetchone()["about"] == "new bio"

    def test_resolve_channel_db_id_by_handle(self, conn):
        cid = db.upsert_channel("telegram", "Telegram")
        assert db.resolve_channel_db_id(1005640892, "telegram") == cid
        assert db.resolve_channel_db_id(1005640892, "@telegram") == cid

    def test_resolve_returns_none_for_unknown(self, conn):
        assert db.resolve_channel_db_id(1, "does_not_exist") is None


class TestPostWrites:
    def test_reingesting_updates_not_duplicates(self, conn):
        cid = db.upsert_channel("x", "X")
        db.upsert_post(cid, make_post(1, "original"))
        db.upsert_post(cid, make_post(1, "edited text"))
        assert conn.execute("select count(*) c from posts").fetchone()["c"] == 1
        assert conn.execute("select text from posts").fetchone()["text"] == "edited text"

    def test_reingest_does_not_resurrect_read_state(self, conn):
        """A replayed event must never un-read a post."""
        cid = db.upsert_channel("x", "X")
        db.upsert_post(cid, make_post(1))
        post_id = conn.execute("select id from posts").fetchone()["id"]
        db.mark_read(post_id)
        assert db.get_connection().execute("select read_at from posts").fetchone()["read_at"]

        db.upsert_post(cid, make_post(1, "new text"))
        assert conn.execute("select read_at from posts").fetchone()["read_at"], "read_at was cleared by re-ingest"

    def test_bulk_and_single_produce_identical_rows(self, conn):
        cid = db.upsert_channel("x", "X")
        db.upsert_post(cid, make_post(1))
        single = conn.execute("select * from posts where msg_id=1").fetchone()

        db.upsert_channel("y", "Y")
        cid2 = db.upsert_channel("y", "Y")
        db.upsert_posts_bulk(cid2, [make_post(1)])
        bulk = conn.execute("select * from posts where msg_id=1").fetchone()

        for column in ("text", "links", "media", "entities", "views", "forwards", "stem_text", "fingerprint"):
            assert single[column] == bulk[column], f"{column} differs between write paths"

    def test_json_columns_round_trip(self, conn):
        cid = db.upsert_channel("x", "X")
        db.upsert_post(cid, make_post(1, links=["https://a.test", "https://b.test"]))
        row = conn.execute("select links, media, entities from posts").fetchone()
        assert json.loads(row["links"]) == ["https://a.test", "https://b.test"]
        assert json.loads(row["media"])[0]["type"] == "photo"

    def test_bulk_returns_written_count(self, conn):
        cid = db.upsert_channel("x", "X")
        assert db.upsert_posts_bulk(cid, [make_post(i) for i in range(1, 6)]) == 5


def seed_posts(n: int = 5, handle: str = "x"):
    """Module-level so every test class can use it (it was defined on
    TestReads only, and TestMigrations then failed with AttributeError)."""
    cid = db.upsert_channel(handle, handle.upper())
    db.upsert_posts_bulk(cid, [make_post(i) for i in range(1, n + 1)])
    return cid


class TestReads:
    def test_recent_posts_newest_first(self, conn):
        seed_posts()
        ids = [r["msg_id"] for r in db.recent_posts(limit=10)]
        assert ids == sorted(ids, reverse=True)

    def test_limit_is_respected(self, conn):
        seed_posts(10)
        assert len(db.recent_posts(limit=3)) == 3

    def test_unread_only_filter(self, conn):
        seed_posts()
        assert db.unread_count() == 5
        cid = db.resolve_channel_db_id(0, "x")
        db.mark_read(db.recent_posts(limit=1)[0]["id"])
        assert db.unread_count() == 4

    def test_mark_channel_read(self, conn):
        seed_posts()
        assert db.mark_channel_read("x") == 5
        assert db.unread_count() == 0

    def test_unmark_read(self, conn):
        seed_posts()
        pid = db.recent_posts(limit=1)[0]["id"]
        db.mark_read(pid)
        db.mark_read(pid, read=False)
        assert db.unread_count() == 5

    def test_search_finds_by_inflection(self, conn):
        cid = db.upsert_channel("x", "X")
        db.upsert_post(cid, make_post(1, "Путин обвинил Захарову"))
        assert len(db.search_posts("Захарова")) == 1

    def test_search_excludes_non_matches(self, conn):
        cid = db.upsert_channel("x", "X")
        db.upsert_post(cid, make_post(1, "Путин обвинил Захарову"))
        assert len(db.search_posts("несуществующее")) == 0

    def test_empty_search_returns_nothing(self, conn):
        cid = db.upsert_channel("x", "X")
        db.upsert_post(cid, make_post(1, "текст"))
        assert db.search_posts("") == []
        assert db.search_posts("   ") == []


class TestMigrations:
    def test_apply_is_repeatable(self, conn):
        for _ in range(3):
            db.apply_migrations(conn)

    def test_db_stats_reports_counts(self, conn):
        seed_posts(3)
        info = db.db_stats()
        assert info["channels"] == 1 and info["posts"] == 3
        assert info["newest"] is not None

class TestAvatarPhotoUrl:
    """Templates read channels.photo_url; it must follow the avatar cache."""

    def test_set_channel_photo_url(self, conn):
        db.upsert_channel("example_channel", "Example")
        db.set_channel_photo_url("@Example_Channel", "/avatar/example_channel")
        assert db.get_channel("example_channel")["photo_url"] == "/avatar/example_channel"

    def test_migration_backfills_cached_avatars_only(self, conn):
        db.upsert_channel("cached", "Cached")
        db.upsert_channel("uncached", "Uncached")
        conn.execute(
            "insert into avatar_cache (handle, rel_path, content_type, size, fetched_at)"
            " values ('cached', 'avatars/cached.jpg', 'image/jpeg', 1, '2026-10-22T00:00:00+00:00')"
        )
        db.apply_migrations(conn)
        assert db.get_channel("cached")["photo_url"] == "/avatar/cached"
        assert db.get_channel("uncached")["photo_url"] is None

    def test_migration_keeps_existing_photo_url(self, conn):
        db.upsert_channel("cached", "Cached", photo_url="/custom.png")
        conn.execute(
            "insert into avatar_cache (handle, rel_path, content_type, size, fetched_at)"
            " values ('cached', 'avatars/cached.jpg', 'image/jpeg', 1, '2026-10-22T00:00:00+00:00')"
        )
        db.apply_migrations(conn)
        assert db.get_channel("cached")["photo_url"] == "/custom.png"
