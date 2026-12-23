from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import app.jobs_manager as jobs_manager_module
from app.extensions import db
from app.job_eta import clear_stage_rate_cache
from app.jobs_manager import JobsManager
from app.models import Feed, Post, ProcessingJob
from app.routes.jobs_routes import jobs_bp


def test_cancel_queued_jobs_returns_manager_result(app):
    app.testing = True
    app.register_blueprint(jobs_bp)
    client = app.test_client()

    expected = {
        "status": "success",
        "cancelled_job_ids": ["job-1", "job-2"],
        "message": "Cancelled 2 queued jobs",
    }

    with (
        mock.patch("app.routes.jobs_routes.get_jobs_manager") as mock_get_manager,
        mock.patch("app.routes.jobs_routes.db.session.expire_all") as mock_expire_all,
    ):
        mock_get_manager.return_value = SimpleNamespace(
            cancel_queued_jobs=mock.Mock(return_value=expected)
        )

        response = client.post("/api/jobs/cancel-queued")

    assert response.status_code == 200
    assert response.get_json() == expected
    mock_get_manager.return_value.cancel_queued_jobs.assert_called_once_with()
    mock_expire_all.assert_called_once_with()


def test_active_jobs_uses_rust_when_available(app):
    clear_stage_rate_cache()
    app.testing = True
    app.register_blueprint(jobs_bp)

    with app.app_context():
        db.session.add(
            ProcessingJob(
                id="job-1",
                post_guid="guid-1",
                status="running",
                current_step=1,
                total_steps=4,
            )
        )
        db.session.commit()

    rust_jobs = [
        {
            "job_id": "job-1",
            "status": "running",
            "estimated_total_seconds": 195.0,
            "estimated_remaining_seconds": 195.0,
            "eta_at": "2026-06-01T12:03:15Z",
            "estimate_basis": "fallback",
            "is_overrun": False,
        }
    ]
    with (
        mock.patch(
            "app.routes.jobs_routes.try_list_active_jobs", return_value=rust_jobs
        ) as rust_mock,
        mock.patch("app.routes.jobs_routes.get_jobs_manager") as manager_mock,
        mock.patch(
            "app.routes.jobs_routes.enrich_jobs_with_estimates"
        ) as estimate_mock,
    ):
        response = app.test_client().get("/api/jobs/active?limit=7")

    assert response.status_code == 200
    payload = response.get_json()
    assert len(payload) == 1
    assert payload[0]["job_id"] == "job-1"
    assert payload[0]["status"] == "running"
    assert payload[0]["estimated_total_seconds"] == 195.0
    assert payload[0]["estimated_remaining_seconds"] == 195.0
    assert payload[0]["eta_at"] == "2026-06-01T12:03:15Z"
    assert payload[0]["estimate_basis"] == "fallback"
    assert payload[0]["is_overrun"] is False
    assert rust_mock.call_args.kwargs["limit"] == 7
    manager_mock.assert_not_called()
    estimate_mock.assert_not_called()


def test_all_jobs_uses_rust_when_available(app):
    app.testing = True
    app.register_blueprint(jobs_bp)

    rust_jobs = [
        {
            "job_id": "job-2",
            "status": "completed",
            "estimated_total_seconds": None,
            "estimated_remaining_seconds": None,
            "eta_at": None,
            "estimate_basis": None,
            "is_overrun": None,
        }
    ]
    with (
        mock.patch(
            "app.routes.jobs_routes.try_list_all_jobs", return_value=rust_jobs
        ) as rust_mock,
        mock.patch("app.routes.jobs_routes.get_jobs_manager") as manager_mock,
    ):
        response = app.test_client().get("/api/jobs/all?limit=9")

    assert response.status_code == 200
    assert response.get_json() == [
        {
            "job_id": "job-2",
            "status": "completed",
            "estimated_total_seconds": None,
            "estimated_remaining_seconds": None,
            "eta_at": None,
            "estimate_basis": None,
            "is_overrun": None,
        }
    ]
    assert rust_mock.call_args.kwargs["limit"] == 9
    manager_mock.assert_not_called()


def test_all_jobs_falls_back_when_rust_unavailable(app):
    app.testing = True
    app.register_blueprint(jobs_bp)

    python_jobs = [{"job_id": "job-2", "status": "completed"}]
    with (
        mock.patch("app.routes.jobs_routes.try_list_all_jobs", return_value=None),
        mock.patch("app.routes.jobs_routes.get_jobs_manager") as manager_mock,
    ):
        manager_mock.return_value = SimpleNamespace(
            list_all_jobs_detailed=mock.Mock(return_value=python_jobs)
        )

        response = app.test_client().get("/api/jobs/all?limit=bad")

    assert response.status_code == 200
    assert response.get_json() == [
        {
            "job_id": "job-2",
            "status": "completed",
            "estimated_total_seconds": None,
            "estimated_remaining_seconds": None,
            "eta_at": None,
            "estimate_basis": None,
            "is_overrun": None,
        }
    ]
    manager_mock.return_value.list_all_jobs_detailed.assert_called_once_with(limit=100)


def test_active_jobs_returns_history_based_estimates_and_queue_etas(app, monkeypatch):
    clear_stage_rate_cache()
    app.testing = True
    app.register_blueprint(jobs_bp)
    monkeypatch.setattr(jobs_manager_module, "_scheduler_app_context", app.app_context)

    base = datetime(2026, 6, 1, 10, 0, 0)
    with app.app_context():
        feed = Feed(
            title="F",
            rss_url="https://example.com/eta-route.xml",
            ad_detection_strategy="llm",
        )
        db.session.add(feed)
        db.session.commit()

        done_post = Post(
            feed_id=feed.id,
            guid="done-ep",
            title="Done Episode",
            download_url="https://example.com/done.mp3",
            duration=3000,
            original_duration_seconds=3600.0,
            whitelisted=True,
        )
        p1 = Post(
            feed_id=feed.id,
            guid="pending-first",
            title="First Pending",
            download_url="https://example.com/p1.mp3",
            duration=1800,
            whitelisted=True,
        )
        p2 = Post(
            feed_id=feed.id,
            guid="pending-second",
            title="Second Pending",
            download_url="https://example.com/p2.mp3",
            duration=1800,
            whitelisted=True,
        )
        db.session.add_all([done_post, p1, p2])
        db.session.commit()

        db.session.add_all(
            [
                ProcessingJob(
                    id="done-1",
                    post_guid="done-ep",
                    status="completed",
                    current_step=4,
                    total_steps=4,
                    created_at=base - timedelta(hours=1),
                    started_at=base - timedelta(hours=1),
                    completed_at=base - timedelta(hours=1) + timedelta(seconds=240),
                    stage_history=[
                        {
                            "step": 1,
                            "step_name": "Downloading episode",
                            "started_at": (base - timedelta(hours=1)).isoformat(),
                        },
                        {
                            "step": 2,
                            "step_name": "Transcribing audio",
                            "started_at": (
                                base - timedelta(hours=1) + timedelta(seconds=60)
                            ).isoformat(),
                        },
                        {
                            "step": 3,
                            "step_name": "Identifying ads",
                            "started_at": (
                                base - timedelta(hours=1) + timedelta(seconds=120)
                            ).isoformat(),
                        },
                        {
                            "step": 4,
                            "step_name": "Processing audio",
                            "started_at": (
                                base - timedelta(hours=1) + timedelta(seconds=180)
                            ).isoformat(),
                        },
                    ],
                ),
                ProcessingJob(
                    id="p-first",
                    post_guid="pending-first",
                    status="pending",
                    current_step=0,
                    total_steps=4,
                    created_at=base - timedelta(minutes=2),
                ),
                ProcessingJob(
                    id="p-second",
                    post_guid="pending-second",
                    status="pending",
                    current_step=0,
                    total_steps=4,
                    created_at=base - timedelta(minutes=1),
                ),
            ]
        )
        db.session.commit()

        manager = JobsManager.__new__(JobsManager)
        with (
            mock.patch(
                "app.routes.jobs_routes.try_list_active_jobs", return_value=None
            ),
            mock.patch("app.routes.jobs_routes.get_jobs_manager", return_value=manager),
        ):
            response = app.test_client().get("/api/jobs/active")

    assert response.status_code == 200
    by_id = {row["job_id"]: row for row in response.get_json()}
    assert set(by_id) == {"p-first", "p-second"}
    # 60-min completed episode took 240s across steps 1..4 (4s/min) -> 30-min LLM
    # episodes estimate 120s (steps 1..4 from history) + 15s (step 5 default) = 135s
    assert by_id["p-first"]["estimated_total_seconds"] == 135.0
    assert by_id["p-first"]["estimated_remaining_seconds"] == 135.0
    assert by_id["p-first"]["estimate_basis"] == "history"
    assert by_id["p-first"]["is_overrun"] is False
    assert by_id["p-second"]["estimated_total_seconds"] == 135.0
    assert by_id["p-second"]["estimate_basis"] == "history"
    assert by_id["p-second"]["eta_at"] > by_id["p-first"]["eta_at"]


def test_job_manager_status_uses_rust_without_running_estimator(app):
    app.testing = True
    app.register_blueprint(jobs_bp)

    with (
        mock.patch(
            "app.routes.jobs_routes.try_get_jobs_manager_status",
            return_value={"run": None},
        ),
        mock.patch("app.job_eta.load_stage_rates") as rates_mock,
    ):
        response = app.test_client().get("/api/job-manager/status")

    assert response.status_code == 200
    assert response.get_json() == {"run": None}
    rates_mock.assert_not_called()


def test_cancel_queued_jobs_returns_500_on_error(app):
    app.testing = True
    app.register_blueprint(jobs_bp)
    client = app.test_client()

    with (
        mock.patch("app.routes.jobs_routes.get_jobs_manager") as mock_get_manager,
        mock.patch("app.routes.jobs_routes.db.session.expire_all") as mock_expire_all,
    ):
        mock_get_manager.return_value = SimpleNamespace(
            cancel_queued_jobs=mock.Mock(side_effect=RuntimeError("boom"))
        )

        response = client.post("/api/jobs/cancel-queued")

    payload = response.get_json()
    assert response.status_code == 500
    assert payload["status"] == "error"
    assert payload["error_code"] == "CANCEL_QUEUED_FAILED"
    assert "boom" in payload["message"]
    mock_expire_all.assert_not_called()
