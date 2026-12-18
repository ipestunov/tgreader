"""Validate migrations by EXECUTING them against the real engine.

The schema is SQLite, so the only meaningful test is to run it in sqlite3 --
`pglast` was used while the schema was Postgres, and the dialect-leak test
below guards against a Postgres migration being pasted back in by mistake.

These tests caught a genuine error while the schema was Postgres:
`unique (run_date, scope_type, coalesce(scope_ref,''))`, which Postgres rejects
because a UNIQUE constraint admits only column references, not expressions. It
is now a unique index over the coalesced value. They also verify that the
triggers (last_post_at watermark, FTS sync) actually fire, since a schema that
creates cleanly but does not work is worse than no schema.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS = sorted((ROOT / "migrations").glob("*.sql"))


def apply_all(conn: sqlite3.Connection) -> None:
    for migration in MIGRATIONS:
        conn.executescript(migration.read_text(encoding="utf-8"))


@pytest.fixture()
def fresh_db(tmp_path: Path):
    conn = sqlite3.connect(tmp_path / "test.db")
    conn.execute("pragma foreign_keys = on")
    apply_all(conn)
    yield conn
    conn.close()


@pytest.mark.parametrize("migration", MIGRATIONS, ids=lambda p: p.name)
def test_migration_executes(tmp_path: Path, migration: Path):
    """Apply migrations cumulatively, in filename order.

    A later migration legitimately depends on earlier ones (002 normalizes
    columns that 001 creates), so running one in isolation on an empty database
    is not a valid test of it.
    """
    conn = sqlite3.connect(tmp_path / "one.db")
    for candidate in MIGRATIONS:
        conn.executescript(candidate.read_text(encoding="utf-8"))
        if candidate == migration:
            break
    assert conn.execute("select count(*) from sqlite_master").fetchone()[0] > 0
    conn.close()


def test_timestamp_normalization_migration(tmp_path: Path):
    """002 must convert space-separated timestamps to 'T' form, and be a no-op
    on rows already in the target format."""
    conn = sqlite3.connect(tmp_path / "ts.db")
    for candidate in MIGRATIONS:
        conn.executescript(candidate.read_text(encoding="utf-8"))
    conn.execute("insert into channels(handle,title) values('x','X')")
    conn.execute(
        "insert into posts(channel_id,msg_id,date,post_url,fetched_at) "
        "values(1,1,'2026-09-21 18:46:12+00:00','u','2026-10-21 18:45:16')"
    )
    # Re-run 002 over the migrated row.
    conn.executescript((ROOT / "migrations" / "002_normalize_timestamps.sql").read_text())
    row = conn.execute("select date, fetched_at from posts").fetchone()
    assert row[0] == "2026-09-21T18:46:12+00:00", row[0]
    assert row[1] == "2026-10-21T18:45:16+00:00", row[1]

    # Idempotent: a second pass changes nothing.
    conn.executescript((ROOT / "migrations" / "002_normalize_timestamps.sql").read_text())
    again = conn.execute("select date, fetched_at from posts").fetchone()
    assert tuple(again) == tuple(row)
    conn.close()


def test_window_query_is_format_independent(tmp_path: Path):
    """The bug in one assertion: after normalization, a 'T'-separated cutoff
    must match every row a space-separated cutoff would."""
    conn = sqlite3.connect(tmp_path / "win.db")
    for candidate in MIGRATIONS:
        conn.executescript(candidate.read_text(encoding="utf-8"))
    conn.execute("insert into channels(handle,title) values('x','X')")
    for i, day in enumerate(("2026-09-21", "2026-10-01", "2026-10-22"), start=1):
        conn.execute(
            "insert into posts(channel_id,msg_id,date,post_url) values(1,?,?,'u')",
            (i, f"{day}T00:00:00+00:00"),
        )
    t_sep = conn.execute(
        "select count(*) from posts where date >= ?", ("2026-10-01T00:00:00+00:00",)
    ).fetchone()[0]
    space = conn.execute(
        "select count(*) from posts where date >= ?", ("2026-10-01 00:00:00+00:00",)
    ).fetchone()[0]
    assert t_sep == space == 2, f"format-dependent window: T={t_sep} space={space}"
    conn.close()


def test_migrations_are_idempotent(fresh_db: sqlite3.Connection):
    """Re-running a migration must not fail — the worker re-applies on boot."""
    apply_all(fresh_db)


def test_schema_has_the_tables_the_plan_requires(fresh_db: sqlite3.Connection):
    tables = {r[0] for r in fresh_db.execute("select name from sqlite_master where type='table'")}
    for table in (
        "channels",
        "posts",
        "folders",
        "tags",
        "channel_stats",
        "feed_tokens",
        "digests",
        "digest_items",
        "digest_render",
        "classification_suggestions",
        "posts_fts",
    ):
        assert table in tables, f"missing table: {table}"


def test_no_postgres_dialect_leaks_in():
    """Guards against pasting a Postgres migration back into a SQLite project.

    Comments are stripped first: the schema legitimately *mentions* Postgres
    types while explaining what it replaced.
    """
    text = "\n".join(m.read_text(encoding="utf-8") for m in MIGRATIONS).lower()
    code = "\n".join(
        line.split("--", 1)[0] for line in text.splitlines()
    )
    for token in ("bigserial", "timestamptz", "jsonb", "bigint", "gin (", "plpgsql", "text[]"):
        assert token not in code, f"Postgres-only syntax present: {token}"


def test_posts_unique_per_channel_message(fresh_db: sqlite3.Connection):
    """Idempotent re-ingest depends on this constraint."""
    fresh_db.execute("insert into channels(handle,title) values('durov','Durov')")
    cid = fresh_db.execute("select id from channels where handle='durov'").fetchone()[0]
    fresh_db.execute(
        "insert into posts(channel_id,msg_id,date,post_url) values(?,?,?,?)",
        (cid, 1, "2026-10-20T10:00:00+00:00", "https://t.me/durov/1"),
    )
    with pytest.raises(sqlite3.IntegrityError):
        fresh_db.execute(
            "insert into posts(channel_id,msg_id,date,post_url) values(?,?,?,?)",
            (cid, 1, "2026-10-20T10:00:00+00:00", "dup"),
        )


def test_last_post_at_trigger_updates_watermark(fresh_db: sqlite3.Connection):
    fresh_db.execute("insert into channels(handle,title) values('x','X')")
    cid = fresh_db.execute("select id from channels where handle='x'").fetchone()[0]
    fresh_db.execute(
        "insert into posts(channel_id,msg_id,date,post_url) values(?,?,?,?)",
        (cid, 5, "2026-10-20T10:00:00+00:00", "u"),
    )
    got = fresh_db.execute("select last_post_at from channels where id=?", (cid,)).fetchone()[0]
    assert got == "2026-10-20T10:00:00+00:00"


def test_fts_trigger_indexes_stem_text(fresh_db: sqlite3.Connection):
    """Russian FTS depends on the trigger mirroring posts.stem_text into FTS5."""
    fresh_db.execute("insert into channels(handle,title) values('y','Y')")
    cid = fresh_db.execute("select id from channels where handle='y'").fetchone()[0]
    fresh_db.execute(
        "insert into posts(channel_id,msg_id,date,post_url,stem_text) values(?,?,?,?,?)",
        (cid, 1, "2026-10-20T10:00:00+00:00", "u", "путин обвинил захаров"),
    )
    hits = fresh_db.execute(
        "select count(*) from posts_fts where posts_fts match 'захаров'"
    ).fetchone()[0]
    assert hits == 1, "FTS trigger did not mirror stem_text"


def test_media_is_json_not_binary(fresh_db: sqlite3.Connection):
    """Media is metadata-only by contract (cache_media is a later phase)."""
    cols = {r[1].upper(): r[2].upper() for r in fresh_db.execute("pragma table_info(posts)")}
    assert "MEDIA" in cols
    assert "BLOB" not in cols["MEDIA"], "binary media column would violate cache policy"