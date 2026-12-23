"""Cleanup job for pruning processed posts and associated artifacts."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from flask import current_app
from sqlalchemy import func
from sqlalchemy.orm import Query, load_only

from app.db_guard import db_guard, reset_session
from app.extensions import db, scheduler
from app.models import Post, ProcessingJob
from app.runtime_config import config as runtime_config
from app.writer.client import writer_client
from shared import defaults as DEFAULTS

logger = logging.getLogger("global_logger")


def _get_most_recent_posts_per_feed(
    posts: Sequence[Post], latest_completed: dict[str, datetime | None]
) -> set[str]:
    """Return GUIDs of the most recent post for each feed.

    For feeds with multiple posts in the candidate list, returns only the
    most recent one (determined by latest completion timestamp or file mtime).
    These posts should never be cleaned up to ensure each feed has at least
    one processed episode available.
    """
    if not posts:
        return set()

    # Group by feed and find most recent per feed
    feed_posts: dict[int, tuple[str, datetime | None, int]] = {}

    for post in posts:
        timestamp = _get_post_timestamp(post, latest_completed)

        if post.feed_id not in feed_posts:
            feed_posts[post.feed_id] = (post.guid, timestamp, post.id)
        else:
            _, current_timestamp, current_id = feed_posts[post.feed_id]
            if timestamp and current_timestamp:
                if timestamp > current_timestamp or (
                    timestamp == current_timestamp and post.id > current_id
                ):
                    feed_posts[post.feed_id] = (post.guid, timestamp, post.id)
            elif timestamp:
                feed_posts[post.feed_id] = (post.guid, timestamp, post.id)

    return {guid for guid, _, _ in feed_posts.values()}


def _get_post_timestamp(
    post: Post, latest_completed: dict[str, datetime | None]
) -> datetime | None:
    """Get the most recent timestamp for a post (file or job completion)."""
    file_timestamp = _get_processed_file_timestamp(post)
    job_timestamp = latest_completed.get(post.guid)

    if file_timestamp and job_timestamp:
        return max(file_timestamp, job_timestamp)
    return file_timestamp or job_timestamp


def _build_cleanup_query(
    retention_days: int | None,
) -> tuple[Query[Post] | None, datetime | None]:
    """Construct the base query for posts eligible for cleanup."""
    if retention_days is None:
        return None, None

    # In developer mode, allow retention_days=0 for testing (cutoff = now)
    # In production, require retention_days > 0
    developer_mode = current_app.config.get("developer_mode", False)
    if retention_days <= 0 and not developer_mode:
        return None, None

    cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=retention_days)

    active_jobs_exists = (
        db.session.query(ProcessingJob.id)
        .filter(ProcessingJob.post_guid == Post.guid)
        .filter(ProcessingJob.status.in_(["pending", "running"]))
        .exists()
    )

    # Retention scans only need artifact paths and identity metadata. In particular,
    # never deserialize the potentially large word-timestamp JSON for every post.
    posts_query = Post.query.options(
        load_only(
            Post.id,
            Post.guid,
            Post.feed_id,
            Post.title,
            Post.processed_audio_path,
            Post.unprocessed_audio_path,
        )
    ).filter(Post.processed_audio_path.isnot(None), ~active_jobs_exists)

    return posts_query, cutoff


def count_cleanup_candidates(
    retention_days: int | None,
) -> tuple[int, datetime | None]:
    """Return how many posts would currently be removed along with the cutoff."""
    posts_query, cutoff = _build_cleanup_query(retention_days)
    if posts_query is None or cutoff is None:
        return 0, None

    posts = posts_query.all()
    post_guids = [post.guid for post in posts]
    latest_completed = _load_latest_completed_map(post_guids)
    most_recent_per_feed = _get_most_recent_posts_per_feed(posts, latest_completed)

    count = sum(
        1
        for post in posts
        if post.guid not in most_recent_per_feed
        and _processed_timestamp_before_cutoff(post, cutoff, latest_completed)
    )
    return count, cutoff


def cleanup_processed_posts(retention_days: int | None) -> int:
    """Prune processed posts older than the retention window.

    Posts qualify when their processed audio artifact (or, if missing, the
    latest completed job) is older than the retention window. The most recent
    post for each feed is always preserved, even if older than the retention
    window, to ensure each feed has at least one processed episode available.
    Eligible posts are un-whitelisted, artifacts are removed, and dependent
    rows are deleted, but the post row is retained to prevent reprocessing.
    Returns the number of posts that were cleaned. Callers must ensure an
    application context is active.
    """
    with db_guard("cleanup_processed_posts", db.session, logger):
        posts_query, cutoff = _build_cleanup_query(retention_days)
        if posts_query is None or cutoff is None:
            return 0

        posts: Sequence[Post] = posts_query.all()
        post_guids = [post.guid for post in posts]
        latest_completed = _load_latest_completed_map(post_guids)
        most_recent_per_feed = _get_most_recent_posts_per_feed(posts, latest_completed)

        if not posts:
            return 0

        removed_posts = 0

        for post in posts:
            # Always preserve the most recent post for each feed
            if post.guid in most_recent_per_feed:
                continue

            if not _processed_timestamp_before_cutoff(post, cutoff, latest_completed):
                continue

            removed_posts += 1
            logger.info(
                "Cleanup removing post '%s' (guid=%s) completed before %s",
                post.title,
                post.guid,
                cutoff.isoformat(),
            )
            _remove_associated_files(post)
            try:
                writer_client.action(
                    "cleanup_processed_post_files_only", {"post_id": post.id}, wait=True
                )
            except Exception as exc:
                logger.error(
                    "Cleanup failed for post %s (guid=%s): %s",
                    post.id,
                    post.guid,
                    exc,
                    exc_info=True,
                )

        logger.info(
            "Cleanup job removed %s posts",
            removed_posts,
        )
        return removed_posts


def _load_latest_job_status_map(
    post_guids: Sequence[str],
) -> dict[str, str]:
    """Return the status of the latest ProcessingJob per post_guid.

    ``skipped`` jobs did no work, so they don't count as the latest one.
    """
    if not post_guids:
        return {}

    rows = (
        db.session.query(
            ProcessingJob.post_guid,
            ProcessingJob.status,
            ProcessingJob.created_at,
            ProcessingJob.id,
        )
        .filter(
            ProcessingJob.post_guid.in_(post_guids),
            ProcessingJob.status != "skipped",
        )
        .order_by(
            ProcessingJob.post_guid.asc(),
            ProcessingJob.created_at.desc(),
            ProcessingJob.id.desc(),
        )
        .all()
    )
    latest: dict[str, str] = {}
    for post_guid, status, _created_at, _job_id in rows:
        if post_guid not in latest:
            latest[post_guid] = status
    return latest


def cleanup_original_audio(retention_days: int | None) -> int:
    """Delete retained original audio files for completed episodes.

    When ``retention_days > 0``, removes originals whose latest completed job
    finished more than ``retention_days`` ago (the processed file's time counts
    only when no completion time is recorded). When ``retention_days`` is ``None`` or
    ``<= 0``, removes any leftover kept originals of completed episodes.
    Never touches originals of posts whose latest job, ignoring ``skipped``
    ones, is not ``completed`` or that have any active
    (``pending``/``running``) job. Clears ``unprocessed_audio_path`` in the
    same writer action without touching processed audio or re-queueing anything.
    """
    with db_guard("cleanup_original_audio", db.session, logger):
        cutoff: datetime | None = None
        if retention_days is not None and retention_days > 0:
            cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(
                days=retention_days
            )

        active_jobs_exists = (
            db.session.query(ProcessingJob.id)
            .filter(ProcessingJob.post_guid == Post.guid)
            .filter(ProcessingJob.status.in_(["pending", "running"]))
            .exists()
        )

        posts: Sequence[Post] = (
            Post.query.options(
                load_only(
                    Post.id,
                    Post.guid,
                    Post.feed_id,
                    Post.title,
                    Post.processed_audio_path,
                    Post.unprocessed_audio_path,
                )
            )
            .filter(
                Post.unprocessed_audio_path.isnot(None),
                ~active_jobs_exists,
            )
            .all()
        )
        if not posts:
            return 0

        post_guids = [post.guid for post in posts]
        latest_statuses = _load_latest_job_status_map(post_guids)
        latest_completed = (
            _load_latest_completed_map(post_guids, completed_only=True)
            if cutoff is not None
            else {}
        )

        cleaned_originals = 0
        for post in posts:
            if latest_statuses.get(post.guid) != "completed":
                continue
            if cutoff is not None:
                completed_at = latest_completed.get(
                    post.guid
                ) or _get_processed_file_timestamp(post)
                if completed_at is None or completed_at >= cutoff:
                    continue

            try:
                result = writer_client.action(
                    "cleanup_original_audio_only", {"post_id": post.id}, wait=True
                )
                if not result or not result.success:
                    raise RuntimeError(
                        getattr(result, "error", "Writer action returned failure")
                    )
            except Exception as exc:
                logger.error(
                    "Original audio cleanup failed for post %s (guid=%s): %s",
                    post.id,
                    post.guid,
                    exc,
                    exc_info=True,
                )
                continue

            cleaned_originals += 1
            logger.info(
                "Cleanup removed original audio for post '%s' (guid=%s)%s",
                post.title,
                post.guid,
                f" completed before {cutoff.isoformat()}" if cutoff is not None else "",
            )

        logger.info(
            "Original audio cleanup removed %s original file(s)",
            cleaned_originals,
        )
        return cleaned_originals


def scheduled_cleanup_processed_posts() -> None:
    """Entry-point for APScheduler."""
    retention = getattr(
        runtime_config,
        "post_cleanup_retention_days",
        DEFAULTS.APP_POST_CLEANUP_RETENTION_DAYS,
    )
    original_retention = getattr(
        runtime_config,
        "original_audio_retention_days",
        DEFAULTS.APP_ORIGINAL_AUDIO_RETENTION_DAYS,
    )
    if scheduler.app is None:
        logger.warning("Cleanup skipped: scheduler has no associated app.")
        return

    try:
        with scheduler.app.app_context():
            if retention is not None and retention > 0:
                cleanup_processed_posts(retention)
            cleanup_original_audio(original_retention)
    except Exception as exc:
        logger.error("Scheduled cleanup failed: %s", exc, exc_info=True)
        reset_session(db.session, logger, "scheduled_cleanup_processed_posts", exc)


def _remove_associated_files(post: Post) -> None:
    """Delete processed and unprocessed audio files for a post."""
    for path_str in [post.unprocessed_audio_path, post.processed_audio_path]:
        if not path_str:
            continue
        try:
            file_path = Path(path_str)
        except Exception:  # noqa: BLE001
            logger.warning("Cleanup: invalid path for post %s: %s", post.guid, path_str)
            continue
        if not file_path.exists():
            continue
        try:
            file_path.unlink()
            logger.info("Cleanup deleted file: %s", file_path)
        except OSError as exc:
            logger.warning("Cleanup unable to delete %s: %s", file_path, exc)


def _load_latest_completed_map(
    post_guids: Sequence[str], *, completed_only: bool = False
) -> dict[str, datetime | None]:
    """Latest ``completed_at`` per guid; failed and skipped jobs have one too."""
    if not post_guids:
        return {}

    query = db.session.query(
        ProcessingJob.post_guid,
        func.max(ProcessingJob.completed_at),
    ).filter(ProcessingJob.post_guid.in_(post_guids))
    if completed_only:
        query = query.filter(ProcessingJob.status == "completed")
    return dict(query.group_by(ProcessingJob.post_guid).all())


def _processed_timestamp_before_cutoff(
    post: Post, cutoff: datetime, latest_completed: dict[str, datetime | None]
) -> bool:
    file_timestamp = _get_processed_file_timestamp(post)
    job_timestamp = latest_completed.get(post.guid)

    candidate: datetime | None
    if file_timestamp and job_timestamp:
        candidate = min(file_timestamp, job_timestamp)
    else:
        candidate = file_timestamp or job_timestamp

    return bool(candidate and candidate < cutoff)


def _get_processed_file_timestamp(post: Post) -> datetime | None:
    if not post.processed_audio_path:
        return None

    try:
        file_path = Path(post.processed_audio_path)
    except Exception:  # noqa: BLE001
        logger.warning(
            "Cleanup: invalid processed path for post %s: %s",
            post.guid,
            post.processed_audio_path,
        )
        return None

    if not file_path.exists():
        return None

    try:
        mtime = file_path.stat().st_mtime
    except OSError as exc:
        logger.warning("Cleanup: unable to stat processed file %s: %s", file_path, exc)
        return None

    return datetime.fromtimestamp(mtime, tz=UTC).replace(tzinfo=None)
