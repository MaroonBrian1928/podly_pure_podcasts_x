"""Rust and Python speaker analytics must agree exactly."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest

from app import speaker_analytics
from tests.test_rust_python_parity import _rust_binary_path
from tests.test_speaker_history import make_app, seed
from tests.test_speaker_history_parity import _rust_result

FEED_SCOPES = [[1, 2, 3], [1], [2], [1, 3], []]
MIN_SECONDS = [0.0, 10.0, 60.0, 61.0]


@pytest.fixture
def rust_binary() -> Path:
    path = _rust_binary_path()
    if path is None:
        pytest.skip("podly_tools binary not built; skipping Rust↔Python parity check")
    return path


@pytest.fixture
def seeded_db(tmp_path: Path) -> Generator[tuple[Path, dict[str, int]]]:
    app = make_app(tmp_path)
    with app.app_context():
        yield tmp_path / "speakers.db", seed()


def test_analytics_parity(
    rust_binary: Path, seeded_db: tuple[Path, dict[str, int]]
) -> None:
    db_path, ids = seeded_db
    for name in ("alice", "bob", "carol", "dave"):
        for feeds in FEED_SCOPES:
            for min_seconds in MIN_SECONDS:
                request = {
                    "identity_id": ids[name],
                    "feed_ids": feeds,
                    "min_seconds": min_seconds,
                }
                expected = speaker_analytics._speaker_analytics_python(
                    ids[name], feeds, min_seconds
                )
                assert (
                    _rust_result(rust_binary, db_path, "analytics", request) == expected
                ), request
