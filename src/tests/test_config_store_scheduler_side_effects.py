from __future__ import annotations

from app import config_store


def test_apply_app_scheduler_side_effects_reconciles_both_jobs(monkeypatch) -> None:
    refresh_calls: list[tuple[int | None, int | None]] = []
    cleanup_calls: list[tuple[int | None, int | None]] = []
    monkeypatch.setattr(
        config_store,
        "_maybe_reschedule_refresh_job",
        lambda old, new: refresh_calls.append((old, new)),
    )
    monkeypatch.setattr(
        config_store,
        "_maybe_disable_cleanup_job",
        lambda old, new: cleanup_calls.append((old, new)),
    )

    config_store.apply_app_scheduler_side_effects(
        {
            "background_update_interval_minute": 30,
            "post_cleanup_retention_days": 5,
        },
        {
            "background_update_interval_minute": 10,
            "post_cleanup_retention_days": 0,
        },
    )

    assert refresh_calls == [(30, 10)]
    assert cleanup_calls == [(5, 0)]


def test_apply_app_scheduler_side_effects_respects_env_original_retention(
    monkeypatch,
) -> None:
    """When ORIGINAL_AUDIO_RETENTION_DAYS > 0 in env, disabling post cleanup
    in the DB must NOT unschedule the cleanup job (and must schedule it if missing)."""
    from app import background

    monkeypatch.setenv("ORIGINAL_AUDIO_RETENTION_DAYS", "7")

    scheduled_calls: list[tuple[int | None, int | None]] = []
    disable_calls: list[tuple[int | None, int | None]] = []
    removed_jobs: list[str] = []

    monkeypatch.setattr(config_store.scheduler, "get_job", lambda _job_id: None)
    monkeypatch.setattr(
        config_store.scheduler,
        "remove_job",
        removed_jobs.append,
    )
    monkeypatch.setattr(
        background,
        "schedule_cleanup_job",
        lambda post_days, *, original_audio_retention_days=None: scheduled_calls.append(
            (post_days, original_audio_retention_days)
        ),
    )
    monkeypatch.setattr(
        config_store,
        "_maybe_disable_cleanup_job",
        lambda old, new: disable_calls.append((old, new)),
    )

    config_store.apply_app_scheduler_side_effects(
        {
            "post_cleanup_retention_days": 5,
            "original_audio_retention_days": 0,
        },
        {
            "post_cleanup_retention_days": 0,
            "original_audio_retention_days": 0,
        },
    )

    assert scheduled_calls == [(0, 7)]
    assert disable_calls == []
    assert removed_jobs == []


def test_update_combined_reconciles_cleanup_with_env_original_retention(
    app, monkeypatch
) -> None:
    """Writer update_combined must also reconcile cleanup from the effective
    (env-overlaid) original_audio_retention_days rather than raw DB 0."""
    from app import background
    from app.extensions import db
    from app.models import (
        AppSettings,
        LLMSettings,
        NotificationSettings,
        OutputSettings,
        ProcessingSettings,
        WhisperSettings,
    )

    monkeypatch.setenv("ORIGINAL_AUDIO_RETENTION_DAYS", "5")
    scheduled_calls: list[tuple[int | None, int | None]] = []
    removed_jobs: list[str] = []

    monkeypatch.setattr(config_store.scheduler, "get_job", lambda _job_id: None)
    monkeypatch.setattr(
        config_store.scheduler,
        "remove_job",
        removed_jobs.append,
    )
    monkeypatch.setattr(
        background,
        "schedule_cleanup_job",
        lambda post_days, *, original_audio_retention_days=None: scheduled_calls.append(
            (post_days, original_audio_retention_days)
        ),
    )

    with app.app_context():
        db.session.add_all(
            [
                LLMSettings(id=1),
                WhisperSettings(id=1),
                ProcessingSettings(id=1),
                OutputSettings(id=1),
                AppSettings(
                    id=1,
                    post_cleanup_retention_days=5,
                    original_audio_retention_days=0,
                ),
                NotificationSettings(id=1),
            ]
        )
        db.session.commit()

        config_store.update_combined({"app": {"post_cleanup_retention_days": 0}})

    assert scheduled_calls == [(0, 5)]
    assert removed_jobs == []
