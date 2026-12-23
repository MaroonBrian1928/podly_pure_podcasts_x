import logging

import flask
from flask import Blueprint, current_app, request
from flask.typing import ResponseReturnValue

from app.auth.guards import require_admin
from app.extensions import db
from app.job_eta import enrich_jobs_with_estimates
from app.jobs_manager import get_jobs_manager
from app.jobs_manager_run_service import (
    build_run_status_snapshot,
    count_failed_jobs_queue,
    list_failed_jobs_queue,
    normalize_cutoff_timestamp,
)
from app.post_cleanup import cleanup_processed_posts, count_cleanup_candidates
from app.runtime_config import config as runtime_config
from shared.processing_paths import get_instance_dir
from shared.rust_sidecar import (
    try_count_failed_jobs,
    try_get_jobs_manager_status,
    try_list_active_jobs,
    try_list_all_jobs,
    try_list_failed_jobs,
)

logger = logging.getLogger("global_logger")


jobs_bp = Blueprint("jobs", __name__)


def _bulk_cutoff(payload: object) -> tuple[str | None, str | None]:
    if not isinstance(payload, dict):
        raise ValueError("before_at or before_job_id is required")
    before_at = payload.get("before_at")
    before_job_id = payload.get("before_job_id")
    if before_job_id is not None:
        if not isinstance(before_job_id, str):
            raise ValueError("before_job_id must be a string")
        before_job_id = before_job_id.strip() or None
    if before_at is not None:
        before_at = normalize_cutoff_timestamp(before_at)
    if before_at is None and before_job_id is None:
        raise ValueError("before_at or before_job_id is required")
    return before_at, before_job_id


@jobs_bp.route("/api/jobs/active", methods=["GET"])
def api_list_active_jobs() -> ResponseReturnValue:
    try:
        limit = int(request.args.get("limit", "100"))
    except ValueError:
        limit = 100
    rust_result = try_list_active_jobs(
        db_path=get_instance_dir() / "sqlite3.db",
        limit=limit,
    )
    jobs = (
        rust_result
        if rust_result is not None
        else get_jobs_manager().list_active_jobs(limit=limit)
    )
    return flask.jsonify(
        jobs
        if rust_result is not None
        else enrich_jobs_with_estimates(jobs, db.session)
    )


@jobs_bp.route("/api/jobs/all", methods=["GET"])
def api_list_all_jobs() -> ResponseReturnValue:
    try:
        limit = int(request.args.get("limit", "100"))
    except ValueError:
        limit = 100
    rust_result = try_list_all_jobs(
        db_path=get_instance_dir() / "sqlite3.db",
        limit=limit,
    )
    jobs = (
        rust_result
        if rust_result is not None
        else get_jobs_manager().list_all_jobs_detailed(limit=limit)
    )
    return flask.jsonify(
        jobs
        if rust_result is not None
        else enrich_jobs_with_estimates(jobs, db.session)
    )


@jobs_bp.route("/api/job-manager/status", methods=["GET"])
def api_job_manager_status() -> ResponseReturnValue:
    # Prefer the Rust read-only path: it opens its own sqlite connection in a
    # short-lived subprocess so it doesn't touch the Flask writer's pool.
    # Falls back to the Python aggregation when the sidecar is disabled or
    # errors out.
    rust_payload = try_get_jobs_manager_status(
        db_path=get_instance_dir() / "sqlite3.db"
    )
    if rust_payload is not None:
        return flask.jsonify(rust_payload)
    run_snapshot = build_run_status_snapshot(db.session)
    return flask.jsonify({"run": run_snapshot})


@jobs_bp.route("/api/jobs/failed/count", methods=["GET"])
def api_count_failed_jobs() -> ResponseReturnValue:
    _, error_response = require_admin("view failed jobs")
    if error_response:
        return error_response

    rust_result = try_count_failed_jobs(db_path=get_instance_dir() / "sqlite3.db")
    if rust_result is not None:
        return flask.jsonify(rust_result)
    return flask.jsonify({"count": count_failed_jobs_queue(db.session)})


@jobs_bp.route("/api/jobs/failed", methods=["GET"])
def api_list_failed_jobs() -> ResponseReturnValue:
    _, error_response = require_admin("view failed jobs")
    if error_response:
        return error_response

    try:
        limit = int(request.args.get("limit", "50"))
    except ValueError:
        limit = 50
    try:
        offset = int(request.args.get("offset", "0"))
    except ValueError:
        offset = 0

    limit = max(1, min(limit, 200))
    offset = max(0, offset)

    rust_result = try_list_failed_jobs(
        db_path=get_instance_dir() / "sqlite3.db",
        limit=limit,
        offset=offset,
    )
    if rust_result is not None:
        return flask.jsonify(rust_result)
    result = list_failed_jobs_queue(db.session, limit=limit, offset=offset)
    return flask.jsonify(result)


@jobs_bp.route("/api/jobs/<string:job_id>/dismiss", methods=["POST"])
def api_dismiss_failed_job(job_id: str) -> ResponseReturnValue:
    _, error_response = require_admin("dismiss failed jobs")
    if error_response:
        return error_response

    try:
        result = get_jobs_manager().dismiss_failed_job(job_id)
        if result.get("status") == "dismissed":
            status_code = 200
        elif result.get("error_code") == "NOT_FOUND":
            status_code = 404
        else:
            status_code = 400
        db.session.expire_all()
        return flask.jsonify(result), status_code
    except Exception as e:  # noqa: BLE001
        logger.error("Failed to dismiss job %s: %s", job_id, e)
        return (
            flask.jsonify(
                {
                    "status": "error",
                    "error_code": "DISMISS_FAILED",
                    "message": f"Failed to dismiss job: {e!s}",
                }
            ),
            500,
        )


@jobs_bp.route("/api/jobs/<string:job_id>/retry", methods=["POST"])
def api_retry_failed_job(job_id: str) -> ResponseReturnValue:
    """Retry one failed job. A retry that starts nothing is still a 200."""
    user, error_response = require_admin("retry failed jobs")
    if error_response:
        return error_response

    user_id = getattr(user, "id", None)
    result = get_jobs_manager().retry_failed_job(
        job_id,
        requested_by_user_id=user_id,
        billing_user_id=user_id,
    )
    db.session.expire_all()
    status_code = 404 if result.get("error_code") == "NOT_FOUND" else 200
    return flask.jsonify(result), status_code


@jobs_bp.route("/api/jobs/failed/dismiss-all", methods=["POST"])
def api_dismiss_all_failed_jobs() -> ResponseReturnValue:
    _, error_response = require_admin("dismiss failed jobs")
    if error_response:
        return error_response

    payload = request.get_json(silent=True)
    try:
        before_at, before_job_id = _bulk_cutoff(payload)
        result = get_jobs_manager().dismiss_all_failed_jobs(
            before_at=before_at,
            before_job_id=before_job_id,
        )
        db.session.expire_all()
        return flask.jsonify(result), 200
    except ValueError as e:
        return (
            flask.jsonify(
                {
                    "status": "error",
                    "error_code": "INVALID_CUTOFF",
                    "message": str(e),
                }
            ),
            400,
        )
    except Exception as e:  # noqa: BLE001
        logger.error("Failed to dismiss all failed jobs: %s", e)
        return (
            flask.jsonify(
                {
                    "status": "error",
                    "error_code": "DISMISS_ALL_FAILED",
                    "message": f"Failed to dismiss failed jobs: {e!s}",
                }
            ),
            500,
        )


@jobs_bp.route("/api/jobs/failed/retry-all", methods=["POST"])
def api_retry_all_failed_jobs() -> ResponseReturnValue:
    user, error_response = require_admin("retry failed jobs")
    if error_response:
        return error_response

    payload = request.get_json(silent=True)
    raw_limit = payload.get("limit") if isinstance(payload, dict) else None
    try:
        limit = int(raw_limit) if raw_limit is not None else 100
    except TypeError, ValueError:
        limit = 100

    user_id = getattr(user, "id", None)
    try:
        before_at, before_job_id = _bulk_cutoff(payload)
        result = get_jobs_manager().retry_all_failed_jobs(
            requested_by_user_id=user_id,
            billing_user_id=user_id,
            before_at=before_at,
            before_job_id=before_job_id,
            limit=limit,
        )
        db.session.expire_all()
        return flask.jsonify(result), 200
    except ValueError as e:
        return (
            flask.jsonify(
                {
                    "status": "error",
                    "error_code": "INVALID_CUTOFF",
                    "message": str(e),
                }
            ),
            400,
        )
    except Exception as e:  # noqa: BLE001
        logger.error("Failed to retry all failed jobs: %s", e)
        return (
            flask.jsonify(
                {
                    "status": "error",
                    "error_code": "RETRY_ALL_FAILED",
                    "message": f"Failed to retry failed jobs: {e!s}",
                }
            ),
            500,
        )


@jobs_bp.route("/api/jobs/<string:job_id>/cancel", methods=["POST"])
def api_cancel_job(job_id: str) -> ResponseReturnValue:
    try:
        result = get_jobs_manager().cancel_job(job_id)
        status_code = (
            200
            if result.get("status") == "cancelled"
            else (404 if result.get("error_code") == "NOT_FOUND" else 400)
        )

        db.session.expire_all()

        return flask.jsonify(result), status_code
    except Exception as e:  # noqa: BLE001
        logger.error(f"Failed to cancel job {job_id}: {e}")
        return (
            flask.jsonify(
                {
                    "status": "error",
                    "error_code": "CANCEL_FAILED",
                    "message": f"Failed to cancel job: {e!s}",
                }
            ),
            500,
        )


@jobs_bp.route("/api/jobs/cancel-queued", methods=["POST"])
def api_cancel_queued_jobs() -> ResponseReturnValue:
    try:
        result = get_jobs_manager().cancel_queued_jobs()
        db.session.expire_all()
        return flask.jsonify(result), 200
    except Exception as e:  # noqa: BLE001
        logger.error("Failed to cancel queued jobs: %s", e)
        return (
            flask.jsonify(
                {
                    "status": "error",
                    "error_code": "CANCEL_QUEUED_FAILED",
                    "message": f"Failed to cancel queued jobs: {e!s}",
                }
            ),
            500,
        )


@jobs_bp.route("/api/jobs/cleanup/preview", methods=["GET"])
def api_cleanup_preview() -> ResponseReturnValue:
    _, error_response = require_admin("preview cleanup candidates")
    if error_response:
        return error_response

    # Allow override via query param for testing
    retention_override = request.args.get("retention_days", type=int)
    retention = (
        retention_override
        if retention_override is not None
        else getattr(runtime_config, "post_cleanup_retention_days", None)
    )
    count, cutoff = count_cleanup_candidates(retention)
    return flask.jsonify(
        {
            "count": count,
            "retention_days": retention,
            "cutoff_utc": cutoff.isoformat() if cutoff else None,
        }
    )


@jobs_bp.route("/api/jobs/cleanup/run", methods=["POST"])
def api_run_cleanup() -> ResponseReturnValue:
    _, error_response = require_admin("run cleanup job")
    if error_response:
        return error_response

    # Allow override via query param for testing
    retention_override = request.args.get("retention_days", type=int)
    retention = (
        retention_override
        if retention_override is not None
        else getattr(runtime_config, "post_cleanup_retention_days", None)
    )

    # In developer mode, allow retention_days=0 for testing
    # In production, require retention_days > 0
    developer_mode = current_app.config.get("developer_mode", False)

    if retention is None or (retention <= 0 and not developer_mode):
        return flask.jsonify(
            {
                "status": "disabled",
                "message": "Cleanup is disabled because retention_days <= 0.",
            }
        )

    try:
        removed = cleanup_processed_posts(retention)
        remaining, cutoff = count_cleanup_candidates(retention)
    except Exception as exc:
        logger.error("Manual cleanup failed: %s", exc, exc_info=True)
        return (
            flask.jsonify(
                {
                    "status": "error",
                    "message": "Cleanup job failed. Check server logs for details.",
                }
            ),
            500,
        )

    return flask.jsonify(
        {
            "status": "ok",
            "removed_posts": removed,
            "remaining_candidates": remaining,
            "retention_days": retention,
            "cutoff_utc": cutoff.isoformat() if cutoff else None,
        }
    )
