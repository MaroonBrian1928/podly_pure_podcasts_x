"""Read-only queries over recognised speakers' appearances across episodes."""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import current_app

from app.auth.service import AuthenticatedUser
from app.cut_stats import stored_cut_windows
from app.extensions import db
from app.models import (
    Feed,
    Post,
    SpeakerIdentity,
    SpeakerVoiceprint,
    TranscriptSegment,
    UserFeed,
)
from shared.processing_paths import get_instance_dir
from shared.rust_sidecar import try_speakers

LOGGER = logging.getLogger(__name__)

Interval = tuple[float, float]

NAMED_STATUSES = ("verified", "auto")
_STATUS_RANK = {"verified": 0, "auto": 1, "review": 2, "unknown": 3}
_IN_CHUNK = 500


def _sidecar_db_path() -> Path:
    return get_instance_dir() / "sqlite3.db"


def accessible_feed_ids(user: AuthenticatedUser | None) -> set[int] | None:
    """Feed ids the user may see; None means every feed."""
    settings = current_app.config.get("AUTH_SETTINGS")
    if not (settings and settings.require_auth):
        return None
    if user is None:
        return set()
    if user.role == "admin":
        return None
    ids = {
        int(feed_id)
        for (feed_id,) in db.session.query(UserFeed.feed_id)
        .filter(UserFeed.user_id == user.id)
        .all()
    }
    if db.session.get(Feed, 1) is not None:
        ids.add(1)
    return ids


def voiceprint_feed_ids(accessible: set[int] | None) -> list[int]:
    """Accessible feeds that collect voiceprints, sorted."""
    from podcast_processor.voiceprint_backfill import (
        _voiceprints_default,
    )
    from podcast_processor.voiceprints import (
        feed_voiceprints_enabled,
    )

    default = _voiceprints_default()
    return sorted(
        int(feed.id)
        for feed in db.session.query(Feed).all()
        if (accessible is None or int(feed.id) in accessible)
        and feed_voiceprints_enabled(feed, default)
    )


# ---------------------------------------------------------------------------
# Pure helpers (mirrored in rust/src/speaker_history.rs)
# ---------------------------------------------------------------------------


def round3(value: float) -> float:
    return round(float(value), 3)


def merge_intervals(intervals: Iterable[Interval]) -> list[Interval]:
    """Sort and union half-open intervals, dropping empty ones."""
    ordered = sorted((s, e) for s, e in intervals if e > s)
    merged: list[Interval] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def total_length(merged: Sequence[Interval]) -> float:
    total = 0.0
    for start, end in merged:
        total += end - start
    return total


def intersection_length(a: Sequence[Interval], b: Sequence[Interval]) -> float:
    """Overlap of two merged, sorted interval lists."""
    total = 0.0
    i = j = 0
    while i < len(a) and j < len(b):
        start = max(a[i][0], b[j][0])
        end = min(a[i][1], b[j][1])
        if end > start:
            total += end - start
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return total


def format_date(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


@dataclass
class _LabelChoice:
    key: tuple[int, int, float, int]
    identity_id: int | None
    status: str | None


@dataclass
class _Appearance:
    post_id: int
    identity_id: int
    labels: set[str] = field(default_factory=set)
    statuses: set[str] = field(default_factory=set)
    intervals: list[Interval] = field(default_factory=list)
    speech: float = 0.0


def _chunks(values: Sequence[int]) -> Iterable[Sequence[int]]:
    for i in range(0, len(values), _IN_CHUNK):
        yield values[i : i + _IN_CHUNK]


def _named_labels(
    feed_ids: Sequence[int],
    identity_id: int | None = None,
    *,
    post_ids: Sequence[int] | None = None,
) -> dict[int, dict[str, tuple[int, str]]]:
    """post_id -> label -> (identity_id, status) for verified/auto labels.

    Uses the voiceprint precedence of resolve_speaker_voiceprint_identities:
    status rank, then score (higher first, missing last), then newest id.
    """
    if not feed_ids:
        return {}
    best: dict[tuple[int, str], _LabelChoice] = {}
    for chunk in _chunks(list(feed_ids)):
        query = (
            db.session.query(
                SpeakerVoiceprint.id,
                SpeakerVoiceprint.post_id,
                SpeakerVoiceprint.speaker_label,
                SpeakerVoiceprint.match_status,
                SpeakerVoiceprint.match_score,
                SpeakerVoiceprint.identity_id,
            )
            .join(Post, Post.id == SpeakerVoiceprint.post_id)
            .filter(Post.feed_id.in_(chunk))
        )
        if post_ids is not None:
            query = query.filter(SpeakerVoiceprint.post_id.in_(post_ids))
        if identity_id is not None:
            labelled_posts = (
                db.session.query(SpeakerVoiceprint.post_id)
                .filter(SpeakerVoiceprint.identity_id == identity_id)
                .distinct()
            )
            query = query.filter(SpeakerVoiceprint.post_id.in_(labelled_posts))
        for vp_id, post_id, raw_label, raw_status, score, ident in query.all():
            label = raw_label.strip() if isinstance(raw_label, str) else ""
            if not label:
                continue
            status = (
                raw_status.strip()
                if isinstance(raw_status, str) and raw_status.strip()
                else None
            )
            if ident is None and status is None:
                continue
            key = (
                _STATUS_RANK.get(status or "", 4),
                1 if score is None else 0,
                -float(score) if score is not None else 0.0,
                -int(vp_id or 0),
            )
            existing = best.get((int(post_id), label))
            if existing is None or key < existing.key:
                best[(int(post_id), label)] = _LabelChoice(
                    key, int(ident) if ident is not None else None, status
                )
    named: dict[int, dict[str, tuple[int, str]]] = defaultdict(dict)
    for (post_id, label), choice in best.items():
        if choice.identity_id is None or choice.status not in NAMED_STATUSES:
            continue
        named[post_id][label] = (choice.identity_id, choice.status)
    return dict(named)


def _post_segments(post_ids: Sequence[int]) -> dict[int, list[tuple[str, Interval]]]:
    segments: dict[int, list[tuple[str, Interval]]] = defaultdict(list)
    for chunk in _chunks(sorted(post_ids)):
        rows = (
            db.session.query(
                TranscriptSegment.post_id,
                TranscriptSegment.speaker_label,
                TranscriptSegment.start_time,
                TranscriptSegment.end_time,
            )
            .filter(TranscriptSegment.post_id.in_(chunk))
            .filter(TranscriptSegment.speaker_label.isnot(None))
            .all()
        )
        for post_id, raw_label, start, end in rows:
            label = raw_label.strip() if isinstance(raw_label, str) else ""
            if not label or start is None or end is None:
                continue
            segments[int(post_id)].append((label, (float(start), float(end))))
    return segments


def _appearances(
    feed_ids: Sequence[int], identity_id: int | None = None
) -> tuple[list[_Appearance], dict[int, float]]:
    """Named appearances (post_id asc) plus each post's total labelled speech."""
    named = _named_labels(feed_ids, identity_id)
    if identity_id is not None:
        named = {
            post_id: labels
            for post_id, labels in named.items()
            if any(ident == identity_id for ident, _ in labels.values())
        }
    segments = _post_segments(list(named))
    appearances: list[_Appearance] = []
    episode_speech: dict[int, float] = {}
    for post_id in sorted(named):
        labels = named[post_id]
        post_segments = segments.get(post_id, [])
        episode_speech[post_id] = total_length(
            merge_intervals(interval for _, interval in post_segments)
        )
        by_identity: dict[int, _Appearance] = {}
        for label, (ident, status) in labels.items():
            if identity_id is not None and ident != identity_id:
                continue
            appearance = by_identity.setdefault(ident, _Appearance(post_id, ident))
            appearance.labels.add(label)
            appearance.statuses.add(status)
        for label, interval in post_segments:
            choice = labels.get(label)
            if choice is not None and choice[0] in by_identity:
                by_identity[choice[0]].intervals.append(interval)
        for ident in sorted(by_identity):
            appearance = by_identity[ident]
            appearance.intervals = merge_intervals(appearance.intervals)
            appearance.speech = total_length(appearance.intervals)
            appearances.append(appearance)
    return appearances, episode_speech


def post_speaker_intervals(post_id: int) -> dict[int, list[Interval]]:
    """identity_id -> merged speech intervals of named labels in one post."""
    feed_id = db.session.query(Post.feed_id).filter(Post.id == post_id).scalar()
    if feed_id is None:
        return {}
    appearances, _ = _appearances([int(feed_id)])
    return {
        appearance.identity_id: appearance.intervals
        for appearance in appearances
        if appearance.post_id == post_id
    }


# ---------------------------------------------------------------------------
# Python implementations
# ---------------------------------------------------------------------------


def _list_people_python(feed_ids: list[int], min_seconds: float) -> list[dict]:
    appearances, _ = _appearances(feed_ids)
    qualifying = [a for a in appearances if a.speech >= min_seconds]
    if not qualifying:
        return []
    posts = {
        int(post_id): (int(feed_id), format_date(release_date))
        for chunk in _chunks(sorted({a.post_id for a in qualifying}))
        for post_id, feed_id, release_date in db.session.query(
            Post.id, Post.feed_id, Post.release_date
        )
        .filter(Post.id.in_(chunk))
        .all()
    }
    identity_ids = sorted({a.identity_id for a in qualifying})
    names = {
        int(ident): name
        for chunk in _chunks(identity_ids)
        for ident, name in db.session.query(SpeakerIdentity.id, SpeakerIdentity.name)
        .filter(SpeakerIdentity.id.in_(chunk))
        .all()
    }
    totals: dict[int, dict[str, Any]] = {}
    for appearance in qualifying:
        name = names.get(appearance.identity_id)
        if name is None:
            continue
        feed_id, release = posts[appearance.post_id]
        entry = totals.setdefault(
            appearance.identity_id,
            {"name": name, "episodes": 0, "feeds": set(), "speech": 0.0, "last": None},
        )
        entry["episodes"] += 1
        entry["feeds"].add(feed_id)
        entry["speech"] += appearance.speech
        if release is not None and (entry["last"] is None or release > entry["last"]):
            entry["last"] = release
    people = [
        {
            "identity_id": ident,
            "name": entry["name"],
            "episode_count": entry["episodes"],
            "feed_count": len(entry["feeds"]),
            "speaking_seconds": round3(entry["speech"]),
            "last_appearance": entry["last"],
        }
        for ident, entry in totals.items()
    ]
    people.sort(key=lambda p: (-p["speaking_seconds"], p["name"], p["identity_id"]))
    return people


def _get_speaker_appearances_python(
    identity_id: int, feed_ids: list[int], min_seconds: float
) -> list[dict]:
    appearances, episode_speech = _appearances(feed_ids, identity_id)
    qualifying = [a for a in appearances if a.speech >= min_seconds]
    if not qualifying:
        return []
    posts = {
        int(post.id): post
        for chunk in _chunks(sorted({a.post_id for a in qualifying}))
        for post in db.session.query(Post).filter(Post.id.in_(chunk)).all()
    }
    feed_titles = {
        int(feed_id): title
        for feed_id, title in db.session.query(Feed.id, Feed.title)
        .filter(Feed.id.in_(sorted({int(p.feed_id) for p in posts.values()})))
        .all()
    }
    rows: list[dict] = []
    for appearance in qualifying:
        post = posts[appearance.post_id]
        episode = episode_speech.get(appearance.post_id, 0.0)
        cut = stored_cut_windows(post)
        removed = (
            None
            if cut is None
            else round3(
                intersection_length(appearance.intervals, merge_intervals(cut[0]))
            )
        )
        rows.append(
            {
                "post_id": int(post.id),
                "post_guid": post.guid,
                "post_title": post.title,
                "release_date": format_date(post.release_date),
                "feed_id": int(post.feed_id),
                "feed_title": feed_titles.get(int(post.feed_id)),
                "speaker_labels": sorted(appearance.labels),
                "match_status": (
                    "verified" if "verified" in appearance.statuses else "auto"
                ),
                "speaking_seconds": round3(appearance.speech),
                "episode_speech_seconds": round3(episode),
                "share": round3(appearance.speech / episode) if episode > 0 else 0.0,
                "removed_seconds": removed,
                "audio_available": bool(post.processed_audio_path),
            }
        )
    rows.sort(key=lambda r: r["post_id"], reverse=True)
    rows.sort(key=lambda r: r["release_date"] or "", reverse=True)
    rows.sort(key=lambda r: r["release_date"] is None)
    return rows


def _get_identity_python(identity_id: int, feed_ids: list[int]) -> dict | None:
    appearances, _ = _appearances(feed_ids, identity_id)
    if not any(a.speech > 0 for a in appearances):
        return None
    name = (
        db.session.query(SpeakerIdentity.name)
        .filter(SpeakerIdentity.id == identity_id)
        .scalar()
    )
    if name is None:
        return None
    return {"identity_id": identity_id, "name": name}


# ---------------------------------------------------------------------------
# Public API: Rust sidecar first, Python fallback
# ---------------------------------------------------------------------------


def list_people(feed_ids: list[int], min_seconds: float = 60.0) -> list[dict]:
    result = try_speakers(
        "people",
        {"feed_ids": list(feed_ids), "min_seconds": float(min_seconds)},
        db_path=_sidecar_db_path(),
    )
    if isinstance(result, list):
        return result
    return _list_people_python(list(feed_ids), float(min_seconds))


def get_speaker_appearances(
    identity_id: int, feed_ids: list[int], min_seconds: float = 60.0
) -> list[dict]:
    result = try_speakers(
        "appearances",
        {
            "identity_id": int(identity_id),
            "feed_ids": list(feed_ids),
            "min_seconds": float(min_seconds),
        },
        db_path=_sidecar_db_path(),
    )
    if isinstance(result, list):
        return result
    return _get_speaker_appearances_python(
        int(identity_id), list(feed_ids), float(min_seconds)
    )


def get_identity(identity_id: int, feed_ids: list[int]) -> dict | None:
    # The Rust op wraps its answer as {"identity": ...} so a legitimate "not
    # found" stays distinguishable from try_speakers' None-means-fallback.
    result = try_speakers(
        "identity",
        {"identity_id": int(identity_id), "feed_ids": list(feed_ids)},
        db_path=_sidecar_db_path(),
    )
    if isinstance(result, dict) and "identity" in result:
        identity = result["identity"]
        return identity if isinstance(identity, dict) else None
    return _get_identity_python(int(identity_id), list(feed_ids))
