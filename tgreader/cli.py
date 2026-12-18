"""Operator CLI: add channels, backfill, inspect the database.

    python -m tgreader.cli init
    python -m tgreader.cli add-channel @durov [--backfill-days 30]
    python -m tgreader.cli backfill @durov
    python -m tgreader.cli list
    python -m tgreader.cli stats
    python -m tgreader.cli catchup
    python -m tgreader.cli digest [--date YYYY-MM-DD] [--dry-run] [--no-llm]
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tgreader import db  # noqa: E402
from tgreader.config import load_config  # noqa: E402


async def _add_channel(args) -> int:
    from telethon import TelegramClient

    config = load_config()
    if not config.has_api_credentials:
        print("Missing TELEGRAM_API_ID / TELEGRAM_API_HASH")
        return 1

    db.apply_migrations()
    client = TelegramClient(str(config.session_path), config.api_id, config.api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        print("Not authorized -- run: python -m tgreader.ingest.login")
        return 1

    from tgreader.ingest.ratelimit import FloodWaitLedger, RateLimiter
    from tgreader.ingest.worker import LEDGER_PATH

    limiter = RateLimiter()
    ledger = FloodWaitLedger(LEDGER_PATH)
    limiter.wait()
    try:
        entity = await client.get_entity(args.handle)
    except Exception as exc:  # noqa: BLE001
        print(f"Cannot resolve @{args.handle}: {type(exc).__name__}: {exc}")
        await client.disconnect()
        return 1

    username = getattr(entity, "username", None)
    handle = (username or args.handle.lstrip("@")).lower()
    channel_id = db.upsert_channel(
        handle=handle,
        title=entity.title,
        about=getattr(entity, "about", None),
        participants_count=getattr(entity, "participants_count", None),
        is_private=username is None,
    )
    print(f"added @{handle} -> {entity.title!r} (id {channel_id})")

    if args.backfill_days > 0:
        from tgreader.ingest.worker import IngestWorker

        worker = IngestWorker(client)
        worker.entities[entity.id] = (handle, None)
        worker.ledger = ledger
        count = await worker.backfill(handle, args.backfill_days)
        print(f"backfilled {count} posts from the last {args.backfill_days} days")

    await client.disconnect()
    return 0


async def _backfill(args) -> int:
    """Re-pull history for a channel already in the database."""
    from telethon import TelegramClient

    from tgreader.ingest.worker import IngestWorker

    config = load_config()
    if not config.has_api_credentials:
        print("Missing TELEGRAM_API_ID / TELEGRAM_API_HASH")
        return 1

    db.apply_migrations()
    handle = args.handle.lstrip("@").lower()
    if not db.get_channel(handle):
        print(f"@{handle} is not in the database. Add it first: add-channel @{handle}")
        return 1

    client = TelegramClient(str(config.session_path), config.api_id, config.api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        print("Not authorized -- run: python -m tgreader.ingest.login")
        return 1

    worker = IngestWorker(client)
    count = await worker.backfill(handle, args.days)
    await client.disconnect()
    print(f"backfilled {count} posts from the last {args.days} days")
    return 0


def _list(_args) -> int:
    db.apply_migrations()
    rows = db.list_channels()
    if not rows:
        print("No channels yet. Try: python -m tgreader.cli add-channel @durov")
        return 0
    for row in rows:
        stars = "*" if row["starred"] else " "
        unread = db.unread_count(row["handle"])
        print(
            f"{stars} @{row['handle']:<24} {row['title'][:34]:<34} "
            f"unread={unread:<5} last={row['last_post_at'] or 'never'}"
        )
    return 0


def _stats(_args) -> int:
    db.apply_migrations()
    info = db.db_stats()
    print("database")
    for key, value in info.items():
        print(f"  {key:9}: {value}")
    return 0


async def _catchup(_args) -> int:
    from telethon import TelegramClient

    from tgreader.ingest.worker import IngestWorker

    config = load_config()
    client = TelegramClient(str(config.session_path), config.api_id, config.api_hash)
    await client.connect()
    worker = IngestWorker(client)
    await worker.subscribe()
    n = await worker.catchup_once()
    await client.disconnect()
    print(f"catchup complete: {n} posts written")
    return 0


def _serve(_args) -> int:
    from tgreader.web.app import serve

    return serve()


def _stats_rollup(args) -> int:
    from tgreader import stats

    db.apply_migrations()
    results = stats.rollup(args.window_days)
    for r in sorted(results, key=lambda x: -x["noise_score"]):
        print(f"@{r['handle']:<22} noise={r['noise_score']:>5} dead={r['dead_score']:>5}  {r['verdict']}")
    return 0


def _digest(args) -> int:
    """Generate (or audit) the daily digest. Pure SQL + one model call; never
    touches Telegram, so this is safe to run any time."""
    from tgreader import digest

    db.apply_migrations()
    result = digest.generate(run_date=args.date, dry_run=args.dry_run, no_llm=args.no_llm)
    if args.dry_run:
        print(f"digest dry-run {result['run_date']}  window {result['window'][0]} -> {result['window'][1]}")
        for handle, audit in sorted(result["channels"].items()):
            note = "  (favorite: every post)" if audit["starred"] else ""
            print(f"  @{handle:<24} {audit['selected']:>3} posts{note}")
        for p in result["posts"]:
            print(f"    {p['reason']:<10} {p['date'][:16]}  views={p['views'] or 0:<6}"
                  f"  @{p['handle']:<20} {p['text']}")
        print(f"total: {result['count']} posts selected")
    else:
        print(f"digest {result['run_date']}: {result['stories']} stories,"
              f" {result['posts']} posts, {result['channels']} channels"
              f" ({result['model']}, id {result['digest_id']})")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tgreader", description="Channel reader operator CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="create the database and apply migrations")
    p_init.set_defaults(func=lambda a: (print(f"applied: {db.apply_migrations()}"), 0)[1])

    p_add = sub.add_parser("add-channel", help="add a channel and optionally backfill")
    p_add.add_argument("handle")
    p_add.add_argument("--backfill-days", type=int, default=30)
    p_add.set_defaults(func=_add_channel)

    p_bf = sub.add_parser("backfill", help="backfill an existing channel")
    p_bf.add_argument("handle")
    p_bf.add_argument("--days", type=int, default=30)
    p_bf.set_defaults(func=_backfill)

    p_list = sub.add_parser("list", help="list channels")
    p_list.set_defaults(func=_list)

    p_stats = sub.add_parser("stats", help="database counters")
    p_stats.set_defaults(func=_stats)

    p_cu = sub.add_parser("catchup", help="run one catch-up poll now")
    p_cu.set_defaults(func=_catchup)

    p_serve = sub.add_parser("serve", help="run the web UI")
    p_serve.set_defaults(func=_serve)

    p_health = sub.add_parser("stats-rollup", help="recompute channel health scores")
    p_health.add_argument("--window-days", type=int, default=30)
    p_health.set_defaults(func=_stats_rollup)

    p_digest = sub.add_parser("digest", help="generate or audit the daily digest")
    p_digest.add_argument("--date", help="run date, YYYY-MM-DD (default: today UTC)")
    p_digest.add_argument("--dry-run", action="store_true",
                          help="print the selection audit only; no writes, no model call")
    p_digest.add_argument("--no-llm", action="store_true",
                          help="deterministic per-channel render, no model call")
    p_digest.set_defaults(func=_digest)

    args = parser.parse_args(argv)
    result = args.func(args)
    if asyncio.iscoroutine(result):
        return asyncio.run(result)
    return result


if __name__ == "__main__":
    raise SystemExit(main())