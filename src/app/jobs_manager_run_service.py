"""Helpers for managing the singleton JobsManagerRun row."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import func, text

from app.models import JobsManagerRun, ProcessingJob

logger = logging.getLogger("writer")

SINGLETON_RUN_ID = "jobs-manager-singleton"


def _session_get(session: Any, ident: str) -> JobsManagerRun | None:
    """Get a JobsManagerRun by id from a session-like object.

    Accepts both modern Session objects that implement .get(model, id)
    and older SQLAlchemy session objects where .query(...).get(id) is used.
    Returns None if not found.
    """
    getter = getattr(session, "get", None)
    if callable(getter):
        return cast(JobsManagerRun | None, getter(JobsManagerRun, ident))
    # Fallback for older SQLAlchemy versions
    return cast(JobsManagerRun | None, session.query(JobsManagerRun).get(ident))


def _build_context_payload(
    trigger: str, context: dict[str, object] | None, updated_at: datetime
) -> dict[str, object]:
    payload: dict[str, object] = {}
    if context:
        payload.update(context)
    payload["last_trigger"] = trigger
    payload["last_trigger_at"] = updated_at.isoformat()
    return payload


def get_or_create_singleton_run(
    session: Any, trigger: str, context: dict[str, object] | None = None
) -> JobsManagerRun:
    """Return the singleton run, creating it if necessary."""
    now = datetime.now(UTC).replace(tzinfo=None)
    run = _session_get(session, SINGLETON_RUN_ID)
    if run:
        run.trigger = trigger
        run.context_json = _build_context_payload(trigger, context, now)
        run.updated_at = now
        if not run.started_at:
            run.started_at = now
        if not run.counters_reset_at:
            run.counters_reset_at = run.started_at or now
        session.flush()
        return run

    run = JobsManagerRun(
        id=SINGLETON_RUN_ID,
        status="running",
        trigger=trigger,
        started_at=now,
        counters_reset_at=now,
        created_at=now,
        updated_at=now,
        context_json=_build_context_payload(trigger, context, now),
    )
    session.add(run)
    session.flush()
    return run


def ensure_active_run(
    session: Any, trigger: str, context: dict[str, object] | None = None
) -> JobsManagerRun:
    """Return the singleton run, ensuring it exists and is up to date."""
    return get_or_create_singleton_run(session, trigger, context)


def get_active_run(session: Any) -> JobsManagerRun | None:
    """Return the singleton run if it exists."""
    return _session_get(session, SINGLETON_RUN_ID)


def recalculate_run_counts(session: Any) -> JobsManagerRun | None:
    """
    Recompute aggregate counters for the singleton run.

    When no jobs remain in the system the counters are reset to zero so the UI
    reflects an idle manager.
    """
    run = get_active_run(session)
    if not run:
        return None

    cutoff = run.counters_reset_at
    # The linter incorrectly flags func.count as not callable.
    query = session.query(
        ProcessingJob.status,
        func.count(ProcessingJob.id),
    ).filter(ProcessingJob.jobs_manager_run_id == run.id)
    if cutoff:
        query = query.filter(ProcessingJob.created_at >= cutoff)
    counts = dict(query.group_by(ProcessingJob.status).all())

    logger.debug(
        "[WRITER] recalculate_run_counts: run_id=%s counts=%s",
        getattr(run, "id", None),
        counts,
    )

    now = datetime.now(UTC).replace(tzinfo=None)
    queued = counts.get("pending", 0) + counts.get("queued", 0)
    running = counts.get("running", 0)
    completed = counts.get("completed", 0)
    failed = counts.get("failed", 0) + counts.get("cancelled", 0)
    skipped = counts.get("skipped", 0)
    total_jobs = sum(counts.values())

    has_active_work = (queued + running) > 0

    if has_active_work:
        run.total_jobs = total_jobs
        run.queued_jobs = queued
        run.running_jobs = running
        run.completed_jobs = completed
        run.failed_jobs = failed
        if hasattr(run, "skipped_jobs"):
            run.skipped_jobs = skipped
        run.updated_at = now
        if run.running_jobs > 0:
            run.status = "running"
        else:
            run.status = "pending"
        if not run.started_at:
            run.started_at = now
        if not run.counters_reset_at:
            run.counters_reset_at = run.started_at or now
        run.completed_at = None
    else:
        run.status = "pending"
        run.completed_at = now
        run.started_at = None
        run.total_jobs = 0
        run.queued_jobs = 0
        run.running_jobs = 0
        run.completed_jobs = 0
        run.failed_jobs = 0
        if hasattr(run, "skipped_jobs"):
            run.skipped_jobs = 0
        run.updated_at = now
        run.counters_reset_at = now

    session.flush()
    return run


def serialize_run(run: JobsManagerRun) -> dict[str, object]:
    """Return a JSON-serialisable representation of a run."""
    progress_denom = max(run.total_jobs or 0, 1)
    progress_percentage = (
        ((run.completed_jobs + getattr(run, "skipped_jobs", 0)) / progress_denom)
        * 100.0
        if run.total_jobs
        else 0.0
    )

    return {
        "id": run.id,
        "status": run.status,
        "trigger": run.trigger,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
        "updated_at": run.updated_at.isoformat() if run.updated_at else None,
        "total_jobs": run.total_jobs,
        "queued_jobs": run.queued_jobs,
        "running_jobs": run.running_jobs,
        "completed_jobs": run.completed_jobs,
        "failed_jobs": run.failed_jobs,
        "skipped_jobs": getattr(run, "skipped_jobs", 0),
        "context": run.context_json,
        "counters_reset_at": (
            run.counters_reset_at.isoformat() if run.counters_reset_at else None
        ),
        "progress_percentage": round(progress_percentage, 2),
    }


def build_run_status_snapshot(session: Any) -> dict[str, object] | None:
    """
    Return a fresh, non-persisted snapshot of the current run counters.

    This mirrors recalculate_run_counts but does not mutate or flush the
    JobsManagerRun row, making it safe for high-frequency polling without
    competing for SQLite write locks.
    """
    run = get_active_run(session)
    if not run:
        return None

    cutoff = run.counters_reset_at
    query = session.query(
        ProcessingJob.status,
        func.count(ProcessingJob.id),
    ).filter(ProcessingJob.jobs_manager_run_id == run.id)
    if cutoff:
        query = query.filter(ProcessingJob.created_at >= cutoff)
    counts = dict(query.group_by(ProcessingJob.status).all())

    queued = counts.get("pending", 0) + counts.get("queued", 0)
    running = counts.get("running", 0)
    completed = counts.get("completed", 0)
    failed = counts.get("failed", 0) + counts.get("cancelled", 0)
    skipped = counts.get("skipped", 0)
    total_jobs = sum(counts.values())

    has_active_work = (queued + running) > 0
    status = run.status
    if has_active_work:
        status = "running" if running > 0 else "pending"
    else:
        status = "pending"

    progress_denom = max(total_jobs or 0, 1)
    progress_percentage = (
        ((completed + skipped) / progress_denom) * 100.0 if total_jobs else 0.0
    )

    return {
        "id": run.id,
        "status": status,
        "trigger": run.trigger,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
        "updated_at": run.updated_at.isoformat() if run.updated_at else None,
        "total_jobs": total_jobs,
        "queued_jobs": queued,
        "running_jobs": running,
        "completed_jobs": completed,
        "failed_jobs": failed,
        "skipped_jobs": skipped,
        "context": run.context_json,
        "counters_reset_at": (
            run.counters_reset_at.isoformat() if run.counters_reset_at else None
        ),
        "progress_percentage": round(progress_percentage, 2),
    }


_FAILED_QUEUE_COUNT_SQL = text(
    """
    WITH ranked_jobs AS (
        SELECT
            pj.id,
            pj.post_guid,
            pj.status,
            pj.dismissed_at,
            ROW_NUMBER() OVER (
                PARTITION BY pj.post_guid
                ORDER BY pj.created_at DESC, pj.id DESC
            ) AS rn
        FROM processing_job pj
    )
    SELECT COUNT(*)
    FROM ranked_jobs rj
    WHERE rj.rn = 1
      AND rj.status = 'failed'
      AND rj.dismissed_at IS NULL
      AND EXISTS (
          SELECT 1
          FROM post p
          WHERE p.guid = rj.post_guid
            AND p.whitelisted = 1
      )
    """
)

_FAILED_QUEUE_LIST_SQL = text(
    """
    WITH ranked_jobs AS (
        SELECT
            pj.id,
            pj.post_guid,
            pj.status,
            pj.current_step,
            pj.step_name,
            pj.total_steps,
            pj.progress_percentage,
            pj.created_at,
            pj.started_at,
            pj.completed_at,
            pj.error_message,
            pj.dismissed_at,
            ROW_NUMBER() OVER (
                PARTITION BY pj.post_guid
                ORDER BY pj.created_at DESC, pj.id DESC
            ) AS rn,
            COUNT(*) OVER (PARTITION BY pj.post_guid) AS attempt_count
        FROM processing_job pj
    ),
    queue_jobs AS (
        SELECT
            rj.*,
            (
                SELECT p.id
                FROM post p
                WHERE p.guid = rj.post_guid
                  AND p.whitelisted = 1
                ORDER BY p.id ASC
                LIMIT 1
            ) AS matched_post_id
        FROM ranked_jobs rj
        WHERE rj.rn = 1
          AND rj.status = 'failed'
          AND rj.dismissed_at IS NULL
    )
    SELECT
        qj.id,
        qj.post_guid,
        p.id AS post_id,
        p.title AS post_title,
        p.feed_id,
        f.title AS feed_title,
        qj.status,
        qj.current_step,
        qj.step_name,
        qj.total_steps,
        qj.progress_percentage,
        qj.created_at,
        qj.started_at,
        qj.completed_at,
        strftime('%Y-%m-%d %H:%M:%S', COALESCE(qj.completed_at, qj.started_at, qj.created_at)) || '.' ||
        substr(CASE WHEN instr(COALESCE(qj.completed_at, qj.started_at, qj.created_at), '.') > 0
            THEN substr(COALESCE(qj.completed_at, qj.started_at, qj.created_at), instr(COALESCE(qj.completed_at, qj.started_at, qj.created_at), '.') + 1)
            ELSE '' END || '000000', 1, 6) AS failed_at,
        qj.error_message,
        qj.attempt_count
    FROM queue_jobs qj
    INNER JOIN post p ON p.id = qj.matched_post_id
    LEFT JOIN feed f ON f.id = p.feed_id
    ORDER BY failed_at DESC, qj.id DESC
    LIMIT :limit OFFSET :offset
    """
)


def _sql_datetime_to_iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):
        iso = value if "T" in value else value.replace(" ", "T", 1)
        return iso.removesuffix(".000000")
    return str(value)


def _normalize_cutoff_timestamp(raw: str) -> str:
    if not isinstance(raw, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z?",
        raw.strip(),
    ):
        raise ValueError(
            "before_at must be a full timestamp (YYYY-MM-DD HH:MM:SS[.ffffff])"
        )
    try:
        parsed = datetime.fromisoformat(raw.strip().removesuffix("Z"))
    except ValueError as exc:
        raise ValueError("before_at must be a valid timestamp") from exc
    return parsed.strftime("%Y-%m-%d %H:%M:%S.%f")


_FAILED_AT_VALUE = "COALESCE(pj.completed_at, pj.started_at, pj.created_at)"
_NORM_FAILED_AT_SQL = f"""
strftime('%Y-%m-%d %H:%M:%S', {_FAILED_AT_VALUE}) || '.' ||
substr(CASE WHEN instr({_FAILED_AT_VALUE}, '.') > 0
    THEN substr({_FAILED_AT_VALUE}, instr({_FAILED_AT_VALUE}, '.') + 1)
    ELSE '' END || '000000', 1, 6)
"""


def select_failed_queue_post_guids_for_retry(
    session: Any,
    *,
    limit: int = 100,
    before_at: str | None = None,
    before_job_id: str | None = None,
    exclude_post_guids: set[str] | None = None,
) -> tuple[list[str], int]:
    """Return ``(post_guids, total_matching)`` in the failed queue up to a cutoff.

    At most ``limit`` (clamped 1..=100) post GUIDs are returned, newest first,
    so bulk retry stays bounded inside a single HTTP request.
    """
    clamped_limit = max(1, min(int(limit), 100))
    cutoff_job_id = before_job_id.strip() if isinstance(before_job_id, str) else None
    if cutoff_job_id == "":
        cutoff_job_id = None

    cutoff_ts: str | None = None
    if before_at is not None:
        cutoff_ts = _normalize_cutoff_timestamp(before_at)
    elif cutoff_job_id is not None:
        row = session.execute(
            text(
                "SELECT COALESCE(completed_at, started_at, created_at) "
                "FROM processing_job WHERE id = :job_id"
            ),
            {"job_id": cutoff_job_id},
        ).first()
        if row is None or row[0] is None:
            return [], 0
        stored_at = str(row[0])
        cutoff_ts = _normalize_cutoff_timestamp(
            f"{stored_at} 00:00:00" if len(stored_at) == 10 else stored_at
        )

    cutoff_clause = ""
    bind: dict[str, Any] = {"limit": clamped_limit}
    if cutoff_ts is not None:
        bind["cutoff_ts"] = cutoff_ts
        if cutoff_job_id is not None:
            bind["cutoff_job_id"] = cutoff_job_id
            cutoff_clause = (
                " AND (rj.norm_failed_at < :cutoff_ts "
                "OR (rj.norm_failed_at = :cutoff_ts AND rj.id <= :cutoff_job_id))"
            )
        else:
            cutoff_clause = " AND rj.norm_failed_at <= :cutoff_ts"

    excluded_clause = ""
    if exclude_post_guids:
        placeholders = []
        for index, guid in enumerate(sorted(exclude_post_guids)):
            key = f"excluded_{index}"
            bind[key] = guid
            placeholders.append(f":{key}")
        excluded_clause = f" AND rj.post_guid NOT IN ({', '.join(placeholders)})"

    base_cte = f"""
        WITH ranked_jobs AS (
            SELECT
                pj.id,
                pj.post_guid,
                pj.status,
                pj.dismissed_at,
                {_NORM_FAILED_AT_SQL} AS norm_failed_at,
                ROW_NUMBER() OVER (
                    PARTITION BY pj.post_guid
                    ORDER BY pj.created_at DESC, pj.id DESC
                ) AS rn
            FROM processing_job pj
        ),
        matching AS (
            SELECT rj.id, rj.post_guid, rj.norm_failed_at
            FROM ranked_jobs rj
            WHERE rj.rn = 1
              AND rj.status = 'failed'
              AND rj.dismissed_at IS NULL
              AND EXISTS (
                  SELECT 1
                  FROM post p
                  WHERE p.guid = rj.post_guid
                    AND p.whitelisted = 1
              )
              {cutoff_clause}
              {excluded_clause}
        )
    """
    total_matching = int(
        session.execute(
            text(f"{base_cte} SELECT COUNT(*) FROM matching"), bind
        ).scalar()
        or 0
    )
    if total_matching == 0:
        return [], 0
    rows = session.execute(
        text(
            f"{base_cte} SELECT post_guid FROM matching "
            "ORDER BY norm_failed_at DESC, id DESC LIMIT :limit"
        ),
        bind,
    ).all()
    return [row[0] for row in rows], total_matching


def count_failed_jobs_queue(session: Any) -> int:
    """Return the number of whitelisted episodes whose latest job failed and is undismissed."""
    result = session.execute(_FAILED_QUEUE_COUNT_SQL).scalar()
    return int(result or 0)


def list_failed_jobs_queue(
    session: Any,
    *,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Return a paginated dead-letter queue of latest undismissed failed jobs."""
    clamped_limit = max(1, min(int(limit), 200))
    clamped_offset = max(0, int(offset))
    total = count_failed_jobs_queue(session)
    rows = session.execute(
        _FAILED_QUEUE_LIST_SQL,
        {"limit": clamped_limit, "offset": clamped_offset},
    ).all()
    items: list[dict[str, Any]] = []
    for row in rows:
        items.append(
            {
                "job_id": row[0],
                "post_guid": row[1],
                "post_id": int(row[2]),
                "post_title": row[3],
                "feed_id": int(row[4]) if row[4] is not None else None,
                "feed_title": row[5],
                "status": row[6],
                "step": int(row[7]) if row[7] is not None else 0,
                "step_name": row[8],
                "total_steps": int(row[9]) if row[9] is not None else 4,
                "progress_percentage": float(row[10]) if row[10] is not None else 0.0,
                "created_at": _sql_datetime_to_iso(row[11]),
                "started_at": _sql_datetime_to_iso(row[12]),
                "completed_at": _sql_datetime_to_iso(row[13]),
                "failed_at": _sql_datetime_to_iso(row[14]),
                "error_message": row[15],
                "attempt_count": int(row[16]) if row[16] is not None else 1,
            }
        )
    return {
        "items": items,
        "total": total,
        "limit": clamped_limit,
        "offset": clamped_offset,
    }
