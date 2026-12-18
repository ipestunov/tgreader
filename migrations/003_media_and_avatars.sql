-- Phase 6/7/8 support: media cache queue, channel avatars, pending channels.
--
-- Every table here is written by the WORKER, not the web tier: the web app
-- never opens a Telegram client, because a session file is not safe for
-- concurrent use and two clients on one session raise AuthKeyDuplicated and
-- invalidate it on a real account.

-- Queue of media fetches requested by the reader UI. A row here means
-- "somebody opened a post and wants its image"; the worker drains it.
create table if not exists media_queue (
    id          integer primary key autoincrement,
    post_id     integer not null,
    media_index integer not null,
    requested_at text   not null,
    claimed_at   text,
    attempts     integer not null default 0,
    last_error   text,
    -- One row per (post, index): repeated opens must not queue the same
    -- download twice, which would hammer Telegram for no benefit.
    unique (post_id, media_index)
);

create index if not exists idx_media_queue_claimed on media_queue (claimed_at);

-- Cached post media, on disk under cache/media/. This table is the index into
-- that directory: it records the intended path, byte size and the mtime used
-- for TTL eviction, so the filesystem is not the only source of truth.
create table if not exists media_cache (
    post_id     integer not null,
    media_index integer not null,
    rel_path    text    not null,
    content_type text   not null,
    size        integer not null default 0,
    fetched_at  text    not null,
    primary key (post_id, media_index)
);

create index if not exists idx_media_cache_fetched on media_cache (fetched_at);

-- Channels requested from the UI but not yet subscribed by the worker.
create table if not exists pending_channels (
    id          integer primary key autoincrement,
    handle      text    not null unique,
    added_at    text    not null,
    status      text    not null default 'queued',
    note        text
);

-- Profile image cache metadata. Bytes live in cache/avatars/{handle}.jpg;
-- channels.photo_url points at the served path.
create table if not exists avatar_cache (
    handle      text primary key,
    rel_path    text not null,
    content_type text not null,
    size        integer not null default 0,
    fetched_at  text not null
);