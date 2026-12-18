-- Structured digest output (Phase 5, web-first).
--
-- The digest's model call returns sections and stories as JSON, and the web
-- page renders story cards from that structure (deep links into read mode,
-- per-story source lists). digests.body_md keeps the flat Telegram-style text
-- for audit and any future push -- which is deliberately NOT implemented yet
-- (2026-12-10): delivery stays in-app, so digests.delivered_to stays NULL.
--
-- A new table rather than an ALTER on digests: migrations re-apply on every
-- boot, SQLite has no `add column if not exists`, and `create table if not
-- exists` is the re-runnable pattern every migration here already uses.
create table if not exists digest_render (
  digest_id   integer primary key references digests(id) on delete cascade,
  render_json text not null,
  updated_at  text not null default (datetime('now'))
);
