-- Lowercase handles queued from the Add page.
--
-- The form stored the handle as typed ("Example_Channel"), while channels.handle is
-- lowercase. The worker tracked the mixed-case spelling, so its case-sensitive
-- removed-channel check dropped the channel's live events, and the row could
-- never be marked done: it sat at 'backfilling' and was re-backfilled on every
-- restart. The code now lowercases; this repairs rows queued before that.
--
-- Re-runnable: both statements only touch rows that are not lowercase yet.
-- A mixed-case row whose lowercase twin already exists is a duplicate and goes.

delete from pending_channels
 where handle <> lower(handle)
   and exists (select 1 from pending_channels twin where twin.handle = lower(pending_channels.handle));

update pending_channels set handle = lower(handle) where handle <> lower(handle);
