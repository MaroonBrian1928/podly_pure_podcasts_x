from datetime import UTC, datetime, timedelta

from app.wrapped_rhythm import clockwork, release_hours

SHOWS = {
    1: {"feed_id": 1, "title": "Weekly", "image_url": None},
    2: {"feed_id": 2, "title": "Chaotic", "image_url": None},
    3: {"feed_id": 3, "title": "Rare", "image_url": None},
}


def test_release_hours_buckets_by_utc_weekday_and_hour() -> None:
    thursday_7am = datetime(2026, 12, 3, 7, 30, tzinfo=UTC)
    monday_midnight = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)

    buckets = release_hours([thursday_7am, thursday_7am, monday_midnight])

    assert len(buckets) == 168
    assert buckets[3 * 24 + 7] == 2
    assert buckets[0] == 1
    assert sum(buckets) == 3


def test_clockwork_ranks_relative_deviation() -> None:
    start = datetime(2026, 1, 5, 7, tzinfo=UTC)
    weekly = [(1, start + timedelta(weeks=i, hours=i % 2)) for i in range(8)]
    chaotic_days = [0, 1, 9, 10, 25, 26, 40, 60]
    chaotic = [(2, start + timedelta(days=d)) for d in chaotic_days]
    rare = [(3, start + timedelta(weeks=i)) for i in range(3)]

    result = clockwork(weekly + chaotic + rare, SHOWS)

    assert result is not None
    assert result["steadiest"]["title"] == "Weekly"
    assert result["steadiest"]["releases"] == 8
    assert result["steadiest"]["typical_gap_seconds"] == 7 * 86400 + 3600
    assert result["most_erratic"]["title"] == "Chaotic"


def test_clockwork_skips_shows_releasing_in_bursts() -> None:
    start = datetime(2026, 1, 5, tzinfo=UTC)
    burst = [(1, start + timedelta(minutes=i)) for i in range(10)]

    assert clockwork(burst, SHOWS) is None
