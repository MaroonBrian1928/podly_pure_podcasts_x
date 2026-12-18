import pytest

from shared.ad_categories import (
    merge_time_windows,
    normalize_category,
    resolve_promo_action,
    subtract_kept_windows,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("sponsor", "sponsor"),
        ("cross_promo", "cross_promo"),
        ("Cross-Promo", "cross_promo"),
        ("self promo", "self_promo"),
        ("promotional_external", "sponsor"),
        (None, "sponsor"),
    ],
)
def test_normalize_category(value: object, expected: str) -> None:
    assert normalize_category(value) == expected


def test_sponsors_are_always_cut() -> None:
    assert (
        resolve_promo_action("sponsor", feed_override="keep", global_default="keep")
        == "cut"
    )


@pytest.mark.parametrize(
    ("feed_override", "global_default", "expected"),
    [
        (None, "keep", "keep"),
        (None, "cut", "cut"),
        ("cut", "keep", "cut"),
        ("keep", "cut", "keep"),
        ("bogus", "keep", "keep"),
    ],
)
def test_promo_action_feed_override_wins(
    feed_override: str | None, global_default: str, expected: str
) -> None:
    for category in ("self_promo", "cross_promo"):
        assert (
            resolve_promo_action(
                category, feed_override=feed_override, global_default=global_default
            )
            == expected
        )


def test_merge_time_windows_joins_touching_and_drops_empty() -> None:
    assert merge_time_windows(
        [(20.0, 30.0), (0.0, 10.0), (10.0, 12.0), (5.0, 5.0)]
    ) == [
        (0.0, 12.0),
        (20.0, 30.0),
    ]


def test_subtract_kept_windows_splits_and_drops_slivers() -> None:
    assert subtract_kept_windows([(100_000, 190_000)], [(130.0, 160.0)]) == [
        (100_000, 130_000),
        (160_000, 190_000),
    ]
    assert subtract_kept_windows([(100_000, 130_500)], [(130.0, 160.0)]) == [
        (100_000, 130_000)
    ]
    assert subtract_kept_windows([(100_000, 200_000)], [(99.5, 199.5)]) == []
    assert subtract_kept_windows([(100_000, 200_000)], []) == [(100_000, 200_000)]
