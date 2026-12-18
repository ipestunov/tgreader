"""Web UI: routes, auth, JSON API, and HTML escaping.

Uses FastAPI's TestClient against a temporary database. The escaping test
matters because post text is untrusted input pulled from Telegram.
"""

from __future__ import annotations

import base64
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tgreader.db as db  # noqa: E402

USER = "tester"
PASSWORD = "s3cret"


def seed(conn, n=6, text="Санкции против России обсуждают"):
    cid = db.upsert_channel("example_channel", "Example Channel")
    from tgreader.search import stem_text

    for i in range(1, n + 1):
        db.upsert_post(cid, {
            "msg_id": i,
            "date": f"2026-10-{10 + i:02d}T10:00:00+00:00",
            "edit_date": None, "text": f"{text} {i}", "html": None,
            "entities": [], "media": [], "media_count": 0, "links": [],
            "views": 100 + i, "forwards": i, "grouped_id": None,
            "reply_to_msg_id": None, "photo": None,
            "post_url": f"https://t.me/example_channel/{i}",
            "fingerprint": f"fp{i}", "stem_text": stem_text(f"{text} {i}"),
        })
    return cid


class TestAuth:
    def test_unauthenticated_is_rejected(self, client):
        assert client.get("/").status_code == 401

    def test_www_authenticate_header_present(self, client):
        assert "Basic" in client.get("/").headers.get("www-authenticate", "")

    def test_bad_password_rejected(self, client):
        token = base64.b64encode(f"{USER}:wrong".encode()).decode()
        assert client.get("/", headers={"Authorization": f"Basic {token}"}).status_code == 401

    def test_correct_credentials_allowed(self, client, auth):
        assert client.get("/", headers=auth).status_code == 200

    def test_malformed_header_rejected(self, client):
        assert client.get("/", headers={"Authorization": "Basic !!!notbase64"}).status_code == 401

    def test_login_sets_cookie_that_replaces_basic(self, client, auth):
        res = client.get("/", headers=auth)
        assert "tgreader_auth=" in res.headers.get("set-cookie", "")
        # Phones drop Basic credentials; the cookie alone must be enough.
        assert client.get("/").status_code == 200

    def test_forged_cookie_rejected(self, client):
        client.cookies.set("tgreader_auth", "0" * 64)
        assert client.get("/").status_code == 401


class TestPages:
    def test_feed_renders(self, client, auth):
        seed(client.conn)
        body = client.get("/", headers=auth).text
        assert "Example Channel" in body
        # The 3-column shell, not the old 2-column one. Asserting the layout
        # rather than a CSS class name: `card` became `row` when the feed
        # moved into its own column, and a class-name assertion would have
        # failed for a reason unrelated to what this test protects.
        assert 'class="shell"' in body
        assert "col-nav" in body and "col-feed" in body and "col-reader" in body
        assert "row" in body

    def test_feed_marks_only_unread_rows(self, client, auth):
        # The unread dot is styled from `.row.is-unread`, so a read post must
        # render without that class or it shows as unread.
        seed(client.conn)
        first = client.conn.execute("select id from posts order by id limit 1").fetchone()["id"]
        db.mark_read(first)
        body = client.get("/", headers=auth).text
        assert f'<article class="row " data-post-id="{first}"' in body
        assert body.count('class="row is-unread"') == 5

    def test_feed_unread_filter(self, client, auth):
        seed(client.conn)
        assert client.get("/?unread=1", headers=auth).status_code == 200

    def test_health_renders(self, client, auth):
        assert client.get("/health", headers=auth).status_code == 200

    def test_manage_renders(self, client, auth):
        assert client.get("/manage", headers=auth).status_code == 200

    def test_channel_card_renders(self, client, auth):
        seed(client.conn)
        body = client.get("/manage/channel/example_channel", headers=auth).text
        assert "Suggest classification" in body

    def test_channel_card_has_nav_channels(self, client, auth):
        # The route passed `sidebar_channels`, which base.html never reads, so
        # loading a channel card directly rendered an empty channel list.
        seed(client.conn)
        body = client.get("/manage/channel/example_channel", headers=auth).text
        assert 'class="nav-item nav-channel' in body

    def test_unknown_channel_404(self, client, auth):
        assert client.get("/manage/channel/nope", headers=auth).status_code == 404

    def test_search_route(self, client, auth):
        seed(client.conn)
        body = client.get("/?q=санкции", headers=auth).text
        assert "Example Channel" in body


class TestReadMode:
    def test_read_redirects_to_oldest_unread(self, client, auth):
        seed(client.conn)
        res = client.get("/read", headers=auth, follow_redirects=False)
        assert res.status_code == 303
        assert "/read/" in res.headers["location"]

    def test_read_post_renders(self, client, auth):
        seed(client.conn)
        pid = db.recent_posts(limit=1)[0]["id"]
        assert client.get(f"/read/{pid}", headers=auth).status_code == 200

    def test_read_marks_post_read(self, client, auth):
        seed(client.conn)
        pid = db.recent_posts(limit=1)[0]["id"]
        assert db.unread_count() == 6
        client.get(f"/read/{pid}?auto=1", headers=auth)
        assert db.unread_count() == 5

    def test_missing_post_404(self, client, auth):
        assert client.get("/read/999999", headers=auth).status_code == 404

    def test_empty_state_when_all_read(self, client, auth):
        seed(client.conn)
        client.post("/api/read-all", json={}, headers=auth)
        body = client.get("/read", headers=auth).text
        assert "caught up" in body.lower()


class TestApi:
    def test_mark_read_toggles(self, client, auth):
        seed(client.conn)
        pid = db.recent_posts(limit=1)[0]["id"]
        out = client.post("/api/read", json={"post_id": pid, "read": True}, headers=auth)
        assert out.json()["unread"] == 5
        client.post("/api/read", json={"post_id": pid, "read": False}, headers=auth)
        assert db.unread_count() == 6

    def test_mark_read_requires_post_id(self, client, auth):
        assert client.post("/api/read", json={}, headers=auth).status_code == 400

    def test_read_all_marks_everything(self, client, auth):
        seed(client.conn)
        out = client.post("/api/read-all", json={}, headers=auth)
        assert out.json()["ok"] is True
        assert db.unread_count() == 0

    def test_favorite_channel(self, client, auth):
        seed(client.conn)
        out = client.post("/api/favorite", json={"handle": "example_channel", "favorite": True},
                          headers=auth)
        assert out.json()["favorite"] is True
        assert db.get_channel("example_channel")["starred"] == 1        # the column keeps its name

    def test_favorite_requires_handle(self, client, auth):
        assert client.post("/api/favorite", json={}, headers=auth).status_code == 400

    def test_star_requires_a_post(self, client, auth):
        assert client.post("/api/star", json={}, headers=auth).status_code == 400
        # The old channel-level call is refused rather than starring something else.
        assert client.post("/api/star", json={"handle": "example_channel"}, headers=auth).status_code == 400
        assert client.post("/api/star", json={"post_id": 999}, headers=auth).status_code == 404

    def test_status_endpoint(self, client, auth):
        seed(client.conn)
        body = client.get("/api/status", headers=auth).json()
        assert body["posts"] == 6 and body["channels"] == 1

    def test_posts_endpoint_returns_json(self, client, auth):
        seed(client.conn)
        body = client.get("/api/posts?limit=3", headers=auth).json()
        assert len(body["posts"]) == 3
        assert "handle" in body["posts"][0]


class TestClassificationFlow:
    def test_suggest_then_apply_creates_tag(self, client, auth):
        cid = seed(client.conn, n=20, text="Санкции против России усиливают давление")
        assert db.list_tags() == []

        out = client.post("/api/suggest", json={"handle": "example_channel"}, headers=auth).json()
        assert out["count"] > 0, "a topical channel must produce suggestions"
        # Nothing applied yet: suggestions alone must not write taxonomy.
        assert db.list_tags() == []

        pending = db.pending_suggestions("example_channel")
        tag_suggestion = next(s for s in pending if s["kind"] == "tag")
        res = client.post(
            "/api/suggest/resolve",
            json={"id": tag_suggestion["id"], "apply": True},
            headers=auth,
        )
        assert res.json()["applied"] is True
        assert db.list_tags(), "applying must create the tag"
        assert tag_suggestion["value"] in [t["slug"] for t in db.channel_tags("example_channel")]

    def test_dismiss_does_not_create_tag(self, client, auth):
        seed(client.conn, n=20, text="Санкции против России усиливают давление")
        client.post("/api/suggest", json={"handle": "example_channel"}, headers=auth)
        suggestion = db.pending_suggestions("example_channel")[0]
        client.post("/api/suggest/resolve", json={"id": suggestion["id"], "apply": False}, headers=auth)
        assert db.list_tags() == []

    def test_dismissed_suggestion_never_returns(self, client, auth):
        """A dismissed suggestion must not reappear on the next run."""
        seed(client.conn, n=20, text="Санкции против России усиливают давление")
        client.post("/api/suggest", json={"handle": "example_channel"}, headers=auth)
        first = db.pending_suggestions("example_channel")[0]
        client.post("/api/suggest/resolve", json={"id": first["id"], "apply": False}, headers=auth)

        client.post("/api/suggest", json={"handle": "example_channel"}, headers=auth)
        pending = {(s["kind"], s["value"]) for s in db.pending_suggestions("example_channel")}
        assert (first["kind"], first["value"]) not in pending

    def test_suggest_unknown_channel_404(self, client, auth):
        assert client.post("/api/suggest", json={"handle": "nope"}, headers=auth).status_code == 404

    def test_folders_api(self, client, auth):
        seed(client.conn)
        db.create_folder("news", "News")
        client.post("/api/folders", json={"handle": "example_channel", "folders": ["news"]}, headers=auth)
        assert db.channel_folders("example_channel") == ["news"]

    def test_tags_api_creates_and_removes(self, client, auth):
        seed(client.conn)
        client.post("/api/tags", json={"handle": "example_channel", "tag": "war"}, headers=auth)
        assert "war" in [t["slug"] for t in db.channel_tags("example_channel")]
        client.post("/api/tags", json={"handle": "example_channel", "tag": "war", "remove": True}, headers=auth)
        assert "war" not in [t["slug"] for t in db.channel_tags("example_channel")]


class TestSafety:
    def test_post_text_is_html_escaped(self, client, auth):
        """Post text comes from Telegram and is untrusted."""
        cid = db.upsert_channel("evil", "Evil")
        from tgreader.search import stem_text

        payload = "<script>alert('xss')</script>"
        db.upsert_post(cid, {
            "msg_id": 1, "date": "2026-10-15T10:00:00+00:00", "edit_date": None,
            "text": payload, "html": None, "entities": [], "media": [],
            "media_count": 0, "links": [], "views": 1, "forwards": 0,
            "grouped_id": None, "reply_to_msg_id": None, "photo": None,
            "post_url": "https://t.me/evil/1", "fingerprint": "fp",
            "stem_text": stem_text(payload),
        })
        body = client.get("/", headers=auth).text
        assert "<script>alert" not in body
        assert "&lt;script&gt;" in body

class TestSystemScreens:
    """Channels / Add channel / Health / Diagnostics share one full-width layout.

    They used to render two ways: /manage drew its tab strip in column 2, while
    the others included the tabs outside any Jinja block (silently dropped) and
    /add and /diagnostics put content in the reader column.
    """

    SCREENS = {"/manage": "Channels", "/add": "Add channel",
               "/health": "Health", "/diagnostics": "Diagnostics"}

    @pytest.mark.parametrize("path", list(SCREENS))
    def test_uses_system_layout(self, client, auth, path):
        body = client.get(path, headers=auth).text
        assert 'class="shell is-system"' in body

    @pytest.mark.parametrize("path", list(SCREENS))
    def test_tabs_render_with_active_tab(self, client, auth, path):
        body = client.get(path, headers=auth).text
        assert '<nav class="tabs">' in body
        label = self.SCREENS[path]
        assert f'<a class="tab is-active" href="{path}" data-nav>{label}</a>' in body
        assert body.count('class="tab is-active"') == 1

    @pytest.mark.parametrize("path", list(SCREENS))
    def test_reader_column_is_empty(self, client, auth, path):
        body = client.get(path, headers=auth).text
        reader = body.split('id="reader-col">', 1)[1].split("</section>", 1)[0]
        assert reader.strip() == ""

    @pytest.mark.parametrize("path", list(SCREENS))
    def test_nav_is_complete(self, client, auth, path):
        # app.js swaps the nav from the fetched page, so every screen must
        # render the same sidebar -- /health used to omit tags.
        seed(client.conn)
        db.create_tag("t1", "Tag one")
        body = client.get(path, headers=auth).text
        assert "Tag one" in body
        assert "@example_channel" in body

    def test_feed_keeps_three_columns(self, client, auth):
        body = client.get("/", headers=auth).text
        assert 'class="shell"' in body
        assert "is-system" not in body


class TestReaderMedia:
    MEDIA = ('[{"type": "photo", "file_ref": "1", "dc_id": 2},'
             ' {"type": "video", "file_ref": "2", "dc_id": 2, "mime": "video/mp4",'
             '  "size": 66835887, "duration": 760.0}]')

    def _post_with_media(self, client):
        seed(client.conn)
        post_id = client.conn.execute("select id from posts order by id limit 1").fetchone()["id"]
        client.conn.execute("update posts set media = ? where id = ?", (self.MEDIA, post_id))
        return post_id

    def test_photo_waits_for_the_cache(self, client, auth):
        post_id = self._post_with_media(client)
        body = client.get(f"/read/{post_id}/fragment", headers=auth).text
        assert f'<img alt="" data-src="/media/{post_id}/0">' in body
        assert f'src="/media/{post_id}/0"' not in body.replace("data-src", "")

    def test_video_is_click_to_load(self, client, auth):
        post_id = self._post_with_media(client)
        body = client.get(f"/read/{post_id}/fragment", headers=auth).text
        assert "data-on-click" in body
        assert "Load video · 12:40 · 64 MB" in body
        assert "<video controls" in body and f'data-src="/media/{post_id}/1"' in body
        # Rendering the post must not queue the video.
        queued = client.conn.execute("select count(*) from media_queue").fetchone()[0]
        assert queued == 0

    def test_head_on_a_miss_enqueues(self, client, auth):
        post_id = self._post_with_media(client)
        res = client.head(f"/media/{post_id}/0", headers=auth)
        assert res.status_code == 404
        rows = client.conn.execute("select post_id, media_index from media_queue").fetchall()
        assert [tuple(r) for r in rows] == [(post_id, 0)]


class TestFolderManagement:
    def test_create_folder_appears_in_sidebar_with_slug(self, client, auth):
        res = client.post("/api/folders/create", json={"name": "Независимые СМИ", "icon": "📰"},
                          headers=auth)
        assert res.status_code == 200
        slug = res.json()["slug"]
        body = client.get("/", headers=auth).text
        assert f'href="/?folder={slug}"' in body and "📰 Независимые СМИ" in body

    def test_create_from_channel_page_assigns_channel(self, client, auth):
        seed(client.conn)
        res = client.post("/api/folders/create",
                          json={"name": "Investigations", "handle": "example_channel"}, headers=auth)
        assert res.json()["slug"] == "investigations"
        assert db.channel_folders("example_channel") == ["investigations"]

    def test_blank_name_rejected(self, client, auth):
        assert client.post("/api/folders/create", json={"name": "  "}, headers=auth).status_code == 400

    def test_delete_folder_keeps_channel(self, client, auth):
        seed(client.conn)
        client.post("/api/folders/create", json={"name": "Tech", "handle": "example_channel"}, headers=auth)
        assert client.post("/api/folders/delete", json={"slug": "tech"}, headers=auth).status_code == 200
        assert db.get_folder("tech") is None
        assert db.get_channel("example_channel") is not None

    def test_sidebar_offers_folder_creation_when_empty(self, client, auth):
        body = client.get("/", headers=auth).text
        assert "Create a folder…" in body

    def test_tag_create_and_delete(self, client, auth):
        assert client.post("/api/tags/create", json={"name": "Human rights"}, headers=auth).json()["slug"] == "human-rights"
        assert client.post("/api/tags/delete", json={"slug": "human-rights"}, headers=auth).status_code == 200
        assert not [t for t in db.list_tags() if t["slug"] == "human-rights"]


class TestSuggestEndpoint:
    def test_model_failure_is_a_502_not_a_silent_fallback(self, client, auth, monkeypatch):
        from tgreader import classify
        from tgreader.llm import LLMError

        seed(client.conn)

        def fail(handle):
            raise LLMError("HTTP 401: api_key_expired")

        monkeypatch.setattr(classify, "run_for_channel", fail)
        res = client.post("/api/suggest", json={"handle": "example_channel"}, headers=auth)
        assert res.status_code == 502
        assert "api_key_expired" in res.json()["detail"]


class TestAddChannelProgress:
    def test_page_live_refreshes_only_while_in_progress(self, client, auth):
        assert "data-live-refresh" not in client.get("/add", headers=auth).text
        client.post("/api/channels", json={"handle": "@example_channel"}, headers=auth)
        assert 'data-live-refresh="4000"' in client.get("/add", headers=auth).text
        client.conn.execute("update pending_channels set status = 'subscribed'")
        assert "data-live-refresh" not in client.get("/add", headers=auth).text


class TestRemoveChannel:
    """Removing a channel from its Settings card drops its rows and cache."""

    def _setup(self, client, seed, tmp_path, monkeypatch):
        from tgreader import media

        root = tmp_path / "cache"
        monkeypatch.setattr(media, "cache_root", lambda: root)
        (root / "media" / "example_channel").mkdir(parents=True)
        (root / "avatars").mkdir(parents=True)
        cid = seed()
        other = db.upsert_channel("other_channel", "Other")
        post_id = client.conn.execute(
            "select id from posts where channel_id = ? and msg_id = 1", (cid,)).fetchone()[0]
        (root / "media/example_channel/1_0.jpg").write_bytes(b"x" * 2048)
        (root / "media/example_channel/orphan.jpg").write_bytes(b"y" * 100)
        (root / "avatars/example_channel.jpg").write_bytes(b"z" * 300)
        (root / "avatars/other_channel.jpg").write_bytes(b"keep")
        c = client.conn
        c.execute("insert into media_cache values (?, 0, 'media/example_channel/1_0.jpg',"
                  " 'image/jpeg', 2048, '2026-10-23T00:00:00+00:00')", (post_id,))
        c.execute("insert into media_queue (post_id, media_index, requested_at)"
                  " values (?, 1, '2026-10-23T00:00:00+00:00')", (post_id,))
        c.execute("insert into avatar_cache values ('example_channel',"
                  " 'avatars/example_channel.jpg', 'image/jpeg', 300, '2026-10-23T00:00:00+00:00')")
        c.execute("insert into pending_channels (handle, added_at, status)"
                  " values ('example_channel', '2026-10-23T00:00:00+00:00', 'subscribed')")
        db.create_folder("news", "News")
        db.set_channel_folders("example_channel", ["news"])
        return root, cid, other

    def test_removes_rows_and_files(self, client, auth, seed, tmp_path, monkeypatch):
        root, cid, _ = self._setup(client, seed, tmp_path, monkeypatch)
        res = client.post("/api/channels/remove", json={"handle": "@example_channel"},
                          headers=auth)
        assert res.status_code == 200
        out = res.json()
        assert out["posts"] == 2 and out["freed"] == "2 KB"
        c = client.conn
        for sql in ("select count(*) from channels where handle = 'example_channel'",
                    "select count(*) from posts where channel_id = %d" % cid,
                    "select count(*) from channel_folders where channel_id = %d" % cid,
                    "select count(*) from media_cache", "select count(*) from media_queue",
                    "select count(*) from avatar_cache", "select count(*) from pending_channels"):
            assert c.execute(sql).fetchone()[0] == 0, sql
        assert not (root / "media/example_channel").exists()
        assert not (root / "avatars/example_channel.jpg").exists()
        # Other channels and shared folders are untouched.
        assert (root / "avatars/other_channel.jpg").exists()
        assert db.get_channel("other_channel") is not None
        assert c.execute("select count(*) from folders").fetchone()[0] == 1

    def test_unknown_channel_404(self, client, auth):
        res = client.post("/api/channels/remove", json={"handle": "nope"}, headers=auth)
        assert res.status_code == 404

    def test_files_outside_the_cache_are_never_touched(self, tmp_path, monkeypatch):
        from tgreader import media

        root = tmp_path / "cache"
        (root / "media").mkdir(parents=True)
        monkeypatch.setattr(media, "cache_root", lambda: root)
        outside = tmp_path / "secret.txt"
        outside.write_text("keep")
        assert media.drop_channel_files("..", ["../secret.txt"], "../../secret.txt") == 0
        assert outside.exists()

    def test_card_offers_remove_and_settings_confirms(self, client, auth, seed):
        seed()
        card = client.get("/manage/channel/example_channel", headers=auth).text
        assert 'data-remove-channel="example_channel"' in card
        body = client.get("/manage?removed=example_channel&posts=2&freed=2%20KB",
                          headers=auth).text
        assert "Removed @example_channel: 2 post(s)" in body


class TestSidebarUnreadAndFolders:
    def _setup(self, client, seed):
        seed()                                         # example_channel: 2 unread posts
        db.upsert_channel("other_channel", "Other Channel")
        db.create_folder("news", "News")
        db.set_channel_folders("example_channel", ["news"])
        db.create_folder("empty", "Empty")

    def test_list_channels_carries_unread(self, client, seed):
        self._setup(client, seed)
        counts = {c["handle"]: c["unread"] for c in db.list_channels()}
        assert counts == {"example_channel": 2, "other_channel": 0}

    def test_sidebar_shows_channel_pills(self, client, auth, seed):
        self._setup(client, seed)
        body = client.get("/", headers=auth).text
        assert '<span class="pill" data-unread-channel="example_channel" >2</span>' in body
        assert 'data-unread-channel="other_channel" hidden>0</span>' in body

    def test_one_list_folders_then_unfiled_channels(self, client, auth, seed):
        self._setup(client, seed)                      # folders: Empty, News
        db.create_folder("zeta", "zeta")               # lower-case: A-Z ignores case
        db.upsert_channel("alpha_channel", "Alpha")    # in no folder
        db.set_channel_folders("example_channel", ["news", "zeta"])
        body = client.get("/", headers=auth).text
        nav = body[body.index('<span>Channels</span>'):body.index("</nav>")]

        # Top-level entries in order: folders, then channels outside a sub-list.
        order, depth = [], 0
        for m in re.finditer(r'data-folder-slug="([^"]+)"|<div class="nav-sub"|</div>'
                             r'|<a class="nav-item nav-channel( nav-sub-item)?[^"]*"\s+href="/\?channel=([^"]+)"', nav):
            if m.group(1):
                order.append("folder:" + m.group(1))
            elif m.group(3) and not m.group(2):
                order.append("channel:" + m.group(3))
        assert order == ["folder:empty", "folder:news", "folder:zeta",
                         "channel:alpha_channel", "channel:other_channel"]

        def folder(slug):
            start = nav.index(f'data-folder-slug="{slug}"')
            end = nav.find('<div class="nav-folder"', start)
            return nav[start:end if end != -1 else len(nav)]

        # A channel in two folders is listed in both, and not at the top level.
        for slug in ("news", "zeta"):
            block = folder(slug)
            assert 'nav-sub-item"\n           href="/?channel=example_channel"' in block
            assert 'aria-expanded="true"' in block                    # open by default
        assert nav.count('href="/?channel=example_channel"') == 2
        assert 'href="/?folder=news"' in folder("news")               # folder link unchanged
        empty = folder("empty")
        assert "disabled" in empty.split("</button>")[0]            # nothing to expand

    def test_active_channel_is_marked_inside_its_folder(self, client, auth, seed):
        self._setup(client, seed)
        body = client.get("/?channel=example_channel", headers=auth).text
        assert 'nav-sub-item is-active' in body

    def test_unread_endpoint_follows_reads(self, client, auth, seed):
        self._setup(client, seed)
        assert client.get("/api/unread", headers=auth).json() == {
            "total": 2, "channels": {"example_channel": 2, "other_channel": 0},
            "folders": {"news": 2, "empty": 0}, "starred": 0}
        post_id = client.conn.execute("select id from posts limit 1").fetchone()[0]
        client.get(f"/read/{post_id}/fragment", headers=auth)     # opening reads it
        out = client.get("/api/unread", headers=auth).json()
        assert out["total"] == 1 and out["channels"]["example_channel"] == 1
        assert out["folders"]["news"] == 1


class TestUnreadSwitch:
    def _setup(self, client, seed):
        seed()                                          # 2 posts, both unread
        db.create_folder("news", "News")
        db.set_channel_folders("example_channel", ["news"])
        first = client.conn.execute("select id from posts order by msg_id limit 1").fetchone()[0]
        db.mark_read(first)

    def test_counts_follow_the_feed_filters(self, client, seed):
        self._setup(client, seed)
        assert db.count_feed(channel_handle="example_channel") == {"total": 2, "unread": 1, "starred": 0}
        assert db.count_feed(folder_slug="news") == {"total": 2, "unread": 1, "starred": 0}
        assert db.count_feed(folder_slug="nope") == {"total": 0, "unread": 0, "starred": 0}

    def test_switch_keeps_the_scope(self, client, auth, seed):
        self._setup(client, seed)
        body = client.get("/?channel=example_channel", headers=auth).text
        assert 'href="/?channel=example_channel" data-nav\n       aria-current="page">All' in body
        assert 'href="/?channel=example_channel&amp;unread=1"' in body
        assert re.search(r'data-unread-scope="channel:example_channel"\s*>1</span>', body)
        body = client.get("/?folder=news&unread=1", headers=auth).text
        assert body.count('class="row ') == 1                       # only the unread post
        assert 'class="seg-item is-on" href="/?folder=news&amp;unread=1"' in body
        # The nav keeps the folder highlighted, not the global Unread entry.
        assert 'href="/?unread=1" data-nav>Unread' in body
        assert 'is-active"\n           href="/?unread=1"' not in body

    def test_unscoped_switch_and_search(self, client, auth, seed):
        self._setup(client, seed)
        body = client.get("/", headers=auth).text
        assert 'href="/?unread=1" data-nav' in body and 'class="seg"' in body
        assert 'class="seg"' not in client.get("/?q=first", headers=auth).text

    def test_empty_unread_view_offers_all(self, client, auth, seed):
        self._setup(client, seed)
        client.post("/api/read-all", json={"channel": "example_channel"}, headers=auth)
        body = client.get("/?channel=example_channel&unread=1", headers=auth).text
        assert "Nothing unread here." in body and "Show all 2 posts" in body


class TestStarredPosts:
    """Stars belong to posts; channels are favorited. They used to be one flag."""

    def _ids(self, client, seed):
        seed()
        db.create_folder("news", "News")
        db.set_channel_folders("example_channel", ["news"])
        return [r[0] for r in client.conn.execute("select id from posts order by msg_id")]

    def test_star_a_post_and_count_it(self, client, auth, seed):
        first, second = self._ids(client, seed)
        out = client.post("/api/star", json={"post_id": first, "starred": True}, headers=auth).json()
        assert out == {"ok": True, "post_id": first, "starred": True, "count": 1}
        client.post("/api/star", json={"post_id": first, "starred": True}, headers=auth)   # idempotent
        assert db.count_feed(folder_slug="news")["starred"] == 1
        assert db.unread_counts()["starred"] == 1
        # Starring a post does not favorite its channel, and the reverse.
        assert db.get_channel("example_channel")["starred"] == 0
        client.post("/api/favorite", json={"handle": "example_channel"}, headers=auth)
        assert db.count_feed()["starred"] == 1
        client.post("/api/star", json={"post_id": first, "starred": False}, headers=auth)
        assert db.count_feed()["starred"] == 0

    def test_starred_filter_in_every_scope(self, client, auth, seed):
        first, second = self._ids(client, seed)
        db.set_post_starred(first, True)
        for url in ("/?starred=1", "/?folder=news&starred=1", "/?channel=example_channel&starred=1"):
            body = client.get(url, headers=auth).text
            assert body.count('class="row ') == 1, url
            assert f'data-post-id="{first}"' in body and f'data-post-id="{second}"' not in body
            assert 'data-starred="1"' in body                           # Load more keeps the filter
        body = client.get("/?folder=news", headers=auth).text
        assert 'href="/?folder=news&amp;starred=1"' in body
        assert re.search(r'>Starred <span class="seg-n"\s*>1</span>', body)
        # A starred post shows its ★ in the feed row.
        assert body.count('class="star row-star"') == 1

    def test_starred_tab_in_the_sidebar(self, client, auth, seed):
        first, _ = self._ids(client, seed)
        body = client.get("/", headers=auth).text
        assert 'href="/?starred=1" data-nav>Starred' in body
        assert re.search(r'data-starred-total\s*hidden>0<', body)          # hidden while empty
        db.set_post_starred(first, True)
        body = client.get("/?starred=1", headers=auth).text
        assert 'is-active"\n           href="/?starred=1"' in body
        assert re.search(r"<h1>\s*Starred", body)
        # A scoped starred view keeps the folder highlighted instead.
        body = client.get("/?folder=news&starred=1", headers=auth).text
        assert 'is-active"\n           href="/?starred=1"' not in body

    def test_empty_starred_view_explains(self, client, auth, seed):
        self._ids(client, seed)
        body = client.get("/?starred=1", headers=auth).text
        assert "No starred posts here yet." in body

    def test_reader_star_button_is_for_the_post(self, client, auth, seed):
        first, _ = self._ids(client, seed)
        body = client.get(f"/read/{first}/fragment?auto=0", headers=auth).text
        assert f'data-star-post="{first}" data-on="false"' in body and "☆ Star" in body
        assert 'data-handle="example_channel"' not in body
        db.set_post_starred(first, True)
        body = client.get(f"/read/{first}/fragment?auto=0", headers=auth).text
        assert 'data-on="true"' in body and "★ Starred" in body

    def test_favorite_lives_on_the_channel_card(self, client, auth, seed):
        self._ids(client, seed)
        db.set_favorite("example_channel", True)
        body = client.get("/manage/channel/example_channel", headers=auth).text
        assert 'data-favorite="example_channel"' in body and "♥ Favorite" in body
        assert 'class="fav"' in client.get("/", headers=auth).text      # ♥ in the sidebar

    def test_star_survives_reingest_and_the_retention_prune(self, client, seed):
        first, second = self._ids(client, seed)
        db.set_post_starred(first, True)
        cid = db.get_channel("example_channel")["id"]
        db.upsert_post(cid, {
            "msg_id": 1, "date": "2026-10-20T10:00:00+00:00", "edit_date": None, "text": "edited",
            "html": None, "entities": [], "media": [], "media_count": 0, "links": [], "views": 11,
            "forwards": 0, "grouped_id": None, "reply_to_msg_id": None, "photo": None,
            "post_url": "https://t.me/example_channel/1", "fingerprint": "fp1", "stem_text": "edited"})
        assert db.get_post(first)["is_starred"] == 1
        assert db.delete_posts_older_than(0) == 1                       # only the unstarred one
        assert db.get_post(first) and not db.get_post(second)
        db.remove_channel("example_channel")                            # the star goes with it
        assert client.conn.execute("select count(*) from starred_posts").fetchone()[0] == 0

    def test_load_more_keeps_scope_and_offset(self, client, auth, seed):
        first, second = self._ids(client, seed)
        other = db.upsert_channel("other_channel", "Other")
        db.upsert_post(other, {
            "msg_id": 9, "date": "2026-10-22T10:00:00+00:00", "edit_date": None, "text": "elsewhere",
            "html": None, "entities": [], "media": [], "media_count": 0, "links": [], "views": 1,
            "forwards": 0, "grouped_id": None, "reply_to_msg_id": None, "photo": None,
            "post_url": "https://t.me/other_channel/9", "fingerprint": "fp9", "stem_text": "elsewhere"})
        page = client.get("/api/posts?channel=example_channel&limit=1&offset=1", headers=auth).json()
        assert [p["id"] for p in page["posts"]] == [first]
        db.set_post_starred(second, True)
        page = client.get("/api/posts?starred=1", headers=auth).json()
        assert [(p["id"], p["is_starred"]) for p in page["posts"]] == [(second, True)]


class TestLocalTimes:
    def test_times_are_marked_for_local_rendering(self, client, auth, seed):
        seed()
        body = client.get("/?channel=example_channel", headers=auth).text
        assert ('<time class="row-time" datetime="2026-10-21T10:00:00+00:00"'
                ' data-local="datetime">2026-10-21 10:00 UTC</time>') in body
        post_id = client.conn.execute("select id from posts order by msg_id limit 1").fetchone()[0]
        frag = client.get(f"/read/{post_id}/fragment", headers=auth).text
        assert 'data-local="datetime-tz">2026-10-20 10:00 UTC</time>' in frag

    def test_missing_timestamp_falls_back(self):
        from tgreader.web.app import _ts
        assert str(_ts(None)) == "never"
        assert str(_ts("", empty="unknown")) == "unknown"
        assert str(_ts("2026-10-21T10:00:00+00:00", "date")).endswith(">2026-10-21</time>")


class TestRenameFolder:
    def _setup(self, client, seed):
        seed()
        db.create_folder("news", "News", icon="📰")
        db.create_folder("tech", "Tech")
        db.set_channel_folders("example_channel", ["news"])

    def test_rename_keeps_slug_and_channels(self, client, auth, seed):
        self._setup(client, seed)
        res = client.post("/api/folders/rename",
                          json={"slug": "news", "name": "  World   news ", "icon": "🌍"}, headers=auth)
        assert res.status_code == 200 and res.json()["name"] == "World news"
        f = db.get_folder("news")
        assert (f["name"], f["icon"]) == ("World news", "🌍")
        assert db.channel_folders("example_channel") == ["news"]
        body = client.get("/?folder=news", headers=auth).text
        assert "World news" in body and 'href="/?folder=news"' in body

    def test_clearing_the_icon(self, client, auth, seed):
        self._setup(client, seed)
        client.post("/api/folders/rename", json={"slug": "news", "name": "News", "icon": ""}, headers=auth)
        assert db.get_folder("news")["icon"] is None

    def test_rejects_bad_input(self, client, auth, seed):
        self._setup(client, seed)
        post = lambda body: client.post("/api/folders/rename", json=body, headers=auth)
        assert post({"slug": "news", "name": "  "}).status_code == 400
        assert post({"slug": "news", "name": "x" * 61}).status_code == 400
        assert post({"slug": "nope", "name": "Whatever"}).status_code == 404
        assert post({"slug": "news", "name": "tech"}).status_code == 409    # case-insensitive
        assert post({"slug": "news", "name": "NEWS"}).status_code == 200    # its own name is fine

    def test_settings_offers_rename(self, client, auth, seed):
        self._setup(client, seed)
        body = client.get("/manage", headers=auth).text
        assert 'data-rename-folder="news"' in body and 'value="News"' in body
        assert body.count("data-rename-open") == 2

    def test_channels_table_shows_folder_names(self, client, auth, seed):
        self._setup(client, seed)
        client.post("/api/folders/rename", json={"slug": "news", "name": "World news"}, headers=auth)
        body = client.get("/manage", headers=auth).text
        assert "<td>World news</td>" in body


class TestFolderIcons:
    FLAG = "\U0001F1E6\U0001F1F2"                               # 🇦🇲, 2 code points
    ENGLAND = "\U0001F3F4\U000E0067\U000E0062\U000E0065\U000E006E\U000E0067\U000E007F"  # 7

    def test_flag_survives_create_and_rename(self, client, auth):
        res = client.post("/api/folders/create", json={"name": "Arm", "icon": self.FLAG}, headers=auth)
        assert res.status_code == 200 and db.get_folder("arm")["icon"] == self.FLAG
        client.post("/api/folders/rename",
                    json={"slug": "arm", "name": "Arm", "icon": self.ENGLAND}, headers=auth)
        assert db.get_folder("arm")["icon"] == self.ENGLAND

    def test_overlong_icon_is_refused_and_nothing_changes(self, client, auth):
        db.create_folder("arm", "Arm", icon=self.FLAG)
        too_long = "x" * 17
        for path, body in (("/api/folders/create", {"name": "Other", "icon": too_long}),
                           ("/api/folders/rename", {"slug": "arm", "name": "Arm", "icon": too_long})):
            res = client.post(path, json=body, headers=auth)
            assert res.status_code == 400 and "icon is too long" in res.json()["detail"]
        assert db.get_folder("other") is None and db.get_folder("arm")["icon"] == self.FLAG

    def test_forms_allow_multi_unit_emoji(self, client, auth):
        db.create_folder("arm", "Arm", icon=self.FLAG)
        body = client.get("/manage", headers=auth).text
        assert 'maxlength="2"' not in body
        assert body.count('name="icon"') == 2 and body.count('maxlength="32"') == 2


class TestAddChannelHandleCase:
    def test_handle_is_stored_lowercase(self, client, auth):
        out = client.post("/api/channels", json={"handle": "https://t.me/Example_Channel"},
                          headers=auth).json()
        assert out["handle"] == "example_channel"
        assert client.conn.execute("select handle from pending_channels").fetchone()[0] == "example_channel"

    def test_readding_after_a_failure_requeues(self, client, auth):
        client.conn.execute("insert into pending_channels (handle, added_at, status, note)"
                            " values ('example_channel', '2026-10-24T00:00:00+00:00', 'failed', 'nope')")
        res = client.post("/api/channels", json={"handle": "@Example_Channel"}, headers=auth)
        assert res.status_code == 200
        row = client.conn.execute("select status, note from pending_channels").fetchone()
        assert (row["status"], row["note"]) == ("queued", None)

    def test_subscribed_channel_is_rejected_whatever_the_case(self, client, auth, seed):
        seed()
        res = client.post("/api/channels", json={"handle": "@EXAMPLE_CHANNEL"}, headers=auth)
        assert res.status_code == 409


class TestDeepBackfillApi:
    def test_queues_and_shows_on_card(self, client, auth, seed):
        seed()
        res = client.post("/api/channels/backfill", headers=auth,
                          json={"handle": "@Example_Channel", "days": 120})
        assert res.status_code == 200 and res.json()["queued"] is True
        again = client.post("/api/channels/backfill", headers=auth,
                            json={"handle": "example_channel", "days": 200})
        assert again.json()["queued"] is False
        body = client.get("/manage/channel/example_channel", headers=auth).text
        assert "120 days" in body and "queued" in body

    def test_rejects_bad_input(self, client, auth, seed):
        seed()
        for days in (0, 99999, "abc", None):
            res = client.post("/api/channels/backfill", headers=auth,
                              json={"handle": "example_channel", "days": days})
            assert res.status_code == 400
        res = client.post("/api/channels/backfill", headers=auth,
                          json={"handle": "nope", "days": 90})
        assert res.status_code == 404


class TestIcons:
    def test_icons_are_public(self, client):
        # iOS fetches the home-screen icon without credentials.
        for path in ("/static/apple-touch-icon.png", "/apple-touch-icon.png",
                     "/favicon.ico", "/static/favicon.svg"):
            assert client.get(path).status_code == 200, path

    def test_other_static_files_still_need_auth(self, client):
        assert client.get("/static/app.js").status_code == 401

    def test_pages_link_the_icons(self, client, auth):
        body = client.get("/", headers=auth).text
        assert 'rel="apple-touch-icon"' in body and "favicon-32.png" in body
