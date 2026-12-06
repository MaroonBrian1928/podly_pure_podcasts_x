"""Release-timing cards for Wrapped: when episodes drop and which shows keep
to a schedule."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from itertools import pairwise
from statistics import median
from typing import Any

CLOCKWORK_MIN_RELEASES = 6
CLOCKWORK_MIN_GAP_SECONDS = 3600.0


def release_hours(release_dates: list[datetime]) -> list[int]:
    """Releases per UTC hour of the week: index weekday * 24 + hour, Monday 0."""
    buckets = [0] * (7 * 24)
    for released in release_dates:
        buckets[released.weekday() * 24 + released.hour] += 1
    return buckets


def _rhythm(dates: list[datetime]) -> tuple[float, float] | None:
    """(median gap, mean absolute deviation from it) in seconds."""
    ordered = sorted(dates)
    gaps = [(b - a).total_seconds() for a, b in pairwise(ordered)]
    typical = median(gaps)
    if typical < CLOCKWORK_MIN_GAP_SECONDS:
        return None
    return typical, sum(abs(g - typical) for g in gaps) / len(gaps)


def clockwork(
    releases: list[tuple[int, datetime]], shows: dict[int, dict[str, Any]]
) -> dict[str, Any] | None:
    """Steadiest and most erratic release schedules among the given shows.

    ``releases`` holds every release in the year for each show, downloaded or
    not, since a skipped episode would otherwise look like a missed week.
    Shows are scored by deviation relative to their own typical gap.
    """
    by_feed: dict[int, list[datetime]] = defaultdict(list)
    for feed_id, released in releases:
        by_feed[feed_id].append(released)

    scored = []
    for feed_id, dates in by_feed.items():
        if len(dates) < CLOCKWORK_MIN_RELEASES or feed_id not in shows:
            continue
        rhythm = _rhythm(dates)
        if rhythm is None:
            continue
        typical, deviation = rhythm
        scored.append((deviation / typical, feed_id, typical, deviation, len(dates)))
    if not scored:
        return None
    scored.sort(key=lambda item: (item[0], shows[item[1]]["title"]))

    def describe(item: tuple[float, int, float, float, int]) -> dict[str, Any]:
        _, feed_id, typical, deviation, count = item
        return {
            **shows[feed_id],
            "releases": count,
            "typical_gap_seconds": round(typical),
            "typical_deviation_seconds": round(deviation),
        }

    return {
        "steadiest": describe(scored[0]),
        "most_erratic": describe(scored[-1]) if len(scored) > 1 else None,
    }
