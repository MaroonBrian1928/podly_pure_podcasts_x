"""The Rust voices catalogue must return exactly what the Python route returns."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Generator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from flask import Flask
from sqlalchemy import text

from app.extensions import db
from app.models import (
    Feed,
    Post,
    SpeakerIdentity,
    SpeakerVoiceprint,
    TranscriptSegment,
)
from app.routes import voices_routes
from app.routes.voices_routes import voices_bp
from podcast_processor.voiceprints import (
    CANONICAL_WESPEAKER_SPACE,
    default_unknown_group_centroid_floor,
    default_unknown_group_threshold,
    pack_embedding,
)
from tests.test_rust_python_parity import _rust_binary_path
from tests.test_speaker_history import make_app

MODEL_A = "pyannote/a"
MODEL_B = "pyannote/b"


@pytest.fixture
def rust_bin() -> Path:
    path = _rust_binary_path()
    if path is None:
        pytest.skip("podly_tools binary not built; skipping Rust↔Python parity check")
    return path


def _vp(
    post: Post,
    label: str,
    status: str | None,
    identity: SpeakerIdentity | None,
    *,
    score: float | None = None,
    model: str = MODEL_A,
    clean: float | None = None,
    vector: tuple[float, ...] = (1.0, 0.0, 0.0, 0.0),
    embedding: bytes | None = None,
) -> SpeakerVoiceprint:
    return SpeakerVoiceprint(
        post_id=post.id,
        speaker_label=label,
        model=model,
        space=CANONICAL_WESPEAKER_SPACE,
        dim=len(vector),
        embedding=pack_embedding(vector)[0] if embedding is None else embedding,
        clean_seconds=clean,
        source="server",
        identity_id=identity.id if identity is not None else None,
        match_status=status,
        match_score=score,
    )


def _segments(post: Post, rows: list[tuple[float, float, str | None]]) -> None:
    for seq, (start, end, label) in enumerate(rows):
        db.session.add(
            TranscriptSegment(
                post_id=post.id,
                sequence_num=seq,
                start_time=start,
                end_time=end,
                text="x",
                speaker_label=label,
            )
        )


def _seed() -> dict[str, int]:
    db.create_all()
    feeds = [
        Feed(id=1, title="alpha show", rss_url="https://a/1"),
        Feed(id=2, title="Alpha Show", rss_url="https://a/2"),
        Feed(id=3, title="Zed", rss_url="https://a/3"),
        Feed(id=4, title="No voices", rss_url="https://a/4"),
    ]
    db.session.add_all(feeds)
    names = ["Zoe", "alice", "Bob", "Carol", "Dave", "Nobody"]
    people = {name: SpeakerIdentity(name=name) for name in names}
    db.session.add_all(people.values())
    db.session.flush()
    alice, bob, carol, dave, zoe = (
        people["alice"],
        people["Bob"],
        people["Carol"],
        people["Dave"],
        people["Zoe"],
    )

    def post(guid: str, feed_id: int, release: datetime | None) -> Post:
        p = Post(
            feed_id=feed_id,
            guid=guid,
            download_url=f"https://a/{guid}.mp3",
            title=f"Episode {guid}",
            release_date=release,
        )
        db.session.add(p)
        db.session.flush()
        return p

    a = post("a", 1, datetime(2024, 1, 2))
    b = post("b", 1, datetime(2024, 2, 1, 12, 30, 0, 500000))
    c = post("c", 2, None)
    d = post("d", 3, datetime(2023, 5, 5))
    e = post("e", 3, datetime(2023, 5, 5))
    f = post("f", 2, datetime(2022, 1, 1))
    db.session.add_all(
        [
            # Duplicate labels across models: status, score, then id decide.
            _vp(a, "SPEAKER_00", "review", bob, score=0.9),
            _vp(a, "SPEAKER_00", "auto", alice, score=0.5, model=MODEL_B),
            _vp(a, "SPEAKER_01", "auto", bob, score=0.95),
            _vp(a, "SPEAKER_01", "verified", carol, score=0.6, model=MODEL_B),
            _vp(a, " SPEAKER_02 ", "verified", alice, clean=12.34),
            _vp(a, "SPEAKER_03", "auto", dave, score=0.7, model=MODEL_A),
            _vp(a, "SPEAKER_03", "auto", zoe, score=0.7, model="pyannote/c"),
            _vp(a, "SPEAKER_04", "auto", dave, score=None),
            _vp(a, "SPEAKER_04", "auto", zoe, score=0.1, model=MODEL_B),
            _vp(b, "SPEAKER_00", "auto", alice, score=0.7),
            _vp(b, "SPEAKER_01", "review", dave, score=0.99),
            _vp(b, "SPEAKER_02", "held", None),
            _vp(b, "SPEAKER_03", "verified", bob, clean=0.05),
            _vp(c, "SPEAKER_00", "verified", bob),
            _vp(c, "SPEAKER_01", "verified", bob, score=0.1234567),
            _vp(d, "SPEAKER_00", "auto", alice, score=0.8, clean=99.95),
            _vp(d, "SPEAKER_01", "auto", None, score=0.8),
            _vp(e, "SPEAKER_00", "verified", carol, clean=0.25),
            _vp(e, "SPEAKER_01", "held", None),
            _vp(f, "SPEAKER_00", "auto", alice, score=0.42),
            # Unknown voiceprints: two that group, one other post, and bad blobs.
            _vp(a, "SPEAKER_05", "unknown", None, vector=(0.0, 1.0, 0.0, 0.0)),
            _vp(d, "SPEAKER_02", "unknown", None, vector=(0.0, 1.0, 0.1, 0.0)),
            _vp(e, "SPEAKER_02", None, None, vector=(0.0, 0.0, 1.0, 0.0)),
            _vp(f, "SPEAKER_05", "unknown", None, embedding=b"\x00"),
            _vp(f, "SPEAKER_06", "review", None),
        ]
    )
    _segments(
        a,
        [
            (0, 40, "SPEAKER_00"),
            (30, 80, "SPEAKER_00"),
            (75, 100.123, "SPEAKER_02"),
            (100, 160, "SPEAKER_01"),
            (160, 200, None),
            (200, 200, "SPEAKER_03"),
            (210, 205, "SPEAKER_03"),
            (0, 1, "  "),
        ],
    )
    _segments(b, [(0, 30.04, "SPEAKER_00"), (30, 200, "SPEAKER_01")])
    _segments(c, [(0, 90.05, "SPEAKER_00")])
    _segments(d, [(0, 70.12345, "SPEAKER_00")])
    db.session.commit()
    # SQLite may hold INTEGER-looking values in REAL columns and vice versa.
    db.session.execute(
        text(
            "UPDATE speaker_voiceprint SET clean_seconds = 7 "
            "WHERE speaker_label = 'SPEAKER_00' AND post_id = :p"
        ),
        {"p": e.id},
    )
    db.session.execute(
        text("UPDATE speaker_voiceprint SET match_score = 1 WHERE post_id = :p"),
        {"p": f.id},
    )
    db.session.commit()
    return {"alice": alice.id, "bob": bob.id, "zoe": zoe.id, "empty": 9999}


@pytest.fixture
def seeded(tmp_path: Path) -> Generator[tuple[Flask, Path, dict[str, int]]]:
    app = make_app(tmp_path)
    app.register_blueprint(voices_bp)
    with app.app_context():
        yield app, tmp_path / "speakers.db", _seed()


def _rust_catalogue(rust_bin: Path, db_path: Path, request: dict[str, Any]) -> Any:
    request = {
        "threshold": default_unknown_group_threshold(),
        "centroid_floor": default_unknown_group_centroid_floor(),
        **request,
    }
    proc = subprocess.run(
        [
            str(rust_bin),
            "voices",
            "catalogue",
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
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload.pop("engine") == "rust"
    return payload


def _filters(ids: dict[str, int]) -> list[tuple[int | None, int | None]]:
    return [
        (None, None),
        (1, None),
        (2, None),
        (3, None),
        (4, None),
        (99, None),
        (None, ids["alice"]),
        (None, ids["bob"]),
        (None, ids["zoe"]),
        (None, ids["empty"]),
        (1, ids["alice"]),
        (3, ids["bob"]),
    ]


def test_catalogue_parity(
    rust_bin: Path, seeded: tuple[Flask, Path, dict[str, int]]
) -> None:
    _, db_path, ids = seeded
    for feed_id, identity_id in _filters(ids):
        expected = json.loads(
            json.dumps(voices_routes._voices_catalogue_python(feed_id, identity_id))
        )
        request = {"feed_id": feed_id, "identity_id": identity_id}
        assert _rust_catalogue(rust_bin, db_path, request) == expected, request

    full = voices_routes._voices_catalogue_python(None, None)
    assert full["summary"] == {
        "identity_count": 6,
        "review_count": 3,
        "held_count": 2,
        "unknown_group_count": 2,
        "unknown_voiceprint_count": 4,
    }
    assert len(full["identities"]) == 6


def test_route_uses_rust_result_when_enabled(
    rust_bin: Path,
    seeded: tuple[Flask, Path, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _, ids = seeded
    expected = json.loads(
        json.dumps(voices_routes._voices_catalogue_python(1, ids["alice"]))
    )
    monkeypatch.setenv("PODLY_RUST_TOOLS_BIN", str(rust_bin))
    monkeypatch.setenv("PODLY_RUST_VOICES_CATALOGUE_ENABLED", "true")

    def _no_fallback(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("fell back to Python")

    monkeypatch.setattr(voices_routes, "_voices_catalogue_python", _no_fallback)
    response = app.test_client().get(
        f"/api/voices?feed_id=1&identity_id={ids['alice']}"
    )
    assert response.status_code == 200
    assert response.get_json() == expected


def test_route_falls_back_to_python_when_flag_off(
    seeded: tuple[Flask, Path, dict[str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _, _ = seeded
    monkeypatch.setenv("PODLY_RUST_VOICES_CATALOGUE_ENABLED", "false")
    calls: list[tuple[int | None, int | None]] = []
    real = voices_routes._voices_catalogue_python

    def _spy(feed_id: int | None, identity_id: int | None) -> dict[str, Any]:
        calls.append((feed_id, identity_id))
        return real(feed_id, identity_id)

    monkeypatch.setattr(voices_routes, "_voices_catalogue_python", _spy)
    assert app.test_client().get("/api/voices").status_code == 200
    assert calls == [(None, None)]
