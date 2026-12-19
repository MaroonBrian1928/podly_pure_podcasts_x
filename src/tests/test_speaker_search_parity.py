"""Rust speakers search must return exactly what the Python path returns."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest

from app import speaker_search
from tests.test_rust_python_parity import _rust_binary_path
from tests.test_speaker_history import make_app
from tests.test_speaker_history_parity import _rust_result
from tests.test_speaker_search import seed_speech


@pytest.fixture
def seeded_db(tmp_path: Path) -> Generator[tuple[Path, dict[str, int]]]:
    app = make_app(tmp_path)
    with app.app_context():
        yield tmp_path / "speakers.db", seed_speech()


def test_search_parity(seeded_db: tuple[Path, dict[str, int]]) -> None:
    rust_bin = _rust_binary_path()
    if rust_bin is None:
        pytest.skip("podly_tools binary not built; skipping Rust↔Python parity check")
    db_path, ids = seeded_db
    for name in ("alice", "bob", "carol", "dave"):
        for feeds in ([1, 2, 3], [1], [3], []):
            for query in ("world", "WORLD", "Hello", "zzz", "é"):
                for limit in (1, 3, 50):
                    request = {
                        "identity_id": ids[name],
                        "feed_ids": feeds,
                        "query": query,
                        "limit": limit,
                    }
                    assert _rust_result(
                        rust_bin, db_path, "search", request
                    ) == speaker_search._search_python(
                        ids[name], feeds, query, limit
                    ), request
