"""Turn a Telethon Message into the rows the reader stores.

Design rules:
- NO media bytes are ever fetched or cached. Only metadata (type, dimensions,
  duration, spoiler, file_ref) so a thumbnail cache can be added later without
  re-backfilling.
- External links are filtered through the promo/noise host list proven in the
  telegram_channels_digest skill.
- Everything here is pure: takes a Message, returns dicts. No DB, no network.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

# Hosts that appear in essentially every Telegram post as boilerplate and carry
# no editorial signal. Ported from the telegram_channels_digest skill, which
# curated this list against real Russian news channels.
PROMO_HOSTS = frozenset(
    {
        "onelink.to",
        "paywall",
        "donate.",
        "subscribe.",
        "storage.googleapis.com",
        "support.example-media.test",
        "events.example-news.test",
        "web.tribute.tg",
        "msk1.ru",
        "t.me",
        "telegram.me",
    }
)

# Tracking / share plumbing.
_TRACKING_PARAMS = ("fbclid", "utm_source=telegram", "utm_medium", "utm_campaign")
# Social self-links: a social profile URL whose handle matches the channel.
#
# This used to hardcode a list of specific channel handles, which was two
# problems at once: it only ever matched those particular channels (so the test
# asserting a YouTube link was filtered passed purely because the fixture
# happened to use a listed handle), and it leaked a real reading list into
# committed source. Now the handle is supplied by the caller.
_SOCIAL_HOSTS_RE = re.compile(
    r"^(youtube|youtu\.be|t\.me|telegram\.me|twitter|x|instagram|facebook|fb)\.",
    re.IGNORECASE,
)
_SOCIAL_PATH_RE = re.compile(r"^/@?([^/?#]+)/?$")


def _social_handle(href: str) -> str | None:
    """The handle from a social profile URL, if the URL is a bare profile."""
    try:
        parsed = urlparse(href)
    except ValueError:
        return None
    if not parsed.hostname or not _SOCIAL_HOSTS_RE.match(parsed.hostname.lower()):
        return None
    match = _SOCIAL_PATH_RE.match(parsed.path or "")
    return match.group(1).lower() if match else None
_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
_WS_RE = re.compile(r"\s+")
_EMOJI_RE = re.compile(
    "[\U0001f300-\U0001faff\U00002600-\U000027bf\U0001f1e6-\U0001f1ff⬀-⯿️‍]+",
    flags=re.UNICODE,
)


def is_promo_link(href: str, channel_handles: set[str] | None = None) -> bool:
    """True if the link is boilerplate, tracking, or channel self-promotion."""
    if not href:
        return True
    if any(token in href for token in _TRACKING_PARAMS):
        return True

    try:
        hostname = urlparse(href).hostname or ""
    except ValueError:
        return True

    hostname = hostname.lower()
    if any(marker in hostname for marker in PROMO_HOSTS):
        return True

    handle = _social_handle(href)
    if handle and channel_handles and handle in {h.lower().lstrip("@") for h in channel_handles}:
        return True
    return False


def extract_external_links(text: str, message_url: str = "") -> list[str]:
    """Editorial links worth surfacing, in order of appearance, deduplicated."""
    if not text:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for href in _URL_RE.findall(text):
        cleaned = href.rstrip(".,;:!?")
        if cleaned in seen:
            continue
        if is_promo_link(cleaned):
            continue
        if message_url and cleaned == message_url:
            continue
        seen.add(cleaned)
        out.append(cleaned)
    return out


def normalize_for_dupes(text: str) -> str:
    """Aggressive normalization used for duplicate/repost detection.

    Strips URLs, emoji, punctuation and case so that a repost storm collapses to
    a small number of distinct hashes.
    """
    if not text:
        return ""
    lowered = text.lower()
    lowered = _URL_RE.sub(" ", lowered)
    lowered = _EMOJI_RE.sub(" ", lowered)
    lowered = re.sub(r"[^\w\s]", " ", lowered, flags=re.UNICODE)
    lowered = _WS_RE.sub(" ", lowered).strip()
    return lowered


def text_fingerprint(text: str) -> str:
    """Stable hash of normalized text, for duplicate_ratio in the stats rollup."""
    return hashlib.sha256(normalize_for_dupes(text).encode("utf-8")).hexdigest()[:16]


def _file_ref(obj: Any) -> str | None:
    """Stable, JSON-serializable handle for a Telegram file object.

    Media metadata is stored as JSON in SQLite, so the Telethon object itself
    cannot go in the row -- `json.dumps` raised "Object of type Photo is not
    JSON serializable" on the first real backfill. What a later thumbnail cache
    actually needs is the access hash (and, for documents, the dc_id), so store
    those as strings and re-resolve the full object at download time.
    """
    if obj is None:
        return None
    access_hash = getattr(obj, "access_hash", None)
    if access_hash is None:
        return None
    return str(access_hash)


def _iso(value: Any) -> str | None:
    """Normalize a datetime to the ONE storage format: ISO8601 'T', UTC offset.

    Without this, Telethon's `datetime` objects reach sqlite3, whose deprecated
    default adapter writes them space-separated ('2026-09-21 18:46:12+00:00')
    while everything else in this codebase writes 'T'-separated ISO. Mixing the
    two silently corrupts date-range queries, because 'T' (0x54) sorts after a
    space (0x20) at index 10: measured on the live DB, a 30-day window returned
    1086 rows in one format and 1111 in the other -- 25 posts fell outside every
    window query without any error.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    return str(value)


def _media_metadata(message: Any) -> list[dict[str, Any]]:
    """Metadata only. Bytes are never downloaded -- cache_media is a Phase 7 flag.

    Every field is accessed with getattr defaults: Telethon returns None for
    `voice`, `poll`, `web_preview` etc. on ordinary text messages, so touching
    them directly raises AttributeError on the first real post.
    """
    meta: list[dict[str, Any]] = []

    if getattr(message, "photo", None):
        meta.append(
            {
                "type": "photo",
                "file_ref": _file_ref(message.photo),
                "file_id": str(getattr(message.photo, "id", "")),
                "dc_id": getattr(message.photo, "dc_id", None),
            }
        )

    doc = getattr(message, "document", None)
    if doc is not None:
        # DocumentAttribute* are Telethon TL objects and are NOT hashable, so
        # this is a list of type names with `in`, not a set membership test
        # (which raised TypeError on the first real video post).
        raw_attrs = list(getattr(doc, "attributes", None) or [])
        doc_attrs = [type(a).__name__ for a in raw_attrs]
        entry: dict[str, Any] = {
            "type": "video" if "DocumentAttributeVideo" in doc_attrs else "file",
            "file_ref": _file_ref(doc),
            "file_id": str(getattr(doc, "id", "")),
            "dc_id": getattr(doc, "dc_id", None),
            "name": getattr(doc, "file_name", None),
            "mime": getattr(doc, "mime_type", None),
            "size": getattr(doc, "size", None),
        }
        video_attr = next((a for a in raw_attrs if type(a).__name__ == "DocumentAttributeVideo"), None)
        if video_attr is not None:
            entry["duration"] = getattr(video_attr, "duration", None)
            entry["w"] = getattr(video_attr, "w", None)
            entry["h"] = getattr(video_attr, "h", None)

        # The filename lives in DocumentAttributeFilename, NOT on
        # doc.file_name -- Telethon's Document has no such attribute, so
        # getattr(doc, "file_name") always returned None and every cached
        # attachment was nameless.
        name_attr = next((a for a in raw_attrs if type(a).__name__ == "DocumentAttributeFilename"), None)
        entry["name"] = getattr(name_attr, "file_name", None) if name_attr is not None else None

        meta.append(entry)

    voice = getattr(message, "voice", None)
    if voice is not None:
        meta.append({"type": "voice", "duration": getattr(voice, "duration", None)})

    video_note = getattr(message, "video_note", None)
    if video_note is not None:
        meta.append({"type": "video_note", "duration": getattr(video_note, "duration", None)})

    sticker = getattr(message, "sticker", None)
    if sticker is not None:
        meta.append({"type": "sticker", "emoji": getattr(sticker, "emoji", None)})

    poll = getattr(message, "poll", None)
    if poll is not None:
        meta.append({"type": "poll", "question": getattr(poll, "question", None)})

    preview = getattr(message, "web_preview", None)
    if preview is not None:
        meta.append(
            {
                "type": "link_preview",
                "url": getattr(preview, "url", None),
                "site": getattr(preview, "site_name", None),
                "title": getattr(preview, "title", None),
            }
        )

    if getattr(message, "has_protected_content", False):
        for item in meta:
            item["spoiler"] = True
    return meta


def message_to_post(
    message: Any,
    channel_id: int,
    channel_handle: str,
    channel_photo: str | None = None,
) -> dict[str, Any]:
    """Convert a Telethon Message into the posts-table row shape.

    `channel_photo` is the CHANNEL avatar (posts.photo), not the photo attached
    to this message -- the attached one is already recorded as media metadata.
    """
    text = message.message or ""
    message_url = f"https://t.me/{channel_handle}/{message.id}"

    html_out = None
    try:
        # Telethon 1.45 removed `utils._tl_message_to_html`; the supported way is
        # `telethon.extensions.html.unparse(text, entities)`. The old name was
        # wrapped in a bare `except Exception: html = None`, so the function
        # being gone produced NULL html for EVERY post and nothing was logged --
        # posts rendered as flat, unformatted text with dead links.
        from telethon.extensions import html as tl_html

        entities_for_html = getattr(message, "entities", None) or []
        if entities_for_html:
            html_out = tl_html.unparse(text, entities_for_html)
    except Exception:  # noqa: BLE001 -- formatting is best-effort, text is not
        html_out = None

    entities = [
        {
            "type": type(entity).__name__,
            "offset": getattr(entity, "offset", None),
            "length": getattr(entity, "length", None),
            # TextUrl (and Url) carry the link TARGET on the entity itself.
            # Without it the offset/length alone cannot rebuild a working link,
            # so formatting silently loses every hyperlink -- which is nearly
            # every post in a news channel. Store it now; old rows lack it and
            # are backfilled by scripts/rebuild-html.py.
            "url": getattr(entity, "url", None),
        }
        for entity in (getattr(message, "entities", None) or [])
    ]

    media = _media_metadata(message)

    # Rich Text posts carry everything in `rich_message` and leave `message`
    # and `media` empty; reading only those stored them as blank posts.
    rich = getattr(message, "rich_message", None)
    if rich is not None:
        from tgreader.ingest import rich as rich_render

        rich_html, rich_text, rich_media = rich_render.render(rich)
        if not text:
            text = rich_text
        html_out = rich_html or html_out
        media = media + rich_media

    if not text and not media:
        # Something the reader cannot show (a newer post type, a game, a
        # giveaway...). Record what it was so the UI can point to Telegram
        # instead of a bare "[no text]", and so the worker's refetch of empty
        # posts does not retry it forever.
        kind = type(message.media).__name__ if getattr(message, "media", None) else "none"
        media = [{"type": "unsupported", "kind": kind}]

    return {
        "channel_id": channel_id,
        "msg_id": message.id,
        "date": _iso(message.date),
        "edit_date": _iso(message.edit_date),
        "text": text,
        "html": html_out,
        "entities": entities,
        "media": media,
        "media_count": len(media),
        "links": extract_external_links(text, message_url),
        "views": getattr(message, "views", None),
        "forwards": getattr(message, "forwards", None),
        "grouped_id": getattr(message, "grouped_id", None),
        "reply_to_msg_id": getattr(message, "reply_to_msg_id", None),
        "post_url": message_url,
        "photo": channel_photo,
        "fingerprint": text_fingerprint(text),
    }