"""The /digest page and its API endpoints.

The web tests never call a real model: llm.chat is monkeypatched to fail, so
generation exercises the deterministic fallback -- the path that must work
when the API is down, which is exactly the behaviour worth pinning here.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tgreader.db as db  # noqa: E402
import tgreader.digest as digest  # noqa: E402
import tgreader.llm as llm  # noqa: E402


def _seed_today(handle: str = "example_channel") -> int:
    """A favorite channel with one post inside today's anchored window.

    Dated at today 10:00 UTC: the window runs yesterday 16:00 -> today 16:00
    whenever the test runs, so the post is always inside it.
    """
    cid = db.upsert_channel(handle, "Example Channel")
    db.set_favorite(handle, True)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    db.upsert_post(cid, {
        "msg_id": 1, "date": f"{today}T10:00:00+00:00", "edit_date": None,
        "text": "Полная новость дня. Все подробности внутри поста.",
        "html": None, "entities": [], "media": [], "media_count": 0,
        "links": [], "views": 5, "forwards": 0, "grouped_id": None,
        "reply_to_msg_id": None, "photo": None,
        "post_url": f"https://t.me/{handle}/1", "fingerprint": "fp1",
        "stem_text": "полная новость дня",
    })
    return db.get_connection().execute(
        "select id from posts order by id desc limit 1").fetchone()["id"]


def test_digest_page_empty_state(client, auth):
    r = client.get("/digest", headers=auth)
    assert r.status_code == 200
    assert "No digest" in r.text


def test_digest_bad_date_is_404(client, auth):
    assert client.get("/digest/2026-13-99", headers=auth).status_code == 404
    assert client.get("/digest/not-a-date", headers=auth).status_code == 404


def test_generate_then_view_then_read(client, auth, monkeypatch):
    post_id = _seed_today()
    # The model is "down": the digest must still generate, deterministically.
    def broken(*args, **kwargs):
        raise llm.LLMError("offline in test")

    monkeypatch.setattr(llm, "chat", broken)

    r = client.post("/api/digest/generate", headers=auth, json={})
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] and data["model"] == "fallback" and data["posts"] == 1

    page = client.get("/digest", headers=auth)
    assert page.status_code == 200
    # The story opens in-place over the digest (openPost), like a feed row.
    assert f'data-open="{post_id}"' in page.text
    assert "Полная новость дня." in page.text
    # The favorite badge from digest_items shows why the post is in.
    assert "♥" in page.text

    assert db.unread_count() == 1
    marked = client.post("/api/digest/read", headers=auth, json={})
    assert marked.status_code == 200 and marked.json()["marked"] == 1
    assert db.unread_count() == 0


def test_digest_source_links_follow_original_post_status(client, auth):
    unread_id = _seed_today()
    read_id = _seed_today("another_example_channel")
    db.mark_read(read_id)
    run_date = digest.today_run_date()
    db.save_digest(run_date, items=[(unread_id, "starred"), (read_id, "starred")],
                   body_md="", channel_count=2, post_count=2,
                   render_json={"sections": [{"title": "News", "stories": [
                       {"headline": "One story", "type": "news",
                        "post_ids": [unread_id, read_id], "external": "https://example.com"},
                   ]}]})

    def assert_links(page, post_id, state):
        for kind in ("source", "tme"):
            assert f'class="digest-{kind} is-{state}" data-digest-post="{post_id}"' in page.text

    for path in ("/digest", f"/digest/{run_date}"):
        page = client.get(path, headers=auth)
        assert page.status_code == 200
        assert_links(page, unread_id, "unread")
        assert_links(page, read_id, "read")
        assert 'class="digest-ext" href="https://example.com"' in page.text

    opened = client.get(f"/read/{unread_id}/fragment", headers=auth)
    assert opened.status_code == 200
    assert_links(client.get("/digest", headers=auth), unread_id, "read")


def test_read_endpoint_404_without_a_digest(client, auth):
    r = client.post("/api/digest/read", headers=auth, json={"date": "2030-01-01"})
    assert r.status_code == 404


def test_date_page_lists_and_highlights(client, auth, monkeypatch):
    _seed_today()
    monkeypatch.setattr(llm, "chat", lambda *a, **k: '{"sections": []}')
    # A model that returns nothing usable must still not break generation:
    # generate() falls back internally.
    r = client.post("/api/digest/generate", headers=auth, json={})
    assert r.status_code == 200
    run_date = r.json()["run_date"]

    page = client.get(f"/digest/{run_date}", headers=auth)
    assert page.status_code == 200
    assert f'href="/digest/{run_date}"' in page.text


def test_scheduler_tick_skips_when_today_already_exists(client, auth, monkeypatch):
    """The scheduler's whole safety story: a row for today means no rerun."""
    from tgreader.web import app as webapp

    monkeypatch.setenv("DIGEST_ENABLED", "1")
    db.save_digest(digest.today_run_date(), items=[], body_md="quiet",
                   render_json={"sections": []}, channel_count=0, post_count=0)
    calls = []
    monkeypatch.setattr(digest, "generate", lambda **k: calls.append(k))
    webapp._digest_tick()
    assert calls == []


def test_stale_latest_view_targets_today(client, auth):
    """Yesterday's digest sitting on the latest view: say so, and Generate
    now must target TODAY -- it used to carry the shown row's date and
    silently rebuild yesterday, which read as 'can't generate for today'."""
    from datetime import datetime, timedelta, timezone

    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    db.save_digest(yesterday, items=[], body_md="old", render_json={"sections": []},
                   channel_count=0, post_count=0)

    page = client.get("/digest", headers=auth)
    assert page.status_code == 200
    assert "hasn't been generated yet" in page.text
    # No data-date on the latest view: the API defaults to today.
    assert "data-digest-generate data-date" not in page.text

    dated = client.get(f"/digest/{yesterday}", headers=auth)
    assert f'data-date="{yesterday}"' in dated.text


def test_generate_conflict_when_lock_held(client, auth):
    """A generation in flight answers 409, so the page's post() helper
    actually shows the message instead of reloading as if it succeeded."""
    from tgreader.web import app as webapp

    assert webapp._DIGEST_GENERATION_LOCK.acquire(blocking=False)
    try:
        r = client.post("/api/digest/generate", headers=auth, json={})
        assert r.status_code == 409
        assert "already running" in r.json()["detail"]
    finally:
        webapp._DIGEST_GENERATION_LOCK.release()


def test_settings_page_renders_and_is_not_a_date(client, auth):
    r = client.get("/digest/settings", headers=auth)
    assert r.status_code == 200
    assert "Digest settings" in r.text and 'name="max_stories"' in r.text
    # The API key is never echoed into the page, only whether it is set.
    assert "OPENROUTER_API_KEY missing" in r.text or "OpenRouter" in r.text


def test_settings_save_validate_reset(client, auth):
    r = client.post("/api/digest/settings", headers=auth,
                    json={"max_stories": "15", "provider": "none", "enabled": True})
    assert r.status_code == 200 and r.json()["settings"]["max_stories"] == 15
    assert digest.load_settings().provider == "none"

    bad = client.post("/api/digest/settings", headers=auth, json={"hour": 30})
    assert bad.status_code == 400 and "hour" in bad.json()["detail"]
    assert digest.load_settings().max_stories == 15

    page = client.get("/digest/settings", headers=auth)
    assert 'value="15"' in page.text

    reset = client.post("/api/digest/settings/reset", headers=auth)
    assert reset.status_code == 200
    assert digest.load_settings().max_stories == digest.MAX_STORIES


def test_check_model_uses_the_form_values(client, auth, monkeypatch):
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "test-key")
    seen = {}

    def fake_chat(messages, *, config, **kwargs):
        seen["model"] = config.llm_model
        return "ок"

    monkeypatch.setattr(llm, "chat", fake_chat)
    r = client.post("/api/digest/settings/check-model", headers=auth,
                    json={"provider": "opencode-go", "model": "glm-5.3"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert seen["model"] == "glm-5.3"
    # Checking does not save.
    assert db.get_settings(digest.SETTINGS_PREFIX) == {}
