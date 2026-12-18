"""Diagnostics: the vitals worth being able to see at a glance.

Everything here is cheap to compute and answers a question that has actually
come up on this project: is the thing silently failing?

- Cache size on disk and whether it is heading for the eviction cap
- Per-channel freshness, so a dead channel is visible rather than inferred
- Media queue health, including failed rows and why they failed
- Flood-wait state -- whether the account is currently penalised
- Database size and row counts
- Service liveness (is the worker actually running?)

Deliberately read-only and local: nothing here touches Telegram.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tgreader import db, media


def _human(num: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(num) < 1024:
            return f"{num:.1f} {unit}" if unit != "B" else f"{int(num)} B"
        num /= 1024
    return f"{num:.1f} TiB"


def _dir_size(path: Path) -> tuple[int, int]:
    """(total bytes, file count) for a directory tree."""
    total = files = 0
    if not path.exists():
        return 0, 0
    for entry in path.rglob("*"):
        if entry.is_file():
            try:
                total += entry.stat().st_size
                files += 1
            except OSError:
                continue
    return total, files


def _days_ago(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        when = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - when).total_seconds() / 86400


def cache_report() -> dict:
    root = media.cache_root()
    media_bytes, media_files = _dir_size(root / "media")
    avatar_bytes, avatar_files = _dir_size(root / "avatars")
    total = media_bytes + avatar_bytes

    db_size = db.DB_PATH.stat().st_size if db.DB_PATH.exists() else 0

    cap = media.MEDIA_MAX_BYTES
    return {
        "media_bytes": media_bytes,
        "media_files": media_files,
        "avatar_bytes": avatar_bytes,
        "avatar_files": avatar_files,
        "total_bytes": total,
        "db_bytes": db_size,
        "cap_bytes": cap,
        "pct_of_cap": round(total / cap * 100, 2) if cap else 0.0,
        "human_total": _human(total),
        "human_media": _human(media_bytes),
        "human_avatar": _human(avatar_bytes),
        "human_db": _human(db_size),
        "human_cap": _human(cap),
        "root": str(root),
    }


def queue_report() -> dict:
    conn = db.get_connection()
    rows = conn.execute("select last_error, attempts from media_queue").fetchall()
    errors: dict[str, int] = {}
    for r in rows:
        if r["last_error"]:
            key = r["last_error"].split(":")[0][:80]
            errors[key] = errors.get(key, 0) + 1
    return {
        "pending": len(rows),
        "failed": conn.execute(
            "select count(*) c from media_queue where last_error is not null"
        ).fetchone()["c"],
        "top_errors": sorted(errors.items(), key=lambda kv: -kv[1])[:5],
    }


def channels_report() -> list[dict]:
    out = []
    for row in db.list_channels():
        out.append({
            "handle": row["handle"],
            "title": row["title"],
            "unread": db.unread_count(row["handle"]),
            "posts": db.count_posts(row["id"]),
            "days_since_post": _days_ago(row["last_post_at"]),
            "starred": bool(row["starred"]),
            "has_avatar": bool(row["photo_url"]),
        })
    return sorted(out, key=lambda r: (r["days_since_post"] is None, -(r["days_since_post"] or 0)))


def flood_report() -> dict:
    """Read the persisted flood ledger. A high value means the account is
    currently in a penalty box, which explains slow or missing ingest."""
    ledger = Path(__file__).resolve().parent.parent.parent / ".flood_ledger.json"
    if not ledger.exists():
        return {"in_cooldown": False, "seconds_remaining": 0, "note": "no flood waits recorded"}
    try:
        data = json.loads(ledger.read_text())
    except (json.JSONDecodeError, OSError):
        return {"in_cooldown": False, "seconds_remaining": 0, "note": "ledger unreadable"}
    until = data.get("cooldown_until") or data.get("until") or 0
    remaining = max(0, int(until - datetime.now(timezone.utc).timestamp()))
    return {"in_cooldown": remaining > 0, "seconds_remaining": remaining}


def worker_report() -> dict:
    """Is the ingest worker actually alive? A dead worker looks exactly like a
    quiet channel, and the two are hard to tell apart from the feed alone."""
    alive = False
    started = None
    try:
        out = subprocess.run(
            ["pgrep", "-af", "tgreader.ingest.worker"],
            capture_output=True, text=True, timeout=5,
        )
        alive = out.returncode == 0 and "tgreader.ingest.worker" in out.stdout
    except (OSError, subprocess.SubprocessError):
        pass

    try:
        started_out = subprocess.run(
            ["pgrep", "-o", "-f", "tgreader.ingest.worker"],
            capture_output=True, text=True, timeout=5,
        )
        oldest = started_out.stdout.strip().splitlines()
        if oldest:
            epoch = _proc_start(oldest[0].strip())
            if epoch:
                started = datetime.fromtimestamp(epoch, tz=timezone.utc)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass

    return {"alive": alive, "started": started.isoformat() if started else None}


def _proc_start(pid: str) -> float:
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", pid],
                             capture_output=True, text=True, timeout=5)
        return datetime.strptime(out.stdout.strip(), "%a %b %d %H:%M:%S %Y").replace(
            tzinfo=timezone.utc).timestamp()
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0


def retention_report() -> dict:
    """Post age spread, to confirm the retention prune is still working."""
    conn = db.get_connection()
    row = conn.execute(
        "select min(date) oldest, max(date) newest, count(*) n from posts"
    ).fetchone()
    oldest = _days_ago(row["oldest"])
    return {
        "posts": row["n"],
        "oldest_days": round(oldest, 1) if oldest is not None else None,
        "newest_days": round(_days_ago(row["newest"]) or 0, 2),
        "retention_days": media.MEDIA_TTL_SECONDS // 86400,
    }


def full_report() -> dict:
    return {
        "generated_at": db.utcnow(),
        "cache": cache_report(),
        "queue": queue_report(),
        "channels": channels_report(),
        "flood": flood_report(),
        "worker": worker_report(),
        "retention": retention_report(),
        "stats": db.db_stats(),
        "disk": {
            "free_bytes": shutil.disk_usage("/").free,
            "human_free": _human(shutil.disk_usage("/").free),
        },
    }