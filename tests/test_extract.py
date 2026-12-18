"""Tests for the pure extraction layer -- no network, no DB.

These cover the two things most likely to silently corrupt cached data:
the promo-link filter (borrowed from the digest skill's real-world list) and
duplicate normalization that feeds the noise_score rollup in Phase 4.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tgreader.ingest.extract import (  # noqa: E402
    extract_external_links,
    is_promo_link,
    normalize_for_dupes,
    text_fingerprint,
)
from tgreader.ingest.ratelimit import FloodWaitLedger, RateLimiter  # noqa: E402


class TestPromoLinkFilter:
    @pytest.mark.parametrize(
        "href",
        [
            "https://onelink.to/abc123",
            "https://donate.example.test/x",
            "https://storage.googleapis.com/istories/img/1.jpg",
            "https://example-news.test/news/123?utm_source=telegram",
            "https://example.com/a?fbclid=xyz",
                "https://t.me/example_channel",
        ],
    )
    def test_filters_boilerplate(self, href):
        assert is_promo_link(href) is True

    def test_filters_social_self_link_for_the_channel(self):
        """A bare social profile pointing at the channel itself is noise."""
        assert is_promo_link(
            "https://youtube.com/@second_example", {"second_example"}
        ) is True

    def test_keeps_another_channels_social(self):
        """Self-link detection is per-channel, not a blanket social ban."""
        assert is_promo_link(
            "https://youtube.com/@someone_else", {"second_example"}
        ) is False

    def test_keeps_the_channels_own_website(self):
        """The channel's own site is usually the most valuable link."""
        assert is_promo_link("https://example-news.test/story", {"second_example"}) is False

    @pytest.mark.parametrize(
        "href",
        [
            "https://example-news.test/news/297790",
            "https://reuters.com/world/europe/some-story",
            "https://government.ru/orders/12345",
            "https://arstechnica.com/2026/10/some-article",
        ],
    )
    def test_keeps_editorial_links(self, href):
        assert is_promo_link(href) is False


class TestExternalLinkExtraction:
    def test_dedupes_and_preserves_order(self):
        text = "Read https://example-news.test/news/1 and https://example-news.test/news/2 and again https://example-news.test/news/1"
        links = extract_external_links(text)
        assert links == ["https://example-news.test/news/1", "https://example-news.test/news/2"]

    def test_strips_trailing_punctuation(self):
        links = extract_external_links("See https://example-news.test/news/9.")
        assert links == ["https://example-news.test/news/9"]

    def test_empty_text(self):
        assert extract_external_links("") == []


class TestDuplicateNormalization:
    def test_emoji_and_urls_do_not_defeat_dedupe(self):
        original = "BREAKING: officials confirm the ceasefire https://reuters.com/x 🚨🔥"
        repost = "breaking officials confirm the ceasefire 🚨🔥 https://reuters.com/y"
        assert normalize_for_dupes(original) == normalize_for_dupes(repost)
        assert text_fingerprint(original) == text_fingerprint(repost)

    def test_genuinely_different_posts_differ(self):
        a = "Ceasefire confirmed in the north"
        b = "Central bank raises rates by 200 basis points"
        assert text_fingerprint(a) != text_fingerprint(b)

    def test_case_and_spacing_ignored(self):
        assert text_fingerprint("Hello   World") == text_fingerprint("hello world")


class TestRateLimiter:
    def test_spaces_calls_apart(self):
        slept: list[float] = []
        clock = {"now": 0.0}

        def fake_sleep(seconds):
            slept.append(seconds)
            clock["now"] += seconds

        limiter = RateLimiter(min_interval=2.0, jitter=0.0)
        for _ in range(3):
            limiter.wait(time_fn=lambda: clock["now"], sleep_fn=fake_sleep)
        # First call establishes the baseline, next two each wait ~2s.
        assert sum(slept) >= 4.0


class TestFloodWaitLedger:
    def test_persists_across_instances(self, tmp_path):
        path = tmp_path / "flood.json"
        ledger = FloodWaitLedger(path)
        ledger.record(600)
        assert path.exists()

        reloaded = FloodWaitLedger(path)
        assert reloaded.cooldown_until() > 0

    def test_corrupt_file_does_not_crash(self, tmp_path):
        path = tmp_path / "flood.json"
        path.write_text("{not json")
        assert FloodWaitLedger(path).cooldown_until() == 0.0

    def test_file_is_owner_only(self, tmp_path):
        path = tmp_path / "flood.json"
        FloodWaitLedger(path).record(60)
        assert oct(path.stat().st_mode)[-3:] == "600"


class TestConfigParsing:
    def test_env_file_parsing(self, tmp_path):
        from tgreader.config import load_config

        env = tmp_path / ".env"
        env.write_text(
            "# comment\n"
            "TELEGRAM_API_ID=123456\n"
            'TELEGRAM_API_HASH="abc123hash"\n'
            "TGREADER_TEST_CHANNELS=@durov, t.me/somechannel\n"
        )
        config = load_config(env)
        assert config.api_id == 123456
        assert config.api_hash == "abc123hash"
        assert config.test_channels == ["durov", "t.me/somechannel"]

    def test_missing_env_is_not_fatal(self, tmp_path):
        from tgreader.config import load_config

        config = load_config(tmp_path / "nonexistent.env")
        assert config.has_api_credentials is False
        assert "TELEGRAM_API_ID" in config.missing()