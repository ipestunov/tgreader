"""Worker-side media selection: which Telegram object a stored item maps to."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from telethon.tl import types  # noqa: E402

from tgreader.ingest.fetch_media import _pick_media  # noqa: E402


def _video_doc():
    return SimpleNamespace(
        mime_type="video/mp4",
        attributes=[types.DocumentAttributeVideo(duration=760, w=854, h=480)],
    )


class TestPickMedia:
    def test_video_item_on_a_message_that_also_has_a_photo(self):
        # A link preview with a thumbnail AND an embedded video stores
        # [photo, video]. Asking for the video used to return the photo,
        # caching a JPEG in the video's slot.
        photo, doc = object(), _video_doc()
        message = SimpleNamespace(photo=photo, document=doc)
        obj, kind, mime = _pick_media(message, {"type": "video"})
        assert obj is doc and kind == "video" and mime == "video/mp4"

    def test_photo_item_returns_the_photo(self):
        photo = object()
        message = SimpleNamespace(photo=photo, document=_video_doc())
        obj, kind, _ = _pick_media(message, {"type": "photo"})
        assert obj is photo and kind == "photo"

    def test_audio_document(self):
        doc = SimpleNamespace(mime_type="audio/ogg",
                              attributes=[types.DocumentAttributeAudio(duration=5, voice=True)])
        obj, kind, mime = _pick_media(SimpleNamespace(photo=None, document=doc), {"type": "voice"})
        assert obj is doc and kind == "audio" and mime == "audio/ogg"

    def test_missing_object_raises(self):
        with pytest.raises(ValueError):
            _pick_media(SimpleNamespace(photo=None, document=None), {"type": "photo"})
        with pytest.raises(ValueError):
            _pick_media(SimpleNamespace(photo=object(), document=None), {"type": "video"})
