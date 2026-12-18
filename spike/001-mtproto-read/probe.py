"""Phase 0 gate probe: prove the MTProto read path end to end.

Reads real messages from several channels and asserts the fields the whole
system depends on, then measures flood-waits, memory and throughput.

    .venv/bin/python spike/001-mtproto-read/probe.py

Writes a JSON report to out/ and prints a verdict. Exit code 0 = gate passed.
"""

from __future__ import annotations

import asyncio
import json
import resource
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from telethon import TelegramClient  # noqa: E402

from tgreader.config import load_config  # noqa: E402
from tgreader.ingest.extract import message_to_post  # noqa: E402
from tgreader.ingest.ratelimit import FloodWaitLedger, RateLimiter  # noqa: E402

OUT_DIR = Path(__file__).resolve().parent / "out"

# Fields every post row must carry, regardless of content type.
REQUIRED_FIELDS = ("msg_id", "date", "post_url", "fingerprint")
GATE_MAX_FLOOD_WAIT = 60

# A post must carry SOME signal. Album members and media-only posts legitimately
# have empty text (verified 2026-10-21 against example_channel/second_example: raw
# Telegram .message is '' for album members carrying only a photo/video), so
# "text is non-empty" is the wrong requirement -- "text OR media metadata" is
# the right one. Requiring text marked a correct extractor as broken.
MIN_TEXT_COVERAGE = 0.30


def rss_mib() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


async def fetch_with_flood_guard(client: TelegramClient, entity, limit: int, flood_waits: list[float]) -> list:
    """get_messages with FloodWait handling.

    A flood wait is recorded (and slept out) rather than raised, so a single
    hiccup doesn't invalidate the whole channel probe.
    """
    for attempt in range(4):
        try:
            return await client.get_messages(entity, limit=limit)
        except Exception as exc:  # noqa: BLE001
            name = type(exc).__name__
            if "Flood" not in name:
                raise
            seconds = float(getattr(exc, "seconds", 0) or 0)
            flood_waits.append(seconds)
            print(f"    FloodWait {seconds:.0f}s -- sleeping (attempt {attempt + 1}/4)")
            await asyncio.sleep(min(seconds, 30))
    return []


async def probe_channel(client: TelegramClient, handle: str, limit: int = 50) -> dict:
    started = time.monotonic()
    flood_waits: list[float] = []
    album_groups: set[int] = set()
    media_kinds: set[str] = set()
    missing_fields: set[str] = set()
    links_seen: list[str] = []
    samples: list[dict] = []
    posts: list[dict] = []

    try:
        entity = await client.get_entity(handle)
    except Exception as exc:  # noqa: BLE001
        return {
            "handle": handle,
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "elapsed_s": round(time.monotonic() - started, 2),
        }

    # Batch read: one round trip for the page, then one for the remainder.
    messages = await fetch_with_flood_guard(client, entity, limit, flood_waits)
    for message in messages:
        post = message_to_post(message, entity.id, handle)
        for field in REQUIRED_FIELDS:
            if post.get(field) in (None, ""):
                missing_fields.add(field)
        # Text is optional (album members / media-only posts); media metadata
        # satisfies the signal requirement in its place.
        if not (post["text"].strip() or post["media"]):
            missing_fields.add("text_or_media")
        if post.get("grouped_id"):
            album_groups.add(post["grouped_id"])
        for item in post["media"]:
            media_kinds.add(item["type"])
        if post["links"]:
            links_seen.extend(post["links"][:3])
        posts.append(post)
        if len(samples) < 3:
            samples.append(
                {
                    "msg_id": post["msg_id"],
                    "date": post["date"].isoformat(),
                    "text": (post["text"] or "")[:180],
                    "views": post["views"],
                    "forwards": post["forwards"],
                    "has_media": bool(post["media"]),
                    "links": post["links"][:2],
                    "url": post["post_url"],
                }
            )

    with_text = sum(1 for p in posts if p["text"].strip())
    with_views = sum(1 for p in posts if p["views"] is not None)
    return {
        "handle": handle,
        "ok": True,
        "channel_id": entity.id,
        "title": entity.title,
        "participants": getattr(entity, "participants_count", None),
        "is_private": bool(getattr(entity, "username", None) is None),
        "posts_read": len(posts),
        "posts_with_text": with_text,
        "text_coverage_pct": round(100 * with_text / len(posts), 1) if posts else 0.0,
        "posts_with_views": with_views,
        "views_coverage_pct": round(100 * with_views / len(posts), 1) if posts else 0.0,
        "album_groups_seen": len(album_groups),
        "media_kinds": sorted(media_kinds),
        "external_links_found": len(links_seen),
        "missing_required_fields": sorted(missing_fields),
        "flood_waits": flood_waits,
        "elapsed_s": round(time.monotonic() - started, 2),
        "samples": samples,
    }


async def probe_history_depth(client: TelegramClient) -> dict:
    """Can we read deep history, or only the ~20-post preview window?"""
    entity = await client.get_entity("telegram")
    count = 0
    oldest = None
    async for message in client.iter_messages(entity, limit=300):
        count += 1
        oldest = message.date
    span_days = None
    if oldest:
        span_days = round((datetime.now(timezone.utc) - oldest).days, 1)
    return {"limit": 300, "iterated": count, "oldest_post": oldest.isoformat() if oldest else None, "history_span_days": span_days}


async def probe_rate_limit() -> dict:
    """Time N limiter-paced calls to confirm the pacing math is sane.

    No network here on purpose: this measures the limiter's own spacing, which
    is the thing that must be right before it wraps real API calls.
    """
    handles = ["telegram", "telegram", "telegram"]
    limiter = RateLimiter(min_interval=0.5, jitter=0.2)
    started = time.monotonic()
    for _handle in handles:
        limiter.wait()
    elapsed = time.monotonic() - started
    return {
        "iterations": len(handles),
        "elapsed_s": round(elapsed, 2),
        "effective_rate_per_s": round(len(handles) / elapsed, 2) if elapsed else None,
    }


async def main() -> int:
    config = load_config()
    if not config.has_api_credentials:
        print("No credentials yet. Run spike/001-mtproto-read/preflight.py to see what's missing.")
        return 2

    session_path = config.session_path
    if not session_path.exists():
        print(f"No session at {session_path}. Run: .venv/bin/python -m tgreader.ingest.login")
        return 2

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(session_path), config.api_id, config.api_hash)

    report: dict = {"run_at": datetime.now(timezone.utc).isoformat(), "channels": []}
    rss_start = rss_mib()

    await client.connect()
    if not await client.is_user_authorized():
        print("Session exists but is not authorized -- re-run login.")
        await client.disconnect()
        return 2
    print(f"Connected as {(await client.get_me()).username or 'authorized user'}")
    print(f"Baseline RSS: {rss_start:.0f} MiB\n")

    handles = config.test_channels or ["telegram"]
    for handle in handles:
        print(f"Probing @{handle} ...")
        result = await probe_channel(client, handle)
        report["channels"].append(result)
        if result["ok"]:
            print(
                f"  {result['posts_read']} posts, views on {result['views_coverage_pct']}% of them, "
                f"{result['album_groups_seen']} album group(s), {result['media_kinds']}"
            )
            if result["missing_required_fields"]:
                print(f"  MISSING FIELDS: {result['missing_required_fields']}")
        else:
            print(f"  FAILED: {result['error']}")

    print("\nHistory depth ...")
    try:
        report["history_depth"] = await probe_history_depth(client)
        print(f"  {report['history_depth']['iterated']} posts spanning {report['history_depth']['history_span_days']} days")
    except Exception as exc:  # noqa: BLE001
        report["history_depth"] = {"error": f"{type(exc).__name__}: {exc}"}
        print(f"  FAILED: {report['history_depth']['error']}")

    report["rate_limit"] = await probe_rate_limit()
    report["memory"] = {"baseline_rss_mib": round(rss_start, 1), "peak_rss_mib": round(rss_mib(), 1)}

    await client.disconnect()

    # ---- verdict ----
    total_flood = sum(len(c.get("flood_waits", [])) for c in report["channels"])
    worst_flood = max((w for c in report["channels"] for w in c.get("flood_waits", [])), default=0)
    failed_channels = [c["handle"] for c in report["channels"] if not c["ok"]]
    missing_fields = {c["handle"]: c["missing_required_fields"] for c in report["channels"] if c.get("missing_required_fields")}
    depth = report.get("history_depth", {})
    deep_ok = depth.get("iterated", 0) >= 100 and (depth.get("history_span_days") or 0) > 30
    rss_ok = report["memory"]["peak_rss_mib"] < 250
    # A channel returning almost no text at all is a real failure mode (wrong
    # entity, or a parse regression), so keep a floor even though empty text is
    # legitimate for album members.
    low_text = [
        c["handle"]
        for c in report["channels"]
        if c["ok"] and c.get("text_coverage_pct", 0) < MIN_TEXT_COVERAGE * 100
    ]

    gates = {
        "channels_readable": len(failed_channels) == 0,
        "required_fields_present": not missing_fields,
        "no_significant_flood_wait": worst_flood <= GATE_MAX_FLOOD_WAIT,
        "deep_history_readable": deep_ok,
        "memory_under_250mib": rss_ok,
        "text_coverage_healthy": not low_text,
    }
    report["gates"] = gates
    report["verdict"] = "PASS" if all(gates.values()) else "FAIL"

    (OUT_DIR / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print("\n" + "=" * 46)
    print("PHASE 0 GATE")
    for name, ok in gates.items():
        print(f"  [{'PASS' if ok else 'FAIL'}] {name.replace('_', ' ')}")
    if failed_channels:
        print(f"  unreadable: {', '.join(failed_channels)}")
    if missing_fields:
        print(f"  missing fields: {missing_fields}")
    print(f"  peak RSS: {report['memory']['peak_rss_mib']:.0f} MiB, flood waits: {total_flood} (worst {worst_flood:.0f}s)")
    print(f"  report: {OUT_DIR / 'report.json'}")
    print(f"VERDICT: {report['verdict']}")
    print("=" * 46)

    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))