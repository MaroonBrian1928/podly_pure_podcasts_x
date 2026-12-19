from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from flask import Flask, g, request
from werkzeug.test import TestResponse

from app import speaker_search
from app.auth.service import AuthenticatedUser
from app.extensions import db
from app.models import Post, TranscriptSegment, User, UserFeed
from app.routes.speaker_search_routes import speaker_search_bp
from tests.test_speaker_history import make_app, seed

ALL = [1, 2, 3]


def _set_text(post_id: int, start: float, text: str) -> None:
    seg = TranscriptSegment.query.filter_by(post_id=post_id, start_time=start).one()
    seg.text = text


def seed_speech() -> dict[str, int]:
    ids = seed()
    a, b, d = ids["post_a"], ids["post_b"], ids["post_d"]
    _set_text(a, 0, "Hello WORLD from Alice")
    _set_text(a, 30, "no match here")
    _set_text(a, 75, "world after the cut")
    _set_text(a, 100, "world said by Carol")
    _set_text(b, 0, "Another World entirely")
    _set_text(b, 30, "world from the review label")
    _set_text(d, 0, "worlds apart")
    db.session.add(
        TranscriptSegment(
            post_id=a,
            sequence_num=99,
            start_time=52,
            end_time=68,
            text="a world inside the ad",
            speaker_label="SPEAKER_00",
        )
    )
    db.session.commit()
    return ids


@pytest.fixture
def ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[dict[str, int]]:
    monkeypatch.setenv("PODLY_RUST_SPEAKERS_ENABLED", "false")
    app = make_app(tmp_path)
    with app.app_context():
        yield seed_speech()


def test_case_insensitive_and_only_that_identity(ids: dict[str, int]) -> None:
    rows = speaker_search.search_speaker_speech(ids["alice"], ALL, "WoRlD")
    texts = [r["text"] for r in rows]
    assert "world said by Carol" not in texts
    assert "world from the review label" not in texts
    assert sorted(texts) == sorted(
        [
            "Another World entirely",
            "Hello WORLD from Alice",
            "a world inside the ad",
            "world after the cut",
            "worlds apart",
        ]
    )
    carol = speaker_search.search_speaker_speech(ids["carol"], ALL, "world")
    assert [r["text"] for r in carol] == ["world said by Carol"]


def test_feed_scope(ids: dict[str, int]) -> None:
    only_one = speaker_search.search_speaker_speech(ids["alice"], [1], "world")
    assert {r["feed_id"] for r in only_one} == {1}
    assert speaker_search.search_speaker_speech(ids["alice"], [2], "world") == []
    assert speaker_search.search_speaker_speech(ids["alice"], [], "world") == []


def test_ordering_and_limit(ids: dict[str, int]) -> None:
    rows = speaker_search.search_speaker_speech(ids["alice"], ALL, "world")
    assert [(r["post_id"], r["original_start"]) for r in rows] == [
        (ids["post_b"], 0.0),
        (ids["post_a"], 0.0),
        (ids["post_a"], 52.0),
        (ids["post_a"], 75.0),
        (ids["post_d"], 0.0),
    ]
    limited = speaker_search.search_speaker_speech(ids["alice"], ALL, "world", 2)
    assert limited == rows[:2]


def test_processed_times(ids: dict[str, int]) -> None:
    rows = speaker_search.search_speaker_speech(ids["alice"], ALL, "world")
    by_key = {(r["post_id"], r["original_start"]): r for r in rows}
    before = by_key[(ids["post_a"], 0.0)]
    assert (before["processed_start"], before["processed_end"]) == (0.0, 40.0)
    assert before["audio_url"] == "/api/posts/a/audio?feed_id=1"
    assert before["cut"] is False
    after = by_key[(ids["post_a"], 75.0)]
    assert (after["processed_start"], after["processed_end"]) == (55.0, 80.0)
    cut = by_key[(ids["post_a"], 52.0)]
    assert cut["processed_start"] is None and cut["audio_url"] is None
    assert cut["cut"] is True
    no_audio = by_key[(ids["post_b"], 0.0)]
    assert no_audio["processed_start"] is None and no_audio["audio_url"] is None
    assert no_audio["cut"] is False
    merged_cut = by_key[(ids["post_d"], 0.0)]
    assert (merged_cut["processed_start"], merged_cut["processed_end"]) == (0.0, 60.0)


def _unverified_b(
    ids: dict[str, int], monkeypatch: pytest.MonkeyPatch, windows: list
) -> list[dict]:
    from app.routes import voices_routes

    post = db.session.get(Post, ids["post_b"])
    post.processed_audio_path = "/srv/b.mp3"
    db.session.commit()
    monkeypatch.setattr(
        voices_routes, "_removed_windows_for_post", lambda *a, **k: windows
    )
    return speaker_search.search_speaker_speech(ids["alice"], [1], "world")


def test_unverified_cuts_play_approximately(
    ids: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _unverified_b(ids, monkeypatch, [(10.0, 20.0)])
    (first,) = [r for r in rows if r["post_id"] == ids["post_b"]]
    assert first["approximate"] is True and first["cut"] is False
    assert (first["processed_start"], first["processed_end"]) == (0.0, 10.0)
    assert first["audio_url"] == "/api/posts/b/audio?feed_id=1"


def test_line_inside_rebuilt_cut_is_cut(
    ids: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _unverified_b(ids, monkeypatch, [(0.0, 35.0)])
    first = next(
        r for r in rows if r["post_id"] == ids["post_b"] and r["original_start"] == 0.0
    )
    assert first["cut"] is True and first["approximate"] is False
    assert first["processed_start"] is None and first["audio_url"] is None


def test_verified_and_unprocessed_posts_are_not_approximate(
    ids: dict[str, int],
) -> None:
    rows = speaker_search.search_speaker_speech(ids["alice"], ALL, "world")
    by_key = {(r["post_id"], r["original_start"]): r for r in rows}
    assert by_key[(ids["post_a"], 0.0)]["approximate"] is False
    assert by_key[(ids["post_a"], 52.0)]["approximate"] is False
    no_audio = by_key[(ids["post_b"], 0.0)]
    assert no_audio["approximate"] is False
    assert no_audio["processed_start"] is None and no_audio["audio_url"] is None


def test_audio_url_quotes_guid() -> None:
    assert (
        speaker_search.audio_url("a b/c?", 4) == "/api/posts/a%20b/c%3F/audio?feed_id=4"
    )


@pytest.fixture
def client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[tuple[Flask, dict[str, int], dict[str, tuple[int, str]]]]:
    from podcast_processor import voiceprint_backfill

    monkeypatch.setenv("PODLY_RUST_SPEAKERS_ENABLED", "false")
    monkeypatch.setattr(voiceprint_backfill, "_voiceprints_default", lambda: True)
    app = make_app(tmp_path, require_auth=True)
    app.register_blueprint(speaker_search_bp)

    @app.before_request
    def _login() -> None:
        who = request.headers.get("X-User")
        g.current_user = (
            AuthenticatedUser(id=users[who][0], username=who, role=users[who][1])
            if who
            else None
        )

    users: dict[str, tuple[int, str]] = {}
    with app.app_context():
        ids = seed_speech()
        listener = User(username="listener", password_hash="x", role="user")
        db.session.add(listener)
        db.session.flush()
        db.session.add(UserFeed(feed_id=1, user_id=listener.id))
        db.session.commit()
        users["listener"] = (listener.id, "user")
        users["admin"] = (999, "admin")
        yield app, ids, users


def _get(app: Flask, who: str, path: str) -> TestResponse:
    return app.test_client().get(path, headers={"X-User": who})


def test_route_validation(
    client: tuple[Flask, dict[str, int], dict[str, tuple[int, str]]],
) -> None:
    app, ids, _ = client
    base = f"/api/people/{ids['alice']}/speech"
    assert _get(app, "admin", base).status_code == 400
    assert _get(app, "admin", base + "?q=%20a%20").status_code == 400
    assert _get(app, "admin", base + "?q=" + "x" * 101).status_code == 400
    assert _get(app, "admin", base + "?q=world&limit=0").status_code == 400
    assert _get(app, "admin", base + "?q=world&limit=101").status_code == 400
    assert _get(app, "admin", base + "?q=world&limit=abc").status_code == 400


def test_route_results_and_truncation(
    client: tuple[Flask, dict[str, int], dict[str, tuple[int, str]]],
) -> None:
    app, ids, _ = client
    base = f"/api/people/{ids['alice']}/speech?q=%20world%20"
    full = _get(app, "admin", base).get_json()
    assert len(full["results"]) == 5 and full["truncated"] is False
    part = _get(app, "admin", base + "&limit=2").get_json()
    assert part["results"] == full["results"][:2] and part["truncated"] is True


def test_listener_scope_and_404(
    client: tuple[Flask, dict[str, int], dict[str, tuple[int, str]]],
) -> None:
    app, ids, _ = client
    mine = _get(app, "listener", f"/api/people/{ids['alice']}/speech?q=world")
    assert {r["feed_id"] for r in mine.get_json()["results"]} == {1}
    assert (
        _get(app, "listener", f"/api/people/{ids['bob']}/speech?q=world").status_code
        == 404
    )
    assert _get(app, "listener", "/api/people/9999/speech?q=world").status_code == 404
