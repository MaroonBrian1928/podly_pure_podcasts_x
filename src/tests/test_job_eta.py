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


def test_extract_stage_durations_sums_reentered_steps_and_excludes_queue() -> None:
    # Step 2 is visited twice (40s + 30s = 70s); step 0 (Queued) and step 5
    # ("Processing complete" at completed_at) are excluded.
    history = _history(
        [
            (0, "Queued", 0),
            (1, "Downloading episode", 30),
            (2, "Transcribing audio", 45),
            (3, "Identifying ads", 85),
            (2, "Transcribing audio", 105),
            (4, "Processing audio", 135),
            (5, "Processing complete", 165),
        ]
    )
    durations = extract_stage_durations(history, T0 + timedelta(seconds=165))
    assert {k: v[0] for k, v in durations.items()} == {
        1: 15.0,
        2: 70.0,
        3: 20.0,
        4: 30.0,
    }


def test_build_stage_rates_separates_pipelines_and_filters_tiny_runs() -> None:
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
        # Keep-transcript reprocess (near-zero s1=0.1s & s2=0.2s) filtered by cutoffs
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
        # Chapter-mode run (step 2 = 3s) stays isolated from LLM step 2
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
        # Missing duration skipped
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


def test_estimate_job_llm_step5_majority_basis_overrun_and_missing_start() -> None:
    # Full 5-stage LLM rates (30m -> s1=15, s2=60, s3=30, s4=15, s5=10; total=130)
    rates = {"llm": {1: 0.5, 2: 2.0, 3: 1.0, 4: 0.5, 5: 1 / 3}}
    expected_default = sum(DEFAULT_STAGE_SECONDS["llm"].values())  # includes step 5!

    # LLM pending job with default total_steps=4 MUST still include step 5 (chapters)
    pending = JobInput(
        job_id="p1",
        status="pending",
        current_step=0,
        total_steps=4,
        duration_seconds=1800.0,
        created_at=T0,
        pipeline="llm",
    )
    assert estimate_job(pending, rates, now=T0) == (130.0, 130.0, "history", False)

    # No history or missing duration -> fallback over all 5 LLM steps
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

    # Majority-history check: when only step 1 (15s) has history and steps 2..5
    # (180s) come from fallback, most of the estimate is fallback -> "fallback".
    minority_rates = {"llm": {1: 0.5}}
    assert estimate_job(pending, minority_rates, now=T0) == (
        195.0,
        195.0,
        "fallback",
        False,
    )
    # When steps 1..4 (120s) come from history and only step 5 (15s) is default,
    # >50% comes from history -> "history".
    majority_rates = {"llm": {1: 0.5, 2: 2.0, 3: 1.0, 4: 0.5}}
    assert estimate_job(pending, majority_rates, now=T0) == (
        135.0,
        135.0,
        "history",
        False,
    )

    # Running on step 4 where ONLY steps 1..3 had history: remaining is 100%
    # fallback (step 4 + step 5 defaults = 45s) -> must be "fallback"!
    running_s4 = JobInput(
        job_id="r-s4",
        status="running",
        current_step=4,
        total_steps=5,
        duration_seconds=1800.0,
        started_at=T0,
        stage_history=_history([(4, "Processing audio", 0)]),
    )
    assert estimate_job(running_s4, {"llm": {1: 0.5, 2: 2.0, 3: 1.0}}, now=T0) == (
        150.0,
        45.0,
        "fallback",
        False,
    )

    # Running mid-stage (20s into 60s step 2 -> 40 + 30 + 15 + 10 = 95s) & overrun
    mid = JobInput(
        job_id="r-mid",
        status="running",
        current_step=2,
        total_steps=5,
        duration_seconds=1800.0,
        started_at=T0,
        stage_history=_history(
            [(1, "Downloading episode", 0), (2, "Transcribing audio", 15)]
        ),
    )
    assert estimate_job(mid, rates, now=T0 + timedelta(seconds=35)) == (
        130.0,
        95.0,
        "history",
        False,
    )
    assert estimate_job(mid, rates, now=T0 + timedelta(seconds=600)) == (
        130.0,
        MIN_RUNNING_REMAINING_SECONDS + 55.0,
        "history",
        True,
    )

    # Final stage overrun floors at MIN_RUNNING_REMAINING_SECONDS with is_overrun=True
    final = JobInput(
        job_id="r-final",
        status="running",
        current_step=5,
        total_steps=5,
        duration_seconds=1800.0,
        started_at=T0,
        stage_history=_history([(5, "Generating chapters", 100)]),
    )
    assert estimate_job(final, rates, now=T0 + timedelta(seconds=900)) == (
        130.0,
        MIN_RUNNING_REMAINING_SECONDS,
        "history",
        True,
    )

    # Missing stage-start on later stage: never use job.started_at, rough, no overrun
    missing_start = JobInput(
        job_id="r-missing",
        status="running",
        current_step=3,
        total_steps=5,
        duration_seconds=1800.0,
        started_at=T0 - timedelta(minutes=10),
        stage_history=_history([(1, "Downloading episode", -600)]),
    )
    assert estimate_job(missing_start, rates, now=T0) == (
        130.0,
        55.0,
        "fallback",
        False,
    )


def test_queue_eta_follows_single_worker_fifo_order() -> None:
    rates = {"chapter": {1: 0.25, 2: 0.25, 3: 0.25, 4: 0.25}}  # 60m -> 60s
    jobs = [
        JobInput(
            job_id="running-1",
            status="running",
            current_step=3,
            total_steps=4,
            duration_seconds=3600.0,  # s3 elapsed 5s -> 10 + 15 = 25s
            created_at=T0 - timedelta(minutes=10),
            started_at=T0 - timedelta(seconds=40),
            stage_history=_history([(3, "Chapters filtered", -5)]),
            pipeline="chapter",
        ),
        JobInput(
            job_id="pending-newer",
            status="pending",
            duration_seconds=3600.0,  # 60s
            created_at=T0 - timedelta(minutes=1),
            pipeline="chapter",
        ),
        JobInput(
            job_id="pending-older",
            status="pending",
            duration_seconds=1800.0,  # 30s
            created_at=T0 - timedelta(minutes=5),
            pipeline="chapter",
        ),
    ]
    estimates = estimate_queue(jobs, rates, now=T0)
    assert estimates["running-1"]["eta_at"] == "2026-06-01T12:00:25Z"
    assert estimates["pending-older"]["eta_at"] == "2026-06-01T12:00:55Z"
    assert estimates["pending-newer"]["eta_at"] == "2026-06-01T12:01:55Z"


def test_ttl_rate_cache_job_meta_cache_and_shared_guid_dedup(app) -> None:
    clear_stage_rate_cache()
    with app.app_context():
        # Two feeds sharing the same episode GUIDs with different durations!
        f1 = Feed(
            title="Feed A",
            rss_url="https://example.com/a.xml",
            ad_detection_strategy="chapter",
        )
        f2 = Feed(
            title="Feed B",
            rss_url="https://example.com/b.xml",
            ad_detection_strategy="chapter",
        )
        db.session.add_all([f1, f2])
        db.session.commit()

        db.session.add_all(
            [
                # Completed shared-guid post: Feed A (whitelisted, 60m) vs Feed B (not whitelisted, 10m)
                Post(
                    feed_id=f1.id,
                    guid="shared-done",
                    title="Shared Done A",
                    download_url="https://example.com/a-done.mp3",
                    original_duration_seconds=3600.0,
                    whitelisted=True,
                ),
                Post(
                    feed_id=f2.id,
                    guid="shared-done",
                    title="Shared Done B",
                    download_url="https://example.com/b-done.mp3",
                    original_duration_seconds=600.0,
                    whitelisted=False,
                ),
                # Pending shared-guid post: Feed A (10m) vs Feed B (60m)
                Post(
                    feed_id=f1.id,
                    guid="shared-pending",
                    title="Shared Pending A",
                    download_url="https://example.com/a-p.mp3",
                    duration=600,  # 10 min -> 50s at 5 s/min
                    whitelisted=True,
                ),
                Post(
                    feed_id=f2.id,
                    guid="shared-pending",
                    title="Shared Pending B",
                    download_url="https://example.com/b-p.mp3",
                    duration=3600,  # 60 min -> 300s at 5 s/min
                    whitelisted=True,
                ),
                Post(
                    feed_id=f1.id,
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
                    post_guid="shared-done",
                    status="completed",
                    current_step=4,
                    total_steps=4,
                    created_at=base_done,
                    started_at=base_done,
                    completed_at=base_done + timedelta(seconds=300),
                    stage_history=[
                        {
                            "step": 1,
                            "step_name": "Downloading episode",
                            "started_at": base_done.isoformat(),
                        },
                        {
                            "step": 2,
                            "step_name": "Reading chapters",
                            "started_at": (
                                base_done + timedelta(seconds=60)
                            ).isoformat(),
                        },
                        {
                            "step": 3,
                            "step_name": "Chapters filtered",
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
                    post_guid="shared-pending",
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

        fake_clock = [1000.0]
        with (
            mock.patch.object(
                job_eta.time, "monotonic", side_effect=lambda: fake_clock[0]
            ),
            mock.patch.object(
                job_eta,
                "_fetch_completed_samples",
                wraps=job_eta._fetch_completed_samples,
            ) as fetch_spy,
            mock.patch.object(
                job_eta, "_resolve_posts_by_guid", wraps=job_eta._resolve_posts_by_guid
            ) as post_spy,
        ):
            # First call populates both caches; shared-done resolves to whitelisted
            # 60-min post (5.0 s/min total) and is NOT double-counted.
            first = enrich_jobs_with_estimates(
                [
                    {"job_id": "job-p1", "status": "pending", "feed_title": "Feed A"},
                    {"job_id": "job-p2", "status": "pending", "feed_title": "Feed A"},
                    {"job_id": "job-done-1", "status": "completed"},
                ],
                db.session,
                now=T0,
            )
            assert fetch_spy.call_count == 1
            # post_spy called twice on cold start: once for unseen active jobs, once for completed samples
            assert post_spy.call_count == 2
            # job-p1 matches Feed A (10m -> 50s) and is counted ONCE, so job-p2 (20m -> 100s) finishes at +150s
            assert first[0]["estimated_total_seconds"] == 50.0
            assert first[0]["eta_at"] == "2026-06-01T12:00:50Z"
            assert first[1]["estimated_total_seconds"] == 100.0
            assert first[1]["eta_at"] == "2026-06-01T12:02:30Z"
            assert first[2]["estimated_total_seconds"] is None

            # Subsequent polls within 60s TTL hit BOTH caches: zero Post queries, zero sample fetches!
            fake_clock[0] = 1030.0
            second = enrich_jobs_with_estimates(
                [{"job_id": "job-p2", "status": "pending", "feed_title": "Feed A"}],
                db.session,
                now=T0,
            )
            assert fetch_spy.call_count == 1
            assert post_spy.call_count == 2
            assert second[0]["eta_at"] == "2026-06-01T12:02:30Z"

            # Backfilled duration must refresh with the metadata TTL.
            post = db.session.query(Post).filter(Post.guid == "p2-guid").one()
            post.duration = 2400
            db.session.commit()
            fake_clock[0] = 1065.0
            refreshed = enrich_jobs_with_estimates(
                [{"job_id": "job-p2", "status": "pending", "feed_title": "Feed A"}],
                db.session,
                now=T0,
            )
            assert refreshed[0]["estimated_total_seconds"] == 200.0
            assert fetch_spy.call_count == 2
            assert post_spy.call_count == 4
