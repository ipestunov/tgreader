"""Shared pytest fixtures.

The `client`/`auth` pair was defined inside test_web.py, which made it
unavailable to any other test module -- so a new test file could not exercise
the web app without copy-pasting the fixture (and its subtle
check_same_thread=False, which is load-bearing: TestClient runs the app on a
threadpool and shares this one connection deliberately).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tgreader.db as db  # noqa: E402

WEB_USER = "tester"
WEB_PASSWORD = "s3cret"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """A TestClient bound to a temporary, migrated database.

    `check_same_thread=False` is required, not lazy: TestClient dispatches the
    app onto a threadpool, so this single connection is shared across threads on
    purpose. That is exactly the situation db.connect's guard is designed to
    catch, so the flag is explicit here.
    """
    conn = db.connect(tmp_path / "web.db", check_same_thread=False)
    db.apply_migrations(conn)
    monkeypatch.setattr(db, "get_connection", lambda: conn)

    monkeypatch.setenv("READER_WEB_USER", WEB_USER)
    monkeypatch.setenv("READER_WEB_PASSWORD", WEB_PASSWORD)
    # The digest scheduler must never fire inside a web test: with it on, a
    # test that runs after 16:00 UTC would make a real model call. The routes
    # under test call the generation explicitly.
    monkeypatch.setenv("DIGEST_ENABLED", "0")

    from fastapi.testclient import TestClient

    from tgreader.web import app as webapp

    with TestClient(webapp.app) as test_client:
        test_client.conn = conn
        yield test_client
    conn.close()


@pytest.fixture()
def auth():
    import base64

    token = base64.b64encode(f"{WEB_USER}:{WEB_PASSWORD}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


@pytest.fixture()
def seed(client):
    """One channel with a couple of posts, for pages that need content."""
    def _seed():
        cid = db.upsert_channel("example_channel", "Example Channel")
        db.upsert_post(cid, {
            "msg_id": 1, "date": "2026-10-20T10:00:00+00:00", "edit_date": None,
            "text": "first post", "html": None, "entities": [], "media": [],
            "media_count": 0, "links": [], "views": 10, "forwards": 0,
            "grouped_id": None, "reply_to_msg_id": None, "photo": None,
            "post_url": "https://t.me/example_channel/1", "fingerprint": "fp1",
            "stem_text": "first post",
        })
        db.upsert_post(cid, {
            "msg_id": 2, "date": "2026-10-21T10:00:00+00:00", "edit_date": None,
            "text": "second post", "html": None, "entities": [], "media": [],
            "media_count": 0, "links": [], "views": 20, "forwards": 0,
            "grouped_id": None, "reply_to_msg_id": None, "photo": None,
            "post_url": "https://t.me/example_channel/2", "fingerprint": "fp2",
            "stem_text": "second post",
        })
        return cid

    return _seed