"""Layout reachability: a page can return 200 and still show nothing.

`/add`, `/health` and `/manage` rendered their panels and tables directly into
the feed column, which was a flex column with no overflow. Inside a fixed-height
grid row that content simply extended past the bottom edge and was unreachable
-- the page loaded, the markup was all there, and the user saw an empty panel.

These tests pin the *structure* rather than trusting a 200.
"""

import pathlib
import re

import pytest

from tgreader.web import app as web

CSS = (pathlib.Path(web.__file__).parent / "static" / "app.css").read_text()

SETTINGS_PAGES = ["/manage", "/add", "/health", "/diagnostics"]


def _rule(css: str, selector: str) -> str:
    """Extract the declaration block for an exact selector."""
    match = re.search(rf"(?m)^{re.escape(selector)}\s*\{{([^}}]*)\}}", css)
    assert match, f"selector {selector} not found in app.css"
    return match.group(1)


class TestFeedColumnScrolls:
    def test_col_feed_is_a_scroll_container(self):
        """The regression itself: without overflow-y the settings pages are
        unreachable inside the 100vh grid row."""
        block = _rule(CSS, ".col-feed")
        assert re.search(r"overflow-y:\s*auto", block), (
            ".col-feed must scroll, or content rendered directly in it "
            "(panels, tables) overflows the fixed-height grid row and cannot "
            "be reached"
        )

    def test_col_feed_can_shrink(self):
        """min-height:0 lets the flex child shrink below its content height;
        without it the column grows past the grid row instead of scrolling."""
        block = _rule(CSS, ".col-feed")
        assert re.search(r"min-height:\s*0", block)


class TestSettingsPagesRenderContent:
    @pytest.mark.parametrize("path", SETTINGS_PAGES)
    def test_page_has_visible_content(self, client, auth, seed, path):
        seed()
        body = client.get(path, headers=auth).text
        # A heading and at least one panel/section: the thing the user came for.
        assert "<h1>" in body, f"{path} rendered no heading"
        # A content section. /health hides its table until stats exist, so accept
        # any of the real content containers rather than requiring a table.
        assert any(marker in body for marker in
                   ('class="panel"', 'class="table"', "<table", "<ul", "<form",
                    'class="empty"')), (
            f"{path} rendered no content section"
        )

    def test_add_page_has_a_usable_input(self, client, auth):
        """The reported symptom was 'no input for handle' -- the explanatory
        paragraph was visible while the input sat below the fold."""
        body = client.get("/add", headers=auth).text
        assert 'id="add-form"' in body
        assert 'id="handle"' in body
        assert 'name="handle"' in body
        assert 'type="text"' in body

    def test_settings_pages_share_a_tab_strip(self, client, auth):
        for path in SETTINGS_PAGES:
            body = client.get(path, headers=auth).text
            assert 'class="tabs"' in body, f"{path} has no tab strip"
            # Every section must be reachable from the strip.
            for href in ("/manage", "/add", "/health", "/diagnostics"):
                assert f'href="{href}"' in body, f"{path} does not link to {href}"


class TestDiagnostics:
    def test_page_renders(self, client, auth, seed):
        seed()
        body = client.get("/diagnostics", headers=auth).text
        assert "Diagnostics" in body
        assert "vital-num" in body

    def test_json_endpoint_reports_cache_and_worker(self, client, auth, seed):
        seed()
        data = client.get("/api/diagnostics", headers=auth).json()
        assert "cache" in data and "total_bytes" in data["cache"]
        assert "cap_bytes" in data["cache"]
        assert data["cache"]["total_bytes"] <= data["cache"]["cap_bytes"] * 4
        assert "worker" in data and "alive" in data["worker"]
        assert "channels" in data and isinstance(data["channels"], list)

    def test_report_is_cheap(self, client, auth):
        """Diagnostics must not do anything slow -- no Telegram calls."""
        import time
        start = time.monotonic()
        client.get("/api/diagnostics", headers=auth)
        assert time.monotonic() - start < 2.0


class TestChannelView:
    """A nav click on a channel reads it like a folder or tag does; the
    controls that used to sit on that page are on the Settings card."""

    def test_nav_opens_the_channel_feed(self, client, auth, seed):
        seed()
        body = client.get("/", headers=auth).text
        assert 'href="/?channel=example_channel"' in body
        assert 'href="/channel/example_channel"' not in body

    def test_channel_feed_has_reader_and_settings_link(self, client, auth, seed):
        seed()
        body = client.get("/?channel=example_channel", headers=auth).text
        assert "is-system" not in body                      # 3-column reading shell
        assert 'class="nav-item nav-channel is-active"' in body
        assert "Example Channel" in body and "data-autoload=" in body
        assert 'href="/manage/channel/example_channel"' in body
        # No management controls in the reading view.
        assert "Suggest classification" not in body
        assert 'class="chip' not in body and "data-star=" not in body

    def test_card_is_a_full_width_settings_page(self, client, auth, seed):
        seed()
        body = client.get("/manage/channel/example_channel", headers=auth).text
        assert "is-system" in body
        assert 'class="tab is-active" href="/manage"' in body
        assert "@example_channel" in body
        for control in ('data-favorite="example_channel"', "data-read-all=", "Suggest classification",
                        "data-newtag", 'data-create="folder"'):
            assert control in body, control
        assert 'href="/?channel=example_channel"' in body   # back to reading

    def test_old_channel_url_redirects_to_card(self, client, auth, seed):
        seed()
        res = client.get("/channel/example_channel", headers=auth, follow_redirects=False)
        assert res.status_code == 303
        assert res.headers["location"] == "/manage/channel/example_channel"

    def test_settings_list_links_to_cards(self, client, auth, seed):
        seed()
        body = client.get("/manage", headers=auth).text
        assert 'href="/manage/channel/example_channel"' in body
