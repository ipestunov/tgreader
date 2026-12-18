"""Media cache: TTL, eviction, and the no-network contract.

The behaviour these tests protect is the one decided on 2026-10-22: opening an
old post whose media has expired re-fetches it from Telegram, but the *web tier*
must never be the thing that talks to Telegram.
"""

import sqlite3
import time
from pathlib import Path

import pytest

from tgreader import db, media


@pytest.fixture
def cache(tmp_path, monkeypatch):
    """An isolated DB + cache dir for one test.

    Uses db.use_database rather than patching DB_PATH: get_connection()
    memoises its connection in thread-local storage, so a patched path is
    ignored once any earlier test has opened the database -- and the test then
    silently reads and writes the REAL production reader.db.
    """
    db_path = tmp_path / "reader.db"
    for migration in sorted((Path(__file__).parent.parent / "migrations").glob("*.sql")):
        sqlite3.connect(db_path).executescript(migration.read_text())

    monkeypatch.setattr(media, "cache_root", lambda: tmp_path / "cache")
    (tmp_path / "cache" / "media").mkdir(parents=True, exist_ok=True)
    (tmp_path / "cache" / "avatars").mkdir(parents=True, exist_ok=True)

    with db.use_database(db_path):
        yield tmp_path / "cache"


def _seed_post(_db_path=None) -> int:
    """Insert one channel + post into the currently-bound test database."""
    conn = db.get_connection()
    conn.execute("insert into channels(handle,title) values('testchan','Test')")
    conn.execute(
        "insert into posts(channel_id,msg_id,date,post_url,media)"
        " values(1,10,'2026-10-01T00:00:00+00:00','u',"
        "'[{\"type\":\"photo\",\"file_ref\":\"123\",\"dc_id\":2}]')"
    )
    return conn.execute("select id from posts").fetchone()["id"]


class TestLookup:
    def test_miss_on_unknown_post(self, cache):
        assert media.lookup(999, 0) is None

    def test_hit_returns_file_and_type(self, cache, tmp_path):
        post_id = _seed_post()
        rel = media.rel_path_for("testchan", 10, 0, "image/jpeg")
        path = media.cache_root() / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xd8\xff\xdbJPEGDATA")
        media.record(post_id, 0, rel, "image/jpeg", 11)

        found = media.lookup(post_id, 0)
        assert found is not None
        path_out, ctype = found
        assert path_out.read_bytes().startswith(b"\xff\xd8")
        assert ctype == "image/jpeg"

    def test_expired_is_a_miss_and_deletes_the_file(self, cache, tmp_path):
        """An old post must re-fetch from Telegram, not serve a stale file."""
        post_id = _seed_post()
        rel = media.rel_path_for("testchan", 10, 0, "image/jpeg")
        path = media.cache_root() / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"old")
        media.record(post_id, 0, rel, "image/jpeg", 3)

        # Backdate beyond the TTL.
        with db.transaction() as tx:
            tx.execute(
                "update media_cache set fetched_at = ? where post_id = ?",
                ("2020-01-01T00:00:00+00:00", post_id),
            )

        assert media.lookup(post_id, 0) is None
        assert not path.exists(), "expired file should be deleted, not left to rot"
        rows = db.get_connection().execute("select * from media_cache").fetchall()
        assert rows == [], "expired row should be removed from the index"

    def test_missing_file_on_disk_is_a_miss(self, cache, tmp_path):
        """A row pointing at a deleted file must not 500."""
        post_id = _seed_post()
        rel = media.rel_path_for("testchan", 10, 0, "image/jpeg")
        media.record(post_id, 0, rel, "image/jpeg", 3)
        assert media.lookup(post_id, 0) is None


class TestEnqueue:
    def test_enqueue_is_idempotent(self, cache, tmp_path):
        """Scrolling back and forth must not queue a download every time."""
        post_id = _seed_post()
        assert media.enqueue(post_id, 0) is True
        assert media.enqueue(post_id, 0) is False
        rows = media.pending()
        assert len(rows) == 1

    def test_different_media_indices_queue_separately(self, cache, tmp_path):
        post_id = _seed_post()
        assert media.enqueue(post_id, 0) is True
        assert media.enqueue(post_id, 1) is True
        assert len(media.pending()) == 2


class TestWorkerQueue:
    def test_claim_and_complete(self, cache, tmp_path):
        post_id = _seed_post()
        media.enqueue(post_id, 0)
        row = media.pending()[0]
        media.claim(row["id"])
        assert media.pending() == [], "claimed rows are not re-offered"

        rel = media.rel_path_for("testchan", 10, 0, "image/jpeg")
        path = media.cache_root() / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"data")
        media.record(post_id, 0, rel, "image/jpeg", 4)
        media.complete(row["id"])
        assert media.pending() == []

    def test_fail_releases_for_retry(self, cache, tmp_path):
        post_id = _seed_post()
        media.enqueue(post_id, 0)
        row = media.pending()[0]
        media.claim(row["id"])
        media.fail(row["id"], "FloodWaitError: 42")
        assert len(media.pending()) == 1, "a failed fetch should be retried"

    def test_retry_budget_is_finite(self, cache, tmp_path):
        """Permanently-gone media must stop re-queueing on every open."""
        post_id = _seed_post()
        media.enqueue(post_id, 0)
        row = media.pending()[0]
        for _ in range(5):
            media.claim(row["id"])
            media.fail(row["id"], "MediaExpiredError")
        assert media.pending() == [], "after 5 attempts the row should be dropped"


    def test_abandoned_claim_is_offered_again(self, cache, tmp_path):
        """A worker killed mid-download must not strand the row forever."""
        post_id = _seed_post()
        media.enqueue(post_id, 0)
        row = media.pending()[0]
        media.claim(row["id"])
        db.get_connection().execute(
            "update media_queue set claimed_at = '2026-01-01T00:00:00+00:00' where id = ?",
            (row["id"],),
        )
        assert [r["id"] for r in media.pending()] == [row["id"]]

    def test_release_claims_frees_everything(self, cache, tmp_path):
        post_id = _seed_post()
        media.enqueue(post_id, 0)
        media.claim(media.pending()[0]["id"])
        assert media.pending() == []
        assert media.release_claims() == 1
        assert len(media.pending()) == 1


class TestIsDownloadable:
    """A queue row that can never be satisfied burns its whole retry budget on
    every page view, so the web tier checks this BEFORE enqueueing."""

    def test_photo_is_downloadable(self, cache):
        post_id = _seed_post()
        assert media.is_downloadable(db.get_post(post_id), 0) is True

    def test_link_preview_is_not(self, cache):
        _seed_post()   # creates channel 1
        conn = db.get_connection()
        conn.execute(
            "insert into posts(channel_id,msg_id,date,post_url,media)"
            " values(1,11,'2026-10-01T00:00:00+00:00','u',"
            "'[{\"type\":\"link_preview\",\"url\":\"http://x\"}]')")
        pid = conn.execute("select id from posts where msg_id=11").fetchone()["id"]
        assert media.is_downloadable(db.get_post(pid), 0) is False

    def test_index_past_the_end_is_not(self, cache):
        post_id = _seed_post()
        assert media.is_downloadable(db.get_post(post_id), 9) is False

    def test_empty_media_is_not(self, cache):
        _seed_post()   # creates channel 1
        conn = db.get_connection()
        conn.execute(
            "insert into posts(channel_id,msg_id,date,post_url,media)"
            " values(1,21,'2026-10-01T00:00:00+00:00','u','[]')")
        pid = conn.execute("select id from posts where msg_id=21").fetchone()["id"]
        assert media.is_downloadable(db.get_post(pid), 0) is False


class TestPaths:
    def test_handle_cannot_escape_the_cache_directory(self, cache):
        """A hostile handle must not write outside cache/."""
        rel = media.rel_path_for("../../etc/passwd", 1, 0, "image/jpeg")
        resolved = (media.cache_root() / rel).resolve()
        assert str(resolved).startswith(str(media.cache_root().resolve()))

    def test_extension_derived_from_mime(self):
        assert media.extension_for("image/jpeg") == ".jpg"
        assert media.extension_for("video/mp4") == ".mp4"
        assert media.extension_for(None) == ".bin"
        assert media.extension_for("image/jpeg; charset=x") == ".jpg"


class TestEviction:
    def test_evict_reclaims_expired_bytes(self, cache, tmp_path):
        post_id = _seed_post()
        rel = media.rel_path_for("testchan", 10, 0, "image/jpeg")
        path = media.cache_root() / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 500)
        media.record(post_id, 0, rel, "image/jpeg", 500)
        with db.transaction() as tx:
            tx.execute("update media_cache set fetched_at='2020-01-01T00:00:00+00:00'")

        reclaimed = media.evict()
        assert reclaimed >= 500
        assert not path.exists()

    def test_evict_respects_size_cap(self, cache, tmp_path, monkeypatch):
        post_id = _seed_post()
        monkeypatch.setattr(media, "MEDIA_MAX_BYTES", 100)
        for index in range(3):
            rel = media.rel_path_for("testchan", 10, index, "image/jpeg")
            path = media.cache_root() / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x" * 200)
            media.record(post_id, index, rel, "image/jpeg", 200)

        media.evict()
        remaining = db.get_connection().execute(
            "select count(*) c from media_cache"
        ).fetchone()["c"]
        assert remaining <= 1, "cap should keep the cache under the limit"


class TestCacheRoot:
    def test_default_root_is_inside_the_project(self):
        """Regression: `parent.parent.parent` resolved to a real cache directory,
        one level ABOVE the project. That directory exists and is writable, so
        nothing errored -- writes landed in the project while reads and eviction
        looked in a different tree, and a cached file could disappear while its
        index row survived. Every other test monkeypatches cache_root, so only
        an assertion against the real default catches this."""
        root = media.cache_root().resolve()
        project = (Path(media.__file__).resolve().parent.parent).resolve()
        assert root == (project / "cache"), f"cache root {root} is not {project / 'cache'}"


class TestSniffImageMime:
    """Media caching must identify the real format from the bytes.

    Telegram's `PhotoSize.type` is a SIZE label ('i'/'m'/'x'/'y'), not a
    format, and a `Photo` carries no mime at all. Reading either as a format
    caches images as `.bin` / application/octet-stream, which browsers refuse
    to render in an <img> tag -- the file downloads fine and simply never
    appears.
    """

    @pytest.mark.parametrize("magic,expected", [
        (b"\xff\xd8\xff\xe0JFIF", "image/jpeg"),
        (b"\xff\xd8\xff\xdb", "image/jpeg"),
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"GIF87a", "image/gif"),
        (b"GIF89a", "image/gif"),
        (b"RIFF\x00\x00\x00\x00WEBP", "image/webp"),
    ])
    def test_known_formats(self, magic, expected):
        from tgreader.ingest.fetch_media import _sniff_image_mime
        assert _sniff_image_mime(magic) == expected

    @pytest.mark.parametrize("data", [
        b"\x00\x00\x00\x18ftypmp42",   # mp4 video -> not an image
        b"ID3\x03",                     # mp3 audio
        b"OggS",
        b"",
    ])
    def test_non_images_return_none(self, data):
        from tgreader.ingest.fetch_media import _sniff_image_mime
        assert _sniff_image_mime(data) is None

    def test_photo_size_type_is_not_treated_as_a_format(self):
        """'i'/'m'/'x'/'y' are size labels. Asserting this pins the bug."""
        from tgreader.ingest.fetch_media import _photo_mime

        class Size:
            def __init__(self, t):
                self.type = t
                self.sizes = None

        class Photo:
            def __init__(self, sizes):
                self.sizes = sizes

        # All size labels -> no format claim (falls back to byte sniffing).
        assert _photo_mime(Photo([Size("i"), Size("m"), Size("x"), Size("y")])) is None
        # A genuine format name still works.
        assert _photo_mime(Photo([Size("x"), Size("png")])) == "image/png"
        assert _photo_mime(Photo([])) is None


class TestNoNetworkContract:
    def test_media_module_does_not_import_telethon(self):
        """The web tier imports this module; importing Telethon here would put
        session handling one refactor away from the request handler."""
        source = (Path(media.__file__)).read_text()
        assert "import telethon" not in source
        assert "TelegramClient" not in source

    def test_lookup_does_no_network_io(self, cache, tmp_path, monkeypatch):
        """Make socket use fatal, then exercise the read path."""
        import socket

        def boom(*a, **k):
            raise AssertionError("media.lookup attempted a network connection")

        monkeypatch.setattr(socket, "socket", boom)
        post_id = _seed_post()
        assert media.lookup(post_id, 0) is None
        media.enqueue(post_id, 0)
        assert len(media.pending()) == 1