from __future__ import annotations

from datetime import datetime, timedelta
from unittest import mock

import pytest

from app import job_eta
from app.extensions import db
from app.job_eta import (
    DEFAULT_STAGE_SECONDS,
    MIN_RUNNING_REMAINING_SECONDS,
    JobInput,
    build_stage_rates,
    clear_stage_rate_cache,
    enrich_jobs_with_estimates,
    estimate_job,
    estimate_queue,
    extract_stage_durations,
    load_stage_rates,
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
    assert {k: v[0] for k, v in durations.items()} == {
        1: 15.0,
        2: 120.0,
        3: 60.0,
        4: 30.0,
    }


def test_build_stage_rates_separates_pipelines_and_filters_reuse_and_tiny() -> None:
    samples = [
        # Real LLM run #1 (60m): s1=30s (0.5/m), s2=180s (3.0/m), s3=60s (1.0/m)
        (
            _history(
                [
                    (0, "Queued", 0),
                    (1, "Downloading episode", 0),
                    (2, "Transcribing audio", 30),
                    (3, "Identifying ads", 210),
                ]
            ),
            T0 + timedelta(seconds=270),
            3600.0,
            "llm",
        ),
        # Real LLM run #2 (60m): s1=60s (1.0/m), s2=240s (4.0/m), s3=120s (2.0/m)
        (
            _history(
                [
                    (1, "Downloading episode", 0),
                    (2, "Transcribing audio", 60),
                    (3, "Identifying ads", 300),
                ]
            ),
            T0 + timedelta(seconds=420),
            3600.0,
            "llm",
        ),
        # Keep-transcript reprocess (near-zero s1=0.1s & s2=0.2s) and explicit reuse
        (
            _history(
                [
                    (1, "Downloading episode", 0),
                    (2, "Transcribing audio", 0.1),
                    (3, "Identifying ads", 0.3),
                ]
            ),
            T0 + timedelta(seconds=90.3),
            3600.0,
            "llm",
        ),
        (
            _history(
                [
                    (1, "Downloading episode", 0),
                    (2, "Reused existing transcript", 30),
                    (3, "Identifying ads", 40),
                ]
            ),
            T0 + timedelta(seconds=100),
            3600.0,
            "llm",
        ),
        # Chapter-mode run (step 2 = 3s) must stay isolated from LLM step 2
        (
            _history(
                [
                    (1, "Downloading episode", 0),
                    (2, "Reading chapters", 30),
                    (3, "Chapters filtered", 33),
                    (4, "Processing audio", 35),
                ]
            ),
            T0 + timedelta(seconds=65),
            3600.0,
            "chapter",
        ),
        # Missing duration must be skipped
        (
            _history([(2, "Transcribing audio", 0)]),
            T0 + timedelta(seconds=999),
            None,
            "llm",
        ),
    ]
    rates = build_stage_rates(samples)
    assert rates["llm"][2] == pytest.approx(3.5)  # median(3.0, 4.0)
    assert rates["chapter"][2] == pytest.approx(0.05)  # 3s / 60m
    assert rates["chapter"][4] == pytest.approx(0.5)


def test_estimate_job_history_fallbacks_overrun_and_missing_stage_start() -> None:
    rates = {"llm": {1: 0.5, 2: 2.0, 3: 1.0, 4: 0.5}}  # 30m -> 15, 60, 30, 15
    expected_default = sum(DEFAULT_STAGE_SECONDS["llm"][s] for s in (1, 2, 3, 4))

    # Pending from history, no history, missing duration
    pending = JobInput(
        job_id="p1", status="pending", duration_seconds=1800.0, created_at=T0
    )
    assert estimate_job(pending, rates, now=T0) == (120.0, 120.0, "history", False)
    assert estimate_job(pending, {}, now=T0) == (
        expected_default,
        expected_default,
        "fallback",
        False,
    )
    no_dur = JobInput(
        job_id="p2", status="pending", duration_seconds=None, created_at=T0
    )
    assert estimate_job(no_dur, rates, now=T0) == (
        expected_default,
        expected_default,
        "fallback",
        False,
    )

    # Running mid-stage (20s into 60s step 2 -> 40 + 30 + 15 = 85s) & overrun
    mid = JobInput(
        job_id="r-mid",
        status="running",
        current_step=2,
        total_steps=4,
        duration_seconds=1800.0,
        started_at=T0,
        stage_history=_history(
            [(1, "Downloading episode", 0), (2, "Transcribing audio", 15)]
        ),
    )
    assert estimate_job(mid, rates, now=T0 + timedelta(seconds=35)) == (
        120.0,
        85.0,
        "history",
        False,
    )
    assert estimate_job(mid, rates, now=T0 + timedelta(seconds=600)) == (
        120.0,
        MIN_RUNNING_REMAINING_SECONDS + 45.0,
        "history",
        True,
    )

    # Final stage overrun floors at MIN_RUNNING_REMAINING_SECONDS with is_overrun=True
    final = JobInput(
        job_id="r-final",
        status="running",
        current_step=4,
        total_steps=4,
        duration_seconds=1800.0,
        started_at=T0,
        stage_history=_history([(4, "Processing audio", 100)]),
    )
    assert estimate_job(final, rates, now=T0 + timedelta(seconds=900)) == (
        120.0,
        MIN_RUNNING_REMAINING_SECONDS,
        "history",
        True,
    )

    # Missing stage-start on later stage: must not use job.started_at, rough, no overrun
    missing_start = JobInput(
        job_id="r-missing",
        status="running",
        current_step=3,
        total_steps=4,
        duration_seconds=1800.0,
        started_at=T0 - timedelta(minutes=10),
        stage_history=_history([(1, "Downloading episode", -600)]),
    )
    assert estimate_job(missing_start, rates, now=T0) == (
        120.0,
        45.0,
        "fallback",
        False,
    )


def test_queue_eta_follows_single_worker_fifo_order() -> None:
    rates = {"llm": {1: 0.25, 2: 0.25, 3: 0.25, 4: 0.25}}  # 60m -> 60s
    jobs = [
        JobInput(
            job_id="running-1",
            status="running",
            current_step=3,
            total_steps=4,
            duration_seconds=3600.0,  # s3 elapsed 5s -> 10 + 15 = 25s
            created_at=T0 - timedelta(minutes=10),
            started_at=T0 - timedelta(seconds=40),
            stage_history=_history([(3, "Identifying ads", -5)]),
        ),
        JobInput(
            job_id="pending-newer",
            status="pending",
            duration_seconds=3600.0,  # 60s
            created_at=T0 - timedelta(minutes=1),
        ),
        JobInput(
            job_id="pending-older",
            status="pending",
            duration_seconds=1800.0,  # 30s
            created_at=T0 - timedelta(minutes=5),
        ),
    ]
    estimates = estimate_queue(jobs, rates, now=T0)
    assert estimates["running-1"]["eta_at"] == "2026-06-01T12:00:25Z"
    assert estimates["pending-older"]["eta_at"] == "2026-06-01T12:00:55Z"
    assert estimates["pending-newer"]["eta_at"] == "2026-06-01T12:01:55Z"


def test_stage_rates_cache_and_full_queue_enrichment(app) -> None:
    clear_stage_rate_cache()
    with app.app_context():
        feed = Feed(
            title="ETA Feed",
            rss_url="https://example.com/eta.xml",
            ad_detection_strategy="llm",
        )
        db.session.add(feed)
        db.session.commit()

        db.session.add_all(
            [
                Post(
                    feed_id=feed.id,
                    guid="done-1",
                    title="Done 1",
                    download_url="https://example.com/d1.mp3",
                    duration=3000,
                    original_duration_seconds=3600.0,
                    whitelisted=True,
                ),
                Post(
                    feed_id=feed.id,
                    guid="done-2",
                    title="Done 2",
                    download_url="https://example.com/d2.mp3",
                    original_duration_seconds=3600.0,
                    whitelisted=True,
                ),
                Post(
                    feed_id=feed.id,
                    guid="p1-guid",
                    title="Pending 1",
                    download_url="https://example.com/p1.mp3",
                    duration=600,  # 10 min -> 50s at 5 s/min
                    whitelisted=True,
                ),
                Post(
                    feed_id=feed.id,
                    guid="p2-guid",
                    title="Pending 2",
                    download_url="https://example.com/p2.mp3",
                    duration=1200,  # 20 min -> 100s at 5 s/min
                    whitelisted=True,
                ),
            ]
        )
        db.session.commit()

        base_done = T0 - timedelta(hours=1)
        db.session.add_all(
            [
                ProcessingJob(
                    id="job-done-1",
                    post_guid="done-1",
                    status="completed",
                    current_step=4,
                    total_steps=4,
                    created_at=base_done,
                    started_at=base_done,
                    completed_at=base_done + timedelta(seconds=300),
                    stage_history=[
                        {
                            "step": 0,
                            "step_name": "Queued",
                            "started_at": (
                                base_done - timedelta(seconds=10)
                            ).isoformat(),
                        },
                        {
                            "step": 1,
                            "step_name": "Downloading episode",
                            "started_at": base_done.isoformat(),
                        },
                        {
                            "step": 2,
                            "step_name": "Transcribing audio",
                            "started_at": (
                                base_done + timedelta(seconds=60)
                            ).isoformat(),
                        },
                        {
                            "step": 3,
                            "step_name": "Identifying ads",
                            "started_at": (
                                base_done + timedelta(seconds=180)
                            ).isoformat(),
                        },
                        {
                            "step": 4,
                            "step_name": "Processing audio",
                            "started_at": (
                                base_done + timedelta(seconds=240)
                            ).isoformat(),
                        },
                    ],
                ),
                ProcessingJob(
                    id="job-p1",
                    post_guid="p1-guid",
                    status="pending",
                    current_step=0,
                    total_steps=4,
                    created_at=T0 - timedelta(minutes=2),
                ),
                ProcessingJob(
                    id="job-p2",
                    post_guid="p2-guid",
                    status="pending",
                    current_step=0,
                    total_steps=4,
                    created_at=T0 - timedelta(minutes=1),
                ),
            ]
        )
        db.session.commit()

        with mock.patch.object(
            job_eta,
            "_fetch_completed_samples",
            wraps=job_eta._fetch_completed_samples,
        ) as fetch_spy:
            r1 = load_stage_rates(db.session)
            r2 = load_stage_rates(db.session)
            # Sliced enrichment still accounts for job-p1 ahead of job-p2 and reuses cache.
            enriched = enrich_jobs_with_estimates(
                [
                    {"job_id": "job-p2", "status": "pending"},
                    {"job_id": "job-done-1", "status": "completed"},
                ],
                db.session,
                now=T0,
            )
            assert r1 == r2
            assert fetch_spy.call_count == 1
            assert enriched[0]["eta_at"] == "2026-06-01T12:02:30Z"
            assert enriched[0]["estimate_basis"] == "history"
            assert enriched[0]["is_overrun"] is False
            assert enriched[1]["estimated_total_seconds"] is None
            assert enriched[1]["is_overrun"] is None

            # A new completed job invalidates the cache and refreshes rates.
            db.session.add(
                ProcessingJob(
                    id="job-done-2",
                    post_guid="done-2",
                    status="completed",
                    current_step=4,
                    total_steps=4,
                    created_at=T0 - timedelta(minutes=5),
                    started_at=T0 - timedelta(minutes=5),
                    completed_at=T0,
                    stage_history=[
                        {
                            "step": 1,
                            "step_name": "Downloading episode",
                            "started_at": (T0 - timedelta(minutes=5)).isoformat(),
                        },
                        {
                            "step": 2,
                            "step_name": "Transcribing audio",
                            "started_at": (T0 - timedelta(minutes=3)).isoformat(),
                        },
                    ],
                )
            )
            db.session.commit()

            r3 = load_stage_rates(db.session)
            assert fetch_spy.call_count == 2
            assert r3["llm"][1] == pytest.approx(1.5)  # median(1.0, 2.0)
