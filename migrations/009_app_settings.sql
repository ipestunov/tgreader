-- Settings edited from the web UI (first user: the daily digest, 2026-12-12).
--
-- .env stays the source of secrets and of defaults; a row here overrides one
-- non-secret knob (digest size, model, hour...) without an SSH session and a
-- restart. Keys are namespaced ("digest.max_stories"); values are text and
-- parsed/validated by the owning module, so a bad row degrades to the default
-- instead of breaking a page. API keys never go in this table.
create table if not exists app_settings (
  key        text primary key,
  value      text not null,
  updated_at text not null default (datetime('now'))
);
