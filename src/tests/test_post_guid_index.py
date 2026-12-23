from __future__ import annotations

import sqlite3
from pathlib import Path

from flask import Flask
from flask_migrate import upgrade

from app.extensions import db, migrate, migrations_dir
from app.models import Feed, Post


def _migrated_app(tmp_path: Path) -> tuple[Flask, Path]:
    db_path = tmp_path / "post_guid_index.db"
    app = Flask(__name__)
    app.testing = True
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path}"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

    db.init_app(app)
    migrate.init_app(app, db, directory=str(migrations_dir))
    with app.app_context():
        upgrade(directory=str(migrations_dir))
    return app, db_path


def _explain_details(db_path: Path, sql: str, params: tuple[object, ...] = ()) -> str:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
    return "\n".join(str(row[-1]) for row in rows)


def test_post_guid_lookup_uses_ix_post_guid_index(tmp_path: Path) -> None:
    app, db_path = _migrated_app(tmp_path)

    with app.app_context():
        feed_a = Feed(title="Feed A", rss_url="https://a.example.invalid/rss.xml")
        feed_b = Feed(title="Feed B", rss_url="https://b.example.invalid/rss.xml")
        db.session.add_all([feed_a, feed_b])
        db.session.flush()

        # Non-unique index still permits the same guid across distinct feeds.
        db.session.add_all(
            [
                Post(
                    feed_id=feed_a.id,
                    guid="shared-guid",
                    download_url="https://a.example.invalid/ep1.mp3",
                    title="Feed A Ep 1",
                    whitelisted=True,
                ),
                Post(
                    feed_id=feed_b.id,
                    guid="shared-guid",
                    download_url="https://b.example.invalid/ep1.mp3",
                    title="Feed B Ep 1",
                    whitelisted=False,
                ),
            ]
        )
        db.session.commit()

    lookup_plan = _explain_details(
        db_path, "SELECT id, title FROM post WHERE guid = ?", ("shared-guid",)
    )
    assert "ix_post_guid" in lookup_plan
    assert "SCAN post" not in lookup_plan

    exists_plan = _explain_details(
        db_path,
        "SELECT EXISTS (SELECT 1 FROM post WHERE guid = ? AND whitelisted = 1)",
        ("shared-guid",),
    )
    assert "ix_post_guid" in exists_plan
    assert "SCAN post" not in exists_plan

    join_plan = _explain_details(
        db_path,
        "SELECT pj.id, p.title FROM processing_job pj LEFT JOIN post p ON pj.post_guid = p.guid",
    )
    assert "SEARCH p USING INDEX ix_post_guid" in join_plan
    assert "AUTOMATIC" not in join_plan
