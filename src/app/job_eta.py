"""Per-job time estimates and FIFO queue ETAs for podcast processing jobs."""

from __future__ import annotations

import statistics
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any

from app.models import Feed, Post, ProcessingJob

ACTIVE_JOB_STATUSES = frozenset({"pending", "running"})
RATE_CACHE_TTL_SECONDS = 60.0
DEFAULT_STAGE_SECONDS: dict[str, dict[int, float]] = {
    "llm": {1: 15.0, 2: 90.0, 3: 45.0, 4: 30.0, 5: 15.0},
    "chapter": {1: 15.0, 2: 3.0, 3: 2.0, 4: 20.0},
    "chapter_insert": {1: 15.0, 2: 10.0, 3: 30.0, 4: 20.0},
}
MIN_RUNNING_REMAINING_SECONDS = 5.0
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

# Per-engine caches:
# - _RATE_CACHE: engine_id -> (monotonic_loaded_at, rates_by_pipeline)
# - _JOB_META_CACHE: engine_id -> {job_id: (duration_seconds, pipeline)}
_CACHE_LOCK = Lock()
_RATE_CACHE: dict[int, tuple[float, dict[str, dict[int, float]]]] = {}
_JOB_META_CACHE: dict[int, tuple[float, dict[str, tuple[float | None, str]]]] = {}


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
    with _CACHE_LOCK:
        _RATE_CACHE.clear()
        _JOB_META_CACHE.clear()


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
    strategy: str | None = None,
    history: Sequence[Mapping[str, Any]] | None = None,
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
    """Sum ``(seconds, lower_step_name)`` across all visits of each step (>= 1)."""
    if not history:
        return {}
    done_dt = _parse_ts(completed_at)
    out: dict[int, tuple[float, str]] = {}
    for idx, entry in enumerate(history):
        step = entry.get("step")
        if not isinstance(step, int) or step < 1:
            continue
        name = str(entry.get("step_name") or "").strip().lower()
        start = _parse_ts(entry.get("started_at"))
        if start is None:
            continue
        if idx + 1 < len(history):
            end = _parse_ts(history[idx + 1].get("started_at"))
        elif name.startswith("processing complete"):
            continue
        else:
            end = done_dt
        if end is not None and (sec := (end - start).total_seconds()) > 0:
            prev_sec = out[step][0] if step in out else 0.0
            out[step] = (prev_sec + sec, name)
    return out


def build_stage_rates(
    samples: Iterable[
        tuple[list[dict[str, Any]] | None, datetime | None, float | None, str]
    ],
    *,
    max_samples: int = 50,
) -> dict[str, dict[int, float]]:
    """Return median sec/audio-min per ``(pipeline, step)``."""
    buckets: dict[str, dict[int, list[float]]] = {}
    for history, done_at, dur_sec, strategy in samples:
        if not dur_sec or dur_sec <= 0:
            continue
        audio_min = dur_sec / 60.0
        pipe = infer_pipeline(strategy, history)
        pipe_buckets = buckets.setdefault(pipe, {})
        for step, (sec, name) in extract_stage_durations(history, done_at).items():
            # Keep-transcript reprocesses and cached stages keep the normal step
            # names; filter them out via tiny-duration / implausible-rate cutoffs.
            if sec < 0.5:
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
    pipe = infer_pipeline(job.pipeline, job.stage_history)
    rates = rates_by_pipeline.get(pipe, {})
    defaults = DEFAULT_STAGE_SECONDS.get(pipe, DEFAULT_STAGE_SECONDS["llm"])
    # LLM jobs default to total_steps=4 until step 2 bumps them to 5 (chapters).
    llm_max = (
        max(max(rates, default=0), max(defaults, default=0)) if pipe == "llm" else 0
    )
    total_steps = max(int(job.total_steps or 4), step, llm_max, 1)
    audio_min = (
        job.duration_seconds / 60.0
        if job.duration_seconds and job.duration_seconds > 0
        else None
    )

    steps = range(1, total_steps + 1)
    history_steps = {s for s in steps if audio_min is not None and s in rates}
    stage_est = {
        s: (
            max(1.0, rates[s] * audio_min)
            if s in history_steps
            else defaults.get(s, 20.0)
        )
        for s in steps
    }
    total = sum(stage_est.values())

    if job.status != "running":
        hist_rem = sum(stage_est[s] for s in history_steps)
        basis = "history" if total > 0 and hist_rem > total / 2.0 else "fallback"
        return round(total, 1), round(total, 1), basis, False

    missing_stage_start = False
    if step <= 0:
        stage_start, cur_est, future_steps = _parse_ts(job.started_at), total, ()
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
            missing_stage_start = True
            stage_start = _parse_ts(job.started_at) if step == 1 else None
        cur_est = stage_est[step]
        future_steps = tuple(s for s in steps if s > step)

    elapsed = max(0.0, (now - stage_start).total_seconds()) if stage_start else 0.0
    raw_cur = cur_est - elapsed
    is_overrun = stage_start is not None and raw_cur < 0
    cur_rem = max(MIN_RUNNING_REMAINING_SECONDS, raw_cur)
    remaining = cur_rem + sum(stage_est[s] for s in future_steps)

    if step <= 0:
        hist_rem = sum(stage_est[s] for s in history_steps)
    else:
        hist_rem = (cur_rem if step in history_steps else 0.0) + sum(
            stage_est[s] for s in future_steps if s in history_steps
        )
    basis = (
        "history"
        if not missing_stage_start and remaining > 0 and hist_rem > remaining / 2.0
        else "fallback"
    )
    return round(total, 1), round(remaining, 1), basis, is_overrun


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


def _resolve_posts_by_guid(
    session: Any, guids: set[str]
) -> dict[str, list[tuple[float | None, str, str | None]]]:
    """Load post metadata grouped by guid (whitelisted first, deterministic order)."""
    if not guids:
        return {}
    rows = (
        session.query(
            Post.guid,
            Post.original_duration_seconds,
            Post.duration,
            Feed.ad_detection_strategy,
            Feed.title,
        )
        .outerjoin(Feed, Post.feed_id == Feed.id)
        .filter(Post.guid.in_(guids))
        .order_by(Post.whitelisted.desc(), Post.id.asc())
        .all()
    )
    by_guid: dict[str, list[tuple[float | None, str, str | None]]] = {}
    for guid, orig, dur, strat, feed_title in rows:
        by_guid.setdefault(guid, []).append(
            (_duration_sec(orig, dur), strat or "llm", feed_title)
        )
    return by_guid


def _pick_post_meta(
    candidates: Sequence[tuple[float | None, str, str | None]] | None,
    feed_title: str | None = None,
) -> tuple[float | None, str]:
    if not candidates:
        return None, "llm"
    if feed_title:
        for dur, strat, title in candidates:
            if title == feed_title:
                return dur, strat
    return candidates[0][0], candidates[0][1]


def _fetch_completed_samples(session: Any) -> list[tuple[Any, Any, float | None, str]]:
    jobs = (
        session.query(
            ProcessingJob.post_guid,
            ProcessingJob.stage_history,
            ProcessingJob.completed_at,
        )
        .filter(
            ProcessingJob.status == "completed",
            ProcessingJob.completed_at.isnot(None),
            ProcessingJob.stage_history.isnot(None),
        )
        .order_by(ProcessingJob.completed_at.desc())
        .limit(250)
        .all()
    )
    posts_by_guid = _resolve_posts_by_guid(session, {g for g, _, _ in jobs})
    return [
        (hist, done_at, *_pick_post_meta(posts_by_guid.get(guid)))
        for guid, hist, done_at in jobs
    ]


def load_stage_rates(
    session: Any, *, ttl_seconds: float = RATE_CACHE_TTL_SECONDS
) -> dict[str, dict[int, float]]:
    """Return per-pipeline rates cached for ``ttl_seconds`` (no DB query on hit)."""
    bind = session.get_bind()
    cache_key = id(getattr(bind, "engine", bind))
    now_mono = time.monotonic()
    with _CACHE_LOCK:
        cached = _RATE_CACHE.get(cache_key)
        if cached is not None and (now_mono - cached[0]) < ttl_seconds:
            return cached[1]
    rates = build_stage_rates(_fetch_completed_samples(session))
    with _CACHE_LOCK:
        _RATE_CACHE[cache_key] = (time.monotonic(), rates)
    return rates


def enrich_jobs_with_estimates(
    jobs: list[dict[str, Any]], session: Any, *, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Attach estimate fields to job dicts without mutating inputs."""
    if not jobs:
        return []
    estimates: dict[str, dict[str, Any]] = {}
    if any(j.get("status") in ACTIVE_JOB_STATUSES for j in jobs):
        active_rows = (
            session.query(ProcessingJob)
            .filter(ProcessingJob.status.in_(ACTIVE_JOB_STATUSES))
            .all()
        )
        if active_rows:
            bind = session.get_bind()
            cache_key = id(getattr(bind, "engine", bind))
            feed_by_job = {
                j["job_id"]: j.get("feed_title") for j in jobs if "job_id" in j
            }
            with _CACHE_LOCK:
                cached_meta = _JOB_META_CACHE.get(cache_key)
                if (
                    cached_meta is None
                    or time.monotonic() - cached_meta[0] >= RATE_CACHE_TTL_SECONDS
                ):
                    cached_meta = (time.monotonic(), {})
                    _JOB_META_CACHE[cache_key] = cached_meta
                job_meta = cached_meta[1]
                unseen = [j for j in active_rows if j.id not in job_meta]
            if unseen:
                posts_by_guid = _resolve_posts_by_guid(
                    session, {j.post_guid for j in unseen}
                )
                new_meta = {
                    j.id: _pick_post_meta(
                        posts_by_guid.get(j.post_guid), feed_by_job.get(j.id)
                    )
                    for j in unseen
                }
                with _CACHE_LOCK:
                    job_meta = _JOB_META_CACHE[cache_key][1]
                    job_meta.update(new_meta)
                    if len(job_meta) > 500:
                        active_ids = {j.id for j in active_rows}
                        for stale in list(job_meta):
                            if stale not in active_ids:
                                del job_meta[stale]
            with _CACHE_LOCK:
                meta_snapshot = {
                    j.id: _JOB_META_CACHE[cache_key][1].get(j.id, (None, "llm"))
                    for j in active_rows
                }
            active_inputs = [
                JobInput(
                    j.id,
                    j.status,
                    j.current_step,
                    j.total_steps,
                    j.stage_history,
                    j.created_at,
                    j.started_at,
                    *meta_snapshot[j.id],
                )
                for j in active_rows
            ]
            estimates = estimate_queue(
                active_inputs, load_stage_rates(session), now=now
            )
    return [
        {**e, **estimates[e["job_id"]]}
        if e.get("status") in ACTIVE_JOB_STATUSES and e.get("job_id") in estimates
        else {**e, **EMPTY_ESTIMATE_FIELDS}
        for e in jobs
    ]
