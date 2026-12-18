"""Channel health: noise and dead-channel scoring.

Design rules that matter more than the arithmetic:

- **Dead is relative to a channel's OWN history.** A channel that always posted
  twice a week and still does is healthy; a channel that posted ten times a day
  and stopped for three days is not. An absolute threshold would flag every
  low-volume channel as dead and miss the interesting case entirely.
- **Scores are explainable.** Every metric behind a score is stored alongside
  it, so a surprising verdict can be traced instead of trusted.
- **Surface only.** Nothing here unfollows, mutes or deletes. Pinned channels
  are exempt from the dead verdict.

Run:  python -m tgreader.stats
"""

from __future__ import annotations

import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tgreader import db  # noqa: E402

DEFAULT_WINDOW_DAYS = 30
MIN_POSTS_FOR_VERDICT = 5
NEW_CHANNEL_DAYS = 7

# Below this many posts in the window, volume-based noise is not meaningful.
#
# "textless" replaced "media" (2026-10-22). The media component scored the
# share of posts with ANY attachment, so an illustrated news outlet (one
# with an image on 829 of 837 posts) took the full penalty for normal
# house style. What is actually low-signal in a reader is a post with nothing
# to read -- no caption, no text -- so that is what is scored now.
_NOISE_WEIGHTS = {"burst": 0.35, "duplicate": 0.30, "volume": 0.20, "textless": 0.15}


def _get(row, key: str, default=None):
    """Column access that works for sqlite3.Row and plain dicts alike."""
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def collapse_albums(rows: Iterable) -> list[dict[str, Any]]:
    """One logical post per Telegram album (shared grouped_id).

    Telegram delivers a 5-photo album as 5 messages a few seconds apart, and
    usually only one of them carries the caption. Measured on raw messages
    that distorted two metrics at once:

    - burst: the near-zero gaps inside albums dragged the MEDIAN gap down, so
      p90/median exploded (one channel measured: 109 of 295 messages were
      album parts; burst 7.5);
    - duplicates: every captionless part has empty text, and empty text has
      the same fingerprint, so album parts counted as reposts of each other.

    The album keeps its earliest date, its caption (first non-empty text), the
    fingerprint of the captioned part, the union of links, the summed media
    count and the highest view count.
    """
    singles: list[dict[str, Any]] = []
    albums: dict[Any, dict[str, Any]] = {}
    for r in rows:
        post = {
            "date": _get(r, "date"),
            "text": _get(r, "text") or "",
            "links": _get(r, "links"),
            "media_count": _get(r, "media_count") or 0,
            "fingerprint": _get(r, "fingerprint"),
            "views": _get(r, "views"),
        }
        group = _get(r, "grouped_id")
        if group is None:
            singles.append(post)
            continue
        album = albums.get(group)
        if album is None:
            albums[group] = post
            continue
        if post["date"] and (not album["date"] or post["date"] < album["date"]):
            album["date"] = post["date"]
        if not album["text"].strip() and post["text"].strip():
            album["text"], album["fingerprint"] = post["text"], post["fingerprint"]
        if not _links(album["links"]) and _links(post["links"]):
            album["links"] = post["links"]
        album["media_count"] += post["media_count"]
        album["views"] = max(album["views"] or 0, post["views"] or 0) or None
    return singles + list(albums.values())


def _links(raw) -> list:
    if isinstance(raw, str):
        import json

        try:
            return json.loads(raw) or []
        except Exception:  # noqa: BLE001
            return []
    return raw or []


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def percentile(values: list[float], pct: float) -> float:
    """Linear-interpolated percentile. Empty input -> 0.0."""
    if not values:
        return 0.0
    if len(values) == 1:
        return float(values[0])
    ordered = sorted(values)
    k = (len(ordered) - 1) * (pct / 100.0)
    lo, hi = int(k), min(int(k) + 1, len(ordered) - 1)
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo))


def gap_minutes(dates: list[datetime]) -> list[float]:
    """Minutes between consecutive posts, ignoring negative/zero intervals."""
    ordered = sorted(dates)
    gaps = []
    for earlier, later in zip(ordered, ordered[1:]):
        delta = (later - earlier).total_seconds() / 60.0
        if delta > 0:
            gaps.append(delta)
    return gaps


# An hour of the day is "quiet" when the channel posts in it at under this
# share of its average hourly rate -- i.e. the channel is usually asleep.
QUIET_HOUR_SHARE = 0.25
# Below this many posts the hourly histogram is too sparse to say which hours
# are quiet (most hours would look quiet by chance), so no gap is excluded.
MIN_POSTS_FOR_QUIET_HOURS = 48
# A nightly break shorter than this is just a lull, not the channel sleeping.
MIN_QUIET_RUN = 3
MIN_ACTIVE_GAPS = 5


def quiet_hours(dates: list[datetime]) -> set[int]:
    """The channel's nightly break: its longest daily run of low-activity hours.

    Learned from the channel's own posting times (UTC hour histogram), so it
    follows the channel's timezone and habits without being told either.

    Only the single LONGEST contiguous run counts (wrapping past midnight),
    and only if it is at least MIN_QUIET_RUN hours. Taking every low hour was
    wrong: a channel posting in clumps every three hours leaves the hours
    between clumps empty, those gaps were then excluded as "night", and real
    burstiness vanished from the metric.
    """
    if len(dates) < MIN_POSTS_FOR_QUIET_HOURS:
        return set()
    counts = [0] * 24
    for d in dates:
        counts[d.astimezone(timezone.utc).hour] += 1
    threshold = QUIET_HOUR_SHARE * len(dates) / 24.0
    low = [counts[hour] < threshold for hour in range(24)]
    if all(low) or not any(low):
        return set()

    # Walk the circle starting just after an active hour, so a run that wraps
    # past midnight is seen whole.
    start = (low.index(False) + 1) % 24
    best: list[int] = []
    run: list[int] = []
    for step in range(24):
        hour = (start + step) % 24
        if low[hour]:
            run.append(hour)
            if len(run) > len(best):
                best = list(run)
        else:
            run = []
    return set(best) if len(best) >= MIN_QUIET_RUN else set()


def active_gap_minutes(dates: list[datetime], quiet: set[int]) -> list[float]:
    """Gaps between consecutive posts that stay within the channel's active hours.

    A gap is dropped when any hour boundary inside it falls in a quiet hour --
    the overnight break. Burst used to be p90/median over ALL gaps, so for a
    channel posting ~7 times a day the nightly silence was its own p90: a
    12-hour "burst" against a 94-minute median scored one channel 33 noise
    points for keeping a normal daily rhythm.
    """
    ordered = sorted(d.astimezone(timezone.utc) for d in dates)
    gaps = []
    for earlier, later in zip(ordered, ordered[1:]):
        delta = (later - earlier).total_seconds() / 60.0
        if delta <= 0:
            continue
        if quiet:
            boundary = earlier.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
            crosses_quiet = False
            while boundary < later:
                if boundary.hour in quiet:
                    crosses_quiet = True
                    break
                boundary += timedelta(hours=1)
            if crosses_quiet:
                continue
        gaps.append(delta)
    return gaps


def compute_metrics(post_rows: Iterable, now: datetime | None = None) -> dict[str, Any]:
    """Per-channel metrics from cached posts. Pure -- no DB access."""
    now = now or datetime.now(timezone.utc)
    rows = collapse_albums(post_rows)
    if not rows:
        return {"posts": 0}

    dates = [d for d in (parse_dt(r["date"]) for r in rows) if d]
    gaps = gap_minutes(dates)
    quiet = quiet_hours(dates)
    active_gaps = active_gap_minutes(dates, quiet)

    media = sum(1 for r in rows if (r["media_count"] or 0) > 0)
    textless = 0
    with_links = 0
    lengths: list[int] = []
    fingerprints: dict[str, int] = {}
    velocities: list[float] = []

    for r in rows:
        text = r["text"] or ""
        has_text = bool(text.strip())
        if has_text:
            lengths.append(len(text))
        links = _links(r["links"])
        if links:
            with_links += 1
        if not has_text and not links:
            textless += 1
        # Only posts WITH text can be reposts of each other. Empty text has
        # one fingerprint (sha256 of ""), so every captionless photo used to
        # count as a duplicate of every other: every "repost" measured on the
        # two channels first scored (119 and 77 of them) was this.
        if has_text and r["fingerprint"]:
            fingerprints[r["fingerprint"]] = fingerprints.get(r["fingerprint"], 0) + 1
        if r["views"] and dates:
            posted = parse_dt(r["date"])
            if posted:
                hours = max((now - posted).total_seconds() / 3600.0, 0.5)
                velocities.append(r["views"] / hours)

    total = len(rows)
    duplicated = sum(count - 1 for count in fingerprints.values() if count > 1)
    median_gap = statistics.median(gaps) if gaps else 0.0
    p90_gap = percentile(gaps, 90)
    # Burst: how spiky posting is WHILE the channel is awake. Too few active
    # gaps (a channel that posts once a morning) means no measurable rhythm.
    if len(active_gaps) >= MIN_ACTIVE_GAPS:
        active_median = statistics.median(active_gaps)
        burst_ratio = percentile(active_gaps, 90) / active_median if active_median > 0 else 0.0
    else:
        burst_ratio = 0.0

    return {
        "posts": total,
        "median_gap_min": float(median_gap),
        "p90_gap_min": p90_gap,
        "burst_ratio": burst_ratio,
        "quiet_hours_utc": sorted(quiet),
        "avg_text_len": (sum(lengths) / len(lengths)) if lengths else 0.0,
        "media_ratio": media / total,
        "textless_ratio": textless / total,
        "duplicate_ratio": duplicated / total,
        "link_density": with_links / total,
        "view_velocity": statistics.median(velocities) if velocities else 0.0,
        "last_post": max(dates).isoformat() if dates else None,
        "first_post": min(dates).isoformat() if dates else None,
    }


def noise_score(metrics: dict, corpus_posts_per_day: float, window_days: int) -> float:
    """0-100. Higher = more likely to be overwhelming your feed.

    Normalised against the corpus median volume so a genuinely high-volume
    channel is judged against its peers, not against an absolute number.
    """
    posts = metrics.get("posts", 0)
    if posts < MIN_POSTS_FOR_VERDICT:
        return 0.0

    posts_per_day = posts / max(window_days, 1)

    # burst: p90 gap is many times the median gap -> spiky, spammy posting.
    burst = min(metrics["burst_ratio"] / 8.0, 1.0) if metrics["burst_ratio"] else 0.0
    # duplicate: repost storms look like fresh content otherwise.
    duplicate = min(metrics["duplicate_ratio"] * 3.0, 1.0)
    # volume: relative to the corpus median, saturating at 3x.
    if corpus_posts_per_day > 0:
        volume = min(posts_per_day / (3.0 * corpus_posts_per_day), 1.0)
    else:
        volume = 0.0
    # textless: nothing to read -- no caption, no link. Media itself is not
    # penalised; see _NOISE_WEIGHTS.
    textless = min(metrics.get("textless_ratio", 0.0), 1.0)

    blended = (
        _NOISE_WEIGHTS["burst"] * burst
        + _NOISE_WEIGHTS["duplicate"] * duplicate
        + _NOISE_WEIGHTS["volume"] * volume
        + _NOISE_WEIGHTS["textless"] * textless
    )
    return round(blended * 100.0, 1)


def dead_score(days_since_last: float | None, recent_rate: float,
               historical_rate: float) -> float:
    """0-100. Silence *and* cadence collapse, measured against the channel's own history.

    An earlier version compared silence against 3x the channel's mean interval.
    A channel posting every 37 minutes was therefore scored 100/dead after 15
    quiet hours -- i.e. every news channel was declared dead overnight. Mean
    interval is the wrong baseline for social feeds, which are bursty by nature.

    This compares the channel's RECENT publishing rate against its own long-run
    rate, so "stopped publishing" scores high while a normal quiet night or a
    slow month does not. A minimum silence gate stops a merely-slow month from
    reading as dead.
    """
    if days_since_last is None:
        return 100.0                      # never posted anything we can see
    if historical_rate <= 0:
        return 0.0                        # no baseline to have fallen from

    # Fraction of its former pace the channel has lost. Clamped at 1.0 so a
    # channel cannot exceed "fully stopped".
    decay = 1.0 - min(max(recent_rate, 0.0) / historical_rate, 1.0)

    # Require real silence before the verdict can be strong: a channel can have
    # a slow month and still be alive.
    if days_since_last < 2.0:
        decay = min(decay, 0.25)
    elif days_since_last < 7.0:
        decay = min(decay, 0.60)

    return round(decay * 100.0, 1)


def verdict_for(noise: float, dead: float, posts_in_window: int,
                days_of_data: float, pinned: bool) -> str:
    if days_of_data < NEW_CHANNEL_DAYS:
        return "new"
    if pinned:
        return "healthy"
    if dead >= 60:
        return "dead"
    if posts_in_window == 0:
        return "quiet"
    if noise >= 45:
        return "noisy"
    return "healthy"


def historical_rate(all_dates: list[datetime]) -> float:
    """Posts per day across the channel's ENTIRE cached history."""
    if len(all_dates) < 2:
        return 0.0
    span_days = (max(all_dates) - min(all_dates)).total_seconds() / 86400.0
    if span_days <= 0:
        return 0.0
    return len(all_dates) / span_days


def rollup(window_days: int = DEFAULT_WINDOW_DAYS, now: datetime | None = None) -> list[dict]:
    """Recompute channel_stats for every channel. Idempotent."""
    now = now or datetime.now(timezone.utc)
    conn = db.get_connection()
    cutoff = (now.timestamp() - window_days * 86400)
    results = []

    channels = conn.execute("select id, handle, title, pinned from channels").fetchall()

    # First pass: window metrics, so the corpus median is available for scoring.
    per_channel = {}
    corpus_rates = []
    for ch in channels:
        rows = conn.execute(
            "select date, text, links, media_count, fingerprint, views, grouped_id from posts "
            "where channel_id = ? and date >= ?",
            (ch["id"], datetime.fromtimestamp(cutoff, tz=timezone.utc).isoformat()),
        ).fetchall()
        metrics = compute_metrics(rows, now=now)
        per_channel[ch["id"]] = metrics
        if metrics.get("posts", 0) >= MIN_POSTS_FOR_VERDICT:
            corpus_rates.append(metrics["posts"] / window_days)

    corpus_median = statistics.median(corpus_rates) if corpus_rates else 0.0

    for ch in channels:
        metrics = per_channel[ch["id"]]
        posts = metrics.get("posts", 0)

        # Albums collapsed here too: the recent rate counts logical posts, so
        # the long-run baseline it is compared against must as well.
        all_dates = [
            d for d in (
                parse_dt(r["date"]) for r in collapse_albums(conn.execute(
                    "select date, grouped_id from posts where channel_id = ?", (ch["id"],)
                ))
            ) if d
        ]
        rate = historical_rate(all_dates)
        last = parse_dt(metrics.get("last_post"))
        days_since = ((now - last).total_seconds() / 86400.0) if last else None
        days_of_data = (((now - min(all_dates)).total_seconds() / 86400.0)
                        if all_dates else 0.0)

        recent_rate = posts / max(window_days, 1)
        noise = noise_score(metrics, corpus_median, window_days)
        dead = dead_score(days_since, recent_rate, rate)
        verdict = verdict_for(noise, dead, posts, days_of_data, bool(ch["pinned"]))

        with db.transaction() as tx:
            tx.execute(
                """
                insert into channel_stats (
                    channel_id, window_days, posts, posts_per_day, median_gap_min,
                    p90_gap_min, burst_ratio, avg_text_len, media_ratio,
                    duplicate_ratio, novelty_ratio, link_density, view_velocity,
                    noise_score, dead_score, verdict, computed_at)
                values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                on conflict(channel_id, window_days) do update set
                    posts=excluded.posts, posts_per_day=excluded.posts_per_day,
                    median_gap_min=excluded.median_gap_min, p90_gap_min=excluded.p90_gap_min,
                    burst_ratio=excluded.burst_ratio, avg_text_len=excluded.avg_text_len,
                    media_ratio=excluded.media_ratio, duplicate_ratio=excluded.duplicate_ratio,
                    novelty_ratio=excluded.novelty_ratio, link_density=excluded.link_density,
                    view_velocity=excluded.view_velocity, noise_score=excluded.noise_score,
                    dead_score=excluded.dead_score, verdict=excluded.verdict,
                    computed_at=excluded.computed_at
                """,
                (
                    ch["id"], window_days, posts,
                    round(posts / max(window_days, 1), 3),
                    round(metrics.get("median_gap_min", 0.0), 2),
                    round(metrics.get("p90_gap_min", 0.0), 2),
                    round(metrics.get("burst_ratio", 0.0), 3),
                    round(metrics.get("avg_text_len", 0.0), 1),
                    round(metrics.get("media_ratio", 0.0), 4),
                    round(metrics.get("duplicate_ratio", 0.0), 4),
                    round(1.0 - metrics.get("duplicate_ratio", 0.0), 4),
                    round(metrics.get("link_density", 0.0), 4),
                    round(metrics.get("view_velocity", 0.0), 2),
                    noise, dead, verdict, db.utcnow(),
                ),
            )
        results.append({
            "handle": ch["handle"], "title": ch["title"], "posts": posts,
            "posts_per_day": round(posts / max(window_days, 1), 2),
            "burst_ratio": round(metrics.get("burst_ratio", 0.0), 2),
            "duplicate_ratio": round(metrics.get("duplicate_ratio", 0.0), 3),
            "noise_score": noise, "dead_score": dead, "verdict": verdict,
            "days_since_last": round(days_since, 1) if days_since is not None else None,
            "historical_posts_per_day": round(rate, 3),
        })

    return results


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="tgreader.stats", description="channel health rollup")
    parser.add_argument("--window-days", type=int, default=DEFAULT_WINDOW_DAYS)
    args = parser.parse_args(argv)

    db.apply_migrations()
    results = rollup(args.window_days)

    print(f"channel health ({args.window_days}d window)\n")
    header = f"{'channel':<20}{'posts':>6}{'/day':>7}{'burst':>7}{'dup':>7}{'noise':>7}{'dead':>7}  verdict"
    print(header)
    print("-" * len(header))
    for r in sorted(results, key=lambda x: -x["noise_score"]):
        print(
            f"@{r['handle']:<19}{r['posts']:>6}{r['posts_per_day']:>7.2f}"
            f"{r['burst_ratio']:>7.2f}{r['duplicate_ratio']:>7.3f}"
            f"{r['noise_score']:>7.1f}{r['dead_score']:>7.1f}  {r['verdict']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())