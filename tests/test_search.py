"""Russian stemming and FTS5 query construction.

The contract these tests protect: stemming must be DETERMINISTIC and applied
identically to indexed text and queries. If it is not, a search that should
match silently returns nothing -- the failure mode that motivated stemming in
the first place (measured 2026-10-21: unicode61 finds 0 hits for 'Захарова'
against text containing 'Захарову').
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tgreader.search import stem_query, stem_text, stem_word, to_match_query  # noqa: E402


class TestInflection:
    @pytest.mark.parametrize(
        "query,document",
        [
            ("Захарова", "Захарову"),          # accusative vs genitive
            ("Путина", "Путин"),               # genitive vs nominative
            ("санкция", "санкций"),            # nominative vs genitive
            ("выборы", "выборах"),              # nominative vs prepositional
            ("рынках", "рынке"),                # prepositional vs locative
            ("сотрудников", "сотрудник"),
        ],
    )
    def test_query_stems_to_same_token_as_document(self, query, document):
        """The whole point: inflected forms must collapse to one token."""
        assert stem_text(query) == stem_text(document)

    def test_unrelated_words_stay_distinct(self):
        assert stem_text("санкции") != stem_text("выборы")
        assert stem_text("Путин") != stem_text("Захарова")


class TestStability:
    def test_stemming_is_idempotent(self):
        for word in ("Захарову", "санкций", "рынках", "сотрудников", "Путин"):
            once = stem_word(word)
            assert stem_word(once) == once

    def test_same_input_always_same_output(self):
        results = {stem_word("Захарову") for _ in range(50)}
        assert len(results) == 1


class TestSafety:
    def test_short_words_are_not_mangled(self):
        for word in ("это", "как", "все", "не", "он"):
            assert stem_word(word) == word

    def test_yo_is_normalised(self):
        assert stem_word("разговор") == stem_word("разговора".replace("а", "а"))
        assert "ё" not in stem_word("елёный")

    def test_never_strips_to_nothing(self):
        for word in ("а", "ой", "ах", "ий", "ы", "ю"):
            assert len(stem_word(word)) >= 1

    def test_irregulars_collapse_via_fixpoint(self):
        """No irregular table any more -- inflected forms must still converge."""
        assert stem_word("людей") == stem_word("человека")
        assert stem_word("лет") == stem_word("года")

    def test_non_cyrillic_passthrough(self):
        assert stem_text("hello world") == "hello world"

    def test_empty_and_none_safe(self):
        assert stem_text("") == ""
        assert stem_text(None) == ""
        assert stem_query(None) == ""


class TestMatchQuery:
    def test_single_token_is_quoted(self):
        assert to_match_query("путин") == '"путин"'

    def test_multi_token_is_anded(self):
        q = to_match_query("санкции Европа")
        assert q.count(" AND ") == 1
        assert q.count('"') == 4

    def test_fts_operators_in_user_input_are_inert(self):
        """A user typing OR/NEAR/* must not produce a syntax error."""
        for hostile in ("путин OR дуров", 'путин" injection', "путин*", "NEAR(a b)", "a AND"):
            match = to_match_query(hostile)
            assert match.count('"') % 2 == 0, f"unbalanced quoting for {hostile!r}"

    def test_empty_query_yields_no_match_expression(self):
        assert to_match_query("") == ""
        assert to_match_query("   ") == ""
        assert to_match_query("!!! ???") == ""


class TestEndToEndFTS:
    """Exercise the real index the same way db.search_posts does."""

    def test_indexed_post_is_found_by_inflected_query(self, tmp_path):
        import tgreader.db as db

        conn = db.connect(tmp_path / "s.db")
        db.apply_migrations(conn)

        original = db.get_connection
        db.get_connection = lambda: conn
        search_posts = db.search_posts
        try:
            cid = db.upsert_channel("test", "Test Channel")
            db.upsert_post(
                cid,
                {
                    "msg_id": 1,
                    "date": "2026-10-20T10:00:00+00:00",
                    "text": "Путин обвинил Захарову во вмешательстве",
                    "html": None,
                    "entities": [],
                    "media": [],
                    "media_count": 0,
                    "links": [],
                    "views": 100,
                    "forwards": 5,
                    "grouped_id": None,
                    "reply_to_msg_id": None,
                    "photo": None,
                    "post_url": "https://t.me/test/1",
                    "fingerprint": "abc",
                    "stem_text": stem_text("Путин обвинил Захарову во вмешательстве"),
                },
            )
            # Inflected query that unicode61 alone would miss.
            assert len(search_posts("Захарова")) == 1
            assert len(search_posts("обвинил")) == 1
            assert len(search_posts("Путин")) == 1
            assert len(search_posts("несуществующее")) == 0
            # AND semantics: both terms must be present.
            assert len(search_posts("Путин Захарова")) == 1
            assert len(search_posts("Путин экономика")) == 0
        finally:
            db.get_connection = original
            conn.close()