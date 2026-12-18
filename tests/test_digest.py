"""Digest selection rules, fallback render, storage idempotency.

Selection is the part worth testing hard: the promise the channel card in the
UI makes is that every post of a ♥ channel lands in the digest, and everything
else only if it beats its own channel's median views, carries a link, or
matches a keyword. No test here touches Telegram or a real model.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tgreader.db as db  # noqa: E402
import tgreader.digest as digest  # noqa: E402
import tgreader.llm as llm  # noqa: E402
from tgreader.config import Config  # noqa: E402
from tgreader.search import stem_text  # noqa: E402

WINDOW_END = "2026-12-10T16:00:00+00:00"
WINDOW_START = "2026-12-09T16:00:00+00:00"
RUN_DATE = "2026-12-10"


@pytest.fixture()
def ddb(tmp_path):
    with db.use_database(tmp_path / "digest.db") as conn:
        db.apply_migrations(conn)
        yield conn


def _config(**over) -> Config:
    base: dict[str, Any] = dict(api_id=None, api_hash=None, phone=None, database_url=None,
                               session_path=Path("/tmp/nonexistent.session"))
    base.update(over)
    return Config(**base)


def _count(sql: str) -> int:
    row = db.get_connection().execute(sql).fetchone()
    return int(row["c"]) if row is not None else -1


def _post(msg_id: int, text: str, *, views: int = 100, links=None,
          fingerprint: str | None = None, date: str | None = None) -> dict:
    return {
        "msg_id": msg_id,
        "date": date or f"2026-12-10T10:{msg_id % 60:02d}:00+00:00",
        "edit_date": None, "text": text, "html": None, "entities": [], "media": [],
        "media_count": 0, "links": links or [], "views": views, "forwards": 0,
        "grouped_id": None, "reply_to_msg_id": None, "photo": None,
        "post_url": f"https://t.me/example_channel/{msg_id}",
        "fingerprint": fingerprint or f"fp{msg_id}",
        "stem_text": stem_text(text),
    }


def _channel(handle: str, title: str | None = None, *, starred: bool = False,
             muted: bool = False, status: str | None = None) -> int:
    cid = db.upsert_channel(handle, title or handle)
    if starred:
        db.set_favorite(handle, True)
    if muted or status:
        with db.transaction() as conn:
            if muted:
                conn.execute("update channels set muted = 1 where id = ?", (cid,))
            if status:
                conn.execute("update channels set status = ? where id = ?", (status, cid))
    return cid


class TestWindow:
    def test_window_bounds_anchored(self):
        start, end = digest.window_bounds(RUN_DATE, 16)
        assert start == WINDOW_START
        assert end == WINDOW_END


class TestSelection:
    def test_every_starred_post_is_included(self, ddb):
        """The UI's promise: a ♥ channel's every post, however quiet."""
        cid = _channel("example_starred", starred=True)
        for i in range(1, 13):
            db.upsert_post(cid, _post(i, f"пост номер {i}", views=i))
        picks = digest.select_posts(WINDOW_START, WINDOW_END)
        assert len(picks) == 12
        assert all(p["reason"] == "starred" for p in picks)

    def test_noisy_channel_is_capped(self, ddb):
        """40 posts at the channel's own median -> only the top few make it."""
        cid = _channel("example_noise")
        for i in range(1, 41):
            db.upsert_post(cid, _post(i, f"шумный пост {i}", views=i))
        picks = digest.select_posts(WINDOW_START, WINDOW_END)
        assert len(picks) == digest.MAX_PER_CHANNEL
        assert {p["reason"] for p in picks} == {"high_score"}
        # Highest views win: 40, 39, 38 over the median of ~20.
        assert sorted(p["views"] for p in picks) == [38, 39, 40]

    def test_link_and_keyword_beat_low_views(self, ddb):
        """Views below the median still qualify with a link or a keyword."""
        cid = _channel("example_quiet")
        db.upsert_post(cid, _post(1, "санкции объявили новый пакет", views=1))
        db.upsert_post(cid, _post(2, "обычная заметка без сигналов", views=1))
        db.upsert_post(cid, _post(3, "запись с внешней ссылкой", views=1,
                                  links=["https://example.test/story"]))
        picks = digest.select_posts(WINDOW_START, WINDOW_END, keywords=["санкции"])
        by_msg = {p["msg_id"]: p["reason"] for p in picks}
        assert by_msg == {1: "keyword", 3: "has_link"}

    def test_muted_and_paused_never_selected(self, ddb):
        muted = _channel("example_muted", muted=True)
        paused = _channel("example_paused", status="paused")
        for cid in (muted, paused):
            db.upsert_post(cid, _post(1, "пост с ссылкой", views=10_000,
                                      links=["https://example.test/x"]))
        assert digest.select_posts(WINDOW_START, WINDOW_END) == []

    def test_duplicate_fingerprint_keeps_newest(self, ddb):
        """A repost of an already-picked post is not a second story."""
        cid = _channel("example_repost")
        # Fillers give the channel a median (a 2-post channel has no bar: see
        # min_samples). All at the same views, so none is ever above it.
        for i in range(10, 15):
            db.upsert_post(cid, _post(i, f"фоновой пост {i}", views=10))
        db.upsert_post(cid, _post(1, "важная новость", views=100,
                                  fingerprint="dup", date="2026-12-10T12:00:00+00:00"))
        db.upsert_post(cid, _post(2, "важная новость (повтор)", views=90,
                                  fingerprint="dup", date="2026-12-10T09:00:00+00:00"))
        picks = digest.select_posts(WINDOW_START, WINDOW_END)
        assert [p["msg_id"] for p in picks] == [1]

    def test_global_cap_binds_across_channels(self, ddb):
        for n in range(12):
            cid = _channel(f"example_ch{n}")
            for i in range(1, 6):
                db.upsert_post(cid, _post(i, f"пост {i} канала {n}", views=100,
                                          links=["https://example.test/a"]))
        picks = digest.select_posts(WINDOW_START, WINDOW_END)
        # 12 channels x 3 per channel = 36 qualifiers, the global cap trims.
        assert len(picks) == digest.MAX_NONSTARRED_TOTAL


class TestRender:
    def _candidates(self, ddb):
        c1 = _channel("example_starred", "Starred One", starred=True)
        c2 = _channel("example_news", "News Two")
        db.upsert_post(c1, _post(1, "Первая полная новость. Подробности внутри.",
                                views=5, date="2026-12-10T12:00:00+00:00"))
        db.upsert_post(c1, _post(2, "Вторая новость канала.", views=6,
                                 date="2026-12-10T11:00:00+00:00"))
        db.upsert_post(c2, _post(1, "Сторонний материал с ссылкой", views=50,
                                 links=["https://example.test/article"],
                                 date="2026-12-10T10:00:00+00:00"))
        return digest.select_posts(WINDOW_START, WINDOW_END)

    def test_fallback_render_groups_by_channel(self, ddb):
        candidates = self._candidates(ddb)
        render = digest.fallback_render(candidates)
        assert [s["title"] for s in render["sections"]] == ["News Two", "Starred One"]
        stories = [st for s in render["sections"] for st in s["stories"]]
        assert len(stories) == 3
        # The first sentence becomes the headline, not a truncated mid-thought.
        headlines = [st["headline"] for st in stories]
        assert "Первая полная новость." in headlines
        assert "Сторонний материал с ссылкой" in headlines

    def test_llm_render_drops_invented_ids(self, ddb, monkeypatch):
        candidates = self._candidates(ddb)
        real_ids = [p["id"] for p in candidates]
        reply = json.dumps({
            "title": "Дайджест — 10 декабря 2026",
            "sections": [{
                "title": "События",
                "stories": [
                    {"type": "event", "headline": "Одна история.",
                     "post_ids": [real_ids[0], real_ids[0], 99999],
                     "external": "https://example.test/a"},
                    {"type": "analysis", "headline": "Вторая история.",
                     "post_ids": [real_ids[2]]},
                    {"type": "event", "headline": "Выдуманная история.",
                     "post_ids": [88888]},
                ],
            }],
        }, ensure_ascii=False)
        monkeypatch.setattr(llm, "chat", lambda *a, **k: reply)
        render = digest.render_with_llm(candidates, config=_config())
        model_stories = render["sections"][0]["stories"]
        # Deduped, invented ids stripped, the all-invented story dropped.
        assert model_stories[0]["post_ids"] == [real_ids[0]]
        assert model_stories[1]["post_ids"] == [real_ids[2]]
        assert len(model_stories) == 2
        # The candidate the model left out is swept in: the page must cover
        # every selected post, favorites above all.
        swept = render["sections"][1]
        assert swept["title"] == "Прочее из ленты"
        assert [st["post_ids"] for st in swept["stories"]] == [[real_ids[1]]]
        shown = {pid for s in render["sections"] for st in s["stories"]
                 for pid in st["post_ids"]}
        assert shown == set(real_ids)

    def test_llm_empty_reply_sweeps_everything(self, ddb, monkeypatch):
        """A model that produces no sections still yields a complete digest:
        every candidate lands in the catch-all, so generation never has to
        fall back just because the clustering failed."""
        candidates = self._candidates(ddb)
        monkeypatch.setattr(llm, "chat", lambda *a, **k: '{"sections": []}')
        render = digest.render_with_llm(candidates, config=_config())
        assert [s["title"] for s in render["sections"]] == ["Прочее из ленты"]
        assert len(render["sections"][0]["stories"]) == len(candidates)

    def test_prompt_carries_the_live_story_cap(self):
        assert str(digest.MAX_STORIES) in digest.build_prompt()


class TestGenerate:
    def test_dry_run_writes_nothing(self, ddb):
        cid = _channel("example_starred", starred=True)
        db.upsert_post(cid, _post(1, "новость"))
        result = digest.generate(run_date=RUN_DATE, dry_run=True, config=_config())
        assert result["count"] == 1
        assert result["channels"]["example_starred"]["selected"] == 1
        assert db.get_digest(RUN_DATE) is None

    def test_generate_fallback_end_to_end(self, ddb):
        cid = _channel("example_starred", "Starred", starred=True)
        db.upsert_post(cid, _post(7, "Полный текст новости. Детали.", views=3))
        result = digest.generate(run_date=RUN_DATE, no_llm=True, config=_config())
        assert result["llm"] is False and result["model"] == "fallback"

        row = db.get_digest(RUN_DATE)
        assert row is not None
        assert row["post_count"] == 1
        assert "https://t.me/example_starred/7" in row["body_md"]
        assert "reported by:" in row["body_md"]
        render = db.digest_render(row["id"])
        assert render is not None and render["model"] == "fallback"
        items = db.get_connection().execute(
            "select reason from digest_items where digest_id = ?", (row["id"],)
        ).fetchall()
        assert [i["reason"] for i in items] == ["starred"]

        # Regenerate: a full replace, not a duplicate row or duplicated items.
        digest.generate(run_date=RUN_DATE, no_llm=True, config=_config())
        assert _count("select count(*) c from digests") == 1
        assert _count("select count(*) c from digest_items") == 1

    def test_generate_with_llm(self, ddb, monkeypatch):
        cid = _channel("example_news")
        for i in range(1, 4):
            db.upsert_post(cid, _post(i, f"новость {i}", views=100,
                                      links=["https://example.test/a"]))
        ids = [r["id"] for r in db.get_connection().execute(
            "select id from posts order by id")]
        reply = json.dumps({
            "title": "Дайджест — 10 декабря 2026",
            "sections": [{"title": "Раздел", "stories": [
                {"type": "event", "headline": "История дня.", "post_ids": ids[:2]},
                {"type": "longform", "headline": "Лонгформ.", "post_ids": [ids[2]]},
            ]}],
        }, ensure_ascii=False)
        monkeypatch.setattr(llm, "chat", lambda *a, **k: reply)
        result = digest.generate(run_date=RUN_DATE,
                                 config=_config(llm_api_key="test-key"))
        assert result["llm"] is True and result["stories"] == 2
        render = db.digest_render(result["digest_id"])
        assert render["title"] == "Дайджест — 10 декабря 2026"
        assert render["model"] == _config().llm_model

    def test_generate_zero_posts_day_still_records_a_row(self, ddb):
        """A quiet day must not make the scheduler retry all evening."""
        result = digest.generate(run_date=RUN_DATE, no_llm=True, config=_config())
        assert result["model"] == "empty" and result["posts"] == 0
        row = db.get_digest(RUN_DATE)
        assert row is not None
        assert "нечего показать" in row["body_md"]

    def test_bad_run_date_is_rejected(self, ddb):
        with pytest.raises(ValueError):
            digest.generate(run_date="10/12/2026", dry_run=True, config=_config())

    def test_mark_digest_posts_read(self, ddb):
        cid = _channel("example_starred", starred=True)
        for i in range(1, 4):
            db.upsert_post(cid, _post(i, f"новость {i}"))
        result = digest.generate(run_date=RUN_DATE, no_llm=True, config=_config())
        assert db.unread_count() == 3
        marked = db.mark_digest_posts_read(result["digest_id"])
        assert marked == 3
        assert db.unread_count() == 0


class TestSettings:
    """UI overrides over .env defaults (app_settings, 2026-12-12)."""

    def test_defaults_come_from_config(self, ddb):
        s = digest.load_settings(_config(digest_hour=9, digest_keywords=["выборы"],
                                          llm_model="glm-5.3"))
        assert (s.hour, s.keywords, s.model) == (9, ["выборы"], "glm-5.3")
        assert s.max_stories == digest.MAX_STORIES and s.provider == "opencode-go"

    def test_saved_values_override_config(self, ddb):
        digest.save_settings({"max_stories": "12", "hour": 7, "keywords": "a, b ,,",
                              "enabled": False, "model": "kimi-k3.1-pro"}, config=_config())
        s = digest.load_settings(_config(digest_hour=16))
        assert (s.max_stories, s.hour, s.keywords, s.enabled, s.model) == (
            12, 7, ["a", "b"], False, "kimi-k3.1-pro")

    @pytest.mark.parametrize("bad", [
        {"max_stories": 1}, {"max_stories": "many"}, {"hour": 24},
        {"provider": "nope"}, {"model": "two words"}, {"temperature": 3},
        {"instructions": "x" * (digest.INSTRUCTIONS_MAX + 1)},
        {"provider": "openrouter", "model": ""},
    ])
    def test_bad_values_are_rejected_and_nothing_is_stored(self, ddb, bad):
        with pytest.raises(ValueError):
            digest.save_settings(bad, config=_config())
        assert db.get_settings(digest.SETTINGS_PREFIX) == {}

    def test_a_stale_row_degrades_to_the_default(self, ddb):
        db.set_settings({"digest.max_stories": "100000", "digest.hour": "5"})
        s = digest.load_settings(_config())
        assert s.max_stories == digest.MAX_STORIES and s.hour == 5

    def test_reset_drops_overrides(self, ddb):
        digest.save_settings({"max_stories": 10}, config=_config())
        assert digest.reset_settings() > 0
        assert digest.load_settings(_config()).max_stories == digest.MAX_STORIES

    def test_llm_config_per_provider(self):
        config = _config(llm_api_key="go-key", openrouter_api_key="or-key")
        go = digest.llm_config(config, digest.DigestSettings(model="glm-5.3"))
        assert go.llm_model == "glm-5.3" and go.llm_api_key == "go-key"
        orr = digest.llm_config(config, digest.DigestSettings(provider="openrouter", model="vendor/m"))
        assert orr.llm_api_key == "or-key" and "openrouter.ai" in orr.llm_url
        assert digest.llm_config(config, digest.DigestSettings(provider="none")) is None
        # A provider without its key means no model, not a doomed call.
        assert digest.llm_config(_config(), digest.DigestSettings(provider="openrouter",
                                                                  model="vendor/m")) is None

    def test_prompt_carries_cap_and_instructions(self):
        prompt = digest.build_prompt(12, "Заголовки короче.")
        assert "Не больше 12 исторей" in prompt and prompt.endswith("Заголовки короче.")

    def test_caps_from_settings_drive_selection_and_render(self, ddb, monkeypatch):
        for n in range(3):
            cid = _channel(f"example_{n}")
            for i in range(1, 6):
                db.upsert_post(cid, _post(n * 10 + i, f"пост {n}-{i}",
                                          links=["https://example.test/x"]))
        digest.save_settings({"max_per_channel": 1, "max_nonstarred_total": 2,
                              "provider": "none"}, config=_config())
        result = digest.generate(run_date=RUN_DATE, config=_config(llm_api_key="k"))
        assert result["posts"] == 2 and result["model"] == "off"

    def test_model_settings_reach_the_call(self, ddb, monkeypatch):
        cid = _channel("example_starred", starred=True)
        db.upsert_post(cid, _post(1, "новость"))
        pid = db.get_connection().execute("select id from posts").fetchone()["id"]
        seen = {}

        def fake_chat(messages, *, config, max_tokens, temperature, timeout_s):
            seen.update(model=config.llm_model, max_tokens=max_tokens,
                        temperature=temperature, prompt=messages[0]["content"])
            return json.dumps({"sections": [{"title": "Р", "stories": [
                {"type": "event", "headline": "Х.", "post_ids": [pid]}]}]})

        monkeypatch.setattr(llm, "chat", fake_chat)
        digest.save_settings({"model": "glm-5.3", "max_tokens": 8000, "temperature": 0.5,
                              "max_stories": 7, "instructions": "Без рекламы."}, config=_config())
        result = digest.generate(run_date=RUN_DATE, config=_config(llm_api_key="k"))
        assert result["model"] == "glm-5.3"
        assert (seen["model"], seen["max_tokens"], seen["temperature"]) == ("glm-5.3", 8000, 0.5)
        assert "Не больше 7 исторей" in seen["prompt"] and "Без рекламы." in seen["prompt"]

    def test_failed_model_call_is_recorded(self, ddb, monkeypatch):
        cid = _channel("example_starred", starred=True)
        db.upsert_post(cid, _post(1, "новость"))

        def broken(*a, **k):
            raise llm.LLMError("glm-5.3: HTTP 404: no such model")

        monkeypatch.setattr(llm, "chat", broken)
        result = digest.generate(run_date=RUN_DATE, config=_config(llm_api_key="k"))
        render = db.digest_render(result["digest_id"])
        assert render["model"] == "fallback" and "no such model" in render["llm_error"]
