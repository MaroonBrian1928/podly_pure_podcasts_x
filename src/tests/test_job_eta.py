from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.extensions import db
from app.job_eta import (
    DEFAULT_STAGE_SECONDS,
    MIN_RUNNING_REMAINING_SECONDS,
    CompletedJobSample,
    JobEstimateInput,
    build_stage_rates,
    compute_active_job_estimates,
    compute_queue_eta_summary,
    enrich_jobs_with_estimates,
    estimate_queue,
    estimate_single_job,
    extract_stage_durations,
)
from app.models import Feed, Post, ProcessingJob

T0 = datetime(2026, 6, 1, 12, 0, 0)


def _history(offsets: list[tuple[int, str, float]]) -> list[dict[str, object]]:
    return [
        {
            "step": step,
            "step_name": name,
            "started_at": (T0 + timedelta(seconds=sec)).isoformat(),
        }
        for step, name, sec in offsets
    ]


def test_extract_stage_durations_excludes_queue_and_completion_marker() -> None:
    history = _history(
        [
            (0, "Queued", 0),
            (1, "Downloading episode", 30),
            (2, "Transcribing audio", 45),
            (3, "Identifying ads", 165),
            (4, "Processing audio", 225),
            (5, "Processing complete", 255),
        ]
    )
    durations = extract_stage_durations(history, T0 + timedelta(seconds=255))
    assert durations == {1: 15.0, 2: 120.0, 3: 60.0, 4: 30.0}


def test_build_stage_rates_uses_median_and_respects_window() -> None:
    # Three 60-minute episodes with rates (sec/min):
    # stage 1: 0.5, 1.0, 10.0 -> median 1.0
    # stage 2: 1.0, 2.0, 20.0 -> median 2.0
    samples = [
        CompletedJobSample(
            stage_history=_history(
                [
                    (0, "Queued", 0),
                    (1, "Downloading episode", 0),
                    (2, "Transcribing audio", 30),
                ]
            ),
            completed_at=T0 + timedelta(seconds=90),
            duration_seconds=3600.0,  # 60 min -> s1=0.5/min, s2=1.0/min
        ),
        CompletedJobSample(
            stage_history=_history(
                [
                    (0, "Queued", 0),
                    (1, "Downloading episode", 0),
                    (2, "Transcribing audio", 60),
                ]
            ),
            completed_at=T0 + timedelta(seconds=180),
            duration_seconds=3600.0,  # 60 min -> s1=1.0/min, s2=2.0/min
        ),
        CompletedJobSample(
            stage_history=_history(
                [
                    (0, "Queued", 0),
                    (1, "Downloading episode", 0),
                    (2, "Transcribing audio", 600),
                ]
            ),
            completed_at=T0 + timedelta(seconds=1800),
            duration_seconds=3600.0,  # outlier -> s1=10.0/min, s2=20.0/min
        ),
        # Missing duration must be skipped
        CompletedJobSample(
            stage_history=_history([(1, "Downloading episode", 0)]),
            completed_at=T0 + timedelta(seconds=999),
            duration_seconds=None,
        ),
    ]
    rates = build_stage_rates(samples, max_samples_per_stage=50)
    assert rates[1] == pytest.approx(1.0)
    assert rates[2] == pytest.approx(2.0)

    # Window of 2 keeps only the first (newest) two samples -> median(0.5, 1.0) = 0.75
    windowed = build_stage_rates(samples, max_samples_per_stage=2)
    assert windowed[1] == pytest.approx(0.75)
    assert windowed[2] == pytest.approx(1.5)


def test_estimate_single_job_from_history() -> None:
    rates = {1: 0.5, 2: 2.0, 3: 1.0, 4: 0.5}  # total = 4.0 sec/min
    job = JobEstimateInput(
        job_id="pending-1",
        status="pending",
        current_step=0,
        total_steps=4,
        duration_seconds=1800.0,  # 30 min -> 120s total
        created_at=T0,
    )
    total, remaining, basis = estimate_single_job(job, rates, now=T0)
    assert basis == "history"
    assert total == pytest.approx(120.0)
    assert remaining == pytest.approx(120.0)


def test_estimate_single_job_no_history_falls_back() -> None:
    job = JobEstimateInput(
        job_id="pending-no-history",
        status="pending",
        current_step=0,
        total_steps=4,
        duration_seconds=1800.0,
        created_at=T0,
    )
    expected_total = sum(DEFAULT_STAGE_SECONDS[s] for s in (1, 2, 3, 4))
    total, remaining, basis = estimate_single_job(job, {}, now=T0)
    assert basis == "fallback"
    assert total == pytest.approx(expected_total)
    assert remaining == pytest.approx(expected_total)


def test_estimate_single_job_missing_duration_falls_back_even_with_history() -> None:
    rates = {1: 0.5, 2: 2.0, 3: 1.0, 4: 0.5}
    job = JobEstimateInput(
        job_id="pending-no-duration",
        status="pending",
        current_step=0,
        total_steps=4,
        duration_seconds=None,
        created_at=T0,
    )
    expected_total = sum(DEFAULT_STAGE_SECONDS[s] for s in (1, 2, 3, 4))
    total, remaining, basis = estimate_single_job(job, rates, now=T0)
    assert basis == "fallback"
    assert total == pytest.approx(expected_total)
    assert remaining == pytest.approx(expected_total)


def test_running_job_remaining_subtracts_current_stage_elapsed() -> None:
    rates = {1: 0.5, 2: 2.0, 3: 1.0, 4: 0.5}  # 30 min -> s1=15, s2=60, s3=30, s4=15
    job = JobEstimateInput(
        job_id="running-mid",
        status="running",
        current_step=2,
        total_steps=4,
        duration_seconds=1800.0,
        started_at=T0,
        stage_history=_history(
            [
                (0, "Queued", -10),
                (1, "Downloading episode", 0),
                (2, "Transcribing audio", 15),
            ]
        ),
    )
    # 20s elapsed in stage 2 -> 40s left in stage 2 + 30s (s3) + 15s (s4) = 85s
    total, remaining, basis = estimate_single_job(
        job, rates, now=T0 + timedelta(seconds=35)
    )
    assert basis == "history"
    assert total == pytest.approx(120.0)
    assert remaining == pytest.approx(85.0)


def test_running_stage_overrun_floors_at_small_positive_and_preserves_future_stages() -> (
    None
):
    rates = {1: 0.5, 2: 2.0, 3: 1.0, 4: 0.5}  # 30 min -> s1=15, s2=60, s3=30, s4=15
    # Stage 2 overrun by 500s: stage 2 floors at MIN_RUNNING_REMAINING_SECONDS,
    # stages 3+4 (45s) remain intact.
    mid_overrun = JobEstimateInput(
        job_id="running-mid-overrun",
        status="running",
        current_step=2,
        total_steps=4,
        duration_seconds=1800.0,
        started_at=T0,
        stage_history=_history(
            [
                (1, "Downloading episode", 0),
                (2, "Transcribing audio", 15),
            ]
        ),
    )
    _total, remaining_mid, _basis = estimate_single_job(
        mid_overrun, rates, now=T0 + timedelta(seconds=600)
    )
    assert remaining_mid == pytest.approx(MIN_RUNNING_REMAINING_SECONDS + 30.0 + 15.0)
    assert remaining_mid > 0

    # Final stage overrun: floors at MIN_RUNNING_REMAINING_SECONDS, never negative.
    final_overrun = JobEstimateInput(
        job_id="running-final-overrun",
        status="running",
        current_step=4,
        total_steps=4,
        duration_seconds=1800.0,
        started_at=T0,
        stage_history=_history([(4, "Processing audio", 100)]),
    )
    _total, remaining_final, _basis = estimate_single_job(
        final_overrun, rates, now=T0 + timedelta(seconds=900)
    )
    assert remaining_final == pytest.approx(MIN_RUNNING_REMAINING_SECONDS)
    assert remaining_final > 0


def test_queue_ordering_respects_priority_fifo_and_worker_count() -> None:
    # 1.0 sec/min across 4 stages -> 60-min episode = 60s total
    rates = {1: 0.25, 2: 0.25, 3: 0.25, 4: 0.25}
    jobs = [
        JobEstimateInput(
            job_id="running-1",
            status="running",
            current_step=3,
            total_steps=4,
            duration_seconds=3600.0,  # each stage 15s; s3 elapsed 5s -> 10 + 15 = 25s
            created_at=T0 - timedelta(minutes=10),
            started_at=T0 - timedelta(seconds=40),
            stage_history=_history([(3, "Identifying ads", -5)]),
        ),
        JobEstimateInput(
            job_id="pending-late-low",
            status="pending",
            duration_seconds=3600.0,  # 60s
            created_at=T0 - timedelta(minutes=1),
            priority=0,
        ),
        JobEstimateInput(
            job_id="pending-early-low",
            status="pending",
            duration_seconds=3600.0,  # 60s
            created_at=T0 - timedelta(minutes=5),
            priority=0,
        ),
        JobEstimateInput(
            job_id="pending-high",
            status="pending",
            duration_seconds=1800.0,  # 30s
            created_at=T0,
            priority=10,
        ),
    ]

    # Single worker: running-1 (25s) -> pending-high (25+30=55s) ->
    # pending-early-low (55+60=115s) -> pending-late-low (115+60=175s).
    estimates, summary = estimate_queue(jobs, rates, now=T0, worker_count=1)
    assert estimates["running-1"].eta_at == "2026-06-01T12:00:25Z"
    assert estimates["pending-high"].eta_at == "2026-06-01T12:00:55Z"
    assert estimates["pending-early-low"].eta_at == "2026-06-01T12:01:55Z"
    assert estimates["pending-late-low"].eta_at == "2026-06-01T12:02:55Z"
    assert summary.total_remaining_seconds == pytest.approx(175.0)
    assert summary.eta_at == "2026-06-01T12:02:55Z"
    assert summary.estimate_basis == "history"
    assert summary.active_jobs == 4

    # Two workers: slot 0 is free at t=0, slot 1 is busy with running-1 until t=25.
    # pending-high takes slot 0 -> finishes at 0+30=30s
    # pending-early-low takes slot 1 at t=25 -> finishes at 25+60=85s
    # pending-late-low takes slot 0 at t=30 -> finishes at 30+60=90s
    estimates_2w, summary_2w = estimate_queue(jobs, rates, now=T0, worker_count=2)
    assert estimates_2w["running-1"].eta_at == "2026-06-01T12:00:25Z"
    assert estimates_2w["pending-high"].eta_at == "2026-06-01T12:00:30Z"
    assert estimates_2w["pending-early-low"].eta_at == "2026-06-01T12:01:25Z"
    assert estimates_2w["pending-late-low"].eta_at == "2026-06-01T12:01:30Z"
    assert summary_2w.total_remaining_seconds == pytest.approx(90.0)
    assert summary_2w.eta_at == "2026-06-01T12:01:30Z"


def test_db_backed_estimates_use_full_queue_even_when_list_is_sliced(app) -> None:
    with app.app_context():
        feed = Feed(title="ETA Feed", rss_url="https://example.com/eta.xml")
        db.session.add(feed)
        db.session.commit()

        # Seed a completed job with original_duration_seconds = 3600 (60 min)
        # Stage durations: s1=60, s2=120, s3=60, s4=60 -> total 5.0 sec/min
        done_post = Post(
            feed_id=feed.id,
            guid="done-guid",
            title="Done",
            download_url="https://example.com/done.mp3",
            duration=3000,  # post-cut duration; original_duration_seconds must win
            original_duration_seconds=3600.0,
            whitelisted=True,
        )
        p1 = Post(
            feed_id=feed.id,
            guid="p1-guid",
            title="Pending 1",
            download_url="https://example.com/p1.mp3",
            duration=600,  # 10 min -> 50s
            whitelisted=True,
        )
        p2 = Post(
            feed_id=feed.id,
            guid="p2-guid",
            title="Pending 2",
            download_url="https://example.com/p2.mp3",
            duration=1200,  # 20 min -> 100s
            whitelisted=True,
        )
        db.session.add_all([done_post, p1, p2])
        db.session.commit()

        done_job = ProcessingJob(
            id="job-done",
            post_guid="done-guid",
            status="completed",
            current_step=4,
            total_steps=4,
            created_at=T0 - timedelta(hours=1),
            started_at=T0 - timedelta(hours=1),
            completed_at=T0 - timedelta(hours=1) + timedelta(seconds=300),
            stage_history=[
                {
                    "step": 0,
                    "step_name": "Queued",
                    "started_at": (T0 - timedelta(hours=1, seconds=10)).isoformat(),
                },
                {
                    "step": 1,
                    "step_name": "Downloading episode",
                    "started_at": (T0 - timedelta(hours=1)).isoformat(),
                },
                {
                    "step": 2,
                    "step_name": "Transcribing audio",
                    "started_at": (
                        T0 - timedelta(hours=1) + timedelta(seconds=60)
                    ).isoformat(),
                },
                {
                    "step": 3,
                    "step_name": "Identifying ads",
                    "started_at": (
                        T0 - timedelta(hours=1) + timedelta(seconds=180)
                    ).isoformat(),
                },
                {
                    "step": 4,
                    "step_name": "Processing audio",
                    "started_at": (
                        T0 - timedelta(hours=1) + timedelta(seconds=240)
                    ).isoformat(),
                },
            ],
        )
        pending_1 = ProcessingJob(
            id="job-p1",
            post_guid="p1-guid",
            status="pending",
            current_step=0,
            total_steps=4,
            created_at=T0 - timedelta(minutes=2),
        )
        pending_2 = ProcessingJob(
            id="job-p2",
            post_guid="p2-guid",
            status="pending",
            current_step=0,
            total_steps=4,
            created_at=T0 - timedelta(minutes=1),
        )
        db.session.add_all([done_job, pending_1, pending_2])
        db.session.commit()

        estimates, summary = compute_active_job_estimates(db.session, now=T0)
        assert estimates["job-p1"].estimated_total_seconds == pytest.approx(50.0)
        assert estimates["job-p1"].eta_at == "2026-06-01T12:00:50Z"
        assert estimates["job-p2"].estimated_total_seconds == pytest.approx(100.0)
        assert estimates["job-p2"].eta_at == "2026-06-01T12:02:30Z"
        assert summary.total_remaining_seconds == pytest.approx(150.0)
        assert summary.active_jobs == 2

        # Enriching a sliced list containing only the newer pending job (job-p2)
        # and the completed job still accounts for job-p1 ahead of job-p2!
        enriched = enrich_jobs_with_estimates(
            [
                {"job_id": "job-p2", "status": "pending"},
                {"job_id": "job-done", "status": "completed"},
            ],
            db.session,
            now=T0,
        )
        assert enriched[0]["eta_at"] == "2026-06-01T12:02:30Z"
        assert enriched[0]["estimate_basis"] == "history"
        assert enriched[1]["estimated_total_seconds"] is None
        assert enriched[1]["eta_at"] is None

        summary_dict = compute_queue_eta_summary(db.session, now=T0)
        assert summary_dict == {
            "total_remaining_seconds": 150.0,
            "eta_at": "2026-06-01T12:02:30Z",
            "estimate_basis": "history",
            "active_jobs": 2,
        }
