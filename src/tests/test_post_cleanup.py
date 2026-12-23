from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import event

from app.extensions import db
from app.models import (
    Feed,
    Identification,
    ModelCall,
    Post,
    ProcessingJob,
    TranscriptSegment,
)
from app.post_cleanup import cleanup_processed_posts, count_cleanup_candidates
from app.writer.client import writer_client


def _utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _set_file_mtime(path: Path, dt: datetime) -> None:
    """Set a file's mtime to match the given datetime.

    The cleanup code uses file mtime to determine which post is most recent
    per feed.  Without explicit mtimes every test file gets mtime ≈ now,
    making the 'most recent' selection non-deterministic.
    """
    ts = dt.timestamp()
    os.utime(path, (ts, ts))


def _create_feed() -> Feed:
    feed = Feed(
        title="Test Feed",
        description="desc",
        author="author",
        rss_url="https://example.com/feed.xml",
        image_url="https://example.com/image.png",
    )
    db.session.add(feed)
    db.session.commit()
    return feed


def _create_post(feed: Feed, guid: str, download_url: str) -> Post:
    post = Post(
        feed_id=feed.id,
        guid=guid,
        download_url=download_url,
        title=f"Episode {guid}",
        description="test",
        whitelisted=True,
    )
    db.session.add(post)
    db.session.commit()
    return post


def test_cleanup_removes_expired_posts(app, tmp_path) -> None:
    with app.app_context():
        feed = _create_feed()

        old_post = _create_post(feed, "old-guid", "https://example.com/old.mp3")
        recent_post = _create_post(
            feed, "recent-guid", "https://example.com/recent.mp3"
        )

        completed_at = _utc_now() - timedelta(days=10)
        recent_completed = _utc_now() - timedelta(days=2)

        old_processed = Path(tmp_path) / "old_processed.mp3"
        old_unprocessed = Path(tmp_path) / "old_unprocessed.mp3"
        old_processed.write_text("processed")
        old_unprocessed.write_text("unprocessed")
        _set_file_mtime(old_processed, completed_at)
        _set_file_mtime(old_unprocessed, completed_at)
        old_post.processed_audio_path = str(old_processed)
        old_post.unprocessed_audio_path = str(old_unprocessed)

        # Give recent post processed audio too so it's in the candidate list
        recent_processed = Path(tmp_path) / "recent_processed.mp3"
        recent_processed.write_text("processed")
        _set_file_mtime(recent_processed, recent_completed)
        recent_post.processed_audio_path = str(recent_processed)

        db.session.commit()
        db.session.add(
            ProcessingJob(
                id="job-old",
                post_guid=old_post.guid,
                status="completed",
                current_step=4,
                total_steps=4,
                progress_percentage=100.0,
                created_at=completed_at,
                started_at=completed_at,
                completed_at=completed_at,
            )
        )

        db.session.add(
            ProcessingJob(
                id="job-recent",
                post_guid=recent_post.guid,
                status="completed",
                current_step=4,
                total_steps=4,
                progress_percentage=100.0,
                created_at=recent_completed,
                started_at=recent_completed,
                completed_at=recent_completed,
            )
        )

        # Populate related tables for the old post to ensure cascading deletes
        model_call = ModelCall(
            post_id=old_post.id,
            first_segment_sequence_num=0,
            last_segment_sequence_num=0,
            model_name="test",
            prompt="prompt",
            response="resp",
            status="completed",
            timestamp=completed_at,
        )
        db.session.add(model_call)
        segment = TranscriptSegment(
            post_id=old_post.id,
            sequence_num=0,
            start_time=0.0,
            end_time=1.0,
            text="segment",
        )
        db.session.add(segment)
        db.session.flush()
        db.session.add(
            Identification(
                transcript_segment_id=segment.id,
                model_call_id=model_call.id,
                confidence=0.5,
                label="ad",
            )
        )

        db.session.commit()

        removed = cleanup_processed_posts(retention_days=5)

        assert removed == 1
        cleaned_old_post = Post.query.filter_by(guid="old-guid").first()
        assert cleaned_old_post is not None
        assert cleaned_old_post.whitelisted is False
        assert cleaned_old_post.processed_audio_path is None
        assert cleaned_old_post.unprocessed_audio_path is None
        assert Post.query.filter_by(guid="recent-guid").first() is not None
        # Processing metadata is now preserved for historical tracking
        assert ProcessingJob.query.filter_by(post_guid="old-guid").first() is not None
        assert Identification.query.count() == 1
        assert TranscriptSegment.query.count() == 1
        assert ModelCall.query.count() == 1
        # Audio files are still deleted
        assert not old_processed.exists()
        assert not old_unprocessed.exists()


def test_cleanup_skips_when_retention_disabled(app) -> None:
    with app.app_context():
        feed = _create_feed()
        post = _create_post(feed, "guid", "https://example.com/audio.mp3")
        completed_at = _utc_now() - timedelta(days=10)
        db.session.add(
            ProcessingJob(
                id="job-disable",
                post_guid=post.guid,
                status="completed",
                current_step=4,
                total_steps=4,
                progress_percentage=100.0,
                created_at=completed_at,
                started_at=completed_at,
                completed_at=completed_at,
            )
        )
        db.session.commit()

        removed = cleanup_processed_posts(retention_days=None)
        assert removed == 0
        assert Post.query.filter_by(guid="guid").first() is not None


def test_cleanup_includes_non_whitelisted_processed_posts(app, tmp_path) -> None:
    """Test that non-whitelisted posts can be cleaned if they're not the most recent."""
    with app.app_context():
        feed = _create_feed()

        # Create two non-whitelisted posts - only the older one should be cleaned
        old_post = _create_post(
            feed, "non-white-old", "https://example.com/nonwhite-old.mp3"
        )
        old_post.whitelisted = False
        old_post.release_date = _utc_now() - timedelta(days=15)
        old_completed = _utc_now() - timedelta(days=15)
        recent_completed = _utc_now() - timedelta(days=10)

        old_processed = tmp_path / "old_processed.mp3"
        old_processed.write_text("audio")
        _set_file_mtime(old_processed, old_completed)
        old_post.processed_audio_path = str(old_processed)

        recent_post = _create_post(
            feed, "non-white-recent", "https://example.com/nonwhite-recent.mp3"
        )
        recent_post.whitelisted = False
        recent_post.release_date = _utc_now() - timedelta(days=10)
        recent_processed = tmp_path / "recent_processed.mp3"
        recent_processed.write_text("audio")
        _set_file_mtime(recent_processed, recent_completed)
        recent_post.processed_audio_path = str(recent_processed)

        # Add old completed jobs so both posts qualify for cleanup by age
        db.session.add(
            ProcessingJob(
                id="job-non-white-old",
                post_guid=old_post.guid,
                status="completed",
                current_step=4,
                total_steps=4,
                progress_percentage=100.0,
                created_at=old_completed,
                started_at=old_completed,
                completed_at=old_completed,
            )
        )

        db.session.add(
            ProcessingJob(
                id="job-non-white-recent",
                post_guid=recent_post.guid,
                status="completed",
                current_step=4,
                total_steps=4,
                progress_percentage=100.0,
                created_at=recent_completed,
                started_at=recent_completed,
                completed_at=recent_completed,
            )
        )
        db.session.commit()

        # Both are older than 5 days, but only the old one should be cleaned
        # The recent one should be preserved as the most recent for the feed
        count, _ = count_cleanup_candidates(retention_days=5)
        assert count == 1  # Only the older post

        removed = cleanup_processed_posts(retention_days=5)
        assert removed == 1

        # Older post should be cleaned
        cleaned_post = Post.query.filter_by(guid="non-white-old").first()
        assert cleaned_post is not None
        assert cleaned_post.whitelisted is False
        assert cleaned_post.processed_audio_path is None
        assert cleaned_post.unprocessed_audio_path is None

        # Recent post should be preserved (most recent for feed)
        preserved_post = Post.query.filter_by(guid="non-white-recent").first()
        assert preserved_post is not None
        assert preserved_post.processed_audio_path is not None


def test_cleanup_skips_unprocessed_unwhitelisted_posts(app) -> None:
    with app.app_context():
        feed = _create_feed()
        post = _create_post(feed, "non-white-2", "https://example.com/nonwhite2.mp3")
        post.whitelisted = False
        post.release_date = _utc_now() - timedelta(days=10)
        db.session.commit()

        count, _ = count_cleanup_candidates(retention_days=5)
        assert count == 0

        removed = cleanup_processed_posts(retention_days=5)
        assert removed == 0
        assert Post.query.filter_by(guid="non-white-2").first() is not None


def test_cleanup_preserves_most_recent_post_per_feed(app, tmp_path) -> None:
    """Test that the most recent post for each feed is never cleaned up."""
    with app.app_context():
        feed = _create_feed()

        # Create multiple old posts for the same feed
        oldest_post = _create_post(feed, "oldest", "https://example.com/oldest.mp3")
        old_post = _create_post(feed, "old", "https://example.com/old.mp3")
        recent_post = _create_post(
            feed, "most-recent", "https://example.com/recent.mp3"
        )

        # All posts completed before retention window (10 days ago)
        oldest_completed = _utc_now() - timedelta(days=20)
        old_completed = _utc_now() - timedelta(days=15)
        recent_completed = _utc_now() - timedelta(days=10)

        # All posts have processed audio with mtimes matching job timestamps
        for idx, (post, completed_at) in enumerate(
            [
                (oldest_post, oldest_completed),
                (old_post, old_completed),
                (recent_post, recent_completed),
            ]
        ):
            processed = tmp_path / f"processed_{idx}.mp3"
            processed.write_text("audio")
            _set_file_mtime(processed, completed_at)
            post.processed_audio_path = str(processed)

        for post, completed_at in [
            (oldest_post, oldest_completed),
            (old_post, old_completed),
            (recent_post, recent_completed),
        ]:
            db.session.add(
                ProcessingJob(
                    id=f"job-{post.guid}",
                    post_guid=post.guid,
                    status="completed",
                    current_step=4,
                    total_steps=4,
                    progress_percentage=100.0,
                    created_at=completed_at,
                    started_at=completed_at,
                    completed_at=completed_at,
                )
            )

        db.session.commit()

        # With retention of 5 days, all 3 posts are technically expired
        # But the most recent one should be preserved
        count, _ = count_cleanup_candidates(retention_days=5)
        assert count == 2  # Only oldest and old should be candidates

        removed = cleanup_processed_posts(retention_days=5)
        assert removed == 2  # Only oldest and old should be removed

        # Most recent post should still exist with processed audio
        most_recent = Post.query.filter_by(guid="most-recent").first()
        assert most_recent is not None
        assert most_recent.processed_audio_path is not None

        # Older posts should be cleaned
        oldest = Post.query.filter_by(guid="oldest").first()
        old = Post.query.filter_by(guid="old").first()
        assert oldest is not None  # Post row preserved
        assert oldest.processed_audio_path is None  # But audio cleaned
        assert old is not None
        assert old.processed_audio_path is None


def test_cleanup_preserves_most_recent_across_multiple_feeds(app, tmp_path) -> None:
    """Test that each feed keeps its most recent post, even if old."""
    with app.app_context():
        feed1 = _create_feed()
        feed2 = Feed(
            title="Test Feed 2",
            description="desc",
            author="author",
            rss_url="https://example.com/feed2.xml",
            image_url="https://example.com/image2.png",
        )
        db.session.add(feed2)
        db.session.commit()

        # Feed 1: two old posts
        feed1_old = _create_post(feed1, "feed1-old", "https://example.com/f1old.mp3")
        feed1_recent = _create_post(
            feed1, "feed1-recent", "https://example.com/f1recent.mp3"
        )

        # Feed 2: two old posts
        feed2_old = _create_post(feed2, "feed2-old", "https://example.com/f2old.mp3")
        feed2_recent = _create_post(
            feed2, "feed2-recent", "https://example.com/f2recent.mp3"
        )

        old_completed = _utc_now() - timedelta(days=10)
        recent_completed = _utc_now() - timedelta(days=8)

        # All posts have processed audio with mtimes matching job timestamps
        for idx, (post, ts) in enumerate(
            [
                (feed1_old, old_completed),
                (feed1_recent, recent_completed),
                (feed2_old, old_completed),
                (feed2_recent, recent_completed),
            ]
        ):
            processed = tmp_path / f"processed_{idx}.mp3"
            processed.write_text("audio")
            _set_file_mtime(processed, ts)
            post.processed_audio_path = str(processed)

        # All completed 10+ days ago (before retention window)
        for post in [feed1_old, feed1_recent, feed2_old, feed2_recent]:
            completed_at = _utc_now() - timedelta(days=10)
            db.session.add(
                ProcessingJob(
                    id=f"job-{post.guid}",
                    post_guid=post.guid,
                    status="completed",
                    current_step=4,
                    total_steps=4,
                    progress_percentage=100.0,
                    created_at=completed_at,
                    started_at=completed_at,
                    completed_at=completed_at,
                )
            )

        # Make feed1_recent and feed2_recent actually more recent
        feed1_recent_job = (
            db.session.query(ProcessingJob).filter_by(post_guid="feed1-recent").first()
        )
        assert feed1_recent_job is not None
        feed1_recent_job.completed_at = recent_completed
        feed2_recent_job = (
            db.session.query(ProcessingJob).filter_by(post_guid="feed2-recent").first()
        )
        assert feed2_recent_job is not None
        feed2_recent_job.completed_at = recent_completed

        db.session.commit()

        # Should preserve one post per feed (2 total)
        count, _ = count_cleanup_candidates(retention_days=5)
        assert count == 2  # feed1-old and feed2-old

        removed = cleanup_processed_posts(retention_days=5)
        assert removed == 2

        # Most recent from each feed should be preserved
        f1_recent = Post.query.filter_by(guid="feed1-recent").first()
        f2_recent = Post.query.filter_by(guid="feed2-recent").first()
        assert f1_recent is not None
        assert f1_recent.processed_audio_path is not None
        assert f2_recent is not None
        assert f2_recent.processed_audio_path is not None

        # Older posts should be cleaned
        f1_old = Post.query.filter_by(guid="feed1-old").first()
        f2_old = Post.query.filter_by(guid="feed2-old").first()
        assert f1_old is not None
        assert f1_old.processed_audio_path is None
        assert f2_old is not None
        assert f2_old.processed_audio_path is None


def test_cleanup_tiebreaker_equal_timestamps(app, tmp_path) -> None:
    """When two posts have identical timestamps, the higher post.id wins."""
    with app.app_context():
        feed = _create_feed()

        first_post = _create_post(feed, "first", "https://example.com/first.mp3")
        second_post = _create_post(feed, "second", "https://example.com/second.mp3")
        assert second_post.id > first_post.id

        same_time = _utc_now() - timedelta(days=10)

        for idx, post in enumerate([first_post, second_post]):
            processed = tmp_path / f"tiebreak_{idx}.mp3"
            processed.write_text("audio")
            post.processed_audio_path = str(processed)

        for post in [first_post, second_post]:
            db.session.add(
                ProcessingJob(
                    id=f"job-{post.guid}",
                    post_guid=post.guid,
                    status="completed",
                    current_step=4,
                    total_steps=4,
                    progress_percentage=100.0,
                    created_at=same_time,
                    started_at=same_time,
                    completed_at=same_time,
                )
            )

        db.session.commit()

        count, _ = count_cleanup_candidates(retention_days=5)
        assert count == 1

        removed = cleanup_processed_posts(retention_days=5)
        assert removed == 1

        preserved = Post.query.filter_by(guid="second").first()
        assert preserved is not None
        assert preserved.processed_audio_path is not None

        cleaned = Post.query.filter_by(guid="first").first()
        assert cleaned is not None
        assert cleaned.processed_audio_path is None


def test_cleanup_with_single_old_post_per_feed(app, tmp_path) -> None:
    """Test that a feed with only one post keeps it, even if very old."""
    with app.app_context():
        feed = _create_feed()

        # Single post, very old (30 days)
        only_post = _create_post(feed, "only-post", "https://example.com/only.mp3")

        completed_at = _utc_now() - timedelta(days=30)

        processed = tmp_path / "processed.mp3"
        processed.write_text("audio")
        _set_file_mtime(processed, completed_at)
        only_post.processed_audio_path = str(processed)
        db.session.add(
            ProcessingJob(
                id="job-only",
                post_guid=only_post.guid,
                status="completed",
                current_step=4,
                total_steps=4,
                progress_percentage=100.0,
                created_at=completed_at,
                started_at=completed_at,
                completed_at=completed_at,
            )
        )
        db.session.commit()

        # Even with 5 day retention, this single post should be preserved
        count, _ = count_cleanup_candidates(retention_days=5)
        assert count == 0  # Nothing should be cleaned

        removed = cleanup_processed_posts(retention_days=5)
        assert removed == 0

        # Post should still have processed audio
        post_after = Post.query.filter_by(guid="only-post").first()
        assert post_after is not None
        assert post_after.processed_audio_path is not None


@pytest.mark.parametrize("execute_cleanup", [False, True])
def test_cleanup_scan_avoids_transcripts_and_duplicate_queries(
    app, tmp_path, monkeypatch, execute_cleanup
) -> None:
    """Both preview and scheduled cleanup scan metadata once, without large JSON."""
    with app.app_context():
        feed = _create_feed()
        paths = []
        for index, age in enumerate([20, 10]):
            post = _create_post(
                feed, f"scan-{index}", f"https://example.com/{index}.mp3"
            )
            path = tmp_path / f"scan-{index}.mp3"
            path.write_text("audio")
            _set_file_mtime(path, _utc_now() - timedelta(days=age))
            post.processed_audio_path = str(path)
            post.transcript_word_timestamps = [{"word": "unused", "start": 0.0}]
            paths.append(path)
        db.session.commit()
        db.session.expunge_all()

        writes = []
        monkeypatch.setattr(
            writer_client,
            "action",
            lambda action, params, wait: writes.append((action, params)),
        )
        statements = []

        def record_sql(_conn, _cursor, statement, _params, _context, _many):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement)

        event.listen(db.engine, "before_cursor_execute", record_sql)
        try:
            count = (
                cleanup_processed_posts(5)
                if execute_cleanup
                else count_cleanup_candidates(5)[0]
            )
        finally:
            event.remove(db.engine, "before_cursor_execute", record_sql)

        assert count == 1
        assert len(statements) == 2
        assert all("transcript_word_timestamps" not in sql for sql in statements)
        assert paths[1].exists()
        assert paths[0].exists() is not execute_cleanup
        assert len(writes) == int(execute_cleanup)
        if execute_cleanup:
            assert writes[0][0] == "cleanup_processed_post_files_only"


def test_cleanup_original_audio_removes_expired_originals_without_requeueing(
    app, tmp_path
) -> None:
    from app.post_cleanup import cleanup_original_audio

    with app.app_context():
        feed = _create_feed()

        old_post = _create_post(feed, "orig-old", "https://example.com/orig-old.mp3")
        recent_post = _create_post(
            feed, "orig-recent", "https://example.com/orig-recent.mp3"
        )

        old_time = _utc_now() - timedelta(days=5)
        recent_time = _utc_now() - timedelta(days=1)

        old_orig = tmp_path / "old_orig.mp3"
        old_proc = tmp_path / "old_proc.mp3"
        old_orig.write_text("old-orig")
        old_proc.write_text("old-proc")
        _set_file_mtime(old_proc, old_time)
        old_post.unprocessed_audio_path = str(old_orig)
        old_post.processed_audio_path = str(old_proc)

        recent_orig = tmp_path / "recent_orig.mp3"
        recent_proc = tmp_path / "recent_proc.mp3"
        recent_orig.write_text("recent-orig")
        recent_proc.write_text("recent-proc")
        _set_file_mtime(recent_proc, recent_time)
        recent_post.unprocessed_audio_path = str(recent_orig)
        recent_post.processed_audio_path = str(recent_proc)

        db.session.add_all(
            [
                ProcessingJob(
                    id="job-orig-old",
                    post_guid=old_post.guid,
                    status="completed",
                    current_step=4,
                    total_steps=4,
                    progress_percentage=100.0,
                    created_at=old_time,
                    started_at=old_time,
                    completed_at=old_time,
                ),
                ProcessingJob(
                    id="job-orig-recent",
                    post_guid=recent_post.guid,
                    status="completed",
                    current_step=4,
                    total_steps=4,
                    progress_percentage=100.0,
                    created_at=recent_time,
                    started_at=recent_time,
                    completed_at=recent_time,
                ),
            ]
        )
        db.session.commit()

        cleaned = cleanup_original_audio(3)
        assert cleaned == 1

        db.session.expire_all()
        old_post_refreshed = db.session.get(Post, old_post.id)
        recent_post_refreshed = db.session.get(Post, recent_post.id)
        old_job = db.session.get(ProcessingJob, "job-orig-old")

        assert old_post_refreshed is not None
        assert recent_post_refreshed is not None
        assert old_job is not None

        # Expired original removed and path cleared; processed file, whitelist, and job untouched.
        assert not old_orig.exists()
        assert old_proc.exists()
        assert old_post_refreshed.unprocessed_audio_path is None
        assert old_post_refreshed.processed_audio_path == str(old_proc)
        assert old_post_refreshed.whitelisted is True
        assert old_job.status == "completed"

        # Recent original preserved.
        assert recent_orig.exists()
        assert recent_post_refreshed.unprocessed_audio_path == str(recent_orig)


def test_episode_expiry_deletes_both_files_even_when_original_window_longer(
    app, tmp_path
) -> None:
    from app.post_cleanup import cleanup_original_audio

    with app.app_context():
        feed = _create_feed()
        old_post = _create_post(feed, "expiry-old", "https://example.com/exp-old.mp3")
        newest_post = _create_post(
            feed, "expiry-new", "https://example.com/exp-new.mp3"
        )

        old_time = _utc_now() - timedelta(days=5)
        new_time = _utc_now() - timedelta(days=1)

        old_orig = tmp_path / "exp_old_orig.mp3"
        old_proc = tmp_path / "exp_old_proc.mp3"
        old_orig.write_text("orig")
        old_proc.write_text("proc")
        _set_file_mtime(old_proc, old_time)
        old_post.unprocessed_audio_path = str(old_orig)
        old_post.processed_audio_path = str(old_proc)

        new_proc = tmp_path / "exp_new_proc.mp3"
        new_proc.write_text("proc")
        _set_file_mtime(new_proc, new_time)
        newest_post.processed_audio_path = str(new_proc)

        db.session.add_all(
            [
                ProcessingJob(
                    id="job-exp-old",
                    post_guid=old_post.guid,
                    status="completed",
                    created_at=old_time,
                    started_at=old_time,
                    completed_at=old_time,
                ),
                ProcessingJob(
                    id="job-exp-new",
                    post_guid=newest_post.guid,
                    status="completed",
                    created_at=new_time,
                    started_at=new_time,
                    completed_at=new_time,
                ),
            ]
        )
        db.session.commit()

        # Episode expiry window (3 days) is shorter than original retention (10 days).
        removed_posts = cleanup_processed_posts(3)
        cleaned_originals = cleanup_original_audio(10)

        assert removed_posts == 1
        assert cleaned_originals == 0
        assert not old_orig.exists()
        assert not old_proc.exists()
        db.session.expire_all()
        refreshed = db.session.get(Post, old_post.id)
        assert refreshed is not None
        assert refreshed.unprocessed_audio_path is None
        assert refreshed.processed_audio_path is None
        assert refreshed.whitelisted is False


@pytest.mark.parametrize("post_retention", [0, None])
def test_scheduled_cleanup_skips_post_expiry_in_dev_mode_when_post_retention_disabled(
    app, tmp_path, monkeypatch, post_retention
) -> None:
    """When only original retention > 0 and post_cleanup_retention_days is 0/None,
    scheduled cleanup must NOT call cleanup_processed_posts (which would wipe all
    processed episodes in developer_mode)."""
    from app import post_cleanup

    app.config["developer_mode"] = True
    monkeypatch.setattr(post_cleanup.scheduler, "app", app, raising=False)
    monkeypatch.setattr(
        post_cleanup.runtime_config, "post_cleanup_retention_days", post_retention
    )
    monkeypatch.setattr(post_cleanup.runtime_config, "original_audio_retention_days", 3)

    post_cleanup_calls: list[int | None] = []
    monkeypatch.setattr(
        post_cleanup,
        "cleanup_processed_posts",
        lambda days: post_cleanup_calls.append(days) or 0,
    )

    with app.app_context():
        feed = _create_feed()
        post = _create_post(
            feed, f"dev-mode-{post_retention}", "https://example.com/dev.mp3"
        )
        old_time = _utc_now() - timedelta(days=5)
        orig_path = tmp_path / f"dev_orig_{post_retention}.mp3"
        proc_path = tmp_path / f"dev_proc_{post_retention}.mp3"
        orig_path.write_text("orig")
        proc_path.write_text("proc")
        _set_file_mtime(proc_path, old_time)
        post.unprocessed_audio_path = str(orig_path)
        post.processed_audio_path = str(proc_path)
        db.session.add(
            ProcessingJob(
                id=f"job-dev-{post_retention}",
                post_guid=post.guid,
                status="completed",
                created_at=old_time,
                started_at=old_time,
                completed_at=old_time,
            )
        )
        db.session.commit()
        post_id = post.id

    post_cleanup.scheduled_cleanup_processed_posts()

    assert post_cleanup_calls == []
    assert not orig_path.exists()
    assert proc_path.exists()
    with app.app_context():
        refreshed = db.session.get(Post, post_id)
        assert refreshed is not None
        assert refreshed.unprocessed_audio_path is None
        assert refreshed.processed_audio_path == str(proc_path)


def test_cleanup_original_audio_at_zero_removes_only_completed_leftovers(
    app, tmp_path
) -> None:
    """When retention is 0, cleanup removes leftover kept originals of COMPLETED
    episodes (deleting file and clearing path in one writer action) and NEVER
    touches originals of failed, pending, or running jobs."""
    from app.post_cleanup import cleanup_original_audio

    with app.app_context():
        feed = _create_feed()
        now = _utc_now()

        cases = [
            ("completed", "comp-guid"),
            ("completed-no-processed", "comp-no-processed-guid"),
            ("failed", "fail-guid"),
            ("pending", "pend-guid"),
            ("running", "run-guid"),
        ]
        records: dict[str, tuple[int, Path, Path]] = {}
        for status, guid in cases:
            post = _create_post(feed, guid, f"https://example.com/{guid}.mp3")
            orig = tmp_path / f"{guid}_orig.mp3"
            proc = tmp_path / f"{guid}_proc.mp3"
            orig.write_text("orig")
            proc.write_text("proc")
            post.unprocessed_audio_path = str(orig)
            post.processed_audio_path = (
                None if status == "completed-no-processed" else str(proc)
            )
            db.session.add(
                ProcessingJob(
                    id=f"job-{guid}",
                    post_guid=post.guid,
                    status="completed"
                    if status == "completed-no-processed"
                    else status,
                    created_at=now,
                    started_at=now,
                    completed_at=now
                    if status in {"completed", "completed-no-processed", "failed"}
                    else None,
                )
            )
            db.session.flush()
            records[status] = (post.id, orig, proc)
        db.session.commit()

        cleaned = cleanup_original_audio(0)
        assert cleaned == 2

        db.session.expire_all()
        comp_id, comp_orig, comp_proc = records["completed"]
        comp_post = db.session.get(Post, comp_id)
        assert comp_post is not None
        assert not comp_orig.exists()
        assert comp_proc.exists()
        assert comp_post.unprocessed_audio_path is None
        assert comp_post.processed_audio_path == str(comp_proc)

        no_proc_id, no_proc_orig, _ = records["completed-no-processed"]
        no_proc_post = db.session.get(Post, no_proc_id)
        assert no_proc_post is not None
        assert not no_proc_orig.exists()
        assert no_proc_post.unprocessed_audio_path is None
        assert no_proc_post.processed_audio_path is None

        for status in ("failed", "pending", "running"):
            pid, orig, proc = records[status]
            post = db.session.get(Post, pid)
            assert post is not None
            assert orig.exists(), f"{status} job original must not be deleted"
            assert proc.exists()
            assert post.unprocessed_audio_path == str(orig), (
                f"{status} job path must not be cleared"
            )


@pytest.mark.parametrize(
    ("latest_real_status", "expected_cleaned"),
    [("completed", 1), ("failed", 0), ("cancelled", 0), ("running", 0)],
)
def test_cleanup_original_audio_ignores_later_skipped_job(
    app, tmp_path, latest_real_status, expected_cleaned
) -> None:
    from app.post_cleanup import cleanup_original_audio

    with app.app_context():
        post = _create_post(
            _create_feed(), "skipped-later", "https://example.com/s.mp3"
        )
        original = tmp_path / "original.mp3"
        original.write_text("orig")
        post.unprocessed_audio_path = str(original)
        now = _utc_now()
        for job_id, status, created_at in (
            ("job-real", latest_real_status, now - timedelta(hours=1)),
            ("job-skipped", "skipped", now),
        ):
            db.session.add(
                ProcessingJob(
                    id=job_id,
                    post_guid=post.guid,
                    status=status,
                    created_at=created_at,
                    completed_at=created_at,
                )
            )
        db.session.commit()

        assert cleanup_original_audio(0) == expected_cleaned
        assert original.exists() is (expected_cleaned == 0)


@pytest.mark.parametrize(
    ("jobs", "file_age_days", "expected_cleaned"),
    [
        # A restored file with an old mtime doesn't age a recent run.
        ([("completed", 1)], 30, 0),
        # Only completed jobs count.
        ([("completed", 5), ("skipped", 0)], 0, 1),
        # Without a completion time the file's own time decides.
        ([("completed", None)], 30, 1),
        ([("completed", None)], 1, 0),
    ],
)
def test_original_retention_counts_from_the_latest_completed_job(
    app,
    tmp_path,
    jobs: list[tuple[str, int | None]],
    file_age_days: int,
    expected_cleaned: int,
) -> None:
    from app.post_cleanup import cleanup_original_audio

    with app.app_context():
        post = _create_post(_create_feed(), "retention", "https://example.com/r.mp3")
        original = tmp_path / "original.mp3"
        processed = tmp_path / "processed.mp3"
        original.write_text("orig")
        processed.write_text("proc")
        now = _utc_now()
        _set_file_mtime(processed, now - timedelta(days=file_age_days))
        post.unprocessed_audio_path = str(original)
        post.processed_audio_path = str(processed)
        for n, (status, age) in enumerate(jobs):
            finished = now - timedelta(days=age) if age is not None else None
            db.session.add(
                ProcessingJob(
                    id=f"job-{n}",
                    post_guid=post.guid,
                    status=status,
                    created_at=finished or now,
                    completed_at=finished,
                )
            )
        db.session.commit()

        assert cleanup_original_audio(3) == expected_cleaned
        assert original.exists() is (expected_cleaned == 0)
        assert processed.exists()
