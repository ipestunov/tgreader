-- Normalize every timestamp to ONE format: ISO8601 with a 'T' separator and a
-- UTC offset, e.g. 2026-10-22T10:30:00+00:00.
--
-- Why this migration exists: Telethon hands back `datetime` objects, and
-- sqlite3's DEPRECATED default adapter stored them space-separated -- and for
-- fetched_at, with no timezone at all -- while everything else in this
-- codebase writes 'T'-separated ISO. The two shapes coexisted in one column.
--
-- That is not cosmetic. SQLite compares these columns as TEXT, and at index 10
-- 'T' (0x54) sorts after ' ' (0x20). Any `where date >= '...T...'` window query
-- silently EXCLUDED every space-separated row. Measured on the live database
-- before this migration: the same 30-day window returned 1086 rows with the 'T'
-- cutoff and 1111 with the space form -- 25 posts invisible to every window
-- query, with no error raised.
--
-- The separator sits at character position 11, so it is replaced positionally
-- (substr up to 10, 'T', substr from 12). An earlier version used
-- replace(substr(col,1,10),' ','T'), which operates on the first ten characters
-- where no space exists -- it silently changed nothing.
--
-- Idempotent: rows already in the target format fail the `substr(col,11,1)=' '`
-- guard and are left untouched.

-- date / edit_date / read_at / last_post_at: space -> 'T', offset already present.
update posts
   set date = substr(date, 1, 10) || 'T' || substr(date, 12)
 where length(date) > 10 and substr(date, 11, 1) = ' ';

update posts
   set edit_date = substr(edit_date, 1, 10) || 'T' || substr(edit_date, 12)
 where edit_date is not null and length(edit_date) > 10 and substr(edit_date, 11, 1) = ' ';

update posts
   set read_at = substr(read_at, 1, 10) || 'T' || substr(read_at, 12)
 where read_at is not null and length(read_at) > 10 and substr(read_at, 11, 1) = ' ';

-- fetched_at was written by datetime('now'): space-separated AND with no
-- offset. Give it 'T' and mark it explicitly UTC, so it is comparable with
-- every other timestamp in the database.
update posts
   set fetched_at = substr(fetched_at, 1, 10) || 'T' || substr(fetched_at, 12) || '+00:00'
 where fetched_at is not null
   and substr(fetched_at, 11, 1) = ' '
   and fetched_at not like '%+%'
   and fetched_at not like '%Z';

-- Any remaining space-separated value that already carries an offset.
update posts
   set fetched_at = substr(fetched_at, 1, 10) || 'T' || substr(fetched_at, 12)
 where fetched_at is not null
   and length(fetched_at) > 10
   and substr(fetched_at, 11, 1) = ' ';

-- channels
update channels
   set added_at = substr(added_at, 1, 10) || 'T' || substr(added_at, 12)
 where added_at is not null and length(added_at) > 10 and substr(added_at, 11, 1) = ' ';

update channels
   set last_post_at = substr(last_post_at, 1, 10) || 'T' || substr(last_post_at, 12)
 where last_post_at is not null and length(last_post_at) > 10 and substr(last_post_at, 11, 1) = ' ';

update channels
   set starred_at = substr(starred_at, 1, 10) || 'T' || substr(starred_at, 12)
 where starred_at is not null and length(starred_at) > 10 and substr(starred_at, 11, 1) = ' ';

update channels
   set last_polled_at = substr(last_polled_at, 1, 10) || 'T' || substr(last_polled_at, 12)
 where last_polled_at is not null and length(last_polled_at) > 10 and substr(last_polled_at, 11, 1) = ' ';

-- Channels that have never been polled may carry a bare datetime('now') value
-- with no offset; normalise those too.
update channels
   set last_polled_at = last_polled_at || '+00:00'
 where last_polled_at is not null
   and last_polled_at not like '%+%'
   and last_polled_at not like '%Z';

-- Other timestamped tables, same transform.
update feed_tokens
   set created_at = substr(created_at, 1, 10) || 'T' || substr(created_at, 12)
 where created_at is not null and length(created_at) > 10 and substr(created_at, 11, 1) = ' ';

update feed_tokens
   set last_hit_at = substr(last_hit_at, 1, 10) || 'T' || substr(last_hit_at, 12)
 where last_hit_at is not null and length(last_hit_at) > 10 and substr(last_hit_at, 11, 1) = ' ';

update digests
   set created_at = substr(created_at, 1, 10) || 'T' || substr(created_at, 12)
 where created_at is not null and length(created_at) > 10 and substr(created_at, 11, 1) = ' ';

update classification_suggestions
   set created_at = substr(created_at, 1, 10) || 'T' || substr(created_at, 12)
 where created_at is not null and length(created_at) > 10 and substr(created_at, 11, 1) = ' ';

update channel_stats
   set computed_at = substr(computed_at, 1, 10) || 'T' || substr(computed_at, 12)
 where computed_at is not null and length(computed_at) > 10 and substr(computed_at, 11, 1) = ' ';