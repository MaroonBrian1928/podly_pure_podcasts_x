from __future__ import annotations

import json
from collections.abc import Generator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from flask import g

from app import speaker_anomalies
from app.auth.service import AuthenticatedUser
from app.extensions import db
from app.models import (
    Feed,
    Post,
    SpeakerIdentity,
    SpeakerVoiceprint,
    TranscriptSegment,
    User,
    UserFeed,
)
from app.routes import post_routes
from app.routes.post_routes import post_bp
from tests.test_rust_python_parity import _rust_binary_path
from tests.test_speaker_history import make_app

BASE = datetime(2024, 1, 1)
SPEECH = 1000.0


def add_post(
    feed_id: int,
    guid: str,
    release: datetime | None,
    *,
    identity: SpeakerIdentity | None,
    speech: float = SPEECH,
    windows: list[list[float]] | None,
) -> Post:
    post = Post(
        feed_id=feed_id,
        guid=guid,
        download_url=f"https://a/{guid}.mp3",
        title=guid,
        release_date=release,
        removed_ad_windows=windows,
        original_duration_seconds=None if windows is None else 200.0,
    )
    db.session.add(post)
    db.session.flush()
    if identity is not None:
        db.session.add(
            SpeakerVoiceprint(
                post_id=post.id,
                speaker_label="SPEAKER_00",
                model="m",
                space="s",
                dim=1,
                embedding=b"\x00\x00\x00\x00",
                source="server",
                identity_id=identity.id,
                match_status="verified",
            )
        )
        db.session.add(
            TranscriptSegment(
                post_id=post.id,
                sequence_num=0,
                start_time=0.0,
                end_time=speech,
                text="x",
                speaker_label="SPEAKER_00",
            )
        )
    return post


def cut(end: float) -> list[list[float]]:
    return [[0.0, end]]


def seed_history(
    count: int = 6,
    *,
    history_end: float | list[float] = 40.0,
    target_end: float = 340.0,
    speech: float = SPEECH,
) -> tuple[SpeakerIdentity, Post]:
    """A feed with `count` earlier episodes and one anomalous target episode.

    Defaults: 4% of 1000s cut historically, 34% in the target.
    """
    db.create_all()
    db.session.add_all(
        [
            Feed(id=1, title="One", rss_url="https://a/1"),
            Feed(id=2, title="Two", rss_url="https://a/2"),
        ]
    )
    brad = SpeakerIdentity(name="Brad")
    db.session.add(brad)
    db.session.flush()
    for n in range(count):
        add_post(
            1,
            f"h{n}",
            BASE + timedelta(days=n),
            identity=brad,
            speech=speech,
            windows=cut(
                history_end[n] if isinstance(history_end, list) else history_end
            ),
        )
    target = add_post(
        1,
        "target",
        BASE + timedelta(days=100),
        identity=brad,
        speech=speech,
        windows=cut(target_end),
    )
    db.session.commit()
    return brad, target


@pytest.fixture
def py_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    monkeypatch.setenv("PODLY_RUST_SPEAKERS_ENABLED", "false")
    with make_app(tmp_path).app_context():
        yield


def test_flags_unusual_cut_share(py_app: None) -> None:
    brad, target = seed_history()
    assert speaker_anomalies.detect_speaker_cut_anomalies(target.id) == [
        {
            "identity_id": brad.id,
            "name": "Brad",
            "speaker_labels": ["SPEAKER_00"],
            "speech_seconds": 1000.0,
            "removed_seconds": 340.0,
            "cut_share": 0.34,
            "typical_share": 0.04,
            "history_episodes": 6,
        }
    ]


def test_needs_five_history_episodes(py_app: None) -> None:
    _, target = seed_history(count=4)
    assert speaker_anomalies.detect_speaker_cut_anomalies(target.id) == []


def test_history_is_capped_to_most_recent_twenty(py_app: None) -> None:
    _, target = seed_history(count=25)
    [row] = speaker_anomalies.detect_speaker_cut_anomalies(target.id)
    assert row["history_episodes"] == 20


def test_zero_variance_history_uses_spread_floor(py_app: None) -> None:
    # typical 0.25, floor spread 0.02 -> threshold 0.31.
    _, target = seed_history(history_end=250.0, target_end=300.0)
    assert speaker_anomalies.detect_speaker_cut_anomalies(target.id) == []
    target.removed_ad_windows = cut(320.0)
    db.session.commit()
    [row] = speaker_anomalies.detect_speaker_cut_anomalies(target.id)
    assert row["cut_share"] == 0.32


def test_spread_in_history_raises_threshold(py_app: None) -> None:
    # Shares 0.0, 0.1, ..., 0.5: median 0.25, MAD 0.15 -> threshold ~0.917.
    ends = [0.0, 100.0, 200.0, 300.0, 400.0, 500.0]
    _, target = seed_history(history_end=ends)
    target.removed_ad_windows = cut(910.0)
    db.session.commit()
    assert speaker_anomalies.detect_speaker_cut_anomalies(target.id) == []
    target.removed_ad_windows = cut(920.0)
    db.session.commit()
    assert len(speaker_anomalies.detect_speaker_cut_anomalies(target.id)) == 1


def test_removed_below_sixty_seconds_is_ignored(py_app: None) -> None:
    brad, _ = seed_history(speech=100.0, history_end=4.0)
    short = add_post(
        1,
        "short",
        BASE + timedelta(days=200),
        identity=brad,
        speech=100.0,
        windows=cut(59.0),
    )
    db.session.commit()
    # A 0.59 share is far above history, but only 59s were removed.
    assert speaker_anomalies.detect_speaker_cut_anomalies(short.id) == []


def test_future_and_tied_later_episodes_are_not_history(py_app: None) -> None:
    _, target = seed_history(count=5)
    # Move one history episode after the target, and one to the same date with
    # a higher id: only three earlier episodes remain.
    posts = {p.guid: p for p in Post.query.all()}
    posts["h0"].release_date = BASE + timedelta(days=500)
    posts["h1"].release_date = target.release_date
    db.session.commit()
    assert speaker_anomalies.detect_speaker_cut_anomalies(target.id) == []

    # A same-date episode with a lower id counts as earlier.
    posts["h2"].release_date = target.release_date
    posts["h0"].release_date = BASE
    db.session.commit()
    [row] = speaker_anomalies.detect_speaker_cut_anomalies(target.id)
    assert row["history_episodes"] == 5


def test_other_feeds_and_undated_posts_are_not_history(py_app: None) -> None:
    brad, target = seed_history(count=5)
    for n in range(10):
        add_post(2, f"other{n}", BASE, identity=brad, windows=cut(900.0))
    add_post(1, "undated", None, identity=brad, windows=cut(900.0))
    db.session.commit()
    [row] = speaker_anomalies.detect_speaker_cut_anomalies(target.id)
    assert row["history_episodes"] == 5
    assert row["typical_share"] == 0.04


def test_unknown_cuts_are_skipped(py_app: None) -> None:
    _, target = seed_history(count=8)
    for post in Post.query.filter(Post.guid.in_(["h0", "h1"])).all():
        post.removed_ad_windows = None
    db.session.commit()
    [row] = speaker_anomalies.detect_speaker_cut_anomalies(target.id)
    assert row["history_episodes"] == 6
    target.removed_ad_windows = None
    db.session.commit()
    assert speaker_anomalies.detect_speaker_cut_anomalies(target.id) == []


def test_python_stats_fallback_includes_anomalies(
    app, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PODLY_RUST_SPEAKERS_ENABLED", "false")
    app.testing = True
    app.register_blueprint(post_bp)
    with app.app_context():
        _, target = seed_history()
        guid = target.guid
    with mock.patch("app.routes.post_routes.try_render_post_stats", return_value=None):
        response = app.test_client().get(f"/api/posts/{guid}/stats")
    assert response.status_code == 200
    anomalies = response.get_json()["speaker_cut_anomalies"]
    assert [a["name"] for a in anomalies] == ["Brad"]


def test_anomalies_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    rust_bin = _rust_binary_path()
    if rust_bin is None:
        pytest.skip("podly_tools binary not built; skipping Rust↔Python parity check")
    monkeypatch.setenv("PODLY_RUST_SPEAKERS_ENABLED", "false")
    with make_app(tmp_path).app_context():
        _, target = seed_history(history_end=[10.0, 35.0, 40.0, 123.456, 0.0, 70.0])
        other = SpeakerIdentity(name="Other")
        db.session.add(other)
        db.session.commit()
        for post_id in [target.id, 1, 2, 999]:
            proc = subprocess.run(
                [
                    str(rust_bin),
                    "speakers",
                    "anomalies",
                    "--db",
                    str(tmp_path / "speakers.db"),
                    "--request-json",
                    json.dumps({"post_id": post_id}),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            assert proc.returncode == 0, proc.stderr
            assert json.loads(proc.stdout)[
                "result"
            ] == speaker_anomalies._detect_python(post_id)
        assert speaker_anomalies._detect_python(target.id)


@pytest.mark.parametrize("rust", [False, True], ids=["python", "rust"])
def test_stats_hide_speakers_of_a_feed_the_user_cannot_see(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rust: bool
) -> None:
    binary = _rust_binary_path()
    if rust and binary is None:
        pytest.skip("podly_tools binary not built; skipping the Rust stats path")
    monkeypatch.setenv("PODLY_RUST_STATS_ENABLED", "true" if rust else "false")
    monkeypatch.setenv("PODLY_RUST_SPEAKERS_ENABLED", "false")
    if binary is not None:
        monkeypatch.setenv("PODLY_RUST_TOOLS_BIN", str(binary))
    monkeypatch.setattr(
        post_routes, "_sqlite_db_path_for_sidecar", lambda: tmp_path / "speakers.db"
    )
    rendered: list[bool] = []
    render = post_routes.try_render_post_stats

    def recording(**kwargs: Any) -> dict[str, Any] | None:
        stats = render(**kwargs)
        rendered.append(stats is not None)
        return stats

    monkeypatch.setattr(post_routes, "try_render_post_stats", recording)

    app = make_app(tmp_path, require_auth=True)
    app.register_blueprint(post_bp)
    active: dict[str, AuthenticatedUser] = {}

    @app.before_request
    def _login() -> None:
        g.current_user = active["user"]

    with app.app_context():
        seed_history()
        db.session.add(Feed(id=3, title="Three", rss_url="https://a/3"))
        user = User(username="listener", password_hash="x", role="user")
        db.session.add(user)
        db.session.flush()
        Post.query.update({"feed_id": 3})
        db.session.commit()
        user_id = user.id
        client = app.test_client()

        def stats() -> dict[str, Any]:
            response = client.get("/api/posts/target/stats")
            assert response.status_code == 200
            return response.get_json()

        active["user"] = AuthenticatedUser(user_id, "listener", "user")
        hidden = stats()
        db.session.add(UserFeed(user_id=user_id, feed_id=3))
        db.session.commit()
        visible = stats()

    assert rendered == [rust, rust]
    assert [a["name"] for a in visible["speaker_cut_anomalies"]] == ["Brad"]
    named = [
        *visible["transcript_segments"],
        *visible["processing_stats"]["speaker_breakdown"],
    ]
    assert any(entry.get("speaker_identity") == "Brad" for entry in named)
    assert "Brad" not in json.dumps(hidden)

    # Nothing but the names and anomalies differs.
    for entry in named:
        entry.pop("speaker_identity", None)
        entry.pop("speaker_identity_status", None)
    visible["speaker_cut_anomalies"] = []
    assert hidden == visible
