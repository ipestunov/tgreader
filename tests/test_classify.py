"""Auto-classification: signal extraction, boilerplate detection, suggestions.

The signal choice here was validated against the real corpus, and the first
version was wrong: it ranked hashtags and linked domains, but Russian news
channels use neither (@example_channel: 0 hashtags, 3/200 posts with links;
@second_example: zero of both), so the feature returned nothing. These tests
lock in the replacement -- document-frequency vocabulary -- and the boilerplate
detection that stops channel footers from dominating it.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tgreader.classify import (  # noqa: E402
    MIN_POSTS,
    detect_boilerplate,
    extract_signals,
    suggest_for_channel,
)


def post(text: str, links: list[str] | None = None) -> dict:
    import json

    return {"text": text, "links": json.dumps(links or [])}


class TestBoilerplate:
    def test_detects_repeated_footer(self):
        footer = "Поддержать редакцию · Купить книгу"
        posts = [post(f"Новость номер {i} о переговорах.\n{footer}") for i in range(12)]
        found = detect_boilerplate(posts)
        assert any("поддержать" in line for line in found)

    def test_does_not_flag_unique_lines(self):
        posts = [post(f"Уникальная новость номер {i} про выборы") for i in range(12)]
        assert detect_boilerplate(posts) == set()

    def test_footer_words_do_not_become_keywords(self):
        """The regression: footer words outranked real topics."""
        footer = "Купить задонатить написать редакции"
        posts = [
            post(f"Санкции против России обсуждают в парламенте. Случай {i}.\n{footer}")
            for i in range(12)
        ]
        evidence = extract_signals(posts)
        words = [w for w, _ in evidence.keywords]
        assert "купить" not in words
        assert "задонатить" not in words
        assert any("санкц" in w or "санкции" in w for w in words)

    def test_empty_corpus_is_safe(self):
        assert detect_boilerplate([]) == set()


class TestSignalExtraction:
    def test_no_hashtags_or_links_still_yields_keywords(self):
        """The real Russian-news case: prose only, no hashtags, no links."""
        posts = [
            post(f"Власти сообщили об ударах по энергетике в регионе {i}")
            for i in range(10)
        ]
        evidence = extract_signals(posts)
        assert evidence.keywords, "vocabulary signal must work without hashtags/links"
        assert evidence.hashtags == []
        assert evidence.domains == []

    def test_document_frequency_not_raw_count(self):
        """One word repeated 50x in ONE post is not a topic; spread across
        posts is. Raw term count would rank them backwards."""
        spam = post("выборы " * 50 + "одна новость")
        spread = [post(f"выборы обсуждают наблюдатели {i}") for i in range(10)]
        evidence = extract_signals([spam, *spread])
        ranked = dict((w, c) for w, c in evidence.keywords)
        assert ranked.get("выборы", 0) >= 10

    def test_channel_self_reference_filtered(self):
        posts = [post(f"Example Channel публикует расследование номер {i}") for i in range(10)]
        evidence = extract_signals(posts, channel_title="Example Channel", channel_handle="example_channel")
        words = [w.lower() for w, _ in evidence.keywords]
        assert "insider" not in words

    def test_stopwords_excluded(self):
        posts = [post(f"Сообщил что также будет работать в рамках {i}") for i in range(10)]
        words = [w for w, _ in extract_signals(posts).keywords]
        for stop in ("сообщил", "также", "работать", "рамках"):
            assert stop not in words

    def test_platform_names_excluded(self):
        posts = [post(f"Приложение youtube telegram instagram новость {i}") for i in range(10)]
        words = [w for w, _ in extract_signals(posts).keywords]
        for platform in ("youtube", "telegram", "instagram"):
            assert platform not in words

    def test_months_excluded(self):
        posts = [post(f"Итоги за октября день {i} подведены") for i in range(10)]
        words = [w for w, _ in extract_signals(posts).keywords]
        assert "октября" not in words


class TestSuggestions:
    def test_below_minimum_posts_returns_nothing(self):
        """Thin evidence must produce no suggestion, not a guess."""
        assert suggest_for_channel([post("одна новость")] * (MIN_POSTS - 1)) == []

    def test_topical_channel_yields_tag_suggestions(self):
        posts = [
            post(f"Санкции против России усиливают давление. Случай {i}")
            for i in range(15)
        ]
        suggestions = suggest_for_channel(posts)
        assert suggestions, "a topical channel must produce suggestions"
        assert all(s.kind in ("tag", "folder") for s in suggestions)
        assert all(0 < s.confidence <= 1.0 for s in suggestions)

    def test_confidence_is_capped(self):
        posts = [post("санкции " * 5) for _ in range(20)]
        for s in suggest_for_channel(posts):
            assert s.confidence <= 0.9, "a suggestion is evidence, never certainty"

    def test_existing_tag_marked_not_new(self):
        posts = [post(f"Санкции против России случай {i}") for i in range(15)]
        existing = {s.value for s in suggest_for_channel(posts)}
        assert existing
        again = suggest_for_channel(posts, existing_tag_slugs=existing)
        assert all(not s.is_new_tag for s in again if s.kind == "tag")

    def test_slugs_are_url_safe(self):
        import re

        posts = [post(f"Санкции, против России! {i}") for i in range(15)]
        for s in suggest_for_channel(posts):
            assert re.fullmatch(r"[\w\u0400-\u04FF-]+", s.value), s.value

    def test_no_duplicate_slugs(self):
        posts = [post(f"Санкции санкция санкциями случай {i}") for i in range(15)]
        slugs = [s.value for s in suggest_for_channel(posts)]
        assert len(slugs) == len(set(slugs))

    def test_sorted_by_confidence_desc(self):
        posts = [
            post(f"Санкции против России. Украина выборы случай {i}")
            for i in range(15)
        ]
        tags = [s for s in suggest_for_channel(posts) if s.kind == "tag"]
        confidences = [s.confidence for s in tags]
        assert confidences == sorted(confidences, reverse=True)

    def test_folder_only_from_consistent_domain(self):
        """Folders come from a recurring linked domain; a channel with no links
        gets no folder suggestion, which is the honest outcome."""
        no_links = [post(f"Новость про санкции {i}") for i in range(15)]
        assert not [s for s in suggest_for_channel(no_links) if s.kind == "folder"]

        with_links = [
            post(f"Новость про санкции {i}", ["https://example-news.test/news/1"])
            for i in range(15)
        ]
        folders = [s for s in suggest_for_channel(with_links) if s.kind == "folder"]
        assert folders and folders[0].value == "example-news"

class TestModelSuggestions:
    """suggest_with_model, with the chat call stubbed -- no network in tests."""

    CHANNEL = {"handle": "example_channel", "title": "Example", "about": "Independent news"}
    FOLDERS = [{"slug": "independent-media", "name": "Independent media", "channel_count": 2}]
    TAGS = [{"slug": "politics", "name": "Politics", "channel_count": 3}]

    def _posts(self, n=8):
        footer = "Поддержать редакцию: example.org/donate"
        return [post(f"Расследование о закупках номер {i}\n{footer}") for i in range(n)]

    def _run(self, reply, posts=None):
        from tgreader.classify import suggest_with_model

        captured = {}

        def fake_chat(messages, **kwargs):
            captured["kwargs"] = kwargs
            captured["messages"] = messages
            return reply

        out = suggest_with_model(self.CHANNEL, posts or self._posts(),
                                 self.FOLDERS, self.TAGS, chat=fake_chat)
        return out, captured

    def test_reuses_existing_slugs_and_marks_new(self):
        reply = ('{"folders": [{"name": "Independent media", "existing_slug": "independent-media",'
                 ' "confidence": 0.9, "reason": "Exile outlet"}],'
                 ' "tags": [{"name": "Politics", "existing_slug": "politics", "confidence": 0.8, "reason": "x"},'
                 ' {"name": "Investigations", "existing_slug": null, "confidence": 0.7, "reason": "y"}]}')
        out, _ = self._run(reply)
        by_value = {s.value: s for s in out}
        assert by_value["independent-media"].kind == "folder"
        assert by_value["independent-media"].is_new_tag is False
        assert by_value["politics"].is_new_tag is False
        assert by_value["investigations"].is_new_tag is True
        assert by_value["investigations"].label == "Investigations"
        assert all(s.source == "model" for s in out)

    def test_existing_label_named_without_slug_is_not_new(self):
        reply = '{"folders": [], "tags": [{"name": "Politics", "existing_slug": null, "confidence": 0.6}]}'
        out, _ = self._run(reply)
        assert [(s.value, s.is_new_tag, s.label) for s in out] == [("politics", False, "Politics")]

    def test_fenced_reply_and_bad_confidence_are_tolerated(self):
        reply = '```json\n{"folders": [{"name": "Tech", "confidence": "high"}], "tags": []}\n```'
        out, _ = self._run(reply)
        assert out[0].value == "tech" and out[0].confidence == 0.5

    def test_caps_and_dedupes(self):
        tags = ", ".join(f'{{"name": "Tag {i % 3}", "confidence": 0.5}}' for i in range(10))
        out, _ = self._run('{"folders": [], "tags": [' + tags + ']}')
        assert [s.value for s in out] == ["tag-0", "tag-1", "tag-2"]

    def test_prompt_strips_footers_and_lists_taxonomy(self):
        _, captured = self._run('{"folders": [], "tags": []}')
        user = captured["messages"][1]["content"]
        assert "Поддержать редакцию" not in user
        assert "Расследование о закупках" in user
        assert "slug='independent-media'" in user and "slug='politics'" in user

    def test_too_few_posts_makes_no_call(self):
        from tgreader.classify import suggest_with_model

        def boom(messages, **kwargs):
            raise AssertionError("must not call the model")

        assert suggest_with_model(self.CHANNEL, self._posts(MIN_POSTS - 1), [], [], chat=boom) == []

    def test_non_json_reply_raises(self):
        from tgreader.llm import LLMError

        with pytest.raises(LLMError):
            self._run("I cannot help with that.")

    def test_reasoning_budget_is_passed(self):
        from tgreader.classify import MODEL_MAX_TOKENS

        _, captured = self._run('{"folders": [], "tags": []}')
        assert captured["kwargs"]["max_tokens"] == MODEL_MAX_TOKENS >= 4000
