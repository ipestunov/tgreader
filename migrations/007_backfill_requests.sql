-- Manual deep backfill of an already subscribed channel, past the default
-- 30-day window. Same seam as pending_channels: the web tier may not open a
-- Telegram client, so it queues a row and the worker fulfils it.
--
-- One row per channel: a new request replaces a finished one. Status flow:
-- queued -> running -> done, or -> failed with a note. The web tier only ever
-- writes 'queued'; every later state is the worker's.
create table if not exists backfill_requests (
  handle        text primary key,
  days          integer not null,
  status        text not null default 'queued',
  note          text,
  requested_at  text not null,
  finished_at   text
);
