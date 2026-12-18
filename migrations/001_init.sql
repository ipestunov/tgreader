-- Telegram channel reader schema — SQLite 3.53 (WAL).
-- Ported from the Postgres draft; the shape is unchanged, the dialect is not.
-- Idempotent: safe to re-run.
--
-- Why SQLite: measured 2026-10-21, see plan §3a. Short version — the default
-- unicode61 tokenizer does not stem Russian inflections, so posts.stem_text is
-- stemmed on WRITE and posts_fts indexes that column instead of a tsvector.

pragma foreign_keys = on;

create table if not exists channels (
  id                 integer primary key autoincrement,
  handle             text unique not null,       -- no leading @
  title              text not null,
  about              text,
  participants_count integer,
  is_private         integer default 0,          -- 0/1
  photo_url          text,
  added_at           text default (datetime('now')),   -- ISO8601 UTC
  last_post_at       text,
  last_polled_at     text,
  starred            integer default 0,          -- always fully included in digest
  starred_at         text,
  muted              integer default 0,
  status             text default 'active',      -- active | paused | unreachable
  pinned             integer default 0,          -- never auto-flagged as dead
  cache_media        integer default 0           -- Phase 7 flag; no-op until then
);

create index if not exists channels_last_post_idx on channels (last_post_at desc);
create index if not exists channels_starred_idx  on channels (starred) where starred = 1;

create table if not exists folders (
  id       integer primary key autoincrement,
  slug     text unique not null,
  name     text not null,
  icon     text,
  position integer default 0
);

create table if not exists channel_folders (
  channel_id integer references channels(id) on delete cascade,
  folder_id  integer references folders(id)  on delete cascade,
  primary key (channel_id, folder_id)
);

create table if not exists tags (
  id    integer primary key autoincrement,
  slug  text unique not null,
  name  text not null,
  color text
);

create table if not exists channel_tags (
  channel_id integer references channels(id) on delete cascade,
  tag_id     integer references tags(id)     on delete cascade,
  primary key (channel_id, tag_id)
);

create table if not exists posts (
  id              integer primary key autoincrement,
  channel_id      integer not null references channels(id) on delete cascade,
  msg_id          integer not null,
  date            text not null,                -- ISO8601 UTC, sorts lexically
  edit_date       text,
  text            text,
  html            text,                         -- Telegram HTML entity form
  entities        text default '[]',            -- JSON array
  media           text default '[]',            -- JSON array, METADATA ONLY
  media_count     integer default 0,
  links           text default '[]',            -- JSON array (no text[] in SQLite)
  views           integer,
  forwards        integer,
  grouped_id      integer,                      -- album grouping
  reply_to_msg_id integer,
  photo           text,                         -- channel avatar, for feed display
  post_url        text not null,
  fingerprint     text,                         -- dup detection (normalized text hash)
  stem_text       text,                         -- stemmed text, feeds FTS5
  fetched_at      text default (datetime('now')),
  read_at         text,
  unique (channel_id, msg_id)
);

create index if not exists posts_date_idx        on posts (date desc);
create index if not exists posts_chan_date_idx   on posts (channel_id, date desc);
create index if not exists posts_grouped_idx     on posts (grouped_id) where grouped_id is not null;
create index if not exists posts_unread_idx      on posts (date desc) where read_at is null;
create index if not exists posts_fingerprint_idx on posts (fingerprint);

-- Russian full-text search. The default unicode61 tokenizer does NOT stem
-- Russian inflections (searching 'Захарова' against text containing 'Захарову'
-- returns 0 hits -- measured), so posts.stem_text is stemmed on WRITE and
-- queries are stemmed the same way before MATCH. ~2ms/query at 20k posts.
create virtual table if not exists posts_fts using fts5(
  stem_text,
  content = 'posts',
  content_rowid = 'id',
  tokenize = 'unicode61'
);

create table if not exists post_tags (
  post_id integer references posts(id) on delete cascade,
  tag_id  integer references tags(id)  on delete cascade,
  primary key (post_id, tag_id)
);

-- Per-channel health rollup: one row per channel per window.
create table if not exists channel_stats (
  channel_id      integer references channels(id) on delete cascade,
  window_days     integer not null,
  posts           integer,
  posts_per_day   real,
  median_gap_min  real,     -- cadence regularity
  p90_gap_min     real,
  burst_ratio     real,     -- p90 / median; high = spammy bursts
  avg_text_len    real,
  media_ratio     real,
  duplicate_ratio real,     -- repost storms
  novelty_ratio   real,
  link_density    real,
  view_velocity   real,     -- median views per hour since post
  noise_score     real,     -- 0..100
  dead_score      real,     -- 0..100
  verdict         text,     -- healthy | noisy | dead | quiet | new
  computed_at     text default (datetime('now')),
  primary key (channel_id, window_days)
);

-- Opaque tokens for RSS URLs: readers cannot do Basic auth, so each feed gets a
-- revocable, independently rotatable secret in its URL.
create table if not exists feed_tokens (
  token       text primary key,
  kind        text not null,   -- channel | folder | tag | aggregate
  ref         text not null,   -- handle, slug, or 'all'
  label       text,
  created_at  text default (datetime('now')),
  last_hit_at text,
  revoked     integer default 0
);

create index if not exists feed_tokens_lookup_idx on feed_tokens (kind, ref) where revoked = 0;

create table if not exists digests (
  id            integer primary key autoincrement,
  run_date      text not null,   -- YYYY-MM-DD
  scope_type    text not null,   -- all | folder | tag
  scope_ref     text,
  channel_count integer,
  post_count    integer,
  body_md       text,
  body_html     text,
  delivered_to  text,
  created_at    text default (datetime('now'))
);

-- A UNIQUE constraint cannot hold an expression, so dedupe of the 'all' scope
-- (null scope_ref) uses a unique index over coalesce(scope_ref, '') instead.
create unique index if not exists digests_scope_uniq
  on digests (run_date, scope_type, coalesce(scope_ref, ''));

-- Why each post made the cut. Makes the digest auditable instead of a black box.
create table if not exists digest_items (
  digest_id integer references digests(id) on delete cascade,
  post_id   integer references posts(id)   on delete cascade,
  reason    text not null,   -- starred | high_score | has_link | keyword | manual
  primary key (digest_id, post_id)
);

-- Auto-classification audit trail: every suggestion, applied or dismissed.
create table if not exists classification_suggestions (
  id         integer primary key autoincrement,
  channel_id integer references channels(id) on delete cascade,
  kind       text not null,   -- folder | tag
  value      text not null,   -- slug or name proposed
  confidence real,            -- 0..1
  evidence   text,            -- JSON: hashtags, analogy channel, sample post
  source     text not null,   -- rules | model
  is_new_tag integer default 0,  -- 1 = would create a new tag
  dismissed  integer default 0,
  applied    integer default 0,
  created_at text default (datetime('now'))
);

create index if not exists classification_pending_idx
  on classification_suggestions (channel_id) where dismissed = 0 and applied = 0;

-- Keep channels.last_post_at fresh on every write, so the dead-channel
-- detector and the UI never read a stale watermark.
create trigger if not exists trg_touch_channel_last_post
after insert on posts
for each row
begin
  update channels
     set last_post_at = max(coalesce(last_post_at, new.date), new.date)
   where id = new.channel_id;
end;

-- Mirror posts into the FTS index. External-content table: stem_text is stored
-- once in posts, and these triggers keep the index in sync on insert/update/delete.
create trigger if not exists trg_posts_ai
after insert on posts
begin
  insert into posts_fts(rowid, stem_text) values (new.id, coalesce(new.stem_text, ''));
end;

create trigger if not exists trg_posts_ad
after delete on posts
begin
  insert into posts_fts(posts_fts, rowid, stem_text) values ('delete', old.id, coalesce(old.stem_text, ''));
end;

create trigger if not exists trg_posts_au
after update on posts
begin
  insert into posts_fts(posts_fts, rowid, stem_text) values ('delete', old.id, coalesce(old.stem_text, ''));
  insert into posts_fts(rowid, stem_text) values (new.id, coalesce(new.stem_text, ''));
end;