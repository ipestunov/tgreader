-- Starred posts, separate from favorite channels.
--
-- `channels.starred` predates this and now means "favorite channel" (shown as
-- Favorite in the UI, still the digest's always-include flag). The column keeps
-- its name: SQLite's RENAME COLUMN fails on a second run, and every migration
-- runs on every boot.
--
-- A table rather than a posts column for the same reason (ADD COLUMN is not
-- re-runnable), and because a star must survive re-ingest: the post upsert
-- never touches this table. Deleting a post (retention prune skips starred
-- ones, see db.delete_posts_older_than; channel removal does not) cascades.
create table if not exists starred_posts (
  post_id     integer primary key references posts(id) on delete cascade,
  starred_at  text not null
);

create index if not exists starred_posts_at_idx on starred_posts (starred_at);
