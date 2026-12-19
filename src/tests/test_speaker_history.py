from __future__ import annotations

from collections.abc import Generator
from datetime import datetime
from pathlib import Path

import pytest
from flask import Flask

from app import speaker_history
from app.auth.service import AuthenticatedUser
from app.auth.settings import AuthSettings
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

MODEL_A = "pyannote/a"
MODEL_B = "pyannote/b"


def make_app(tmp_path: Path, *, require_auth: bool = False) -> Flask:
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{tmp_path / 'speakers.db'}"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["AUTH_SETTINGS"] = AuthSettings(
        require_auth=require_auth,
        admin_username="admin",
        admin_password="secret" if require_auth else None,
    )
    db.init_app(app)
    return app


def _vp(
    post: Post,
    label: str,
    status: str | None,
    identity: SpeakerIdentity | None,
    *,
    score: float | None = None,
    model: str = MODEL_A,
) -> SpeakerVoiceprint:
    return SpeakerVoiceprint(
        post_id=post.id,
        speaker_label=label,
        model=model,
        space="wespeaker",
        dim=1,
        embedding=b"\x00\x00\x00\x00",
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


def seed() -> dict[str, int]:
    """Fixture shared with the Rust parity test.

    Expected speech (seconds):
      post A (feed 1): Alice 100 (two labels, overlapping segments), Carol 60;
        episode 160; cut window [50, 70] -> Alice removed 20, Carol 0.
      post B (feed 1): Alice 30; Dave review-only; no cut windows recorded.
      post C (feed 2): Bob 90; empty cut list -> removed 0.
      post D (feed 3): Alice 70.12345; overlapping cut windows -> removed 10.12345.
    """
    db.create_all()
    feeds = [
        Feed(id=1, title="One", rss_url="https://a/1", voiceprints_enabled=None),
        Feed(id=2, title="Two", rss_url="https://a/2", voiceprints_enabled=False),
        Feed(id=3, title="Three", rss_url="https://a/3", voiceprints_enabled=True),
    ]
    db.session.add_all(feeds)
    alice = SpeakerIdentity(name="Alice")
    bob = SpeakerIdentity(name="Bob")
    carol = SpeakerIdentity(name="Carol")
    dave = SpeakerIdentity(name="Dave")
    db.session.add_all([alice, bob, carol, dave])
    db.session.flush()

    def post(
        guid: str,
        feed_id: int,
        release: datetime | None,
        *,
        audio: str | None = None,
        windows: list[list[float]] | None = None,
        original: float | None = None,
    ) -> Post:
        p = Post(
            feed_id=feed_id,
            guid=guid,
            download_url=f"https://a/{guid}.mp3",
            title=f"Episode {guid}",
            release_date=release,
            processed_audio_path=audio,
            removed_ad_windows=windows,
            original_duration_seconds=original,
        )
        db.session.add(p)
        db.session.flush()
        return p

    post_a = post(
        "a",
        1,
        datetime(2024, 1, 2),
        audio="/srv/a.mp3",
        windows=[[50, 70]],
        original=300.0,
    )
    post_b = post("b", 1, datetime(2024, 2, 1, 12, 30, 0, 500000))
    post_c = post("c", 2, None, windows=[], original=100.0)
    post_d = post(
        "d",
        3,
        datetime(2023, 5, 5),
        audio="/srv/d.mp3",
        windows=[[60, 65.5], [64, 80]],
        original=120.0,
    )
    db.session.add_all(
        [
            # auto beats a higher-scoring review
            _vp(post_a, "SPEAKER_00", "review", bob, score=0.9),
            _vp(post_a, "SPEAKER_00", "auto", alice, score=0.5, model=MODEL_B),
            # verified beats a higher-scoring auto
            _vp(post_a, "SPEAKER_01", "auto", bob, score=0.95),
            _vp(post_a, "SPEAKER_01", "verified", carol, score=0.6, model=MODEL_B),
            # second label for the same identity
            _vp(post_a, "SPEAKER_02", "verified", alice),
            _vp(post_b, "SPEAKER_00", "auto", alice, score=0.7),
            _vp(post_b, "SPEAKER_01", "review", dave, score=0.99),
            _vp(post_c, "SPEAKER_00", "verified", bob),
            _vp(post_d, "SPEAKER_00", "auto", alice, score=0.8),
        ]
    )
    _segments(
        post_a,
        [
            (0, 40, "SPEAKER_00"),
            (30, 80, "SPEAKER_00"),
            (75, 100, "SPEAKER_02"),
            (100, 160, "SPEAKER_01"),
            (160, 200, None),
        ],
    )
    _segments(post_b, [(0, 30, "SPEAKER_00"), (30, 200, "SPEAKER_01")])
    _segments(post_c, [(0, 90, "SPEAKER_00")])
    _segments(post_d, [(0, 70.12345, "SPEAKER_00"), (70.12345, 90, "SPEAKER_01")])
    db.session.commit()
    return {
        "alice": alice.id,
        "bob": bob.id,
        "carol": carol.id,
        "dave": dave.id,
        "post_a": post_a.id,
        "post_b": post_b.id,
        "post_c": post_c.id,
        "post_d": post_d.id,
    }


@pytest.fixture
def seeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[dict[str, int]]:
    monkeypatch.setenv("PODLY_RUST_SPEAKERS_ENABLED", "false")
    app = make_app(tmp_path)
    with app.app_context():
        yield seed()


def test_list_people_counts_named_speech_across_feeds(seeded: dict[str, int]) -> None:
    people = speaker_history.list_people([1, 2, 3])
    assert people == [
        {
            "identity_id": seeded["alice"],
            "name": "Alice",
            "episode_count": 2,
            "feed_count": 2,
            "speaking_seconds": 170.123,
            "last_appearance": "2024-01-02T00:00:00",
        },
        {
            "identity_id": seeded["bob"],
            "name": "Bob",
            "episode_count": 1,
            "feed_count": 1,
            "speaking_seconds": 90.0,
            "last_appearance": None,
        },
        {
            "identity_id": seeded["carol"],
            "name": "Carol",
            "episode_count": 1,
            "feed_count": 1,
            "speaking_seconds": 60.0,
            "last_appearance": "2024-01-02T00:00:00",
        },
    ]


def test_list_people_min_seconds_and_feed_scope(seeded: dict[str, int]) -> None:
    people = speaker_history.list_people([1], min_seconds=10)
    assert [(p["name"], p["speaking_seconds"], p["episode_count"]) for p in people] == [
        ("Alice", 130.0, 2),
        ("Carol", 60.0, 1),
    ]
    assert people[0]["last_appearance"] == "2024-02-01T12:30:00.500000"
    assert speaker_history.list_people([1], min_seconds=61) == [
        {
            "identity_id": seeded["alice"],
            "name": "Alice",
            "episode_count": 1,
            "feed_count": 1,
            "speaking_seconds": 100.0,
            "last_appearance": "2024-01-02T00:00:00",
        }
    ]
    assert speaker_history.list_people([]) == []


def test_review_only_identity_never_counts(seeded: dict[str, int]) -> None:
    names = {p["name"] for p in speaker_history.list_people([1, 2, 3], min_seconds=0)}
    assert "Dave" not in names
    assert speaker_history.get_identity(seeded["dave"], [1, 2, 3]) is None


def test_appearances_merge_labels_share_and_removed(seeded: dict[str, int]) -> None:
    rows = speaker_history.get_speaker_appearances(
        seeded["alice"], [1, 2, 3], min_seconds=10
    )
    assert [r["post_guid"] for r in rows] == ["b", "a", "d"]
    by_guid = {r["post_guid"]: r for r in rows}
    a = by_guid["a"]
    assert a["speaker_labels"] == ["SPEAKER_00", "SPEAKER_02"]
    assert a["match_status"] == "verified"
    assert a["speaking_seconds"] == 100.0
    assert a["episode_speech_seconds"] == 160.0
    assert a["share"] == 0.625
    assert a["removed_seconds"] == 20.0
    assert a["audio_available"] is True
    assert a["feed_title"] == "One"
    assert a["release_date"] == "2024-01-02T00:00:00"
    b = by_guid["b"]
    assert b["match_status"] == "auto"
    assert b["removed_seconds"] is None
    assert b["audio_available"] is False
    assert b["share"] == 0.15
    d = by_guid["d"]
    assert d["speaking_seconds"] == 70.123
    assert d["removed_seconds"] == 10.123


def test_appearances_removed_zero_when_cuts_miss_speaker(
    seeded: dict[str, int],
) -> None:
    carol = speaker_history.get_speaker_appearances(seeded["carol"], [1])
    assert len(carol) == 1
    assert carol[0]["removed_seconds"] == 0.0
    bob = speaker_history.get_speaker_appearances(seeded["bob"], [1, 2, 3])
    assert [r["post_guid"] for r in bob] == ["c"]
    assert bob[0]["removed_seconds"] == 0.0
    assert bob[0]["release_date"] is None


def test_appearances_feed_scope_and_min_seconds(seeded: dict[str, int]) -> None:
    assert [
        r["post_guid"]
        for r in speaker_history.get_speaker_appearances(seeded["alice"], [1])
    ] == ["a"]
    assert speaker_history.get_speaker_appearances(seeded["alice"], [2]) == []


def test_get_identity_hides_inaccessible_only_identity(
    seeded: dict[str, int],
) -> None:
    assert speaker_history.get_identity(seeded["bob"], [1, 3]) is None
    assert speaker_history.get_identity(seeded["bob"], [1, 2, 3]) == {
        "identity_id": seeded["bob"],
        "name": "Bob",
    }
    assert speaker_history.get_identity(999, [1, 2, 3]) is None


def test_post_speaker_intervals(seeded: dict[str, int]) -> None:
    assert speaker_history.post_speaker_intervals(seeded["post_a"]) == {
        seeded["alice"]: [(0.0, 100.0)],
        seeded["carol"]: [(100.0, 160.0)],
    }
    assert speaker_history.post_speaker_intervals(999) == {}


def test_interval_helpers() -> None:
    merged = speaker_history.merge_intervals([(5, 10), (0, 6), (12, 12), (10, 11)])
    assert merged == [(0, 11)]
    assert speaker_history.intersection_length(
        [(0, 10), (20, 30)], [(5, 25)]
    ) == pytest.approx(10.0)


def test_accessible_feed_ids(tmp_path: Path) -> None:
    app = make_app(tmp_path, require_auth=True)
    with app.app_context():
        seed()
        listener = User(username="listener", password_hash="x", role="user")
        db.session.add(listener)
        db.session.flush()
        db.session.add(UserFeed(feed_id=3, user_id=listener.id))
        db.session.commit()
        assert (
            speaker_history.accessible_feed_ids(
                AuthenticatedUser(id=99, username="admin", role="admin")
            )
            is None
        )
        assert speaker_history.accessible_feed_ids(
            AuthenticatedUser(id=listener.id, username="listener", role="user")
        ) == {1, 3}
        assert speaker_history.accessible_feed_ids(None) == set()

    open_app = make_app(tmp_path / "open", require_auth=False)
    (tmp_path / "open").mkdir()
    with open_app.app_context():
        assert speaker_history.accessible_feed_ids(None) is None


def test_voiceprint_feed_ids_honours_feed_override(
    seeded: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    from podcast_processor import voiceprint_backfill

    monkeypatch.setattr(voiceprint_backfill, "_voiceprints_default", lambda: False)
    assert speaker_history.voiceprint_feed_ids(None) == [3]
    assert speaker_history.voiceprint_feed_ids({1, 2}) == []
    monkeypatch.setattr(voiceprint_backfill, "_voiceprints_default", lambda: True)
    assert speaker_history.voiceprint_feed_ids(None) == [1, 3]
    assert speaker_history.voiceprint_feed_ids({2, 3}) == [3]
