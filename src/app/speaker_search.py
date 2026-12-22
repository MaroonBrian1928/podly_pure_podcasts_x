"""Search what one recognised speaker said, with processed-audio play times."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from urllib.parse import quote

from sqlalchemy import func

from app.cut_stats import stored_cut_windows
from app.extensions import db
from app.models import Feed, Post, TranscriptSegment
from app.speaker_history import (
    _chunks,
    _named_labels,
    _sidecar_db_path,
    format_date,
    round3,
)
from shared.rust_sidecar import try_speakers

_ASCII_LOWER = {ord(c): ord(c.lower()) for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}


def ascii_lower(value: str) -> str:
    """Fold A-Z only, matching SQLite lower() and Rust to_ascii_lowercase."""
    return value.translate(_ASCII_LOWER)


def audio_url(guid: str, feed_id: int) -> str:
    return f"/api/posts/{quote(guid, safe='/')}/audio?feed_id={feed_id}"


def _is_cut(post: Post, start: float, end: float) -> bool:
    """True only when known cut windows remove the whole span from the processed audio."""
    from podcast_processor.voiceprints import map_original_range_to_processed

    if not post.processed_audio_path:
        return False
    cut = stored_cut_windows(post)
    return (
        cut is not None and map_original_range_to_processed(start, end, cut[0]) is None
    )


def _processed_range(
    post: Post, start: float, end: float
) -> tuple[float, float] | None:
    from podcast_processor.voiceprints import map_original_range_to_processed

    if not post.processed_audio_path:
        return None
    cut = stored_cut_windows(post)
    if cut is None:
        return None
    return map_original_range_to_processed(start, end, cut[0])


def _search_python(
    identity_id: int, feed_ids: list[int], query: str, limit: int
) -> list[dict]:
    needle = ascii_lower(query)
    if not needle or not feed_ids or limit <= 0:
        return []
    named = _named_labels(feed_ids, identity_id)
    labels_by_post = {
        post_id: {label for label, (ident, _) in labels.items() if ident == identity_id}
        for post_id, labels in named.items()
    }
    labels_by_post = {p: lab for p, lab in labels_by_post.items() if lab}
    if not labels_by_post:
        return []

    hits: dict[int, list[tuple[float, int, float, str]]] = defaultdict(list)
    for chunk in _chunks(sorted(labels_by_post)):
        rows = (
            db.session.query(
                TranscriptSegment.post_id,
                TranscriptSegment.id,
                TranscriptSegment.speaker_label,
                TranscriptSegment.start_time,
                TranscriptSegment.end_time,
                TranscriptSegment.text,
            )
            .filter(TranscriptSegment.post_id.in_(chunk))
            .filter(TranscriptSegment.speaker_label.isnot(None))
            .filter(func.instr(func.lower(TranscriptSegment.text), needle) > 0)
            .all()
        )
        for post_id, seg_id, raw_label, start, end, text in rows:
            label = raw_label.strip() if isinstance(raw_label, str) else ""
            if label in labels_by_post[int(post_id)]:
                hits[int(post_id)].append((float(start), int(seg_id), float(end), text))
    if not hits:
        return []

    posts = {
        int(post.id): post
        for chunk in _chunks(sorted(hits))
        for post in db.session.query(Post).filter(Post.id.in_(chunk)).all()
    }
    feed_titles = {
        int(fid): title
        for fid, title in db.session.query(Feed.id, Feed.title)
        .filter(Feed.id.in_(sorted({int(p.feed_id) for p in posts.values()})))
        .all()
    }
    ordered: list[tuple[str | None, int, float, int, dict]] = []
    for post_id, segments in hits.items():
        post = posts[post_id]
        release = format_date(post.release_date)
        for start, seg_id, end, text in segments:
            processed = _processed_range(post, start, end)
            ordered.append(
                (
                    release,
                    post_id,
                    start,
                    seg_id,
                    {
                        "post_id": post_id,
                        "post_guid": post.guid,
                        "post_title": post.title,
                        "feed_id": int(post.feed_id),
                        "feed_title": feed_titles.get(int(post.feed_id)),
                        "release_date": release,
                        "segment_id": seg_id,
                        "text": text,
                        "original_start": round3(start),
                        "original_end": round3(end),
                        "processed_start": processed[0] if processed else None,
                        "processed_end": processed[1] if processed else None,
                        "cut": processed is None and _is_cut(post, start, end),
                        "audio_url": (
                            audio_url(post.guid, int(post.feed_id))
                            if processed
                            else None
                        ),
                    },
                )
            )
    ordered.sort(key=lambda r: (r[2], r[3]))
    ordered.sort(key=lambda r: r[1], reverse=True)
    ordered.sort(key=lambda r: r[0] or "", reverse=True)
    ordered.sort(key=lambda r: r[0] is None)
    return [row[4] for row in ordered[:limit]]


def _approximate_unverified(results: list[dict]) -> list[dict]:
    """Play lines in posts whose stored cuts are unverified, using rebuilt cut points."""
    from app.routes.voices_routes import (
        _removed_windows_for_post,
        _transcript_end_by_post,
    )
    from podcast_processor.voiceprints import map_original_range_to_processed

    pending = [
        r
        for r in results
        if r.get("processed_start") is None
        and r.get("processed_end") is None
        and not r.get("cut")
    ]
    for r in results:
        r["approximate"] = False
    if not pending:
        return results
    posts = {
        int(p.id): p
        for chunk in _chunks(sorted({int(r["post_id"]) for r in pending}))
        for p in db.session.query(Post).filter(Post.id.in_(chunk)).all()
    }
    transcript_ends = _transcript_end_by_post(
        {post_id for post_id, post in posts.items() if post.processed_audio_path}
    )
    windows_by_post: dict[int, list[tuple[float, float]]] = {}
    for r in pending:
        post_id = int(r["post_id"])
        post = posts.get(post_id)
        if post is None or not post.processed_audio_path:
            continue
        if post_id not in windows_by_post:
            windows_by_post[post_id] = _removed_windows_for_post(
                post, transcript_end_override=transcript_ends.get(post_id)
            )
        mapped = map_original_range_to_processed(
            float(r["original_start"]),
            float(r["original_end"]),
            windows_by_post[post_id],
        )
        if mapped is None:
            r["cut"] = True
            continue
        r["processed_start"], r["processed_end"] = mapped
        r["audio_url"] = audio_url(post.guid, int(post.feed_id))
        r["approximate"] = True
    return results


def search_speaker_speech(
    identity_id: int, feed_ids: Sequence[int], query: str, limit: int = 50
) -> list[dict]:
    """Lines the identity said containing query, newest episode first."""
    result = try_speakers(
        "search",
        {
            "identity_id": int(identity_id),
            "feed_ids": list(feed_ids),
            "query": query,
            "limit": int(limit),
        },
        db_path=_sidecar_db_path(),
    )
    if not isinstance(result, list):
        result = _search_python(int(identity_id), list(feed_ids), query, int(limit))
    return _approximate_unverified(result)


__all__ = ["ascii_lower", "audio_url", "search_speaker_speech"]
