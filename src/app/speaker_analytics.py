"""Cross-episode analytics for one recognised speaker."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from sqlalchemy import func

from app.extensions import db
from app.models import Post, SpeakerIdentity, SpeakerVoiceprint
from app.speaker_history import (
    _chunks,
    _get_speaker_appearances_python,
    _named_labels,
    _post_segments,
    _sidecar_db_path,
    merge_intervals,
    round3,
    total_length,
)
from shared.rust_sidecar import try_speakers

CO_SPEAKER_LIMIT = 10


def _coverage(feed_ids: list[int]) -> dict[str, int]:
    processed = 0
    with_voices = 0
    for chunk in _chunks(sorted(feed_ids)):
        base = db.session.query(Post.id).filter(
            Post.feed_id.in_(chunk),
            Post.processed_audio_path.isnot(None),
            Post.processed_audio_path != "",
        )
        processed += base.count()
        with_voices += (
            db.session.query(func.count(func.distinct(SpeakerVoiceprint.post_id)))
            .filter(SpeakerVoiceprint.post_id.in_(base.subquery().select()))
            .scalar()
            or 0
        )
    return {"processed_episodes": processed, "episodes_with_voices": with_voices}


def _co_speakers(
    identity_id: int, feed_ids: list[int], post_ids: list[int], min_seconds: float
) -> list[dict[str, Any]]:
    if not post_ids:
        return []
    wanted = set(post_ids)
    named = {
        post_id: labels
        for post_id, labels in _named_labels(feed_ids, identity_id).items()
        if post_id in wanted
    }
    segments = _post_segments(list(named))
    shared: dict[int, int] = defaultdict(int)
    for post_id, labels in named.items():
        by_identity: dict[int, list[tuple[float, float]]] = defaultdict(list)
        for label, interval in segments.get(post_id, []):
            choice = labels.get(label)
            if choice is not None and choice[0] != identity_id:
                by_identity[choice[0]].append(interval)
        for other, intervals in by_identity.items():
            if total_length(merge_intervals(intervals)) >= min_seconds:
                shared[other] += 1
    names = {
        int(ident): name
        for chunk in _chunks(sorted(shared))
        for ident, name in db.session.query(SpeakerIdentity.id, SpeakerIdentity.name)
        .filter(SpeakerIdentity.id.in_(chunk))
        .all()
    }
    people = [
        {"identity_id": ident, "name": names[ident], "shared_episodes": count}
        for ident, count in shared.items()
        if ident in names
    ]
    people.sort(key=lambda p: (-p["shared_episodes"], p["name"], p["identity_id"]))
    return people[:CO_SPEAKER_LIMIT]


def _speaker_analytics_python(
    identity_id: int, feed_ids: list[int], min_seconds: float
) -> dict[str, Any]:
    rows = sorted(
        _get_speaker_appearances_python(identity_id, feed_ids, min_seconds),
        key=lambda r: r["post_id"],
    )
    speech = 0.0
    removed = 0.0
    removed_speech = 0.0
    known = 0
    months: dict[str, dict[str, Any]] = {}
    for row in rows:
        speech += row["speaking_seconds"]
        if row["removed_seconds"] is not None:
            removed += row["removed_seconds"]
            removed_speech += row["speaking_seconds"]
            known += 1
        release = row["release_date"]
        if release:
            entry = months.setdefault(
                release[:7], {"episodes": 0, "speech": 0.0, "share": 0.0}
            )
            entry["episodes"] += 1
            entry["speech"] += row["speaking_seconds"]
            entry["share"] += row["share"]
    return {
        "totals": {
            "episodes": len(rows),
            "feeds": len({r["feed_id"] for r in rows}),
            "speaking_seconds": round3(speech),
            "removed_seconds": round3(removed),
            "removed_known_episodes": known,
            "removed_share": (
                round3(removed / removed_speech) if removed_speech > 0 else None
            ),
        },
        "by_month": [
            {
                "month": month,
                "episodes": entry["episodes"],
                "speaking_seconds": round3(entry["speech"]),
                "average_share": round3(entry["share"] / entry["episodes"]),
            }
            for month, entry in sorted(months.items())
        ],
        "co_speakers": _co_speakers(
            identity_id, feed_ids, [r["post_id"] for r in rows], min_seconds
        ),
        "coverage": _coverage(feed_ids),
    }


def get_speaker_analytics(
    identity_id: int, feed_ids: list[int], min_seconds: float = 60.0
) -> dict[str, Any]:
    result = try_speakers(
        "analytics",
        {
            "identity_id": int(identity_id),
            "feed_ids": list(feed_ids),
            "min_seconds": float(min_seconds),
        },
        db_path=_sidecar_db_path(),
    )
    if isinstance(result, dict) and "totals" in result:
        return result
    return _speaker_analytics_python(
        int(identity_id), list(feed_ids), float(min_seconds)
    )
