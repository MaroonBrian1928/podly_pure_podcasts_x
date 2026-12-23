"""Idle, resumable remote voiceprint backfill for already processed episodes."""

from __future__ import annotations

import fcntl
import json
import logging
import math
import os
import tempfile
import time
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sqlalchemy import exists

from app.extensions import db
from app.models import Feed, Post, ProcessingJob, SpeakerVoiceprint, TranscriptSegment
from app.routes.post_stats_utils import merge_time_windows
from app.runtime_config import config as runtime_config
from app.writer.actions.voiceprints import time_ms
from app.writer.client import writer_client
from podcast_processor.transcribe import OpenAIWhisperTranscriber
from podcast_processor.voiceprints import (
    canonical_space,
    encode_embedding_b64,
    feed_voiceprints_enabled,
    run_matching_for_post,
)
from shared.config import RemoteWhisperConfig

logger = logging.getLogger("global_logger")


def map_stored_segments(
    segments: Sequence[Any], removed: Sequence[tuple[float, float]], *, original: bool
) -> list[tuple[float, float, str]]:
    """Map original transcript times to the audio sent to the remote server."""
    from app.routes.post_stats_utils import (
        map_time_to_edited_timeline,
        subtract_removed_windows,
    )

    cuts = merge_time_windows(list(removed), gap_seconds=0.0)
    result: list[tuple[float, float, str]] = []
    for seg in segments:
        label = str(seg.speaker_label or "").strip()
        start, end = float(seg.start_time), float(seg.end_time)
        if (
            not label
            or not math.isfinite(start)
            or not math.isfinite(end)
            or end <= start
        ):
            continue
        if original:
            result.append((start, end, label))
            continue
        # A turn that intersects a cut can belong to mixed content; discard it.
        pieces = subtract_removed_windows((start, end), cuts)
        if len(pieces) != 1 or pieces[0] != (start, end):
            continue
        mapped_start = map_time_to_edited_timeline(start, cuts)
        mapped_end = map_time_to_edited_timeline(end, cuts)
        if mapped_end > mapped_start:
            result.append((round(mapped_start, 3), round(mapped_end, 3), label))
    return result


def align_speakers(
    stored: Sequence[tuple[float, float, str]],
    remote: Sequence[Any],
    embedding_labels: set[str],
) -> dict[str, tuple[str, float]]:
    """Assign remote labels to stored labels using unambiguous time overlap."""
    overlap: dict[tuple[str, str], float] = defaultdict(float)
    for seg in remote:
        remote_label = str(seg.speaker_label or "").strip()
        if remote_label not in embedding_labels:
            continue
        start, end = float(seg.start), float(seg.end)
        if not math.isfinite(start) or not math.isfinite(end) or end <= start:
            continue
        for kept_start, kept_end, stored_label in stored:
            seconds = max(0.0, min(end, kept_end) - max(start, kept_start))
            overlap[(remote_label, stored_label)] += seconds
    proposals: list[tuple[float, str, str]] = []
    for remote_label in sorted(embedding_labels):
        ranked = sorted(
            (
                (seconds, label)
                for (name, label), seconds in overlap.items()
                if name == remote_label
            ),
            reverse=True,
        )
        if not ranked:
            continue
        best, stored_label = ranked[0]
        second = ranked[1][0] if len(ranked) > 1 else 0.0
        if best >= 5.0 and best >= 1.5 * max(second, 0.001):
            proposals.append((best, remote_label, stored_label))
    result: dict[str, tuple[str, float]] = {}
    used: set[str] = set()
    for seconds, remote_label, stored_label in sorted(proposals, reverse=True):
        if stored_label not in used:
            result[remote_label] = (stored_label, round(seconds, 3))
            used.add(stored_label)
    return result


def _files(app: Any) -> tuple[Path, Path]:
    root = Path(app.instance_path)
    root.mkdir(parents=True, exist_ok=True)
    return root / "voiceprint_backfill.lock", root / "voiceprint_backfill.json"


def acquire_lock(app: Any) -> Any | None:
    lock_path, _ = _files(app)
    handle = lock_path.open("a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def read_status(app: Any) -> dict[str, Any]:
    _, status_path = _files(app)
    try:
        status = json.loads(status_path.read_text())
    except OSError, ValueError:
        return {"running": False, "done": 0, "skipped": {}, "failed": 0}
    # A run killed mid-way leaves running=true on disk but releases the lock.
    if status.get("running"):
        probe = acquire_lock(app)
        if probe is not None:
            probe.close()
            status = {**status, "running": False, "current_post": None}
    return status


def _write_status(app: Any, status: dict[str, Any]) -> None:
    _, status_path = _files(app)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=status_path.parent, delete=False
    ) as tmp:
        json.dump(status, tmp)
        tmp_path = Path(tmp.name)
    os.replace(tmp_path, status_path)


def _voiceprints_default() -> bool:
    whisper = runtime_config.whisper
    return isinstance(whisper, RemoteWhisperConfig) and bool(whisper.speaker_embeddings)


def _enabled_feed_ids() -> list[int]:
    default = _voiceprints_default()
    return [
        int(feed.id)
        for feed in db.session.query(Feed).all()
        if feed_voiceprints_enabled(feed, default)
    ]


def eligible_posts(
    *, feed_id: int | None = None, post_id: int | None = None, limit: int | None = None
) -> list[int]:
    has_segments = exists().where(
        TranscriptSegment.post_id == Post.id,
        TranscriptSegment.speaker_label.isnot(None),
    )
    has_voiceprints = exists().where(SpeakerVoiceprint.post_id == Post.id)
    enabled_feeds = _enabled_feed_ids()
    if not enabled_feeds:
        return []
    query = db.session.query(Post.id).filter(
        Post.processed_audio_path.isnot(None),
        Post.feed_id.in_(enabled_feeds),
        has_segments,
        ~has_voiceprints,
    )
    if feed_id is not None:
        query = query.filter(Post.feed_id == feed_id)
    if post_id is not None:
        query = query.filter(Post.id == post_id)
    # Newest episodes first: they are the ones people open soonest.
    query = query.order_by(Post.release_date.desc().nullslast(), Post.id.desc())
    if limit is not None:
        query = query.limit(limit)
    return [int(row[0]) for row in query.all()]


def _live_jobs_waiting() -> bool:
    return (
        db.session.query(ProcessingJob.id)
        .filter(ProcessingJob.status.in_(("pending", "queued", "running", "retrying")))
        .first()
        is not None
    )


def _wait_for_idle() -> None:
    while _live_jobs_waiting():
        db.session.expire_all()
        time.sleep(5)


def _prepare_audio(
    post: Post, segments: Sequence[Any]
) -> tuple[Path | None, list[tuple[float, float, str]], str | None]:
    original_path = (
        Path(post.unprocessed_audio_path) if post.unprocessed_audio_path else None
    )
    processed_path = (
        Path(post.processed_audio_path) if post.processed_audio_path else None
    )
    use_original = bool(original_path and original_path.is_file())
    audio_path = original_path if use_original else processed_path
    if audio_path is None or not audio_path.is_file():
        return None, [], "missing_audio"
    if use_original:
        cuts: list[tuple[float, float]] = []
    else:
        from app.routes.voices_routes import _removed_windows_for_post

        cuts = _removed_windows_for_post(post, segments)
        if post.removed_ad_windows is None and post.duration:
            # Speech past the end of the audio means cuts are missing from the
            # rebuilt list. Audio past the last line is only an outro.
            speech_end = max((float(seg.end_time) for seg in segments), default=0.0)
            removed = sum(end - start for start, end in cuts if end > start)
            if speech_end - removed - float(post.duration) > 5:
                return None, [], "missing_cut_map"
    mapped = map_stored_segments(segments, cuts, original=use_original)
    if not mapped:
        return None, [], "no_mappable_speech"
    return audio_path, mapped, None


def labeled_transcript_fingerprint(segments: Sequence[Any]) -> list[list[Any]]:
    """The speaker-labelled lines backfill maps from, as writers compare them.

    Segment ids alone can repeat after a reprocess (SQLite reuses the highest
    deleted rowids), so times and labels are included too.
    """
    return sorted(
        [
            int(seg.id),
            int(seg.sequence_num),
            str(seg.speaker_label),
            time_ms(seg.start_time),
            time_ms(seg.end_time),
        ]
        for seg in segments
    )


def _remote_speakers(transcriber: Any, audio_path: Path) -> tuple[Sequence[Any], Any]:
    """Speaker turns and embeddings, from the diarization route when available."""
    diarized = transcriber.diarize_with_embeddings(str(audio_path))
    if diarized is not None:
        return diarized
    segments = transcriber.transcribe(
        str(audio_path), progress_callback=lambda _n, _total: _wait_for_idle()
    )
    return segments, transcriber.last_speaker_embeddings


def backfill_post(post_id: int) -> str:
    # The wait can be long, and the episode can be reprocessed or its show
    # switched off meanwhile, so nothing is read before it ends.
    _wait_for_idle()
    db.session.expire_all()
    post = db.session.get(Post, post_id)
    if (
        post is None
        or db.session.query(SpeakerVoiceprint.id).filter_by(post_id=post_id).first()
    ):
        return "already_done"
    if not feed_voiceprints_enabled(post.feed, _voiceprints_default()):
        return "voiceprints_off"
    segments = (
        db.session.query(TranscriptSegment)
        .filter(
            TranscriptSegment.post_id == post_id,
            TranscriptSegment.speaker_label.isnot(None),
        )
        .order_by(TranscriptSegment.start_time)
        .all()
    )
    if not segments:
        return "no_speakers"
    require_unchanged = {
        "post_id": post_id,
        "segments": labeled_transcript_fingerprint(segments),
        "feed_voiceprints_enabled": (
            post.feed.voiceprints_enabled if post.feed is not None else None
        ),
        "removed_ad_windows": post.removed_ad_windows,
        "duration": post.duration,
    }
    audio_path, mapped, skip_reason = _prepare_audio(post, segments)
    if skip_reason:
        return skip_reason
    assert audio_path is not None
    whisper = runtime_config.whisper
    if not isinstance(whisper, RemoteWhisperConfig):
        return "remote_not_configured"
    config = whisper.model_copy(update={"diarize": True, "speaker_embeddings": True})
    transcriber = OpenAIWhisperTranscriber(logger, config)
    remote_segments, payload = _remote_speakers(transcriber, audio_path)
    if payload is None:
        return "no_embeddings"
    assignments = align_speakers(mapped, remote_segments, set(payload.embeddings))
    if not assignments:
        return "ambiguous_labels"
    items = []
    for remote_label, (stored_label, clean_seconds) in assignments.items():
        embedding_b64, dim = encode_embedding_b64(payload.embeddings[remote_label])
        items.append(
            {
                "post_id": post_id,
                "speaker_label": stored_label,
                "model": payload.model,
                "space": canonical_space(payload.model),
                "dim": dim,
                "embedding_b64": embedding_b64,
                "clean_seconds": clean_seconds,
            }
        )
    result = writer_client.action(
        "upsert_voiceprints_backfill",
        {"items": items, "require_unchanged": require_unchanged},
        wait=True,
    )
    if not result or not result.success:
        raise RuntimeError(getattr(result, "error", "voiceprint write failed"))
    if (result.data or {}).get("skipped") == "changed":
        return "changed_during_backfill"
    run_matching_for_post(post_id=post_id, logger=logger)
    return "done"


# Skips that a full reprocess resolves, since it records voiceprints during
# transcription instead of matching them to stored labels afterwards.
REPROCESS_FIXES = frozenset(
    {"ambiguous_labels", "missing_cut_map", "no_embeddings", "no_speakers"}
)


def run_backfill(
    app: Any,
    lock: Any,
    *,
    feed_id: int | None = None,
    post_id: int | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    status: dict[str, Any] = {
        "running": True,
        "done": 0,
        "skipped": {},
        "skipped_posts": [],
        "failed": 0,
        "current_post": None,
    }
    try:
        with app.app_context():
            post_ids = eligible_posts(feed_id=feed_id, post_id=post_id, limit=limit)
            status["total"] = len(post_ids)
            _write_status(app, status)
            for pid in post_ids:
                status["current_post"] = pid
                _write_status(app, status)
                try:
                    outcome = backfill_post(pid)
                    if outcome == "done":
                        status["done"] += 1
                    else:
                        skipped = status["skipped"]
                        skipped[outcome] = skipped.get(outcome, 0) + 1
                        if outcome in REPROCESS_FIXES:
                            status["skipped_posts"].append(
                                {"post_id": pid, "reason": outcome}
                            )
                except Exception:
                    logger.exception("Voiceprint backfill failed for post %s", pid)
                    status["failed"] += 1
                db.session.remove()
                _write_status(app, status)
    finally:
        status["running"] = False
        status["current_post"] = None
        _write_status(app, status)
        lock.close()
    return status


def dry_run(
    *, feed_id: int | None = None, post_id: int | None = None, limit: int | None = None
) -> dict[str, Any]:
    ids = eligible_posts(feed_id=feed_id, post_id=post_id, limit=limit)
    posts = [db.session.get(Post, pid) for pid in ids]
    return {
        "total": len(ids),
        "posts": [
            {
                "post_id": p.id,
                "audio": "original"
                if p.unprocessed_audio_path and Path(p.unprocessed_audio_path).is_file()
                else "processed",
            }
            for p in posts
            if p is not None
        ],
    }
