from unittest import mock

import pytest

from app import background


@pytest.mark.parametrize(
    ("register", "arguments", "job_id", "callback", "interval_key", "interval"),
    [
        (
            background.add_background_job,
            (10,),
            "refresh_all_feeds",
            background.scheduled_refresh_all_feeds,
            "minutes",
            10,
        ),
        (
            background.schedule_cleanup_job,
            (),
            "cleanup_processed_posts",
            background.scheduled_cleanup_processed_posts,
            "hours",
            24,
        ),
    ],
)
def test_recurring_jobs_run_overdue_work_once(
    register, arguments, job_id, callback, interval_key, interval
) -> None:
    """A busy shared executor must not discard refresh or daily cleanup work."""
    with mock.patch.object(background.scheduler, "add_job") as add_mock:
        register(*arguments)

    add_mock.assert_called_once()
    options = add_mock.call_args.kwargs
    assert options["id"] == job_id
    assert options["func"] is callback
    assert options["trigger"] == "interval"
    assert options[interval_key] == interval
    assert options["replace_existing"] is True
    assert options["misfire_grace_time"] is None
    assert options["coalesce"] is True
    assert options["max_instances"] == 1


@pytest.mark.parametrize("retention_days", [None, 0, -1])
def test_startup_schedules_cleanup_when_retention_is_off(
    monkeypatch, retention_days
) -> None:
    import app as app_module

    monkeypatch.setattr(
        app_module.config, "post_cleanup_retention_days", retention_days
    )
    monkeypatch.setattr(app_module.config, "original_audio_retention_days", 0)
    monkeypatch.setattr(app_module, "_clear_scheduler_jobstore", lambda: None)
    monkeypatch.setattr(app_module, "setup_scheduler", lambda _app: None)
    monkeypatch.setattr(app_module, "_start_request_burst_trim", lambda _app: None)
    with (
        mock.patch("app.jobs_manager.get_jobs_manager") as manager_mock,
        mock.patch.object(background.scheduler, "add_job") as add_mock,
        mock.patch.object(background.scheduler, "remove_job") as remove_mock,
    ):
        manager_mock.return_value.clear_active_jobs.return_value = {
            "status": "success",
            "message": "",
        }
        app_module._start_scheduler_and_jobs(mock.MagicMock())

    scheduled = [call.kwargs["id"] for call in add_mock.call_args_list]
    assert scheduled.count("cleanup_processed_posts") == 1
    assert mock.call("cleanup_processed_posts") not in remove_mock.call_args_list
