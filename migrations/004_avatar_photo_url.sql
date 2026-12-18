-- Point channels at avatars that are already cached.
--
-- fetch_avatar() stored avatars in avatar_cache but never set
-- channels.photo_url, which is the only thing the templates read, so every
-- channel showed the placeholder. The worker now sets photo_url on download;
-- this backfills rows cached before that fix. Idempotent: it only touches
-- channels whose photo_url is still empty.
update channels
   set photo_url = '/avatar/' || handle
 where photo_url is null
   and handle in (select handle from avatar_cache);
