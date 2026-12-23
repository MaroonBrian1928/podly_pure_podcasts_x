from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from flask import Flask
from flask_migrate import upgrade
from sqlalchemy import text

from app.auth.middleware import SESSION_USER_KEY, init_auth_middleware
from app.extensions import db, migrate, migrations_dir
from app.jobs_manager import JobsManager
from app.jobs_manager_run_service import (
    count_failed_jobs_queue,
    list_failed_jobs_queue,
)
from app.models import Feed, JobsManagerRun, Post, ProcessingJob, User
from app.routes.jobs_routes import jobs_bp
from app.writer.actions.jobs import (
    dismiss_all_failed_jobs_action,
    dismiss_failed_job_action,
)
from app.writer.protocol import WriteResult
from shared.rust_sidecar import (
    RUST_JOBS_ENABLED_ENV,
    RUST_TOOLS_BIN_ENV,
    try_count_failed_jobs,
    try_get_jobs_manager_status,
    try_list_failed_jobs,
)


def _create_app(tmp_path: Path, *, require_auth: bool = False) -> tuple[Flask, Path]:
    db_path = tmp_path / "sqlite3.db"
    app = Flask(__name__)
    app.secret_key = "test-secret"
    app.testing = True
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path}"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["AUTH_SETTINGS"] = SimpleNamespace(require_auth=require_auth)

    db.init_app(app)
    migrate.init_app(app, db, directory=str(migrations_dir))
    init_auth_middleware(app)
    app.register_blueprint(jobs_bp)

    with app.app_context():
        upgrade(directory=str(migrations_dir))

    return app, db_path


def _seed_feed_and_post(
    *,
    feed_title: str = "Test Podcast",
    rss_url: str = "https://example.invalid/feed.xml",
    post_guid: str = "post-1",
    post_title: str = "Episode 1",
    whitelisted: bool = True,
    feed: Feed | None = None,
) -> tuple[Feed, Post]:
    if feed is None:
        feed = Feed(title=feed_title, rss_url=rss_url)
        db.session.add(feed)
        db.session.flush()
    post = Post(
        feed_id=feed.id,
        guid=post_guid,
        download_url=f"https://example.invalid/{post_guid}.mp3",
        title=post_title,
        whitelisted=whitelisted,
    )
    db.session.add(post)
    db.session.flush()
    return feed, post


def _seed_job(
    *,
    job_id: str,
    post_guid: str,
    status: str,
    created_at: datetime,
    started_at: datetime | None = None,
    completed_at: datetime | None = None,
    current_step: int = 2,
    step_name: str = "Transcribing",
    total_steps: int = 4,
    progress_percentage: float = 50.0,
    error_message: str | None = None,
    dismissed_at: datetime | None = None,
    run_id: str | None = None,
) -> ProcessingJob:
    job = ProcessingJob(
        id=job_id,
        jobs_manager_run_id=run_id,
        post_guid=post_guid,
        status=status,
        current_step=current_step,
        step_name=step_name,
        total_steps=total_steps,
        progress_percentage=progress_percentage,
        created_at=created_at,
        started_at=started_at,
        completed_at=completed_at,
        error_message=error_message,
        dismissed_at=dismissed_at,
    )
    db.session.add(job)
    db.session.flush()
    return job


def _fake_writer_action(action: str, params: dict, wait: bool = True) -> WriteResult:
    del wait
    if action == "dismiss_failed_job":
        data = dismiss_failed_job_action(params)
        db.session.commit()
        return WriteResult("cmd-dismiss", True, data=data)
    if action == "dismiss_all_failed_jobs":
        data = dismiss_all_failed_jobs_action(params)
        db.session.commit()
        return WriteResult("cmd-dismiss-all", True, data=data)
    raise AssertionError(f"Unexpected writer action: {action}")


def test_failed_queue_listing_rules_and_rust_sidecar_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, db_path = _create_app(tmp_path)
    base = datetime(2026, 6, 1, 12, 0, 0)

    with app.app_context():
        feed, _ = _seed_feed_and_post(
            post_guid="ep-failed-multi",
            post_title="Multi-attempt Failure",
            whitelisted=True,
        )
        _seed_feed_and_post(
            feed=feed,
            post_guid="ep-reappeared",
            post_title="Reappeared After Dismiss",
            whitelisted=True,
        )
        _seed_feed_and_post(
            feed=feed,
            post_guid="ep-dismissed",
            post_title="Dismissed Failure",
            whitelisted=True,
        )
        _seed_feed_and_post(
            feed=feed,
            post_guid="ep-recovered",
            post_title="Recovered Episode",
            whitelisted=True,
        )
        _seed_feed_and_post(
            feed=feed,
            post_guid="ep-retrying",
            post_title="Retrying Episode",
            whitelisted=True,
        )
        _seed_feed_and_post(
            feed=feed,
            post_guid="ep-skipped",
            post_title="Skipped Episode",
            whitelisted=True,
        )
        _seed_feed_and_post(
            feed=feed,
            post_guid="ep-cancelled",
            post_title="Cancelled Episode",
            whitelisted=True,
        )
        _seed_feed_and_post(
            feed=feed,
            post_guid="ep-unticked",
            post_title="Unticked Episode",
            whitelisted=False,
        )

        # 1. Episode with two failed attempts -> only latest appears, attempt_count=2
        _seed_job(
            job_id="job-multi-1",
            post_guid="ep-failed-multi",
            status="failed",
            created_at=base,
            started_at=base + timedelta(seconds=5),
            completed_at=base + timedelta(minutes=1),
            current_step=1,
            step_name="Downloading",
            error_message="First failure",
        )
        _seed_job(
            job_id="job-multi-2",
            post_guid="ep-failed-multi",
            status="failed",
            created_at=base + timedelta(minutes=10),
            started_at=base + timedelta(minutes=10, seconds=5),
            completed_at=base + timedelta(minutes=11),
            current_step=2,
            step_name="Transcribing",
            error_message="Whisper timed out",
        )

        # 2. Dismissed earlier failure + newer failure -> reappears with attempt_count=2
        _seed_job(
            job_id="job-reappear-1",
            post_guid="ep-reappeared",
            status="failed",
            created_at=base,
            completed_at=base + timedelta(minutes=2),
            error_message="Old failure",
            dismissed_at=base + timedelta(minutes=3),
        )
        _seed_job(
            job_id="job-reappear-2",
            post_guid="ep-reappeared",
            status="failed",
            created_at=base + timedelta(minutes=20),
            started_at=base + timedelta(minutes=20, seconds=2),
            completed_at=base + timedelta(minutes=25),
            current_step=3,
            step_name="Classifying ads",
            error_message="LLM quota exceeded",
        )

        # 3. Dismissed latest failure -> hidden
        _seed_job(
            job_id="job-dismissed",
            post_guid="ep-dismissed",
            status="failed",
            created_at=base + timedelta(minutes=5),
            completed_at=base + timedelta(minutes=6),
            error_message="Ignored error",
            dismissed_at=base + timedelta(minutes=7),
        )

        # 4. Failed earlier, later completed -> hidden
        _seed_job(
            job_id="job-rec-1",
            post_guid="ep-recovered",
            status="failed",
            created_at=base,
            completed_at=base + timedelta(minutes=1),
            error_message="Transient error",
        )
        _seed_job(
            job_id="job-rec-2",
            post_guid="ep-recovered",
            status="completed",
            created_at=base + timedelta(minutes=5),
            completed_at=base + timedelta(minutes=8),
            current_step=4,
            step_name="Completed",
        )

        # 5. Failed earlier, newer pending retry -> hidden immediately
        _seed_job(
            job_id="job-retry-1",
            post_guid="ep-retrying",
            status="failed",
            created_at=base,
            completed_at=base + timedelta(minutes=1),
            error_message="Failed once",
        )
        _seed_job(
            job_id="job-retry-2",
            post_guid="ep-retrying",
            status="pending",
            created_at=base + timedelta(minutes=6),
            current_step=0,
            step_name="Queued",
        )

        # 6. Skipped and cancelled -> never appear
        _seed_job(
            job_id="job-skipped",
            post_guid="ep-skipped",
            status="skipped",
            created_at=base + timedelta(minutes=30),
            completed_at=base + timedelta(minutes=30),
            step_name="Already processed",
        )
        _seed_job(
            job_id="job-cancelled",
            post_guid="ep-cancelled",
            status="cancelled",
            created_at=base + timedelta(minutes=31),
            completed_at=base + timedelta(minutes=31),
            error_message="Cancelled by user request",
        )

        # 7. Unticked (not whitelisted) post -> never appears
        _seed_job(
            job_id="job-unticked",
            post_guid="ep-unticked",
            status="failed",
            created_at=base + timedelta(minutes=32),
            completed_at=base + timedelta(minutes=33),
            error_message="Should not appear",
        )
        db.session.commit()

        # Verify Python listing & paging (newest first)
        monkeypatch.setenv(RUST_JOBS_ENABLED_ENV, "0")
        client = app.test_client()

        resp_all = client.get("/api/jobs/failed")
        assert resp_all.status_code == 200
        payload = resp_all.get_json()
        assert payload["total"] == 2
        assert payload["limit"] == 50
        assert payload["offset"] == 0
        assert [item["job_id"] for item in payload["items"]] == [
            "job-reappear-2",
            "job-multi-2",
        ]
        first = payload["items"][0]
        assert first["feed_id"] == feed.id
        assert first["feed_title"] == "Test Podcast"
        assert first["post_guid"] == "ep-reappeared"
        assert first["post_title"] == "Reappeared After Dismiss"
        assert first["step"] == 3
        assert first["step_name"] == "Classifying ads"
        assert first["error_message"] == "LLM quota exceeded"
        assert first["attempt_count"] == 2
        assert first["failed_at"] == "2026-06-01T12:25:00"

        # Verify paging
        page1 = client.get("/api/jobs/failed?limit=1&offset=0").get_json()
        page2 = client.get("/api/jobs/failed?limit=1&offset=1").get_json()
        assert page1["total"] == 2
        assert [i["job_id"] for i in page1["items"]] == ["job-reappear-2"]
        assert page2["total"] == 2
        assert [i["job_id"] for i in page2["items"]] == ["job-multi-2"]

        # Verify status payload stays lightweight (no failed_queue_count on 1s poll)
        status_resp = client.get("/api/job-manager/status")
        assert status_resp.status_code == 200
        assert "failed_queue_count" not in status_resp.get_json()

        # Verify dedicated count endpoint
        count_resp = client.get("/api/jobs/failed/count")
        assert count_resp.status_code == 200
        assert count_resp.get_json() == {"count": 2}

        # Verify Rust sidecar parity when binary is available (CI builds podly_tools)
        rust_bin = os.environ.get(RUST_TOOLS_BIN_ENV)
        if rust_bin and Path(rust_bin).is_file():
            monkeypatch.setenv(RUST_JOBS_ENABLED_ENV, "1")
            rust_failed = try_list_failed_jobs(db_path=db_path, limit=50, offset=0)
            assert rust_failed is not None
            assert rust_failed == payload

            rust_count = try_count_failed_jobs(db_path=db_path)
            assert rust_count == {"count": 2}

            rust_status = try_get_jobs_manager_status(db_path=db_path)
            assert rust_status is not None
            assert "failed_queue_count" not in rust_status
            assert rust_status == status_resp.get_json()


def test_failed_queue_orders_date_only_and_short_fractions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, db_path = _create_app(tmp_path)
    with app.app_context():
        feed = None
        for index in range(3):
            feed, _ = _seed_feed_and_post(post_guid=f"time-{index}", feed=feed)
            _seed_job(
                job_id=f"time-job-{index}",
                post_guid=f"time-{index}",
                status="failed",
                created_at=datetime(2026, 1, 1),
            )
        db.session.flush()
        for index, raw in enumerate(
            ("2026-01-01", "2026-01-01 00:00:00.5", "2026-01-01 00:00:00.9")
        ):
            db.session.execute(
                text("UPDATE processing_job SET completed_at = :raw WHERE id = :id"),
                {"raw": raw, "id": f"time-job-{index}"},
            )
        db.session.commit()

        monkeypatch.setenv(RUST_JOBS_ENABLED_ENV, "0")
        python_items = app.test_client().get("/api/jobs/failed").get_json()["items"]
        assert [item["job_id"] for item in python_items] == [
            "time-job-2",
            "time-job-1",
            "time-job-0",
        ]
        assert [item["failed_at"] for item in python_items] == [
            "2026-01-01T00:00:00.900000",
            "2026-01-01T00:00:00.500000",
            "2026-01-01T00:00:00",
        ]
        rust_bin = os.environ.get(RUST_TOOLS_BIN_ENV)
        if rust_bin and Path(rust_bin).is_file():
            monkeypatch.setenv(RUST_JOBS_ENABLED_ENV, "1")
            rust_items = try_list_failed_jobs(db_path=db_path, limit=50, offset=0)
            assert rust_items is not None
            assert [item["job_id"] for item in rust_items["items"]] == [
                "time-job-2",
                "time-job-1",
                "time-job-0",
            ]


def test_dismiss_only_sets_dismissed_at_and_leaves_everything_else_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dismiss MUST only set processing_job.dismissed_at.

    Job status stays 'failed', every other column on the job row is identical,
    post whitelist & paths are untouched, run counters are untouched, no new
    job is enqueued, and no notification is sent.
    """
    app, _ = _create_app(tmp_path)
    monkeypatch.setenv(RUST_JOBS_ENABLED_ENV, "0")
    base = datetime(2026, 6, 1, 12, 0, 0)

    with app.app_context():
        run = JobsManagerRun(
            id="jobs-manager-singleton",
            status="pending",
            trigger="manual",
            total_jobs=1,
            failed_jobs=1,
            created_at=base,
            updated_at=base,
        )
        db.session.add(run)
        _, post = _seed_feed_and_post(
            post_guid="ep-dismiss-strict",
            post_title="Strict Dismiss Episode",
            whitelisted=True,
        )
        job = _seed_job(
            job_id="job-strict-1",
            post_guid=post.guid,
            status="failed",
            created_at=base,
            started_at=base + timedelta(seconds=10),
            completed_at=base + timedelta(seconds=45),
            current_step=3,
            step_name="Classifying ads",
            total_steps=4,
            progress_percentage=75.0,
            error_message="Provider 502 error",
            run_id=run.id,
        )
        db.session.commit()

        # Snapshot every column of ProcessingJob, Post, and JobsManagerRun before dismiss
        job_columns = [c.name for c in ProcessingJob.__table__.columns]
        before_job = {col: getattr(job, col) for col in job_columns}
        assert before_job["dismissed_at"] is None

        post_columns = [c.name for c in Post.__table__.columns]
        before_post = {col: getattr(post, col) for col in post_columns}

        run_columns = [c.name for c in JobsManagerRun.__table__.columns]
        before_run = {col: getattr(run, col) for col in run_columns}
        before_job_count = ProcessingJob.query.count()

        manager = object.__new__(JobsManager)
        start_mock = mock.Mock()
        manager.start_post_processing = start_mock  # type: ignore[method-assign]

        with (
            mock.patch("app.routes.jobs_routes.get_jobs_manager", return_value=manager),
            mock.patch(
                "app.jobs_manager.writer_client.action",
                side_effect=_fake_writer_action,
            ),
            mock.patch(
                "app.notifications.notification_service.notify_processing_failed"
            ) as notify_fail_mock,
            mock.patch(
                "app.notifications.notification_service.notify_processing_succeeded"
            ) as notify_ok_mock,
        ):
            client = app.test_client()
            resp = client.post("/api/jobs/job-strict-1/dismiss")

        assert resp.status_code == 200
        body = resp.get_json()
        assert body["status"] == "dismissed"
        assert body["job_id"] == "job-strict-1"
        assert body["already_dismissed"] is False

        # Reload fresh from DB and assert strict single-column diff
        db.session.expire_all()
        after_job_row = db.session.get(ProcessingJob, "job-strict-1")
        assert after_job_row is not None
        after_job = {col: getattr(after_job_row, col) for col in job_columns}
        assert after_job["dismissed_at"] is not None
        assert after_job["status"] == "failed"

        before_without_dismissed = {
            k: v for k, v in before_job.items() if k != "dismissed_at"
        }
        after_without_dismissed = {
            k: v for k, v in after_job.items() if k != "dismissed_at"
        }
        assert after_without_dismissed == before_without_dismissed

        after_post_row = db.session.get(Post, post.id)
        assert {
            col: getattr(after_post_row, col) for col in post_columns
        } == before_post

        after_run_row = db.session.get(JobsManagerRun, run.id)
        assert {col: getattr(after_run_row, col) for col in run_columns} == before_run

        assert ProcessingJob.query.count() == before_job_count
        start_mock.assert_not_called()
        notify_fail_mock.assert_not_called()
        notify_ok_mock.assert_not_called()

        # Queue is now empty, while job history still has the failed job unchanged
        assert count_failed_jobs_queue(db.session) == 0
        assert list_failed_jobs_queue(db.session)["items"] == []

        # Repeat dismiss is idempotent and does not overwrite dismissed_at
        original_dismissed_at = after_job_row.dismissed_at
        with (
            mock.patch("app.routes.jobs_routes.get_jobs_manager", return_value=manager),
            mock.patch(
                "app.jobs_manager.writer_client.action",
                side_effect=_fake_writer_action,
            ),
        ):
            repeat = client.post("/api/jobs/job-strict-1/dismiss")
        assert repeat.status_code == 200
        assert repeat.get_json()["already_dismissed"] is True
        db.session.expire_all()
        reloaded_strict = db.session.get(ProcessingJob, "job-strict-1")
        assert reloaded_strict is not None
        assert reloaded_strict.dismissed_at == original_dismissed_at


def test_dismiss_error_cases_and_bulk_dismiss_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = _create_app(tmp_path)
    monkeypatch.setenv(RUST_JOBS_ENABLED_ENV, "0")
    base = datetime(2026, 6, 1, 12, 0, 0)

    with app.app_context():
        feed, _ = _seed_feed_and_post(post_guid="ep-1", post_title="Ep 1")
        _seed_feed_and_post(feed=feed, post_guid="ep-2", post_title="Ep 2")
        _seed_feed_and_post(feed=feed, post_guid="ep-ok", post_title="Ep OK")
        _seed_feed_and_post(
            feed=feed,
            post_guid="ep-unticked",
            post_title="Ep Unticked",
            whitelisted=False,
        )

        _seed_job(
            job_id="job-1",
            post_guid="ep-1",
            status="failed",
            created_at=base,
            completed_at=base + timedelta(minutes=1),
            error_message="Err 1",
        )
        _seed_job(
            job_id="job-2",
            post_guid="ep-2",
            status="failed",
            created_at=base + timedelta(minutes=2),
            completed_at=base + timedelta(minutes=3),
            error_message="Err 2",
        )
        _seed_job(
            job_id="job-ok",
            post_guid="ep-ok",
            status="completed",
            created_at=base,
            completed_at=base + timedelta(minutes=1),
        )
        _seed_job(
            job_id="job-unticked",
            post_guid="ep-unticked",
            status="failed",
            created_at=base,
            completed_at=base + timedelta(minutes=1),
            error_message="Err unticked",
        )
        db.session.commit()

        manager = object.__new__(JobsManager)
        client = app.test_client()

        with (
            mock.patch("app.routes.jobs_routes.get_jobs_manager", return_value=manager),
            mock.patch(
                "app.jobs_manager.writer_client.action",
                side_effect=_fake_writer_action,
            ),
        ):
            not_found = client.post("/api/jobs/nonexistent/dismiss")
            assert not_found.status_code == 404
            assert not_found.get_json()["error_code"] == "NOT_FOUND"

            not_failed = client.post("/api/jobs/job-ok/dismiss")
            assert not_failed.status_code == 400
            assert not_failed.get_json()["error_code"] == "NOT_FAILED"

            # Bulk retry respects cutoff and per-call cap
            retried_guids: list[str] = []

            def fake_start(
                post_guid: str,
                priority: str = "interactive",
                *,
                requested_by_user_id: int | None = None,
                billing_user_id: int | None = None,
            ) -> dict[str, str]:
                del priority, requested_by_user_id, billing_user_id
                retried_guids.append(post_guid)
                return {"status": "started", "job_id": f"retry-{post_guid}"}

            manager.start_post_processing = fake_start  # type: ignore[method-assign]
            with mock.patch(
                "app.jobs_manager._scheduler_app_context",
                return_value=app.app_context(),
            ):
                for action in ("retry-all", "dismiss-all"):
                    for cutoff in (
                        {},
                        {"before_at": "2026-01-01"},
                        {"before_at": "bad"},
                        {"before_at": " "},
                    ):
                        invalid = client.post(f"/api/jobs/failed/{action}", json=cutoff)
                        assert invalid.status_code == 400
                        assert invalid.get_json()["error_code"] == "INVALID_CUTOFF"

                # Cap of 1 retries only the newest job and reports remaining_count=1
                capped_resp = client.post(
                    "/api/jobs/failed/retry-all",
                    json={"before_job_id": "job-2", "limit": 1},
                )
                assert capped_resp.status_code == 200
                capped_data = capped_resp.get_json()
                assert capped_data["retried_count"] == 1
                assert capped_data["remaining_count"] == 2
                assert retried_guids == ["ep-2"]

                retried_guids.clear()

                def start_with_skip(post_guid: str, **kwargs: object) -> dict[str, str]:
                    del kwargs
                    retried_guids.append(post_guid)
                    if post_guid == "ep-2":
                        return {"status": "skipped", "message": "Already processed"}
                    return {"status": "started", "job_id": "retry-ep-1"}

                manager.start_post_processing = start_with_skip  # type: ignore[method-assign]
                skipped_resp = client.post(
                    "/api/jobs/failed/retry-all",
                    json={"before_job_id": "job-2", "limit": 1},
                )
                skipped_data = skipped_resp.get_json()
                assert skipped_resp.status_code == 200
                assert retried_guids == ["ep-2", "ep-1"]
                assert skipped_data["retried_count"] == 1
                assert skipped_data["could_not_start"] == [
                    {"post_guid": "ep-2", "reason": "Already processed"}
                ]
                assert skipped_data["remaining_count"] == 2
                manager.start_post_processing = fake_start  # type: ignore[method-assign]

                # Cutoff at job-1 excludes newer job-2 (which arrived after cutoff)
                retried_guids.clear()
                cutoff_retry = client.post(
                    "/api/jobs/failed/retry-all",
                    json={
                        "before_at": (base + timedelta(minutes=1)).isoformat(),
                        "before_job_id": " job-1 ",
                    },
                )
                assert cutoff_retry.status_code == 200
                assert cutoff_retry.get_json()["retried_count"] == 1
                assert cutoff_retry.get_json()["remaining_count"] == 1
                assert retried_guids == ["ep-1"]

            # Bulk dismiss with cutoff at job-1 dismisses ONLY job-1; newer job-2 stays in queue
            dismiss_cutoff_resp = client.post(
                "/api/jobs/failed/dismiss-all",
                json={
                    "before_at": (base + timedelta(minutes=1)).isoformat(),
                    "before_job_id": " job-1 ",
                },
            )
            assert dismiss_cutoff_resp.status_code == 200
            assert dismiss_cutoff_resp.get_json()["dismissed_count"] == 1

        db.session.expire_all()
        job1 = db.session.get(ProcessingJob, "job-1")
        job2 = db.session.get(ProcessingJob, "job-2")
        job_unticked = db.session.get(ProcessingJob, "job-unticked")
        assert job1 is not None and job1.dismissed_at is not None
        # Newer failure arriving after cutoff stayed in queue untouched
        assert job2 is not None and job2.dismissed_at is None
        # Non-whitelisted job was NOT touched
        assert job_unticked is not None and job_unticked.dismissed_at is None
        assert count_failed_jobs_queue(db.session) == 1

        # Dismiss remaining job-2 with its cutoff clears the queue
        with (
            mock.patch("app.routes.jobs_routes.get_jobs_manager", return_value=manager),
            mock.patch(
                "app.jobs_manager.writer_client.action",
                side_effect=_fake_writer_action,
            ),
        ):
            dismiss_rest = client.post(
                "/api/jobs/failed/dismiss-all",
                json={
                    "before_at": (base + timedelta(minutes=3)).isoformat(),
                    "before_job_id": "job-2",
                },
            )
            assert dismiss_rest.status_code == 200
            assert dismiss_rest.get_json()["dismissed_count"] == 1
        db.session.expire_all()
        assert count_failed_jobs_queue(db.session) == 0


def test_retry_all_stops_after_twice_limit_when_every_start_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = _create_app(tmp_path)
    monkeypatch.setenv(RUST_JOBS_ENABLED_ENV, "0")
    base = datetime(2026, 6, 1, 12, 0, 0)
    with app.app_context():
        feed, _ = _seed_feed_and_post(post_guid="ep-0")
        _seed_job(
            job_id="job-0",
            post_guid="ep-0",
            status="failed",
            created_at=base,
            completed_at=base,
        )
        for index in range(1, 45):
            post_guid = f"ep-{index}"
            _seed_feed_and_post(feed=feed, post_guid=post_guid)
            _seed_job(
                job_id=f"job-{index}",
                post_guid=post_guid,
                status="failed",
                created_at=base + timedelta(seconds=index),
                completed_at=base + timedelta(seconds=index),
            )
        db.session.commit()

        attempted: list[str] = []

        def fail_start(post_guid: str, **_kwargs: object) -> dict[str, str]:
            attempted.append(post_guid)
            raise RuntimeError("worker unavailable")

        manager = object.__new__(JobsManager)
        manager.start_post_processing = fail_start  # type: ignore[method-assign]
        with mock.patch(
            "app.jobs_manager._scheduler_app_context",
            return_value=app.app_context(),
        ):
            result = manager.retry_all_failed_jobs(limit=12)

        assert len(attempted) == 24
        assert len(set(attempted)) == 24
        assert result["retried_count"] == 0
        assert result["failed_count"] == 24
        assert result["could_not_start_count"] == 24
        assert len(result["could_not_start"]) == 20
        assert [item["post_guid"] for item in result["could_not_start"]] == attempted[
            :20
        ]
        assert result["remaining_count"] == 45


def test_failed_queue_endpoints_require_admin_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = _create_app(tmp_path, require_auth=True)
    monkeypatch.setenv(RUST_JOBS_ENABLED_ENV, "0")

    with app.app_context():
        admin_user = User(username="admin", role="admin")
        admin_user.set_password("secret")
        regular_user = User(username="listener", role="user")
        regular_user.set_password("secret")
        db.session.add_all([admin_user, regular_user])
        _seed_feed_and_post(post_guid="ep-auth", post_title="Auth Ep")
        _seed_job(
            job_id="job-auth",
            post_guid="ep-auth",
            status="failed",
            created_at=datetime(2026, 6, 1, 12, 0, 0),
            completed_at=datetime(2026, 6, 1, 12, 1, 0),
            error_message="Boom",
        )
        db.session.commit()
        admin_id = admin_user.id
        regular_id = regular_user.id

    endpoints = [
        ("GET", "/api/jobs/failed"),
        ("GET", "/api/jobs/failed/count"),
        ("POST", "/api/jobs/job-auth/dismiss"),
        ("POST", "/api/jobs/job-auth/retry"),
        ("POST", "/api/jobs/failed/dismiss-all"),
        ("POST", "/api/jobs/failed/retry-all"),
    ]

    # 1. Unauthenticated -> 401
    anon_client = app.test_client()
    for method, path in endpoints:
        resp = anon_client.open(path, method=method)
        assert resp.status_code == 401, f"Expected 401 for {method} {path}"

    # 2. Non-admin -> 403
    user_client = app.test_client()
    with user_client.session_transaction() as sess:
        sess[SESSION_USER_KEY] = regular_id
    for method, path in endpoints:
        resp = user_client.open(path, method=method)
        assert resp.status_code == 403, f"Expected 403 for {method} {path}"

    # 3. Admin -> 200
    admin_client = app.test_client()
    with admin_client.session_transaction() as sess:
        sess[SESSION_USER_KEY] = admin_id

    manager = object.__new__(JobsManager)
    manager.start_post_processing = mock.Mock(  # type: ignore[method-assign]
        return_value={"status": "started", "job_id": "new-job"}
    )
    with (
        mock.patch("app.routes.jobs_routes.get_jobs_manager", return_value=manager),
        mock.patch(
            "app.jobs_manager.writer_client.action",
            side_effect=_fake_writer_action,
        ),
        mock.patch(
            "app.jobs_manager._scheduler_app_context",
            return_value=app.app_context(),
        ),
    ):
        assert admin_client.get("/api/jobs/failed").status_code == 200
        assert admin_client.get("/api/jobs/failed/count").status_code == 200
        assert (
            admin_client.post(
                "/api/jobs/failed/retry-all", json={"before_job_id": "job-auth"}
            ).status_code
            == 200
        )
        assert admin_client.post("/api/jobs/job-auth/dismiss").status_code == 200
        assert (
            admin_client.post(
                "/api/jobs/failed/dismiss-all", json={"before_job_id": "job-auth"}
            ).status_code
            == 200
        )


def _manager_with_recorded_jobs(monkeypatch: pytest.MonkeyPatch) -> JobsManager:
    """A manager whose new jobs and status changes are written to the test DB."""

    def create_job(post_guid: str, job_id: str, *_args: object, **_kw: object):
        job = _seed_job(
            job_id=job_id,
            post_guid=post_guid,
            status="pending",
            created_at=datetime(2026, 7, 1, 12, 0, 0),
        )
        db.session.commit()
        return job

    def update_job_status(job: ProcessingJob, status: str, *_args: object) -> None:
        job.status = status
        db.session.commit()

    manager = object.__new__(JobsManager)
    manager._status_manager = mock.MagicMock()
    manager._status_manager.generate_job_id.return_value = "job-new"
    manager._status_manager.create_job.side_effect = create_job
    manager._status_manager.update_job_status.side_effect = update_job_status
    monkeypatch.setattr(manager, "_set_run_id", mock.Mock())
    monkeypatch.setattr(manager, "_wake_worker", mock.Mock())
    return manager


@pytest.mark.parametrize("bulk", [True, False])
def test_retry_starts_ticked_post_when_feeds_share_a_guid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bulk: bool
) -> None:
    app, _ = _create_app(tmp_path)
    monkeypatch.setenv(RUST_JOBS_ENABLED_ENV, "0")
    with app.app_context():
        _seed_feed_and_post(post_guid="shared", whitelisted=False)
        _seed_feed_and_post(
            post_guid="shared", rss_url="https://example.invalid/other.xml"
        )
        _seed_job(
            job_id="job-failed",
            post_guid="shared",
            status="failed",
            created_at=datetime(2026, 6, 1, 12, 0, 0),
        )
        db.session.commit()

        manager = _manager_with_recorded_jobs(monkeypatch)
        with (
            mock.patch("app.routes.jobs_routes.get_jobs_manager", return_value=manager),
            mock.patch(
                "app.jobs_manager.writer_client.action",
                return_value=WriteResult("cmd", True, data={"run_id": None}),
            ),
            mock.patch(
                "app.jobs_manager._scheduler_app_context", side_effect=app.app_context
            ),
        ):
            path = "failed/retry-all" if bulk else "job-failed/retry"
            body = {"before_job_id": "job-failed"} if bulk else {}
            response = app.test_client().post(f"/api/jobs/{path}", json=body)

        assert response.status_code == 200
        data = response.get_json()
        assert (data["job_ids"] if bulk else [data["job_id"]]) == ["job-new"]
        db.session.expire_all()
        new_job = db.session.get(ProcessingJob, "job-new")
        assert new_job is not None and new_job.status == "pending"


def test_single_retry_of_processed_episode_clears_the_row_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = _create_app(tmp_path)
    monkeypatch.setenv(RUST_JOBS_ENABLED_ENV, "0")
    processed = tmp_path / "processed.mp3"
    processed.write_bytes(b"audio")
    with app.app_context():
        _, post = _seed_feed_and_post(post_guid="done")
        post.processed_audio_path = str(processed)
        _seed_job(
            job_id="job-failed",
            post_guid="done",
            status="failed",
            created_at=datetime(2026, 6, 1, 12, 0, 0),
        )
        db.session.commit()
        assert count_failed_jobs_queue(db.session) == 1

        manager = _manager_with_recorded_jobs(monkeypatch)
        client = app.test_client()
        with (
            mock.patch("app.routes.jobs_routes.get_jobs_manager", return_value=manager),
            mock.patch(
                "app.jobs_manager.writer_client.action",
                return_value=WriteResult("cmd", True, data={"run_id": None}),
            ),
            mock.patch(
                "app.jobs_manager._scheduler_app_context", side_effect=app.app_context
            ),
        ):
            response = client.post("/api/jobs/job-failed/retry")
            missing = client.post("/api/jobs/nope/retry")
            not_failed = client.post("/api/jobs/job-new/retry")

        assert response.status_code == 200
        assert response.get_json()["status"] == "skipped"
        assert response.get_json()["message"] == "Post already processed"
        assert missing.status_code == 404
        assert not_failed.get_json()["error_code"] == "NOT_FAILED"
        db.session.expire_all()
        assert count_failed_jobs_queue(db.session) == 0
