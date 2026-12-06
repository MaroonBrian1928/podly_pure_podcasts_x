import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from flask import g

from app.extensions import db
from app.models import (
    Feed,
    Identification,
    ModelCall,
    Post,
    ProcessingJob,
    TranscriptSegment,
    User,
    UserFeed,
)
from app.routes.wrapped_routes import WrappedEpisode, build_wrapped, wrapped_bp


def _post(feed: Feed, guid: str, **kwargs: Any) -> Post:
    defaults: dict[str, Any] = {
        "feed_id": feed.id,
        "guid": guid,
        "title": guid.title(),
        "download_url": f"https://example.com/{guid}.mp3",
        "release_date": datetime(2026, 3, 1, tzinfo=UTC),
        "download_count": 1,
    }
    defaults.update(kwargs)
    return Post(**defaults)


@pytest.fixture
def seeded(app: Any) -> dict[str, Any]:
    app.register_blueprint(wrapped_bp)
    # Feed 1 is every user's implicit membership; keep it empty here.
    starter = Feed(title="Starter", rss_url="https://example.com/starter.xml")
    db.session.add(starter)
    db.session.flush()
    alpha = Feed(title="Alpha", rss_url="https://example.com/a.xml")
    beta = Feed(title="Beta", rss_url="https://example.com/b.xml")
    admin = User(username="admin", password_hash="x", role="admin")
    listener = User(username="listener", password_hash="x", role="user")
    db.session.add_all([alpha, beta, admin, listener])
    db.session.flush()
    db.session.add_all(
        [
            UserFeed(feed_id=alpha.id, user_id=admin.id),
            UserFeed(feed_id=beta.id, user_id=admin.id),
            UserFeed(feed_id=beta.id, user_id=listener.id),
            _post(
                alpha,
                "a1",
                download_count=5,
                original_duration_seconds=1000.0,
                removed_ad_windows=[[0.0, 60.0], [500.0, 620.0]],
                release_date=datetime(2026, 1, 10, tzinfo=UTC),
            ),
            _post(
                alpha,
                "a2",
                download_count=2,
                original_duration_seconds=1000.0,
                removed_ad_windows=[],
                release_date=datetime(2026, 1, 20, tzinfo=UTC),
            ),
            _post(
                alpha,
                "a3",
                download_count=1,
                original_duration_seconds=1000.0,
                removed_ad_windows=[[10.0, 40.0]],
                release_date=datetime(2026, 2, 5, tzinfo=UTC),
            ),
            _post(beta, "b1", download_count=9, duration=1800),
            _post(beta, "never", download_count=0),
            _post(beta, "old", release_date=datetime(2025, 6, 1, tzinfo=UTC)),
        ]
    )
    db.session.commit()
    return {
        "admin": admin,
        "listener": listener,
        "alpha": alpha,
        "beta": beta,
        "starter": starter,
    }


def _login(app: Any, user: User | None) -> None:
    app.config["AUTH_SETTINGS"] = SimpleNamespace(require_auth=True)

    @app.before_request
    def _set_user() -> None:
        g.current_user = SimpleNamespace(id=user.id) if user else None


def test_wrapped_without_auth_covers_every_downloaded_episode(
    app: Any, seeded: dict[str, Any]
) -> None:
    data = app.test_client().get("/api/wrapped?year=2026").get_json()

    assert data["scope"]["kind"] == "all"
    assert data["users"] is None
    assert data["available_years"] == [2026, 2025]
    totals = data["totals"]
    assert totals["episodes"] == 4
    assert totals["downloads"] == 17
    assert totals["shows"] == 2
    assert totals["ad_seconds_removed"] == 210.0
    assert totals["ad_breaks_removed"] == 3
    assert totals["episodes_with_cut_data"] == 3
    # 820 + 1000 + 970 from cut records, plus b1's 1800 s feed duration
    assert totals["ad_free_seconds"] == 4590.0

    assert [s["title"] for s in data["top_shows"]] == ["Beta", "Alpha"]
    assert data["top_shows"][1]["ad_seconds_removed"] == 210.0
    assert [e["guid"] for e in data["top_episodes"]] == ["b1", "a1", "a2", "a3"]
    assert data["longest_ad_break"]["guid"] == "a1"
    assert data["longest_ad_break"]["seconds"] == 120.0
    assert data["longest_ad_break"]["starts_at"] == 500.0
    assert data["most_ad_heavy_show"]["title"] == "Alpha"
    assert data["most_ad_heavy_show"]["ad_share"] == 0.07
    assert data["months"][0]["episodes"] == 2
    assert data["months"][0]["ad_seconds_removed"] == 180.0
    assert data["busiest_month"] == 1


def test_wrapped_scopes_to_the_users_subscriptions(
    app: Any, seeded: dict[str, Any]
) -> None:
    _login(app, seeded["listener"])
    data = app.test_client().get("/api/wrapped?year=2026").get_json()

    assert data["scope"] == {
        "kind": "user",
        "user_id": seeded["listener"].id,
        "username": "listener",
    }
    assert data["users"] is None
    assert data["totals"]["episodes"] == 1
    assert data["top_shows"][0]["title"] == "Beta"
    assert data["most_ad_heavy_show"] is None
    assert data["longest_ad_break"] is None


def test_wrapped_rejects_non_admin_viewing_others(
    app: Any, seeded: dict[str, Any]
) -> None:
    _login(app, seeded["listener"])
    client = app.test_client()

    assert client.get(f"/api/wrapped?user={seeded['admin'].id}").status_code == 403
    assert client.get("/api/wrapped?user=all").status_code == 403


def test_wrapped_admin_can_switch_users_and_view_everyone(
    app: Any, seeded: dict[str, Any]
) -> None:
    _login(app, seeded["admin"])
    client = app.test_client()

    listener = client.get(
        f"/api/wrapped?year=2026&user={seeded['listener'].id}"
    ).get_json()
    assert listener["scope"]["username"] == "listener"
    assert listener["totals"]["episodes"] == 1
    assert [u["username"] for u in listener["users"]] == ["admin", "listener"]

    everyone = client.get("/api/wrapped?year=2026&user=all").get_json()
    assert everyone["scope"]["kind"] == "all"
    assert everyone["totals"]["episodes"] == 4

    assert client.get("/api/wrapped?user=999").status_code == 404
    assert client.get("/api/wrapped?user=abc").status_code == 400


def test_wrapped_requires_login_when_auth_enabled(
    app: Any, seeded: dict[str, Any]
) -> None:
    _login(app, None)
    assert app.test_client().get("/api/wrapped").status_code == 401


def test_wrapped_user_without_subscriptions_gets_empty_summary(
    app: Any, seeded: dict[str, Any]
) -> None:
    loner = User(username="loner", password_hash="x", role="user")
    db.session.add(loner)
    db.session.commit()
    _login(app, loner)

    data = app.test_client().get("/api/wrapped").get_json()

    assert data["available_years"] == []
    assert data["totals"]["episodes"] == 0
    assert data["top_shows"] == []
    assert data["busiest_month"] is None


def _ad_line(post: Post, seq: int, text: str, label: str = "ad") -> None:
    call = ModelCall(
        post_id=post.id,
        model_name="test",
        first_segment_sequence_num=seq,
        last_segment_sequence_num=seq,
        prompt="p",
        status="success",
    )
    segment = TranscriptSegment(
        post_id=post.id,
        sequence_num=seq,
        start_time=float(seq),
        end_time=float(seq) + 1,
        text=text,
    )
    db.session.add_all([call, segment])
    db.session.flush()
    db.session.add(
        Identification(
            transcript_segment_id=segment.id, model_call_id=call.id, label=label
        )
    )


def test_wrapped_reports_sponsors_repeated_ad_and_bleeps(
    app: Any, seeded: dict[str, Any]
) -> None:
    posts = {p.guid: p for p in Post.query.all()}
    jingle = "Like a good neighbor, State Farm is there."
    _ad_line(posts["a1"], 1, jingle)
    _ad_line(posts["a1"], 2, "Head to statefarm.com today.")
    _ad_line(posts["a3"], 1, jingle)
    _ad_line(posts["b1"], 1, jingle)
    _ad_line(posts["b1"], 2, "Go to quince.com for free shipping.")
    _ad_line(posts["old"], 1, "Go to quince.com for free shipping.")
    _ad_line(posts["a2"], 1, "Visit mintmobile.com now.", label="content")
    posts["a1"].bleep_windows = [{"start_time": 100.0, "end_time": 100.4}] * 3
    posts["a2"].bleep_windows = []
    posts["b1"].bleep_windows = [{"start_time": 2.0, "end_time": 2.3}]
    db.session.commit()

    data = app.test_client().get("/api/wrapped?year=2026").get_json()

    assert [(s["name"], s["episodes"]) for s in data["sponsors"]] == [
        ("Quince", 1),
        ("State Farm", 1),
    ]
    assert data["most_repeated_ad"] == {"text": jingle, "episodes": 3, "shows": 2}
    jar = data["swear_jar"]
    assert jar["bleeps"] == 4
    assert jar["episodes"] == 3
    assert jar["shows"] == 2
    assert jar["top_show"]["title"] == "Alpha"
    assert jar["top_show"]["bleeps"] == 3


def test_wrapped_without_ads_or_bleeps_omits_those_cards(
    app: Any, seeded: dict[str, Any]
) -> None:
    data = app.test_client().get("/api/wrapped?year=2026").get_json()

    assert data["sponsors"] == []
    assert data["most_repeated_ad"] is None
    assert data["swear_jar"] is None


def test_bleeps_inside_cut_ads_are_not_counted(
    app: Any, seeded: dict[str, Any]
) -> None:
    post = Post.query.filter_by(guid="a1").one()
    # a1 cuts [0, 60] and [500, 620]
    post.bleep_windows = [
        {"start_time": 10.0, "end_time": 10.5},
        {"start_time": 59.8, "end_time": 60.4},
        {"start_time": 700.0, "end_time": 700.4},
    ]
    db.session.commit()

    data = app.test_client().get("/api/wrapped?year=2026").get_json()

    assert data["swear_jar"]["bleeps"] == 2


def test_chapter_cuts_count_when_no_cut_windows_were_recorded(
    app: Any, seeded: dict[str, Any]
) -> None:
    post = Post.query.filter_by(guid="b1").one()
    post.original_duration_seconds = 1800.0
    post.chapter_data = json.dumps(
        {
            "chapters_removed": [
                {"title": "Sponsor", "start_time": 100.0, "end_time": 190.0}
            ]
        }
    )
    db.session.commit()

    data = app.test_client().get("/api/wrapped?year=2026").get_json()

    assert data["totals"]["ad_seconds_removed"] == 300.0
    assert data["totals"]["episodes_with_cut_data"] == 4


def _episode(guid: str, windows: list[tuple[float, float]]) -> WrappedEpisode:
    return WrappedEpisode(
        post_id=1,
        guid=guid,
        title=guid,
        feed_id=1,
        feed_title="Show",
        feed_image_url=None,
        image_url=None,
        release_date=datetime(2026, 5, 1, tzinfo=UTC),
        downloads=1,
        original_seconds=1000.0,
        duration_seconds=None,
        cut_windows=windows,
    )


def test_longest_break_compares_unrounded_lengths() -> None:
    data = build_wrapped(
        [_episode("first", [(0.0, 60.03)]), _episode("second", [(0.0, 60.01)])],
        2026,
    )

    assert data["longest_ad_break"]["guid"] == "first"


def test_feed_one_counts_for_every_user(app: Any, seeded: dict[str, Any]) -> None:
    starter = seeded["starter"]
    assert starter.id == 1
    db.session.add(_post(starter, "starter-ep", download_count=4))
    db.session.commit()
    _login(app, seeded["listener"])

    data = app.test_client().get("/api/wrapped?year=2026").get_json()

    assert {s["title"] for s in data["top_shows"]} == {"Beta", "Starter"}


def test_ad_heavy_uses_rebuilt_length_for_chapter_cuts() -> None:
    episodes = [
        WrappedEpisode(
            post_id=i,
            guid=f"c{i}",
            title=f"c{i}",
            feed_id=1,
            feed_title="Chapters",
            feed_image_url=None,
            image_url=None,
            release_date=datetime(2026, 5, 1, tzinfo=UTC),
            downloads=1,
            original_seconds=None,
            duration_seconds=900.0,
            cut_windows=[(0.0, 100.0)],
        )
        for i in range(3)
    ]

    data = build_wrapped(episodes, 2026)

    assert data["most_ad_heavy_show"]["ad_share"] == 0.1


def test_overlapping_removed_chapters_count_as_one_break(
    app: Any, seeded: dict[str, Any]
) -> None:
    post = Post.query.filter_by(guid="b1").one()
    post.chapter_data = json.dumps(
        {
            "chapters_removed": [
                {"title": "Ad 1", "start_time": 60.0, "end_time": 120.0},
                {"title": "Ad 2", "start_time": 100.0, "end_time": 140.0},
            ]
        }
    )
    db.session.commit()

    data = app.test_client().get("/api/wrapped?year=2026").get_json()

    assert data["totals"]["ad_breaks_removed"] == 4
    assert data["totals"]["ad_seconds_removed"] == 290.0


@pytest.mark.parametrize("year", ["0", "9999", "-5"])
def test_wrapped_rejects_years_out_of_range(
    app: Any, seeded: dict[str, Any], year: str
) -> None:
    assert app.test_client().get(f"/api/wrapped?year={year}").status_code == 400


def _job(guid: str, minutes: float, status: str = "completed") -> ProcessingJob:
    started = datetime(2026, 3, 1, 12, 0)
    return ProcessingJob(
        post_guid=guid,
        status=status,
        started_at=started,
        completed_at=started + timedelta(minutes=minutes),
    )


def test_behind_the_scenes_counts_jobs_and_shows_cost_to_admins(
    app: Any, seeded: dict[str, Any]
) -> None:
    posts = {p.guid: p for p in Post.query.all()}
    db.session.add_all(
        [
            _job("a1", 10),
            _job("a1", 5),
            _job("b1", 20),
            _job("b1", 99, status="failed"),
            _job("old", 30),
            # a second episode shares this GUID, so its jobs are ambiguous
            _job("a3", 40),
            _post(seeded["beta"], "a3", release_date=datetime(2024, 1, 1, tzinfo=UTC)),
        ]
    )
    for guid, cost in (("a1", 0.25), ("b1", None)):
        db.session.add(
            ModelCall(
                post_id=posts[guid].id,
                model_name="m",
                first_segment_sequence_num=0,
                last_segment_sequence_num=1,
                prompt="p",
                status="success",
                estimated_cost_usd=cost,
            )
        )
    db.session.commit()

    _login(app, seeded["admin"])
    admin_view = app.test_client().get("/api/wrapped?year=2026").get_json()
    bts = admin_view["behind_the_scenes"]
    assert bts["jobs"] == 3
    assert bts["processing_seconds"] == 35 * 60
    assert bts["cost_usd"] == 0.25
    assert (bts["model_calls"], bts["priced_calls"]) == (2, 1)


def test_behind_the_scenes_hides_cost_from_regular_users(
    app: Any, seeded: dict[str, Any]
) -> None:
    db.session.add(_job("b1", 20))
    db.session.commit()
    _login(app, seeded["listener"])

    bts = (
        app.test_client().get("/api/wrapped?year=2026").get_json()["behind_the_scenes"]
    )

    assert bts["jobs"] == 1
    assert bts["cost_usd"] is None
    assert bts["model_calls"] is None


def test_marathon_and_release_timing(app: Any, seeded: dict[str, Any]) -> None:
    data = app.test_client().get("/api/wrapped?year=2026").get_json()

    # b1 has no cut record, so its 1800 s feed duration is the longest
    assert data["marathon_episode"]["guid"] == "b1"
    assert data["marathon_episode"]["seconds"] == 1800
    assert data["release_times"] == sorted(
        int(datetime(*ymd, tzinfo=UTC).timestamp())
        for ymd in ((2026, 1, 10), (2026, 1, 20), (2026, 2, 5), (2026, 3, 1))
    )
    # Alpha has 3 releases in 2026, below the clockwork minimum
    assert data["clockwork"] is None


def test_behind_the_scenes_leaves_unrecorded_cost_unknown(
    app: Any, seeded: dict[str, Any]
) -> None:
    post = Post.query.filter_by(guid="b1").one()
    db.session.add_all(
        [
            _job("b1", 20),
            ModelCall(
                post_id=post.id,
                model_name="m",
                first_segment_sequence_num=0,
                last_segment_sequence_num=1,
                prompt="p",
                status="success",
                estimated_cost_usd=None,
            ),
        ]
    )
    db.session.commit()
    _login(app, seeded["admin"])

    bts = (
        app.test_client().get("/api/wrapped?year=2026").get_json()["behind_the_scenes"]
    )

    assert bts["cost_usd"] is None
    assert (bts["model_calls"], bts["priced_calls"]) == (1, 0)


def test_sponsor_linked_in_feed_description_still_counts(
    app: Any, seeded: dict[str, Any]
) -> None:
    seeded["beta"].description = "Sponsored by Quince. Visit quince.com."
    posts = {p.guid: p for p in Post.query.all()}
    _ad_line(posts["b1"], 1, "Go to quince.com for free shipping.")
    db.session.commit()

    data = app.test_client().get("/api/wrapped?year=2026").get_json()

    assert [s["name"] for s in data["sponsors"]] == ["Quince"]
