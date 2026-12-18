"""Post HTML must never be rendered raw.

Post HTML is rebuilt from text authored by arbitrary public channels. Rendering
it unescaped would let any subscribed channel run script in the reader's
authenticated session, so everything goes through tgreader/sanitize.py with a
strict allowlist.
"""

import pytest

from tgreader.sanitize import ALLOWED_TAGS, sanitize


class TestKeepsFormatting:
    def test_bold_and_italic_survive(self):
        out = sanitize("<strong>bold</strong> and <em>italic</em>")
        assert "<strong>bold</strong>" in out
        assert "<em>italic</em>" in out

    def test_links_survive_with_https(self):
        out = sanitize('<a href="https://example.com/a">click</a>')
        assert 'href="https://example.com/a"' in out

    def test_code_and_quote_survive(self):
        out = sanitize("<pre><code>x = 1</code></pre><blockquote>q</blockquote>")
        assert "<pre>" in out and "<code>" in out
        assert "<blockquote>" in out


class TestStripsDangerous:
    @pytest.mark.parametrize("payload", [
        "<script>alert(1)</script>",
        "<img src=x onerror=alert(1)>",
        "<a href='javascript:alert(1)'>x</a>",
        "<a href='data:text/html,<script>alert(1)</script>'>x</a>",
        "<iframe src='https://evil.example'></iframe>",
        "<style>body{display:none}</style>",
        "<svg onload=alert(1)>",
        "<div onclick='alert(1)'>x</div>",
        "<object data='evil.swf'></object>",
        "<form action='/steal'><input name=pw></form>",
    ])
    def test_payload_is_neutralised(self, payload):
        out = sanitize(payload)
        lowered = (out or "").lower()
        assert "script" not in lowered, payload
        assert "onerror" not in lowered, payload
        assert "onclick" not in lowered, payload
        assert "onload" not in lowered, payload
        assert "javascript:" not in lowered, payload
        assert "<iframe" not in lowered, payload
        assert "<style" not in lowered, payload

    def test_entity_encoded_script_is_not_decoded_into_live_markup(self):
        out = sanitize("&lt;script&gt;alert(1)&lt;/script&gt;")
        assert "<script" not in (out or "").lower()


class TestDegradesSafely:
    def test_none_returns_none(self):
        assert sanitize(None) is None

    def test_empty_returns_none(self):
        assert sanitize("") is None

    def test_plain_text_without_tags_is_preserved(self):
        assert sanitize("just words") == "just words"

    def test_tag_not_on_allowlist_is_stripped_but_text_kept(self):
        out = sanitize("<marquee>hello</marquee>")
        assert out is not None and "hello" in out
        assert "<marquee" not in out.lower()

    def test_allowlist_is_minimal(self):
        """A wide allowlist is how sanitizers rot. Assert the exact set."""
        assert ALLOWED_TAGS == {
            "strong", "em", "u", "del", "code", "pre",
            "a", "br", "blockquote", "tg-spoiler",
            # Rich Text post structure (tgreader/ingest/rich.py)
            "p", "h2", "h3", "h4", "h5", "ul", "ol", "li", "hr", "small", "cite",
            "sub", "sup", "mark", "details", "summary",
            "table", "caption", "tbody", "tr", "th", "td", "figure", "figcaption",
        }

    def test_rich_attributes_cannot_carry_script(self):
        out = sanitize('<figure class="rich-media" data-rich-index="0" onclick="x()" data-x="1"'
                       ' style="color:red"></figure><td colspan="2" onmouseover="x()">t</td>'
                       '<a href="javascript:alert(1)">j</a><a href="tel:+100">ok</a>')
        assert 'data-rich-index="0"' in out and "onclick" not in out and "data-x" not in out
        assert "style" not in out and "onmouseover" not in out
        assert "javascript" not in out and 'href="tel:+100"' in out