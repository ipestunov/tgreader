"""Regression tests for message_to_post using real Telethon message objects.

These run against genuine Telegram types rather than mocks, because the first
build shipped a NameError (`message_photo`) that a duck-typed fake would never
have caught. Build a real Message with the real MessageEntity types and assert
the row shape.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

telethon = pytest.importorskip("telethon")

from telethon.tl import types  # noqa: E402

from tgreader.ingest.extract import message_to_post  # noqa: E402


def make_message(**kwargs):
    """A real telethon Message with only the fields the reader touches set.

    Note: `reply_to_msg_id` is a computed property derived from `reply_to`, and
    `photo` is derived from `media` -- neither is a constructor argument in
    Telethon 1.45, so passing them directly raises TypeError.
    """
    defaults = dict(
        id=12345,
        date=datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc),
        message="Headline text with a link https://reuters.com/world/story and more.",
        peer_id=types.PeerChannel(channel_id=999),
        views=4200,
        forwards=17,
        edit_date=None,
        grouped_id=None,
        entities=[types.MessageEntityTextUrl(offset=24, length=32, url="https://reuters.com/world/story")],
    )
    defaults.update(kwargs)
    return types.Message(**defaults)


class TestMessageToPost:
    def test_extracts_core_row_fields(self):
        post = message_to_post(make_message(), 999, "example_channel")
        assert post["channel_id"] == 999
        assert post["msg_id"] == 12345
        assert post["views"] == 4200
        assert post["forwards"] == 17
        assert post["post_url"] == "https://t.me/example_channel/12345"
        # date is stored as an ISO8601 'T'-separated string, not a datetime:
        # see extract._iso for why sqlite3's datetime adapter is avoided.
        assert isinstance(post["date"], str)
        assert post["date"] == "2026-10-21T12:00:00+00:00"

    def test_no_unbound_name_error_on_plain_message(self):
        """Regression: message_to_post referenced an undefined `message_photo`."""
        post = message_to_post(make_message(), 999, "example_channel")
        assert post["photo"] is None

    def test_channel_avatar_is_distinct_from_message_media(self):
        post = message_to_post(make_message(), 999, "example_channel", channel_photo="https://cdn/avatar.jpg")
        assert post["photo"] == "https://cdn/avatar.jpg"
        # The avatar is not media attached to the post itself.
        assert all(item.get("type") != "channel_avatar" for item in post["media"])

    def test_photo_post_records_metadata_not_bytes(self):
        # PhotoEmpty takes only an id; the file_reference lives on the concrete
        # Photo type, which is what a real message carries.
        message = make_message(
            media=types.MessageMediaPhoto(
                photo=types.Photo(
                    id=1,
                    access_hash=0,
                    file_reference=b"\xff\xd8\xff" * 100,
                    date=datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc),
                    sizes=[types.PhotoSize(type="x", w=800, h=600, size=12345)],
                    dc_id=2,
                )
            )
        )
        post = message_to_post(message, 999, "example_channel")
        kinds = [item["type"] for item in post["media"]]
        assert "photo" in kinds
        # Metadata only: no bytes stored anywhere in the row.
        for item in post["media"]:
            assert "bytes" not in item and "data" not in item
        assert post["media_count"] == len(post["media"])

    def test_empty_message_is_tolerated(self):
        post = message_to_post(make_message(message="", entities=None), 999, "telegram")
        assert post["text"] == ""
        assert post["links"] == []
        assert post["fingerprint"]

    def test_album_grouping_is_captured(self):
        post = message_to_post(make_message(grouped_id=777), 999, "telegram")
        assert post["grouped_id"] == 777

    def test_edit_date_surfaces(self):
        edited = datetime(2026, 10, 21, 13, 0, tzinfo=timezone.utc)
        post = message_to_post(make_message(edit_date=edited), 999, "telegram")
        assert post["edit_date"] == "2026-10-21T13:00:00+00:00"

    def test_timestamps_use_one_storage_format(self):
        """Regression: sqlite3's deprecated datetime adapter wrote dates
        space-separated, while window queries compared against 'T'-separated
        ISO. At index 10 'T' sorts after ' ', so 25 real posts fell outside
        every date-range query without an error."""
        import re

        post = message_to_post(
            make_message(edit_date=datetime(2026, 10, 21, 13, 0, tzinfo=timezone.utc)),
            999, "telegram",
        )
        for field in ("date", "edit_date"):
            value = post[field]
            assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00", value), (
                f"{field}={value!r} is not canonical ISO8601 UTC"
            )

    def test_external_links_filtered_of_telegram_links(self):
        text = "See https://reuters.com/a and https://t.me/durov/1 and https://onelink.to/x"
        post = message_to_post(make_message(message=text, entities=None), 999, "example_channel")
        assert "https://reuters.com/a" in post["links"]
        assert all("t.me" not in link for link in post["links"])
        assert all("onelink.to" not in link for link in post["links"])

    def test_video_document_metadata(self):
        """Regression: DocumentAttributeVideo is unhashable -- a set membership
        test raised TypeError on the first real video post."""
        doc = types.Document(
            id=7,
            access_hash=0,
            file_reference=b"\x00" * 50,
            date=datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc),
            mime_type="video/mp4",
            size=5_000_000,
            dc_id=2,
            attributes=[
                types.DocumentAttributeVideo(duration=95, w=1280, h=720, supports_streaming=True),
                types.DocumentAttributeFilename(file_name="clip.mp4"),
            ],
        )
        message = make_message(media=types.MessageMediaDocument(document=doc), message="clip")
        post = message_to_post(message, 999, "telegram")
        video = next(item for item in post["media"] if item["type"] == "video")
        assert video["duration"] == 95
        assert video["w"] == 1280 and video["h"] == 720
        assert video["name"] == "clip.mp4"
        assert post["media_count"] == len(post["media"])

    def test_plain_document_is_file_not_video(self):
        doc = types.Document(
            id=8,
            access_hash=0,
            file_reference=b"\x00" * 50,
            date=datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc),
            mime_type="application/pdf",
            size=1000,
            dc_id=2,
            attributes=[types.DocumentAttributeFilename(file_name="report.pdf")],
        )
        message = make_message(media=types.MessageMediaDocument(document=doc), message="report")
        post = message_to_post(message, 999, "telegram")
        assert [item["type"] for item in post["media"]] == ["file"]

    def test_text_only_post_has_empty_media_and_no_crash(self):
        """Regression: voice/poll/web_preview are None on plain text posts, so
        touching them directly raised AttributeError."""
        post = message_to_post(make_message(), 999, "telegram")
        assert post["media"] == []
        assert post["media_count"] == 0

    def test_link_preview_captured(self):
        message = make_message(
            media=types.MessageMediaWebPage(
                webpage=types.WebPage(
                    id=0,
                    url="https://example-news.test/news/1",
                    display_url="example-news.test",
                    hash=0,
                    site_name="example-news.test",
                    title="Headline",
                )
            ),
            message="https://example-news.test/news/1",
        )
        post = message_to_post(message, 999, "example_channel")
        preview = next(item for item in post["media"] if item["type"] == "link_preview")
        assert preview["site"] == "example-news.test"

    def test_media_metadata_is_json_serializable(self):
        """Regression: media rows are stored as JSON, so no Telethon TL object
        may leak into them. A real backfill raised 'Object of type Photo is not
        JSON serializable'."""
        import json

        doc = types.Document(
            id=7,
            access_hash=4242,
            file_reference=b"\x00" * 50,
            date=datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc),
            mime_type="video/mp4",
            size=5_000_000,
            dc_id=2,
            attributes=[
                types.DocumentAttributeVideo(duration=95, w=1280, h=720, supports_streaming=True),
                types.DocumentAttributeFilename(file_name="clip.mp4"),
            ],
        )
        message = make_message(
            media=types.MessageMediaDocument(document=doc),
            message="clip",
        )
        post = message_to_post(message, 999, "telegram")
        # Must not raise, and must round-trip.
        encoded = json.dumps(post["media"], ensure_ascii=False)
        assert json.loads(encoded) == post["media"]
        video = next(i for i in post["media"] if i["type"] == "video")
        assert video["file_ref"] == "4242"
        assert isinstance(video["file_ref"], str)

    def test_photo_file_ref_is_a_string(self):
        message = make_message(
            media=types.MessageMediaPhoto(
                photo=types.Photo(
                    id=99,
                    access_hash=777,
                    file_reference=b"\x00" * 20,
                    date=datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc),
                    sizes=[types.PhotoSize(type="x", w=100, h=100, size=1)],
                    dc_id=2,
                )
            )
        )
        post = message_to_post(message, 999, "telegram")
        photo = next(i for i in post["media"] if i["type"] == "photo")
        assert isinstance(photo["file_ref"], str)
        assert photo["file_ref"] == "777"

    def test_whole_post_row_is_json_serializable(self):
        """Every column that lands in a TEXT-JSON column must serialize."""
        import json

        message = make_message(
            media=types.MessageMediaWebPage(
                webpage=types.WebPage(
                    id=0, url="https://x.test/a", display_url="x.test", hash=0,
                    site_name="x.test", title="T",
                )
            )
        )
        post = message_to_post(message, 999, "telegram")
        for column in ("entities", "media", "links"):
            json.dumps(post[column], ensure_ascii=False)
        assert json.loads(json.dumps(post["links"])) == post["links"]

    def test_media_metadata_computed_once(self):
        """media_count must equal len(media) without recomputation."""
        post = message_to_post(make_message(), 999, "telegram")
        assert post["media_count"] == len(post["media"])