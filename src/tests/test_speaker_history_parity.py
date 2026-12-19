"""Rust speakers sidecar ops must return exactly what the Python path returns."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from app import speaker_history
from tests.test_rust_python_parity import _rust_binary_path
from tests.test_speaker_history import make_app, seed


@pytest.fixture
def rust_bin() -> Path:
    path = _rust_binary_path()
    if path is None:
        pytest.skip("podly_tools binary not built; skipping Rust↔Python parity check")
    return path


@pytest.fixture
def seeded_db(tmp_path: Path) -> Generator[tuple[Path, dict[str, int]]]:
    app = make_app(tmp_path)
    with app.app_context():
        ids = seed()
        yield tmp_path / "speakers.db", ids


def _run_rust(
    rust_bin: Path, db_path: Path, op: str, request: dict[str, Any]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            str(rust_bin),
            "speakers",
            op,
            "--db",
            str(db_path),
            "--request-json",
            json.dumps(request),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _rust_result(rust_bin: Path, db_path: Path, op: str, request: dict) -> Any:
    proc = _run_rust(rust_bin, db_path, op, request)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)["result"]


FEED_SCOPES = [[1, 2, 3], [1], [2], [1, 3], []]
MIN_SECONDS = [0.0, 10.0, 60.0, 61.0]


def test_people_parity(rust_bin: Path, seeded_db: tuple[Path, dict[str, int]]) -> None:
    db_path, _ = seeded_db
    for feeds in FEED_SCOPES:
        for min_seconds in MIN_SECONDS:
            request = {"feed_ids": feeds, "min_seconds": min_seconds}
            assert _rust_result(
                rust_bin, db_path, "people", request
            ) == speaker_history._list_people_python(feeds, min_seconds), request


def test_appearances_parity(
    rust_bin: Path, seeded_db: tuple[Path, dict[str, int]]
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
                expected = speaker_history._get_speaker_appearances_python(
                    ids[name], feeds, min_seconds
                )
                assert (
                    _rust_result(rust_bin, db_path, "appearances", request) == expected
                ), request


def test_identity_parity(
    rust_bin: Path, seeded_db: tuple[Path, dict[str, int]]
) -> None:
    db_path, ids = seeded_db
    for identity_id in [*ids.values(), 999]:
        for feeds in FEED_SCOPES:
            request = {"identity_id": identity_id, "feed_ids": feeds}
            result = _rust_result(rust_bin, db_path, "identity", request)
            expected = speaker_history._get_identity_python(identity_id, feeds)
            assert result == {"identity": expected}, request


def test_public_api_uses_rust_path(
    rust_bin: Path,
    seeded_db: tuple[Path, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, ids = seeded_db
    monkeypatch.setenv("PODLY_RUST_TOOLS_BIN", str(rust_bin))
    monkeypatch.setenv("PODLY_RUST_SPEAKERS_ENABLED", "true")
    monkeypatch.setattr(speaker_history, "_sidecar_db_path", lambda: db_path)

    def _no_fallback(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("fell back to Python")

    for name in (
        "_list_people_python",
        "_get_speaker_appearances_python",
        "_get_identity_python",
    ):
        monkeypatch.setattr(speaker_history, name, _no_fallback)

    assert [p["name"] for p in speaker_history.list_people([1, 2, 3])] == [
        "Alice",
        "Bob",
        "Carol",
    ]
    assert len(speaker_history.get_speaker_appearances(ids["alice"], [1, 3])) == 2
    assert speaker_history.get_identity(ids["bob"], [1]) is None
    assert speaker_history.get_identity(ids["bob"], [2]) == {
        "identity_id": ids["bob"],
        "name": "Bob",
    }


@pytest.mark.parametrize("op", ["analytics", "search", "anomalies", "bogus"])
def test_unimplemented_ops_fail(
    rust_bin: Path, seeded_db: tuple[Path, dict[str, int]], op: str
) -> None:
    db_path, _ = seeded_db
    assert _run_rust(rust_bin, db_path, op, {"feed_ids": []}).returncode != 0
