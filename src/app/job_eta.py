"""Time estimates and queue ETAs for podcast processing jobs.

Computes per-stage processing rates (seconds of work per minute of episode
audio) from recent completed jobs' ``stage_history`` and combines them with the
worker's actual dequeue order to produce per-job time estimates and queue ETAs.

Worker model:
    ``JobsManager`` runs a single worker thread guarded by
    ``_global_processing_lock`` and dequeues pending jobs strictly FIFO by
    ``created_at ASC`` (see ``dequeue_job_action`` in
    ``app/writer/actions/jobs.py``). ``estimate_queue`` defaults to
    ``worker_count=1`` and orders pending jobs by ``(-priority, created_at,
    job_id)``, which reduces to exact ``created_at ASC`` when all pending jobs
    share the same priority while also honoring explicit priority ordering if
    provided.
"""

from __future__ import annotations

import heapq
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from app.models import Post, ProcessingJob

EstimateBasis = Literal["history", "fallback"]

ACTIVE_JOB_STATUSES: frozenset[str] = frozenset({"pending", "running"})

# Rolling window of recent completed samples used per stage.
HISTORY_SAMPLES_PER_STAGE = 50
# Fetch more completed rows than HISTORY_SAMPLES_PER_STAGE so jobs missing
# stage_history or duration don't starve the median.
HISTORY_JOB_FETCH_LIMIT = 250

# Fixed-seconds fallback per stage when there is no history for that stage or
# when the target episode has no known duration.
DEFAULT_STAGE_SECONDS: dict[int, float] = {
    1: 15.0,  # Downloading episode
    2: 90.0,  # Transcribing audio / reading or resolving chapters
    3: 45.0,  # Identifying ads / filtering or generating chapters
    4: 30.0,  # Processing audio
    5: 15.0,  # Generating chapters (LLM pipeline optional step 5)
}
DEFAULT_UNKNOWN_STAGE_SECONDS = 20.0

# Minimum predicted duration for a single stage when derived from history.
MIN_STAGE_SECONDS = 1.0
# Floor for a running stage's remaining time when elapsed time exceeds its
# estimate so remaining time stays small and positive, never negative.
MIN_RUNNING_REMAINING_SECONDS = 5.0

# JobsManager runs a single sequential processing worker.
DEFAULT_WORKER_COUNT = 1

_COMPLETION_STEP_PREFIX = "processing complete"


@dataclass(frozen=True)
class CompletedJobSample:
    stage_history: list[dict[str, Any]] | None
    completed_at: datetime | None
    duration_seconds: float | None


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
    priority: int = 0


@dataclass(frozen=True)
class JobEstimate:
    estimated_total_seconds: float
    estimated_remaining_seconds: float
    eta_at: str
    estimate_basis: EstimateBasis

    def to_fields(self) -> dict[str, Any]:
        return {
            "estimated_total_seconds": self.estimated_total_seconds,
            "estimated_remaining_seconds": self.estimated_remaining_seconds,
            "eta_at": self.eta_at,
            "estimate_basis": self.estimate_basis,
        }


@dataclass(frozen=True)
class QueueEtaSummary:
    total_remaining_seconds: float
    eta_at: str | None
    estimate_basis: EstimateBasis | None
    active_jobs: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_remaining_seconds": self.total_remaining_seconds,
            "eta_at": self.eta_at,
            "estimate_basis": self.estimate_basis,
            "active_jobs": self.active_jobs,
        }


EMPTY_ESTIMATE_FIELDS: dict[str, None] = {
    "estimated_total_seconds": None,
    "estimated_remaining_seconds": None,
    "eta_at": None,
    "estimate_basis": None,
}


def _utc_now_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _normalize_utc_naive(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(UTC).replace(tzinfo=None)
        return value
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
        if parsed.tzinfo is not None:
            return parsed.astimezone(UTC).replace(tzinfo=None)
        return parsed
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


def _is_completion_marker(entry: Mapping[str, Any]) -> bool:
    step_name = entry.get("step_name")
    if not isinstance(step_name, str):
        return False
    return step_name.strip().lower().startswith(_COMPLETION_STEP_PREFIX)


def extract_stage_durations(
    stage_history: Sequence[Mapping[str, Any]] | None,
    completed_at: datetime | str | None,
) -> dict[int, float]:
    """Compute per-stage durations in seconds from a completed job's history.

    Mirrors ``computeStageDurationMs`` in ``frontend/src/utils/jobStageDurations.ts``:
    uses the latest entry for each stage (``step >= 1``), ending at the next
    history entry's ``started_at`` or ``completed_at`` for the final entry.
    Excludes step 0 (Queued) and zero-duration completion markers.
    """
    if not stage_history:
        return {}

    completed_dt = _normalize_utc_naive(completed_at)
    latest_index_by_step: dict[int, int] = {}
    for idx, entry in enumerate(stage_history):
        if not isinstance(entry, Mapping):
            continue
        raw_step = entry.get("step")
        if isinstance(raw_step, bool) or not isinstance(raw_step, int):
            continue
        if raw_step < 1:
            continue
        latest_index_by_step[raw_step] = idx

    durations: dict[int, float] = {}
    for step, idx in latest_index_by_step.items():
        entry = stage_history[idx]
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
            if _is_completion_marker(entry):
                continue
            end_dt = completed_dt
        if end_dt is None:
            continue
        elapsed = (end_dt - start_dt).total_seconds()
        if elapsed > 0:
            durations[step] = elapsed

    return durations


def build_stage_rates(
    samples: Iterable[CompletedJobSample],
    *,
    max_samples_per_stage: int = HISTORY_SAMPLES_PER_STAGE,
) -> dict[int, float]:
    """Return median processing seconds per minute of episode audio per stage.

    ``samples`` should be ordered newest-first so each stage uses at most the
    most recent ``max_samples_per_stage`` observations.
    """
    rates_by_step: dict[int, list[float]] = {}
    for sample in samples:
        if sample.duration_seconds is None or sample.duration_seconds <= 0:
            continue
        audio_minutes = sample.duration_seconds / 60.0
        stage_durations = extract_stage_durations(
            sample.stage_history, sample.completed_at
        )
        for step, seconds in stage_durations.items():
            bucket = rates_by_step.setdefault(step, [])
            if len(bucket) < max_samples_per_stage:
                bucket.append(seconds / audio_minutes)

    return {
        step: float(statistics.median(values))
        for step, values in rates_by_step.items()
        if values
    }


def _stage_started_at(
    stage_history: Sequence[Mapping[str, Any]] | None,
    step: int,
    fallback_started_at: datetime | None,
) -> datetime | None:
    if stage_history:
        for entry in reversed(stage_history):
            if not isinstance(entry, Mapping):
                continue
            raw_step = entry.get("step")
            if isinstance(raw_step, int) and not isinstance(raw_step, bool):
                if raw_step == step:
                    parsed = _normalize_utc_naive(entry.get("started_at"))
                    if parsed is not None:
                        return parsed
    return fallback_started_at


def estimate_single_job(
    job: JobEstimateInput,
    stage_rates: Mapping[int, float],
    *,
    now: datetime | None = None,
) -> tuple[float, float, EstimateBasis]:
    """Return ``(estimated_total_seconds, estimated_remaining_seconds, basis)``."""
    now_dt = _normalize_utc_naive(now) or _utc_now_naive()
    current_step = int(job.current_step or 0)
    total_steps = max(int(job.total_steps or 4), current_step, 1)
    stages = list(range(1, total_steps + 1))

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
            stage_estimates[step] = DEFAULT_STAGE_SECONDS.get(
                step, DEFAULT_UNKNOWN_STAGE_SECONDS
            )

    basis: EstimateBasis = (
        "history"
        if (audio_minutes is not None and history_stages_used > 0)
        else "fallback"
    )
    total_seconds = sum(stage_estimates.values())

    if job.status == "running":
        if current_step <= 0:
            started_dt = _normalize_utc_naive(job.started_at)
            elapsed = (
                max(0.0, (now_dt - started_dt).total_seconds())
                if started_dt is not None
                else 0.0
            )
            remaining_seconds = max(
                MIN_RUNNING_REMAINING_SECONDS, total_seconds - elapsed
            )
        else:
            stage_start = _stage_started_at(
                job.stage_history,
                current_step,
                _normalize_utc_naive(job.started_at),
            )
            elapsed = (
                max(0.0, (now_dt - stage_start).total_seconds())
                if stage_start is not None
                else 0.0
            )
            current_est = stage_estimates.get(
                current_step,
                DEFAULT_STAGE_SECONDS.get(current_step, DEFAULT_UNKNOWN_STAGE_SECONDS),
            )
            current_remaining = max(
                MIN_RUNNING_REMAINING_SECONDS, current_est - elapsed
            )
            future_remaining = sum(
                stage_estimates[s] for s in stages if s > current_step
            )
            remaining_seconds = current_remaining + future_remaining
    else:
        remaining_seconds = total_seconds

    return round(total_seconds, 1), round(remaining_seconds, 1), basis


def estimate_queue(
    jobs: Sequence[JobEstimateInput],
    stage_rates: Mapping[int, float],
    *,
    now: datetime | None = None,
    worker_count: int = DEFAULT_WORKER_COUNT,
) -> tuple[dict[str, JobEstimate], QueueEtaSummary]:
    """Compute per-job estimates and cumulative queue ETAs for active jobs.

    Running jobs occupy worker slots immediately; pending jobs are scheduled in
    worker-pickup order: highest ``priority`` first, then oldest ``created_at``
    first (FIFO), breaking ties by ``job_id``.
    """
    now_dt = _normalize_utc_naive(now) or _utc_now_naive()
    slots = max(1, int(worker_count))

    running_jobs = [j for j in jobs if j.status == "running"]
    pending_jobs = [j for j in jobs if j.status == "pending"]

    if not running_jobs and not pending_jobs:
        return (
            {},
            QueueEtaSummary(
                total_remaining_seconds=0.0,
                eta_at=None,
                estimate_basis=None,
                active_jobs=0,
            ),
        )

    estimates: dict[str, JobEstimate] = {}
    running_offsets: list[float] = []

    for job in running_jobs:
        total_sec, remaining_sec, basis = estimate_single_job(
            job, stage_rates, now=now_dt
        )
        eta_dt = now_dt + timedelta(seconds=round(remaining_sec))
        estimates[job.job_id] = JobEstimate(
            estimated_total_seconds=total_sec,
            estimated_remaining_seconds=remaining_sec,
            eta_at=_format_utc_iso(eta_dt),
            estimate_basis=basis,
        )
        running_offsets.append(remaining_sec)

    # Worker slots free up as running jobs finish. If more jobs are running
    # than `slots`, a slot only opens once the excess finishes.
    running_offsets.sort()
    if len(running_offsets) < slots:
        worker_free: list[float] = [0.0] * (slots - len(running_offsets)) + list(
            running_offsets
        )
    else:
        worker_free = list(running_offsets[-slots:])
    heapq.heapify(worker_free)

    ordered_pending = sorted(
        pending_jobs,
        key=lambda j: (
            -int(j.priority),
            _normalize_utc_naive(j.created_at) or datetime.max,
            j.job_id,
        ),
    )

    for job in ordered_pending:
        total_sec, _remaining_sec, basis = estimate_single_job(
            job, stage_rates, now=now_dt
        )
        start_offset = heapq.heappop(worker_free)
        finish_offset = start_offset + total_sec
        heapq.heappush(worker_free, finish_offset)
        eta_dt = now_dt + timedelta(seconds=round(finish_offset))
        estimates[job.job_id] = JobEstimate(
            estimated_total_seconds=total_sec,
            estimated_remaining_seconds=total_sec,
            eta_at=_format_utc_iso(eta_dt),
            estimate_basis=basis,
        )

    makespan = round(max(worker_free), 1)
    summary_eta = _format_utc_iso(now_dt + timedelta(seconds=round(makespan)))
    summary_basis: EstimateBasis = (
        "history"
        if all(est.estimate_basis == "history" for est in estimates.values())
        else "fallback"
    )
    summary = QueueEtaSummary(
        total_remaining_seconds=makespan,
        eta_at=summary_eta,
        estimate_basis=summary_basis,
        active_jobs=len(estimates),
    )
    return estimates, summary


def load_stage_rates(
    session: Any,
    *,
    max_samples_per_stage: int = HISTORY_SAMPLES_PER_STAGE,
    fetch_limit: int = HISTORY_JOB_FETCH_LIMIT,
) -> dict[int, float]:
    """Query recent completed jobs and build median per-stage sec/min rates."""
    rows = (
        session.query(
            ProcessingJob.stage_history,
            ProcessingJob.completed_at,
            Post.original_duration_seconds,
            Post.duration,
        )
        .outerjoin(Post, ProcessingJob.post_guid == Post.guid)
        .filter(
            ProcessingJob.status == "completed",
            ProcessingJob.completed_at.isnot(None),
            ProcessingJob.stage_history.isnot(None),
        )
        .order_by(ProcessingJob.completed_at.desc())
        .limit(fetch_limit)
        .all()
    )
    samples = [
        CompletedJobSample(
            stage_history=stage_history if isinstance(stage_history, list) else None,
            completed_at=completed_at,
            duration_seconds=_effective_duration_seconds(original_duration, duration),
        )
        for stage_history, completed_at, original_duration, duration in rows
    ]
    return build_stage_rates(samples, max_samples_per_stage=max_samples_per_stage)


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
        )
        .outerjoin(Post, ProcessingJob.post_guid == Post.guid)
        .filter(ProcessingJob.status.in_(ACTIVE_JOB_STATUSES))
        .all()
    )
    inputs: list[JobEstimateInput] = []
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
    ) in rows:
        inputs.append(
            JobEstimateInput(
                job_id=job_id,
                status=status,
                current_step=current_step,
                total_steps=total_steps,
                stage_history=(
                    stage_history if isinstance(stage_history, list) else None
                ),
                created_at=created_at,
                started_at=started_at,
                duration_seconds=_effective_duration_seconds(
                    original_duration, duration
                ),
                # All pending jobs share equal dequeue priority in JobsManager
                # (strict FIFO by created_at ASC).
                priority=0,
            )
        )
    return inputs


def compute_active_job_estimates(
    session: Any,
    *,
    now: datetime | None = None,
    worker_count: int = DEFAULT_WORKER_COUNT,
) -> tuple[dict[str, JobEstimate], QueueEtaSummary]:
    """Compute per-job estimates and queue summary for all active jobs in DB."""
    active_inputs = _load_active_job_inputs(session)
    if not active_inputs:
        return (
            {},
            QueueEtaSummary(
                total_remaining_seconds=0.0,
                eta_at=None,
                estimate_basis=None,
                active_jobs=0,
            ),
        )
    stage_rates = load_stage_rates(session)
    return estimate_queue(
        active_inputs, stage_rates, now=now, worker_count=worker_count
    )


def compute_queue_eta_summary(
    session: Any,
    *,
    now: datetime | None = None,
    worker_count: int = DEFAULT_WORKER_COUNT,
) -> dict[str, Any]:
    """Return the JSON-ready queue ETA summary for ``/api/job-manager/status``."""
    _, summary = compute_active_job_estimates(
        session, now=now, worker_count=worker_count
    )
    return summary.to_dict()


def _input_from_job_dict(entry: Mapping[str, Any]) -> JobEstimateInput:
    raw_history = entry.get("stage_history")
    return JobEstimateInput(
        job_id=str(entry.get("job_id") or ""),
        status=str(entry.get("status") or ""),
        current_step=entry.get("step"),
        total_steps=entry.get("total_steps"),
        stage_history=raw_history if isinstance(raw_history, list) else None,
        created_at=_normalize_utc_naive(entry.get("created_at")),
        started_at=_normalize_utc_naive(entry.get("started_at")),
        duration_seconds=None,
        priority=0,
    )


def enrich_jobs_with_estimates(
    jobs: list[dict[str, Any]],
    session: Any,
    *,
    now: datetime | None = None,
    worker_count: int = DEFAULT_WORKER_COUNT,
) -> list[dict[str, Any]]:
    """Attach estimate fields to serialized job dicts without mutating inputs.

    Active jobs receive their queue-aware estimate computed across ALL active
    DB rows (even if ``jobs`` was paginated with ``limit``). Terminal jobs
    receive ``None`` for all four estimate fields so the schema stays uniform.
    """
    if not jobs:
        return []

    has_active = any(entry.get("status") in ACTIVE_JOB_STATUSES for entry in jobs)
    estimates: dict[str, JobEstimate] = {}
    if has_active:
        estimates, _ = compute_active_job_estimates(
            session, now=now, worker_count=worker_count
        )
        # If an active dict wasn't backed by a DB row (e.g. a mocked sidecar
        # response in tests), still compute a fallback estimate for it.
        missing_active = [
            _input_from_job_dict(entry)
            for entry in jobs
            if entry.get("status") in ACTIVE_JOB_STATUSES
            and entry.get("job_id") not in estimates
        ]
        if missing_active:
            stage_rates = load_stage_rates(session)
            fallback_estimates, _ = estimate_queue(
                missing_active, stage_rates, now=now, worker_count=worker_count
            )
            estimates = {**estimates, **fallback_estimates}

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
