"""Phase 1 gate: does ingest survive an abrupt kill?

Durability claims are worthless without a test that kills the process mid-write.
This one:

1. Snapshots a channel's msg_id set.
2. Starts a backfill and SIGKILLs it partway through (SIGKILL: no cleanup, no
   flush, no atexit -- the harshest realistic case).
3. Restarts and completes.
4. Asserts the final set is a superset of the snapshot with NO duplicates.

A gap would mean a reader silently misses posts; a duplicate would mean the
same post renders twice and inflates the counts that Phase 4 scores on.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from tgreader import db  # noqa: E402

TARGET_HANDLE = "second_example"
KILL_AFTER_S = 2.0


def _ids_for(db_path: Path, handle: str) -> set[int]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        select p.msg_id from posts p
          join channels c on c.id = p.channel_id
         where c.handle = ?
        """,
        (handle,),
    ).fetchall()
    conn.close()
    return {r["msg_id"] for r in rows}


async def _child_backfill(handle: str, days: int) -> int:
    from telethon import TelegramClient

    from tgreader.config import load_config
    from tgreader.ingest.worker import IngestWorker

    config = load_config()
    client = TelegramClient(str(config.session_path), config.api_id, config.api_hash)
    await client.connect()
    worker = IngestWorker(client)
    n = await worker.backfill(handle, days)
    await client.disconnect()
    return n


async def _child_torn_write(db_path: Path, handle: str) -> int:
    """Simulate a torn write WITHOUT the network.

    A real fork-and-SIGKILL races the network: the first run killed the child
    before it wrote anything (+0 rows), so the gate asserted nothing. This path
    writes half the rows, then dies *inside* an open transaction, which is the
    exact interruption the durability claim is about -- and it is deterministic.
    """
    conn = db.connect(db_path)
    conn.execute("begin")
    cid = conn.execute("select id from channels where handle = ?", (handle,)).fetchone()["id"]
    existing = [r["msg_id"] for r in conn.execute(
        "select msg_id from posts where channel_id = ? order by msg_id", (cid,)
    )]
    # Write a batch of *new* ids, then abandon the transaction.
    for i in range(1, 26):
        try:
            conn.execute(
                "insert into posts (channel_id, msg_id, date, post_url, text, stem_text) "
                "values (?,?,?,?,?,?)",
                (cid, 900000 + i, f"2026-10-01T00:{i:02d}:00+00:00",
                 f"https://t.me/{handle}/{900000 + i}", "torn write probe",
                 "torn write probe"),
            )
        except sqlite3.IntegrityError:
            pass
    # No commit: os._exit below leaves the transaction open and uncommitted.
    return len(existing)


def main() -> int:
    from tgreader.config import load_config

    config = load_config()
    if not config.has_api_credentials or not config.session_path.exists():
        print("No credentials/session -- run preflight first.")
        return 2

    db.apply_migrations()
    db_path = db.DB_PATH

    if db.get_channel(TARGET_HANDLE) is None:
        print(f"@{TARGET_HANDLE} must be in the database before this gate.")
        return 2

    before = _ids_for(db_path, TARGET_HANDLE)
    print(f"before: {len(before)} posts for @{TARGET_HANDLE}")

    # --- child 1: torn write, dies inside an open transaction ---
    child = os.fork()
    if child == 0:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, 1)
        try:
            asyncio.run(_child_torn_write(db_path, TARGET_HANDLE))
        except Exception:
            pass
        os._exit(0)  # skips the implicit rollback -- WAL recovery must handle it

    os.waitpid(child, 0)
    mid = _ids_for(db_path, TARGET_HANDLE)
    torn_visible = len(mid - before)
    print(f"after torn write: {len(mid)} posts  (+{torn_visible} visible from an uncommitted txn)")
    if torn_visible:
        print("  !! uncommitted rows are visible -- transactions are not atomic")

    # --- child 2: killed by SIGKILL mid-network-backfill ---
    child = os.fork()
    if child == 0:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, 1)
        try:
            asyncio.run(_child_backfill(TARGET_HANDLE, 30))
        except Exception:
            pass
        os._exit(0)

    time.sleep(KILL_AFTER_S)
    try:
        os.kill(child, signal.SIGKILL)
        os.waitpid(child, 0)
        print("child SIGKILLed mid-backfill")
    except ProcessLookupError:
        print("child finished before the kill (channel backfill is fast)")

    killed = _ids_for(db_path, TARGET_HANDLE)
    print(f"after SIGKILL: {len(killed)} posts")

    # --- recovery: complete the backfill on a fresh process ---
    recovered = asyncio.run(_child_backfill(TARGET_HANDLE, 30))
    print(f"recovery backfill wrote {recovered} rows")

    after = _ids_for(db_path, TARGET_HANDLE)

    # --- assertions ---
    conn = sqlite3.connect(db_path)
    # row_factory is per-connection; without it row["t"] raised TypeError.
    conn.row_factory = sqlite3.Row
    dupes = conn.execute(
        """
        select channel_id, msg_id, count(*) c
          from posts group by channel_id, msg_id having c > 1
        """
    ).fetchall()
    total = conn.execute("select count(*) t from posts").fetchone()
    distinct = conn.execute(
        "select count(*) d from (select distinct channel_id, msg_id from posts)"
    ).fetchone()
    torn_leaked = conn.execute(
        "select count(*) n from posts where msg_id >= 900000"
    ).fetchone()["n"]
    conn.close()

    gates = {
        "no_data_loss_after_kill": before.issubset(after),
        "no_duplicate_rows": not dupes,
        "global_totals_consistent": total["t"] == distinct["d"],
        "uncommitted_write_rolled_back": torn_leaked == 0,
        "recovered_at_least_as_much": len(after) >= len(before),
    }

    print("\n" + "=" * 52)
    print("PHASE 1 DURABILITY GATE")
    for name, ok in gates.items():
        print(f"  [{'PASS' if ok else 'FAIL'}] {name.replace('_', ' ')}")
    print(f"  rows: total={total['t']} distinct={distinct['d']} torn_leaked={torn_leaked}")
    if dupes:
        print(f"  duplicate groups: {len(dupes)}")
    if not before.issubset(after):
        print(f"  lost {len(before - after)} ids")
    print(f"VERDICT: {'PASS' if all(gates.values()) else 'FAIL'}")
    print("=" * 52)
    return 0 if all(gates.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())