from __future__ import annotations

import pytest

from app import config_store


def test_apply_app_scheduler_side_effects_reconciles_both_jobs(monkeypatch) -> None:
    refresh_calls: list[tuple[int | None, int | None]] = []
    cleanup_calls: list[str] = []
    monkeypatch.setattr(
        config_store,
        "_maybe_reschedule_refresh_job",
        lambda old, new: refresh_calls.append((old, new)),
    )
    monkeypatch.setattr(
        config_store, "_ensure_cleanup_job", lambda: cleanup_calls.append("ensured")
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
    assert cleanup_calls == ["ensured"]


@pytest.mark.parametrize("env_original_retention", [None, "7"])
@pytest.mark.parametrize("already_scheduled", [True, False])
def test_disabling_retention_keeps_cleanup_job_scheduled(
    monkeypatch, env_original_retention, already_scheduled
) -> None:
    """Originals kept under the old setting still need the daily cleanup."""
    from app import background

    if env_original_retention is None:
        monkeypatch.delenv("ORIGINAL_AUDIO_RETENTION_DAYS", raising=False)
    else:
        monkeypatch.setenv("ORIGINAL_AUDIO_RETENTION_DAYS", env_original_retention)
    scheduled_calls: list[str] = []
    removed_jobs: list[str] = []
    monkeypatch.setattr(
        config_store.scheduler,
        "get_job",
        lambda job_id: object() if already_scheduled else None,
    )
    monkeypatch.setattr(config_store.scheduler, "remove_job", removed_jobs.append)
    monkeypatch.setattr(
        background, "schedule_cleanup_job", lambda: scheduled_calls.append("scheduled")
    )

    config_store.apply_app_scheduler_side_effects(
        {"post_cleanup_retention_days": 5, "original_audio_retention_days": 7},
        {"post_cleanup_retention_days": 0, "original_audio_retention_days": 0},
    )

    assert scheduled_calls == ([] if already_scheduled else ["scheduled"])
    assert removed_jobs == []


@pytest.mark.parametrize("env_original_retention", ["0", "5"])
def test_update_combined_keeps_cleanup_job_when_retention_is_disabled(
    app, monkeypatch, env_original_retention
) -> None:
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

    monkeypatch.setenv("ORIGINAL_AUDIO_RETENTION_DAYS", env_original_retention)
    scheduled_calls: list[str] = []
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
        lambda: scheduled_calls.append("scheduled"),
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
                    original_audio_retention_days=7,
                ),
                NotificationSettings(id=1),
            ]
        )
        db.session.commit()

        config_store.update_combined(
            {
                "app": {
                    "post_cleanup_retention_days": 0,
                    "original_audio_retention_days": 0,
                }
            }
        )

    assert scheduled_calls == ["scheduled"]
    assert removed_jobs == []
