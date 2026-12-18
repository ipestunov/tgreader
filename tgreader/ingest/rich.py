"""Render Telegram Rich Text posts (``Message.rich_message``) to HTML and text.

A Rich Text post has no ``message`` text and no ``media``: everything lives in
``rich_message``, a list of Instant-View-style ``PageBlock`` objects plus the
photos and documents they refer to by id. The extractor used to read only
text and media, so every such post was stored empty and shown as "[no text]".

This module is pure -- no Telegram calls -- so it can be tested with
hand-built TL objects. It returns:

- ``html``: markup built from escaped text and a fixed set of tags. It still
  goes through ``sanitize.py`` before rendering like every other post.
- ``text``: plain text, for the feed preview, search and duplicate detection.
- ``media``: one item per photo/video/audio block, in reading order, in the
  same shape as ``extract._media_metadata`` plus ``"rich": True`` and the
  Telegram id, so the media cache and the downloader handle them like any
  other attachment. The HTML marks each block's place with
  ``<figure class="rich-media" data-rich-index="N">``; app.js moves the
  matching media figure there, so photos appear inline rather than after the
  text.

Unknown block and text types (Telegram keeps adding them) degrade to their
``text``/``blocks``/``texts`` attributes rather than vanishing.
"""

from __future__ import annotations

from datetime import datetime, timezone
from html import escape
from typing import Any

# Heading levels: the reader title is the page's <h1>, so post headings start
# at <h2>.
_HEADINGS = {
    "PageBlockTitle": "h2", "PageBlockHeader": "h2", "PageBlockHeading1": "h2",
    "PageBlockSubheader": "h3", "PageBlockHeading2": "h3",
    "PageBlockHeading3": "h4",
    "PageBlockHeading4": "h5", "PageBlockHeading5": "h5", "PageBlockHeading6": "h5",
}

_INLINE_TAGS = {
    "TextBold": "strong", "TextItalic": "em", "TextUnderline": "u", "TextStrike": "del",
    "TextFixed": "code", "TextSubscript": "sub", "TextSuperscript": "sup",
    "TextMarked": "mark", "TextSpoiler": "tg-spoiler",
}

# Rich text types whose inner text is shown as-is (entities with no markup here).
_PLAIN_WRAPPERS = {
    "TextHashtag", "TextCashtag", "TextBotCommand", "TextBankCard", "TextMentionName",
    "TextAnchor", "TextDate", "TextDiff", "TextButton",
}


def _name(obj: Any) -> str:
    return type(obj).__name__


def _attr_url(value: str | None) -> str:
    return escape(value or "", quote=True)


class _Renderer:
    def __init__(self, rich: Any):
        self.photos = {getattr(p, "id", None): p for p in getattr(rich, "photos", None) or []}
        self.documents = {getattr(d, "id", None): d for d in getattr(rich, "documents", None) or []}
        self.media: list[dict[str, Any]] = []
        self._index: dict[tuple[str, int], int] = {}

    # ------------------------------------------------------------ rich text
    def text(self, t: Any) -> tuple[str, str]:
        """(html, plain) for a RichText node."""
        if t is None:
            return "", ""
        if isinstance(t, str):
            return escape(t), t
        n = _name(t)
        if n == "TextEmpty" or n == "TextImage":
            return "", ""
        if n == "TextPlain":
            raw = getattr(t, "text", "") or ""
            return escape(raw), raw
        if n == "TextConcat":
            parts = [self.text(x) for x in getattr(t, "texts", None) or []]
            return "".join(h for h, _ in parts), "".join(p for _, p in parts)
        if n == "TextCustomEmoji":
            alt = getattr(t, "alt", "") or ""
            return escape(alt), alt
        if n == "TextMath":
            src = getattr(t, "source", "") or ""
            return f"<code>{escape(src)}</code>", src

        inner_h, inner_p = self.text(getattr(t, "text", None))
        if n in _INLINE_TAGS:
            tag = _INLINE_TAGS[n]
            return f"<{tag}>{inner_h}</{tag}>", inner_p
        if n == "TextUrl":
            return f'<a href="{_attr_url(getattr(t, "url", None))}">{inner_h}</a>', inner_p
        if n == "TextEmail":
            return f'<a href="mailto:{_attr_url(getattr(t, "email", None))}">{inner_h}</a>', inner_p
        if n == "TextPhone":
            return f'<a href="tel:{_attr_url(getattr(t, "phone", None))}">{inner_h}</a>', inner_p
        if n == "TextAutoUrl":
            href = inner_p if inner_p.startswith(("http://", "https://")) else f"https://{inner_p}"
            return f'<a href="{_attr_url(href)}">{inner_h}</a>', inner_p
        if n == "TextAutoEmail":
            return f'<a href="mailto:{_attr_url(inner_p)}">{inner_h}</a>', inner_p
        if n == "TextAutoPhone":
            return f'<a href="tel:{_attr_url(inner_p)}">{inner_h}</a>', inner_p
        if n == "TextMention" and inner_p.startswith("@"):
            return f'<a href="https://t.me/{_attr_url(inner_p[1:])}">{inner_h}</a>', inner_p
        if n in _PLAIN_WRAPPERS or n == "TextMention":
            return inner_h, inner_p
        # Unknown type: whatever text it carries, unformatted.
        if hasattr(t, "texts"):
            parts = [self.text(x) for x in t.texts or []]
            return "".join(h for h, _ in parts), "".join(p for _, p in parts)
        return inner_h, inner_p

    def caption(self, cap: Any) -> tuple[str, str]:
        """PageCaption(text, credit) -> (figcaption inner html, plain)."""
        if cap is None:
            return "", ""
        h, p = self.text(getattr(cap, "text", None))
        ch, cp = self.text(getattr(cap, "credit", None))
        if ch:
            h = f"{h} <cite>{ch}</cite>" if h else f"<cite>{ch}</cite>"
            p = f"{p} {cp}".strip()
        return h, p

    # ---------------------------------------------------------------- media
    def _media_slot(self, kind: str, tg_id: int, item: dict[str, Any]) -> int:
        key = (kind, tg_id)
        if key not in self._index:
            self._index[key] = len(self.media)
            self.media.append(item)
        return self._index[key]

    def photo(self, photo_id: int, caption: Any, spoiler: bool = False) -> tuple[str, str]:
        photo = self.photos.get(photo_id)
        item = {"type": "photo", "rich": True, "photo_id": str(photo_id),
                "dc_id": getattr(photo, "dc_id", None)}
        if spoiler:
            item["spoiler"] = True
        return self._figure(self._media_slot("photo", photo_id, item), caption)

    def document(self, doc_id: int, caption: Any, kind: str | None = None) -> tuple[str, str]:
        doc = self.documents.get(doc_id)
        attrs = list(getattr(doc, "attributes", None) or [])
        names = [_name(a) for a in attrs]
        mime = getattr(doc, "mime_type", None) or ""
        if kind is None:
            if "DocumentAttributeVideo" in names or mime.startswith("video/"):
                kind = "video"
            elif "DocumentAttributeAudio" in names or mime.startswith("audio/"):
                kind = "audio"
        filename = next((getattr(a, "file_name", None) for a in attrs
                         if _name(a) == "DocumentAttributeFilename"), None)
        if kind not in ("video", "audio"):
            # The reader has no inline player for arbitrary files; name it and
            # let "Open in Telegram" do the rest.
            label = filename or "attachment"
            cap_h, cap_p = self.caption(caption)
            return (f"<p>📎 {escape(label)}{' — ' + cap_h if cap_h else ''}</p>",
                    f"[{label}] {cap_p}".strip())
        item: dict[str, Any] = {"type": kind, "rich": True, "document_id": str(doc_id),
                                "mime": mime or None, "size": getattr(doc, "size", None),
                                "name": filename}
        video = next((a for a in attrs if _name(a) == "DocumentAttributeVideo"), None)
        if video is not None:
            item.update(duration=getattr(video, "duration", None),
                        w=getattr(video, "w", None), h=getattr(video, "h", None))
        return self._figure(self._media_slot("document", doc_id, item), caption)

    def _figure(self, index: int, caption: Any) -> tuple[str, str]:
        cap_h, cap_p = self.caption(caption)
        figcap = f"<figcaption>{cap_h}</figcaption>" if cap_h else ""
        return f'<figure class="rich-media" data-rich-index="{index}">{figcap}</figure>', cap_p

    # --------------------------------------------------------------- blocks
    def blocks(self, blocks: Any) -> tuple[str, list[str]]:
        html_parts: list[str] = []
        plain: list[str] = []
        for block in blocks or []:
            h, p = self.block(block)
            if h:
                html_parts.append(h)
            if p.strip():
                plain.append(p.strip())
        return "".join(html_parts), plain

    def block(self, b: Any) -> tuple[str, str]:  # noqa: C901 -- one branch per block type
        n = _name(b)
        if n in _HEADINGS:
            h, p = self.text(b.text)
            return (f"<{_HEADINGS[n]}>{h}</{_HEADINGS[n]}>" if h else ""), p
        if n == "PageBlockParagraph":
            h, p = self.text(b.text)
            return (f"<p>{h}</p>" if h else ""), p
        if n in ("PageBlockSubtitle", "PageBlockKicker"):
            h, p = self.text(b.text)
            tag = "em" if n == "PageBlockSubtitle" else "small"
            return (f"<p><{tag}>{h}</{tag}></p>" if h else ""), p
        if n == "PageBlockFooter":
            h, p = self.text(b.text)
            return (f"<p><small>{h}</small></p>" if h else ""), p
        if n == "PageBlockAuthorDate":
            h, p = self.text(b.author)
            when = getattr(b, "published_date", None)
            if when:
                day = datetime.fromtimestamp(int(when), timezone.utc).strftime("%Y-%m-%d")
                h, p = (f"{h} · {day}", f"{p} · {day}") if h else (day, day)
            return (f"<p><small>{h}</small></p>" if h else ""), p
        if n == "PageBlockPreformatted":
            h, p = self.text(b.text)
            lang = getattr(b, "language", "") or ""
            cls = f' class="language-{escape(lang, quote=True)}"' if lang else ""
            return f"<pre><code{cls}>{h}</code></pre>", p
        if n == "PageBlockMath":
            src = getattr(b, "source", "") or ""
            return f"<pre><code>{escape(src)}</code></pre>", src
        if n == "PageBlockDivider":
            return "<hr>", ""
        if n == "PageBlockAnchor":
            return "", ""
        if n in ("PageBlockList", "PageBlockOrderedList"):
            return self.list_block(b, ordered=n == "PageBlockOrderedList")
        if n in ("PageBlockBlockquote", "PageBlockPullquote"):
            h, p = self.text(b.text)
            ch, cp = self.text(getattr(b, "caption", None))
            cite = f"<br><cite>{ch}</cite>" if ch else ""
            return f"<blockquote>{h}{cite}</blockquote>", f"{p}\n{cp}".strip()
        if n == "PageBlockBlockquoteBlocks":
            h, p = self.blocks(b.blocks)
            ch, cp = self.caption(getattr(b, "caption", None))
            cite = f"<cite>{ch}</cite>" if ch else ""
            return f"<blockquote>{h}{cite}</blockquote>", "\n\n".join([*p, cp]).strip()
        if n == "PageBlockDetails":
            th, tp = self.text(b.title)
            h, p = self.blocks(b.blocks)
            opened = " open" if getattr(b, "open", False) else ""
            return (f"<details{opened}><summary>{th or 'Details'}</summary>{h}</details>",
                    "\n\n".join([tp, *p]).strip())
        if n == "PageBlockThinking":
            h, p = self.text(b.text)
            return f"<details><summary>Thinking</summary><p>{h}</p></details>", p
        if n == "PageBlockTable":
            return self.table(b)
        if n == "PageBlockPhoto":
            return self.photo(b.photo_id, getattr(b, "caption", None), bool(getattr(b, "spoiler", False)))
        if n == "PageBlockVideo":
            return self.document(b.video_id, getattr(b, "caption", None), kind="video")
        if n == "PageBlockAudio":
            return self.document(b.audio_id, getattr(b, "caption", None), kind="audio")
        if n == "PageBlockDocument":
            return self.document(b.document_id, getattr(b, "caption", None))
        if n in ("PageBlockCollage", "PageBlockSlideshow"):
            h, p = self.blocks(b.items)
            ch, cp = self.caption(getattr(b, "caption", None))
            return h + (f"<p><small>{ch}</small></p>" if ch else ""), "\n\n".join([*p, cp]).strip()
        if n == "PageBlockCover":
            return self.block(b.cover)
        if n == "PageBlockEmbed":
            # Never render `html`: it is arbitrary third-party markup.
            url = getattr(b, "url", None)
            ch, cp = self.caption(getattr(b, "caption", None))
            if not url:
                return (f"<p><small>{ch}</small></p>" if ch else ""), cp
            return (f'<p>🔗 <a href="{_attr_url(url)}">{escape(url)}</a>'
                    f"{'<br><small>' + ch + '</small>' if ch else ''}</p>"), f"{url} {cp}".strip()
        if n == "PageBlockEmbedPost":
            h, p = self.blocks(getattr(b, "blocks", None))
            author = escape(getattr(b, "author", "") or "")
            url = getattr(b, "url", None)
            link = f' — <a href="{_attr_url(url)}">{escape(url)}</a>' if url else ""
            return (f"<blockquote>{h}<cite>{author}{link}</cite></blockquote>",
                    "\n\n".join([*p, getattr(b, "author", "") or ""]).strip())
        if n == "PageBlockChannel":
            chat = getattr(b, "channel", None)
            title = getattr(chat, "title", None) or "Channel"
            user = getattr(chat, "username", None)
            if user:
                return (f'<p>📣 <a href="https://t.me/{_attr_url(user)}">{escape(title)}</a></p>', title)
            return f"<p>📣 {escape(title)}</p>", title
        if n == "PageBlockMap":
            geo = getattr(b, "geo", None)
            lat, lon = getattr(geo, "lat", None), getattr(geo, "long", None)
            ch, cp = self.caption(getattr(b, "caption", None))
            if lat is None or lon is None:
                return (f"<p>📍 {ch}</p>" if ch else ""), cp
            url = f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}"
            return f'<p>📍 <a href="{_attr_url(url)}">{ch or "Map"}</a></p>', cp or "Map"
        if n == "PageBlockButtonRow":
            links = []
            plain = []
            for button in getattr(b, "buttons", None) or []:
                h, p = self.text(getattr(button, "text", None))
                url = getattr(getattr(button, "type", None), "url", None)
                links.append(f'<a href="{_attr_url(url)}">{h}</a>' if url else h)
                plain.append(p)
            return (f"<p>{' · '.join(x for x in links if x)}</p>" if links else ""), " · ".join(plain)
        if n == "PageBlockRelatedArticles":
            th, tp = self.text(getattr(b, "title", None))
            items = []
            for art in getattr(b, "articles", None) or []:
                title = getattr(art, "title", None) or getattr(art, "url", "")
                items.append(f'<li><a href="{_attr_url(art.url)}">{escape(title)}</a></li>')
            head = f"<h4>{th}</h4>" if th else ""
            return (head + f"<ul>{''.join(items)}</ul>" if items else head), tp

        # PageBlockUnsupported and anything newer than this code: keep its words.
        if hasattr(b, "blocks"):
            h, p = self.blocks(b.blocks)
            return h, "\n\n".join(p)
        if hasattr(b, "text"):
            h, p = self.text(b.text)
            return (f"<p>{h}</p>" if h else ""), p
        return "", ""

    def list_block(self, b: Any, ordered: bool) -> tuple[str, str]:
        items_html: list[str] = []
        items_plain: list[str] = []
        for i, item in enumerate(getattr(b, "items", None) or [], 1):
            if hasattr(item, "blocks"):
                h, plist = self.blocks(item.blocks)
                p = " ".join(plist)
            else:
                h, p = self.text(getattr(item, "text", None))
            if getattr(item, "checkbox", False):
                box = "☑ " if getattr(item, "checked", False) else "☐ "
                h, p = box + h, box + p
            items_html.append(f"<li>{h}</li>")
            num = getattr(item, "num", None) or (f"{i}." if ordered else "•")
            items_plain.append(f"{num} {p}")
        if not ordered:
            return f"<ul>{''.join(items_html)}</ul>", "\n".join(items_plain)
        attrs = ""
        start = getattr(b, "start", None)
        if start:
            attrs += f' start="{int(start)}"'
        if getattr(b, "reversed", False):
            attrs += " reversed"
        return f"<ol{attrs}>{''.join(items_html)}</ol>", "\n".join(items_plain)

    def table(self, b: Any) -> tuple[str, str]:
        th, tp = self.text(getattr(b, "title", None))
        rows_html: list[str] = []
        rows_plain: list[str] = []
        for row in getattr(b, "rows", None) or []:
            cells_html, cells_plain = [], []
            for cell in getattr(row, "cells", None) or []:
                h, p = self.text(getattr(cell, "text", None))
                tag = "th" if getattr(cell, "header", False) else "td"
                span = ""
                if (getattr(cell, "colspan", None) or 1) > 1:
                    span += f' colspan="{int(cell.colspan)}"'
                if (getattr(cell, "rowspan", None) or 1) > 1:
                    span += f' rowspan="{int(cell.rowspan)}"'
                cells_html.append(f"<{tag}{span}>{h}</{tag}>")
                cells_plain.append(p)
            rows_html.append(f"<tr>{''.join(cells_html)}</tr>")
            rows_plain.append(" | ".join(cells_plain))
        caption = f"<caption>{th}</caption>" if th else ""
        return (f"<table>{caption}<tbody>{''.join(rows_html)}</tbody></table>",
                "\n".join([tp, *rows_plain]).strip())


def render(rich: Any) -> tuple[str, str, list[dict[str, Any]]]:
    """(html, plain text, media items) for a RichMessage."""
    r = _Renderer(rich)
    html, plain = r.blocks(getattr(rich, "blocks", None))
    if getattr(rich, "part", False):
        # Only a preview arrived and fetching the rest failed (see the worker).
        html += "<p><em>This post continues in Telegram.</em></p>"
    return html, "\n\n".join(plain), r.media


def find_object(rich: Any, item: dict[str, Any]) -> Any | None:
    """The Photo/Document a stored rich media item refers to, on a live message."""
    if rich is None:
        return None
    if item.get("photo_id"):
        want, pool = int(item["photo_id"]), getattr(rich, "photos", None) or []
    elif item.get("document_id"):
        want, pool = int(item["document_id"]), getattr(rich, "documents", None) or []
    else:
        return None
    return next((obj for obj in pool if getattr(obj, "id", None) == want), None)
