from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from flask import g

from app.extensions import db
from app.models import Feed, Post, User, UserFeed
from app.routes.wrapped_routes import wrapped_bp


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
    return {"admin": admin, "listener": listener, "alpha": alpha, "beta": beta}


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
