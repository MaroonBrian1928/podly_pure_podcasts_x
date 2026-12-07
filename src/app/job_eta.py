"""Time estimates and queue ETAs for podcast processing jobs.

Computes per-stage processing rates (seconds of work per minute of episode
audio) per pipeline from recent completed jobs' ``stage_history`` and applies
them over the worker's actual execution order: one running job at a time, then
pending jobs strictly FIFO by ``created_at ASC`` (see ``dequeue_job_action`` in
``app/writer/actions/jobs.py``).

Per-pipeline stage rates are cached in-process keyed on the database binding
and the newest completed job timestamp/count, so repeated 1s UI polls avoid
re-fetching and JSON-decoding completed job histories while nothing has
finished.
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any, Literal

from sqlalchemy import func

from app.models import Feed, Post, ProcessingJob

EstimateBasis = Literal["history", "fallback"]
PipelineName = Literal["llm", "chapter", "chapter_insert"]

ACTIVE_JOB_STATUSES: frozenset[str] = frozenset({"pending", "running"})

HISTORY_SAMPLES_PER_STAGE = 50
HISTORY_JOB_FETCH_LIMIT = 250

# Fixed-seconds fallback per (pipeline, step) when history or duration is absent.
DEFAULT_STAGE_SECONDS: dict[PipelineName, dict[int, float]] = {
    "llm": {
        1: 15.0,  # Downloading episode
        2: 90.0,  # Transcribing audio
        3: 45.0,  # Identifying ads
        4: 30.0,  # Processing audio
        5: 15.0,  # Generating chapters
    },
    "chapter": {
        1: 15.0,  # Downloading episode
        2: 3.0,  # Reading chapters
        3: 2.0,  # Chapters filtered
        4: 20.0,  # Processing audio
    },
    "chapter_insert": {
        1: 15.0,  # Downloading episode
        2: 10.0,  # Resolving chapters
        3: 30.0,  # Generating chapters / transcribing fallback
        4: 20.0,  # Copying audio and writing chapters
    },
}
DEFAULT_UNKNOWN_STAGE_SECONDS = 20.0

MIN_STAGE_SECONDS = 1.0
# Small floor used in cumulative queue math when a running stage overruns.
MIN_RUNNING_REMAINING_SECONDS = 5.0

# Sample filters to exclude instant cache/reuse no-ops and timestamp artifacts.
MIN_VALID_STAGE_SECONDS = 0.5
# Real Whisper transcription takes at least a couple seconds and > ~0.15 s/min;
# keep-transcript reprocesses return saved DB segments in milliseconds.
MIN_TRANSCRIPTION_STAGE_SECONDS = 2.0
MIN_TRANSCRIPTION_SEC_PER_MIN = 0.15

_COMPLETION_STEP_PREFIX = "processing complete"
_REUSE_STEP_MARKERS = ("reus", "cached", "skipped")


@dataclass(frozen=True)
class CompletedJobSample:
    stage_history: list[dict[str, Any]] | None
    completed_at: datetime | None
    duration_seconds: float | None
    pipeline: PipelineName = "llm"
    total_steps: int | None = None


@dataclass(frozen=True)
class JobEstimateInput:
    job_id: str
    status: str
    current_step: int | None = 0
    total_steps: int | None = 4
    stage_history: list[dict[str, Any]] | None = None
    created_at: datetime | None = None
    started_at: datetime | None = None
    duration_seconds: float | None = None
    pipeline: PipelineName = "llm"


@dataclass(frozen=True)
class JobEstimate:
    estimated_total_seconds: float
    estimated_remaining_seconds: float
    eta_at: str
    estimate_basis: EstimateBasis
    is_overrun: bool = False

    def to_fields(self) -> dict[str, Any]:
        return {
            "estimated_total_seconds": self.estimated_total_seconds,
            "estimated_remaining_seconds": self.estimated_remaining_seconds,
            "eta_at": self.eta_at,
            "estimate_basis": self.estimate_basis,
            "is_overrun": self.is_overrun,
        }


EMPTY_ESTIMATE_FIELDS: dict[str, None] = {
    "estimated_total_seconds": None,
    "estimated_remaining_seconds": None,
    "eta_at": None,
    "estimate_basis": None,
    "is_overrun": None,
}

# In-process cache for per-pipeline stage rates keyed by DB identity and
# (newest completed_at, completed_count).
_RATE_CACHE_LOCK = Lock()
_RATE_CACHE: dict[
    str, tuple[tuple[datetime | None, int], dict[str, dict[int, float]]]
] = {}


def clear_stage_rate_cache() -> None:
    """Clear the in-process stage rate cache (useful in tests)."""
    with _RATE_CACHE_LOCK:
        _RATE_CACHE.clear()


def _utc_now_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _normalize_utc_naive(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return (
            value.astimezone(UTC).replace(tzinfo=None)
            if value.tzinfo is not None
            else value
        )
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        return (
            parsed.astimezone(UTC).replace(tzinfo=None)
            if parsed.tzinfo is not None
            else parsed
        )
    return None


def _format_utc_iso(value: datetime) -> str:
    naive = _normalize_utc_naive(value) or value
    return f"{naive.replace(microsecond=0).isoformat()}Z"


def _effective_duration_seconds(
    original_duration_seconds: float | None,
    duration: int | float | None,
) -> float | None:
    if original_duration_seconds is not None and original_duration_seconds > 0:
        return float(original_duration_seconds)
    if duration is not None and duration > 0:
        return float(duration)
    return None


def infer_pipeline(
    ad_detection_strategy: str | None = None,
    stage_history: Sequence[Mapping[str, Any]] | None = None,
    total_steps: int | None = None,
) -> PipelineName:
    """Identify which processing pipeline produced or will run a job.

    Prefers observed step names in ``stage_history`` (accurate even if a feed's
    strategy was changed later), falling back to ``Feed.ad_detection_strategy``
    and ``total_steps``.
    """
    if stage_history:
        for entry in stage_history:
            if not isinstance(entry, Mapping):
                continue
            raw_name = entry.get("step_name")
            if not isinstance(raw_name, str):
                continue
            name = raw_name.lower()
            if (
                "resolving chapters" in name
                or "chapters resolved" in name
                or "copying audio and writing chapters" in name
                or "chapter generation" in name
            ):
                return "chapter_insert"
            if "reading chapters" in name or "chapters filtered" in name:
                return "chapter"
            if (
                "transcribing audio" in name
                or "identifying ads" in name
                or "generating chapters" in name
            ):
                return "llm"

    if ad_detection_strategy in ("llm", "chapter", "chapter_insert"):
        return ad_detection_strategy
    if total_steps is not None and total_steps >= 5:
        return "llm"
    return "llm"


def _step_name_lower(entry: Mapping[str, Any]) -> str:
    raw = entry.get("step_name")
    return raw.strip().lower() if isinstance(raw, str) else ""


def _is_transcription_stage(pipeline: PipelineName, step: int, step_name: str) -> bool:
    return (pipeline == "llm" and step == 2) or "transcrib" in step_name


def extract_stage_durations(
    stage_history: Sequence[Mapping[str, Any]] | None,
    completed_at: datetime | str | None,
) -> dict[int, tuple[float, str]]:
    """Return ``{step: (duration_seconds, lower_step_name)}`` for ``step >= 1``.

    Mirrors ``computeStageDurationMs`` in ``frontend/src/utils/jobStageDurations.ts``:
    uses the latest entry for each stage, ending at the next entry's
    ``started_at`` or ``completed_at`` for the final entry. Excludes step 0
    (Queued) and terminal completion markers.
    """
    if not stage_history:
        return {}

    completed_dt = _normalize_utc_naive(completed_at)
    latest_index_by_step: dict[int, int] = {}
    for idx, entry in enumerate(stage_history):
        if not isinstance(entry, Mapping):
            continue
        raw_step = entry.get("step")
        if isinstance(raw_step, bool) or not isinstance(raw_step, int) or raw_step < 1:
            continue
        latest_index_by_step[raw_step] = idx

    durations: dict[int, tuple[float, str]] = {}
    for step, idx in latest_index_by_step.items():
        entry = stage_history[idx]
        step_name = _step_name_lower(entry)
        start_dt = _normalize_utc_naive(entry.get("started_at"))
        if start_dt is None:
            continue
        if idx < len(stage_history) - 1:
            next_entry = stage_history[idx + 1]
            end_dt = (
                _normalize_utc_naive(next_entry.get("started_at"))
                if isinstance(next_entry, Mapping)
                else None
            )
        else:
            if step_name.startswith(_COMPLETION_STEP_PREFIX):
                continue
            end_dt = completed_dt
        if end_dt is None:
            continue
        elapsed = (end_dt - start_dt).total_seconds()
        if elapsed > 0:
            durations[step] = (elapsed, step_name)

    return durations


def build_stage_rates_by_pipeline(
    samples: Iterable[CompletedJobSample],
    *,
    max_samples_per_stage: int = HISTORY_SAMPLES_PER_STAGE,
) -> dict[str, dict[int, float]]:
    """Return median processing seconds per audio-minute per ``(pipeline, step)``.

    Skips stages that reused a saved transcript/cache or recorded implausibly
    tiny durations so medians reflect real processing runs of the same pipeline.
    """
    buckets: dict[str, dict[int, list[float]]] = {}
    for sample in samples:
        if sample.duration_seconds is None or sample.duration_seconds <= 0:
            continue
        audio_minutes = sample.duration_seconds / 60.0
        pipeline = infer_pipeline(
            sample.pipeline, sample.stage_history, sample.total_steps
        )
        stage_durations = extract_stage_durations(
            sample.stage_history, sample.completed_at
        )
        pipeline_buckets = buckets.setdefault(pipeline, {})
        for step, (seconds, step_name) in stage_durations.items():
            if seconds < MIN_VALID_STAGE_SECONDS:
                continue
            if any(marker in step_name for marker in _REUSE_STEP_MARKERS):
                continue
            rate = seconds / audio_minutes
            if _is_transcription_stage(pipeline, step, step_name) and (
                seconds < MIN_TRANSCRIPTION_STAGE_SECONDS
                or rate < MIN_TRANSCRIPTION_SEC_PER_MIN
            ):
                continue
            values = pipeline_buckets.setdefault(step, [])
            if len(values) < max_samples_per_stage:
                values.append(rate)

    return {
        pipeline: {
            step: float(statistics.median(values))
            for step, values in step_map.items()
            if values
        }
        for pipeline, step_map in buckets.items()
    }


def _stage_started_at(
    stage_history: Sequence[Mapping[str, Any]] | None,
    step: int,
) -> datetime | None:
    if not stage_history:
        return None
    for entry in reversed(stage_history):
        if not isinstance(entry, Mapping):
            continue
        raw_step = entry.get("step")
        if isinstance(raw_step, int) and not isinstance(raw_step, bool):
            if raw_step == step:
                return _normalize_utc_naive(entry.get("started_at"))
    return None


def _default_stage_seconds(pipeline: PipelineName, step: int) -> float:
    return DEFAULT_STAGE_SECONDS.get(pipeline, {}).get(
        step, DEFAULT_UNKNOWN_STAGE_SECONDS
    )


def estimate_single_job(
    job: JobEstimateInput,
    stage_rates_by_pipeline: Mapping[str, Mapping[int, float]],
    *,
    now: datetime | None = None,
) -> tuple[float, float, EstimateBasis, bool]:
    """Return ``(total_seconds, remaining_seconds, basis, is_overrun)``."""
    now_dt = _normalize_utc_naive(now) or _utc_now_naive()
    current_step = int(job.current_step or 0)
    total_steps = max(int(job.total_steps or 4), current_step, 1)
    stages = list(range(1, total_steps + 1))
    pipeline = infer_pipeline(job.pipeline, job.stage_history, total_steps)
    stage_rates = stage_rates_by_pipeline.get(pipeline, {})

    audio_minutes = (
        job.duration_seconds / 60.0
        if job.duration_seconds is not None and job.duration_seconds > 0
        else None
    )

    stage_estimates: dict[int, float] = {}
    history_stages_used = 0
    for step in stages:
        if audio_minutes is not None and step in stage_rates:
            stage_estimates[step] = max(
                MIN_STAGE_SECONDS, stage_rates[step] * audio_minutes
            )
            history_stages_used += 1
        else:
            stage_estimates[step] = _default_stage_seconds(pipeline, step)

    basis: EstimateBasis = (
        "history"
        if (audio_minutes is not None and history_stages_used > 0)
        else "fallback"
    )
    total_seconds = sum(stage_estimates.values())
    is_overrun = False

    if job.status == "running":
        if current_step <= 0:
            started_dt = _normalize_utc_naive(job.started_at)
            elapsed = (
                max(0.0, (now_dt - started_dt).total_seconds())
                if started_dt is not None
                else 0.0
            )
            raw_remaining = total_seconds - elapsed
            is_overrun = raw_remaining < 0
            remaining_seconds = max(MIN_RUNNING_REMAINING_SECONDS, raw_remaining)
        else:
            stage_start = _stage_started_at(job.stage_history, current_step)
            if stage_start is None:
                # For step 1 we can fall back to job.started_at, but never for
                # later stages where job.started_at includes prior stages. In
                # either case, missing stage-start history makes this rough.
                basis = "fallback"
                if current_step == 1:
                    stage_start = _normalize_utc_naive(job.started_at)
            elapsed = (
                max(0.0, (now_dt - stage_start).total_seconds())
                if stage_start is not None
                else 0.0
            )
            current_est = stage_estimates.get(
                current_step, _default_stage_seconds(pipeline, current_step)
            )
            raw_current_remaining = current_est - elapsed
            is_overrun = stage_start is not None and raw_current_remaining < 0
            current_remaining = max(
                MIN_RUNNING_REMAINING_SECONDS, raw_current_remaining
            )
            future_remaining = sum(
                stage_estimates[s] for s in stages if s > current_step
            )
            remaining_seconds = current_remaining + future_remaining
    else:
        remaining_seconds = total_seconds

    return round(total_seconds, 1), round(remaining_seconds, 1), basis, is_overrun


def estimate_queue(
    jobs: Sequence[JobEstimateInput],
    stage_rates_by_pipeline: Mapping[str, Mapping[int, float]],
    *,
    now: datetime | None = None,
) -> dict[str, JobEstimate]:
    """Compute per-job estimates and cumulative FIFO queue ETAs for active jobs.

    Matches ``dequeue_job_action``: one running job at a time (no pending job
    dequeues while any job is running), followed by pending jobs strictly FIFO
    by ``created_at ASC`` (breaking ties by ``job_id``).
    """
    now_dt = _normalize_utc_naive(now) or _utc_now_naive()
    running_jobs = [j for j in jobs if j.status == "running"]
    pending_jobs = sorted(
        (j for j in jobs if j.status == "pending"),
        key=lambda j: (_normalize_utc_naive(j.created_at) or datetime.max, j.job_id),
    )

    estimates: dict[str, JobEstimate] = {}
    cumulative_offset = 0.0

    for job in running_jobs:
        total_sec, remaining_sec, basis, is_overrun = estimate_single_job(
            job, stage_rates_by_pipeline, now=now_dt
        )
        eta_dt = now_dt + timedelta(seconds=round(remaining_sec))
        estimates[job.job_id] = JobEstimate(
            estimated_total_seconds=total_sec,
            estimated_remaining_seconds=remaining_sec,
            eta_at=_format_utc_iso(eta_dt),
            estimate_basis=basis,
            is_overrun=is_overrun,
        )
        cumulative_offset = max(cumulative_offset, remaining_sec)

    for job in pending_jobs:
        total_sec, _remaining_sec, basis, _is_overrun = estimate_single_job(
            job, stage_rates_by_pipeline, now=now_dt
        )
        cumulative_offset += total_sec
        eta_dt = now_dt + timedelta(seconds=round(cumulative_offset))
        estimates[job.job_id] = JobEstimate(
            estimated_total_seconds=total_sec,
            estimated_remaining_seconds=total_sec,
            eta_at=_format_utc_iso(eta_dt),
            estimate_basis=basis,
            is_overrun=False,
        )

    return estimates


def _cache_key_for_session(session: Any) -> str:
    bind = session.get_bind()
    engine = getattr(bind, "engine", bind)
    url = getattr(engine, "url", "")
    return f"{id(engine)}:{url}"


def _fetch_completed_job_samples(
    session: Any,
    *,
    fetch_limit: int = HISTORY_JOB_FETCH_LIMIT,
) -> list[CompletedJobSample]:
    rows = (
        session.query(
            ProcessingJob.stage_history,
            ProcessingJob.completed_at,
            ProcessingJob.total_steps,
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
        .limit(fetch_limit)
        .all()
    )
    return [
        CompletedJobSample(
            stage_history=stage_history if isinstance(stage_history, list) else None,
            completed_at=completed_at,
            duration_seconds=_effective_duration_seconds(original_duration, duration),
            pipeline=infer_pipeline(
                ad_strategy,
                stage_history if isinstance(stage_history, list) else None,
                total_steps,
            ),
            total_steps=total_steps,
        )
        for (
            stage_history,
            completed_at,
            total_steps,
            original_duration,
            duration,
            ad_strategy,
        ) in rows
    ]


def load_stage_rates(
    session: Any,
    *,
    max_samples_per_stage: int = HISTORY_SAMPLES_PER_STAGE,
    fetch_limit: int = HISTORY_JOB_FETCH_LIMIT,
) -> dict[str, dict[int, float]]:
    """Return cached per-pipeline median sec/min rates, refreshing on new completions."""
    watermark_row = (
        session.query(
            func.max(ProcessingJob.completed_at),
            func.count(ProcessingJob.id),
        )
        .filter(
            ProcessingJob.status == "completed",
            ProcessingJob.completed_at.isnot(None),
            ProcessingJob.stage_history.isnot(None),
        )
        .one()
    )
    watermark = (watermark_row[0], int(watermark_row[1] or 0))
    db_key = _cache_key_for_session(session)

    with _RATE_CACHE_LOCK:
        cached = _RATE_CACHE.get(db_key)
        if cached is not None and cached[0] == watermark:
            return cached[1]

    samples = _fetch_completed_job_samples(session, fetch_limit=fetch_limit)
    rates = build_stage_rates_by_pipeline(
        samples, max_samples_per_stage=max_samples_per_stage
    )
    with _RATE_CACHE_LOCK:
        _RATE_CACHE[db_key] = (watermark, rates)
    return rates


def _load_active_job_inputs(session: Any) -> list[JobEstimateInput]:
    rows = (
        session.query(
            ProcessingJob.id,
            ProcessingJob.status,
            ProcessingJob.current_step,
            ProcessingJob.total_steps,
            ProcessingJob.stage_history,
            ProcessingJob.created_at,
            ProcessingJob.started_at,
            Post.original_duration_seconds,
            Post.duration,
            Feed.ad_detection_strategy,
        )
        .outerjoin(Post, ProcessingJob.post_guid == Post.guid)
        .outerjoin(Feed, Post.feed_id == Feed.id)
        .filter(ProcessingJob.status.in_(ACTIVE_JOB_STATUSES))
        .all()
    )
    return [
        JobEstimateInput(
            job_id=job_id,
            status=status,
            current_step=current_step,
            total_steps=total_steps,
            stage_history=stage_history if isinstance(stage_history, list) else None,
            created_at=created_at,
            started_at=started_at,
            duration_seconds=_effective_duration_seconds(original_duration, duration),
            pipeline=infer_pipeline(
                ad_strategy,
                stage_history if isinstance(stage_history, list) else None,
                total_steps,
            ),
        )
        for (
            job_id,
            status,
            current_step,
            total_steps,
            stage_history,
            created_at,
            started_at,
            original_duration,
            duration,
            ad_strategy,
        ) in rows
    ]


def compute_active_job_estimates(
    session: Any,
    *,
    now: datetime | None = None,
) -> dict[str, JobEstimate]:
    """Compute per-job estimates for all active jobs in the DB."""
    active_inputs = _load_active_job_inputs(session)
    if not active_inputs:
        return {}
    stage_rates = load_stage_rates(session)
    return estimate_queue(active_inputs, stage_rates, now=now)


def enrich_jobs_with_estimates(
    jobs: list[dict[str, Any]],
    session: Any,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Attach estimate fields to serialized job dicts without mutating inputs.

    Active jobs receive their queue-aware estimate computed across ALL active
    DB rows (even if ``jobs`` was paginated with ``limit``). Terminal jobs
    receive ``None`` for all estimate fields so the schema stays uniform.
    """
    if not jobs:
        return []

    has_active = any(entry.get("status") in ACTIVE_JOB_STATUSES for entry in jobs)
    estimates = compute_active_job_estimates(session, now=now) if has_active else {}

    enriched: list[dict[str, Any]] = []
    for entry in jobs:
        job_id = entry.get("job_id")
        if (
            entry.get("status") in ACTIVE_JOB_STATUSES
            and isinstance(job_id, str)
            and job_id in estimates
        ):
            enriched.append({**entry, **estimates[job_id].to_fields()})
        else:
            enriched.append({**entry, **EMPTY_ESTIMATE_FIELDS})
    return enriched
