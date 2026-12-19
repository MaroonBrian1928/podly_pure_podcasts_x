"""People routes and per-speaker analytics."""

from __future__ import annotations

from collections.abc import Generator
from datetime import datetime
from pathlib import Path

import pytest
from flask import Flask, g
from werkzeug.test import TestResponse

from app.auth.service import AuthenticatedUser
from app.extensions import db
from app.models import Feed, Post, SpeakerIdentity, User, UserFeed
from app.routes.people_routes import people_bp
from app.speaker_analytics import _speaker_analytics_python, get_speaker_analytics
from tests.test_speaker_history import _segments, _vp, make_app, seed


@pytest.fixture
def world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[tuple[Flask, dict[str, int]]]:
    monkeypatch.setenv("PODLY_RUST_SPEAKERS_ENABLED", "false")
    app = make_app(tmp_path, require_auth=True)
    app.register_blueprint(people_bp)
    active: dict[str, AuthenticatedUser | None] = {"user": None}

    @app.before_request
    def _login() -> None:
        g.current_user = active["user"]

    with app.app_context():
        ids = seed()
        feed = Feed(id=4, title="Four", rss_url="https://a/4", voiceprints_enabled=True)
        zed = SpeakerIdentity(name="Zed")
        listener = User(username="listener", password_hash="x", role="user")
        admin = User(username="admin", password_hash="x", role="admin")
        db.session.add_all([feed, zed, listener, admin])
        db.session.flush()
        post = Post(
            feed_id=4,
            guid="z",
            download_url="https://a/z.mp3",
            title="Zed talks",
            release_date=datetime(2024, 3, 1),
        )
        db.session.add(post)
        db.session.flush()
        db.session.add(_vp(post, "SPEAKER_00", "verified", zed))
        _segments(post, [(0, 300, "SPEAKER_00")])
        feed_one = db.session.get(Feed, 1)
        assert feed_one is not None
        feed_one.voiceprints_enabled = True
        db.session.add(UserFeed(user_id=listener.id, feed_id=3))
        db.session.commit()
        ids["zed"] = zed.id
        app.config["_users"] = {
            "listener": AuthenticatedUser(listener.id, "listener", "user"),
            "admin": AuthenticatedUser(admin.id, "admin", "admin"),
        }
        app.config["_active"] = active
        yield app, ids


def _get(app: Flask, who: str, url: str) -> TestResponse:
    app.config["_active"]["user"] = app.config["_users"][who]
    return app.test_client().get(url)


def test_listener_only_sees_accessible_feeds(
    world: tuple[Flask, dict[str, int]],
) -> None:
    app, ids = world
    listed = _get(app, "listener", "/api/people?min_seconds=0").get_json()["people"]
    assert "Zed" not in {p["name"] for p in listed}
    assert _get(app, "listener", f"/api/people/{ids['zed']}").status_code == 404
    assert _get(app, "listener", "/api/people/9999").status_code == 404

    admin_list = _get(app, "admin", "/api/people?min_seconds=0").get_json()["people"]
    assert "Zed" in {p["name"] for p in admin_list}
    assert _get(app, "admin", f"/api/people/{ids['zed']}").status_code == 200


def test_person_payload_shape_and_min_seconds_filter(
    world: tuple[Flask, dict[str, int]],
) -> None:
    app, ids = world
    url = f"/api/people/{ids['alice']}"
    body = _get(app, "admin", url + "?min_seconds=0").get_json()
    assert body["identity"] == {"identity_id": ids["alice"], "name": "Alice"}
    assert len(body["appearances"]) == 3
    default = _get(app, "admin", url).get_json()
    assert [a["post_guid"] for a in default["appearances"]] == ["a", "d"]
    assert default["analytics"]["totals"]["episodes"] == 2


@pytest.mark.parametrize("value", ["abc", "-1", "3601", "nan", "inf"])
def test_min_seconds_validation(
    world: tuple[Flask, dict[str, int]], value: str
) -> None:
    app, ids = world
    assert _get(app, "admin", f"/api/people?min_seconds={value}").status_code == 400
    assert (
        _get(
            app, "admin", f"/api/people/{ids['alice']}?min_seconds={value}"
        ).status_code
        == 400
    )


def test_analytics_months_removed_share_and_coverage(
    world: tuple[Flask, dict[str, int]],
) -> None:
    app, ids = world
    with app.app_context():
        result = _speaker_analytics_python(ids["alice"], [1, 2, 3], 10.0)
    assert result["totals"] == {
        "episodes": 3,
        "feeds": 2,
        "speaking_seconds": 200.123,
        "removed_seconds": 30.123,
        "removed_known_episodes": 2,
        "removed_share": 0.177,
    }
    assert [(m["month"], m["episodes"]) for m in result["by_month"]] == [
        ("2023-05", 1),
        ("2024-01", 1),
        ("2024-02", 1),
    ]
    assert result["by_month"][1] == {
        "month": "2024-01",
        "episodes": 1,
        "speaking_seconds": 100.0,
        "average_share": 0.625,
    }
    assert result["coverage"] == {"processed_episodes": 2, "episodes_with_voices": 2}


def test_analytics_co_speaker_threshold(world: tuple[Flask, dict[str, int]]) -> None:
    app, ids = world
    with app.app_context():
        low = _speaker_analytics_python(ids["alice"], [1, 3], 10.0)
        high = _speaker_analytics_python(ids["alice"], [1, 3], 61.0)
    assert low["co_speakers"] == [
        {"identity_id": ids["carol"], "name": "Carol", "shared_episodes": 1}
    ]
    assert high["co_speakers"] == []


def test_analytics_removed_share_null_without_cut_data(
    world: tuple[Flask, dict[str, int]],
) -> None:
    app, ids = world
    with app.app_context():
        result = _speaker_analytics_python(ids["alice"], [1], 20.0)
        # Only post B (no cut data) when restricted via a high threshold on A.
        only_b = _speaker_analytics_python(ids["alice"], [1], 0.0)
        db.session.query(Post).update({Post.removed_ad_windows: None})
        db.session.commit()
        none_known = _speaker_analytics_python(ids["alice"], [1, 3], 0.0)
    assert result["totals"]["removed_known_episodes"] == 1
    assert only_b["totals"]["episodes"] == 2
    assert none_known["totals"]["removed_share"] is None
    assert none_known["totals"]["removed_known_episodes"] == 0


def test_analytics_empty_scope(world: tuple[Flask, dict[str, int]]) -> None:
    app, ids = world
    with app.app_context():
        result = get_speaker_analytics(ids["alice"], [], 60.0)
    assert result["totals"]["episodes"] == 0
    assert result["by_month"] == []
    assert result["co_speakers"] == []
    assert result["coverage"] == {"processed_episodes": 0, "episodes_with_voices": 0}
