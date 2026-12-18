"""Live ingest worker.

Two mechanisms run together, and both are required:

- **Event handlers** (NewMessage / MessageEdited) for immediacy on subscribed
  entities.
- **A catch-up poller** that heals missed pushes and downtime windows.

Without the poller, a restart or a dropped push silently creates a permanent
gap in history -- the reader looks healthy while missing posts. With it, the
worker converges on the truth regardless of how it got interrupted.

Every write goes through db.upsert_post, which is idempotent on
(channel_id, msg_id), so replayed events, edits and backfill overlap are all
safe.
"""

from __future__ import annotations

import asyncio
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from telethon import TelegramClient, events  # noqa: E402

from tgreader import db, media  # noqa: E402
from tgreader import stats as health  # noqa: E402
from tgreader.config import load_config  # noqa: E402
from tgreader.ingest import backfill_entities, fetch_media  # noqa: E402
from tgreader.ingest.extract import message_to_post  # noqa: E402
from tgreader.ingest.ratelimit import FloodWaitLedger, RateLimiter  # noqa: E402
from tgreader.search import stem_text  # noqa: E402

CATCHUP_INTERVAL_S = 600      # 10 minutes
# The reader UI shows a placeholder and polls for ~25s, so the media queue has
# to be drained on a comparable timescale. Draining it only on the catchup
# cycle made lazy media useless in practice: the request sat for 10 minutes.
MEDIA_POLL_INTERVAL_S = 8
# The Health page reads channel_stats, which nothing used to refresh: the
# rollup only ran when someone typed `python -m tgreader.stats`, so the page
# showed whatever the last manual run computed. Hourly is plenty -- the window
# is 30 days -- and it touches only the local database, never Telegram.
ROLLUP_INTERVAL_S = 3600
CATCHUP_PAGE = 200
BACKFILL_DAYS = 30
# High-volume channels post >100/day; 2000 was hit exactly on @example_channel,
# which is how the truncation showed up. Leave headroom above the busiest
# expected rate while still bounding a runaway backfill.
BACKFILL_LIMIT = 5000
# Manual deep backfill (Settings -> channel card) is capped per run for the
# same reason. The walk goes newest -> oldest below the oldest cached post, so
# a run that hits the cap leaves no gap and the next request continues it.
DEEP_BACKFILL_LIMIT = 5000
DEEP_BACKFILL_MAX_DAYS = 3650
LEDGER_PATH = Path(__file__).resolve().parent.parent.parent / ".flood_ledger.json"


def post_to_row(message, channel_id: int, handle: str, channel_photo: str | None = None) -> dict:
    """Telethon Message -> posts row, adding the stemmed column FTS5 needs."""
    row = message_to_post(message, channel_id, handle, channel_photo)
    row["stem_text"] = stem_text(row.get("text"))
    return row


class IngestWorker:
    def __init__(self, client: TelegramClient):
        self.client = client
        self.limiter = RateLimiter()
        self.ledger = FloodWaitLedger(LEDGER_PATH)
        self.handles: list[str] = []
        # Telegram entity id -> (handle, channel photo). The DATABASE id is
        # different and is what posts.channel_id must reference.
        self.entities: dict[int, tuple[str, str | None]] = {}
        self.stats = {"live": 0, "catchup": 0, "backfill": 0, "edits": 0, "errors": 0}
        self._last_rollup = float("-inf")
        self._subscribing = False
        self._deep_backfilling = False
        self._pending_task: asyncio.Task | None = None
        # Entity ids that already have NewMessage/MessageEdited handlers.
        # Telethon's remove_event_handler matches on callback + event type, so
        # it would drop the handlers of EVERY channel; a removed channel's
        # handlers therefore stay registered (and no-op, see _persist), and
        # re-adding that channel must not register a second pair.
        self._handled: set[int] = set()

    # ---------------------------------------------------------------- setup
    async def subscribe(self) -> None:
        """Register entities + handlers for every channel already in the DB."""
        for row in db.list_channels():
            handle = row["handle"]
            try:
                entity = await self.client.get_entity(handle)
            except Exception as exc:  # noqa: BLE001
                print(f"  ! cannot resolve @{handle}: {type(exc).__name__}: {exc}")
                self.stats["errors"] += 1
                continue
            self._track(entity, handle)
            print(f"  subscribed @{handle} ({entity.title})")

    def _track(self, entity, handle: str) -> None:
        # forget_removed() compares against channels.handle, which is lowercase;
        # any other spelling here makes a live channel look removed.
        handle = handle.lstrip("@").lower()
        self.entities[entity.id] = (handle, None)
        if handle not in self.handles:
            self.handles.append(handle)
        if entity.id not in self._handled:
            self._handled.add(entity.id)
            self.client.add_event_handler(self._on_new, events.NewMessage(chats=entity))
            self.client.add_event_handler(self._on_edited, events.MessageEdited(chats=entity))

    def forget_removed(self) -> list[str]:
        """Stop following channels removed from Settings since the last check.

        The web tier deletes the rows; this drops them from catch-up and from
        `entities`, which makes their live events no-ops in _persist. No
        Telegram call is needed -- the reader never joined the channel.
        """
        known = db.channel_handles()
        gone = [h for h in self.handles if h not in known]
        if gone:
            self.handles = [h for h in self.handles if h in known]
            self.entities = {eid: v for eid, v in self.entities.items() if v[0] in known}
            print(f"  stopped following removed channel(s): {', '.join('@' + h for h in gone)}")
        return gone

    # --------------------------------------------------------------- events
    async def _on_new(self, event: events.NewMessage.Event) -> None:
        await self._persist(event.message, "live")

    async def _on_edited(self, event: events.MessageEdited.Event) -> None:
        await self._persist(event.message, "edit")

    async def _complete_rich(self, entity, message) -> None:
        """Replace a partial Rich Text preview with the full post, if needed.

        Rate-limited and FloodWait-aware like every other request. On any
        failure the preview is kept: rich.render() then ends the post with
        "continues in Telegram", and the next edit event or refetch retries.
        """
        rich = getattr(message, "rich_message", None)
        if rich is None or not getattr(rich, "part", False):
            return
        if self.ledger.cooldown_until() > datetime.now(timezone.utc).timestamp():
            return
        try:
            self.limiter.wait()
            await fetch_media.full_rich_message(self.client, entity, message)
        except Exception as exc:  # noqa: BLE001
            name = type(exc).__name__
            if "Flood" in name:
                self.ledger.record(float(getattr(exc, "seconds", 0) or 0))
            self.stats["errors"] += 1
            print(f"  ! full rich post {message.id}: {name}: {exc}")

    async def refetch_empty_posts(self, limit: int = 100) -> int:
        """Re-read posts that were stored empty before Rich Text support.

        One get_messages call per channel (ids batch, rate-limited). A post
        that still has nothing the reader can show comes back with an
        `unsupported` marker, and one Telegram no longer returns is marked
        deleted -- either way it leaves the empty list, so this is not retried.
        """
        rows = db.empty_posts(limit)
        if not rows or self.ledger.cooldown_until() > datetime.now(timezone.utc).timestamp():
            return 0
        by_channel: dict[str, list] = {}
        for row in rows:
            by_channel.setdefault(row["handle"], []).append(row)
        fixed = 0
        for handle, posts in by_channel.items():
            try:
                entity = await self.client.get_entity(handle)
                self.limiter.wait()
                messages = await self.client.get_messages(entity, ids=[p["msg_id"] for p in posts])
            except Exception as exc:  # noqa: BLE001
                name = type(exc).__name__
                if "Flood" in name:
                    self.ledger.record(float(getattr(exc, "seconds", 0) or 0))
                self.stats["errors"] += 1
                print(f"  ! refetch @{handle}: {name}: {exc}")
                continue
            for post, message in zip(posts, messages):
                if message is None or getattr(message, "empty", False):
                    db.mark_post_unsupported(post["id"], "deleted")
                    continue
                await self._complete_rich(entity, message)
                db.upsert_post(post["channel_id"], post_to_row(message, post["channel_id"], handle))
                fixed += 1
        if fixed:
            print(f"  refetched {fixed} empty post(s)")
        return fixed

    async def _persist(self, message, bucket: str) -> None:
        chat = await message.get_chat()
        entity_id = getattr(chat, "id", None)
        if entity_id not in self.entities:
            return
        handle, photo = self.entities[entity_id]
        # posts.channel_id references channels.id (SQLite autoincrement), NOT
        # Telegram's entity id -- mixing them is a FOREIGN KEY failure.
        db_id = db.resolve_channel_db_id(entity_id, handle)
        if db_id is None:
            self.stats["errors"] += 1
            print(f"  ! no database row for @{handle} (entity {entity_id}) -- skipping")
            return
        try:
            await self._complete_rich(chat, message)
            db.upsert_post(db_id, post_to_row(message, db_id, handle, photo))
            if bucket == "live":
                self.stats["live"] += 1
            elif bucket == "edit":
                self.stats["edits"] += 1
            elif bucket == "catchup":
                self.stats["catchup"] += 1
        except Exception as exc:  # noqa: BLE001
            self.stats["errors"] += 1
            print(f"  ! persist failed for msg {message.id}: {type(exc).__name__}: {exc}")

    # -------------------------------------------------------------- catch-up
    async def catchup_once(self) -> int:
        """Poll recent history for every channel. Heals gaps; safe to repeat.

        Returns the number of genuinely NEW rows written, not the number of
        messages fetched. Counting fetched rows reported "600 new posts" when
        only 219 were new, because a channel with no cached posts returned a
        full page of messages that were mostly already stored.
        """
        total = 0
        self.forget_removed()
        for handle in self.handles:
            cooldown = self.ledger.cooldown_until()
            if cooldown > datetime.now(timezone.utc).timestamp():
                continue

            try:
                entity = await self.client.get_entity(handle)
            except Exception as exc:  # noqa: BLE001
                self.stats["errors"] += 1
                print(f"  ! catchup could not resolve @{handle}: {type(exc).__name__}: {exc}")
                continue

            db_id = db.resolve_channel_db_id(entity.id, handle)
            if db_id is None:
                print(f"  ! @{handle} has no database row -- skipping catchup")
                continue

            last_seen = self._last_seen_id(entity, handle)
            if last_seen is None:
                # No cached posts. Catchup must NOT guess: min_id=0 means "the
                # newest N messages", which silently pulled 200 posts back to
                # August for a channel that posts rarely. A channel with no
                # history is the backfill path's job.
                print(f"  - @{handle} has no cached posts yet -- use backfill, not catchup")
                continue

            try:
                self.limiter.wait()
                messages = await self.client.get_messages(
                    entity, limit=CATCHUP_PAGE, min_id=last_seen
                )
            except Exception as exc:  # noqa: BLE001
                name = type(exc).__name__
                if "Flood" in name:
                    seconds = float(getattr(exc, "seconds", 0) or 0)
                    self.ledger.record(seconds)
                    print(f"  FloodWait {seconds:.0f}s -- recorded, sleeping")
                    await asyncio.sleep(min(seconds, 30))
                    continue
                self.stats["errors"] += 1
                print(f"  ! catchup failed for @{handle}: {name}: {exc}")
                continue

            before = db.count_posts(db_id)
            for m in messages:
                await self._complete_rich(entity, m)
            rows = [post_to_row(m, db_id, handle) for m in messages]
            if rows:
                db.upsert_posts_bulk(db_id, rows)
            written = db.count_posts(db_id) - before
            total += written
            self.stats["catchup"] += written
            if written:
                print(f"  @{handle}: +{written} new")
            db.mark_polled(db_id)
        return total

    def _last_seen_id(self, entity, handle: str) -> int | None:
        """Highest msg_id cached for this channel, or None if none.

        `handle` is REQUIRED. Resolving by entity.id alone always returned None,
        because channels.handle stores the username string, never a numeric
        Telegram id -- there is no column holding the entity id. That None then
        became min_id=0, which get_messages reads as "the newest 200 messages",
        so catchup silently backfilled months of old posts.

        Returning None (rather than 0) for a channel with no history is also
        deliberate: catchup must not guess, and an unfilled channel is the
        backfill path's job.
        """
        db_id = db.resolve_channel_db_id(entity.id, handle)
        if db_id is None:
            return None
        row = db.get_connection().execute(
            "select max(msg_id) m from posts where channel_id = ?", (db_id,)
        ).fetchone()
        return int(row["m"]) if row and row["m"] is not None else None

    # -------------------------------------------------------------- backfill
    async def backfill(self, handle: str, days: int = BACKFILL_DAYS) -> int:
        """Pull the last N days for a newly added channel.

        `reverse=True` is essential: iter_messages walks NEWEST -> OLDEST, and
        `offset_date` stops the walk when it reaches a date OLDER than that.
        Without reverse, offset_date=now-30d therefore yields only posts older
        than 30 days -- it walked all the way back to 2015 on @telegram and the
        newest cached post was a month stale. reverse=True walks oldest->newest
        and stops once it passes the cutoff, which is what "last N days" means.
        """
        entity = await self.client.get_entity(handle)
        db_id = db.resolve_channel_db_id(entity.id, handle)
        if db_id is None:
            raise ValueError(f"@{handle} is not in the database; add it first")
        cid = db_id
        until = datetime.now(timezone.utc) - timedelta(days=days)
        count = 0
        batch: list[dict] = []

        async for message in self.client.iter_messages(
            entity, limit=BACKFILL_LIMIT, offset_date=until, reverse=True
        ):
            if message.date < until:
                break
            await self._complete_rich(entity, message)
            batch.append(post_to_row(message, cid, handle))
            if len(batch) >= 100:
                # Count the batch before clearing it -- an earlier version
                # cleared first and then added len([]) to the counter, so the
                # backfill always reported zero.
                written = db.upsert_posts_bulk(cid, batch)
                count += written
                self.stats["backfill"] += written
                batch.clear()
        if batch:
            written = db.upsert_posts_bulk(cid, batch)
            count += written
            self.stats["backfill"] += written
        db.mark_polled(cid)
        return count

    async def deep_backfill(self, handle: str, days: int) -> tuple[int, bool]:
        """Extend a subscribed channel's history back to N days ago.

        Unlike backfill() this walks NEWEST -> OLDEST starting just below the
        oldest cached post (`offset_id` is exclusive), so it never re-reads the
        window already stored, and stops at the cutoff date. Returns
        (posts written, whether the per-run cap stopped it early).
        """
        entity = await self.client.get_entity(handle)
        db_id = db.resolve_channel_db_id(entity.id, handle)
        if db_id is None:
            raise ValueError(f"@{handle} is not in the database; add it first")
        oldest = db.oldest_post(db_id)
        until = datetime.now(timezone.utc) - timedelta(days=days)
        count = seen = 0
        batch: list[dict] = []
        async for message in self.client.iter_messages(
            entity, limit=DEEP_BACKFILL_LIMIT, offset_id=oldest["msg_id"] if oldest else 0
        ):
            seen += 1
            if message.date < until:
                break
            await self._complete_rich(entity, message)
            batch.append(post_to_row(message, db_id, handle))
            if len(batch) >= 100:
                written = db.upsert_posts_bulk(db_id, batch)
                count += written
                self.stats["backfill"] += written
                batch.clear()
        if batch:
            written = db.upsert_posts_bulk(db_id, batch)
            count += written
            self.stats["backfill"] += written
        return count, seen >= DEEP_BACKFILL_LIMIT

    async def run_backfill_requests(self) -> int:
        """Fulfil deep backfills queued from the channel card, one at a time."""
        if self._deep_backfilling:
            return 0
        self._deep_backfilling = True
        done = 0
        try:
            for row in db.queued_backfills():
                handle = row["handle"]
                # A flood wait is the account's limit, not this request's:
                # leave the row queued and try again after the cooldown.
                if self.ledger.cooldown_until() > datetime.now(timezone.utc).timestamp():
                    break
                days = min(int(row["days"]), DEEP_BACKFILL_MAX_DAYS)
                db.set_backfill_status(handle, "running", f"backfilling {days} days")
                print(f"  deep backfill @{handle}: {days} days")
                try:
                    count, capped = await self.deep_backfill(handle, days)
                except Exception as exc:  # noqa: BLE001
                    name = type(exc).__name__
                    if "Flood" in name:
                        self.ledger.record(float(getattr(exc, "seconds", 0) or 0))
                    self.stats["errors"] += 1
                    db.set_backfill_status(handle, "failed", f"{name}: {exc}"[:300])
                    print(f"  ! deep backfill @{handle}: {name}: {exc}")
                    continue
                note = f"{count} older posts added"
                if capped:
                    note += (f"; stopped at the {DEEP_BACKFILL_LIMIT}-post cap,"
                             " request again to go further")
                db.set_backfill_status(handle, "done", note)
                print(f"  @{handle}: deep backfill {note}")
                done += 1
            return done
        finally:
            self._deep_backfilling = False

    # ------------------------------------------------------------------ run
    async def maintenance_once(self) -> None:
        """Channels queued from the UI, media requested by the reader, avatars.

        Runs every cycle alongside catchup. Media is lazy -- these queues only
        fill when a post is actually opened -- so on a quiet day this is nearly
        a no-op and costs nothing.
        """
        # Normally the media poller has already picked these up within seconds;
        # this is the backstop. The guard makes a second call a no-op.
        await self.subscribe_pending()
        await self.run_backfill_requests()

        try:
            got = await fetch_media.drain_media_queue(self.client)
            if got:
                print(f"media: cached {got // 1024} KiB")
        except Exception as exc:  # noqa: BLE001
            self.stats["errors"] += 1
            print(f"media drain error: {type(exc).__name__}: {exc}")

        try:
            n = await fetch_media.refresh_avatars(self.client)
            if n:
                print(f"avatars: cached {n}")
        except Exception as exc:  # noqa: BLE001
            self.stats["errors"] += 1
            print(f"avatar refresh error: {type(exc).__name__}: {exc}")

        try:
            n = await backfill_entities.backfill_entity_urls(self.client)
            if n:
                # Rebuild html for the posts just repaired, so links appear
                # without waiting for a separate manual pass.
                from tgreader import render_html
                render_html.rebuild_html_for_batch()
        except Exception as exc:  # noqa: BLE001
            self.stats["errors"] += 1
            print(f"entity backfill error: {type(exc).__name__}: {exc}")

        try:
            await self.refetch_empty_posts()
        except Exception as exc:  # noqa: BLE001
            self.stats["errors"] += 1
            print(f"empty-post refetch error: {type(exc).__name__}: {exc}")

        try:
            media.evict()
        except Exception as exc:  # noqa: BLE001
            print(f"cache eviction error: {type(exc).__name__}: {exc}")

        if time.monotonic() - self._last_rollup >= ROLLUP_INTERVAL_S:
            try:
                results = health.rollup()
                self._last_rollup = time.monotonic()
                print(f"health: recomputed {len(results)} channel(s)")
            except Exception as exc:  # noqa: BLE001
                self.stats["errors"] += 1
                print(f"health rollup error: {type(exc).__name__}: {exc}")

    async def subscribe_pending(self) -> int:
        """Subscribe and backfill channels queued from the Add page.

        This used to run only inside maintenance_once, i.e. once per
        CATCHUP_INTERVAL_S (10 minutes), while the page promised "about 5
        minutes" and showed 'queued' with no progress the whole time. The
        media poller now starts it as a background task as soon as a row is
        queued; `_subscribing` keeps two passes from overlapping.
        """
        if self._subscribing:
            return 0
        self._subscribing = True
        try:
            try:
                added = await fetch_media.drain_pending_channels(self.client)
            except Exception as exc:  # noqa: BLE001
                self.stats["errors"] += 1
                print(f"pending-channel drain error: {type(exc).__name__}: {exc}")
                return 0
            for handle in added:
                try:
                    entity = await self.client.get_entity(handle)
                    self._track(entity, handle)
                    print(f"  subscribed @{handle} -> backfilling")
                    count = await self.backfill(handle)
                    db.set_pending_channel_status(
                        handle, "subscribed",
                        f"{count} posts from the last {BACKFILL_DAYS} days",
                        from_status="backfilling")
                    print(f"  @{handle}: backfilled {count} posts")
                except Exception as exc:  # noqa: BLE001
                    self.stats["errors"] += 1
                    db.set_pending_channel_status(
                        handle, "failed", f"{type(exc).__name__}: {exc}"[:300],
                        from_status="backfilling")
                    print(f"  ! @{handle}: subscribe/backfill failed: {type(exc).__name__}: {exc}")
            return len(added)
        finally:
            self._subscribing = False

    def _start_pending_if_queued(self) -> None:
        """From the poller: kick off queued subscriptions and deep backfills
        without blocking media."""
        if self._pending_task and not self._pending_task.done():
            return
        if db.queued_channel_count() and not self._subscribing:
            self._pending_task = asyncio.create_task(self.subscribe_pending())
        elif db.queued_backfills() and not self._deep_backfilling:
            self._pending_task = asyncio.create_task(self.run_backfill_requests())

    async def run_forever(self) -> None:
        print("Ingest worker running. Ctrl-C to stop.\n")
        while True:
            await asyncio.sleep(CATCHUP_INTERVAL_S)
            try:
                n = await self.catchup_once()
                if n:
                    print(f"catchup: +{n} posts")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.stats["errors"] += 1
                print(f"catchup error: {type(exc).__name__}: {exc}")
            try:
                await self.maintenance_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.stats["errors"] += 1
                print(f"maintenance error: {type(exc).__name__}: {exc}")

    async def poll_media_forever(self) -> None:
        """Drain the media queue on a short interval, alongside catchup.

        This exists because the reader UI is synchronous from the user's point
        of view: opening a post requests an image, and the browser gives up
        after ~25s. Draining only once per CATCHUP_INTERVAL_S (10 min) meant the
        image essentially never appeared within the user's patience -- the
        queue worked, the timing did not.

        Kept as a separate task so a long media download delays the next tick
        rather than the catchup loop, and so cancellation is clean.
        """
        print(f"media poller running (every {MEDIA_POLL_INTERVAL_S}s)\n")
        while True:
            await asyncio.sleep(MEDIA_POLL_INTERVAL_S)
            try:
                self.forget_removed()
                self._start_pending_if_queued()
            except Exception as exc:  # noqa: BLE001
                print(f"pending-channel check error: {type(exc).__name__}: {exc}")
            try:
                rows = media.pending()
                if not rows:
                    continue
                got = await fetch_media.drain_media_queue(self.client, limit=5)
                if got:
                    print(f"media: cached {got // 1024} KiB")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.stats["errors"] += 1
                print(f"media poller error: {type(exc).__name__}: {exc}")


async def main() -> int:
    config = load_config()
    if not config.has_api_credentials:
        print("Missing TELEGRAM_API_ID / TELEGRAM_API_HASH")
        return 1

    db.apply_migrations()
    print(f"database ready: {db.DB_PATH}")
    released = media.release_claims()
    if released:
        print(f"media: released {released} claim(s) left by the previous run")
    requeued = db.requeue_interrupted_channels()
    if requeued:
        print(f"channels: requeued {requeued} backfill(s) interrupted by the previous run")
    requeued = db.requeue_interrupted_backfills()
    if requeued:
        print(f"channels: requeued {requeued} deep backfill(s) interrupted by the previous run")

    client = TelegramClient(str(config.session_path), config.api_id, config.api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        print("Session not authorized -- run: python -m tgreader.ingest.login")
        return 1

    worker = IngestWorker(client)
    await worker.subscribe()
    if not worker.handles:
        print("No channels to watch. Add one with: python -m tgreader.cli add-channel <handle>")
        return 1

    print(f"\nwatching {len(worker.handles)} channel(s): {', '.join(worker.handles)}")
    print("first catchup in 10s...\n")
    await asyncio.sleep(10)
    n = await worker.catchup_once()
    print(f"initial catchup: {n} new posts\n")

    # Two loops: catchup (slow) and the media poller (fast). Gathering them
    # means one slow media download cannot delay message ingestion.
    media_task = asyncio.create_task(worker.poll_media_forever())
    try:
        await worker.run_forever()
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("\nstopping")
    finally:
        media_task.cancel()
        try:
            await media_task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        print(f"stats: {worker.stats}")
        await client.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))