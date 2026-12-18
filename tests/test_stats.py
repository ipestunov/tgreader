"""Channel health scoring.

The scoring tests encode two design decisions that were wrong on the first
attempt and are easy to regress:

1. Dead is measured by cadence DECAY against the channel's own long-run rate,
   not by silence relative to its mean posting interval. The first version
   scored a channel posting every 37 minutes as 100/dead after 15 quiet hours,
   i.e. every news channel was declared dead overnight.
2. Noise is normalised against the corpus median volume, so a genuinely
   high-volume channel is judged against its peers rather than an absolute.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tgreader.stats import (  # noqa: E402
    compute_metrics,
    dead_score,
    gap_minutes,
    historical_rate,
    noise_score,
    percentile,
    verdict_for,
)

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)


def rows_from_hours(hours_ago: list[float], text="Новость", views=100, media=0, links="[]"):
    out = []
    for h in hours_ago:
        out.append({
            "date": (NOW - timedelta(hours=h)).isoformat(),
            "text": text, "links": links, "media_count": media,
            "fingerprint": f"fp{h}", "views": views,
        })
    return out


class TestPercentile:
    def test_empty_is_zero(self):
        assert percentile([], 90) == 0.0

    def test_single_value(self):
        assert percentile([5.0], 90) == 5.0

    def test_median_of_even_list(self):
        assert percentile([1, 2, 3, 4], 50) == 2.5

    def test_p90_above_median(self):
        values = list(range(1, 101))
        assert percentile(values, 90) > percentile(values, 50)


class TestGaps:
    def test_computes_intervals_in_minutes(self):
        dates = [NOW - timedelta(hours=h) for h in (0, 1, 3)]
        assert sorted(gap_minutes(dates)) == [60.0, 120.0]

    def test_single_post_has_no_gaps(self):
        assert gap_minutes([NOW]) == []

    def test_duplicate_timestamps_ignored(self):
        """Album members can share a timestamp; a zero gap is not an interval."""
        assert gap_minutes([NOW, NOW, NOW]) == []


class TestComputeMetrics:
    def test_counts_and_ratios(self):
        rows = rows_from_hours([0, 1, 2, 3, 4], media=1, links='["https://x.test/a"]')
        m = compute_metrics(rows, now=NOW)
        assert m["posts"] == 5
        assert m["media_ratio"] == 1.0
        assert m["link_density"] == 1.0
        assert m["median_gap_min"] == 60.0

    def test_empty_corpus(self):
        assert compute_metrics([], now=NOW) == {"posts": 0}

    def test_burst_ratio_high_for_bursty_posting(self):
        # nine posts an hour apart, then one five days later: spiky
        hours = list(range(9)) + [120]
        m = compute_metrics(rows_from_hours(hours), now=NOW)
        assert m["burst_ratio"] > 5

    def test_duplicate_ratio_from_repeated_fingerprints(self):
        rows = rows_from_hours([0, 1, 2, 3])
        for r in rows:
            r["fingerprint"] = "same"
        m = compute_metrics(rows, now=NOW)
        assert m["duplicate_ratio"] == 0.75   # 3 of 4 are repeats


class TestNoiseScore:
    def test_below_minimum_posts_scores_zero(self):
        """Too little data must not produce a confident score."""
        m = compute_metrics(rows_from_hours([0, 1]), now=NOW)
        assert noise_score(m, corpus_posts_per_day=10, window_days=30) == 0.0

    def test_repost_storm_scores_higher_than_varied_posting(self):
        varied = rows_from_hours([i for i in range(10)])
        for i, r in enumerate(varied):
            r["fingerprint"] = f"unique{i}"
        storm = rows_from_hours([i for i in range(10)])
        for r in storm:
            r["fingerprint"] = "same"

        base = noise_score(compute_metrics(varied, now=NOW), 1.0, 30)
        noisy = noise_score(compute_metrics(storm, now=NOW), 1.0, 30)
        assert noisy > base

    def test_score_within_bounds(self):
        rows = rows_from_hours(list(range(50)), media=1)
        for r in rows:
            r["fingerprint"] = "same"
        score = noise_score(compute_metrics(rows, now=NOW), 1.0, 30)
        assert 0.0 <= score <= 100.0

    def test_high_volume_relative_to_corpus_raises_score(self):
        rows = rows_from_hours(list(range(60)))
        for i, r in enumerate(rows):
            r["fingerprint"] = f"u{i}"
        metrics = compute_metrics(rows, now=NOW)
        quiet_corpus = noise_score(metrics, corpus_posts_per_day=50, window_days=30)
        busy_corpus = noise_score(metrics, corpus_posts_per_day=0.1, window_days=30)
        assert busy_corpus > quiet_corpus


class TestDeadScore:
    def test_active_channel_after_quiet_night_is_not_dead(self):
        """The regression. A channel posting every 37 minutes was scored 100
        dead after 15 quiet hours, flagging every news channel overnight."""
        score = dead_score(
            days_since_last=0.62,       # 15 hours
            recent_rate=26.2,           # posts/day in the window
            historical_rate=27.2,       # long-run posts/day
        )
        assert score < 30, f"overnight quiet must not read as dead (got {score})"

    def test_channel_that_stopped_scores_dead(self):
        score = dead_score(days_since_last=30.0, recent_rate=0.0, historical_rate=10.0)
        assert score == 100.0

    def test_slow_but_steady_channel_is_not_dead(self):
        """A channel posting weekly and still on schedule is healthy."""
        score = dead_score(days_since_last=3.0, recent_rate=0.14, historical_rate=0.14)
        assert score < 10

    def test_never_posted_is_dead(self):
        assert dead_score(None, 0.0, 0.0) == 100.0

    def test_no_historical_baseline_scores_zero(self):
        assert dead_score(5.0, 0.0, 0.0) == 0.0

    def test_short_silence_is_capped(self):
        """A slow month cannot complete the verdict in under two days."""
        assert dead_score(1.0, 0.0, 100.0) <= 25.0
        assert dead_score(3.0, 0.0, 100.0) <= 60.0

    def test_bounds(self):
        for days in (0, 1, 3, 10, 100):
            assert 0.0 <= dead_score(days, 0.0, 5.0) <= 100.0


class TestVerdict:
    def test_new_channel_is_flagged_new_not_dead(self):
        assert verdict_for(noise=0, dead=100, posts_in_window=0,
                           days_of_data=2, pinned=False) == "new"

    def test_pinned_channel_exempt_from_dead(self):
        """Pinned channels are ones the operator protects."""
        assert verdict_for(noise=90, dead=100, posts_in_window=50,
                           days_of_data=60, pinned=True) == "healthy"

    def test_stopped_channel_is_dead(self):
        assert verdict_for(0, 80, 0, 60, False) == "dead"

    def test_high_noise_is_noisy(self):
        assert verdict_for(70, 5, 100, 60, False) == "noisy"

    def test_low_noise_low_dead_is_healthy(self):
        assert verdict_for(10, 5, 40, 60, False) == "healthy"

    def test_zero_posts_not_dead_is_quiet(self):
        assert verdict_for(0, 10, 0, 60, False) == "quiet"


class TestHistoricalRate:
    def test_rate_over_span(self):
        """Rate is posts divided by the span between first and last, which is
        9 days for posts at day 0..9 -- so 10 posts is 1.11/day, not 1.0."""
        dates = [NOW - timedelta(days=d) for d in range(10)]
        assert historical_rate(dates) == pytest.approx(10 / 9, abs=0.01)

    def test_single_post_has_no_rate(self):
        assert historical_rate([NOW]) == 0.0

    def test_empty_is_zero(self):
        assert historical_rate([]) == 0.0

EMPTY_FP = "e3b0c44298fc1c14"   # fingerprint of empty text


def album(group: int, hours_ago: float, parts: int = 5, caption: str = "Фоторепортаж"):
    """A Telegram album: `parts` messages seconds apart, caption on the first."""
    start = NOW - timedelta(hours=hours_ago)
    return [{
        "date": (start + timedelta(seconds=2 * i)).isoformat(),
        "text": caption if i == 0 else "", "links": "[]", "media_count": 1,
        "fingerprint": f"cap{group}" if i == 0 else EMPTY_FP, "views": 100 + i,
        "grouped_id": group,
    } for i in range(parts)]


class TestAlbumsAndEmptyText:
    def test_album_counts_as_one_post(self):
        m = compute_metrics(album(1, 5) + album(2, 3), now=NOW)
        assert m["posts"] == 2

    def test_albums_do_not_inflate_burst(self):
        # Hourly posting, half of it as 5-part albums: on raw messages the
        # in-album gaps (2s) dominated the median and burst exploded.
        rows = []
        for i in range(0, 20, 2):
            rows += rows_from_hours([float(i)])
            rows += album(i, i + 1.0)
        m = compute_metrics(rows, now=NOW)
        assert m["posts"] == 20
        assert m["burst_ratio"] < 1.5

    def test_captionless_posts_are_not_reposts_of_each_other(self):
        rows = rows_from_hours([1, 2, 3, 4, 5, 6], text="")
        for r in rows:
            r["fingerprint"] = EMPTY_FP
        assert compute_metrics(rows, now=NOW)["duplicate_ratio"] == 0.0

    def test_real_reposts_still_count(self):
        rows = rows_from_hours([1, 2, 3, 4])
        for r in rows:
            r["fingerprint"] = "same"
        assert compute_metrics(rows, now=NOW)["duplicate_ratio"] == 0.75

    def test_album_takes_caption_fingerprint(self):
        rows = album(1, 2) + album(2, 1, caption="Фоторепортаж")
        rows[5]["fingerprint"] = "cap1"          # same caption repeated
        assert compute_metrics(rows, now=NOW)["duplicate_ratio"] == 0.5


class TestTextlessComponent:
    def test_illustrated_posts_are_not_penalised(self):
        plain = rows_from_hours([float(h) for h in range(30)])
        illustrated = rows_from_hours([float(h) for h in range(30)], media=1)
        a = noise_score(compute_metrics(plain, now=NOW), 1.0, 30)
        b = noise_score(compute_metrics(illustrated, now=NOW), 1.0, 30)
        assert a == b

    def test_posts_with_nothing_to_read_score_higher(self):
        texty = rows_from_hours([float(h) for h in range(30)], media=1)
        bare = rows_from_hours([float(h) for h in range(30)], text="", media=1)
        assert (noise_score(compute_metrics(bare, now=NOW), 1.0, 30)
                > noise_score(compute_metrics(texty, now=NOW), 1.0, 30))

    def test_a_link_counts_as_something_to_read(self):
        rows = rows_from_hours([1, 2, 3], text="", links='["https://example.org"]')
        assert compute_metrics(rows, now=NOW)["textless_ratio"] == 0.0


def daily_schedule(days: int, minutes_of_day: list[int]):
    """Posts at the same UTC minutes-of-day, every day, ending before NOW."""
    start = (NOW - timedelta(days=days)).replace(hour=0, minute=0)
    out = []
    for day in range(days):
        for m in minutes_of_day:
            when = start + timedelta(days=day, minutes=m)
            out.append({"date": when.isoformat(), "text": f"post {day}-{m}", "links": "[]",
                        "media_count": 0, "fingerprint": f"{day}-{m}", "views": 10})
    return out


class TestActiveHoursBurst:
    def test_steady_daytime_channel_with_a_night_break_is_not_bursty(self):
        # Every 90 minutes from 07:00 to 19:00 UTC, silent overnight. On all
        # gaps the 12h night was the p90 -> burst ~8. Within active hours the
        # rhythm is perfectly even.
        rows = daily_schedule(30, list(range(7 * 60, 19 * 60 + 1, 90)))
        m = compute_metrics(rows, now=NOW)
        assert set(range(0, 7)) <= set(m["quiet_hours_utc"])
        assert m["burst_ratio"] == pytest.approx(1.0)

    def test_daytime_clusters_are_still_bursty(self):
        # Same active hours, but posts arrive in clumps of four, 2 min apart.
        minutes = [base + i * 2 for base in range(8 * 60, 19 * 60, 180) for i in range(4)]
        m = compute_metrics(daily_schedule(30, minutes), now=NOW)
        assert m["burst_ratio"] > 8

    def test_round_the_clock_channel_has_no_quiet_hours(self):
        m = compute_metrics(daily_schedule(10, list(range(0, 24 * 60, 60))), now=NOW)
        assert m["quiet_hours_utc"] == []

    def test_small_sample_learns_no_quiet_hours(self):
        m = compute_metrics(rows_from_hours([1, 2, 30, 31, 60]), now=NOW)
        assert m["quiet_hours_utc"] == []

    def test_only_the_longest_quiet_run_counts(self):
        from tgreader.stats import quiet_hours

        # Active 04:00 and 06:00-19:59; 05:00 is an isolated lull, the night
        # (20:00-03:59) wraps past midnight.
        rows = daily_schedule(30, [4 * 60] + list(range(6 * 60, 20 * 60, 30)))
        dates = [datetime.fromisoformat(r["date"]) for r in rows]
        assert quiet_hours(dates) == {20, 21, 22, 23, 0, 1, 2, 3}
