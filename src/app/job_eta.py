"""Per-job time estimates and FIFO queue ETAs for podcast processing jobs."""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any

from sqlalchemy import func

from app.models import Feed, Post, ProcessingJob

ACTIVE_JOB_STATUSES = frozenset({"pending", "running"})
DEFAULT_STAGE_SECONDS: dict[str, dict[int, float]] = {
    "llm": {1: 15.0, 2: 90.0, 3: 45.0, 4: 30.0, 5: 15.0},
    "chapter": {1: 15.0, 2: 3.0, 3: 2.0, 4: 20.0},
    "chapter_insert": {1: 15.0, 2: 10.0, 3: 30.0, 4: 20.0},
}
MIN_RUNNING_REMAINING_SECONDS = 5.0
_REUSE_MARKERS = ("reus", "cached", "skipped")
_PIPELINE_HINTS = (
    (
        "chapter_insert",
        (
            "resolving chapters",
            "chapters resolved",
            "writing chapters",
            "chapter generation",
        ),
    ),
    ("chapter", ("reading chapters", "chapters filtered")),
    ("llm", ("transcribing audio", "identifying ads", "generating chapters")),
)
EMPTY_ESTIMATE_FIELDS: dict[str, None] = dict.fromkeys(
    (
        "estimated_total_seconds",
        "estimated_remaining_seconds",
        "eta_at",
        "estimate_basis",
        "is_overrun",
    )
)

_RATE_CACHE_LOCK = Lock()
_RATE_CACHE: dict[
    int, tuple[tuple[datetime | None, int], dict[str, dict[int, float]]]
] = {}


@dataclass(frozen=True)
class JobInput:
    job_id: str
    status: str
    current_step: int | None = 0
    total_steps: int | None = 4
    stage_history: list[dict[str, Any]] | None = None
    created_at: datetime | None = None
    started_at: datetime | None = None
    duration_seconds: float | None = None
    pipeline: str = "llm"


def clear_stage_rate_cache() -> None:
    with _RATE_CACHE_LOCK:
        _RATE_CACHE.clear()


def _parse_ts(val: datetime | str | None) -> datetime | None:
    if isinstance(val, datetime):
        return val.astimezone(UTC).replace(tzinfo=None) if val.tzinfo else val
    if isinstance(val, str) and val:
        try:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
            return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else dt
        except ValueError:
            return None
    return None


def _duration_sec(orig: float | None, dur: int | float | None) -> float | None:
    return (
        float(orig) if orig and orig > 0 else (float(dur) if dur and dur > 0 else None)
    )


def infer_pipeline(
    strategy: str | None = None, history: Sequence[Mapping[str, Any]] | None = None
) -> str:
    for entry in history or ():
        name = str(entry.get("step_name") or "").lower()
        for pipeline, hints in _PIPELINE_HINTS:
            if any(h in name for h in hints):
                return pipeline
    return strategy if strategy in DEFAULT_STAGE_SECONDS else "llm"


def extract_stage_durations(
    history: Sequence[Mapping[str, Any]] | None,
    completed_at: datetime | str | None,
) -> dict[int, tuple[float, str]]:
    """Return ``{step: (seconds, lower_step_name)}`` for processing steps (>= 1)."""
    if not history:
        return {}
    done_dt = _parse_ts(completed_at)
    latest = {
        s: i
        for i, e in enumerate(history)
        if isinstance(s := e.get("step"), int) and s >= 1
    }
    out: dict[int, tuple[float, str]] = {}
    for step, idx in latest.items():
        name = str(history[idx].get("step_name") or "").strip().lower()
        start = _parse_ts(history[idx].get("started_at"))
        if start is None:
            continue
        if idx + 1 < len(history):
            end = _parse_ts(history[idx + 1].get("started_at"))
        elif name.startswith("processing complete"):
            continue
        else:
            end = done_dt
        if end is not None and (sec := (end - start).total_seconds()) > 0:
            out[step] = (sec, name)
    return out


def build_stage_rates(
    samples: Iterable[
        tuple[list[dict[str, Any]] | None, datetime | None, float | None, str]
    ],
    *,
    max_samples: int = 50,
) -> dict[str, dict[int, float]]:
    """Return median sec/audio-min per ``(pipeline, step)``, skipping reuse/tiny runs."""
    buckets: dict[str, dict[int, list[float]]] = {}
    for history, done_at, dur_sec, strategy in samples:
        if not dur_sec or dur_sec <= 0:
            continue
        audio_min = dur_sec / 60.0
        pipe = infer_pipeline(strategy, history)
        pipe_buckets = buckets.setdefault(pipe, {})
        for step, (sec, name) in extract_stage_durations(history, done_at).items():
            if sec < 0.5 or any(m in name for m in _REUSE_MARKERS):
                continue
            rate = sec / audio_min
            if ((pipe == "llm" and step == 2) or "transcrib" in name) and (
                sec < 2.0 or rate < 0.15
            ):
                continue
            vals = pipe_buckets.setdefault(step, [])
            if len(vals) < max_samples:
                vals.append(rate)
    return {
        p: {s: float(statistics.median(v)) for s, v in smap.items()}
        for p, smap in buckets.items()
    }


def estimate_job(
    job: JobInput,
    rates_by_pipeline: Mapping[str, Mapping[int, float]],
    *,
    now: datetime,
) -> tuple[float, float, str, bool]:
    """Return ``(total_sec, remaining_sec, basis, is_overrun)`` for one active job."""
    step = int(job.current_step or 0)
    total_steps = max(int(job.total_steps or 4), step, 1)
    pipe = infer_pipeline(job.pipeline, job.stage_history)
    rates = rates_by_pipeline.get(pipe, {})
    defaults = DEFAULT_STAGE_SECONDS.get(pipe, DEFAULT_STAGE_SECONDS["llm"])
    audio_min = (
        job.duration_seconds / 60.0
        if job.duration_seconds and job.duration_seconds > 0
        else None
    )

    steps = range(1, total_steps + 1)
    stage_est = {
        s: (
            max(1.0, rates[s] * audio_min)
            if audio_min is not None and s in rates
            else defaults.get(s, 20.0)
        )
        for s in steps
    }
    basis = (
        "history"
        if audio_min is not None and any(s in rates for s in steps)
        else "fallback"
    )
    total = sum(stage_est.values())
    if job.status != "running":
        return round(total, 1), round(total, 1), basis, False

    if step <= 0:
        stage_start, cur_est, future = _parse_ts(job.started_at), total, 0.0
    else:
        stage_start = next(
            (
                _parse_ts(e.get("started_at"))
                for e in reversed(job.stage_history or ())
                if e.get("step") == step
            ),
            None,
        )
        if stage_start is None:
            basis = "fallback"  # Missing stage-start entry: never use job.started_at for step > 1.
            stage_start = _parse_ts(job.started_at) if step == 1 else None
        cur_est = stage_est[step]
        future = sum(est for s, est in stage_est.items() if s > step)

    elapsed = max(0.0, (now - stage_start).total_seconds()) if stage_start else 0.0
    raw_cur = cur_est - elapsed
    is_overrun = stage_start is not None and raw_cur < 0
    return (
        round(total, 1),
        round(max(MIN_RUNNING_REMAINING_SECONDS, raw_cur) + future, 1),
        basis,
        is_overrun,
    )


def estimate_queue(
    jobs: Sequence[JobInput],
    rates_by_pipeline: Mapping[str, Mapping[int, float]],
    *,
    now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute per-job estimate dicts in single-worker FIFO order."""
    now_dt = _parse_ts(now) or datetime.now(UTC).replace(tzinfo=None)
    ordered = [j for j in jobs if j.status == "running"] + sorted(
        (j for j in jobs if j.status == "pending"),
        key=lambda j: (j.created_at or datetime.max, j.job_id),
    )

    estimates: dict[str, dict[str, Any]] = {}
    offset = 0.0
    for job in ordered:
        total, rem, basis, overrun = estimate_job(job, rates_by_pipeline, now=now_dt)
        if job.status == "running":
            eta_offset, offset = rem, max(offset, rem)
        else:
            offset += total
            eta_offset = offset
        eta = (now_dt + timedelta(seconds=round(eta_offset))).replace(microsecond=0)
        estimates[job.job_id] = {
            "estimated_total_seconds": total,
            "estimated_remaining_seconds": rem,
            "eta_at": f"{eta.isoformat()}Z",
            "estimate_basis": basis,
            "is_overrun": overrun,
        }
    return estimates


def _fetch_completed_samples(session: Any) -> list[tuple[Any, Any, float | None, str]]:
    q = (
        session.query(
            ProcessingJob.stage_history,
            ProcessingJob.completed_at,
            Post.original_duration_seconds,
            Post.duration,
            Feed.ad_detection_strategy,
        )
        .outerjoin(Post, ProcessingJob.post_guid == Post.guid)
        .outerjoin(Feed, Post.feed_id == Feed.id)
        .filter(
            ProcessingJob.status == "completed",
            ProcessingJob.completed_at.isnot(None),
            ProcessingJob.stage_history.isnot(None),
        )
        .order_by(ProcessingJob.completed_at.desc())
        .limit(250)
    )
    return [(h, d, _duration_sec(o, dur), s or "llm") for h, d, o, dur, s in q.all()]


def load_stage_rates(session: Any) -> dict[str, dict[int, float]]:
    """Return cached per-pipeline rates, recomputing only when completions change."""
    max_done, count = (
        session.query(
            func.max(ProcessingJob.completed_at), func.count(ProcessingJob.id)
        )
        .filter(
            ProcessingJob.status == "completed",
            ProcessingJob.completed_at.isnot(None),
            ProcessingJob.stage_history.isnot(None),
        )
        .one()
    )
    watermark = (max_done, int(count or 0))
    bind = session.get_bind()
    cache_key = id(getattr(bind, "engine", bind))
    with _RATE_CACHE_LOCK:
        cached = _RATE_CACHE.get(cache_key)
        if cached is not None and cached[0] == watermark:
            return cached[1]
    rates = build_stage_rates(_fetch_completed_samples(session))
    with _RATE_CACHE_LOCK:
        _RATE_CACHE[cache_key] = (watermark, rates)
    return rates


def enrich_jobs_with_estimates(
    jobs: list[dict[str, Any]], session: Any, *, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Attach estimate fields to job dicts without mutating inputs."""
    if not jobs:
        return []
    estimates: dict[str, dict[str, Any]] = {}
    if any(j.get("status") in ACTIVE_JOB_STATUSES for j in jobs):
        rows = (
            session.query(
                ProcessingJob,
                Post.original_duration_seconds,
                Post.duration,
                Feed.ad_detection_strategy,
            )
            .outerjoin(Post, ProcessingJob.post_guid == Post.guid)
            .outerjoin(Feed, Post.feed_id == Feed.id)
            .filter(ProcessingJob.status.in_(ACTIVE_JOB_STATUSES))
            .all()
        )
        if rows:
            active = [
                JobInput(
                    j.id,
                    j.status,
                    j.current_step,
                    j.total_steps,
                    j.stage_history,
                    j.created_at,
                    j.started_at,
                    _duration_sec(o, d),
                    strat or "llm",
                )
                for j, o, d, strat in rows
            ]
            estimates = estimate_queue(active, load_stage_rates(session), now=now)
    return [
        {**e, **estimates[e["job_id"]]}
        if e.get("status") in ACTIVE_JOB_STATUSES and e.get("job_id") in estimates
        else {**e, **EMPTY_ESTIMATE_FIELDS}
        for e in jobs
    ]
