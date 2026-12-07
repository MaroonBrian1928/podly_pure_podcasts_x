from __future__ import annotations

from datetime import datetime, timedelta
from unittest import mock

import pytest

from app import job_eta
from app.extensions import db
from app.job_eta import (
    DEFAULT_STAGE_SECONDS,
    MIN_RUNNING_REMAINING_SECONDS,
    CompletedJobSample,
    JobEstimateInput,
    build_stage_rates_by_pipeline,
    clear_stage_rate_cache,
    compute_active_job_estimates,
    enrich_jobs_with_estimates,
    estimate_queue,
    estimate_single_job,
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


def test_build_stage_rates_separates_pipelines_and_filters_reuse_and_tiny_samples() -> (
    None
):
    samples = [
        # Real LLM run (60 min): s1=30s (0.5/m), s2=180s (3.0/m), s3=60s (1.0/m)
        CompletedJobSample(
            pipeline="llm",
            stage_history=_history(
                [
                    (0, "Queued", 0),
                    (1, "Downloading episode", 0),
                    (2, "Transcribing audio", 30),
                    (3, "Identifying ads", 210),
                ]
            ),
            completed_at=T0 + timedelta(seconds=270),
            duration_seconds=3600.0,
        ),
        # Second real LLM run (60 min): s1=60s (1.0/m), s2=240s (4.0/m), s3=120s (2.0/m)
        CompletedJobSample(
            pipeline="llm",
            stage_history=_history(
                [
                    (1, "Downloading episode", 0),
                    (2, "Transcribing audio", 60),
                    (3, "Identifying ads", 300),
                ]
            ),
            completed_at=T0 + timedelta(seconds=420),
            duration_seconds=3600.0,
        ),
        # Keep-transcript reprocess (LLM): near-zero step 2 (0.2s) and explicit
        # reused stage must NOT pull down the LLM transcription median!
        CompletedJobSample(
            pipeline="llm",
            stage_history=_history(
                [
                    (1, "Downloading episode", 0),
                    (2, "Transcribing audio", 0.1),  # implausibly tiny s1 (0.1s)
                    (3, "Identifying ads", 0.3),  # near-zero s2 (0.2s -> reused)
                ]
            ),
            completed_at=T0 + timedelta(seconds=90.3),
            duration_seconds=3600.0,
        ),
        CompletedJobSample(
            pipeline="llm",
            stage_history=_history(
                [
                    (1, "Downloading episode", 0),
                    (2, "Reused existing transcript", 30),
                    (3, "Identifying ads", 40),
                ]
            ),
            completed_at=T0 + timedelta(seconds=100),
            duration_seconds=3600.0,
        ),
        # Chapter-mode run (60 min): step 2 ("Reading chapters") takes 3s (0.05/m).
        # Must stay in "chapter" bucket and NEVER mix into "llm" step 2!
        CompletedJobSample(
            pipeline="chapter",
            stage_history=_history(
                [
                    (1, "Downloading episode", 0),
                    (2, "Reading chapters", 30),
                    (3, "Chapters filtered", 33),
                    (4, "Processing audio", 35),
                ]
            ),
            completed_at=T0 + timedelta(seconds=65),
            duration_seconds=3600.0,
        ),
        # Missing duration must be skipped
        CompletedJobSample(
            pipeline="llm",
            stage_history=_history([(2, "Transcribing audio", 0)]),
            completed_at=T0 + timedelta(seconds=999),
            duration_seconds=None,
        ),
    ]

    rates = build_stage_rates_by_pipeline(samples, max_samples_per_stage=50)
    # LLM step 2 median comes ONLY from the two real runs: median(3.0, 4.0) = 3.5
    assert rates["llm"][2] == pytest.approx(3.5)
    # Chapter step 2 stays isolated: 3s / 60m = 0.05 s/m
    assert rates["chapter"][2] == pytest.approx(0.05)
    assert rates["chapter"][4] == pytest.approx(0.5)


def test_estimate_single_job_from_history_and_fallbacks() -> None:
    rates = {"llm": {1: 0.5, 2: 2.0, 3: 1.0, 4: 0.5}}  # 4.0 s/min
    job = JobEstimateInput(
        job_id="pending-1",
        status="pending",
        current_step=0,
        total_steps=4,
        duration_seconds=1800.0,  # 30 min -> 120s
        created_at=T0,
        pipeline="llm",
    )
    total, remaining, basis, is_overrun = estimate_single_job(job, rates, now=T0)
    assert basis == "history"
    assert is_overrun is False
    assert total == pytest.approx(120.0)
    assert remaining == pytest.approx(120.0)

    # No history -> pipeline defaults + fallback
    expected_default = sum(DEFAULT_STAGE_SECONDS["llm"][s] for s in (1, 2, 3, 4))
    total_nh, remaining_nh, basis_nh, overrun_nh = estimate_single_job(job, {}, now=T0)
    assert basis_nh == "fallback"
    assert overrun_nh is False
    assert total_nh == pytest.approx(expected_default)
    assert remaining_nh == pytest.approx(expected_default)

    # Missing duration -> fallback even when history exists
    no_dur = JobEstimateInput(
        job_id="pending-no-dur",
        status="pending",
        duration_seconds=None,
        created_at=T0,
        pipeline="llm",
    )
    total_nd, _, basis_nd, _ = estimate_single_job(no_dur, rates, now=T0)
    assert basis_nd == "fallback"
    assert total_nd == pytest.approx(expected_default)


def test_running_job_remaining_overrun_and_missing_stage_start() -> None:
    rates = {"llm": {1: 0.5, 2: 2.0, 3: 1.0, 4: 0.5}}  # 30m -> 15, 60, 30, 15

    # Normal mid-stage: 20s elapsed in step 2 -> 40s + 30s + 15s = 85s, not overrun
    mid = JobEstimateInput(
        job_id="running-mid",
        status="running",
        current_step=2,
        total_steps=4,
        duration_seconds=1800.0,
        started_at=T0,
        stage_history=_history(
            [(1, "Downloading episode", 0), (2, "Transcribing audio", 15)]
        ),
    )
    total, rem, basis, is_overrun = estimate_single_job(
        mid, rates, now=T0 + timedelta(seconds=35)
    )
    assert basis == "history"
    assert is_overrun is False
    assert total == pytest.approx(120.0)
    assert rem == pytest.approx(85.0)

    # Mid-stage overrun: elapsed > stage 2 est -> is_overrun=True, floor at 5s + future stages
    _, rem_over, _, is_over_mid = estimate_single_job(
        mid, rates, now=T0 + timedelta(seconds=600)
    )
    assert is_over_mid is True
    assert rem_over == pytest.approx(MIN_RUNNING_REMAINING_SECONDS + 30.0 + 15.0)

    # Final stage overrun: is_overrun=True, floor at 5s (never negative)
    final = JobEstimateInput(
        job_id="running-final",
        status="running",
        current_step=4,
        total_steps=4,
        duration_seconds=1800.0,
        started_at=T0,
        stage_history=_history([(4, "Processing audio", 100)]),
    )
    _, rem_final, _, is_over_final = estimate_single_job(
        final, rates, now=T0 + timedelta(seconds=900)
    )
    assert is_over_final is True
    assert rem_final == pytest.approx(MIN_RUNNING_REMAINING_SECONDS)

    # Missing stage-start entry for later stage (step 3): MUST NOT fall back to
    # job.started_at (which was 10 min ago), must NOT falsely flag overrun, and
    # must mark estimate as rough ("fallback").
    missing_stage_start = JobEstimateInput(
        job_id="running-missing-stage",
        status="running",
        current_step=3,
        total_steps=4,
        duration_seconds=1800.0,
        started_at=T0 - timedelta(minutes=10),
        stage_history=_history([(1, "Downloading episode", -600)]),
    )
    _, rem_missing, basis_missing, is_over_missing = estimate_single_job(
        missing_stage_start, rates, now=T0
    )
    assert basis_missing == "fallback"
    assert is_over_missing is False
    # Full step 3 (30s) + step 4 (15s) = 45s (not eroded by step 1's started_at)
    assert rem_missing == pytest.approx(45.0)


def test_queue_eta_follows_single_worker_fifo_order() -> None:
    rates = {"llm": {1: 0.25, 2: 0.25, 3: 0.25, 4: 0.25}}  # 60m -> 60s total
    jobs = [
        JobEstimateInput(
            job_id="running-1",
            status="running",
            current_step=3,
            total_steps=4,
            duration_seconds=3600.0,  # s3 elapsed 5s -> 10s + 15s = 25s left
            created_at=T0 - timedelta(minutes=10),
            started_at=T0 - timedelta(seconds=40),
            stage_history=_history([(3, "Identifying ads", -5)]),
        ),
        JobEstimateInput(
            job_id="pending-newer",
            status="pending",
            duration_seconds=3600.0,  # 60s
            created_at=T0 - timedelta(minutes=1),
        ),
        JobEstimateInput(
            job_id="pending-older",
            status="pending",
            duration_seconds=1800.0,  # 30s
            created_at=T0 - timedelta(minutes=5),
        ),
    ]

    # Single sequential worker: running-1 (25s) -> pending-older (25+30=55s) ->
    # pending-newer (55+60=115s).
    estimates = estimate_queue(jobs, rates, now=T0)
    assert estimates["running-1"].eta_at == "2026-06-01T12:00:25Z"
    assert estimates["pending-older"].eta_at == "2026-06-01T12:00:55Z"
    assert estimates["pending-newer"].eta_at == "2026-06-01T12:01:55Z"


def test_stage_rates_cache_reuses_result_until_new_completion(app) -> None:
    clear_stage_rate_cache()
    with app.app_context():
        feed = Feed(title="Cache Feed", rss_url="https://example.com/cache.xml")
        db.session.add(feed)
        db.session.commit()

        p1 = Post(
            feed_id=feed.id,
            guid="cache-done-1",
            title="Done 1",
            download_url="https://example.com/c1.mp3",
            original_duration_seconds=3600.0,
            whitelisted=True,
        )
        p2 = Post(
            feed_id=feed.id,
            guid="cache-done-2",
            title="Done 2",
            download_url="https://example.com/c2.mp3",
            original_duration_seconds=3600.0,
            whitelisted=True,
        )
        db.session.add_all([p1, p2])
        db.session.commit()

        db.session.add(
            ProcessingJob(
                id="cache-job-1",
                post_guid="cache-done-1",
                status="completed",
                current_step=4,
                total_steps=4,
                created_at=T0 - timedelta(minutes=10),
                started_at=T0 - timedelta(minutes=10),
                completed_at=T0 - timedelta(minutes=5),
                stage_history=[
                    {
                        "step": 1,
                        "step_name": "Downloading episode",
                        "started_at": (T0 - timedelta(minutes=10)).isoformat(),
                    },
                    {
                        "step": 2,
                        "step_name": "Transcribing audio",
                        "started_at": (T0 - timedelta(minutes=9)).isoformat(),
                    },
                ],
            )
        )
        db.session.commit()

        with mock.patch.object(
            job_eta,
            "_fetch_completed_job_samples",
            wraps=job_eta._fetch_completed_job_samples,
        ) as fetch_spy:
            first = load_stage_rates(db.session)
            second = load_stage_rates(db.session)
            third = load_stage_rates(db.session)

            assert first == second == third
            assert fetch_spy.call_count == 1
            assert first["llm"][1] == pytest.approx(1.0)
            assert first["llm"][2] == pytest.approx(4.0)

            # Adding a new completed job advances the watermark and triggers a recompute.
            db.session.add(
                ProcessingJob(
                    id="cache-job-2",
                    post_guid="cache-done-2",
                    status="completed",
                    current_step=4,
                    total_steps=4,
                    created_at=T0 - timedelta(minutes=4),
                    started_at=T0 - timedelta(minutes=4),
                    completed_at=T0,
                    stage_history=[
                        {
                            "step": 1,
                            "step_name": "Downloading episode",
                            "started_at": (T0 - timedelta(minutes=4)).isoformat(),
                        },
                        {
                            "step": 2,
                            "step_name": "Transcribing audio",
                            "started_at": (T0 - timedelta(minutes=2)).isoformat(),
                        },
                    ],
                )
            )
            db.session.commit()

            fourth = load_stage_rates(db.session)
            assert fetch_spy.call_count == 2
            assert fourth["llm"][1] == pytest.approx(1.5)  # median(1.0, 2.0)


def test_db_backed_estimates_use_full_queue_even_when_list_is_sliced(app) -> None:
    clear_stage_rate_cache()
    with app.app_context():
        feed = Feed(
            title="ETA Feed",
            rss_url="https://example.com/eta.xml",
            ad_detection_strategy="llm",
        )
        db.session.add(feed)
        db.session.commit()

        # 60-min completed episode: s1=60, s2=120, s3=60, s4=60 -> 5.0 s/min
        done_post = Post(
            feed_id=feed.id,
            guid="done-guid",
            title="Done",
            download_url="https://example.com/done.mp3",
            duration=3000,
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

        db.session.add_all(
            [
                ProcessingJob(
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
                            "started_at": (
                                T0 - timedelta(hours=1, seconds=10)
                            ).isoformat(),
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

        estimates = compute_active_job_estimates(db.session, now=T0)
        assert estimates["job-p1"].estimated_total_seconds == pytest.approx(50.0)
        assert estimates["job-p1"].eta_at == "2026-06-01T12:00:50Z"
        assert estimates["job-p2"].estimated_total_seconds == pytest.approx(100.0)
        assert estimates["job-p2"].eta_at == "2026-06-01T12:02:30Z"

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
        assert enriched[0]["is_overrun"] is False
        assert enriched[1]["estimated_total_seconds"] is None
        assert enriched[1]["is_overrun"] is None
