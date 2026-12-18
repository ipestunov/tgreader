"""Ingest worker: catch-up semantics.

These lock in a bug that wrote real but unwanted data: `_last_seen_id` returned
0 for a channel with no cached posts, and `get_messages(min_id=0)` means "the
newest N messages" rather than "nothing newer than nothing". Catchup therefore
backfilled 200 posts going back to August for a channel that had no history,
and reported "600 new posts" when only 219 rows were genuinely new.

A fake client is used deliberately: the behaviour under test is which arguments
the worker passes to Telegram, so a stub that records its calls is the right
instrument, and it needs no network or session.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tgreader.db as db  # noqa: E402


class FakeMessage:
    def __init__(self, msg_id: int, text: str = "Новость"):
        self.id = msg_id
        self.message = text
        self.date = datetime(2026, 10, 22, 10, 0, tzinfo=timezone.utc)
        self.edit_date = None
        self.views = 100
        self.forwards = 1
        self.grouped_id = None
        self.reply_to_msg_id = None
        self.media = None
        self.photo = None
        self.document = None
        self.voice = None
        self.video_note = None
        self.sticker = None
        self.poll = None
        self.web_preview = None
        self.entities = None
        self.has_protected_content = False


class FakeEntity:
    def __init__(self, entity_id: int, handle: str, title: str = "Chan"):
        self.id = entity_id
        self.username = handle
        self.title = title
        self.participants_count = 1000
        self.about = None


class FakeClient:
    """Records the arguments catchup passes, so the test can assert on them."""

    def __init__(self, entities: dict[str, FakeEntity], messages: dict[int, list]):
        self.entities = entities
        self.messages = messages
        self.calls: list[dict] = []

    async def get_entity(self, handle):
        return self.entities[handle]

    async def get_messages(self, entity, limit=None, min_id=None, **kw):
        self.calls.append({"entity": getattr(entity, "username", None),
                           "limit": limit, "min_id": min_id})
        return self.messages.get(entity.id, [])


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    connection = db.connect(tmp_path / "w.db")
    db.apply_migrations(connection)
    monkeypatch.setattr(db, "get_connection", lambda: connection)
    yield connection
    connection.close()


def make_worker(client, handles):
    from tgreader.ingest.worker import IngestWorker

    worker = IngestWorker(client)
    worker.handles = handles
    for handle in handles:
        entity = client.entities[handle]
        worker.entities[entity.id] = (handle, None)
    return worker


class TestLastSeenId:
    def test_returns_none_when_channel_has_no_posts(self, conn):
        cid = db.upsert_channel("empty", "Empty")
        entity = FakeEntity(999, "empty")
        worker = make_worker(FakeClient({"empty": entity}, {}), ["empty"])
        assert worker._last_seen_id(entity, "empty") is None, (
            "must be None, not 0 -- min_id=0 means 'newest N', which backfills history"
        )

    def test_returns_max_msg_id(self, conn):
        cid = db.upsert_channel("x", "X")
        from tgreader.search import stem_text

        for msg_id in (10, 25, 17):
            db.upsert_post(cid, {
                "msg_id": msg_id, "date": "2026-10-22T10:00:00+00:00",
                "edit_date": None, "text": "t", "html": None, "entities": [],
                "media": [], "media_count": 0, "links": [], "views": 1,
                "forwards": 0, "grouped_id": None, "reply_to_msg_id": None,
                "photo": None, "post_url": "u", "fingerprint": f"f{msg_id}",
                "stem_text": stem_text("t"),
            })
        entity = FakeEntity(999, "x")
        worker = make_worker(FakeClient({"x": entity}, {}), ["x"])
        assert worker._last_seen_id(entity, "x") == 25


class TestCatchup:
    @pytest.mark.asyncio
    async def test_channel_without_history_is_not_fetched(self, conn):
        """The regression: this fetched 200 posts back to August."""
        entity = FakeEntity(999, "quiet")
        client = FakeClient({"quiet": entity}, {999: [FakeMessage(1)]})
        db.upsert_channel("quiet", "Quiet")
        worker = make_worker(client, ["quiet"])

        written = await worker.catchup_once()
        assert written == 0
        assert client.calls == [], "catchup must not call Telegram for a channel with no history"

    @pytest.mark.asyncio
    async def test_catchup_uses_max_msg_id_as_min_id(self, conn):
        cid = db.upsert_channel("x", "X")
        from tgreader.search import stem_text

        db.upsert_post(cid, {
            "msg_id": 50, "date": "2026-10-22T09:00:00+00:00", "edit_date": None,
            "text": "old", "html": None, "entities": [], "media": [],
            "media_count": 0, "links": [], "views": 1, "forwards": 0,
            "grouped_id": None, "reply_to_msg_id": None, "photo": None,
            "post_url": "u", "fingerprint": "f", "stem_text": stem_text("old"),
        })
        entity = FakeEntity(999, "x")
        client = FakeClient({"x": entity}, {999: [FakeMessage(51), FakeMessage(52)]})
        worker = make_worker(client, ["x"])

        written = await worker.catchup_once()
        assert client.calls and client.calls[0]["min_id"] == 50
        assert written == 2

    @pytest.mark.asyncio
    async def test_written_count_is_new_rows_not_fetched_rows(self, conn):
        """Re-reporting already-stored posts as 'new' is the misleading counter."""
        cid = db.upsert_channel("x", "X")
        from tgreader.search import stem_text

        db.upsert_post(cid, {
            "msg_id": 50, "date": "2026-10-22T09:00:00+00:00", "edit_date": None,
            "text": "old", "html": None, "entities": [], "media": [],
            "media_count": 0, "links": [], "views": 1, "forwards": 0,
            "grouped_id": None, "reply_to_msg_id": None, "photo": None,
            "post_url": "u", "fingerprint": "f", "stem_text": stem_text("old"),
        })
        entity = FakeEntity(999, "x")
        # Telegram echoes back the post we already have, plus one genuinely new.
        client = FakeClient({"x": entity}, {999: [FakeMessage(50), FakeMessage(51)]})
        worker = make_worker(client, ["x"])

        assert await worker.catchup_once() == 1, "already-stored rows must not count as new"

    @pytest.mark.asyncio
    async def test_catchup_is_idempotent(self, conn):
        cid = db.upsert_channel("x", "X")
        from tgreader.search import stem_text

        db.upsert_post(cid, {
            "msg_id": 5, "date": "2026-10-22T09:00:00+00:00", "edit_date": None,
            "text": "seed", "html": None, "entities": [], "media": [],
            "media_count": 0, "links": [], "views": 1, "forwards": 0,
            "grouped_id": None, "reply_to_msg_id": None, "photo": None,
            "post_url": "u", "fingerprint": "f", "stem_text": stem_text("seed"),
        })
        entity = FakeEntity(999, "x")
        client = FakeClient({"x": entity}, {999: [FakeMessage(6), FakeMessage(7)]})

        first = make_worker(client, ["x"])
        assert await first.catchup_once() == 2
        before = db.count_posts()

        second = make_worker(client, ["x"])
        assert await second.catchup_once() == 0, "a second pass must add nothing"
        assert db.count_posts() == before


class TestRetentionPrune:
    def test_deletes_only_out_of_window_posts(self, conn):
        cid = db.upsert_channel("x", "X")
        from tgreader.search import stem_text

        from datetime import datetime, timedelta, timezone

        # The in-window post is dated relative to now: a fixed date (it was
        # 2026-10-22) silently aged out of the 35-day window and broke the test.
        recent = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        for msg_id, date in ((1, "2020-01-01T00:00:00+00:00"),
                             (2, recent)):
            db.upsert_post(cid, {
                "msg_id": msg_id, "date": date, "edit_date": None, "text": "t",
                "html": None, "entities": [], "media": [], "media_count": 0,
                "links": [], "views": 1, "forwards": 0, "grouped_id": None,
                "reply_to_msg_id": None, "photo": None, "post_url": "u",
                "fingerprint": f"f{msg_id}", "stem_text": stem_text("t"),
            })
        assert db.delete_posts_older_than(35) == 1
        assert db.count_posts() == 1
        assert db.recent_posts(limit=5)[0]["msg_id"] == 2

class TestHealthRollupSchedule:
    """The Health page is only as fresh as the last rollup; the worker owns it."""

    @pytest.mark.asyncio
    async def test_rollup_runs_once_per_interval(self, monkeypatch):
        from tgreader import media
        from tgreader import stats as health
        from tgreader.ingest import backfill_entities, fetch_media, worker as worker_mod

        async def none(*_a, **_k):
            return 0

        async def no_channels(*_a, **_k):
            return []

        monkeypatch.setattr(fetch_media, "drain_pending_channels", no_channels)
        monkeypatch.setattr(fetch_media, "drain_media_queue", none)
        monkeypatch.setattr(fetch_media, "refresh_avatars", none)
        monkeypatch.setattr(backfill_entities, "backfill_entity_urls", none)
        monkeypatch.setattr(media, "evict", lambda *a, **k: 0)
        calls = []
        monkeypatch.setattr(health, "rollup", lambda: calls.append(1) or [])

        clock = [1000.0]
        monkeypatch.setattr(worker_mod.time, "monotonic", lambda: clock[0])

        w = worker_mod.IngestWorker.__new__(worker_mod.IngestWorker)
        w.client = None
        w.stats = {"errors": 0}
        w._last_rollup = float("-inf")
        w._subscribing = False
        w._deep_backfilling = False
        w._pending_task = None
        # No database fixture here: keep the deep-backfill queue out of it.
        w.run_backfill_requests = none

        await w.maintenance_once()          # first cycle after start: runs
        clock[0] += 600
        await w.maintenance_once()          # 10 minutes later: skipped
        clock[0] += worker_mod.ROLLUP_INTERVAL_S
        await w.maintenance_once()          # an hour on: runs again
        assert len(calls) == 2


class TestPendingChannels:
    """Channels queued from the Add page: picked up fast, with visible progress."""

    def _queue(self, conn, handle="example_channel"):
        conn.execute("insert into pending_channels (handle, added_at, status)"
                     " values (?, '2026-10-23T08:47:16+00:00', 'queued')", (handle,))

    def _status(self, conn, handle="example_channel"):
        row = conn.execute("select status, note from pending_channels where handle = ?",
                           (handle,)).fetchone()
        return row["status"], row["note"]

    def _worker(self, monkeypatch, backfill):
        class Client(FakeClient):
            def add_event_handler(self, *a, **k):
                pass

        client = Client({"example_channel": FakeEntity(1001, "example_channel", "Example")}, {})
        w = make_worker(client, [])
        monkeypatch.setattr(w, "backfill", backfill)
        return w

    @pytest.mark.asyncio
    async def test_queued_to_backfilling_to_subscribed(self, conn, monkeypatch):
        self._queue(conn)
        seen = {}

        async def backfill(handle, days=30):
            seen["during"] = self._status(conn)[0]
            return 42

        w = self._worker(monkeypatch, backfill)
        assert await w.subscribe_pending() == 1
        assert seen["during"] == "backfilling"
        status, note = self._status(conn)
        assert status == "subscribed" and note.startswith("42 posts")
        assert db.get_channel("example_channel") is not None

    @pytest.mark.asyncio
    async def test_backfill_failure_is_recorded_not_stranded(self, conn, monkeypatch):
        self._queue(conn)

        async def backfill(handle, days=30):
            raise RuntimeError("FloodWait 30s")

        w = self._worker(monkeypatch, backfill)
        await w.subscribe_pending()
        status, note = self._status(conn)
        assert status == "failed" and "FloodWait" in note

    @pytest.mark.asyncio
    async def test_poller_starts_one_background_pass(self, conn, monkeypatch):
        import asyncio

        self._queue(conn)
        release = asyncio.Event()
        calls = []

        async def backfill(handle, days=30):
            calls.append(handle)
            await release.wait()
            return 1

        w = self._worker(monkeypatch, backfill)
        w._start_pending_if_queued()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        w._start_pending_if_queued()      # a second tick mid-backfill: no new pass
        release.set()
        await w._pending_task
        assert calls == ["example_channel"]

    def test_nothing_queued_starts_nothing(self, conn, monkeypatch):
        async def backfill(handle, days=30):
            raise AssertionError("must not run")

        w = self._worker(monkeypatch, backfill)
        w._start_pending_if_queued()
        assert w._pending_task is None

    def test_restart_requeues_interrupted_backfill(self, conn):
        self._queue(conn)
        conn.execute("update pending_channels set status = 'backfilling'")
        assert db.requeue_interrupted_channels() == 1
        assert self._status(conn)[0] == "queued"


class TestForgetRemoved:
    def _worker(self):
        class Client(FakeClient):
            def __init__(self, *a):
                super().__init__(*a)
                self.handlers = []

            def add_event_handler(self, cb, ev):
                self.handlers.append(cb)

        client = Client({"example_channel": FakeEntity(1001, "example_channel"),
                         "other_channel": FakeEntity(1002, "other_channel")}, {})
        from tgreader.ingest.worker import IngestWorker
        return IngestWorker(client), client

    def test_removed_channel_is_dropped_and_its_events_ignored(self, conn):
        db.upsert_channel("example_channel", "Example")
        db.upsert_channel("other_channel", "Other")
        w, client = self._worker()
        for h in ("example_channel", "other_channel"):
            w._track(client.entities[h], h)
        db.remove_channel("example_channel")
        assert w.forget_removed() == ["example_channel"]
        assert w.handles == ["other_channel"]
        assert 1001 not in w.entities and 1002 in w.entities   # _persist ignores 1001

    def test_readding_does_not_register_handlers_twice(self, conn):
        w, client = self._worker()
        entity = client.entities["example_channel"]
        w._track(entity, "example_channel")
        w._track(entity, "example_channel")
        assert len(client.handlers) == 2 and w.handles == ["example_channel"]


class TestHandleCase:
    """A channel queued as "Example_Channel" while stored as "example_channel" was treated as
    removed by the worker: live events ignored, backfill rerun on every start."""

    def _worker(self, monkeypatch):
        class Client(FakeClient):
            def add_event_handler(self, *a, **k):
                pass

            async def get_entity(self, handle):
                return self.entities[handle.lower()]

        client = Client({"example_channel": FakeEntity(1001, "example_channel", "Example")}, {})
        w = make_worker(client, [])

        async def backfill(handle, days=30):
            return 108
        monkeypatch.setattr(w, "backfill", backfill)
        return w

    @pytest.mark.asyncio
    async def test_legacy_mixed_case_row_is_followed_and_finished(self, conn, monkeypatch):
        conn.execute("insert into pending_channels (handle, added_at, status)"
                     " values ('Example_Channel', '2026-10-25T07:34:56+00:00', 'queued')")
        w = self._worker(monkeypatch)
        assert await w.subscribe_pending() == 1
        assert w.handles == ["example_channel"] and w.entities[1001][0] == "example_channel"
        status = conn.execute("select status, note from pending_channels").fetchone()
        assert status["status"] == "subscribed" and status["note"].startswith("108 posts")
        assert w.forget_removed() == []                       # still followed
        assert 1001 in w.entities
        assert db.requeue_interrupted_channels() == 0         # nothing left to rerun

    def test_track_lowercases(self, conn, monkeypatch):
        w = self._worker(monkeypatch)
        db.upsert_channel("example_channel", "Example")
        w._track(FakeEntity(1001, "example_channel"), "@Example_Channel")
        assert w.handles == ["example_channel"] and w.forget_removed() == []

    def test_migration_repairs_and_dedupes(self, conn):
        from pathlib import Path
        sql = (Path(__file__).resolve().parent.parent / "migrations"
               / "005_lowercase_pending_handles.sql").read_text()
        conn.executescript(
            "insert into pending_channels (handle, added_at, status) values"
            " ('Example_Channel', '2026-10-25T07:34:56+00:00', 'backfilling'),"
            " ('Other_Channel', '2026-10-25T07:00:00+00:00', 'failed'),"
            " ('other_channel', '2026-10-25T08:00:00+00:00', 'subscribed');")
        conn.executescript(sql)
        conn.executescript(sql)                                # re-runnable
        rows = conn.execute("select handle, status from pending_channels order by handle").fetchall()
        assert [tuple(r) for r in rows] == [("example_channel", "backfilling"),
                                            ("other_channel", "subscribed")]


class TestDeepBackfill:
    """Manual backfill past the 30-day window, queued from the channel card."""

    def _client(self, ago_days: list[int]):
        from datetime import timedelta

        now = datetime.now(timezone.utc)
        msgs = []
        for i, ago in enumerate(ago_days):
            m = FakeMessage(99 - i)
            m.date = now - timedelta(days=ago)
            msgs.append(m)

        class Client(FakeClient):
            async def iter_messages(self, entity, limit=None, offset_id=0, **kw):
                self.calls.append({"limit": limit, "offset_id": offset_id})
                for m in msgs[:limit]:
                    if not offset_id or m.id < offset_id:
                        yield m

        return Client({"deep": FakeEntity(2002, "deep")}, {})

    def _seed(self):
        cid = db.upsert_channel("deep", "Deep")
        db.upsert_post(cid, {
            "msg_id": 100, "date": db.utcnow(), "edit_date": None, "text": "t",
            "html": None, "entities": [], "media": [], "media_count": 0,
            "links": [], "views": 1, "forwards": 0, "grouped_id": None,
            "reply_to_msg_id": None, "photo": None, "post_url": "u",
            "fingerprint": "f100", "stem_text": "t",
        })
        return cid

    @pytest.mark.asyncio
    async def test_walks_below_oldest_and_stops_at_cutoff(self, conn):
        cid = self._seed()
        client = self._client([35, 50, 59, 61, 90])
        w = make_worker(client, ["deep"])
        count, capped = await w.deep_backfill("deep", 60)
        assert client.calls[0]["offset_id"] == 100, "must start below the oldest cached post"
        assert (count, capped) == (3, False)
        assert db.count_posts(cid) == 4

    @pytest.mark.asyncio
    async def test_request_is_run_and_marked_done(self, conn):
        self._seed()
        w = make_worker(self._client([40, 45]), ["deep"])
        assert db.queue_backfill("deep", 90)
        assert not db.queue_backfill("deep", 120), "one active request per channel"
        assert await w.run_backfill_requests() == 1
        row = db.get_backfill_request("deep")
        assert row["status"] == "done" and row["note"].startswith("2 older posts")
        assert db.queue_backfill("deep", 120), "a finished request can be replaced"

    @pytest.mark.asyncio
    async def test_failure_is_recorded(self, conn):
        db.queue_backfill("missing", 90)
        w = make_worker(self._client([]), [])
        await w.run_backfill_requests()
        assert db.get_backfill_request("missing")["status"] == "failed"

    def test_interrupted_run_is_requeued(self, conn):
        db.queue_backfill("deep", 90)
        db.set_backfill_status("deep", "running")
        assert db.requeue_interrupted_backfills() == 1
        assert db.get_backfill_request("deep")["status"] == "queued"
