"""Rich Text posts: rendering, extraction, media lookup and the empty-post refetch.

Built from real Telethon TL types, like test_message_to_post.py: a duck-typed
fake would not notice a renamed field.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

pytest.importorskip("telethon")

from telethon.tl import types as T  # noqa: E402

from tgreader import db  # noqa: E402
from tgreader.ingest import fetch_media, rich  # noqa: E402
from tgreader.ingest.extract import message_to_post  # noqa: E402
from tgreader.sanitize import sanitize  # noqa: E402

NOW = datetime(2026, 10, 24, 19, 42, tzinfo=timezone.utc)


def plain(s):
    return T.TextPlain(text=s)


def photo(pid):
    return T.Photo(id=pid, access_hash=1, file_reference=b"r", date=NOW, sizes=[], dc_id=2)


def video(did):
    return T.Document(id=did, access_hash=1, file_reference=b"r", date=NOW, mime_type="video/mp4",
                      size=2048, dc_id=2, attributes=[
                          T.DocumentAttributeVideo(duration=75, w=640, h=360),
                          T.DocumentAttributeFilename(file_name="clip.mp4")])


def rich_message(part=False):
    return T.RichMessage(
        blocks=[
            T.PageBlockTitle(text=plain("Big title")),
            T.PageBlockParagraph(text=T.TextConcat(texts=[
                plain("Some "), T.TextBold(text=plain("bold")), plain(" and a "),
                T.TextUrl(text=plain("link"), url="https://example.com/a?b=1&c=2", webpage_id=0),
                plain(" <script>alert(1)</script>"),
            ])),
            T.PageBlockPhoto(photo_id=11, caption=T.PageCaption(text=plain("A caption"), credit=T.TextEmpty())),
            T.PageBlockList(items=[T.PageListItemText(text=plain("one")),
                                   T.PageListItemText(text=plain("two"))]),
            T.PageBlockOrderedList(items=[T.PageListOrderedItemText(text=plain("first"), num="1")]),
            T.PageBlockTable(title=plain("Numbers"), rows=[
                T.PageTableRow(cells=[T.PageTableCell(text=plain("h"), header=True, colspan=2)]),
                T.PageTableRow(cells=[T.PageTableCell(text=plain("x")), T.PageTableCell(text=plain("y"))]),
            ]),
            T.PageBlockVideo(video_id=22, caption=T.PageCaption(text=T.TextEmpty(), credit=T.TextEmpty())),
            T.PageBlockPhoto(photo_id=11, caption=T.PageCaption(text=T.TextEmpty(), credit=T.TextEmpty())),
            T.PageBlockEmbed(html="<iframe src=//evil></iframe>", url="https://video.example/v",
                             caption=T.PageCaption(text=T.TextEmpty(), credit=T.TextEmpty())),
            T.PageBlockUnsupported(),
        ],
        photos=[photo(11)], documents=[video(22)], part=part,
    )


def make_message(**kw):
    defaults = dict(id=3480, date=NOW, message="", peer_id=T.PeerChannel(channel_id=999),
                    views=10, forwards=0, entities=[])
    defaults.update(kw)
    return T.Message(**defaults)


class TestRender:
    def test_blocks_become_structured_html_and_text(self):
        html, text, media = rich.render(rich_message())
        assert html.startswith("<h2>Big title</h2><p>Some <strong>bold</strong> and a ")
        assert '<a href="https://example.com/a?b=1&amp;c=2">link</a>' in html
        assert "<ul><li>one</li><li>two</li></ul>" in html and "<ol><li>first</li></ol>" in html
        assert '<table><caption>Numbers</caption><tbody><tr><th colspan="2">h</th></tr>' in html
        assert text.startswith("Big title\n\nSome bold and a link")
        assert "• one\n• two" in text and "1 first" in text

    def test_text_is_escaped_and_embed_html_is_never_used(self):
        html, _, _ = rich.render(rich_message())
        assert "<script>" not in html and "&lt;script&gt;" in html
        assert "iframe" not in html and 'href="https://video.example/v"' in html

    def test_media_items_in_reading_order_with_inline_slots(self):
        html, _, media = rich.render(rich_message())
        assert [m["type"] for m in media] == ["photo", "video"]          # repeat photo reuses slot 0
        assert media[0] == {"type": "photo", "rich": True, "photo_id": "11", "dc_id": 2}
        assert media[1]["document_id"] == "22" and media[1]["duration"] == 75
        assert media[1]["name"] == "clip.mp4" and media[1]["mime"] == "video/mp4"
        assert ('<figure class="rich-media" data-rich-index="0"><figcaption>A caption</figcaption></figure>'
                in html)
        assert html.count('data-rich-index="0"') == 2 and 'data-rich-index="1"' in html

    def test_partial_post_says_it_continues(self):
        html, _, _ = rich.render(rich_message(part=True))
        assert html.endswith("<p><em>This post continues in Telegram.</em></p>")

    def test_survives_sanitizing(self):
        html, _, _ = rich.render(rich_message())
        clean = sanitize(html)
        for kept in ("<h2>", "<table>", 'colspan="2"', 'data-rich-index="1"', "<figcaption>"):
            assert kept in clean, kept

    def test_find_object(self):
        msg = rich_message()
        assert rich.find_object(msg, {"photo_id": "11"}).id == 11
        assert rich.find_object(msg, {"document_id": "22"}).id == 22
        assert rich.find_object(msg, {"photo_id": "99"}) is None


class TestExtraction:
    def test_rich_post_is_no_longer_empty(self):
        post = message_to_post(make_message(rich_message=rich_message()), 1, "example_channel")
        assert post["text"].startswith("Big title")
        assert post["html"].startswith("<h2>Big title</h2>")
        assert [m["type"] for m in post["media"]] == ["photo", "video"] and post["media_count"] == 2
        assert post["fingerprint"]
        # As for ordinary posts, "links" lists bare URLs found in the text.
        assert post["links"] == ["https://video.example/v"]

    def test_unrecognised_content_is_marked_not_blank(self):
        post = message_to_post(make_message(media=T.MessageMediaGame(game=None)), 1, "example_channel")
        assert post["media"] == [{"type": "unsupported", "kind": "MessageMediaGame"}]
        empty = message_to_post(make_message(), 1, "example_channel")
        assert empty["media"] == [{"type": "unsupported", "kind": "none"}]

    def test_ordinary_posts_are_unchanged(self):
        post = message_to_post(make_message(message="hello"), 1, "example_channel")
        assert post["text"] == "hello" and post["media"] == [] and post["html"] is None


class TestMediaLookup:
    def test_pick_media_finds_rich_objects(self):
        msg = make_message(rich_message=rich_message())
        obj, kind, mime = fetch_media._pick_media(msg, {"type": "photo", "rich": True, "photo_id": "11"})
        assert obj.id == 11 and kind == "photo"
        obj, kind, mime = fetch_media._pick_media(msg, {"type": "video", "rich": True, "document_id": "22"})
        assert obj.id == 22 and kind == "video" and mime == "video/mp4"
        with pytest.raises(ValueError):
            fetch_media._pick_media(msg, {"type": "photo", "rich": True, "photo_id": "99"})

    def test_full_rich_message_replaces_a_partial_preview(self):
        class Client:
            calls = 0

            async def __call__(self, request):
                Client.calls += 1
                assert type(request).__name__ == "GetRichMessageRequest" and request.id == 3480
                return T.messages.Messages(messages=[make_message(rich_message=rich_message())],
                                           chats=[], users=[], topics=[])

        msg = make_message(rich_message=rich_message(part=True))
        asyncio.run(fetch_media.full_rich_message(Client(), object(), msg))
        assert Client.calls == 1 and not msg.rich_message.part
        asyncio.run(fetch_media.full_rich_message(Client(), object(), msg))   # already full
        assert Client.calls == 1

    def test_unsupported_is_never_queued(self, tmp_path):
        row = {"media": json.dumps([{"type": "unsupported", "kind": "none"}])}
        from tgreader import media
        assert media.is_downloadable(row, 0) is False


class TestRefetchEmptyPosts:
    @pytest.fixture()
    def conn(self, tmp_path, monkeypatch):
        connection = db.connect(tmp_path / "r.db")
        db.apply_migrations(connection)
        monkeypatch.setattr(db, "get_connection", lambda: connection)
        yield connection
        connection.close()

    def _empty(self, cid, msg_id):
        db.upsert_post(cid, {"msg_id": msg_id, "date": "2026-10-24T19:42:43+00:00", "edit_date": None,
                             "text": "", "html": None, "entities": [], "media": [], "media_count": 0,
                             "links": [], "views": 1, "forwards": 0, "grouped_id": None,
                             "reply_to_msg_id": None, "photo": None, "fingerprint": "",
                             "post_url": f"https://t.me/example_channel/{msg_id}", "stem_text": ""})

    def test_refetch_fills_rich_posts_and_retires_the_rest(self, conn):
        from tgreader.ingest.worker import IngestWorker

        cid = db.upsert_channel("example_channel", "Example")
        for msg_id in (3480, 3479, 3478):
            self._empty(cid, msg_id)

        class Client:
            requests = []

            async def get_entity(self, handle):
                return T.Channel(id=999, title="Example", photo=T.ChatPhotoEmpty(), date=NOW,
                                 username=handle, access_hash=1)

            async def get_messages(self, entity, ids):
                Client.requests.append(ids)
                return [make_message(id=3480, rich_message=rich_message(part=True)),
                        make_message(id=3479), None]

            async def __call__(self, request):
                return T.messages.Messages(messages=[make_message(id=3480, rich_message=rich_message())],
                                           chats=[], users=[], topics=[])

        w = IngestWorker(Client())
        w.limiter.wait = lambda: None
        assert db.empty_posts() and len(db.empty_posts()) == 3
        assert asyncio.run(w.refetch_empty_posts()) == 2
        assert Client.requests == [[3480, 3479, 3478]]                     # one batched call
        by_id = {r["msg_id"]: r for r in conn.execute("select msg_id, text, html, media from posts")}
        assert by_id[3480]["text"].startswith("Big title") and "continues in Telegram" not in by_id[3480]["html"]
        assert json.loads(by_id[3479]["media"]) == [{"type": "unsupported", "kind": "none"}]
        assert json.loads(by_id[3478]["media"]) == [{"type": "unsupported", "kind": "deleted"}]
        assert db.empty_posts() == []                                     # nothing left to retry
        assert asyncio.run(w.refetch_empty_posts()) == 0
