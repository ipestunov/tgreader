"""Sanitize Telegram-formatted HTML before rendering it.

Post HTML is produced by `telethon.extensions.html.unparse` from message
entities, and the message text comes from arbitrary public channels. Rendering
it unescaped would be an XSS hole with a very wide blast radius: any channel
anyone subscribes to could run script in the reader's authenticated session.

So the HTML is re-sanitized here with a strict allowlist. It is deliberately NOT
"sanitize the HTML string we produced" -- the string is rebuilt from untrusted
input, so the output must be treated as untrusted regardless of what produced
it.

Only the formatting tags Telegram emits are allowed, plus links with a safe
scheme. Everything else (script, style, iframe, on* handlers, javascript: URLs)
is dropped.
"""

from __future__ import annotations

import nh3

# The tags telethon's html.unparse emits, plus <a> for TextUrl, plus the block
# structure of Rich Text posts (tgreader/ingest/rich.py). That renderer builds
# its markup from escaped text, but its output is still untrusted here.
ALLOWED_TAGS = {
    "strong", "em", "u", "del", "code", "pre",
    "a", "br", "blockquote", "tg-spoiler",
    # Rich Text posts
    "p", "h2", "h3", "h4", "h5", "ul", "ol", "li", "hr", "small", "cite",
    "sub", "sup", "mark", "details", "summary",
    "table", "caption", "tbody", "tr", "th", "td", "figure", "figcaption",
}

# `rel` is deliberately absent: nh3 injects it itself when link_rel is set,
# and allowing it here is a ValueError ("rel attribute is not allowed for tag
# 'a' when link_rel is set").
ALLOWED_ATTRIBUTES = {
    "a": {"href", "target"},
    "code": {"class"},
    "pre": {"class"},
    "tg-spoiler": set(),
    "ol": {"start", "reversed"},
    "th": {"colspan", "rowspan"},
    "td": {"colspan", "rowspan"},
    "details": {"open"},
    # Where app.js puts the post's N-th media item inside the text.
    "figure": {"class", "data-rich-index"},
}

# nh3 checks url_schemes for href; allowing only http/https keeps a
# `javascript:` or `data:` link from surviving in an href.
URL_SCHEMES = {"http", "https", "mailto", "tg", "tel"}


def sanitize(html: str | None) -> str | None:
    """Return post HTML safe to insert into the page, or None if empty.

    Never returns the input unchanged. If nh3 itself fails on a bad
    configuration, that is logged loudly rather than swallowed: a blanket
    except here previously turned "attributes passed as a list instead of a
    set" into "every post renders as bare text", which looks like a missing
    feature rather than a crash. Raising on a config error keeps it debuggable;
    the fallback for malformed *input* is still None.
    """
    if not html:
        return None
    cleaned = nh3.clean(
        html,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRIBUTES,
        url_schemes=URL_SCHEMES,
        strip_comments=True,
        link_rel="noopener noreferrer nofollow",
    )
    return cleaned or None


def sanitize_for_display(html: str | None, fallback_text: str | None = None) -> str | None:
    """Sanitize, or return None so the template shows `fallback_text`."""
    cleaned = sanitize(html)
    if cleaned:
        return cleaned
    return None