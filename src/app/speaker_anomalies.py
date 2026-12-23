"""Warn when ad removal cut an unusually large share of a regular speaker's speech.

Mirrored in rust/src/speaker_history/anomalies.rs; outputs must match exactly.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import load_only

from app.cut_stats import stored_cut_windows
from app.extensions import db
from app.models import Post, SpeakerIdentity
from app.speaker_history import (
    _appearances,
    _sidecar_db_path,
    format_date,
    intersection_length,
    merge_intervals,
    round3,
)
from shared.rust_sidecar import try_speakers

LOGGER = logging.getLogger(__name__)

MIN_SPEECH_SECONDS = 60.0
MIN_REMOVED_SECONDS = 60.0
MIN_CUT_SHARE = 0.20
MIN_HISTORY_EPISODES = 5
MAX_HISTORY_EPISODES = 20
MAD_SCALE = 1.4826
MIN_SPREAD = 0.02
SPREAD_MULTIPLIER = 3.0


def median(values: list[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


@dataclass
class _PostInfo:
    release: str | None
    cut: list[tuple[float, float]] | None


def _detect_python(post_id: int) -> list[dict[str, Any]]:
    feed_id = db.session.query(Post.feed_id).filter(Post.id == post_id).scalar()
    if feed_id is None:
        return []
    posts: dict[int, _PostInfo] = {}
    for post in (
        db.session.query(Post)
        .options(
            load_only(
                Post.id,
                Post.release_date,
                Post.removed_ad_windows,
                Post.original_duration_seconds,
            )
        )
        .filter(Post.feed_id == feed_id)
        .all()
    ):
        stored = stored_cut_windows(post)
        posts[int(post.id)] = _PostInfo(
            format_date(post.release_date),
            None if stored is None else merge_intervals(stored[0]),
        )
    current = posts.get(post_id)
    if current is None:
        return []

    appearances, _ = _appearances([int(feed_id)])
    shares: dict[int, list[tuple[tuple[str, int], float]]] = {}
    mine = []
    for appearance in appearances:
        info = posts[appearance.post_id]
        if appearance.speech < MIN_SPEECH_SECONDS or info.cut is None:
            continue
        removed = intersection_length(appearance.intervals, info.cut)
        if appearance.post_id == post_id:
            mine.append((appearance, removed))
        elif info.release is not None and current.release is not None:
            order = (info.release, appearance.post_id)
            if order < (current.release, post_id):
                shares.setdefault(appearance.identity_id, []).append(
                    (order, removed / appearance.speech)
                )

    names = {
        int(ident): name
        for ident, name in db.session.query(SpeakerIdentity.id, SpeakerIdentity.name)
        .filter(SpeakerIdentity.id.in_([a.identity_id for a, _ in mine]))
        .all()
    }
    found: list[dict[str, Any]] = []
    for appearance, removed in mine:
        history = sorted(shares.get(appearance.identity_id, []), reverse=True)
        history_shares = [share for _, share in history[:MAX_HISTORY_EPISODES]]
        name = names.get(appearance.identity_id)
        if name is None or len(history_shares) < MIN_HISTORY_EPISODES:
            continue
        cut_share = removed / appearance.speech
        typical = median(history_shares)
        mad = median([abs(x - typical) for x in history_shares])
        threshold = typical + SPREAD_MULTIPLIER * max(MAD_SCALE * mad, MIN_SPREAD)
        if (
            removed >= MIN_REMOVED_SECONDS
            and cut_share > MIN_CUT_SHARE
            and cut_share > threshold
        ):
            found.append(
                {
                    "identity_id": appearance.identity_id,
                    "name": name,
                    "speaker_labels": sorted(appearance.labels),
                    "speech_seconds": round3(appearance.speech),
                    "removed_seconds": round3(removed),
                    "cut_share": round3(cut_share),
                    "typical_share": round3(typical),
                    "history_episodes": len(history_shares),
                    "_sort": cut_share,
                }
            )
    found.sort(key=lambda r: (-r["_sort"], r["identity_id"]))
    for row in found:
        del row["_sort"]
    return found


def detect_speaker_cut_anomalies(post_id: int) -> list[dict[str, Any]]:
    """Named speakers whose cut share is far above their history on this show."""
    result = try_speakers(
        "anomalies", {"post_id": int(post_id)}, db_path=_sidecar_db_path()
    )
    if isinstance(result, list):
        return result
    return _detect_python(int(post_id))
